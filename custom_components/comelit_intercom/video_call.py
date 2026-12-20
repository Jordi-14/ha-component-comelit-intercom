"""Video call signaling via TCP to trigger UDP video streaming."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

from .channels import Channel, ChannelType
from .client import IconaBridgeClient
from .const import DEFAULT_PROTOCOL_PROFILE, DEFAULT_VIDEO_QUALITY, DOMAIN, VIDEO_QUALITY_PROFILES
from .control import ControlResult, execute_in_call_control
from .ctp import OP_INVITE, parse_ctp_packet, parse_invite
from .ctpp import ctpp_init_sequence
from .exceptions import VideoCallError
from .models import DeviceConfig, Door
from .protocol import (
    ack_word,
    advance_call_sequence,
    encode_answer_peer,
    encode_call_accepted,
    encode_call_ack,
    encode_call_end,
    encode_call_init,
    encode_call_release,
    encode_call_response_ack,
    encode_rtpc2_ready,
    encode_rtpc_link,
    encode_setup_ack,
    encode_stop_media_during_video,
    encode_video_config,
    encode_video_stop,
    fin_word,
)
from .rtp_receiver import RtpReceiver
from .rtsp_server import LocalRtspServer

_LOGGER = logging.getLogger(__name__)

VIDEO_RESPONSE_TIMEOUT = 5.0  # device can be slow to respond to CTPP signaling
VIDEO_SESSION_TIMEOUT = 120.0
VIDEO_READY_TIMEOUT = 15.0  # the panel can delay media when reopening a recent call
VIDEO_STALL_TIMEOUT = 8.0  # recover even when firmware sends no CALL_END

# CTPP message counter increment constants (from PCAP analysis)
# Bytes [4-5] in CTPP body encode two independent sub-counters:
#   byte[4] increments by 1 → adds 0x00010000 to the LE32 timestamp field
#   byte[5] increments by 1 → adds 0x01000000 to the LE32 timestamp field
_CTR_INCR_BYTE4 = 0x00010000  # only byte[4] increments
_CTR_INCR_BYTE5 = 0x01000000  # only byte[5] increments
_CTR_INCR_BOTH = 0x01010000  # both byte[4] and byte[5] increment


def _transform_device_ts(dev_ts: int) -> int:
    """Derive our 0x1800 ACK timestamp from the device's message timestamp.

    PCAP-verified: every client 0x1800 ACK uses this transform of the
    device's LE32 timestamp, not an independent counter.
    """
    rb = bytearray(struct.pack("<I", dev_ts))
    rb[0] |= 0x80
    rb[2], rb[3] = rb[3], (rb[2] + 1) & 0xFF
    return int(struct.unpack("<I", bytes(rb))[0])


class VideoCallSession:
    """Manages the TCP signaling and UDP video for a video call.

    Uses the coordinator's shared IconaBridgeClient so video signaling
    and VIP event listening coexist on a single TCP connection. The
    sequence (from PCAP analysis):

    1. Open CTPP channel with apt address (client already authenticated)
    2. Send CTPP init + call initiation
    3. ACK device responses, wait for call acceptance
    4. Open UDPM channel (trailing_byte=1) — extract token from response
    5. Send codec negotiation
    6. Open 2x RTPC channels (trailing_byte=1)
    7. Send RTPC link (using RTPC1 request_id)
    8. Send video config trigger (using RTPC2 request_id)
    9. Start RTP receiver with dynamic IDs from channel setup
    10. Auto-timeout after ~120s
    """

    # Class defaults so sessions built without __init__ (tests) read sane values.
    _inbound: bool = False
    # The device's next expected ack on the ring's connection (its last DATA
    # seq + 1), tracked from its frames; None until one is seen.
    _peer_ack: int | None = None
    _on_release: Callable[[int], None] | None = None
    _release_noticed = False
    ring_identity: tuple[str, int] | None = None
    release_cause: int | None = None
    outcome_noticed = False
    _answer_accepted = False
    _call_peer_address = ""

    # Channel names opened by start() — cleaned up on stop without
    # disconnecting the shared client.
    _VIDEO_CHANNEL_NAMES = ("CTPP", "CSPB", "UDPM", "RTPC", "RTPC2", "RTPC_DEVICE", "RTPC_DEVICE_REEST")
    _inbound = False
    _registration_ack_ts = 0
    _on_ctpp_init: Callable[[int], None] | None = None
    _outbound_device_rtpc: Channel | None = None
    _outbound_entrance = ""
    _protocol_profile = DEFAULT_PROTOCOL_PROFILE
    _selector_handshake = False
    _answer_task: asyncio.Task[None] | None = None
    consumer_owned = False
    _audio_requested = True
    _entrance_address: str | None = None

    def __init__(
        self,
        client: IconaBridgeClient,
        config: DeviceConfig,
        auto_timeout: bool = True,
        rtsp_server: LocalRtspServer | None = None,
        on_call_end: Callable[[], None] | None = None,
        on_timeout: Callable[[], None] | None = None,
        on_ring: Callable[[str, int], None] | None = None,
        on_release: Callable[[int], None] | None = None,
        video_quality: str = DEFAULT_VIDEO_QUALITY,
        protocol_profile: str = DEFAULT_PROTOCOL_PROFILE,
        selector_handshake: bool = False,
        registration_ack_ts: int = 0,
        on_ctpp_init: Callable[[int], None] | None = None,
        enable_audio: bool = True,
        entrance_address: str | None = None,
        on_media_reestablished: Callable[[], None] | None = None,
    ) -> None:
        if video_quality not in VIDEO_QUALITY_PROFILES:
            raise ValueError(f"Unknown video quality: {video_quality}")
        if protocol_profile not in ("6741w", "6701w"):
            raise ValueError("Unsupported answer protocol profile")
        self._video_quality = video_quality
        self._protocol_profile = protocol_profile
        self._selector_handshake = selector_handshake
        self._inbound = False
        self._registration_ack_ts = registration_ack_ts
        self._on_ctpp_init = on_ctpp_init
        # Called after the panel ends the call and the session is renewed
        # in place: the relay may have advanced, so the owner must
        # fingerprint the new frames before trusting the old route.
        self._on_media_reestablished = on_media_reestablished
        self._client = client
        # Invoked with the RELEASE cause when the device ends an inbound call
        # (10 = answered by another receiver, 0 = caller left / timed out).
        self._on_release = on_release
        self._release_noticed = False
        self.ring_identity = None
        self.release_cause = None
        self.outcome_noticed = False
        self._answer_accepted = False
        self._config = config
        self._audio_requested = enable_audio
        self._entrance_address = entrance_address
        self._auto_timeout = auto_timeout
        self._external_rtsp = rtsp_server is not None
        self._on_call_end = on_call_end
        self._on_timeout = on_timeout
        # Invoked with (entrance_addr, ring_ts) when a 0x18C0 ring arrives
        # while this session holds the CTPP channel (the VIP listener is
        # stopped then, so without forwarding the ring would vanish).
        self._on_ring = on_ring
        self._rtp_receiver: RtpReceiver | None = None
        self._rtsp_server: LocalRtspServer | None = rtsp_server
        self._timeout_task: asyncio.Task[None] | None = None
        self._tcp_task: asyncio.Task[None] | None = None
        self._ctpp_task: asyncio.Task[None] | None = None
        self._active = False
        self._starting = False
        self._trace: deque[dict[str, int | float | str]] = deque(maxlen=128)
        self._trace_started = time.monotonic()
        self.renewal_count = 0
        self.audio_enable_count = 0
        self._device_rtpc_req_id: int = 0
        # True when this session opened CTPP itself (notifications OFF).
        # False when reusing the coordinator-opened channel (notifications ON).
        # Determines whether _cleanup removes CTPP/CSPB from the client registry.
        self._owns_ctpp: bool = False
        # Shared CTPP counter — used for outbound messages (door open, answer peer).
        # Outbound ACKs advance this counter; inbound ACKs use the device transform.
        # Protected by _ctpp_lock so concurrent senders don't collide on the wire.
        self._call_counter: int = 0
        # Channel ids of the media channels in use, so an in-call advance can
        # stop the old media with exactly the ids the panel expects.
        self._rtpc1_server_id: int = 0
        self._media_req_id: int = 0
        self._ctpp_lock: asyncio.Lock = asyncio.Lock()
        # Inbound-only: device RTPC placeholder registered during start_inbound().
        # Kept until answer_inbound() waits for it to open.
        self._inbound_device_rtpc: Channel | None = None
        # True once start_inbound() runs: the call was initiated by a ring.
        self._inbound: bool = False
        # Set by answer_inbound() before sending peer+call_accepted; the CTPP monitor
        # routes non-CALL_END 0x1840 messages here so the drain loop can ACK them
        # with the correct transform format instead of the monitor's own ACK path.
        self._answer_handoff: asyncio.Queue[bytes] | None = None

    @property
    def active(self) -> bool:
        """Return True if the video session is currently active."""
        return self._active

    @property
    def answered(self) -> bool:
        """Whether this native call accepted an answer, independently of a later ring."""
        return self._answer_accepted or (self._inbound and bool(self._device_rtpc_req_id))

    @property
    def manual_audio_used(self) -> bool:
        """Whether this outbound session enabled the panel's audio channel."""
        return not self._inbound and bool(self._device_rtpc_req_id or getattr(self, "_audio_voice_sent", False))

    @property
    def rtp_receiver(self) -> RtpReceiver | None:
        """Return the RTP receiver for getting video frames."""
        return self._rtp_receiver

    @property
    def rtsp_server(self) -> LocalRtspServer | None:
        """Return the RTSP server for go2rtc stream_source."""
        return self._rtsp_server

    def _video_dimensions(self, *, inbound: bool = False) -> tuple[int, int]:
        """Return the requested size, using the panel-native inbound request."""
        if self._video_quality == "high":
            return (1024, 608)
        if inbound and self._video_quality == "native":
            return (320, 240)
        return (800, 480)

    def _encode_video_config(
        self, caller: str, callee: str, media_req_id: int, counter: int, *, inbound: bool = False
    ) -> bytes:
        """Use the same selected resolution on setup, retransmit and renewal."""
        width, height = self._video_dimensions(inbound=inbound)
        fps = 25 if self._video_quality == "high" else 16
        secondary_width, secondary_height = (width, height) if self._video_quality == "high" else (320, 240)
        return encode_video_config(
            caller,
            callee,
            media_req_id,
            counter,
            width=width,
            height=height,
            fps=fps,
            secondary_width=secondary_width,
            secondary_height=secondary_height,
            bitrate_kbps=1000 if self._video_quality == "high" else 192,
        )

    def _ts(self) -> int:
        """Return current timestamp for CTPP messages."""
        return int(time.time()) & 0xFFFFFFFF

    # ------------------------------------------------------------------
    # CTPP signaling helpers (shared by start() and _inline_reestablish)
    # ------------------------------------------------------------------

    @staticmethod
    def _same_call_connection(data: bytes, counter: int) -> bool:
        """CTP peers flip bit 7 of the first connection byte, not the call id."""
        return len(data) >= 6 and ((int.from_bytes(data[2:4], "little") ^ counter) & 0xFF7F) == 0

    async def _ack_other_connection(
        self,
        client: IconaBridgeClient,
        channel: Channel,
        data: bytes,
        counter: int,
        our_addr: str,
        entrance: str,
    ) -> bool:
        """Drain retired/registration frames on their own connection.

        Late media-stop and FIN frames from the previous call must not use
        or advance a replacement call's counters. A new SYN is only forwarded.
        """
        if len(data) < 32 or self._same_call_connection(data, counter):
            return False
        self._note("other_connection", flags=data[0], connection=int.from_bytes(data[2:4], "little"))
        if data[0] == 0xC0:
            self._forward_ring(data)
        elif data[0] in (0x20, 0x40, 0x60):
            word = int.from_bytes(data[2:6], "little")
            body_length = int.from_bytes(data[6:8], "big")
            response = ack_word(word) if body_length else fin_word(word)
            opcode = int.from_bytes(data[8:10], "big") if body_length >= 2 and len(data) >= 10 else -1
            try:
                packet = parse_ctp_packet(data)
                source, destination = packet.destination, packet.source
            except ValueError:
                source, destination = our_addr, entrance
            await client.send_binary(
                channel,
                encode_call_response_ack(source, destination, response, prefix=0x1820 if not body_length else 0x1800),
            )
            if opcode == 0x0041:
                await client.send_binary(
                    channel, encode_call_response_ack(source, destination, response, prefix=0x1820)
                )
        return True

    async def _read_call_response(
        self,
        client: IconaBridgeClient,
        channel: Channel,
        our_addr: str,
        entrance: str,
        counter: int,
    ) -> bytes:
        for _ in range(20):
            response = await client.read_response(channel)
            if not await self._ack_other_connection(client, channel, response, counter, our_addr, entrance):
                return response
        raise TimeoutError("Too many unrelated call responses")

    async def _run_codec_exchange(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        call_counter: int,
    ) -> int:
        """Drive the codec exchange until call_accepted (0x0002). Returns counter."""
        for i in range(10):
            try:
                async with asyncio.timeout(VIDEO_RESPONSE_TIMEOUT):
                    resp = await client.read_response(ctpp)
            except TimeoutError:
                break
            if len(resp) < 2:
                break
            if await self._ack_other_connection(client, ctpp, resp, call_counter, our_addr, entrance_addr):
                continue
            msg_type = struct.unpack_from("<H", resp, 0)[0]
            action = struct.unpack_from(">H", resp, 6)[0] if len(resp) >= 8 else 0
            _LOGGER.debug(
                "Codec exchange %d: type=0x%04X action=0x%04X our_counter=0x%08X",
                i,
                msg_type,
                action,
                call_counter,
            )
            if (
                msg_type in (0x1860, 0x1840)
                and action == 0x0003
                and len(resp) >= 12
                and struct.unpack_from(">H", resp, 8)[0] == 0x000E
            ):
                code = struct.unpack_from("<H", resp, 10)[0]
                _LOGGER.warning("Device refused manual session during negotiation (code=%d)", code)
                raise VideoCallError(
                    translation_domain=DOMAIN,
                    translation_key="video_session_refused",
                    translation_placeholders={"code": str(code)},
                )
            if msg_type in (0x1860, 0x1800):
                continue
            if msg_type == 0x1840:
                if action == 0x0008:
                    call_counter += _CTR_INCR_BOTH
                    await client.send_binary(
                        ctpp,
                        encode_call_response_ack(our_addr, entrance_addr, call_counter),
                    )
                elif action == 0x0002:
                    call_counter += _CTR_INCR_BYTE5
                    await client.send_binary(
                        ctpp,
                        encode_call_response_ack(our_addr, entrance_addr, call_counter),
                    )
                    _LOGGER.debug("Codec exchange complete (call accepted)")
                    return call_counter
                else:
                    call_counter = advance_call_sequence(call_counter)
                    await client.send_binary(
                        ctpp,
                        encode_call_response_ack(our_addr, entrance_addr, call_counter),
                    )
        _LOGGER.warning("Codec exchange did not reach call-accepted state")
        return call_counter

    async def _ack_device_rtpc_link(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        call_counter: int,
    ) -> int:
        """Read and ACK the device's RTPC link (action 0x000A). Returns counter.

        PCAP-verified: during initial start the device sends 0x1840/0x000A;
        during inline re-establishment it sends 0x1860/0x000A instead.
        Both are accepted.
        """
        for _ in range(5):
            try:
                async with asyncio.timeout(VIDEO_RESPONSE_TIMEOUT):
                    resp = await client.read_response(ctpp)
            except TimeoutError:
                break
            if len(resp) < 2:
                break
            if await self._ack_other_connection(client, ctpp, resp, call_counter, our_addr, entrance_addr):
                continue
            msg_type = struct.unpack_from("<H", resp, 0)[0]
            action = struct.unpack_from(">H", resp, 6)[0] if len(resp) >= 8 else 0
            if msg_type in (0x1840, 0x1860) and action == 0x000A:
                call_counter += _CTR_INCR_BYTE5
                await client.send_binary(
                    ctpp,
                    encode_call_response_ack(our_addr, entrance_addr, call_counter),
                )
                return call_counter
            if msg_type == 0x1800:
                continue
        return call_counter

    async def start(self) -> RtpReceiver:
        """Execute the full TCP signaling sequence and start UDP receiver.

        The signaling flow matches the real Android app (from PCAP analysis):
        1. Auth → open CTPP + CSPB → CTPP init → ACK device responses
        2. Call init → open UDPM → START UDP CONTROL
        3. Wait for call ACK → codec ack → codec exchange (with UDP running)
        4. Open 2x RTPC → RTPC link → video config → device RTPC → start media
        """
        client = self._client
        self._starting = True

        try:
            apt_addr = self._config.apt_address
            apt_sub = self._config.apt_subaddress
            # our_addr = full address of the HA/app unit (apt_address + apt_subaddress)
            # This appears as the FIRST address in all CTPP video messages (PCAP-verified).
            our_addr = f"{apt_addr}{apt_sub}"
            # entrance_addr = the entrance panel address from entrance-address-book.
            # This appears as the SECOND address in call-phase messages (PCAP-verified).
            # For init-phase ACKs, we use apt_addr (without sub) as second address.
            entrance_addr = self._entrance_address or self._config.caller_address
            if not isinstance(entrance_addr, str) or not entrance_addr:
                raise VideoCallError(translation_domain=DOMAIN, translation_key="video_no_entrance")
            self._outbound_entrance = entrance_addr
            self._call_peer_address = self._config.apt_address if self._inbound else entrance_addr

            # Step 1: Open CTPP + CSPB channels (PCAP shows both are needed).
            # CRITICAL: Use ChannelType.UAUT (type=7) for ALL channels — the real
            # Android app uses type=7 for everything. Using CTPP=16 may cause the
            # device to handle video calls incorrectly.
            #
            # The coordinator opens and initialises CTPP at setup when notifications
            # are enabled; this session reuses it directly. When notifications are
            # disabled, no CTPP exists yet — open and init it here, and take
            # ownership so _cleanup closes it when the session ends.
            ctpp = client.get_channel("CTPP")
            if ctpp is not None:
                self._owns_ctpp = False
                _LOGGER.debug(
                    "Reusing coordinator CTPP channel (server_id=%d) — skipping ctpp_init (already registered)",
                    ctpp.server_channel_id,
                )
                if client.get_channel("CSPB") is None:
                    await client.open_channel("CSPB", ChannelType.UAUT)
                # Use a fresh timestamp; call phase needs a different session ID
                # from the VIP init phase (bytes 2-3 of the CTPP timestamp).
                init_ts = self._ts()
            else:
                self._owns_ctpp = True
                ctpp = await client.open_channel("CTPP", ChannelType.UAUT, extra_data=our_addr)
                await client.open_channel("CSPB", ChannelType.UAUT)
                # Step 2: CTPP init + ACK pair (only needed on a fresh channel)
                init_ts = self._ts()
                self._set_registration_timestamp(init_ts)
                await ctpp_init_sequence(
                    client,
                    ctpp,
                    apt_addr,
                    apt_sub,
                    our_addr,
                    init_ts,
                    response_timeout=VIDEO_RESPONSE_TIMEOUT,
                )

            # PCAP shows phone proceeds directly to call init after sending ACKs.

            # Register placeholder for device's RTPC channel early — the device
            # opens its own RTPC DURING codec exchange (~4.8s after connect),
            # before we even open our RTPC1/RTPC2 channels. Must be registered
            # here so _dispatch captures it immediately. With the request_id==0
            # filter in _dispatch, this placeholder will NOT steal RTPC1/RTPC2
            # open responses (those go through the request_id!=0 path).
            device_rtpc = client.register_placeholder_channel("RTPC_DEVICE")

            # Step 3: Send call init — uses a new "session" timestamp
            # (PCAP shows call phase uses different session from init phase)
            # PCAP-verified: call_init uses (our_addr, entrance_addr).
            #
            # CRITICAL: The device uses bytes[2-3] of the CTPP body as a
            # "session ID". Init and call phases MUST have different session IDs
            # (different low 16 bits of the timestamp). Since both init_ts and
            # call_ts are generated from int(time.time()) within the same second,
            # they'll be identical. We add 1 to the low byte to force a different
            # session ID while keeping the same counter starting point (high 16 bits).
            call_ts = (init_ts + 1) & 0xFFFFFFFF
            call_init = encode_call_init(our_addr, entrance_addr, call_ts)
            await client.send_binary(ctpp, call_init)

            # Step 4: Open UDPM immediately after call init (PCAP order)
            udpm = await client.open_channel("UDPM", ChannelType.UAUT, trailing_byte=1)
            udpm_token = 0x0000
            if len(udpm.open_response_body) >= 18:
                udpm_token = struct.unpack_from("<H", udpm.open_response_body, 16)[0]
                _LOGGER.debug("UDPM token: 0x%04X", udpm_token)

            # PCAP-verified: control_req_id = UDPM server_channel_id (device-assigned).
            control_req_id = udpm.server_channel_id
            receiver = RtpReceiver(
                client.host,
                client.port,
                control_req_id=control_req_id,
                media_req_id=0,  # set later after RTPC2 opens
                udpm_token=udpm_token,
            )
            self._rtp_receiver = receiver
            if self._rtsp_server and self._external_rtsp:
                # Reuse coordinator-owned persistent RTSP server
                self._rtsp_server.reset()
                rtsp_server = self._rtsp_server
            else:
                # Standalone mode (tests) — create and own our own server
                rtsp_server = self._rtsp_server = LocalRtspServer()
                await rtsp_server.start()
            receiver.attach_rtsp_queues(
                rtsp_server.nal_queue,
                rtsp_server.audio_queue,
                rtp_queue=rtsp_server.rtp_queue,
            )

            # Open UDP socket + send 2 discovery packets so the device knows
            # our UDP port before video config. Start keepalive immediately so
            # the device doesn't time out during the codec exchange / RTPC setup
            # (which can take 10+ seconds). The PCAP shows keepalives sent
            # throughout the entire session, not just after video starts.
            await receiver.start_control()
            receiver.start_keepalive()

            # Step 5: Wait for device ACK of call init, then send codec msg
            # CRITICAL: Each side maintains its OWN counter independently.
            # PCAP shows client uses call_ts-based counter that increments
            # by 0x10000 per message sent, while device has a completely
            # different counter. We must NEVER adopt the device's counter.
            call_counter = call_ts

            try:
                async with asyncio.timeout(VIDEO_RESPONSE_TIMEOUT):
                    resp1 = await client.read_response(ctpp)
                if len(resp1) >= 6:
                    dev_counter = struct.unpack_from("<I", resp1, 2)[0]
                    _LOGGER.debug(
                        "Call response: %d bytes, dev_counter=0x%08X, our_counter=0x%08X",
                        len(resp1),
                        dev_counter,
                        call_counter,
                    )
            except TimeoutError:
                pass

            # Send codec msg with our own incremented counter.
            # PCAP-verified: only +0x00010000 between call_init and codec
            # (byte[4] increments by 1, byte[5] stays).
            call_counter = advance_call_sequence(call_counter)
            codec_ack = encode_call_ack(our_addr, entrance_addr, call_counter)
            await client.send_binary(ctpp, codec_ack)

            # Step 6: Handle codec exchange (shared helper).
            call_counter = await self._run_codec_exchange(client, ctpp, our_addr, entrance_addr, call_counter)

            # Step 7: Open 2 RTPC channels (PCAP shows phone opens both)
            # RTPC1 is used for the link message, RTPC2 for video media
            rtpc1 = await client.open_channel("RTPC", ChannelType.UAUT, trailing_byte=1)
            rtpc2 = await client.open_channel(
                "RTPC2",
                ChannelType.UAUT,
                trailing_byte=1,
                wire_name="RTPC",
            )
            # PCAP-verified: media_req_id = RTPC2 server_channel_id (device-assigned).
            # In PCAP: RTPC2 server_channel_id=0x606E (= UDPM server_channel_id + 2).
            media_req_id = rtpc2.server_channel_id
            receiver.set_audio_req_id(rtpc1.server_channel_id)
            self._rtpc1_server_id = rtpc1.server_channel_id
            self._media_req_id = media_req_id
            _LOGGER.debug(
                "RTPC channels: rtpc1=0x%04X, rtpc2(media)=0x%04X",
                rtpc1.request_id,
                media_req_id,
            )

            # Step 8: Send RTPC link (references RTPC1)
            # PCAP shows RTPC link reuses the last counter (no increment).
            # Must use server_channel_id (device-assigned), not local request_id.
            rtpc_link = encode_rtpc_link(our_addr, entrance_addr, rtpc1.server_channel_id, call_counter)
            await client.send_binary(ctpp, rtpc_link)
            _LOGGER.debug("Sent RTPC link, our_counter=0x%08X", call_counter)

            # Step 8b: Send video config IMMEDIATELY after RTPC link — BEFORE waiting
            # for device RTPC. PCAP shows the Android app sends VIDEO_CONFIG as message
            # #17 while device opens its own RTPC at #18. If we wait for device RTPC
            # first, the device doesn't enter the correct state for HANGUP/ZERO recovery.
            # PCAP: call_counter +0x00010000 (byte[4] +1) for video config DATA message.
            call_counter = advance_call_sequence(call_counter)
            vid_config = self._encode_video_config(our_addr, entrance_addr, media_req_id, call_counter)
            await client.send_binary(ctpp, vid_config)
            _LOGGER.debug("Sent video config (before device RTPC), our_counter=0x%08X", call_counter)

            # Step 9: Now wait for device to open its own RTPC channel, then ACK
            # its CTPP RTPC link message.
            # PCAP sequence after phone's RTPC link + video config:
            #   device CHAN_OPEN (RTPC) → auto-handled by dispatcher
            #   device CTPP 0x1840/0x000A (device's RTPC link)
            #   phone ACK 0x1800 → call_counter +0x01000000 (only byte[5] +1)
            #   device ACK 0x1800

            # Wait for device to open its own RTPC channel
            try:
                await asyncio.wait_for(device_rtpc.open_event.wait(), timeout=VIDEO_RESPONSE_TIMEOUT)
                _LOGGER.debug("Device opened RTPC: 0x%04X", device_rtpc.server_channel_id)
            except TimeoutError:
                _LOGGER.warning("Device RTPC channel not received within timeout")
                raise VideoCallError(
                    translation_domain=DOMAIN,
                    translation_key="video_rtpc_not_received",
                ) from None

            # Read and ACK device's CTPP RTPC link (0x1840/0x000A)
            call_counter = await self._ack_device_rtpc_link(client, ctpp, our_addr, entrance_addr, call_counter)

            call_counter = await self._send_initial_acceptance(ctpp, our_addr, entrance_addr, call_counter)
            self._outbound_device_rtpc = device_rtpc

            # Step 10: Set media req_id and start decoder immediately.
            receiver.set_media_req_id(media_req_id)
            await receiver.start_media()

            # Step 10b: Start TCP video reader for RTPC2 BEFORE the CTPP
            # monitor so no firmware variant that streams over TCP loses
            # initial frames.  Start the CTPP monitor immediately after so
            # any device 0x1840 keepalives arriving during the readiness
            # wait are ACKed instead of lingering in the channel buffer.
            self._call_counter = call_counter
            self._tcp_task = asyncio.create_task(self._tcp_inbound_media_router(client, rtpc1, rtpc2, receiver))
            self._ctpp_task = asyncio.create_task(
                self._ctpp_monitor_loop(
                    client,
                    ctpp,
                    our_addr,
                    entrance_addr,
                    call_counter,
                    rtpc1.server_channel_id,
                    media_req_id,
                )
            )
            self._active = True

            # Step 10d: Readiness gate — wait until the first real NAL has
            # been queued before reporting the session as ready.  Without
            # this, `Video ready in 1.5s` logs before a single video packet
            # has arrived and downstream clients see a silent stream.
            try:
                async with asyncio.timeout(VIDEO_READY_TIMEOUT):
                    await receiver.wait_for_first_video()
                got_media = True
            except TimeoutError:
                got_media = False
            if not got_media:
                udp = receiver.udp_media_packet_count
                tcp = receiver.tcp_media_packet_count
                _LOGGER.warning(
                    "No media received within %.1fs (udp=%d tcp=%d) — "
                    "signaling succeeded but device is not sending RTP. "
                    "Check NAT/firewall for UDP, or firmware may need TCP.",
                    VIDEO_READY_TIMEOUT,
                    udp,
                    tcp,
                )
                raise VideoCallError(translation_domain=DOMAIN, translation_key="video_no_media")
            else:
                self._starting = False
                _LOGGER.info(
                    "Video flowing via %s transport",
                    "TCP" if receiver.tcp_media_packet_count else "UDP",
                )

            # Activate manual-view audio after video starts. The device's
            # microphone RTPC is already open; the extended peer enables it.
            if got_media and self._audio_requested:
                self._answer_task = asyncio.create_task(
                    self._run_answer_sequence(
                        client,
                        ctpp,
                        our_addr,
                        entrance_addr,
                        apt_addr,
                        call_counter,
                        rtpc1.server_channel_id,
                    )
                )

            _LOGGER.debug(
                "RTP receiver fully started: control=0x%04X, media=0x%04X, udpm_token=0x%04X",
                control_req_id,
                media_req_id,
                udpm_token,
            )

            # Step 11: Auto-timeout (skipped when stream handles lifecycle)
            if self._auto_timeout:
                self._timeout_task = asyncio.create_task(self._auto_timeout_loop())

            _LOGGER.info(
                "Video call session started: our_addr=%s entrance=%s",
                our_addr,
                entrance_addr,
            )
            return receiver

        except BaseException as e:
            # A ready control session with no RTP is still occupying the panel.
            # Release it before cleanup discards the device channel handles.
            await self.stop(reason="outgoing startup failed")
            if not isinstance(e, Exception) or isinstance(e, VideoCallError):
                raise
            raise VideoCallError(
                translation_domain=DOMAIN,
                translation_key="video_call_failed",
            ) from e

    async def async_open_door_in_call(self, door: Door) -> ControlResult:
        """Release a target on this owned incoming call without opening a competitor."""
        channel = self._client.get_channel("CTPP")
        if door.is_actuator:
            raise VideoCallError("Actuator controls require their own addressed transaction")
        if not self._active or not self._inbound or channel is None:
            raise VideoCallError("The incoming call ended before the door command")
        source = f"{self._config.apt_address}{self._config.apt_subaddress}"
        return await execute_in_call_control(
            self._client,
            channel,
            source,
            door,
            self._next_counter,
            self._ctpp_lock,
            peer_address=self._call_peer_address or self._config.apt_address,
        )

    async def stop(self, reason: str = "user request") -> None:
        """Stop the video session and clean up."""
        _LOGGER.info("Stopping video call session (%s)", reason)
        _LOGGER.debug(
            "Hangup path: active=%s outbound_rtpc=%s inbound=%s",
            self._active,
            self._outbound_device_rtpc is not None,
            self._inbound,
        )
        try:
            if self._active and self._outbound_device_rtpc is not None:
                async with asyncio.timeout(3):
                    await self._hangup_outbound()
            elif self._active and self._inbound and self.answered:
                async with asyncio.timeout(3):
                    await self._hangup_inbound()
        except Exception:
            _LOGGER.debug("Call hangup failed; releasing media resources", exc_info=True)
        finally:
            await self._cleanup()

    async def _hangup_inbound(self) -> None:
        """Release an answered incoming call, matching the 2026-11-01 capture.

        The callee is our apartment base, not the entrance. The device's
        0x1820 can arrive immediately after CALL_END, before the remaining
        link/video/peer transitions. Match each ACK's counter so that this
        early completion or a duplicate ACK cannot acknowledge a later step.
        Passive, unanswered sessions do not use this answered-call sequence.
        """
        if self._rtp_receiver is not None:
            await self._rtp_receiver.stop()
        task, self._ctpp_task = self._ctpp_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        async with self._ctpp_lock:
            client = self._client
            ctpp = client.get_channel("CTPP")
            if ctpp is None:
                return
            audio = client.get_channel("RTPC")
            video = client.get_channel("RTPC2")
            for name in ("RTPC", "RTPC2", "UDPM"):
                await client.close_media_channel(name)
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            callee = self._config.apt_address

            def next_counter() -> int:
                self._call_counter = advance_call_sequence(self._call_counter)
                return self._call_counter

            packets = [encode_call_end(our_addr, callee, next_counter())]
            if audio is not None and video is not None:
                packets.extend(
                    [
                        encode_rtpc_link(our_addr, callee, audio.server_channel_id, next_counter(), stop=True),
                        encode_video_stop(our_addr, callee, video.server_channel_id, next_counter()),
                        encode_answer_peer(our_addr, callee, next_counter(), enabled=False, inbound=True),
                    ]
                )
            for packet in packets:
                expected_ack = bytearray(packet[2:6])
                expected_ack[0] &= 0x7F
                expected_ack[2], expected_ack[3] = expected_ack[3], (expected_ack[2] + 1) & 0xFF
                await client.send_binary(ctpp, packet)
                while True:
                    response = await client.read_response(ctpp)
                    if len(response) < 8:
                        continue
                    if response[:2] in (b"\x00\x18", b"\x20\x18"):
                        if response[2:6] == expected_ack:
                            break
                    elif response[:2] in (b"\x40\x18", b"\x60\x18"):
                        timestamp = _transform_device_ts(struct.unpack_from("<I", response, 2)[0])
                        await client.send_binary(ctpp, encode_call_response_ack(our_addr, callee, timestamp))
                    elif response[:2] == b"\xc0\x18":
                        self._forward_ring(response)

    async def _hangup_outbound(self) -> None:
        """Close media and finish each hangup handshake before starting another."""
        if self._rtp_receiver is not None:
            # Stop microphone carriers before ending the call, matching the
            # app. Late TX packets must not keep the entrance audio occupied.
            await self._rtp_receiver.stop()
        for task_attr in ("_answer_task", "_ctpp_task"):
            task = getattr(self, task_attr)
            setattr(self, task_attr, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        async with self._ctpp_lock:
            client = self._client
            ctpp = client.get_channel("CTPP")
            if ctpp is None:
                return
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            entrance = self._outbound_entrance

            def next_counter() -> int:
                self._call_counter = advance_call_sequence(self._call_counter)
                return self._call_counter

            # Proven teardown (field-measured 2026-11-26/27): RELEASE
            # (0x1840/0x000E), stop-audio and stop-video, in that order.
            # The panel only advances the camera/door selector on the next
            # call_init when the previous call was released this way. The
            # base 1.5.13 sequence (CALL_END + peer renewal) keeps the call
            # state alive, so the relay never moves on the next call.
            packets = [
                encode_call_release(our_addr, entrance, next_counter()),
                encode_stop_media_during_video(our_addr, entrance, next_counter(), video=False),
                encode_stop_media_during_video(our_addr, entrance, next_counter(), video=True),
            ]
            for packet in packets:
                await client.send_binary(ctpp, packet)
                # Each transition is acknowledged separately in the app
                # capture. Sending them all at once races panel teardown.
                for _ in range(64):
                    response = await client.read_response(ctpp)
                    if len(response) >= 8 and response[:2] in (b"\x00\x18", b"\x20\x18"):
                        break
                else:
                    raise TimeoutError("No outgoing hangup acknowledgment")
            # Close the media channels only after the release reached the
            # panel, so it ends the call with its media still mapped and the
            # next call binds a fresh UDP socket.
            for name in ("RTPC", "RTPC2", "UDPM"):
                await client.close_media_channel(name)
            _LOGGER.info("Outbound call teardown sent (RELEASE + stop audio + stop video)")

    async def _cleanup(self) -> None:
        """Clean up all resources.

        Tasks are cancelled with a 2s timeout on each await. Without the
        timeout, awaiting a cancelled task stuck on a dead TCP connection can
        freeze the event loop for 30-40s (observed on Python 3.14/aarch64).
        """
        self._active = False
        self._inbound_device_rtpc = None
        self._outbound_device_rtpc = None
        self._answer_handoff = None

        for task_attr in ("_timeout_task", "_tcp_task", "_ctpp_task", "_answer_task"):
            task = getattr(self, task_attr)
            setattr(self, task_attr, None)
            if task is asyncio.current_task():
                continue
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait([task], timeout=2.0)

        receiver, self._rtp_receiver = self._rtp_receiver, None
        if receiver:
            with contextlib.suppress(Exception):
                await receiver.stop()

        if self._rtsp_server and not self._external_rtsp:
            with contextlib.suppress(Exception):
                await self._rtsp_server.stop()
            self._rtsp_server = None

        # Release our channels back to the shared client but do NOT disconnect —
        # the coordinator owns the TCP connection and other consumers (VIP
        # listener, door open, PUSH) are still using it.
        # CTPP and CSPB are only removed when this session opened them itself
        # (notifications OFF). When the coordinator opened them, they outlive
        # the video session so the VIP listener can reattach afterwards.
        client = self._client
        if client:
            for name in self._VIDEO_CHANNEL_NAMES:
                if name in ("CTPP", "CSPB") and not self._owns_ctpp:
                    continue
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(2):
                        await client.close_media_channel(name)
                client.remove_channel(name)

    @staticmethod
    async def _tcp_video_loop(
        client: IconaBridgeClient,
        rtpc2: Channel,
        receiver: RtpReceiver,
    ) -> None:
        """Read TCP RTP packets from RTPC2 and feed to receiver.

        The device sends RTP directly over TCP on the RTPC2 channel.
        The client strips the ICONA header before queuing, so the queued
        body is raw RTP starting with 0x80 (RTP version 2).
        """
        try:
            while receiver.running:
                try:
                    async with asyncio.timeout(2.0):
                        data = await client.read_response(rtpc2)
                except TimeoutError:
                    continue
                if len(data) >= 12:
                    receiver.receive_tcp_rtp(data)
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOGGER.debug("TCP video loop error", exc_info=True)

    async def _ctpp_monitor_loop(  # noqa: C901
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        call_counter: int,
        rtpc1_server_id: int,
        media_req_id: int,
    ) -> None:
        """Read and ACK incoming CTPP messages during the active video session.

        The device sends periodic 0x1840 messages throughout the call:
        - 0x0000: keepalive — ACK with bare 0x1800
        - 0x0003 / sub=0x0000: CALL_END — device lease timer expired; perform
            inline re-establishment (same TCP connection, no session restart).
        - 0x0003 / sub=0x000E: CALL_END triggered by door-open relay activation.
            PCAP-verified (camera_feed_with_open_door_local.pcap): same renewal
            sequence as the periodic CALL_END — NOT a bare ACK.
        0x1800 device ACKs are silently ignored.
        """
        monitor_started = time.monotonic()
        try:
            while self._active:
                try:
                    async with asyncio.timeout(2.0):
                        resp = await client.read_response(ctpp)
                except TimeoutError:
                    if self._recover_stalled_video(monitor_started):
                        return
                    continue
                if len(resp) < 2:
                    continue
                if await self._ack_other_connection(client, ctpp, resp, self._call_counter, our_addr, entrance_addr):
                    continue
                if len(resp) >= 8:
                    self._note(
                        "ctp_rx",
                        flags=resp[0],
                        connection=int.from_bytes(resp[2:4], "little"),
                        seq=resp[4],
                        ack=resp[5],
                        opcode=int.from_bytes(resp[8:10], "big") if len(resp) >= 10 else -1,
                    )
                if self._yield_reused_connection_to_ring(resp):
                    return
                self._note_peer_frame(resp)
                msg_type = struct.unpack_from("<H", resp, 0)[0]
                action = struct.unpack_from(">H", resp, 6)[0] if len(resp) >= 8 else 0
                if await self._handle_device_release(client, ctpp, resp, our_addr, entrance_addr):
                    continue
                if msg_type == 0x1840:
                    if action == 0x0003:
                        renewed = await self._handle_call_end(
                            client, ctpp, our_addr, entrance_addr, rtpc1_server_id, media_req_id, call_counter, resp
                        )
                        if renewed is None:
                            return
                        call_counter = renewed
                    else:
                        # Keepalive (0x0000) or any other non-CALL_END 0x1840.
                        # If answer_inbound() is draining, forward to its handoff queue
                        # so it can ACK 0x000A/0x000E with the correct transform format.
                        # Inbound events use the timestamp transform; outbound
                        # calls advance their own counter (MT-6741W verified).
                        call_counter = await self._ack_active_message(client, ctpp, our_addr, entrance_addr, resp)
                elif msg_type == 0x1860:
                    if await self._ack_registration_renewal(client, ctpp, our_addr, action):
                        continue
                    # Device 0x1860 messages during an active session (e.g.
                    # 0x000A RTPC link that _ack_device_rtpc_link missed, or
                    # other device-initiated messages) use the call's ACK regime.
                    async with self._ctpp_lock:
                        ack_ts = self._monitor_ack_timestamp(resp)
                        await client.send_binary(
                            ctpp, encode_call_response_ack(our_addr, self._call_peer_address or entrance_addr, ack_ts)
                        )
                        call_counter = self._call_counter
                    _LOGGER.debug("CTPP monitor: ACKed 0x1860/0x%04X", action)
                    if action == 0x0001:  # IN_ALERTING — a ring arrived mid-call
                        self._forward_ring(resp)
                elif msg_type == 0x1800:
                    pass  # device ACK — no response needed
                elif msg_type == 0x18C0:
                    # A new ring while this session holds CTPP. Do NOT ACK —
                    # we have no valid counter state for the new call; the
                    # device retransmits briefly then stops. Forward it so
                    # the ring event still fires (observed dropped 2026-08-27).
                    self._forward_ring(resp)
                else:
                    _LOGGER.debug(
                        "CTPP monitor: unexpected type=0x%04X (%d bytes)",
                        msg_type,
                        len(resp),
                    )
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOGGER.debug("CTPP monitor loop error", exc_info=True)

    def _set_registration_timestamp(self, timestamp: int) -> None:
        """Keep the owner synchronized when a video renewal re-registers CTPP."""
        self._registration_ack_ts = (timestamp + _CTR_INCR_BOTH) & 0xFFFFFFFF
        if self._on_ctpp_init:
            self._on_ctpp_init(timestamp)

    def _notify_call_end(self) -> None:
        """Stop advertising a live session and hand recovery to its owner."""
        self._active = False
        if self._on_call_end:
            self._on_call_end()

    async def _handle_call_end(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        rtpc1_server_id: int,
        media_req_id: int,
        call_counter: int,
        data: bytes,
    ) -> int | None:
        """Renew an established call, but never take over a rejected startup."""
        if self._starting:
            _LOGGER.info("Device ended startup before media; not attempting automatic takeover")
            return None
        self._note("call_end")
        sub = struct.unpack_from(">H", data, 8)[0] if len(data) >= 10 else 0
        _LOGGER.debug("CTPP monitor: CALL_END received (sub=0x%04X) — re-establishing", sub)
        call_end_ts = struct.unpack_from("<I", data, 2)[0] if len(data) >= 6 else 0
        try:
            async with self._ctpp_lock:
                call_counter = await self._inline_reestablish(
                    client,
                    ctpp,
                    our_addr,
                    entrance_addr,
                    rtpc1_server_id,
                    media_req_id,
                    call_counter,
                    call_end_ts=call_end_ts,
                )
                self._call_counter = call_counter
            _LOGGER.debug("CTPP monitor: re-established, lease renewed")
            # The panel re-armed its encoder on the new call; the relay may
            # have moved. Tell the owner so it fingerprints the new frames
            # instead of trusting the SSRC or the previous route.
            if self._on_media_reestablished is not None:
                with contextlib.suppress(Exception):
                    self._on_media_reestablished()
            return call_counter
        except Exception:
            _LOGGER.warning(
                "CTPP monitor: inline re-establish failed — falling back to full session restart", exc_info=True
            )
            self._notify_call_end()
            return None

    async def _ack_active_message(
        self, client: IconaBridgeClient, ctpp: Channel, our_addr: str, entrance_addr: str, data: bytes
    ) -> int:
        """Hand answer messages to the answer task, otherwise ACK the call."""
        if self._answer_handoff is not None:
            await self._answer_handoff.put(data)
            return self._call_counter
        async with self._ctpp_lock:
            await client.send_binary(
                ctpp,
                encode_call_response_ack(
                    our_addr, self._call_peer_address or entrance_addr, self._monitor_ack_timestamp(data)
                ),
            )
        return self._call_counter

    def _recover_stalled_video(self, monitor_started: float) -> bool:
        """Release a silent media session even if the device omits CALL_END."""
        receiver = self._rtp_receiver
        if self._starting or not receiver:
            return False
        timeout = VIDEO_STALL_TIMEOUT if receiver.last_video_packet_at is not None else VIDEO_READY_TIMEOUT + 2
        if time.monotonic() - (receiver.last_video_packet_at or monitor_started) < timeout:
            return False
        _LOGGER.warning("Video RTP stalled for %.0fs — restarting the media session", timeout)
        self._notify_call_end()
        return True

    async def _ack_registration_renewal(
        self, client: IconaBridgeClient, ctpp: Channel, our_addr: str, action: int
    ) -> bool:
        """Renew the CTPP registration independently of call counters."""
        if action != 0x0010 or not self._registration_ack_ts:
            return False
        async with self._ctpp_lock:
            for prefix in (0x1800, 0x1820):
                await client.send_binary(
                    ctpp,
                    encode_call_response_ack(
                        our_addr, self._config.apt_address, self._registration_ack_ts, prefix=prefix
                    ),
                )
        return True

    def _monitor_ack_timestamp(self, data: bytes) -> int:
        """Keep outbound call counters separate from inbound event timestamps.

        MT-6741W live-tested: transforming an outbound keepalive timestamp
        uses the wrong timestamp regime and the panel retries it, then stops
        media after ~32s. Its ACK must advance our own call counter instead.
        Inbound answers still require the captured device timestamp transform.
        The caller holds _ctpp_lock so door/peer messages cannot reuse a counter.
        """
        if len(data) >= 32 and int.from_bytes(data[6:8], "big") == 0:
            # Empty DATA does not consume a sequence number. Its ACK echoes
            # the peer's next expected seq without advancing either counter.
            return fin_word(int.from_bytes(data[2:6], "little"))
        if self._inbound:
            return _transform_device_ts(struct.unpack_from("<I", data, 2)[0])
        self._call_counter = advance_call_sequence(self._call_counter)
        return self._call_counter

    def _forward_ring(self, data: bytes) -> None:
        """Forward a mid-call ring to the coordinator without touching the session.

        The coordinator dedups by (entrance, ring_ts) — device retransmits of
        the same ring share ring_ts, so each ring fires at most once. The
        running session is left alone (passive behavior: video keeps flowing,
        other stations keep ringing).
        """
        if self._on_ring is None:
            return
        # Local import: vip_listener imports _transform_device_ts from this
        # module, so a top-level import here would be circular.
        from .vip_listener import CALL_TAG_FLOOR, parse_ctpp_message

        msg = parse_ctpp_message(data)
        if msg is None:
            return
        addresses = msg.get("addresses", [])
        # Same floor-door tag handling as the listener (vip_listener._caller_for)
        if msg.get("call_tag") == CALL_TAG_FLOOR and self._config.apt_address:
            entrance_addr = self._config.apt_address
        else:
            entrance_addr = addresses[0] if addresses else ""
        # DEBUG: fires once per device retransmit (~5x per ring); the
        # coordinator logs the deduped ring once at INFO.
        _LOGGER.debug(
            "Ring during active video call (entrance=%s ring_ts=0x%08X)",
            entrance_addr,
            msg["timestamp"],
        )
        try:
            self._on_ring(entrance_addr, msg["timestamp"])
        except Exception:
            _LOGGER.exception("Error in mid-call ring callback")

    async def _inline_reestablish(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        rtpc1_server_id: int,
        media_req_id: int,
        call_counter: int,
        call_end_ts: int = 0,
    ) -> int:
        """Perform inline re-establishment after CALL_END, returning updated counter.

        Full media session restart on the same TCP/CTPP connection — verified
        working in commit efc75d91 on the dedicated-connection architecture and
        confirmed to work identically on the shared-connection architecture.

        Sequence (from working reference implementation):
        1. ACK CALL_END with transform(device_ts) — PCAP-verified format
        2. CTPP init + ACK pair (resets device-side session state)
        3. New call_init + codec exchange (reuse existing RTPC channels)
        4. RTPC_LINK + VIDEO_CONFIG
        5. Wait for device RTPC, ACK its link
        6. Extended initial peer/accept — enable audio on the new call
        7. Replace the microphone sender and drain stale RTSP queues
        """
        apt_addr = our_addr[:-1]
        apt_sub = int(our_addr[-1])
        if self._rtsp_server:
            # Keep sending RTSP audio silence during the signaling gap so
            # go2rtc does not time out while the device renews its media lease.
            self._rtsp_server.mark_not_ready()

        # 1. ACK CALL_END — use transform(device_ts) per PCAP; fall back to
        # counter increment if caller did not provide the device timestamp.
        ack_ts = ack_word(call_end_ts) if call_end_ts else (call_counter + _CTR_INCR_BYTE5) & 0xFFFFFFFF
        await client.send_binary(
            ctpp,
            encode_call_response_ack(our_addr, entrance_addr, ack_ts),
        )

        # 2. CTPP init + ACK pair
        init_ts = self._ts()
        self._set_registration_timestamp(init_ts)
        await ctpp_init_sequence(
            client,
            ctpp,
            apt_addr,
            apt_sub,
            our_addr,
            init_ts,
            response_timeout=VIDEO_RESPONSE_TIMEOUT,
        )

        # 3. Placeholder for device's new RTPC channel
        device_rtpc = client.register_placeholder_channel("RTPC_DEVICE_REEST")

        # 4. Call init + codec ACK + codec exchange (resets call counter to new ts)
        call_ts = (init_ts + 1) & 0xFFFFFFFF
        call_counter = call_ts
        await client.send_binary(ctpp, encode_call_init(our_addr, entrance_addr, call_ts))
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(VIDEO_RESPONSE_TIMEOUT):
                await self._read_call_response(client, ctpp, our_addr, entrance_addr, call_counter)
        call_counter = advance_call_sequence(call_counter)
        await client.send_binary(ctpp, encode_call_ack(our_addr, entrance_addr, call_counter))
        call_counter = await self._run_codec_exchange(client, ctpp, our_addr, entrance_addr, call_counter)

        # 5. RTPC_LINK + VIDEO_CONFIG (reuse existing RTPC channels)
        await client.send_binary(
            ctpp,
            encode_rtpc_link(our_addr, entrance_addr, rtpc1_server_id, call_counter),
        )
        call_counter = advance_call_sequence(call_counter)
        await client.send_binary(
            ctpp,
            self._encode_video_config(our_addr, entrance_addr, media_req_id, call_counter),
        )

        # 6. Wait for device RTPC and ACK its link
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(device_rtpc.open_event.wait(), timeout=VIDEO_RESPONSE_TIMEOUT)
        call_counter = await self._ack_device_rtpc_link(client, ctpp, our_addr, entrance_addr, call_counter)

        # A new call needs an initial audio peer, just as manual self-view
        # does. The app's 0x1860/flag=0 peer belongs to hangup, not answer.
        if self._audio_requested:
            call_counter = await self._enable_call_audio(
                client, ctpp, our_addr, entrance_addr, rtpc1_server_id, call_counter
            )
        else:
            call_counter = await self._send_initial_acceptance(ctpp, our_addr, entrance_addr, call_counter)
        self.renewal_count = getattr(self, "renewal_count", 0) + 1
        self._note("renewed", audio_handle=rtpc1_server_id, video_handle=media_req_id)
        self._outbound_device_rtpc = device_rtpc
        if self._audio_requested:
            self._start_outbound_audio()

        # 9. Drain stale RTSP queues while keeping RTP seq/ts monotonic
        if self._rtsp_server:
            self._rtsp_server.reset()
            self._rtsp_server.mark_ready()

        _LOGGER.debug("Re-establish: done, counter=0x%08X", call_counter)
        return call_counter

    async def _send_initial_acceptance(self, ctpp: Channel, our_addr: str, entrance: str, counter: int) -> int:
        """Keep the selector/6701W ZERO out of the 6741W manual-audio flow."""
        if self._protocol_profile == "6741w" and not self._selector_handshake:
            return counter
        counter = advance_call_sequence(counter)
        await self._client.send_binary(ctpp, encode_call_response_ack(our_addr, entrance, counter, prefix=0x1840))
        _LOGGER.debug("Sent selector/6701W initial ZERO, counter=0x%08X", counter)
        return counter

    @property
    def entrance_address(self) -> str:
        return self._outbound_entrance

    async def async_enable_manual_audio(self) -> None:
        """Upgrade a video-only owned view without opening a different call."""
        if self._inbound or self._audio_requested:
            return
        ctpp = self._client.get_channel("CTPP")
        if not self._active or ctpp is None:
            raise VideoCallError(translation_domain=DOMAIN, translation_key="video_call_failed")
        async with self._ctpp_lock:
            if self._audio_requested:
                return
            self._audio_requested = True
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            self._call_counter = await self._enable_call_audio(
                self._client, ctpp, our_addr, self._outbound_entrance, self._rtpc1_server_id, self._call_counter
            )
        self._start_outbound_audio()

    async def _run_answer_sequence(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        apt_addr: str,
        call_counter: int,
        audio_req_id: int,
    ) -> None:
        """Run answer sequence as a background task (fire-and-forget)."""
        try:
            await self._send_answer_sequence(
                client,
                ctpp,
                our_addr,
                entrance_addr,
                apt_addr,
                call_counter,
                audio_req_id,
            )
        except Exception:
            _LOGGER.warning("Answer sequence failed — continuing with video only", exc_info=True)

    async def _send_answer_sequence(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        apt_addr: str,
        call_counter: int,
        audio_req_id: int,
    ) -> None:
        """Send peer/accept (0x1840/0x0070) to signal "call answered".

        The MT-6741W app's manual-view capture uses a 48-byte peer directed
        to the entrance, with two padding bytes before the separator. This
        enables PCMA listening and speaking without a doorbell ring.

        Uses _ctpp_lock and self._call_counter (not the stale call_counter
        parameter) so the counter is in sync with keepalive ACKs that
        _ctpp_monitor_loop may have sent during the 6s readiness wait.
        """
        async with self._ctpp_lock:
            self._call_counter = await self._enable_call_audio(
                client, ctpp, our_addr, entrance_addr, audio_req_id, self._call_counter
            )
        self._start_outbound_audio()
        _LOGGER.info("Answer peer/accept (0x70) sent")

    def _note(self, event: str, **fields: int | str) -> None:
        """Keep bounded protocol metadata, never credentials, media or addresses."""
        trace = getattr(self, "_trace", None)
        if trace is not None:
            trace.append({"at": round(time.monotonic() - self._trace_started, 3), "event": event, **fields})

    @property
    def protocol_trace(self) -> list[dict[str, int | float | str]]:
        """Return a snapshot for diagnostics."""
        return list(self._trace)

    async def _enable_call_audio(
        self,
        client: IconaBridgeClient,
        ctpp: Channel,
        our_addr: str,
        entrance_addr: str,
        audio_handle: int,
        counter: int,
    ) -> int:
        """Enable voice and re-offer audio on its current RTPC handle.

        Preserve the captured 6741W peer/address format. The follow-up
        MEDIAREQ is shared by the independent client implementations.
        The caller holds the CTPP lock; video handles must not be used here.
        """
        counter = advance_call_sequence(counter)
        await client.send_binary(ctpp, encode_answer_peer(our_addr, entrance_addr, counter, extended=True))
        self._audio_voice_sent = True
        counter = advance_call_sequence(counter)
        await client.send_binary(ctpp, encode_rtpc_link(our_addr, entrance_addr, audio_handle, counter))
        self.audio_enable_count = getattr(self, "audio_enable_count", 0) + 1
        self._note("audio_enabled", audio_handle=audio_handle)
        return counter

    def _start_outbound_audio(self) -> None:
        """Connect RTSP microphone frames to the panel's current RTPC channel."""
        receiver = self._rtp_receiver
        device_rtpc = self._outbound_device_rtpc
        if receiver is None or device_rtpc is None or not device_rtpc.is_open:
            return
        self._device_rtpc_req_id = device_rtpc.server_channel_id
        if self._rtsp_server:
            receiver.attach_backchannel_queue(self._rtsp_server.backchannel_queue)

        async def tcp_send(body: bytes) -> None:
            await self._client.send_binary(device_rtpc, body)

        receiver.start_audio_sender(
            self._device_rtpc_req_id,
            tcp_send=tcp_send if receiver.tcp_media_packet_count else None,
            restart=True,
        )

    async def start_inbound(self, entrance_addr: str, ring_ts: int, renewal_ack_ts: int = 0) -> RtpReceiver:  # noqa: C901
        """Execute the passive inbound setup sequence (PCAP2-verified, steps 1-12).

        Called when the device initiates a ring (PREFIX_CALL_INIT). Establishes
        the media path and starts video WITHOUT signaling the call as answered.
        Other phones remain ringing. Call answer_inbound() to actually answer.
        """
        self._inbound = True
        self.ring_identity = (entrance_addr, ring_ts)
        self._outbound_entrance = entrance_addr
        self._call_peer_address = self._config.apt_address if self._inbound else entrance_addr
        self._registration_ack_ts = renewal_ack_ts
        client = self._client
        opening: list[asyncio.Task[Channel]] = []
        try:
            apt_addr = self._config.apt_address
            apt_sub = self._config.apt_subaddress
            our_addr = f"{apt_addr}{apt_sub}"
            # All inbound CTPP messages use our_base_addr as callee (PCAP2-verified).
            our_base_addr = apt_addr

            # Derive fresh_ts from ring_ts via device's proprietary transform (PCAP2-verified).
            _rb = bytearray(struct.pack("<I", ring_ts))
            _rb[0] |= 0x80
            _rb[2], _rb[3] = _rb[3], (_rb[2] + 1) & 0xFF
            fresh_ts = struct.unpack("<I", bytes(_rb))[0]

            ctpp = client.get_channel("CTPP")
            if ctpp is None:
                raise VideoCallError(
                    translation_domain=DOMAIN,
                    translation_key="video_call_failed",
                )

            self._inbound = True
            self._inbound_device_rtpc = client.register_placeholder_channel("RTPC_DEVICE")

            # Step 1: ACK ring with fresh_ts
            await client.send_binary(ctpp, encode_call_response_ack(our_addr, our_base_addr, fresh_ts))

            # The MT-6741W official app uses codec flags 0x27 on incoming
            # calls too (both real calls captured on 2026-11-01).
            # Steps 2-4 burst: RTPC OPEN + UDPM OPEN + codec ACK within 8ms.
            # PCAP shows all three sent before device ACKs any channel; codec ACK
            # must arrive while channels are still in flight or device ignores it.
            # Capabilities: 0x27 is what the Comelit app and homebridge-comelit-doorbell
            # send on a ring (captured 2026-11-24); 0x07 came from an older capture.
            codec_ack = encode_call_ack(our_addr, our_base_addr, fresh_ts, codec_param=0x27)
            self._peer_ack = (((ring_ts >> 16) & 0xFF) + 1) & 0xFF
            rtpc1_task = asyncio.create_task(client.open_channel("RTPC", ChannelType.UAUT, trailing_byte=1))
            opening.append(rtpc1_task)
            await asyncio.sleep(0)
            udpm_task = asyncio.create_task(client.open_channel("UDPM", ChannelType.UAUT, trailing_byte=1))
            opening.append(udpm_task)
            await asyncio.sleep(0)
            await client.send_binary(ctpp, codec_ack)

            rtpc1 = await rtpc1_task
            udpm = await udpm_task
            udpm_token = 0
            if len(udpm.open_response_body) >= 18:
                udpm_token = struct.unpack_from("<H", udpm.open_response_body, 16)[0]

            # Step 5: RTP receiver (UDP control + keepalive; media_req_id set after RTPC2)
            control_req_id = udpm.server_channel_id
            receiver = RtpReceiver(
                client.host,
                client.port,
                control_req_id=control_req_id,
                media_req_id=0,
                udpm_token=udpm_token,
            )
            self._rtp_receiver = receiver
            # MT-6741W also sends inbound audio over UDP on RTPC1. Register
            # its ID separately from RTPC2 so those packets are not discarded.
            receiver.set_audio_req_id(rtpc1.server_channel_id)
            if self._rtsp_server and self._external_rtsp:
                self._rtsp_server.reset()
                rtsp_server = self._rtsp_server
            else:
                rtsp_server = self._rtsp_server = LocalRtspServer()
                await rtsp_server.start()
            receiver.attach_rtsp_queues(
                rtsp_server.nal_queue,
                rtsp_server.audio_queue,
                rtp_queue=rtsp_server.rtp_queue,
            )
            await receiver.start_control()
            receiver.start_keepalive()

            # Step 6: Wait for device response bundle (drain until non-ring response).
            # Device sends 0x18C0/0x0029 retransmits; ACK them with fresh_ts.
            try:
                async with asyncio.timeout(10.0):
                    while True:
                        data = await ctpp.response_queue.get()
                        if len(data) < 2:
                            continue
                        self._note_peer_frame(data)
                        msg_type = struct.unpack_from("<H", data, 0)[0]
                        action = struct.unpack_from(">H", data, 6)[0] if len(data) >= 8 else 0
                        if msg_type == 0x18C0 and action == 0x0029:
                            await client.send_binary(ctpp, encode_call_response_ack(our_addr, our_base_addr, fresh_ts))
                            continue
                        if msg_type == 0x1860 and action == 0x0010 and renewal_ack_ts:
                            await client.send_binary(
                                ctpp, encode_call_response_ack(our_addr, our_base_addr, renewal_ack_ts)
                            )
                            await client.send_binary(
                                ctpp, encode_call_response_ack(our_addr, our_base_addr, renewal_ack_ts, prefix=0x1820)
                            )
                            continue
                        if msg_type != 0x18C0:
                            break
            except TimeoutError:
                _LOGGER.warning("start_inbound: no device bundle within 10s — proceeding")

            # Drain any remaining bundle messages before sending ACK2
            await asyncio.sleep(0.05)
            while not ctpp.response_queue.empty():
                try:
                    _fd = ctpp.response_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if renewal_ack_ts and len(_fd) >= 8:
                    _ft = struct.unpack_from("<H", _fd, 0)[0]
                    _fa = struct.unpack_from(">H", _fd, 6)[0]
                    if _ft == 0x1860 and _fa == 0x0010:
                        await client.send_binary(
                            ctpp, encode_call_response_ack(our_addr, our_base_addr, renewal_ack_ts)
                        )
                        await client.send_binary(
                            ctpp, encode_call_response_ack(our_addr, our_base_addr, renewal_ack_ts, prefix=0x1820)
                        )

            # Step 7: ACK2 (fresh_ts + B5) + RTPC2 open simultaneously (PCAP2-verified)
            call_counter = (fresh_ts + _CTR_INCR_BYTE5) & 0xFFFFFFFF
            await client.send_binary(ctpp, encode_call_response_ack(our_addr, our_base_addr, call_counter))
            rtpc2_task = asyncio.create_task(
                client.open_channel("RTPC2", ChannelType.UAUT, trailing_byte=1, wire_name="RTPC")
            )
            opening.append(rtpc2_task)
            await asyncio.sleep(0)

            # Step 8: Codec ACK retransmit using same counter as ACK2 (PCAP2-verified)
            await client.send_binary(ctpp, encode_call_ack(our_addr, our_base_addr, call_counter, codec_param=0x27))

            rtpc2 = await rtpc2_task
            media_req_id = rtpc2.server_channel_id
            receiver.set_media_req_id(media_req_id)
            await receiver.start_media()

            # Consume TCP media as soon as RTPC2 opens, including the first
            # SPS/PPS/IDR burst during video configuration and its 3s retransmit.
            self._tcp_task = asyncio.create_task(self._tcp_inbound_media_router(client, rtpc1, rtpc2, receiver))
            await asyncio.sleep(0)

            # Step 9: RTPC2-ready (+B4) — purpose unknown; required by device (PCAP2)
            call_counter = (call_counter + _CTR_INCR_BYTE4) & 0xFFFFFFFF
            await client.send_binary(ctpp, encode_rtpc2_ready(our_addr, our_base_addr, call_counter))

            # Step 10: RTPC link (+B4)
            call_counter = (call_counter + _CTR_INCR_BYTE4) & 0xFFFFFFFF
            await client.send_binary(
                ctpp, encode_rtpc_link(our_addr, our_base_addr, rtpc1.server_channel_id, call_counter)
            )

            # Steps 11-12: Selected video profile + 3s retransmit.
            call_counter = (call_counter + _CTR_INCR_BYTE4) & 0xFFFFFFFF
            vid_cfg = self._encode_video_config(our_addr, our_base_addr, media_req_id, call_counter, inbound=True)
            await client.send_binary(ctpp, vid_cfg)
            await asyncio.sleep(3.0)
            call_counter = (call_counter + _CTR_INCR_BYTE4) & 0xFFFFFFFF
            await client.send_binary(
                ctpp,
                self._encode_video_config(our_addr, our_base_addr, media_req_id, call_counter, inbound=True),
            )
            await asyncio.sleep(0.4)

            # Steps 13-17 (peer, call_accepted, drain, device RTPC, audio) are deferred
            # to answer_inbound() — called explicitly when the user presses "Answer".
            # This keeps the call passive (other phones still ring) until the user decides.

            self._call_counter = call_counter
            self._ctpp_task = asyncio.create_task(
                self._ctpp_monitor_loop(
                    client,
                    ctpp,
                    our_addr,
                    our_base_addr,
                    call_counter,
                    rtpc1.server_channel_id,
                    media_req_id,
                )
            )
            self._active = True

            try:
                async with asyncio.timeout(VIDEO_READY_TIMEOUT):
                    await receiver.wait_for_first_video()
                _LOGGER.info("Inbound video ready (passive): our_addr=%s entrance=%s", our_addr, entrance_addr)
            except TimeoutError:
                _LOGGER.warning(
                    "start_inbound: no video within %.1fs — signaling succeeded but device not sending RTP",
                    VIDEO_READY_TIMEOUT,
                )

            if self._auto_timeout:
                self._timeout_task = asyncio.create_task(self._auto_timeout_loop())

            return receiver

        except asyncio.CancelledError:
            await self._cancel_channel_opens(opening)
            await self._cleanup()
            raise
        except Exception as e:
            await self._cancel_channel_opens(opening)
            await self._cleanup()
            raise VideoCallError(
                translation_domain=DOMAIN,
                translation_key="video_call_failed",
            ) from e

    @staticmethod
    async def _cancel_channel_opens(tasks: list[asyncio.Task[Channel]]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            done, _ = await asyncio.wait(tasks, timeout=2)
            for task in done:
                if not task.cancelled():
                    task.exception()

    async def _handle_device_release(
        self, client: IconaBridgeClient, ctpp: Channel, resp: bytes, our_addr: str, entrance_addr: str
    ) -> bool:
        """Handle an explicit device RELEASE once, for incoming and manual calls.

        Cause 10: another receiver answered; 0: the caller left or it timed out.
        """
        if len(resp) < 8 or resp[1] != 0x18 or not self._same_call_connection(resp, self._call_counter):
            return False
        empty_fin = resp[0] == 0x20 and resp[6:8] == b"\x00\x00"
        release = len(resp) >= 11 and resp[0] in (0x40, 0x60) and resp[6:10] == b"\x00\x03\x00\x0e"
        if not (empty_fin or release):
            return False
        cause = 0 if empty_fin else resp[10]
        peer_word = int.from_bytes(resp[2:6], "little")
        ack_ts = fin_word(peer_word) if empty_fin else ack_word(peer_word)
        first = not self._release_noticed
        self._release_noticed = True
        self.release_cause = cause
        self._active = False
        try:
            await client.send_binary(
                ctpp, encode_call_response_ack(our_addr, self._call_peer_address or entrance_addr, ack_ts)
            )
        finally:
            if first:
                _LOGGER.info("Call released by the device (cause %d)", cause)
                self._note("device_release", cause=cause)
                if self._on_release:
                    self._on_release(cause)
        return True

    def _yield_reused_connection_to_ring(self, data: bytes) -> bool:
        """A new invitation can displace our own call's id; never FIN it."""
        if self._inbound or not self._same_call_connection(data, self._call_counter):
            return False
        try:
            packet = parse_ctp_packet(data)
        except ValueError:
            return False
        if not packet.is_syn or packet.opcode != OP_INVITE:
            return False
        try:
            _, destination, _, _ = parse_invite(packet.body)
        except ValueError:
            return False
        if destination not in (self._config.apt_address, f"{self._config.apt_address}{self._config.apt_subaddress}"):
            return False
        self._active = False
        self._release_noticed = True
        self._forward_ring(data)
        if self._on_release:
            self._on_release(0)
        return True

    def _note_peer_frame(self, data: bytes) -> None:
        """Track the device's sequence on the ring's connection (for our ack byte)."""
        with contextlib.suppress(ValueError):
            peer = parse_ctp_packet(data).source
            local = f"{self._config.apt_address}{self._config.apt_subaddress}"
            if peer and peer != local:
                self._call_peer_address = peer
        # DATA / DATA+FIN only (a SYN is a new ring on another connection),
        # and only frames that carry data consume a sequence number.
        if len(data) >= 8 and data[1] == 0x18 and data[0] in (0x40, 0x60) and struct.unpack_from(">H", data, 6)[0]:
            self._peer_ack = (data[4] + 1) & 0xFF

    def _next_counter(self) -> int:
        """Advance our seq (byte 4) and stamp the device's expected ack (byte 5)."""
        counter = advance_call_sequence(self._call_counter)
        if self._peer_ack is not None:
            counter = (counter & 0x00FFFFFF) | (self._peer_ack << 24)
        self._call_counter = counter
        return counter

    async def _drain_answer_reply(self, ctpp: Channel, our_addr: str, our_base: str, need_both: bool) -> bool:
        """ACK the device's reply to our answer; True once any of it arrived.

        ACK every DATA frame routed here, including pending setup retransmits.
        The panel cannot advance to its audio request until its previous DATA
        is acknowledged. Only its audio media request (body length 0x000A)
        or VOICESTATUS (0x000E) confirms the answer. ``need_both`` waits for
        both; otherwise the first one is enough.
        """
        if self._answer_handoff is None:
            return False
        seen: set[int] = set()
        deadline = asyncio.get_running_loop().time() + VIDEO_RESPONSE_TIMEOUT
        while len(seen) < (2 if need_both else 1):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                data = await asyncio.wait_for(self._answer_handoff.get(), timeout=remaining)
            except TimeoutError:
                break
            if len(data) < 8:
                continue
            msg_type = struct.unpack_from("<H", data, 0)[0]
            action = struct.unpack_from(">H", data, 6)[0]
            if msg_type == 0x1840:
                dev_ts = struct.unpack_from("<I", data, 2)[0]
                async with self._ctpp_lock:
                    await self._client.send_binary(
                        ctpp,
                        encode_call_response_ack(our_addr, our_base, _transform_device_ts(dev_ts)),
                    )
                if action in (0x000A, 0x000E):
                    seen.add(action)
        return bool(seen)

    async def answer_inbound(self, wait_audio: bool = True) -> bool:
        """Answer an active passive inbound call; return True if the device accepted.

        Sends SETUP_ACK (``000c000000000000``) on the ring's connection — the
        answer homebridge-comelit-doorbell sends and the panel accepts — then
        drains and ACKs the device's reply (its audio media request, body length
        0x000A, and VOICESTATUS, 0x000E); either arriving means accepted.
        With ``wait_audio`` it then waits for the device RTPC channel and starts
        the audio sender; the door path skips that wait.

        Must be called after start_inbound() has returned with video flowing.
        """
        if not self._active or not self._rtp_receiver:
            _LOGGER.warning("answer_inbound: no active inbound session — cannot answer")
            return False
        if self._device_rtpc_req_id:
            return True  # already answered
        ctpp = self._client.get_channel("CTPP")
        if ctpp is None:
            _LOGGER.warning("answer_inbound: CTPP channel not found")
            return False
        our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
        our_base = self._config.apt_address

        # Set handoff queue BEFORE sending peer+call_accepted so the CTPP
        # monitor routes any 0x1840 messages (including 0x000A/0x000E) here
        # instead of ACKing them itself.  Cleared in the finally block.
        self._answer_handoff = asyncio.Queue()
        try:
            async with self._ctpp_lock:
                encoder = encode_call_accepted if self._protocol_profile == "6741w" else encode_setup_ack
                await self._client.send_binary(ctpp, encoder(our_addr, our_base, self._next_counter()))
            _LOGGER.info("Answer: SETUP_ACK sent (counter=0x%08X)", self._call_counter)

            accepted = await self._drain_answer_reply(ctpp, our_addr, our_base, need_both=False)
        finally:
            await self._release_answer_handoff(ctpp, our_addr, our_base)

        self._answer_accepted = bool(accepted)
        if not accepted:
            _LOGGER.warning("answer_inbound: the device did not acknowledge the answer")
            return False
        if not wait_audio:
            return accepted

        if self._inbound_device_rtpc is not None:
            try:
                await asyncio.wait_for(self._inbound_device_rtpc.open_event.wait(), timeout=VIDEO_RESPONSE_TIMEOUT)
                self._device_rtpc_req_id = self._inbound_device_rtpc.server_channel_id
                _LOGGER.debug("Answer: device RTPC=0x%04X", self._device_rtpc_req_id)
            except TimeoutError:
                _LOGGER.warning("answer_inbound: device RTPC not opened within timeout — audio unavailable")
                raise VideoCallError(
                    translation_domain=DOMAIN,
                    translation_key="video_call_failed",
                ) from None

        if self._rtp_receiver and self._device_rtpc_req_id:
            # TCP TX path for TCP-media sessions: frames go out on the
            # device's own RTPC channel (send_binary frames them with the
            # same req_id the UDP path stamps into its ICONA header).
            device_rtpc = self._inbound_device_rtpc
            client = self._client
            tcp_send = None
            if device_rtpc is not None:

                async def tcp_send(body: bytes) -> None:
                    await client.send_binary(device_rtpc, body)

            self._rtp_receiver.start_audio_sender(self._device_rtpc_req_id, tcp_send=tcp_send)
            _LOGGER.info("Inbound answered — audio started (req_id=0x%04X)", self._device_rtpc_req_id)
        return accepted

    async def _release_answer_handoff(self, ctpp: Channel, our_addr: str, our_base: str) -> None:
        """Return new events to the monitor, preserving an already queued peer."""
        pending_answer_events = self._answer_handoff
        self._answer_handoff = None
        # A peer may share the receive burst containing the link. Clear the
        # handoff before awaiting any send, so new arrivals cannot get lost.
        while pending_answer_events is not None and not pending_answer_events.empty():
            pending = pending_answer_events.get_nowait()
            if len(pending) >= 8 and pending[:2] in (b"\x40\x18", b"\x60\x18"):
                timestamp = _transform_device_ts(struct.unpack_from("<I", pending, 2)[0])
                async with self._ctpp_lock:
                    await self._client.send_binary(ctpp, encode_call_response_ack(our_addr, our_base, timestamp))

    @staticmethod
    async def _tcp_inbound_media_router(
        client: IconaBridgeClient,
        rtpc1: Channel,
        rtpc2: Channel,
        receiver: RtpReceiver,
    ) -> None:
        """Route TCP RTP from RTPC1 (audio) and RTPC2 (video) into receiver.

        Both tracks may arrive over TCP; the UDP receiver also accepts them.
        The client strips the ICONA header, so queued data is raw RTP.
        """
        try:
            while receiver.running:
                for ch in (rtpc1, rtpc2):
                    try:
                        data = ch.response_queue.get_nowait()
                        if len(data) >= 12:
                            receiver.receive_tcp_rtp(data, handle=ch.server_channel_id)
                    except asyncio.QueueEmpty:
                        pass
                await asyncio.sleep(0.001)
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOGGER.debug("TCP inbound media router error", exc_info=True)

    async def _auto_timeout_loop(self) -> None:
        """Expire unattended calls without tearing down an active viewer."""
        try:
            while self._active:
                await asyncio.sleep(VIDEO_SESSION_TIMEOUT)
                if not self._active:
                    return
                if (
                    (not self._inbound or self._device_rtpc_req_id)
                    and self._rtsp_server
                    and self._rtsp_server.client_count > 0
                ):
                    _LOGGER.debug("Call watchdog retained a watched active session")
                    continue
                _LOGGER.info("Unattended video session timed out after %ds", VIDEO_SESSION_TIMEOUT)
                await self.stop(reason="timeout")
                if self._on_timeout:
                    self._on_timeout()
                return
        except asyncio.CancelledError:
            pass
