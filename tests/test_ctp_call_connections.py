"""Regressions for retired calls interleaved with their replacement."""

from unittest.mock import AsyncMock, MagicMock

from custom_components.comelit_intercom.ctp import build_ctp_packet, parse_ctp_packet
from custom_components.comelit_intercom.models import DeviceConfig
from custom_components.comelit_intercom.video_call import VideoCallSession


def frame(connection=b"\xffK", sequence=110, acknowledgement=38, body=b"\x00\x0e\x00", flags=0x40):
    return build_ctp_packet(
        flags=flags,
        connection=connection,
        sequence=sequence,
        acknowledgement=acknowledgement,
        body=body,
        source="SB100001",
        destination="SB0000042",
    )


async def test_retired_media_stop_is_acknowledged_on_its_own_connection():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig())
    session._call_counter = current = 0x12344BE2
    data = frame(body=b"\x00\x11" + b"\x00" * 8, flags=0x60)
    assert await session._ack_other_connection(client, MagicMock(), data, current, "SB0000042", "SB100001")
    ack = parse_ctp_packet(client.send_binary.call_args.args[1])
    assert (ack.connection, ack.sequence, ack.acknowledgement) == (b"\x7fK", 38, 111)
    assert (ack.source, ack.destination) == ("SB0000042", "SB100001")
    assert session._call_counter == current


async def test_current_connection_accepts_both_direction_bits():
    session = VideoCallSession(MagicMock(), DeviceConfig())
    for connection in (b"\x7fK", b"\xffK"):
        assert not await session._ack_other_connection(
            MagicMock(), MagicMock(), frame(connection=connection), 0x4B7F, "SB0000042", "SB100001"
        )


async def test_retired_stop_cannot_consume_replacement_call_response():
    expected = frame(connection=b"\xe2K", body=b"\x00\x02")
    client = MagicMock(send_binary=AsyncMock(), read_response=AsyncMock(side_effect=[frame(), expected]))
    session = VideoCallSession(client, DeviceConfig())
    assert await session._read_call_response(client, MagicMock(), "SB0000042", "SB100001", 0x4B62) == expected
    assert client.send_binary.await_count == 1


async def test_release_ack_uses_observed_peer_sequence_not_advanced_counter():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000004", apt_subaddress=2))
    session._read_call_response = AsyncMock(side_effect=TimeoutError)
    session._run_codec_exchange = AsyncMock(side_effect=RuntimeError("end of fixture"))
    from unittest.mock import patch
    import pytest

    with patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", new=AsyncMock()):
        with pytest.raises(RuntimeError, match="end of fixture"):
            await session._inline_reestablish(
                client,
                MagicMock(),
                "SB0000042",
                "SB100001",
                1,
                2,
                0x6E294B7F,
                call_end_ts=int.from_bytes(frame()[2:6], "little"),
            )
    ack = parse_ctp_packet(client.send_binary.call_args_list[0].args[1])
    assert (ack.connection, ack.sequence, ack.acknowledgement) == (b"\x7fK", 38, 111)


async def test_retired_fin_replies_fin_without_advancing_peer_sequence():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig())
    assert await session._ack_other_connection(
        client, MagicMock(), frame(body=b"", flags=0x20), 0x4B62, "SB0000042", "SB100001"
    )
    ack = parse_ctp_packet(client.send_binary.call_args.args[1])
    assert (ack.flags, ack.sequence, ack.acknowledgement) == (0x20, 38, 110)
