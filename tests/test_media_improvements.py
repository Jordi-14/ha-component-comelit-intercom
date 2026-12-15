"""Capture-derived event regression and media protocol/ownership improvements."""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.coordinator import ComelitLocalCoordinator
from custom_components.comelit_intercom.ctp import parse_ctp_packet
from custom_components.comelit_intercom.models import DeviceConfig
from custom_components.comelit_intercom.protocol import advance_call_sequence
from custom_components.comelit_intercom.rtp_packet import parse_rtp_packet
from custom_components.comelit_intercom.rtp_receiver import RtpReceiver
from custom_components.comelit_intercom.video_call import VideoCallSession
from custom_components.comelit_intercom.vip_listener import VipEventListener


def audio(seq=1, ssrc=42, first=0x80, payload=b"\xd5" * 160):
    return struct.pack("!BBHII", first, 8, seq, seq * 160, ssrc) + payload


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [0, 8])
async def test_release_is_never_a_relay_event(cause):
    client = MagicMock(send_binary=AsyncMock())
    callback = MagicMock()
    listener = VipEventListener(client, DeviceConfig(apt_address="SB000004", apt_subaddress=2), callback, 0x12000000)
    # Capture-derived refusal framing; the cause is a byte, followed by padding.
    frame = (
        bytes.fromhex("601882d56aee0003000e")
        + bytes([cause, 0])
        + bytes.fromhex("ffffffff5342313030303031000053423030303030343200")
    )
    await listener._process_message(frame)
    callback.assert_not_called()
    client.send_binary.assert_not_awaited()
    assert listener.last_message_at is not None
    assert listener.last_release_cause == cause


def test_sequence_wrap_does_not_consume_ack():
    assert advance_call_sequence(0x12FF82AB) == 0x120082AB


@pytest.mark.asyncio
async def test_audio_reoffer_uses_audio_handle_and_wraps_sequence():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001", apt_subaddress=1))
    session._call_counter = 0x01FF82AB
    with patch.object(session, "_start_outbound_audio"):
        await session._send_answer_sequence(client, MagicMock(), "SB0000011", "SB100001", "SB000001", 0, 0x1234)
    packets = [parse_ctp_packet(c.args[1]) for c in client.send_binary.await_args_list]
    assert [p.opcode for p in packets] == [0x70, 0x11]
    assert [p.sequence for p in packets] == [0, 1]
    assert [p.acknowledgement for p in packets] == [1, 1]
    assert struct.unpack_from("<H", packets[-1].body, 8)[0] == 0x1234
    assert session.audio_enable_count == 1


@pytest.mark.asyncio
async def test_renewal_reoffers_audio_after_voice():
    event = asyncio.Event()
    event.set()
    client = MagicMock(send_binary=AsyncMock(), read_response=AsyncMock(return_value=b""))
    client.register_placeholder_channel.return_value = SimpleNamespace(open_event=event, server_channel_id=0x5555)
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001", apt_subaddress=1))
    with (
        patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", new=AsyncMock()),
        patch.object(session, "_run_codec_exchange", new=AsyncMock(return_value=0x100082AB)),
        patch.object(session, "_ack_device_rtpc_link", new=AsyncMock(return_value=0x100282AB)),
        patch.object(session, "_start_outbound_audio"),
    ):
        await session._inline_reestablish(client, MagicMock(), "SB0000011", "SB100001", 0x1111, 0x2222, 0)
    packets = [parse_ctp_packet(c.args[1]) for c in client.send_binary.await_args_list]
    assert [p.opcode for p in packets[-2:]] == [0x70, 0x11]
    assert struct.unpack_from("<H", packets[-1].body, 8)[0] == 0x1111
    assert session.renewal_count == 1


def test_rtp_optional_headers_are_not_audio():
    prefix = struct.pack("!BBHII", 0xB1, 8, 1, 160, 42)
    # One CSRC, one 32-bit extension word, then 3 bytes of padding.
    raw = prefix + b"\x00" * 4 + b"\xbe\xde\x00\x01" + b"meta" + b"audio" + b"\x00\x00\x03"
    packet = parse_rtp_packet(raw)
    assert packet is not None and packet.payload == b"audio"
    assert parse_rtp_packet(raw[:19]) is None
    assert parse_rtp_packet(audio(first=0xA0, payload=b"\x00")) is None
    assert parse_rtp_packet(b"\x80\xc8" + b"\x00" * 20) is None


def test_unknown_handles_and_audio_freshness_are_distinct():
    receiver = RtpReceiver("127.0.0.1", media_req_id=0x10)
    receiver.set_audio_req_id(0x11)
    payload = audio()

    def udp(handle):
        return struct.pack("<2sHH2s", b"\x00\x06", len(payload), handle, b"\x00\x00") + payload

    receiver._on_udp_packet(udp(0x99))
    assert receiver.last_audio_packet_at is None
    assert receiver.discarded_handles == {"0x0099": 1}
    receiver._on_udp_packet(udp(0x11))
    assert receiver._audio_packet_count == 1
    assert receiver.last_audio_packet_at is not None and receiver.audio_ssrc == 42
    assert receiver.raw_udp_packets == 2


def test_audio_sequence_stats_wrap_and_ssrc_change():
    receiver = RtpReceiver("127.0.0.1")
    for seq in [65535, 0, 2, 2, 1]:
        receiver.receive_tcp_rtp(audio(seq), handle=0x10)
    assert (receiver.audio_lost_packets, receiver.audio_duplicate_packets, receiver.audio_reordered_packets) == (
        1,
        1,
        1,
    )
    receiver.receive_tcp_rtp(audio(100, ssrc=43))
    assert receiver.audio_lost_packets == 1


@pytest.mark.asyncio
async def test_first_audio_packet_has_marker():
    receiver = RtpReceiver("127.0.0.1")
    receiver._running = True
    sent = []

    def send(data):
        sent.append(data)
        if len(sent) == 2:
            receiver._running = False

    receiver._transport = MagicMock(sendto=send)
    with patch("custom_components.comelit_intercom.rtp_receiver.asyncio.sleep", new=AsyncMock()):
        await receiver._audio_send_loop(0x10)
    assert sent[0][9] == 0x88 and sent[1][9] == 0x08


@pytest.mark.asyncio
async def test_recovery_budget_stops_repeated_calls():
    coordinator = object.__new__(ComelitLocalCoordinator)
    coordinator._rtsp_server = SimpleNamespace(client_count=1)
    coordinator._video_session = None
    coordinator._pending_inbound_ring = None
    coordinator._config = None
    coordinator._media_recovery_attempts = [100, 110, 120]
    coordinator.async_start_video = AsyncMock()
    coordinator.async_stop_video = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=130):
        await coordinator._auto_restart_video()
    coordinator.async_start_video.assert_not_awaited()
    coordinator.async_stop_video.assert_awaited_once()


def test_stale_media_completion_cannot_restart_a_new_call():
    coordinator = object.__new__(ComelitLocalCoordinator)
    coordinator._video_session = object()
    coordinator.config_entry = MagicMock()
    coordinator._on_video_call_end(object())
    coordinator.config_entry.async_create_background_task.assert_not_called()


def test_unread_media_is_visible_in_channel_diagnostics():
    from custom_components.comelit_intercom.channels import Channel, ChannelType
    from custom_components.comelit_intercom.client import IconaBridgeClient

    client = IconaBridgeClient("127.0.0.1")
    client._channels["RTPC_DEVICE_REEST"] = Channel(
        "RTPC_DEVICE_REEST", ChannelType.UAUT, 1, server_channel_id=0x1234, is_open=True
    )
    client._dispatch(0x1234, audio())
    assert client.channel_diagnostics["RTPC_DEVICE_REEST"]["queued_frames"] == 1
    assert client.channel_diagnostics["RTPC_DEVICE_REEST"]["received_frames"] == 1
    client._dispatch(0x9999, audio())
    assert client.unrouted_binary_frames == 1


@pytest.mark.asyncio
async def test_audio_reoffer_can_be_disabled_for_comparison():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001", apt_subaddress=1), audio_reoffer=False)
    session._call_counter = 0x010082AB
    with patch.object(session, "_start_outbound_audio"):
        await session._send_answer_sequence(client, MagicMock(), "SB0000011", "SB100001", "SB000001", 0, 0x1234)
    assert client.send_binary.await_count == 1
    assert parse_ctp_packet(client.send_binary.await_args.args[1]).opcode == 0x70


def test_protocol_trace_contains_metadata_without_payload_or_addresses():
    from custom_components.comelit_intercom.channels import Channel, ChannelType
    from custom_components.comelit_intercom.client import IconaBridgeClient

    client = IconaBridgeClient("127.0.0.1")
    client._channels["CTPP"] = Channel("CTPP", ChannelType.CTPP, 1, server_channel_id=0x1234, is_open=True)
    client._dispatch(0x1234, bytes.fromhex("601882d56aee0003000e0800ffffffff5342313030303031000053423030303030343200"))
    assert client.protocol_trace[-1]["opcode"] == 0xE
    assert client.protocol_trace[-1]["cause"] == 8
    assert "SB100001" not in str(client.protocol_trace)
