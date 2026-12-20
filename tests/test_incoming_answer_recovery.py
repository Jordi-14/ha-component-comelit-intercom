"""An incoming panel must finish setup before it can reply to Answer."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.channels import Channel, ChannelType
from custom_components.comelit_intercom.ctp import build_ctp_packet, parse_ctp_packet
from custom_components.comelit_intercom.video_call import VideoCallSession


@pytest.mark.parametrize("accepted", [True, False])
async def test_real_answer_monitor_acks_pending_setup_before_waiting_for_audio(accepted):
    """Replay the 20 December failure: INVITE DATA blocks the audio request.

    The fake panel acknowledges our Answer but keeps retransmitting its last
    setup DATA until we acknowledge sequence 208. Only then can it send the
    media request. Exercise the real monitor and answer handoff together.
    """
    ctpp = Channel("CTPP", ChannelType.UAUT, 1, server_channel_id=8089, is_open=True)
    device = Channel("RTPC_DEVICE", ChannelType.UAUT, 0)
    client = MagicMock()
    client.get_channel.return_value = ctpp

    async def read(channel):
        return await channel.response_queue.get()

    client.read_response = read
    owner = VideoCallSession(client, MagicMock(apt_address="SB000001", apt_subaddress=1))
    owner._inbound = True
    owner._active = True
    owner._call_counter = 0xD0B7E0B7
    owner._peer_ack = 208
    owner._rtp_receiver = MagicMock(last_video_packet_at=time.monotonic())
    owner._inbound_device_rtpc = device
    setup_acked = asyncio.Event()

    def panel(body, seq=208, ack=185, flags=0x40):
        return build_ctp_packet(
            flags=flags,
            connection=b"\x37\xe0",
            sequence=seq,
            acknowledgement=ack,
            body=body,
            source="SB000001",
            destination="SB0000011",
        )

    async def send(_channel, payload):
        packet = parse_ctp_packet(payload)
        if packet.opcode == 0x000C:
            # The panel's plain ACK is receipt, not its audio-accept response.
            await ctpp.response_queue.put(panel(b"", flags=0))
        elif packet.flags == 0 and packet.acknowledgement == 209 and not setup_acked.is_set():
            assert packet.connection == b"\xb7\xe0"
            assert packet.sequence == 185
            setup_acked.set()
            device.server_channel_id = 0xCDDE
            device.is_open = True
            device.open_event.set()
            if accepted:
                await ctpp.response_queue.put(panel(bytes.fromhex("0011180200000000decd"), seq=209))

    client.send_binary = AsyncMock(side_effect=send)
    # This DATA was queued during passive-video setup, before Answer starts.
    ctpp.response_queue.put_nowait(panel(b"\x00\x01" + bytes(38)))
    monitor = asyncio.create_task(
        owner._ctpp_monitor_loop(client, ctpp, "SB0000011", "SB000001", owner._call_counter, 8091, 8093)
    )
    try:
        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.2):
            assert await asyncio.wait_for(owner.answer_inbound(), timeout=0.75) is accepted
        assert setup_acked.is_set()
        assert owner.answered is accepted
        if accepted:
            owner._rtp_receiver.start_audio_sender.assert_called_once()
            assert owner._rtp_receiver.start_audio_sender.call_args.args[0] == 0xCDDE
        else:
            owner._rtp_receiver.start_audio_sender.assert_not_called()
            assert owner._device_rtpc_req_id == 0
    finally:
        owner._active = False
        monitor.cancel()
        await monitor
