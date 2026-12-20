"""Unit tests for VideoCallSession — no device needed."""

from __future__ import annotations

import asyncio
import struct
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from custom_components.comelit_intercom.exceptions import VideoCallError
from custom_components.comelit_intercom.video_call import (
    _CTR_INCR_BOTH,
    _CTR_INCR_BYTE4,
    _CTR_INCR_BYTE5,
    VideoCallSession,
)


class TestCounterIncrementConstants:
    def test_ctr_incr_both_equals_byte4_plus_byte5(self):
        assert _CTR_INCR_BOTH == _CTR_INCR_BYTE4 + _CTR_INCR_BYTE5

    def test_ctr_incr_byte4_is_correct(self):
        assert _CTR_INCR_BYTE4 == 0x00010000

    def test_ctr_incr_byte5_is_correct(self):
        assert _CTR_INCR_BYTE5 == 0x01000000


@pytest.mark.parametrize("inbound", [False, True])
def test_maximum_profile_encodes_the_comelit_app_resolution_bounds(inbound):
    session = VideoCallSession(MagicMock(), MagicMock(), video_quality="high")
    payload = session._encode_video_config("SB0000061", "SB100001", 0x1234, 1, inbound=inbound)
    assert struct.unpack_from("<HHHHH", payload, 24) == (1024, 608, 1024, 608, 25)
    assert struct.unpack_from("<I", payload, 20)[0] == 1000


def test_unknown_video_profile_is_rejected_before_network_setup():
    with pytest.raises(ValueError, match="Unknown video quality"):
        VideoCallSession(MagicMock(), MagicMock(), video_quality="unsupported")


async def test_mt6741w_outbound_keepalive_preserves_call_session_id():
    """Captured MT-6741W event must ACK with our counter, not the inbound transform."""
    client = MagicMock()
    session = VideoCallSession(client, MagicMock())
    session._active = True
    session._starting = False
    session._call_counter = 0x6DE6BC40
    keepalive = bytes.fromhex("40 18 40 bc 6d e5 00 00 ff ff ff ff")
    end = bytes.fromhex("40 18 40 bc 6d e5 00 03 00 0e")
    client.read_response = AsyncMock(side_effect=[keepalive, end])
    client.send_binary = AsyncMock()

    async def renew(*args, **kwargs):
        session._active = False
        return args[-1]

    session._inline_reestablish = AsyncMock(side_effect=renew)
    await session._ctpp_monitor_loop(client, MagicMock(), "SB0000042", "SB100001", 0x6DE6BC40, 1, 2)
    ack = client.send_binary.call_args.args[1]
    assert ack == bytes.fromhex(
        "00 18 40 bc e7 6d 00 00 ff ff ff ff 53 42 30 30 30 30 30 34 32 00 53 42 31 30 30 30 30 31 00 00"
    )
    # Renewal receives the updated counter and uses the outbound ACK regime.
    assert session._inline_reestablish.call_args.args[-1] == 0x6DE7BC40
    assert session._inline_reestablish.call_args.kwargs["call_end_ts"] == int.from_bytes(end[2:6], "little")


def test_monitor_outbound_counter_wraps_without_changing_session_bytes():
    session = VideoCallSession(MagicMock(), MagicMock())
    session._call_counter = 0xFFFFBC40
    assert session._monitor_ack_timestamp(b"\x40\x18" + b"\xff" * 6) == 0xFF00BC40


async def test_renewal_notifies_the_owner_to_re_check_the_route():
    """An in-place renewal re-arms the encoder; the owner must re-fingerprint."""
    client = MagicMock()
    renewed: list[bool] = []
    session = VideoCallSession(client, MagicMock(), on_media_reestablished=lambda: renewed.append(True))
    session._active = True
    session._starting = False
    session._call_counter = 0x6DE6BC40
    end = bytes.fromhex("40 18 40 bc 6d e5 00 03 00 0e")
    client.read_response = AsyncMock(side_effect=[end])
    client.send_binary = AsyncMock()

    async def renew(*args, **kwargs):
        session._active = False
        return args[-1]

    session._inline_reestablish = AsyncMock(side_effect=renew)
    await session._ctpp_monitor_loop(client, MagicMock(), "SB0000042", "SB100001", 0x6DE6BC40, 1, 2)
    assert renewed == [True]


async def test_missing_call_end_recovers_a_stale_video_session():
    """A silent media source must not remain advertised as streaming forever."""
    from custom_components.comelit_intercom.rtp_receiver import RtpReceiver

    client = MagicMock()
    client.read_response = AsyncMock(side_effect=TimeoutError)
    restart = MagicMock()
    session = VideoCallSession(client, MagicMock(), on_call_end=restart)
    session._active = True
    session._starting = False
    session._rtp_receiver = RtpReceiver("127.0.0.1")
    session._rtp_receiver.last_video_packet_at = 10.0
    with patch("custom_components.comelit_intercom.video_call.time.monotonic", return_value=20.0):
        await session._ctpp_monitor_loop(client, MagicMock(), "SB0000042", "SB100001", 0, 1, 2)
    assert session.active is False
    restart.assert_called_once_with()


async def test_registration_renewal_keeps_its_own_ack_pair_during_video():
    from custom_components.comelit_intercom.protocol import encode_call_response_ack

    client = MagicMock()
    config = MagicMock(apt_address="SB000004")
    session = VideoCallSession(client, config, registration_ack_ts=0x12345678)
    session._active = True
    session._starting = False
    session._call_counter = 0x6DE6BC40
    renewal = struct.pack("<HI", 0x1860, 0xDEADBEEF) + b"\x00\x10"

    async def read(channel):
        if not hasattr(read, "done"):
            read.done = True
            return renewal
        session._active = False
        raise TimeoutError

    client.read_response = read
    client.send_binary = AsyncMock()
    await session._ctpp_monitor_loop(client, MagicMock(), "SB0000042", "SB100001", 0, 1, 2)
    assert [c.args[1] for c in client.send_binary.call_args_list] == [
        encode_call_response_ack("SB0000042", "SB000004", 0x12345678, prefix=p) for p in (0x1800, 0x1820)
    ]
    assert session._call_counter == 0x6DE6BC40


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_called_even_when_rtp_receiver_stop_raises(self):
        """_cleanup must still clean up channels even if rtp_receiver.stop() raises.

        VideoCallSession no longer owns the TCP connection — it uses the
        coordinator's shared client and must NOT disconnect it.  Instead it
        calls remove_channel() for each video channel name.
        """
        from custom_components.comelit_intercom.video_call import VideoCallSession

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._owns_ctpp = True  # session owns CTPP → cleanup must remove it

        mock_receiver = MagicMock()
        mock_receiver.stop = AsyncMock(side_effect=RuntimeError("stop failed"))
        session._rtp_receiver = mock_receiver

        mock_client = MagicMock()
        mock_client.remove_channel = MagicMock()
        session._client = mock_client

        # Should not raise
        await session._cleanup()

        # disconnect must NOT be called — the coordinator owns the connection
        mock_client.disconnect.assert_not_called()
        # Each video channel name must be removed
        removed = {call.args[0] for call in mock_client.remove_channel.call_args_list}
        assert "CTPP" in removed
        assert "UDPM" in removed
        assert session._active is False
        assert session._rtp_receiver is None

    @pytest.mark.asyncio
    async def test_cleanup_cancels_timeout_task(self):
        """_cleanup must cancel the timeout task."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._rtp_receiver = None
        session._client = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtsp_server = None
        session._external_rtsp = False

        cancelled = asyncio.Event()

        async def long_task():
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        session._timeout_task = asyncio.create_task(long_task())
        await asyncio.sleep(0)  # let the task start before cleanup cancels it

        await session._cleanup()

        assert cancelled.is_set()
        assert session._timeout_task is None

    @pytest.mark.asyncio
    async def test_cleanup_cancels_ctpp_task(self):
        """_cleanup must cancel the ctpp monitor task."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._rtp_receiver = None
        session._client = None
        session._tcp_task = None
        session._timeout_task = None
        session._rtsp_server = None
        session._external_rtsp = False

        cancelled = asyncio.Event()

        async def long_task():
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        session._ctpp_task = asyncio.create_task(long_task())
        await asyncio.sleep(0)

        await session._cleanup()

        assert cancelled.is_set()
        assert session._ctpp_task is None

    @pytest.mark.asyncio
    async def test_cleanup_is_idempotent(self):
        """Calling _cleanup twice must not raise."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._client = None
        session._rtsp_server = None
        session._external_rtsp = False

        await session._cleanup()
        await session._cleanup()  # should not raise

    @pytest.mark.asyncio
    async def test_stop_callable_when_inactive(self):
        """stop() must not raise even when the session was never active."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._client = None
        session._rtsp_server = None
        session._external_rtsp = False

        await session.stop()  # should not raise


class TestCtppMonitorLoop:
    """Tests for the CTPP monitor loop that ACKs device messages during a call."""

    def _make_session(self) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._client = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        session._answer_handoff = None
        session._on_ring = None
        return session

    @pytest.mark.asyncio
    async def test_ctpp_keepalive_is_acked(self):
        """0x1840/0x0000 keepalive is ACKed with 0x1800 using transform(device_ts)."""
        import struct

        from custom_components.comelit_intercom.video_call import _transform_device_ts

        session = self._make_session()
        session._inbound = True

        sent_data = []
        DEV_TS = 0x12345678
        mock_client = MagicMock()
        keepalive_body = struct.pack("<H", 0x1840) + struct.pack("<I", DEV_TS) + struct.pack(">H", 0x0000)

        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return keepalive_body
            session._active = False  # stop after first message
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        mock_ctpp = MagicMock()

        await session._ctpp_monitor_loop(
            mock_client,
            mock_ctpp,
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert len(sent_data) == 1
        prefix = struct.unpack_from("<H", sent_data[0], 0)[0]
        assert prefix == 0x1800
        # ACK timestamp must be transform(device_ts), not a counter
        ack_ts = struct.unpack_from("<I", sent_data[0], 2)[0]
        assert ack_ts == _transform_device_ts(DEV_TS)
        # self._call_counter must NOT be updated by an ACK
        assert session._call_counter == 0

    @pytest.mark.asyncio
    async def test_ctpp_call_end_triggers_inline_reestablish(self):
        """0x1840/0x0003 CALL_END should trigger _inline_reestablish, not stop session."""
        import struct

        session = self._make_session()

        mock_client = MagicMock()
        call_end_body = struct.pack("<H", 0x1840) + struct.pack("<I", 0x12345678) + struct.pack(">H", 0x0003)
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return call_end_body
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock()

        reestablish_called = False

        async def mock_reestablish(*args, **kwargs):
            nonlocal reestablish_called
            reestablish_called = True
            return 0x10000000  # return updated counter

        session._inline_reestablish = mock_reestablish

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert reestablish_called
        # Session should still be active after successful re-establishment
        # (loop ends only because mock_read_response set _active=False on next iteration)

    @pytest.mark.asyncio
    async def test_ctpp_call_end_reestablish_failure_keeps_loop_running(self):
        """If _inline_reestablish raises, a warning is logged but the loop keeps running."""
        import struct

        session = self._make_session()

        mock_client = MagicMock()
        call_end_body = struct.pack("<H", 0x1840) + struct.pack("<I", 0x12345678) + struct.pack(">H", 0x0003)
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return call_end_body
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock()

        async def failing_reestablish(*args, **kwargs):
            raise RuntimeError("re-establish failed")

        session._inline_reestablish = failing_reestablish

        # Must not raise; loop exits on next read returning None
        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

    @pytest.mark.asyncio
    async def test_ctpp_call_end_sub_000E_triggers_reestablish(self):
        """0x1840/0x0003/sub=0x000E (door-open triggered CALL_END) must
        trigger inline re-establish — same path as the periodic timer CALL_END.

        PCAP-verified: the device sends this sub-code when a door-open relay
        activates during video; the renewal sequence is required to keep video
        alive, just like a timer-triggered CALL_END (sub=0x0000).
        """
        import struct

        session = self._make_session()

        mock_client = MagicMock()
        call_end_body = (
            struct.pack("<H", 0x1840)
            + struct.pack("<I", 0xDEADBEEF)
            + struct.pack(">H", 0x0003)
            + struct.pack(">H", 0x000E)
            + b"\x00" * 8
        )
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return call_end_body
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock()

        reestablish_called = False

        async def mock_reestablish(*args, **kwargs):
            nonlocal reestablish_called
            reestablish_called = True
            return 0x10000000

        session._inline_reestablish = mock_reestablish

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert reestablish_called

    @pytest.mark.asyncio
    async def test_ctpp_device_acks_are_ignored(self):
        """0x1800 device ACKs should not trigger any response."""
        import struct

        session = self._make_session()

        sent_data = []

        mock_client = MagicMock()
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x1800) + struct.pack("<I", 0x12345678) + struct.pack(">H", 0x0000)
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert len(sent_data) == 0  # no response to device ACKs

    @pytest.mark.asyncio
    async def test_ctpp_0x1860_message_is_bare_acked(self):
        """0x1860 messages in the monitor loop must be ACKed with transform(device_ts).

        PCAP-verified: device sends 0x1860/0x000A during renewal; if
        _ack_device_rtpc_link missed it, the monitor loop must still ACK it
        using the correct transform format, not a counter.
        """
        import struct

        from custom_components.comelit_intercom.video_call import _transform_device_ts

        session = self._make_session()
        session._inbound = True
        sent_data = []
        DEV_TS = 0xCAFEBABE

        mock_client = MagicMock()
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x1860) + struct.pack("<I", DEV_TS) + struct.pack(">H", 0x000A)
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert len(sent_data) == 1
        prefix = struct.unpack_from("<H", sent_data[0], 0)[0]
        assert prefix == 0x1800, f"Expected 0x1800 ACK, got 0x{prefix:04X}"
        ack_ts = struct.unpack_from("<I", sent_data[0], 2)[0]
        assert ack_ts == _transform_device_ts(DEV_TS)


class TestAckDeviceRtpcLink:
    """Tests for _ack_device_rtpc_link — accepts both 0x1840 and 0x1860 prefixes."""

    def _make_session(self) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._client = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        return session

    @pytest.mark.asyncio
    async def test_accepts_0x1840_rtpc_link(self):
        """ACKs device's 0x1840/0x000A (initial-start RTPC link)."""
        import struct

        session = self._make_session()
        sent_data = []

        mock_client = MagicMock()
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x1840) + struct.pack("<I", 0x11223344) + struct.pack(">H", 0x000A)
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        result = await session._ack_device_rtpc_link(mock_client, MagicMock(), "SB0000061", "SB100001", 0x10000000)

        assert len(sent_data) == 1
        prefix = struct.unpack_from("<H", sent_data[0], 0)[0]
        assert prefix == 0x1800

    @pytest.mark.asyncio
    async def test_accepts_0x1860_rtpc_link(self):
        """ACKs device's 0x1860/0x000A (renewal RTPC link, PCAP-verified).

        During inline re-establishment the device sends RTPC link with prefix
        0x1860 instead of 0x1840. The function must accept both and ACK them
        identically.
        """
        import struct

        session = self._make_session()
        sent_data = []

        mock_client = MagicMock()
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x1860) + struct.pack("<I", 0x11223344) + struct.pack(">H", 0x000A)
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        result = await session._ack_device_rtpc_link(mock_client, MagicMock(), "SB0000061", "SB100001", 0x10000000)

        assert len(sent_data) == 1, "Device 0x1860/0x000A RTPC link was not ACKed"
        prefix = struct.unpack_from("<H", sent_data[0], 0)[0]
        assert prefix == 0x1800

    @pytest.mark.asyncio
    async def test_skips_0x1800_and_waits_for_000A(self):
        """0x1800 device ACKs before the RTPC link are skipped, not mistaken for it."""
        import struct

        session = self._make_session()
        sent_data = []

        mock_client = MagicMock()
        call_count = 0

        async def mock_read_response(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x1800) + struct.pack("<I", 0) + struct.pack(">H", 0)
            if call_count == 2:
                return struct.pack("<H", 0x1860) + struct.pack("<I", 0x99887766) + struct.pack(">H", 0x000A)
            raise TimeoutError()

        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        await session._ack_device_rtpc_link(mock_client, MagicMock(), "SB0000061", "SB100001", 0x10000000)

        assert len(sent_data) == 1
        prefix = struct.unpack_from("<H", sent_data[0], 0)[0]
        assert prefix == 0x1800


class TestInlineReestablish:
    """Tests for _inline_reestablish — the CALL_END renewal sequence."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("quality", ["native", "high"])
    async def test_reestablish_sends_rtpc_link_and_video_config(self, quality):
        """_inline_reestablish must send RTPC_LINK (0x1840/0x000A) followed
        by VIDEO_CONFIG (0x1840 prefix) to re-establish the media session.
        """
        import struct

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = quality
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        session._rtsp_server = MagicMock()
        session._on_ctpp_init = MagicMock()

        our_addr = "SB0000061"
        entrance_addr = "SB100001"
        rtpc1_server_id = 0xABCD
        media_req_id = 0x1234

        sent_data = []
        read_count = 0

        # Minimal device response sequence for _inline_reestablish:
        # ctpp_init_sequence reads up to 2 responses; call_init reads 1;
        # _run_codec_exchange reads until 0x0002 (call accepted).
        def make_0x1840(action: int) -> bytes:
            return struct.pack("<H", 0x1840) + struct.pack("<I", 0xDEADBEEF) + struct.pack(">H", action)

        def make_0x1800() -> bytes:
            return struct.pack("<H", 0x1800) + struct.pack("<I", 0) + struct.pack(">H", 0)

        # Response sequence:
        # [0-1] ctpp_init_sequence drain (2 reads)
        # [2]   call_init ACK read
        # [3]   codec exchange: 0x0002 = call accepted
        # [4+]  _ack_device_rtpc_link: returns None (timeout suppressed)
        responses = [
            make_0x1800(),  # ctpp_init drain 1
            make_0x1800(),  # ctpp_init drain 2
            make_0x1840(0x0001),  # call_init ACK (any action)
            make_0x1840(0x0002),  # codec exchange: call accepted
            None,  # _ack_device_rtpc_link timeout
        ]

        async def mock_read_response(channel):
            nonlocal read_count
            if read_count < len(responses):
                resp = responses[read_count]
                read_count += 1
                if resp is None:
                    raise TimeoutError()
                return resp
            raise TimeoutError()

        mock_client = MagicMock()
        mock_client.read_response = mock_read_response
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))

        # register_placeholder_channel must return a channel with an open_event
        placeholder = MagicMock()
        placeholder.open_event = asyncio.Event()
        placeholder.open_event.set()  # simulate device opened it immediately
        placeholder.server_channel_id = 0x9999
        mock_client.register_placeholder_channel = MagicMock(return_value=placeholder)

        mock_ctpp = MagicMock()

        # Provide a fixed timestamp so we can compute expected messages
        fixed_ts = 0x01020304
        session._ts = lambda: fixed_ts

        await session._inline_reestablish(
            mock_client,
            mock_ctpp,
            our_addr,
            entrance_addr,
            rtpc1_server_id,
            media_req_id,
            call_counter=0x00010000,
        )

        sent_prefixes = [struct.unpack_from("<H", d, 0)[0] for d in sent_data]
        sent_actions = [struct.unpack_from(">H", d, 6)[0] if len(d) >= 8 else 0 for d in sent_data]

        # RTPC_LINK: prefix 0x1840, action 0x000A
        ACTION_RTPC_LINK = 0x000A
        rtpc_link_messages = [
            d
            for d in sent_data
            if len(d) >= 8
            and struct.unpack_from("<H", d, 0)[0] == 0x1840
            and struct.unpack_from(">H", d, 6)[0] == ACTION_RTPC_LINK
        ]
        assert rtpc_link_messages, "No RTPC_LINK message (0x1840/0x000A) was sent"

        # VIDEO_CONFIG: prefix 0x1840 (encode_video_config)
        # Verify it matches what encode_video_config would produce (not _resp).
        # encode_video_config uses prefix 0x1840; encode_video_config_resp uses 0x1860.
        video_config_messages = [
            d
            for d in sent_data
            if len(d) >= 8
            and struct.unpack_from("<H", d, 0)[0] == 0x1840
            and struct.unpack_from(">H", d, 6)[0] == 0x001A
        ]
        assert video_config_messages, "No VIDEO_CONFIG message (0x1840) was sent during renewal"
        assert [c[0] for c in session._rtsp_server.method_calls] == ["mark_not_ready", "reset", "mark_ready"]
        session._on_ctpp_init.assert_called_once_with(fixed_ts)
        width, height, fps = (1024, 608, 25) if quality == "high" else (800, 480, 16)
        secondary = (width, height) if quality == "high" else (320, 240)
        assert struct.unpack_from("<HHHHH", video_config_messages[0], 24) == (width, height, *secondary, fps)


# ---------------------------------------------------------------------------
# Group A — async_open_door_on_ctpp
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group B — _auto_timeout_loop
# ---------------------------------------------------------------------------


class TestAutoTimeoutLoop:
    """Tests for _auto_timeout_loop — session auto-stop after VIDEO_SESSION_TIMEOUT."""

    def _make_session(self, on_timeout=None) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._inbound = False
        session._device_rtpc_req_id = 0
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._client = None
        session._on_timeout = on_timeout
        return session

    @pytest.mark.asyncio
    async def test_timeout_fires_cleanup_and_on_timeout(self):
        """When sleep completes, _cleanup runs and on_timeout callback fires."""
        called = []
        session = self._make_session(on_timeout=lambda: called.append(True))

        with patch("custom_components.comelit_intercom.video_call.VIDEO_SESSION_TIMEOUT", 0):
            await session._auto_timeout_loop()

        assert called == [True]
        assert session._active is False

    @pytest.mark.asyncio
    async def test_cancelled_error_exits_cleanly(self):
        """CancelledError during sleep exits without raising."""
        session = self._make_session()
        task = asyncio.create_task(session._auto_timeout_loop())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.done()

    @pytest.mark.asyncio
    async def test_watched_call_survives_watchdog_then_expires_when_viewer_leaves(self):
        session = self._make_session()
        session._rtsp_server = MagicMock(client_count=1)
        session._rtsp_server.stop = AsyncMock()
        wakes = 0

        async def tick(_):
            nonlocal wakes
            wakes += 1
            if wakes == 2:
                assert session._active
                session._rtsp_server.client_count = 0

        with patch("custom_components.comelit_intercom.video_call.asyncio.sleep", side_effect=tick):
            await session._auto_timeout_loop()
        assert wakes == 2
        assert not session._active

    @pytest.mark.asyncio
    async def test_timeout_task_does_not_cancel_itself_before_notifying(self):
        called = []
        session = self._make_session(on_timeout=lambda: called.append(True))
        with patch("custom_components.comelit_intercom.video_call.VIDEO_SESSION_TIMEOUT", 0):
            task = asyncio.create_task(session._auto_timeout_loop())
            session._timeout_task = task
            await task
        assert not task.cancelled()
        assert called == [True]
        assert session._timeout_task is None

    @pytest.mark.asyncio
    async def test_unanswered_inbound_call_keeps_its_deadline_even_when_viewed(self):
        session = self._make_session()
        session._inbound = True
        session._rtsp_server = MagicMock(client_count=1)
        session._rtsp_server.stop = AsyncMock()
        with patch("custom_components.comelit_intercom.video_call.VIDEO_SESSION_TIMEOUT", 0):
            await session._auto_timeout_loop()
        assert not session._active

    @pytest.mark.asyncio
    async def test_answered_inbound_call_is_retained_while_viewed(self):
        session = self._make_session()
        session._inbound = True
        session._device_rtpc_req_id = 0x1234
        session._rtsp_server = MagicMock(client_count=1)
        session._rtsp_server.stop = AsyncMock()
        wakes = 0

        async def tick(_):
            nonlocal wakes
            wakes += 1
            if wakes == 2:
                assert session._active
                session._rtsp_server.client_count = 0

        with patch("custom_components.comelit_intercom.video_call.asyncio.sleep", side_effect=tick):
            await session._auto_timeout_loop()
        assert wakes == 2 and not session._active


# ---------------------------------------------------------------------------
# Group C — _run_codec_exchange branches
# ---------------------------------------------------------------------------


class TestRunCodecExchange:
    """Tests for _run_codec_exchange branches not hit by inline_reestablish tests."""

    @staticmethod
    def _make_client(responses: list) -> MagicMock:
        mock_client = MagicMock()
        it = iter(responses)

        async def mock_read(channel):
            val = next(it, None)
            if val is None:
                raise TimeoutError()
            return val

        mock_client.read_response = mock_read
        mock_client.send_binary = AsyncMock()
        return mock_client

    @pytest.mark.asyncio
    async def test_breaks_on_timeout(self):
        """Timeout (no response) breaks the loop and returns the counter unchanged."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        mock_client = self._make_client([None])

        result = await session._run_codec_exchange(mock_client, MagicMock(), "SB0000061", "SB100001", 0x1234)

        assert result == 0x1234
        mock_client.send_binary.assert_not_called()

    @pytest.mark.asyncio
    async def test_continues_on_0x1800(self):
        """0x1800 device ACKs are silently skipped; no send_binary called."""
        import struct

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        skip_msg = struct.pack("<H", 0x1800) + struct.pack("<I", 0) + struct.pack(">H", 0)
        mock_client = self._make_client([skip_msg, None])

        await session._run_codec_exchange(mock_client, MagicMock(), "SB0000061", "SB100001", 0)

        mock_client.send_binary.assert_not_called()

    @pytest.mark.asyncio
    async def test_action_0x0008_sends_ack_with_ctr_incr_both(self):
        """0x1840/0x0008 sends an ACK (counter += _CTR_INCR_BOTH)."""
        import struct

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        msg_0008 = struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0008)
        msg_accept = struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0002)
        mock_client = self._make_client([msg_0008, msg_accept])

        await session._run_codec_exchange(mock_client, MagicMock(), "SB0000061", "SB100001", 0)

        # ACK for 0x0008 + ACK for 0x0002 (call accepted)
        assert mock_client.send_binary.call_count == 2

    @pytest.mark.asyncio
    async def test_else_branch_sends_ack_for_unknown_action(self):
        """Unknown 0x1840 action hits the else branch and sends an ACK."""
        import struct

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        unknown_msg = struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0099)
        mock_client = self._make_client([unknown_msg, None])

        await session._run_codec_exchange(mock_client, MagicMock(), "SB0000061", "SB100001", 0)

        assert mock_client.send_binary.call_count == 1


# ---------------------------------------------------------------------------
# Group D — _tcp_video_loop exception paths
# ---------------------------------------------------------------------------


class TestTcpVideoLoop:
    """Tests for _tcp_video_loop CancelledError and generic exception paths."""

    @pytest.mark.asyncio
    async def test_cancelled_error_exits_silently(self):
        """CancelledError inside the loop exits without raising."""
        mock_client = MagicMock()

        async def mock_read(channel, timeout=2.0):
            raise asyncio.CancelledError()

        mock_client.read_response = mock_read
        mock_receiver = MagicMock()
        mock_receiver.running = True

        await VideoCallSession._tcp_video_loop(mock_client, MagicMock(), mock_receiver)

    @pytest.mark.asyncio
    async def test_generic_exception_logs_and_exits(self):
        """Generic exception inside the loop logs debug and exits without raising."""
        mock_client = MagicMock()

        async def mock_read(channel, timeout=2.0):
            raise RuntimeError("network error")

        mock_client.read_response = mock_read
        mock_receiver = MagicMock()
        mock_receiver.running = True

        await VideoCallSession._tcp_video_loop(mock_client, MagicMock(), mock_receiver)

    @pytest.mark.asyncio
    async def test_valid_data_forwarded_to_receiver(self):
        """Valid RTP data (>= 12 bytes) is forwarded to receiver.receive_tcp_rtp."""
        mock_client = MagicMock()
        call_count = 0
        valid_rtp = bytes(20)  # 20 zero bytes >= 12

        async def mock_read(channel, timeout=2.0):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return valid_rtp
            raise asyncio.CancelledError()

        mock_client.read_response = mock_read
        mock_receiver = MagicMock()
        mock_receiver.running = True

        await VideoCallSession._tcp_video_loop(mock_client, MagicMock(), mock_receiver)

        mock_receiver.receive_tcp_rtp.assert_called_once_with(valid_rtp)


# ---------------------------------------------------------------------------
# Group E — _ctpp_monitor_loop rare paths
# ---------------------------------------------------------------------------


class TestCtppMonitorLoopRarePaths:
    """Tests for _ctpp_monitor_loop paths not covered in TestCtppMonitorLoop."""

    def _make_session(self, on_call_end=None) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._client = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        session._answer_handoff = None
        session._on_ring = None
        session._on_call_end = on_call_end
        return session

    @pytest.mark.asyncio
    async def test_unexpected_msg_type_is_logged(self):
        """Unknown msg_type hits the else debug-log branch; no send_binary."""
        import struct

        session = self._make_session()
        mock_client = MagicMock()
        call_count = 0

        async def mock_read(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return struct.pack("<H", 0x9999) + struct.pack("<I", 0) + struct.pack(">H", 0)
            session._active = False
            raise TimeoutError()

        mock_client.read_response = mock_read
        mock_client.send_binary = AsyncMock()

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        mock_client.send_binary.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_call_end_callback_fires_when_reestablish_fails(self):
        """on_call_end is called and the loop exits when _inline_reestablish raises."""
        import struct

        fired = []
        session = self._make_session(on_call_end=lambda: fired.append(True))
        mock_client = MagicMock()
        call_count = 0

        call_end_body = struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0003)

        async def mock_read(channel):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return call_end_body
            raise TimeoutError()

        mock_client.read_response = mock_read
        mock_client.send_binary = AsyncMock()

        async def failing_reestablish(*args, **kwargs):
            raise RuntimeError("re-establish failed")

        session._inline_reestablish = failing_reestablish

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000061",
            "SB100001",
            0,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert fired == [True]
        assert session._active is False


# ---------------------------------------------------------------------------
# Group F0 — _send_answer_sequence (single peer/accept message)
# ---------------------------------------------------------------------------


class TestSendAnswerSequence:
    """Tests for _send_answer_sequence — single 0x1840/0x0070 peer/accept message.

    Manual-view audio uses the app's extended 48-byte peer, addressed to
    the entrance. No inbound call-accepted message is required.
    """

    @staticmethod
    def _make_session(initial_counter: int = 0x01000000) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = initial_counter
        session._rtp_receiver = None
        return session

    @pytest.mark.asyncio
    async def test_sends_voice_and_audio_reoffer(self):
        """Voice-on is followed by an audio media request."""
        session = self._make_session()
        sent: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await session._send_answer_sequence(mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", 0, 0x1234)

        assert len(sent) == 2, f"Expected voice-on and audio re-offer, got {len(sent)}"

    @pytest.mark.asyncio
    async def test_message_is_peer_accept_0x0070(self):
        """The single message must be peer/accept (action 0x0070 at bytes[8:10])."""
        import struct

        session = self._make_session()
        sent: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await session._send_answer_sequence(mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", 0, 0x1234)

        # encode_answer_peer format: inner_len at bytes[6:8], action at bytes[8:10]
        action = struct.unpack_from(">H", sent[0], 8)[0]
        assert action == 0x0070, f"Expected peer/accept action 0x0070, got 0x{action:04X}"

    @pytest.mark.asyncio
    async def test_message_uses_0x1840_prefix(self):
        """Initial (non-renewal) peer/accept uses prefix 0x1840."""
        import struct

        session = self._make_session()
        sent: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await session._send_answer_sequence(mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", 0, 0x1234)

        prefix = struct.unpack_from("<H", sent[0], 0)[0]
        assert prefix == 0x1840, f"Expected prefix 0x1840, got 0x{prefix:04X}"

    @pytest.mark.asyncio
    async def test_counter_increments_per_audio_setup_message(self):
        """Voice-on and the re-offer each consume a sequence number."""
        session = self._make_session(initial_counter=0x00500000)
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock()

        await session._send_answer_sequence(mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", 0, 0x1234)

        assert session._call_counter == 0x00500000 + 2 * _CTR_INCR_BYTE4

    @pytest.mark.asyncio
    async def test_uses_entrance_addr_as_callee(self):
        """Peer/accept must address entrance_addr as the callee."""
        session = self._make_session()
        sent: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await session._send_answer_sequence(mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", 0, 0x1234)

        assert b"SB100001\x00\x00" in sent[0], "Peer/accept must use entrance_addr as callee"

    @pytest.mark.asyncio
    async def test_uses_live_call_counter_not_stale_param(self):
        """Must use self._call_counter (updated by monitor loop), not the stale call_counter param."""
        session = self._make_session(initial_counter=0x00900000)
        sent: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        # Pass a stale call_counter that differs from session._call_counter
        stale_counter = 0x00100000
        await session._send_answer_sequence(
            mock_client, MagicMock(), "SB0000061", "SB100001", "SB000006", stale_counter, 0x1234
        )

        import struct

        embedded_ts = struct.unpack_from("<I", sent[0], 2)[0]
        expected_ts = 0x00900000 + _CTR_INCR_BYTE4
        assert embedded_ts == expected_ts, (
            f"Embedded timestamp 0x{embedded_ts:08X} should be based on live counter "
            f"0x{expected_ts:08X}, not stale param 0x{stale_counter + _CTR_INCR_BYTE4:08X}"
        )


# ---------------------------------------------------------------------------
# Group F — _run_answer_sequence wrapper exception
# ---------------------------------------------------------------------------


class TestRunAnswerSequenceWrapper:
    """Tests for _run_answer_sequence — fire-and-forget wrapper that swallows exceptions."""

    @pytest.mark.asyncio
    async def test_exception_from_send_is_swallowed(self):
        """Exception in _send_answer_sequence is caught and logged, not re-raised."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0

        async def failing_send(*args, **kwargs):
            raise RuntimeError("send failed")

        session._send_answer_sequence = failing_send

        # Must not raise
        await session._run_answer_sequence(
            MagicMock(),
            MagicMock(),
            "SB0000061",
            "SB100001",
            "SB000006",
            0x10000000,
            0x1234,
        )


# ---------------------------------------------------------------------------
# Group G — _cleanup with _owns_ctpp=False
# ---------------------------------------------------------------------------


class TestCleanupCtppSkip:
    """Tests for _cleanup when _owns_ctpp=False — coordinator CTPP must be preserved."""

    @pytest.mark.asyncio
    async def test_ctpp_and_cspb_not_removed_when_not_owned(self):
        """CTPP and CSPB are skipped in remove_channel when the session did not open them."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._owns_ctpp = False

        mock_client = MagicMock()
        mock_client.remove_channel = MagicMock()
        session._client = mock_client

        await session._cleanup()

        removed = {call.args[0] for call in mock_client.remove_channel.call_args_list}
        assert "CTPP" not in removed
        assert "CSPB" not in removed
        assert "UDPM" in removed


# ---------------------------------------------------------------------------
# Group H — start() branches
# ---------------------------------------------------------------------------


class TestStart:
    """Tests for VideoCallSession.start() — remaining uncovered branches.

    Coverage targets (18 stmts):
      line 225   — caller_address=None warning
      lines 241-251 — reuse existing CTPP (owns_ctpp=False, skip ctpp_init)
      lines 247-248 — open CSPB when CTPP reused but CSPB missing
      lines 308-309 — reuse external RTSP server (reset instead of create)
      lines 415-417 — device RTPC timeout → VideoCallError
      lines 468-470 — wait_for_first_video=False → no-media warning
      line 502     — auto_timeout=True creates timeout task
      lines 510-512 — outer except wraps any error as VideoCallError
    """

    @staticmethod
    def _make_mocks(
        *,
        caller_address: str | None = "SB100001",
        ctpp_exists: bool = False,
        cspb_exists: bool = True,
        device_rtpc_timeout: bool = False,
        no_media: bool = False,
    ):
        """Return (config, mock_client, mock_receiver, mock_rtsp) for start()."""
        import struct

        config = MagicMock()
        config.apt_address = "SB000006"
        config.apt_subaddress = "1"
        config.caller_address = caller_address

        ctpp_ch = MagicMock()
        ctpp_ch.server_channel_id = 0x0010
        cspb_ch = MagicMock() if cspb_exists else None

        def get_channel(name):
            if name == "CTPP":
                return ctpp_ch if ctpp_exists else None
            if name == "CSPB":
                return cspb_ch
            return None

        channel_id_counter = [0x0011]

        async def mock_open_channel(name, channel_type, extra_data=None, trailing_byte=0, wire_name=None):
            ch = MagicMock()
            ch.server_channel_id = channel_id_counter[0]
            channel_id_counter[0] += 1
            ch.open_response_body = b"\x00" * 20
            return ch

        placeholder = MagicMock()
        placeholder.open_event = asyncio.Event()
        if not device_rtpc_timeout:
            placeholder.open_event.set()
        placeholder.server_channel_id = 0xAAAA

        # Reads consumed by start() in order:
        # 1. call-init ACK (resp1, line 336)
        # 2. codec exchange until 0x0002 (line 353)
        # 3. _ack_device_rtpc_link (0x000A, line 423)
        # 4+ None → _ctpp_monitor_loop exits
        responses = [
            b"\x00" * 10,
            struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0002),
            struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x000A),
        ]
        resp_iter = iter(responses)

        async def mock_read(channel):
            val = next(resp_iter, None)
            if val is None:
                raise TimeoutError()
            return val

        mock_client = MagicMock()
        mock_client.host = "192.168.1.1"
        mock_client.port = 64100
        mock_client.get_channel = MagicMock(side_effect=get_channel)
        mock_client.open_channel = mock_open_channel
        mock_client.send_binary = AsyncMock()
        mock_client.read_response = mock_read
        mock_client.register_placeholder_channel = MagicMock(return_value=placeholder)

        mock_receiver = MagicMock()
        mock_receiver.running = False  # _tcp_video_loop exits immediately
        mock_receiver.start_control = AsyncMock()
        mock_receiver.start_media = AsyncMock()
        mock_receiver.stop = AsyncMock()
        if no_media:
            mock_receiver.wait_for_first_video = AsyncMock(side_effect=TimeoutError())
        else:
            mock_receiver.wait_for_first_video = AsyncMock()
        mock_receiver.udp_media_packet_count = 0
        mock_receiver.tcp_media_packet_count = 0

        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock()
        mock_rtsp.stop = AsyncMock()
        mock_rtsp.nal_queue = asyncio.Queue()
        mock_rtsp.audio_queue = asyncio.Queue()
        mock_rtsp.rtp_queue = asyncio.Queue()

        return config, mock_client, mock_receiver, mock_rtsp

    def _make_session(self, config, mock_client, *, auto_timeout: bool = False, rtsp_server=None) -> VideoCallSession:
        """Build a VideoCallSession from mocks, bypassing __init__."""
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._client = mock_client
        session._config = config
        session._auto_timeout = auto_timeout
        session._external_rtsp = rtsp_server is not None
        session._rtsp_server = rtsp_server
        session._active = False
        session._owns_ctpp = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._call_counter = 0
        session._ctpp_lock = asyncio.Lock()
        session._on_call_end = None
        session._on_timeout = None
        return session

    @pytest.mark.asyncio
    async def test_missing_entrance_never_guesses_or_places_a_call(self):
        from custom_components.comelit_intercom.exceptions import VideoCallError

        config, client, receiver, rtsp = self._make_mocks()
        config.caller_address = ""
        session = self._make_session(config, client)
        with pytest.raises(VideoCallError):
            await session.start()
        client.send_binary.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_call_init_ack_does_not_abort_the_call(self):
        """A device that skips the call-init ACK still gets the codec message."""
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks()
        session = self._make_session(config, mock_client)

        responses = [
            TimeoutError(),  # no call-init ACK
            struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x0002),
            struct.pack("<H", 0x1840) + struct.pack("<I", 0) + struct.pack(">H", 0x000A),
        ]
        resp_iter = iter(responses)

        async def mock_read(channel):
            val = next(resp_iter, None)
            if val is None:
                raise TimeoutError()
            if isinstance(val, Exception):
                raise val
            return val

        mock_client.read_response = mock_read

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", AsyncMock()),
        ):
            result = await session.start()

        assert result is mock_receiver
        assert session.active is True
        await session.stop()

    @pytest.mark.asyncio
    async def test_reuses_existing_ctpp_skips_ctpp_init(self):
        """When a CTPP channel already exists start() reuses it without re-running ctpp_init.

        Coverage: lines 241-251 (reuse-CTPP branch, owns_ctpp=False).
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks(ctpp_exists=True)
        session = self._make_session(config, mock_client)
        mock_ctpp_init = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", mock_ctpp_init),
        ):
            result = await session.start()

        mock_ctpp_init.assert_not_called()
        assert session._owns_ctpp is False
        assert result is mock_receiver
        await session.stop()

    @pytest.mark.asyncio
    async def test_opens_cspb_when_missing_and_ctpp_reused(self):
        """When CTPP is reused but CSPB is missing start() opens CSPB.

        Coverage: lines 247-248 (open CSPB sub-branch inside reuse path).
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks(ctpp_exists=True, cspb_exists=False)
        session = self._make_session(config, mock_client)

        opened: list[str] = []
        original_open = mock_client.open_channel

        async def tracking_open(name, channel_type, extra_data=None, trailing_byte=0, wire_name=None):
            opened.append(name)
            return await original_open(
                name,
                channel_type,
                extra_data=extra_data,
                trailing_byte=trailing_byte,
                wire_name=wire_name,
            )

        mock_client.open_channel = tracking_open

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start()

        assert "CSPB" in opened
        await session.stop()

    @pytest.mark.asyncio
    async def test_reuses_external_rtsp_server(self):
        """When _external_rtsp=True start() resets the existing RTSP server instead of creating one.

        Coverage: lines 308-309 (reuse coordinator RTSP branch).
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks()
        session = self._make_session(config, mock_client, rtsp_server=mock_rtsp)
        mock_ctpp_init = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", mock_ctpp_init),
        ):
            result = await session.start()

        mock_rtsp.reset.assert_called_once()
        mock_rtsp.start.assert_not_called()
        assert result is mock_receiver
        await session.stop()

    @pytest.mark.asyncio
    async def test_rtpc_timeout_raises_video_call_error(self):
        """TimeoutError waiting for device RTPC open event → VideoCallError.

        Coverage: lines 415-417, 510-512.
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks(device_rtpc_timeout=True)
        session = self._make_session(config, mock_client)
        mock_ctpp_init = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", mock_ctpp_init),
            patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.001),
        ):
            with pytest.raises(VideoCallError):
                await session.start()

    @pytest.mark.asyncio
    async def test_no_media_fails_without_publishing_an_active_session(self):
        """A successful control exchange alone is not a usable video session."""
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks(no_media=True)
        session = self._make_session(config, mock_client)
        mock_ctpp_init = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", mock_ctpp_init),
        ):
            with pytest.raises(VideoCallError) as error:
                await session.start()

        assert error.value.translation_key == "video_no_media"
        assert not session.active
        assert session._ctpp_task is None
        mock_receiver.stop.assert_awaited()

    @pytest.mark.asyncio
    async def test_auto_timeout_creates_timeout_task(self):
        """When auto_timeout=True a timeout task is created after start() succeeds.

        Coverage: line 502 (auto_timeout branch).
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks()
        session = self._make_session(config, mock_client, auto_timeout=True)
        mock_ctpp_init = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", mock_ctpp_init),
        ):
            await session.start()

        assert session._timeout_task is not None
        await session.stop()

    @pytest.mark.asyncio
    async def test_exception_raises_video_call_error(self):
        """Any unhandled exception during start() is wrapped and re-raised as VideoCallError.

        Coverage: lines 510-512 (outer except handler).
        """
        config, mock_client, mock_receiver, mock_rtsp = self._make_mocks()
        session = self._make_session(config, mock_client)

        mock_client.send_binary = AsyncMock(side_effect=RuntimeError("inject failure"))

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", AsyncMock()),
        ):
            with pytest.raises(VideoCallError):
                await session.start()


class TestStartInbound:
    """Tests for VideoCallSession.start_inbound()."""

    @staticmethod
    def _make_mocks():
        """Return (config, mock_client, mock_receiver, mock_rtsp) for start_inbound()."""

        config = MagicMock()
        config.apt_address = "SB000006"
        config.apt_subaddress = "1"

        ctpp_ch = MagicMock()
        ctpp_ch.server_channel_id = 0x0010
        ctpp_ch.response_queue = asyncio.Queue()

        channel_id_counter = [0x0020]

        async def mock_open_channel(name, channel_type, extra_data=None, trailing_byte=0, wire_name=None):
            ch = MagicMock()
            ch.server_channel_id = channel_id_counter[0]
            channel_id_counter[0] += 1
            ch.open_response_body = b"\x00" * 20
            ch.response_queue = asyncio.Queue()
            return ch

        device_rtpc = MagicMock()
        device_rtpc.open_event = asyncio.Event()
        device_rtpc.open_event.set()
        device_rtpc.server_channel_id = 0xBBBB

        mock_client = MagicMock()
        mock_client.host = "192.168.1.1"
        mock_client.port = 64100
        mock_client.get_channel = MagicMock(return_value=ctpp_ch)
        mock_client.open_channel = mock_open_channel
        mock_client.send_binary = AsyncMock()
        mock_client.register_placeholder_channel = MagicMock(return_value=device_rtpc)

        mock_receiver = MagicMock()
        mock_receiver.running = False
        mock_receiver.start_control = AsyncMock()
        mock_receiver.start_media = AsyncMock()
        mock_receiver.stop = AsyncMock()
        mock_receiver.wait_for_first_video = AsyncMock()
        mock_receiver.udp_media_packet_count = 0
        mock_receiver.tcp_media_packet_count = 0

        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock()
        mock_rtsp.stop = AsyncMock()
        mock_rtsp.nal_queue = asyncio.Queue()
        mock_rtsp.audio_queue = asyncio.Queue()
        mock_rtsp.rtp_queue = asyncio.Queue()

        return config, mock_client, mock_receiver, mock_rtsp, ctpp_ch

    def _make_session(self, config, mock_client, *, rtsp_server=None) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._client = mock_client
        session._config = config
        session._auto_timeout = False
        session._external_rtsp = rtsp_server is not None
        session._rtsp_server = rtsp_server
        session._active = False
        session._device_rtpc_req_id = 0
        session._owns_ctpp = False
        session._timeout_task = None
        session._tcp_task = None
        session._ctpp_task = None
        session._rtp_receiver = None
        session._call_counter = 0
        session._ctpp_lock = asyncio.Lock()
        session._on_call_end = None
        session._on_timeout = None
        session._inbound_device_rtpc = None
        session._answer_handoff = None
        session._on_ring = None
        return session

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("quality", "width", "height", "fps"),
        [("native", 320, 240, 16), ("480p", 800, 480, 16), ("high", 1024, 608, 25)],
    )
    async def test_start_inbound_returns_receiver_and_sets_active(self, quality, width, height, fps):
        """start_inbound returns the receiver and sets session.active=True."""
        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        session = self._make_session(config, mock_client)
        session._video_quality = quality

        async def assert_early_video_reader(_channel, payload):
            if len(payload) >= 8 and payload[6:8] == b"\x00\x1a":
                assert session._tcp_task is not None, "TCP media must be consumed before video configuration"

        mock_client.send_binary.side_effect = assert_early_video_reader

        # Unblock the response_queue drains immediately (empty queues = TimeoutError handled)
        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            result = await session.start_inbound("SB100001", 0x12345678)

        assert result is mock_receiver
        assert session.active is True
        codec_acks = [
            call.args[1]
            for call in mock_client.send_binary.call_args_list
            if len(call.args[1]) >= 16 and call.args[1][6:10] == b"\x00\x08\x00\x03"
        ]
        assert len(codec_acks) == 2
        assert all(payload[10:16] == bytes.fromhex("490027000000") for payload in codec_acks)
        configs = [
            call.args[1]
            for call in mock_client.send_binary.call_args_list
            if len(call.args[1]) >= 8 and call.args[1][6:8] == b"\x00\x1a"
        ]
        assert len(configs) == 2
        for payload in configs:
            secondary = (width, height) if quality == "high" else (320, 240)
            assert struct.unpack_from("<HHHHH", payload, 24) == (width, height, *secondary, fps)
        await session.stop()

    @pytest.mark.asyncio
    async def test_inbound_udp_audio_reaches_rtsp_on_its_separate_channel(self):
        """A physical call uses RTPC1 for audio even when video arrives over UDP."""
        from custom_components.comelit_intercom.rtp_receiver import RtpReceiver

        config, client, _, rtsp, ctpp = self._make_mocks()
        session = self._make_session(config, client)
        receiver = RtpReceiver(client.host, client.port)
        receiver.start_control = AsyncMock()
        receiver.start_keepalive = MagicMock()
        receiver.start_media = AsyncMock()
        receiver.wait_for_first_video = AsyncMock()
        ctpp.response_queue.put_nowait(b"\x00\x18" + bytes(10))
        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=rtsp),
        ):
            await session.start_inbound("SB100001", 0x12345678)
        try:
            audio = bytes(range(160))
            rtp = struct.pack("!BBHII", 0x80, 8, 1, 160, 1) + audio
            # RTPC1 gets 0x20; UDPM and RTPC2 get separate channel IDs.
            packet = struct.pack("<2sHHH", b"\x00\x06", len(rtp), 0x20, 0) + rtp
            receiver._on_udp_packet(packet)
            assert receiver._audio_packet_count == 1
            assert rtsp.audio_queue.get_nowait() == audio
            assert receiver.video_packet_count == 0
            unrelated = struct.pack("<2sHHH", b"\x00\x06", len(rtp), 0x9999, 0) + rtp
            receiver._on_udp_packet(unrelated)
            assert rtsp.audio_queue.empty()
        finally:
            await session.stop()

    @pytest.mark.asyncio
    async def test_start_inbound_stores_inbound_device_rtpc_not_req_id(self):
        """start_inbound saves the device RTPC placeholder on self._inbound_device_rtpc
        but does NOT set _device_rtpc_req_id — that's deferred to answer_inbound()."""
        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        session = self._make_session(config, mock_client)

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start_inbound("SB100001", 0x12345678)

        # Answer is deferred — req_id stays 0 until answer_inbound() is called
        assert session._device_rtpc_req_id == 0
        # Placeholder must be stored for answer_inbound() to await
        assert session._inbound_device_rtpc is not None
        await session.stop()

    @pytest.mark.asyncio
    async def test_start_inbound_no_ctpp_raises_video_call_error(self):
        """start_inbound raises VideoCallError when no CTPP channel is open."""
        from custom_components.comelit_intercom.exceptions import VideoCallError

        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        mock_client.get_channel = MagicMock(return_value=None)
        session = self._make_session(config, mock_client)

        with pytest.raises(VideoCallError):
            await session.start_inbound("SB100001", 0x12345678)

    @pytest.mark.asyncio
    async def test_renewal_in_bundle_wait_is_acked_and_does_not_break_loop(self):
        """0x1860/0x0010 arriving before the device bundle is ACKed with the
        init-based timestamp pair and the loop continues; the actual bundle
        response still breaks it normally (not the renewal).

        Without the fix, the renewal would hit `if msg_type != 0x18C0: break`
        and abort the signaling sequence prematurely.
        """
        import struct
        from unittest.mock import call as mcall

        from custom_components.comelit_intercom.protocol import encode_call_response_ack

        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        session = self._make_session(config, mock_client)

        RENEWAL_ACK_TS = 0xDEADBEEF
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        our_base = config.apt_address

        renewal = struct.pack("<HI", 0x1860, 0xAAAAAAAA) + struct.pack(">HH", 0x0010, 0x0000)
        bundle = struct.pack("<HI", 0x1840, 0x11111111) + struct.pack(">HH", 0x0008, 0x0000)

        await ctpp_ch.response_queue.put(renewal)
        await ctpp_ch.response_queue.put(bundle)

        # Steps 13-17 (peer, call_accepted, drain, device RTPC, audio) are now
        # deferred to answer_inbound() — no injection needed for start_inbound().
        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start_inbound("SB100001", 0x12345678, renewal_ack_ts=RENEWAL_ACK_TS)

        expected_1800 = encode_call_response_ack(our_addr, our_base, RENEWAL_ACK_TS)
        expected_1820 = encode_call_response_ack(our_addr, our_base, RENEWAL_ACK_TS, prefix=0x1820)
        assert mcall(ctpp_ch, expected_1800) in mock_client.send_binary.call_args_list
        assert mcall(ctpp_ch, expected_1820) in mock_client.send_binary.call_args_list
        assert session.active is True
        await session.stop()

    @pytest.mark.asyncio
    async def test_external_rtsp_server_is_reset_not_recreated(self):
        """The coordinator's persistent RTSP server survives across inbound calls."""
        config, mock_client, mock_receiver, mock_rtsp, _ = self._make_mocks()
        session = self._make_session(config, mock_client, rtsp_server=mock_rtsp)

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer") as local_rtsp,
        ):
            await session.start_inbound("SB100001", 0x12345678)

        mock_rtsp.reset.assert_called_once()
        local_rtsp.assert_not_called()
        assert session._rtsp_server is mock_rtsp
        await session.stop()

    @pytest.mark.asyncio
    async def test_ring_retransmits_and_runt_frames_during_the_bundle_wait(self):
        """0x18C0/0x0029 retransmits are ACKed with fresh_ts; runt frames are skipped."""
        from custom_components.comelit_intercom.protocol import encode_call_response_ack

        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        session = self._make_session(config, mock_client)

        RING_TS = 0x12345678
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        our_base = config.apt_address

        retransmit = struct.pack("<HI", 0x18C0, 0x55555555) + struct.pack(">HH", 0x0029, 0x0000)
        bundle = struct.pack("<HI", 0x1840, 0x11111111) + struct.pack(">HH", 0x0008, 0x0000)

        await ctpp_ch.response_queue.put(b"\x01")  # runt — skipped
        await ctpp_ch.response_queue.put(retransmit)
        await ctpp_ch.response_queue.put(bundle)

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start_inbound("SB100001", RING_TS)

        _rb = bytearray(struct.pack("<I", RING_TS))
        _rb[0] |= 0x80
        _rb[2], _rb[3] = _rb[3], (_rb[2] + 1) & 0xFF
        fresh_ts = struct.unpack("<I", bytes(_rb))[0]

        fresh_ts_ack = encode_call_response_ack(our_addr, our_base, fresh_ts)
        sent = [c.args[1] for c in mock_client.send_binary.call_args_list]
        # once as the step-1 ring ACK, once for the 0x0029 retransmit
        assert sent.count(fresh_ts_ack) == 2
        await session.stop()

    @pytest.mark.asyncio
    async def test_renewal_left_after_the_bundle_is_still_acked(self):
        """A renewal queued behind the bundle is drained and ACKed before ACK2."""
        from custom_components.comelit_intercom.protocol import encode_call_response_ack

        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        session = self._make_session(config, mock_client)

        RENEWAL_ACK_TS = 0xDEADBEEF
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        our_base = config.apt_address

        bundle = struct.pack("<HI", 0x1840, 0x11111111) + struct.pack(">HH", 0x0008, 0x0000)
        renewal = struct.pack("<HI", 0x1860, 0xAAAAAAAA) + struct.pack(">HH", 0x0010, 0x0000)
        other = struct.pack("<HI", 0x1800, 0xBBBBBBBB) + struct.pack(">HH", 0x0000, 0x0000)

        await ctpp_ch.response_queue.put(bundle)  # breaks the wait loop
        await ctpp_ch.response_queue.put(renewal)  # left behind → post-drain
        await ctpp_ch.response_queue.put(other)  # non-renewal, ignored
        await ctpp_ch.response_queue.put(b"\x01\x02")  # runt, ignored

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start_inbound("SB100001", 0x12345678, renewal_ack_ts=RENEWAL_ACK_TS)

        expected_1800 = encode_call_response_ack(our_addr, our_base, RENEWAL_ACK_TS)
        expected_1820 = encode_call_response_ack(our_addr, our_base, RENEWAL_ACK_TS, prefix=0x1820)
        sent = [c.args[1] for c in mock_client.send_binary.call_args_list]
        assert expected_1800 in sent
        assert expected_1820 in sent
        await session.stop()

    @pytest.mark.asyncio
    async def test_post_bundle_drain_stops_when_the_queue_empties_mid_loop(self):
        """A racing consumer can empty the queue between empty() and get_nowait()."""

        class _LyingQueue(asyncio.Queue):
            """Claims non-empty exactly once after it has actually drained."""

            def __init__(self) -> None:
                super().__init__()
                self._lied = False

            def empty(self) -> bool:
                really_empty = super().empty()
                if really_empty and not self._lied:
                    self._lied = True
                    return False
                return really_empty

        config, mock_client, mock_receiver, mock_rtsp, ctpp_ch = self._make_mocks()
        ctpp_ch.response_queue = _LyingQueue()
        session = self._make_session(config, mock_client)

        bundle = struct.pack("<HI", 0x1840, 0x11111111) + struct.pack(">HH", 0x0008, 0x0000)
        await ctpp_ch.response_queue.put(bundle)

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            await session.start_inbound("SB100001", 0x12345678, renewal_ack_ts=0xDEADBEEF)

        assert session.active is True
        await session.stop()

    @pytest.mark.asyncio
    async def test_signaling_without_rtp_warns_but_stays_active(self):
        """Signaling can succeed while the device never starts sending video."""
        config, mock_client, mock_receiver, mock_rtsp, _ = self._make_mocks()
        mock_receiver.wait_for_first_video = AsyncMock(side_effect=TimeoutError)
        session = self._make_session(config, mock_client)

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
        ):
            result = await session.start_inbound("SB100001", 0x12345678)

        assert result is mock_receiver
        assert session.active is True
        await session.stop()

    @pytest.mark.asyncio
    async def test_auto_timeout_arms_the_watchdog(self):
        config, mock_client, mock_receiver, mock_rtsp, _ = self._make_mocks()
        session = self._make_session(config, mock_client)
        session._auto_timeout = True

        with (
            patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=mock_receiver),
            patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=mock_rtsp),
            patch.object(VideoCallSession, "_auto_timeout_loop", new=AsyncMock()),
        ):
            await session.start_inbound("SB100001", 0x12345678)
            assert session._timeout_task is not None

        await session.stop()


class TestAnswerInbound:
    """Tests for VideoCallSession.answer_inbound() — now async."""

    def _make_session(self, device_rtpc_req_id: int = 0, inbound_rtpc_pre_opened: bool = True):
        """Build a session in the passive-inbound state (after start_inbound)."""
        config = MagicMock()
        config.apt_address = "SB000006"
        config.apt_subaddress = "1"

        ctpp_ch = MagicMock()
        ctpp_ch.server_channel_id = 0x0010

        mock_client = MagicMock()
        mock_client.get_channel = MagicMock(return_value=ctpp_ch)
        mock_client.send_binary = AsyncMock()

        inbound_device_rtpc = MagicMock()
        inbound_device_rtpc.open_event = asyncio.Event()
        inbound_device_rtpc.server_channel_id = 0xBBBB
        if inbound_rtpc_pre_opened:
            inbound_device_rtpc.open_event.set()

        mock_receiver = MagicMock()
        mock_receiver.start_audio_sender = MagicMock()

        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._device_rtpc_req_id = device_rtpc_req_id
        session._rtp_receiver = mock_receiver
        session._client = mock_client
        session._config = config
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0x00100000
        session._inbound_device_rtpc = inbound_device_rtpc
        session._answer_handoff = None
        session._on_ring = None
        return session, mock_client, mock_receiver, ctpp_ch, inbound_device_rtpc

    @pytest.mark.asyncio
    async def test_answer_inbound_sends_setup_ack_transform_acks_starts_audio(self):
        """answer_inbound sends SETUP_ACK, drains 0x000A/0x000E with
        transform(device_ts) ACKs, waits for device RTPC, starts audio."""
        import struct

        from custom_components.comelit_intercom.video_call import _transform_device_ts

        session, mock_client, mock_receiver, ctpp_ch, _ = self._make_session()

        DEV_TS_A = 0xAABBCCDD  # 0x000A device timestamp
        DEV_TS_E = 0x11223344  # 0x000E device timestamp
        rtpc_link_msg = struct.pack("<HI", 0x1840, DEV_TS_A) + struct.pack(">H", 0x000A)
        peer_msg = struct.pack("<HI", 0x1840, DEV_TS_E) + struct.pack(">H", 0x000E)

        our_addr = "SB0000061"
        our_base = "SB000006"

        async def run_and_inject():
            # Inject 0x000A + 0x000E into the handoff queue once it's created
            while session._answer_handoff is None:
                await asyncio.sleep(0)
            await session._answer_handoff.put(rtpc_link_msg)
            await session._answer_handoff.put(peer_msg)

        inject_task = asyncio.create_task(run_and_inject())
        assert await session.answer_inbound() is True
        await inject_task

        calls = mock_client.send_binary.call_args_list
        sent_payloads = [c.args[1] for c in calls]

        # SETUP_ACK is the first send (seq + 1; no peer ack tracked yet)
        from custom_components.comelit_intercom.protocol import encode_call_accepted

        assert sent_payloads[0] == encode_call_accepted(our_addr, our_base, 0x00110000)

        # Transform-based ACKs for 0x000A and 0x000E
        from custom_components.comelit_intercom.protocol import encode_call_response_ack

        assert encode_call_response_ack(our_addr, our_base, _transform_device_ts(DEV_TS_A)) in sent_payloads
        assert encode_call_response_ack(our_addr, our_base, _transform_device_ts(DEV_TS_E)) in sent_payloads

        # Audio sender started with device RTPC req_id
        assert mock_receiver.start_audio_sender.call_count == 1
        args, kwargs = mock_receiver.start_audio_sender.call_args
        assert args[0] == 0xBBBB
        # TCP TX path is offered for TCP-media inbound sessions
        assert "tcp_send" in kwargs

    @pytest.mark.asyncio
    async def test_answer_inbound_already_answered_is_noop(self):
        """answer_inbound is a no-op when _device_rtpc_req_id is already set."""
        session, mock_client, mock_receiver, _, _ = self._make_session(device_rtpc_req_id=0x1234)
        await session.answer_inbound()
        mock_client.send_binary.assert_not_called()
        mock_receiver.start_audio_sender.assert_not_called()

    @pytest.mark.asyncio
    async def test_answer_inbound_no_op_when_no_receiver(self):
        """answer_inbound is a no-op (no raise) when receiver is None."""
        session, mock_client, _, _, _ = self._make_session()
        session._rtp_receiver = None
        await session.answer_inbound()  # must not raise
        mock_client.send_binary.assert_not_called()

    @pytest.mark.asyncio
    async def test_answer_inbound_device_rtpc_timeout_skips_audio(self):
        """If device RTPC open_event never fires, audio sender is NOT started."""
        import struct

        session, _, mock_receiver, _, _ = self._make_session(inbound_rtpc_pre_opened=False)

        DEV_TS_A = 0xAABBCCDD
        DEV_TS_E = 0x11223344
        rtpc_link_msg = struct.pack("<HI", 0x1840, DEV_TS_A) + struct.pack(">H", 0x000A)
        peer_msg = struct.pack("<HI", 0x1840, DEV_TS_E) + struct.pack(">H", 0x000E)

        async def run_and_inject():
            while session._answer_handoff is None:
                await asyncio.sleep(0)
            await session._answer_handoff.put(rtpc_link_msg)
            await session._answer_handoff.put(peer_msg)

        inject_task = asyncio.create_task(run_and_inject())
        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.05):
            with pytest.raises(VideoCallError):
                await session.answer_inbound()
        await inject_task

        mock_receiver.start_audio_sender.assert_not_called()

    @pytest.mark.asyncio
    async def test_answer_inbound_without_ctpp_channel_is_a_noop(self):
        """A session whose CTPP channel vanished cannot be answered."""
        session, mock_client, mock_receiver, _, _ = self._make_session()
        mock_client.get_channel = MagicMock(return_value=None)

        await session.answer_inbound()

        mock_client.send_binary.assert_not_awaited()
        mock_receiver.start_audio_sender.assert_not_called()

    @pytest.mark.asyncio
    async def test_short_handoff_frames_are_skipped(self):
        """Runt frames on the handoff queue are ignored, not unpacked."""
        session, mock_client, mock_receiver, _, _ = self._make_session()

        async def inject():
            while session._answer_handoff is None:
                await asyncio.sleep(0)
            await session._answer_handoff.put(b"\x40\x18\x00")  # 3 bytes — too short
            await session._answer_handoff.put(struct.pack("<HI", 0x1840, 0xAABBCCDD) + struct.pack(">H", 0x000A))
            await session._answer_handoff.put(struct.pack("<HI", 0x1840, 0x11223344) + struct.pack(">H", 0x000E))

        task = asyncio.create_task(inject())
        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.5):
            await session.answer_inbound()
        await task

        mock_receiver.start_audio_sender.assert_called_once()

    @pytest.mark.asyncio
    async def test_silent_device_stops_draining_at_the_deadline(self):
        """Without acceptance, leave audio stopped and allow a genuine retry."""
        session, _, mock_receiver, _, _ = self._make_session()

        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.05):
            assert await session.answer_inbound() is False

        assert session._answer_handoff is None
        mock_receiver.start_audio_sender.assert_not_called()
        assert session._device_rtpc_req_id == 0
        assert session.answered is False

    @pytest.mark.asyncio
    async def test_expired_deadline_skips_the_drain_entirely(self):
        """A zero response budget breaks before the first queue read."""
        session, mock_client, _, ctpp_ch, _ = self._make_session()

        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0):
            assert await session.answer_inbound() is False

        assert session._answer_handoff is None
        # SETUP_ACK only — no transform ACK, since nothing was drained
        assert mock_client.send_binary.await_count == 1

    @pytest.mark.asyncio
    async def test_retry_after_unaccepted_answer_still_requires_panel_acceptance(self):
        session, client, receiver, _, _ = self._make_session()
        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.01):
            assert await session.answer_inbound() is False
            assert await session.answer_inbound() is False
        assert client.send_binary.await_count == 2
        receiver.start_audio_sender.assert_not_called()
        assert not session.answered

    @pytest.mark.asyncio
    async def test_tcp_send_closure_targets_the_device_rtpc_channel(self):
        """The audio sender's TCP path frames onto the device's own RTPC channel."""
        session, mock_client, mock_receiver, _, device_rtpc = self._make_session()

        async def inject():
            while session._answer_handoff is None:
                await asyncio.sleep(0)
            await session._answer_handoff.put(struct.pack("<HI", 0x1840, 0xAABBCCDD) + struct.pack(">H", 0x000A))
            await session._answer_handoff.put(struct.pack("<HI", 0x1840, 0x11223344) + struct.pack(">H", 0x000E))

        task = asyncio.create_task(inject())
        with patch("custom_components.comelit_intercom.video_call.VIDEO_RESPONSE_TIMEOUT", 0.5):
            await session.answer_inbound()
        await task

        tcp_send = mock_receiver.start_audio_sender.call_args.kwargs["tcp_send"]
        await tcp_send(b"rtp-frame")
        mock_client.send_binary.assert_awaited_with(device_rtpc, b"rtp-frame")


# ---------------------------------------------------------------------------
# _forward_ring — mid-call ring forwarding (Phase 2)
# ---------------------------------------------------------------------------


class TestForwardRing:
    def _make_session(self, on_ring=None) -> VideoCallSession:
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._client = None
        session._rtp_receiver = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        session._answer_handoff = None
        session._on_ring = on_ring
        return session

    @staticmethod
    def _ring_frame(ring_ts: int = 0x27EEAB1C, addresses: tuple[str, ...] = ("SB100001", "SB000003")) -> bytes:
        buf = bytearray()
        buf += struct.pack("<H", 0x18C0)
        buf += struct.pack("<I", ring_ts)
        buf += struct.pack(">H", 0x0028)
        buf += struct.pack(">H", 0x0001)
        buf += b"\xff\xff\xff\xff"
        for addr in addresses:
            buf += addr.encode("ascii") + b"\x00"
        return bytes(buf)

    def test_forwards_entrance_and_ring_ts(self):
        rings = []
        session = self._make_session(on_ring=lambda addr, ts: rings.append((addr, ts)))
        session._forward_ring(self._ring_frame())
        assert rings == [("SB100001", 0x27EEAB1C)]

    def test_no_callback_is_noop(self):
        session = self._make_session(on_ring=None)
        session._forward_ring(self._ring_frame())  # must not raise

    def test_unparseable_frame_ignored(self):
        rings = []
        session = self._make_session(on_ring=lambda addr, ts: rings.append((addr, ts)))
        session._forward_ring(b"\x00\x01")
        assert rings == []

    def test_no_addresses_forwards_empty_entrance(self):
        rings = []
        session = self._make_session(on_ring=lambda addr, ts: rings.append((addr, ts)))
        session._forward_ring(self._ring_frame(addresses=()))
        assert rings == [("", 0x27EEAB1C)]

    def test_callback_exception_swallowed(self):
        def boom(addr, ts):
            raise RuntimeError("boom")

        session = self._make_session(on_ring=boom)
        session._forward_ring(self._ring_frame())  # must not raise

    @pytest.mark.asyncio
    async def test_monitor_forwards_18c0_without_ack(self):
        """0x18C0 in the monitor loop forwards the ring and sends NO ACK."""
        rings = []
        session = self._make_session(on_ring=lambda addr, ts: rings.append((addr, ts)))

        sent_data: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))
        frames = [self._ring_frame()]

        async def mock_read_response(channel):
            if frames:
                return frames.pop(0)
            session._active = False
            return b""

        mock_client.read_response = mock_read_response

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000031",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert rings == [("SB100001", 0x27EEAB1C)]
        assert sent_data == []  # no ACK for the new ring

    @pytest.mark.asyncio
    async def test_monitor_forwards_1860_in_alerting_and_still_acks(self):
        """0x1860/0x0001 (IN_ALERTING) forwards the ring AND keeps its normal ACK."""
        rings = []
        session = self._make_session(on_ring=lambda addr, ts: rings.append((addr, ts)))

        buf = bytearray()
        buf += struct.pack("<H", 0x1860)
        buf += struct.pack("<I", 0x11223344)
        buf += struct.pack(">H", 0x0001)
        buf += struct.pack(">H", 0x0000)
        buf += b"\xff\xff\xff\xff"
        buf += b"SB100001\x00"

        sent_data: list[bytes] = []
        mock_client = MagicMock()
        mock_client.send_binary = AsyncMock(side_effect=lambda ch, data: sent_data.append(data))
        frames = [bytes(buf)]

        async def mock_read_response(channel):
            if frames:
                return frames.pop(0)
            session._active = False
            return b""

        mock_client.read_response = mock_read_response

        await session._ctpp_monitor_loop(
            mock_client,
            MagicMock(),
            "SB0000031",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )

        assert rings == [("SB100001", 0x11223344)]
        assert len(sent_data) == 1  # existing transform ACK unchanged
        assert struct.unpack_from("<H", sent_data[0], 0)[0] == 0x1800


class TestForwardRingFloorTag:
    def _session(self, on_ring):
        session = VideoCallSession.__new__(VideoCallSession)
        session._video_quality = "native"
        session._active = True
        session._starting = False
        session._client = None
        session._rtp_receiver = None
        session._rtsp_server = None
        session._external_rtsp = False
        session._ctpp_lock = asyncio.Lock()
        session._call_counter = 0
        session._answer_handoff = None
        session._on_ring = on_ring
        cfg = MagicMock()
        cfg.apt_address = "SB000006"
        session._config = cfg
        return session

    @staticmethod
    def _tagged_ring(tag: bytes) -> bytes:
        buf = bytearray()
        buf += struct.pack("<H", 0x18C0)
        buf += struct.pack("<I", 0x27EEAB1C)
        buf += struct.pack(">H", 0x0028)
        buf += struct.pack(">H", 0x0001)
        buf += tag + b"\xff\xff\xff\xff"
        buf += b"SB100001\x00"
        return bytes(buf)

    def test_floor_ring_forwarded_as_own_apartment(self):
        rings = []
        self._session(lambda a, t: rings.append(a))._forward_ring(self._tagged_ring(b"FF"))
        assert rings == ["SB000006"]

    def test_entrance_ring_forwarded_as_entrance(self):
        rings = []
        self._session(lambda a, t: rings.append(a))._forward_ring(self._tagged_ring(b"PP"))
        assert rings == ["SB100001"]


# ---------------------------------------------------------------------------
# Remaining branches: short reads, timeouts, handoff, inbound media router
# ---------------------------------------------------------------------------


def _bare_session() -> VideoCallSession:
    session = VideoCallSession.__new__(VideoCallSession)
    session._video_quality = "native"
    session._active = True
    session._starting = False
    session._client = None
    session._rtp_receiver = None
    session._rtsp_server = None
    session._external_rtsp = False
    session._ctpp_lock = asyncio.Lock()
    session._call_counter = 0
    session._answer_handoff = None
    session._on_ring = None
    session._config = MagicMock()
    return session


class TestShortResponseGuards:
    @pytest.mark.asyncio
    async def test_codec_exchange_stops_on_short_response(self):
        session = _bare_session()
        client = MagicMock()
        client.send_binary = AsyncMock()
        client.read_response = AsyncMock(return_value=b"\x01")  # < 2 bytes

        counter = await session._run_codec_exchange(client, MagicMock(), "SB0000061", "SB100001", 0x10000000)
        assert counter == 0x10000000

    @pytest.mark.asyncio
    async def test_ack_device_rtpc_link_stops_on_short_response(self):
        session = _bare_session()
        client = MagicMock()
        client.send_binary = AsyncMock()
        client.read_response = AsyncMock(return_value=b"\x01")

        await session._ack_device_rtpc_link(client, MagicMock(), "SB0000061", "SB100001", 0x10000000)
        client.send_binary.assert_not_called()

    @pytest.mark.asyncio
    async def test_codec_exchange_tolerates_timeout(self):
        """A quiet device during codec negotiation is not fatal."""
        session = _bare_session()
        client = MagicMock()
        client.send_binary = AsyncMock()
        client.read_response = AsyncMock(side_effect=TimeoutError)

        counter = await session._run_codec_exchange(client, MagicMock(), "SB0000061", "SB100001", 0x10000000)
        assert isinstance(counter, int)


class TestTcpVideoLoopTimeout:
    @pytest.mark.asyncio
    async def test_timeout_continues_until_receiver_stops(self):
        """A quiet RTPC2 channel keeps the loop alive, it does not feed the receiver."""
        receiver = MagicMock()
        type(receiver).running = PropertyMock(side_effect=[True, True, False])
        client = MagicMock()
        calls = 0

        async def read(channel):
            nonlocal calls
            calls += 1
            raise TimeoutError

        client.read_response = read
        await VideoCallSession._tcp_video_loop(client, MagicMock(), receiver)
        assert calls == 2
        receiver.receive_tcp_rtp.assert_not_called()


class TestAnswerHandoffRouting:
    @pytest.mark.asyncio
    async def test_non_call_end_routed_to_handoff_queue(self):
        """While answering, 0x1840 traffic goes to the answer sequence."""
        session = _bare_session()
        session._answer_handoff = asyncio.Queue()
        frame = struct.pack("<H", 0x1840) + struct.pack("<I", 0x1000) + struct.pack(">H", 0x000A)

        client = MagicMock()
        client.send_binary = AsyncMock()
        frames = [frame]

        async def read(channel):
            if frames:
                return frames.pop(0)
            session._active = False
            return b""

        client.read_response = read
        await session._ctpp_monitor_loop(
            client,
            MagicMock(),
            "SB0000031",
            "SB100001",
            0x10000000,
            rtpc1_server_id=0xABCD,
            media_req_id=0x1234,
        )
        assert session._answer_handoff.get_nowait() == frame
        client.send_binary.assert_not_called()  # handoff consumes it instead of ACKing


class TestInboundMediaRouter:
    @pytest.mark.asyncio
    async def test_routes_both_channels_and_skips_short_frames(self):
        receiver = MagicMock()
        type(receiver).running = PropertyMock(side_effect=[True, False])
        rtpc1 = MagicMock()
        rtpc1.response_queue = asyncio.Queue()
        rtpc2 = MagicMock()
        rtpc2.response_queue = asyncio.Queue()
        rtpc1.response_queue.put_nowait(b"\x80\x08" + bytes(20))  # audio, long enough
        rtpc2.response_queue.put_nowait(b"\x01\x02")  # too short, ignored

        await VideoCallSession._tcp_inbound_media_router(MagicMock(), rtpc1, rtpc2, receiver)

        assert receiver.receive_tcp_rtp.call_count == 1

    @pytest.mark.asyncio
    async def test_empty_queues_are_harmless(self):
        receiver = MagicMock()
        type(receiver).running = PropertyMock(side_effect=[True, False])
        rtpc1 = MagicMock()
        rtpc1.response_queue = asyncio.Queue()
        rtpc2 = MagicMock()
        rtpc2.response_queue = asyncio.Queue()

        await VideoCallSession._tcp_inbound_media_router(MagicMock(), rtpc1, rtpc2, receiver)
        receiver.receive_tcp_rtp.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancellation_ends_the_router_quietly(self):
        """Session teardown cancels the router; that is not an error."""
        receiver = MagicMock()
        type(receiver).running = PropertyMock(return_value=True)
        rtpc1 = MagicMock()
        rtpc1.response_queue = asyncio.Queue()
        rtpc2 = MagicMock()
        rtpc2.response_queue = asyncio.Queue()

        with patch(
            "custom_components.comelit_intercom.video_call.asyncio.sleep",
            side_effect=asyncio.CancelledError,
        ):
            await VideoCallSession._tcp_inbound_media_router(MagicMock(), rtpc1, rtpc2, receiver)

    @pytest.mark.asyncio
    async def test_router_swallows_errors(self):
        receiver = MagicMock()
        type(receiver).running = PropertyMock(return_value=True)
        rtpc1 = MagicMock()
        rtpc1.response_queue = MagicMock()
        rtpc1.response_queue.get_nowait = MagicMock(side_effect=RuntimeError("boom"))
        await VideoCallSession._tcp_inbound_media_router(MagicMock(), rtpc1, MagicMock(), receiver)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [0x1860, 0x1840])
async def test_explicit_session_refusal_stops_codec_negotiation(prefix):
    client = MagicMock()
    rejected = struct.pack("<HI", prefix, 0xE46A0484) + struct.pack(">HH", 3, 0x000E) + struct.pack("<H", 8)
    client.read_response = AsyncMock(return_value=rejected)
    client.send_binary = AsyncMock()
    session = VideoCallSession(client, MagicMock())
    with pytest.raises(VideoCallError) as error:
        await session._run_codec_exchange(client, MagicMock(), "SB0000042", "SB100001", 1)
    assert error.value.translation_key == "video_session_refused"
    assert error.value.translation_placeholders == {"code": "8"}
    client.read_response.assert_awaited_once()
    client.send_binary.assert_not_awaited()


@pytest.mark.asyncio
async def test_call_end_before_first_media_never_renegotiates_or_restarts():
    client = MagicMock()
    client.read_response = AsyncMock(return_value=bytes.fromhex("40 18 7f 05 6d e7 00 03 00 0e 0d 00"))
    restart = MagicMock()
    session = VideoCallSession(client, MagicMock(), on_call_end=restart)
    session._active = True
    session._starting = True
    session._inline_reestablish = AsyncMock()
    await session._ctpp_monitor_loop(client, MagicMock(), "SB0000042", "SB100001", 1, 1, 2)
    session._inline_reestablish.assert_not_awaited()
    restart.assert_not_called()
    assert not session._recover_stalled_video(0)


async def test_cancelled_outbound_start_releases_unpublished_media():
    config, client, receiver, rtsp = TestStart()._make_mocks()
    session = TestStart()._make_session(config, client)
    receiver.start_control = AsyncMock(side_effect=asyncio.CancelledError)
    with (
        patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=receiver),
        patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=rtsp),
    ):
        with pytest.raises(asyncio.CancelledError):
            await session.start()
    receiver.stop.assert_awaited()
    assert session.active is False


async def test_cancelled_rtsp_start_releases_its_partially_started_server():
    config, client, receiver, rtsp = TestStart()._make_mocks()
    session = TestStart()._make_session(config, client)
    rtsp.start = AsyncMock(side_effect=asyncio.CancelledError)
    with (
        patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=receiver),
        patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=rtsp),
    ):
        with pytest.raises(asyncio.CancelledError):
            await session.start()
    rtsp.stop.assert_awaited()
    receiver.stop.assert_awaited()


async def test_cancelled_inbound_start_cancels_parallel_channel_opens():
    from custom_components.comelit_intercom.models import DeviceConfig

    cancelled = asyncio.Event()

    async def channel(name, *args, **kwargs):
        if name == "RTPC":
            raise asyncio.CancelledError
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    client = MagicMock(
        open_channel=AsyncMock(side_effect=channel), send_binary=AsyncMock(), close_media_channel=AsyncMock()
    )
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001", apt_subaddress=1))
    with pytest.raises(asyncio.CancelledError):
        await session.start_inbound("SB100001", 0x12345678)
    assert cancelled.is_set()
    assert not session.active


async def test_device_release_marks_call_inactive_before_callback_and_skips_second_hangup():
    client = MagicMock(send_binary=AsyncMock())
    callback = MagicMock()
    session = VideoCallSession(client, MagicMock(), on_release=callback)
    session._inbound = True
    session._active = True
    session._device_rtpc_req_id = 0x8D02
    session._call_counter = 0x010127C0
    packet = bytes.fromhex("40 18 40 27 01 01 00 03 00 0e 00")
    callback.side_effect = lambda _: (
        pytest.fail("Release callback ran before call became inactive") if session.active else None
    )
    assert await session._handle_device_release(client, MagicMock(), packet, "SB0000011", "SB100001")
    callback.assert_called_once_with(0)
    session._hangup_inbound = AsyncMock()
    session._cleanup = AsyncMock()
    await session.stop(reason="device released")
    session._hangup_inbound.assert_not_awaited()
    session._cleanup.assert_awaited_once()


@pytest.mark.parametrize("inbound", [False, True])
async def test_device_release_is_terminal_once_for_manual_and_incoming_calls(inbound):
    client = MagicMock(send_binary=AsyncMock())
    callback = MagicMock()
    session = VideoCallSession(client, MagicMock(), on_release=callback)
    session._inbound = inbound
    session._active = True
    session._call_counter = 0x01012740
    release = bytes.fromhex("60 18 c0 27 02 02 00 03 00 0e 00")
    for _ in range(2):
        assert await session._handle_device_release(client, MagicMock(), release, "SB0000011", "SB100001")
    assert not session.active
    callback.assert_called_once_with(0)
    assert client.send_binary.await_count == 2  # retransmits are acknowledged, not notified twice
    assert client.send_binary.call_args.args[1][2:4] == b"\x40\x27"


async def test_release_ack_failure_still_notifies_owner_and_clears_active_state():
    client = MagicMock(send_binary=AsyncMock(side_effect=ConnectionError("offline")))
    callback = MagicMock()
    session = VideoCallSession(client, MagicMock(), on_release=callback)
    session._active = True
    session._call_counter = 0x01012740
    with pytest.raises(ConnectionError):
        await session._handle_device_release(
            client, MagicMock(), bytes.fromhex("60 18 c0 27 02 02 00 03 00 0e 00"), "SB0000011", "SB100001"
        )
    assert not session.active
    callback.assert_called_once_with(0)


async def test_stale_release_on_another_connection_cannot_end_the_call():
    session = VideoCallSession(MagicMock(), MagicMock(), on_release=MagicMock())
    session._active = True
    session._call_counter = 0x01012741
    handled = await session._handle_device_release(
        MagicMock(), MagicMock(), bytes.fromhex("60 18 c0 27 02 02 00 03 00 0e 00"), "SB0000011", "SB100001"
    )
    assert not handled and session.active
    session._on_release.assert_not_called()


@pytest.mark.parametrize("answered", [False, True])
async def test_native_stop_uses_answer_acceptance_even_before_audio_handle_arrives(answered):
    session = VideoCallSession(MagicMock(), MagicMock())
    session._active = True
    session._inbound = True
    session._device_rtpc_req_id = 0
    session._answer_accepted = answered
    session._hangup_inbound = AsyncMock()
    session._cleanup = AsyncMock()
    await session.stop(reason="door-only answer finished")
    assert session._hangup_inbound.await_count == int(answered)
    session._cleanup.assert_awaited_once()


async def test_native_control_uses_observed_call_peer_not_the_entrance_address():
    from custom_components.comelit_intercom.ctp import build_ctp_packet
    from custom_components.comelit_intercom.models import DeviceConfig, Door

    client = MagicMock()
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001", apt_subaddress=7))
    session._active = session._inbound = True
    frame = build_ctp_packet(
        flags=0,
        connection=b"\x34\x12",
        sequence=1,
        acknowledgement=2,
        body=b"",
        source="SB000001",
        destination="SB0000017",
    )
    session._note_peer_frame(frame)
    target = Door(0, 0, "Exterior", "SB100001", 1)
    with patch("custom_components.comelit_intercom.video_call.execute_in_call_control", new=AsyncMock()) as run:
        await session.async_open_door_in_call(target)
    assert run.call_args.kwargs["peer_address"] == "SB000001"
    assert run.call_args.args[3] is target


def test_own_call_yields_a_reused_connection_to_an_incoming_invitation_without_fin():
    from custom_components.comelit_intercom.ctp import build_ctp_packet, encode_logaddr
    from custom_components.comelit_intercom.models import DeviceConfig

    callback = MagicMock()
    session = VideoCallSession(MagicMock(), DeviceConfig(apt_address="SB000001", apt_subaddress=7), on_release=callback)
    session._active = True
    session._call_counter = 0x44011234
    body = (
        b"\x00\x01"
        + encode_logaddr("SB100001")
        + encode_logaddr("SB000001")
        + bytes(6)
        + encode_logaddr("SB100001")
        + b"PP"
    )
    invite = build_ctp_packet(
        flags=0xC0,
        connection=b"\xb4\x12",
        sequence=0,
        acknowledgement=0,
        body=body,
        source="SB000001",
        destination="SB0000017",
    )
    session._forward_ring = MagicMock()
    assert session._yield_reused_connection_to_ring(invite)
    assert not session.active
    session._forward_ring.assert_called_once_with(invite)
    callback.assert_called_once_with(0)
    session._client.send_binary.assert_not_called()


async def test_device_release_ack_returns_to_the_observed_call_peer():
    from custom_components.comelit_intercom.ctp import build_ctp_packet, parse_ctp_packet

    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, MagicMock(), on_release=MagicMock())
    session._active = session._inbound = True
    session._call_counter = 0x44011234
    release = build_ctp_packet(
        flags=0x60,
        connection=b"\xb4\x12",
        sequence=2,
        acknowledgement=3,
        body=b"\x00\x0e\x00",
        source="SB000001",
        destination="SB0000017",
    )
    session._note_peer_frame(release)
    assert await session._handle_device_release(client, MagicMock(), release, "SB0000017", "SB100001")
    reply = parse_ctp_packet(client.send_binary.call_args.args[1])
    assert reply.destination == "SB000001"
    assert reply.source == "SB0000017"


async def test_active_call_ack_uses_its_observed_peer_endpoint():
    from custom_components.comelit_intercom.ctp import build_ctp_packet, parse_ctp_packet

    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, MagicMock())
    session._call_counter = 0x44011234
    keepalive = build_ctp_packet(
        flags=0x40,
        connection=b"\xb4\x12",
        sequence=2,
        acknowledgement=3,
        body=b"",
        source="SB000001",
        destination="SB0000017",
    )
    session._note_peer_frame(keepalive)
    await session._ack_active_message(client, MagicMock(), "SB0000017", "SB100001", keepalive)
    reply = parse_ctp_packet(client.send_binary.call_args.args[1])
    assert reply.destination == "SB000001"


def test_echoed_local_address_does_not_replace_the_call_peer():
    from custom_components.comelit_intercom.ctp import build_ctp_packet
    from custom_components.comelit_intercom.models import DeviceConfig

    session = VideoCallSession(MagicMock(), DeviceConfig(apt_address="SB000001", apt_subaddress=7))
    session._call_peer_address = "SB100001"
    echo = build_ctp_packet(
        flags=0,
        connection=b"\x34\x12",
        sequence=1,
        acknowledgement=2,
        body=b"",
        source="SB0000017",
        destination="SB100001",
    )
    session._note_peer_frame(echo)
    assert session._call_peer_address == "SB100001"


async def test_failed_outgoing_media_start_hangs_up_before_discarding_device_handle():
    """A 15-second no-media timeout must release the panel, not just local sockets."""
    factory = TestStart()
    config, client, receiver, rtsp = factory._make_mocks(no_media=True)
    session = factory._make_session(config, client)

    async def hangup():
        assert session.active
        assert session._outbound_device_rtpc is not None
        assert session.rtp_receiver is receiver

    session._hangup_outbound = AsyncMock(side_effect=hangup)
    with (
        patch("custom_components.comelit_intercom.video_call.RtpReceiver", return_value=receiver),
        patch("custom_components.comelit_intercom.video_call.LocalRtspServer", return_value=rtsp),
        patch("custom_components.comelit_intercom.video_call.ctpp_init_sequence", AsyncMock()),
        pytest.raises(VideoCallError),
    ):
        await session.start()
    session._hangup_outbound.assert_awaited_once()
    assert not session.active
    assert session.rtp_receiver is None


async def test_outgoing_hangup_stops_after_bounded_unrelated_replies():
    client = MagicMock(
        send_binary=AsyncMock(), read_response=AsyncMock(return_value=b""), close_media_channel=AsyncMock()
    )
    session = VideoCallSession(client, MagicMock(apt_address="SB000001", apt_subaddress=1))
    session._outbound_entrance = "SB100001"
    with pytest.raises(TimeoutError, match="hangup acknowledgment"):
        await session._hangup_outbound()
    assert client.read_response.await_count == 64
    await session._cleanup()
