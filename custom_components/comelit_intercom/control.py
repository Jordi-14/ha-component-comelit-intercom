"""Bounded CTP control transactions on an existing ICONA registration.

Wire format and completion semantics are cross-checked against jfmlima's MIT
CTP implementation and ttmx's documented matching RELEASE transaction.
No retry is performed after a command may have reached the panel.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import struct
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .ctp import (
    FLAG_ACK,
    FLAG_DATA,
    FLAG_FIN,
    FLAG_SYN,
    OP_INVITE,
    OP_OPEN_ACTUATOR,
    OP_OPEN_DOOR,
    OP_RELEASE,
    CtpPacket,
    build_ctp_packet,
    encode_logaddr,
    parse_ctp_packet,
    peer_connection_id,
)
from .exceptions import ConnectionComelitError, ProtocolError

if TYPE_CHECKING:
    from collections.abc import Callable

    from .channels import Channel
    from .client import IconaBridgeClient
    from .models import Door


class ControlStatus(StrEnum):
    ACCEPTED = "accepted"
    REFUSED = "refused"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ControlResult:
    """Protocol evidence, independent of the mechanical latch position."""

    status: ControlStatus
    target: str
    output: int
    module: int | None = None
    dispatched: bool = False
    cause: int | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["status"] = self.status.value
        return result


def control_body(door: Door) -> bytes:
    """Encode operation parameters independently of the source subaddress."""
    if not 0 <= door.output_index <= 255:
        raise ValueError("Control output must fit in one byte")
    if door.is_actuator:
        module = 255 if door.module_index is None else door.module_index
        if not 0 <= module <= 255:
            raise ValueError("Actuator module must fit in one byte")
        return struct.pack(">HBB", OP_OPEN_ACTUATOR, module, door.output_index)
    return struct.pack(">H", OP_OPEN_DOOR) + encode_logaddr(door.apt_address) + bytes([door.output_index])


async def execute_control(
    client: IconaBridgeClient,
    channel: Channel,
    source: str,
    door: Door,
    *,
    deadline_seconds: float = 6.0,
    connection: bytes | None = None,
    sequence: int | None = None,
) -> ControlResult:
    """Send once, match connection/addresses/ACK, and return completion evidence."""
    body = control_body(door)
    encode_logaddr(source)
    encode_logaddr(door.apt_address)
    local = connection if connection is not None else struct.pack(">H", secrets.randbelow(0x7FFE) + 1)
    peer = peer_connection_id(local)
    initial_sequence = secrets.randbelow(256) if sequence is None else sequence
    next_sequence = (initial_sequence + 1) & 255
    inbox: asyncio.Queue[CtpPacket | None] = asyncio.Queue()
    dispatched = False
    displaced = False
    latest: CtpPacket | None = None
    completion: ControlResult | None = None

    def route(payload: bytes) -> bool:
        nonlocal displaced
        try:
            packet = parse_ctp_packet(payload)
        except ValueError:
            return False
        if packet.connection not in (local, peer):
            return False
        if packet.is_syn and packet.opcode == OP_INVITE:
            # The panel reused the id for a call: its listener owns it now.
            # Do not ACK or FIN that call during control cleanup.
            displaced = True
            inbox.put_nowait(None)
            return False
        if (
            packet.connection != peer
            or packet.source != door.apt_address
            or packet.destination != source
            or packet.acknowledgement != next_sequence
        ):
            return False
        inbox.put_nowait(packet)
        return True

    def disconnected() -> None:
        inbox.put_nowait(None)

    unsubscribe = client.subscribe_binary(channel, route, disconnected)

    async def send(flags: int, payload: bytes = b"") -> None:
        packet = build_ctp_packet(
            flags=flags,
            connection=local,
            sequence=initial_sequence if payload else next_sequence,
            acknowledgement=0 if latest is None else (latest.sequence + 1) & 255,
            body=payload,
            source=source,
            destination=door.apt_address,
        )
        await client.send_binary(channel, packet)

    def result(status: ControlStatus, detail: str, cause: int | None = None) -> ControlResult:
        return ControlResult(status, door.apt_address, door.output_index, door.module_index, dispatched, cause, detail)

    try:
        async with asyncio.timeout(deadline_seconds):
            # A failing drain can follow a partial write. From this point on,
            # delivery is uncertain and a second actuation must not be sent.
            dispatched = True
            await send(FLAG_SYN, body)
            while True:
                latest = await inbox.get()
                if latest is None:
                    return result(ControlStatus.UNCERTAIN, "Connection closed or displaced after dispatch")
                if latest.opcode == OP_RELEASE and latest.release_cause is not None:
                    cause = latest.release_cause
                    completion = result(
                        ControlStatus.ACCEPTED if cause == 0 else ControlStatus.REFUSED,
                        "Matched panel RELEASE; mechanical position is unknown",
                        cause,
                    )
                    await send(FLAG_ACK)
                    return completion
                if latest.body:
                    await send(FLAG_ACK)
    except (TimeoutError, ConnectionError, OSError, ConnectionComelitError, ProtocolError) as err:
        return completion or result(ControlStatus.UNCERTAIN, f"No matched completion: {type(err).__name__}")
    finally:
        unsubscribe()
        if dispatched and not displaced and client.connected and channel.is_open:
            # Close only this transaction, never the shared registration.
            with contextlib.suppress(TimeoutError, ConnectionError, OSError, ConnectionComelitError, ProtocolError):
                async with asyncio.timeout(1.0):
                    await send(FLAG_FIN)


async def execute_in_call_control(
    client: IconaBridgeClient,
    channel: Channel,
    source: str,
    door: Door,
    next_counter: Callable[[], int],
    send_lock: asyncio.Lock,
    *,
    peer_address: str,
    deadline_seconds: float = 4.0,
    acknowledgement_grace: float = 0.2,
) -> ControlResult:
    """Send DATA on an owned call, never SYN/FIN or a second actuation.

    Observe acknowledgments without consuming the call's normal traffic.
    A transport ACK proves receipt, not the physical position of the latch.
    """
    body = control_body(door)
    expected: tuple[bytes, int] | None = None
    inbox: asyncio.Queue[CtpPacket | None] = asyncio.Queue()
    dispatched = False
    acknowledged = False

    def result(status: ControlStatus, detail: str, cause: int | None = None) -> ControlResult:
        return ControlResult(status, door.apt_address, door.output_index, door.module_index, dispatched, cause, detail)

    def observe(payload: bytes) -> bool:
        if expected is None:
            return False
        try:
            packet = parse_ctp_packet(payload)
        except ValueError:
            return False
        if (
            packet.connection == expected[0]
            and packet.acknowledgement == expected[1]
            and packet.source == peer_address
            and packet.destination == source
        ):
            inbox.put_nowait(packet)
        return False  # The call monitor still owns ACKs, RELEASE and incoming rings.

    unsubscribe = client.subscribe_binary(channel, observe, lambda: inbox.put_nowait(None))
    try:
        async with asyncio.timeout(deadline_seconds):
            async with send_lock:
                counter = next_counter()
                connection = counter.to_bytes(4, "little")[:2]
                sequence = (counter >> 16) & 255
                expected = (peer_connection_id(connection), (sequence + 1) & 255)
                packet = build_ctp_packet(
                    flags=FLAG_DATA,
                    connection=connection,
                    sequence=sequence,
                    acknowledgement=(counter >> 24) & 255,
                    body=body,
                    source=source,
                    destination=peer_address,
                )
                dispatched = True
                await client.send_binary(channel, packet)
            while True:
                try:
                    response = (
                        await asyncio.wait_for(inbox.get(), acknowledgement_grace)
                        if acknowledged
                        else await inbox.get()
                    )
                except TimeoutError:
                    return result(ControlStatus.ACCEPTED, "Matched in-call acknowledgment; latch position is unknown")
                if response is None:
                    return result(ControlStatus.UNCERTAIN, "Connection closed after dispatch")
                if response.opcode == OP_RELEASE:
                    cause = response.release_cause
                    return result(
                        ControlStatus.ACCEPTED
                        if cause == 0
                        else ControlStatus.REFUSED
                        if cause is not None
                        else ControlStatus.UNCERTAIN,
                        "Matched in-call RELEASE; latch position is unknown",
                        cause,
                    )
                if response.is_fin:
                    return result(ControlStatus.UNCERTAIN, "Call closed before control completion")
                acknowledged = True
    except (TimeoutError, ConnectionError, OSError, ConnectionComelitError, ProtocolError) as err:
        if acknowledged:
            return result(ControlStatus.ACCEPTED, "Matched in-call acknowledgment; latch position is unknown")
        return result(ControlStatus.UNCERTAIN, f"No matched in-call acknowledgment: {type(err).__name__}")
    finally:
        unsubscribe()  # Never close the call's connection with FIN.
