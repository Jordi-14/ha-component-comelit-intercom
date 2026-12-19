"""Fake-panel wire tests: completion evidence and unrelated traffic isolation."""

import asyncio
import struct
from unittest.mock import AsyncMock

import pytest

from custom_components.comelit_intercom.channels import Channel, ChannelType
from custom_components.comelit_intercom.client import IconaBridgeClient
from custom_components.comelit_intercom.control import ControlStatus, control_body, execute_control
from custom_components.comelit_intercom.ctp import build_ctp_packet, parse_ctp_packet, peer_connection_id
from custom_components.comelit_intercom.models import Door

SOURCE = "SB0000017"
TARGET = "SB100001"


def panel():
    client = IconaBridgeClient("192.0.2.1")
    channel = Channel("CTPP", ChannelType.CTPP, 1, server_channel_id=12, is_open=True)
    client._channels["CTPP"] = channel
    client._connected = True
    return client, channel


def door(**kwargs):
    return Door(id=0, index=0, name="Door", apt_address=TARGET, output_index=2, **kwargs)


def response(request, *, cause=0, body=None, **changes):
    fields = dict(
        flags=0x60,
        connection=peer_connection_id(request.connection),
        sequence=255,
        acknowledgement=(request.sequence + 1) & 255,
        body=bytes([0, 14, cause]) if body is None else body,
        source=TARGET,
        destination=SOURCE,
    )
    fields.update(changes)
    return build_ctp_packet(**fields)


@pytest.mark.parametrize("cause,status", [(0, ControlStatus.ACCEPTED), (3, ControlStatus.REFUSED)])
async def test_matched_release_and_sequence_wrap(cause, status):
    client, channel = panel()
    sent = []

    async def send(ch, payload):
        packet = parse_ctp_packet(payload)
        sent.append(packet)
        if packet.is_syn:
            client._dispatch(ch.server_channel_id, response(packet, cause=cause))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_control(client, channel, SOURCE, door(), sequence=255)
    assert result.status == status and result.cause == cause
    assert result.dispatched
    assert [p.flags for p in sent] == [0xC0, 0, 0x20]
    assert sent[1].sequence == 0 and sent[1].acknowledgement == 0
    assert client._binary_subscribers == {}
    assert channel.is_open  # registration was not torn down


@pytest.mark.parametrize("wrong", ["connection", "acknowledgement", "source", "destination"])
async def test_unmatched_frames_remain_with_the_normal_listener(wrong):
    client, channel = panel()
    unrelated = []

    async def send(ch, payload):
        packet = parse_ctp_packet(payload)
        if packet.is_syn:
            values = {
                "connection": b"\x99\x99",
                "acknowledgement": packet.sequence,
                "source": "SB100002",
                "destination": "SB0000021",
            }
            unrelated.append(response(packet, **{wrong: values[wrong]}))
            client._dispatch(ch.server_channel_id, unrelated[-1])
            client._dispatch(ch.server_channel_id, response(packet))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_control(client, channel, SOURCE, door())
    assert result.status == ControlStatus.ACCEPTED
    assert channel.response_queue.get_nowait() == unrelated[0]


@pytest.mark.parametrize("reply", [None, b""])
async def test_timeout_or_ack_alone_is_uncertain_and_never_retried(reply):
    client, channel = panel()

    async def send(ch, payload):
        packet = parse_ctp_packet(payload)
        if packet.is_syn and reply is not None:
            client._dispatch(ch.server_channel_id, response(packet, body=reply, flags=0))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_control(client, channel, SOURCE, door(), deadline_seconds=0.01)
    assert result.status == ControlStatus.UNCERTAIN
    assert sum(parse_ctp_packet(c.args[1]).is_syn for c in client.send_binary.await_args_list) == 1


async def test_disconnect_after_write_wakes_the_transaction():
    client, channel = panel()

    async def send(ch, payload):
        client._connected = False
        client._notify_binary_closed()

    client.send_binary = AsyncMock(side_effect=send)
    result = await asyncio.wait_for(execute_control(client, channel, SOURCE, door()), 0.1)
    assert result.status == ControlStatus.UNCERTAIN and result.dispatched
    assert client.send_binary.await_count == 1


async def test_displaced_control_does_not_close_the_incoming_ring():
    client, channel = panel()
    ring = []

    async def send(ch, payload):
        packet = parse_ctp_packet(payload)
        ring.append(response(packet, body=b"\x00\x01", flags=0xC0))
        client._dispatch(ch.server_channel_id, ring[-1])

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_control(client, channel, SOURCE, door())
    assert result.status == ControlStatus.UNCERTAIN
    assert client.send_binary.await_count == 1  # no FIN on the displaced id
    assert channel.response_queue.get_nowait() == ring[0]


@pytest.mark.parametrize("module,output", [(255, 1), (17, 2), (0, 8)])
def test_actuator_parameters_are_independent_of_subaddress(module, output):
    actuator = Door(0, 0, "Actuator", "SBIO0255", output, is_actuator=True, module_index=module)
    assert control_body(actuator) == struct.pack(">HBB", 0x20, module, output)


@pytest.mark.parametrize("module,output", [(-1, 1), (256, 1), (2, 256)])
def test_invalid_actuator_fields_are_rejected(module, output):
    with pytest.raises(ValueError):
        control_body(Door(0, 0, "Actuator", TARGET, output, is_actuator=True, module_index=module))


async def test_matching_completion_survives_ack_transport_failure():
    client, channel = panel()

    async def send(ch, payload):
        packet = parse_ctp_packet(payload)
        if packet.is_syn:
            client._dispatch(ch.server_channel_id, response(packet))
        elif packet.flags == 0:
            raise OSError("ACK socket failure")

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_control(client, channel, SOURCE, door())
    assert result.status == ControlStatus.ACCEPTED


async def test_only_the_control_channel_close_interrupts_its_waiter():
    client, channel = panel()
    client.send_binary = AsyncMock()
    pending = asyncio.create_task(execute_control(client, channel, SOURCE, door()))
    await asyncio.sleep(0)
    client._ack_media_end(999)
    assert not pending.done()
    client._ack_media_end(channel.server_channel_id)
    result = await asyncio.wait_for(pending, 0.1)
    assert result.status == ControlStatus.UNCERTAIN
    assert client.send_binary.await_count == 1


async def test_in_call_control_sends_data_once_and_leaves_ack_with_call_monitor():
    from custom_components.comelit_intercom.control import execute_in_call_control

    client, channel = panel()
    sent = []
    lock = asyncio.Lock()

    def counter():
        assert lock.locked()
        return 0x44FF1234

    async def send(ch, payload):
        request = parse_ctp_packet(payload)
        sent.append(request)
        client._dispatch(ch.server_channel_id, response(request, body=b"", flags=0))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_in_call_control(
        client,
        channel,
        SOURCE,
        door(),
        counter,
        lock,
        deadline_seconds=0.1,
        peer_address=TARGET,
        acknowledgement_grace=0.001,
    )
    assert result.status == ControlStatus.ACCEPTED
    assert len(sent) == 1 and sent[0].flags == 0x40
    assert sent[0].sequence == 255 and sent[0].acknowledgement == 0x44
    assert sent[0].body == control_body(door())
    assert not channel.response_queue.empty()  # the call still sees its ACK
    assert client._binary_subscribers == {} and channel.is_open


@pytest.mark.parametrize("cause,status", [(8, ControlStatus.REFUSED), (0, ControlStatus.ACCEPTED)])
async def test_in_call_release_is_observed_but_not_stolen_from_call_lifecycle(cause, status):
    from custom_components.comelit_intercom.control import execute_in_call_control

    client, channel = panel()

    async def send(ch, payload):
        client._dispatch(ch.server_channel_id, response(parse_ctp_packet(payload), cause=cause))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_in_call_control(
        client, channel, SOURCE, door(), lambda: 0x44011234, asyncio.Lock(), peer_address=TARGET
    )
    assert result.status == status and result.cause == cause
    assert client.send_binary.await_count == 1
    assert parse_ctp_packet(channel.response_queue.get_nowait()).opcode == 14
    assert channel.is_open


async def test_in_call_delivery_without_ack_is_uncertain_and_never_replayed_or_finished():
    from custom_components.comelit_intercom.control import execute_in_call_control

    client, channel = panel()
    client.send_binary = AsyncMock()
    result = await execute_in_call_control(
        client, channel, SOURCE, door(), lambda: 0x44011234, asyncio.Lock(), peer_address=TARGET, deadline_seconds=0.01
    )
    assert result.status == ControlStatus.UNCERTAIN and result.dispatched
    assert client.send_binary.await_count == 1
    assert parse_ctp_packet(client.send_binary.call_args.args[1]).flags == 0x40
    assert client._binary_subscribers == {}


async def test_native_control_keeps_monitor_peer_separate_from_physical_door_target():
    from custom_components.comelit_intercom.control import execute_in_call_control

    client, channel = panel()
    peer = "SB000001"
    sent = []

    async def send(ch, payload):
        request = parse_ctp_packet(payload)
        sent.append(request)
        client._dispatch(ch.server_channel_id, response(request, body=b"", flags=0, source=peer))

    client.send_binary = AsyncMock(side_effect=send)
    result = await execute_in_call_control(
        client,
        channel,
        SOURCE,
        door(),
        lambda: 0x44011234,
        asyncio.Lock(),
        peer_address=peer,
        deadline_seconds=0.1,
        acknowledgement_grace=0.001,
    )
    assert result.status == ControlStatus.ACCEPTED and result.target == TARGET
    assert sent[0].destination == peer
    assert sent[0].body == control_body(door())
    assert client.send_binary.await_count == 1
