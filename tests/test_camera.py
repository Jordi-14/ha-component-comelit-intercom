"""Tests for camera entities — placeholder image and stream_source gating."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.camera.webrtc import WebRTCClientConfiguration
from webrtc_models import RTCConfiguration, RTCIceServer

import pytest

from custom_components.comelit_intercom.camera import (
    ComelitCamera,
    ComelitIntercomCamera,
)
from custom_components.comelit_intercom.models import Camera as CameraModel
from custom_components.comelit_intercom.models import PushEvent
from custom_components.comelit_intercom.placeholder import PLACEHOLDER_JPEG

# ---------------------------------------------------------------------------
# Placeholder JPEG validity
# ---------------------------------------------------------------------------


def test_placeholder_jpeg_valid():
    """Placeholder JPEG starts with SOI and ends with EOI markers."""
    assert PLACEHOLDER_JPEG[:2] == b"\xff\xd8"  # SOI
    assert PLACEHOLDER_JPEG[-2:] == b"\xff\xd9"  # EOI
    assert len(PLACEHOLDER_JPEG) > 100


# ---------------------------------------------------------------------------
# Camera fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def camera() -> ComelitIntercomCamera:
    """Create a ComelitIntercomCamera with a mocked coordinator."""
    coordinator = MagicMock()
    coordinator.video_session = None
    coordinator.device_config = MagicMock()
    coordinator._video_ready_event = asyncio.Event()
    coordinator.async_ensure_video = AsyncMock(return_value=False)
    coordinator.async_stop_video = AsyncMock()
    coordinator.inbound_ring_pending = False
    coordinator.conversation.connection = None
    cam = ComelitIntercomCamera(coordinator, "test_entry")
    return cam


# ---------------------------------------------------------------------------
# async_camera_image
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_camera_image_returns_placeholder_when_no_session(camera):
    """async_camera_image returns placeholder JPEG when no video session."""
    result = await camera.async_camera_image()
    assert result is PLACEHOLDER_JPEG


@pytest.mark.asyncio
async def test_camera_image_returns_placeholder_when_session_inactive(camera):
    """async_camera_image returns placeholder when session exists but inactive."""
    session = MagicMock()
    session.active = False
    camera.coordinator.video_session = session

    result = await camera.async_camera_image()
    assert result is PLACEHOLDER_JPEG


@pytest.mark.asyncio
async def test_camera_image_returns_frame_when_active(camera):
    """async_camera_image returns RTP frame when session is active."""
    fake_frame = b"\xff\xd8fake_jpeg\xff\xd9"
    session = MagicMock()
    session.active = True
    session.rtp_receiver = MagicMock()
    session.rtp_receiver.get_jpeg_frame = AsyncMock(return_value=fake_frame)
    camera.coordinator.video_session = session

    result = await camera.async_camera_image()
    assert result == fake_frame


@pytest.mark.asyncio
async def test_camera_image_returns_placeholder_when_receiver_missing(camera):
    """An active session whose receiver has already been torn down shows the placeholder."""
    session = MagicMock()
    session.active = True
    session.rtp_receiver = None
    camera.coordinator.video_session = session

    assert await camera.async_camera_image() is PLACEHOLDER_JPEG


@pytest.mark.asyncio
async def test_camera_image_falls_back_to_latest_frame_on_timeout(camera):
    """A slow decoder yields the last decoded frame rather than nothing."""
    stale = b"\xff\xd8stale\xff\xd9"
    session = MagicMock()
    session.active = True
    session.rtp_receiver = MagicMock()
    session.rtp_receiver.get_jpeg_frame = AsyncMock(side_effect=TimeoutError)
    session.rtp_receiver.latest_frame = stale
    camera.coordinator.video_session = session

    assert await camera.async_camera_image() == stale


# ---------------------------------------------------------------------------
# stream_source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_source_returns_url_when_session_active(camera):
    """stream_source returns RTSP URL when a session exists."""
    camera.coordinator.video_session = MagicMock()
    camera.coordinator.rtsp_url = "rtsp://127.0.0.1:12345/intercom"

    url = await camera.stream_source()
    assert url == "rtsp://127.0.0.1:12345/intercom"


def _start_session_on_ensure(camera, *, started=True):
    async def ensure():
        camera.coordinator.video_session = MagicMock()
        return started

    camera.coordinator.async_ensure_video = AsyncMock(side_effect=ensure)


@pytest.mark.asyncio
async def test_stream_source_starts_call_when_idle(camera):
    """A stream consumer (HomeKit, HLS) with no session starts the intercom call."""
    _wire_hass(camera)
    camera.coordinator.rtsp_url = "rtsp://127.0.0.1:12345/intercom"
    _start_session_on_ensure(camera)

    url = await camera.stream_source()

    assert url == "rtsp://127.0.0.1:12345/intercom"
    camera.coordinator.async_ensure_video.assert_awaited_once()
    assert camera._stream_hangup_task is not None
    camera._stream_hangup_task.cancel()


@pytest.mark.asyncio
async def test_stream_source_joining_running_start_does_not_own_call(camera):
    """Waiting on a start already in flight returns the URL but arms no hangup."""
    camera.hass = MagicMock()
    camera.coordinator.rtsp_url = "rtsp://127.0.0.1:12345/intercom"
    _start_session_on_ensure(camera, started=False)

    assert await camera.stream_source() == "rtsp://127.0.0.1:12345/intercom"
    camera.hass.async_create_background_task.assert_not_called()


@pytest.mark.asyncio
async def test_stream_source_returns_none_when_start_fails(camera):
    camera.coordinator.async_ensure_video = AsyncMock(side_effect=RuntimeError("Not connected"))
    assert await camera.stream_source() is None


@pytest.mark.asyncio
async def test_stream_source_returns_none_when_no_session_after_start(camera):
    """A start that waited out without producing a session yields no URL."""
    camera.coordinator.async_ensure_video = AsyncMock(return_value=False)
    assert await camera.stream_source() is None


class TestStreamIdleHangup:
    """Calls started for stream consumers end once no RTSP client is left."""

    @pytest.fixture(autouse=True)
    def _fast_timers(self):
        with (
            patch("custom_components.comelit_intercom.camera.STREAM_IDLE_POLL", 0),
            patch("custom_components.comelit_intercom.camera.STREAM_IDLE_HANGUP_DELAY", 0),
            patch("custom_components.comelit_intercom.camera.STREAM_CONNECT_GRACE", 0),
        ):
            yield

    @pytest.mark.asyncio
    async def test_hangs_up_after_last_client_leaves(self, camera):
        camera.coordinator.video_session = MagicMock()
        counts = iter([1, 1, 0])
        type(camera.coordinator.rtsp_server).client_count = property(lambda _: next(counts, 0))

        await camera._hangup_when_stream_idle()

        camera.coordinator.request_video_stop.assert_called_once()
        camera.coordinator.async_stop_video.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_waits_for_first_client_within_grace(self, camera):
        """No hangup while the consumer is still connecting."""
        camera.coordinator.video_session = MagicMock()
        camera.coordinator.rtsp_server.client_count = 0
        polls = 0

        async def fake_sleep(_):
            nonlocal polls
            polls += 1
            if polls == 3:
                camera.coordinator.video_session = None

        with (
            patch("custom_components.comelit_intercom.camera.STREAM_CONNECT_GRACE", 3600),
            patch("custom_components.comelit_intercom.camera.asyncio.sleep", fake_sleep),
        ):
            await camera._hangup_when_stream_idle()

        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_session_ending_on_its_own_stops_watch(self, camera):
        camera.coordinator.video_session = None
        await camera._hangup_when_stream_idle()
        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ring_or_webrtc_viewer_keeps_call(self, camera):
        camera.coordinator.video_session = MagicMock()
        camera.coordinator.rtsp_server.client_count = 0
        camera.coordinator.inbound_ring_pending = True
        await camera._hangup_when_stream_idle()

        camera.coordinator.inbound_ring_pending = False
        camera._webrtc_sessions["s"] = (MagicMock(), MagicMock())
        await camera._hangup_when_stream_idle()

        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_only_one_watch_task(self, camera):
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        camera.coordinator.rtsp_server.client_count = 1
        with patch("custom_components.comelit_intercom.camera.STREAM_IDLE_POLL", 3600):
            camera._schedule_stream_idle_hangup()
            first = camera._stream_hangup_task
            camera._schedule_stream_idle_hangup()
            assert camera._stream_hangup_task is first
            first.cancel()


# ---------------------------------------------------------------------------
# Doorbell push guard
# ---------------------------------------------------------------------------


def test_on_push_skips_when_already_active(camera):
    """_on_push does not start video if session already active."""
    session = MagicMock()
    session.active = True
    camera.coordinator.video_session = session
    camera.hass = MagicMock()

    event = PushEvent(event_type="ring")
    camera._on_push(event)

    camera.hass.async_create_task.assert_not_called()


def test_on_push_does_not_auto_start_video(camera):
    """_on_push no longer auto-starts video — user controls video via button or automation."""
    camera.coordinator.video_session = None
    camera.hass = MagicMock()

    event = PushEvent(event_type="ring")
    camera._on_push(event)

    camera.hass.async_create_task.assert_not_called()


# ---------------------------------------------------------------------------
# ComelitCamera (external RTSP camera)
# ---------------------------------------------------------------------------


class TestComelitCamera:
    def _make_camera(self, rtsp_url: str = "rtsp://192.168.1.200/stream") -> ComelitCamera:
        coordinator = MagicMock()
        coordinator.host = "192.168.1.111"
        cam_model = CameraModel(id=5, name="Entrance", rtsp_url=rtsp_url)
        return ComelitCamera(coordinator, cam_model, "entry_abc")

    def test_init_sets_unique_id_and_name(self):
        cam = self._make_camera()
        assert cam._attr_unique_id == "entry_abc_camera_5"
        assert cam._attr_name == "Entrance"
        assert cam._entry_id == "entry_abc"

    def test_device_info_returns_dict(self):
        cam = self._make_camera()
        info = cam.device_info
        # HA 2026.11 exposes DeviceInfo as an attribute container, not a dict.
        if isinstance(info, dict):
            ids = info.get("identifiers", set())
            manufacturer = info.get("manufacturer")
        else:
            ids = getattr(info, "identifiers", set())
            manufacturer = getattr(info, "manufacturer", None)
        assert manufacturer == "Comelit"
        assert ids == info.identifiers

    @pytest.mark.asyncio
    async def test_stream_source_returns_url(self):
        cam = self._make_camera("rtsp://192.168.1.200/stream")
        url = await cam.stream_source()
        assert url is not None
        assert "rtsp" in url

    @pytest.mark.asyncio
    async def test_stream_source_returns_none_when_no_url(self):
        cam = self._make_camera("")
        url = await cam.stream_source()
        assert url is None


# ---------------------------------------------------------------------------
# ComelitIntercomCamera — is_streaming property
# ---------------------------------------------------------------------------


def test_is_streaming_false_when_no_session(camera):
    camera.coordinator.video_session = None
    assert camera.is_streaming is False


def test_is_streaming_true_when_session_exists(camera):
    camera.coordinator.video_session = MagicMock()
    assert camera.is_streaming is True


# ---------------------------------------------------------------------------
# ComelitIntercomCamera — lifecycle callbacks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_added_to_hass_registers_all_callbacks(camera):
    camera.coordinator.add_push_callback = MagicMock(return_value=lambda: None)
    camera.coordinator.add_stop_video_callback = MagicMock(return_value=lambda: None)
    camera.coordinator.add_video_state_change_callback = MagicMock(return_value=lambda: None)

    await camera.async_added_to_hass()

    camera.coordinator.add_push_callback.assert_called_once()
    camera.coordinator.add_stop_video_callback.assert_called_once()
    camera.coordinator.add_video_state_change_callback.assert_called_once()
    assert camera._remove_push_cb is not None
    assert camera._remove_stop_video_cb is not None
    assert camera._remove_state_cb is not None


@pytest.mark.asyncio
async def test_async_will_remove_from_hass_clears_callbacks(camera):
    removed: list = []
    camera._remove_push_cb = lambda: removed.append("push")
    camera._remove_stop_video_cb = lambda: removed.append("stop")
    camera._remove_state_cb = lambda: removed.append("state")
    camera.coordinator.async_stop_video = AsyncMock()

    await camera.async_will_remove_from_hass()

    assert "push" in removed
    assert "stop" in removed
    assert "state" in removed
    assert camera._remove_push_cb is None
    assert camera._remove_stop_video_cb is None
    assert camera._remove_state_cb is None
    camera.coordinator.async_stop_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_will_remove_from_hass_no_callbacks_no_error(camera):
    camera._remove_push_cb = None
    camera._remove_stop_video_cb = None
    camera._remove_state_cb = None
    camera.coordinator.async_stop_video = AsyncMock()
    await camera.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_async_video_state_changed(camera):
    camera.async_refresh_providers = AsyncMock()
    camera.async_write_ha_state = MagicMock()
    await camera._async_video_state_changed()
    camera.async_refresh_providers.assert_awaited_once()
    camera.async_write_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# ComelitIntercomCamera — _async_stop_ha_stream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_ha_stream_noop_when_no_stream(camera):
    camera.stream = None
    await camera._async_stop_ha_stream()  # must not raise


@pytest.mark.asyncio
async def test_stop_ha_stream_stops_stream(camera):
    mock_stream = MagicMock()
    mock_stream.stop = AsyncMock()
    camera.stream = mock_stream
    await camera._async_stop_ha_stream()
    mock_stream.stop.assert_awaited_once()
    assert camera.stream is None


@pytest.mark.asyncio
async def test_stop_ha_stream_handles_stop_exception(camera):
    mock_stream = MagicMock()
    mock_stream.stop = AsyncMock(side_effect=RuntimeError("stop failed"))
    camera.stream = mock_stream
    await camera._async_stop_ha_stream()  # must not raise
    assert camera.stream is None


# ---------------------------------------------------------------------------
# async_setup_entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_camera_setup_entry_creates_external_and_intercom(camera):
    from custom_components.comelit_intercom.camera import async_setup_entry

    cam_model = CameraModel(id=1, name="Cam1", rtsp_url="rtsp://cam/stream")
    coordinator = MagicMock()
    coordinator._video_ready_event = asyncio.Event()
    coordinator.video_session = None
    coordinator.device_config = MagicMock(
        cameras=[cam_model],
        doors=[MagicMock()],
    )
    entry = MagicMock()
    entry.runtime_data = coordinator
    entry.entry_id = "entry_abc"
    added: list = []
    with patch("custom_components.comelit_intercom.camera.entity_platform.async_get_current_platform") as platform:
        await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
    platform.return_value.async_register_entity_service.assert_called_once()
    assert len(added) == 2
    assert isinstance(added[0], ComelitCamera)
    assert isinstance(added[1], ComelitIntercomCamera)


@pytest.mark.asyncio
async def test_camera_setup_entry_no_config_returns_early():
    from custom_components.comelit_intercom.camera import async_setup_entry

    coordinator = MagicMock()
    coordinator.device_config = None
    entry = MagicMock()
    entry.runtime_data = coordinator
    added: list = []
    await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
    assert len(added) == 0


@pytest.mark.asyncio
async def test_camera_setup_entry_skips_camera_without_rtsp():
    from custom_components.comelit_intercom.camera import async_setup_entry

    cam_no_url = CameraModel(id=2, name="NoCam", rtsp_url="")
    coordinator = MagicMock()
    coordinator._video_ready_event = asyncio.Event()
    coordinator.video_session = None
    coordinator.device_config = MagicMock(cameras=[cam_no_url], doors=[])
    entry = MagicMock()
    entry.runtime_data = coordinator
    entry.entry_id = "entry_abc"
    added: list = []
    await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
    assert len(added) == 1


# ---------------------------------------------------------------------------
# go2rtc WebSocket signaling (offer / candidate / close)
# ---------------------------------------------------------------------------


class _FakeWsMsg:
    def __init__(self, data: dict | None, msg_type=None):
        import aiohttp as _aiohttp

        self.type = msg_type if msg_type is not None else _aiohttp.WSMsgType.TEXT
        self._data = data

    def json(self):
        return self._data


class _FakeWs:
    def __init__(self, messages: list[_FakeWsMsg]):
        self._messages = list(messages)
        self.sent: list[dict] = []
        self.closed = False
        self.send_json = AsyncMock(side_effect=self._record)

    async def _record(self, payload):
        self.sent.append(payload)

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._messages:
            return self._messages.pop(0)
        raise StopAsyncIteration


def _wire_hass(cam):
    """Give the entity a hass whose background tasks actually run."""
    hass = MagicMock()
    # Empty dict, not a MagicMock: get_go2rtc() must take its legacy fallback
    # path here (the managed go2rtc config is absent in these unit tests).
    hass.data = {}
    hass.async_create_background_task = lambda coro, name: asyncio.get_event_loop().create_task(coro)
    cam.hass = hass
    cam.async_get_webrtc_client_configuration = MagicMock(
        return_value=WebRTCClientConfiguration(configuration=RTCConfiguration())
    )
    return hass


def _session_with_ws(ws):
    session = MagicMock()
    session.ws_connect = AsyncMock(return_value=ws)
    return session


class TestWebRtcSignaling:
    @pytest.mark.asyncio
    async def test_offer_answer_candidate_flow(self, camera):
        _wire_hass(camera)
        ws = _FakeWs(
            [
                _FakeWsMsg({"type": "webrtc", "value": {"type": "answer", "sdp": "v=0\r\nanswer"}}),
                _FakeWsMsg({"type": "webrtc/candidate", "value": "candidate:1 1 udp 1 1.2.3.4 8555 typ host"}),
                _FakeWsMsg({"type": "unknown/thing", "value": "x"}),
            ]
        )
        sent = []
        session = _session_with_ws(ws)
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("v=0\r\noffer", "sess1", sent.append)
            await asyncio.sleep(0.05)

        session.ws_connect.assert_awaited_once()
        assert session.ws_connect.call_args.args[0].startswith("http://localhost:11984/api/ws?src=comelit_intercom_")
        assert ws.sent[0] == {"type": "webrtc", "value": {"type": "offer", "sdp": "v=0\r\noffer", "ice_servers": []}}
        kinds = [type(m).__name__ for m in sent]
        assert "WebRTCAnswer" in kinds
        assert "WebRTCCandidate" in kinds
        camera.close_webrtc_session("sess1")
        await asyncio.sleep(0)
        assert "sess1" not in camera._webrtc_sessions

    @pytest.mark.asyncio
    async def test_non_text_frame_ends_the_listener(self, camera):
        """A BINARY/CLOSE frame from go2rtc stops the loop; later frames are ignored."""
        import aiohttp as _aiohttp

        _wire_hass(camera)
        ws = _FakeWs(
            [
                _FakeWsMsg(None, msg_type=_aiohttp.WSMsgType.BINARY),
                _FakeWsMsg({"type": "webrtc", "value": {"type": "answer", "sdp": "v=0\r\nanswer"}}),
            ]
        )
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess_bin", sent.append)
            await asyncio.sleep(0.05)
        assert sent == []
        camera.close_webrtc_session("sess_bin")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_listener_swallows_stream_errors(self, camera):
        """A malformed frame must not surface as an unhandled background-task error."""
        _wire_hass(camera)
        bad = _FakeWsMsg({"type": "webrtc", "value": {"type": "answer", "sdp": "x"}})
        bad.json = MagicMock(side_effect=ValueError("not json"))
        ws = _FakeWs([bad])
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess_bad", sent.append)
            await asyncio.sleep(0.05)
        assert sent == []
        camera.close_webrtc_session("sess_bad")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_go2rtc_error_message_forwarded(self, camera):
        _wire_hass(camera)
        ws = _FakeWs([_FakeWsMsg({"type": "error", "value": "stream not found"})])
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess2", sent.append)
            await asyncio.sleep(0.05)
        assert any(type(m).__name__ == "WebRTCError" for m in sent)
        camera.close_webrtc_session("sess2")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_offer_starts_intercom_video_before_go2rtc(self, camera):
        """Opening the camera starts the call; go2rtc is only contacted after."""
        _wire_hass(camera)
        order = []
        camera.coordinator.async_ensure_video = AsyncMock(side_effect=lambda: order.append("video"))
        ws = _FakeWs([])
        session = _session_with_ws(ws)
        session.ws_connect = AsyncMock(side_effect=lambda *a, **k: order.append("go2rtc") or ws)
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess_v", lambda m: None)
        assert order == ["video", "go2rtc"]
        camera.close_webrtc_session("sess_v")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_candidates_during_video_start_are_forwarded_after_offer(self, camera):
        """Browser candidates trickled while the call starts reach go2rtc, after the offer."""
        from webrtc_models import RTCIceCandidateInit

        _wire_hass(camera)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start():
            started.set()
            await release.wait()

        camera.coordinator.async_ensure_video = AsyncMock(side_effect=slow_start)
        ws = _FakeWs([])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            offer = asyncio.ensure_future(camera.async_handle_async_webrtc_offer("sdp", "sess_b", lambda m: None))
            await started.wait()
            await camera.async_on_webrtc_candidate(
                "sess_b", RTCIceCandidateInit("candidate:1 1 udp 1 1.2.3.4 1 typ host")
            )
            release.set()
            await offer
        assert ws.sent == [
            {"type": "webrtc", "value": {"type": "offer", "sdp": "sdp", "ice_servers": []}},
            {"type": "webrtc/candidate", "value": "candidate:1 1 udp 1 1.2.3.4 1 typ host"},
        ]
        camera.close_webrtc_session("sess_b")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_close_during_video_start_skips_go2rtc(self, camera):
        _wire_hass(camera)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start():
            started.set()
            await release.wait()

        camera.coordinator.async_ensure_video = AsyncMock(side_effect=slow_start)
        session = MagicMock()
        session.ws_connect = AsyncMock()
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            offer = asyncio.ensure_future(camera.async_handle_async_webrtc_offer("sdp", "sess_c", lambda m: None))
            await started.wait()
            camera.close_webrtc_session("sess_c")
            release.set()
            await offer
        session.ws_connect.assert_not_awaited()
        assert "sess_c" not in camera._pending_candidates

    @pytest.mark.asyncio
    async def test_viewer_closing_during_call_start_still_hangs_up(self, camera):
        """Open-then-close before video flows must not leave the call running for 120 s."""
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start():
            started.set()
            await release.wait()
            return True

        camera.coordinator.async_ensure_video = AsyncMock(side_effect=slow_start)
        session = MagicMock()
        session.ws_connect = AsyncMock()
        with (
            patch(
                "custom_components.comelit_intercom.camera.go2rtc_endpoint",
                return_value=(session, "http://localhost:11984"),
            ),
            patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0),
        ):
            offer = asyncio.ensure_future(camera.async_handle_async_webrtc_offer("sdp", "sess_q", lambda m: None))
            await started.wait()
            camera.close_webrtc_session("sess_q")
            assert camera._hangup_task is None  # call not marked viewer-started yet
            release.set()
            await offer
            await camera._hangup_task
        session.ws_connect.assert_not_awaited()
        camera.coordinator.async_stop_video.assert_awaited_once()

    async def _open_view(self, camera, session_id, *, started):
        camera.coordinator.async_ensure_video = AsyncMock(return_value=started)
        ws = _FakeWs([])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", session_id, lambda m: None)

    @pytest.mark.asyncio
    async def test_last_viewer_leaving_hangs_up_viewer_started_call(self, camera):
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        await self._open_view(camera, "v1", started=True)
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            camera.close_webrtc_session("v1")
            await camera._hangup_task
        camera.coordinator.request_video_stop.assert_called_once()
        camera.coordinator.async_stop_video.assert_awaited_once()
        assert camera._viewer_started_video is False

    @pytest.mark.asyncio
    async def test_call_not_started_by_viewer_is_left_running(self, camera):
        """A call from the Start button or a ring keeps running after the viewer leaves."""
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        await self._open_view(camera, "v2", started=False)
        camera.close_webrtc_session("v2")
        await asyncio.sleep(0)
        assert camera._hangup_task is None
        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reopening_within_grace_period_keeps_call(self, camera):
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        await self._open_view(camera, "v3", started=True)
        camera.close_webrtc_session("v3")
        pending = camera._hangup_task
        await self._open_view(camera, "v4", started=False)
        await asyncio.sleep(0)
        assert pending.cancelled()
        camera.coordinator.async_stop_video.assert_not_awaited()
        assert camera._viewer_started_video is True
        camera._cancel_hangup()
        camera._webrtc_sessions.pop("v4")[1].cancel()

    @pytest.mark.asyncio
    async def test_other_viewer_still_watching_defers_hangup(self, camera):
        _wire_hass(camera)
        camera.coordinator.video_session = MagicMock()
        await self._open_view(camera, "v5", started=True)
        await self._open_view(camera, "v6", started=False)
        camera.close_webrtc_session("v5")
        assert camera._hangup_task is None
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            camera.close_webrtc_session("v6")
            await camera._hangup_task
        camera.coordinator.async_stop_video.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hangup_skipped_when_viewer_returns_or_ring_pending(self, camera):
        _wire_hass(camera)
        # A viewer reappears after the task was scheduled but before it fires.
        camera._viewer_started_video = True
        camera._pending_candidates["late"] = []
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            await camera._hangup_after_last_viewer()
        assert camera._viewer_started_video is True
        camera._pending_candidates.clear()
        # A doorbell ring took over the session — never cut the visitor off.
        camera.coordinator.video_session = MagicMock()
        camera.coordinator.inbound_ring_pending = True
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            await camera._hangup_after_last_viewer()
        camera.coordinator.async_stop_video.assert_not_awaited()
        # Session already ended on its own.
        camera._viewer_started_video = True
        camera.coordinator.inbound_ring_pending = False
        camera.coordinator.video_session = None
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            await camera._hangup_after_last_viewer()
        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_video_start_failure_sends_error_without_go2rtc(self, camera):
        _wire_hass(camera)
        camera.coordinator.async_ensure_video = AsyncMock(side_effect=RuntimeError("UDPM timeout"))
        session = MagicMock()
        session.ws_connect = AsyncMock()
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess_f", sent.append)
        assert [type(m).__name__ for m in sent] == ["WebRTCError"]
        assert sent[0].code == "video_start_failed"
        session.ws_connect.assert_not_awaited()
        assert "sess_f" not in camera._webrtc_sessions

    @pytest.mark.asyncio
    async def test_ws_connect_failure_sends_error(self, camera):
        _wire_hass(camera)
        session = MagicMock()
        session.ws_connect = AsyncMock(side_effect=OSError("refused"))
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess3", sent.append)
        assert len(sent) == 1
        assert type(sent[0]).__name__ == "WebRTCError"
        assert "sess3" not in camera._webrtc_sessions

    @pytest.mark.asyncio
    async def test_offer_send_failure_sends_error_and_cleans_up(self, camera):
        _wire_hass(camera)
        ws = _FakeWs([])
        ws.send_json = AsyncMock(side_effect=ConnectionError("gone"))
        sent = []
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess4", sent.append)
            await asyncio.sleep(0)
        assert any(type(m).__name__ == "WebRTCError" for m in sent)
        assert "sess4" not in camera._webrtc_sessions

    @pytest.mark.asyncio
    async def test_candidate_forwarded_to_session(self, camera):
        from webrtc_models import RTCIceCandidateInit

        _wire_hass(camera)
        ws = _FakeWs([])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess5", lambda m: None)
        await camera.async_on_webrtc_candidate("sess5", RTCIceCandidateInit("candidate:9 1 udp 1 5.6.7.8 1 typ host"))
        assert {"type": "webrtc/candidate", "value": "candidate:9 1 udp 1 5.6.7.8 1 typ host"} in ws.sent
        camera.close_webrtc_session("sess5")
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_candidate_unknown_session_ignored(self, camera):
        from webrtc_models import RTCIceCandidateInit

        await camera.async_on_webrtc_candidate("nope", RTCIceCandidateInit("candidate:1"))  # must not raise

    @pytest.mark.asyncio
    async def test_candidate_send_failure_swallowed(self, camera):
        from webrtc_models import RTCIceCandidateInit

        _wire_hass(camera)
        ws = _FakeWs([])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess6", lambda m: None)
        ws.send_json = AsyncMock(side_effect=ConnectionError("gone"))
        await camera.async_on_webrtc_candidate("sess6", RTCIceCandidateInit("candidate:1"))  # must not raise
        camera.close_webrtc_session("sess6")
        await asyncio.sleep(0)

    def test_close_unknown_session_noop(self, camera):
        camera.close_webrtc_session("ghost")  # must not raise

    @pytest.mark.asyncio
    async def test_close_cancels_task_and_closes_ws(self, camera):
        _wire_hass(camera)
        ws = _FakeWs([_FakeWsMsg(None, msg_type=__import__("aiohttp").WSMsgType.BINARY)])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer("sdp", "sess7", lambda m: None)
        camera.close_webrtc_session("sess7")
        await asyncio.sleep(0.05)
        assert ws.closed
        assert "sess7" not in camera._webrtc_sessions


# ---------------------------------------------------------------------------
# Two-way audio capability (HA 2026.11+)
# ---------------------------------------------------------------------------


def test_two_way_audio_capability_declared_when_supported():
    """On HA with CameraEntityCapabilities the intercom camera declares talk-back."""
    from dataclasses import dataclass

    from custom_components.comelit_intercom import camera as camera_mod

    @dataclass(frozen=True, kw_only=True)
    class _Caps:
        two_way_audio: bool = False

    coordinator = MagicMock()
    with patch.object(camera_mod, "CameraEntityCapabilities", _Caps):
        cam = ComelitIntercomCamera(coordinator, "test_entry")
    assert cam._attr_camera_entity_capabilities == _Caps(two_way_audio=True)


@pytest.fixture(autouse=True)
def camera_platform_context():
    with patch(
        "custom_components.comelit_intercom.camera.entity_platform.async_get_current_platform", return_value=MagicMock()
    ):
        yield


class TestSnapshotViewerHandoff:
    @staticmethod
    def prepare(camera):
        session = MagicMock()
        session.rtp_receiver.get_jpeg_frame = AsyncMock(return_value=b"jpeg")

        async def ensure(**kwargs):
            owned = camera.coordinator.video_session is None
            camera.coordinator.video_session = session
            return owned

        camera.coordinator.rtsp_server = None
        camera.coordinator._viewer_intents = set()
        camera.coordinator._stream_intents = {}
        camera.coordinator.async_ensure_video = AsyncMock(side_effect=ensure)
        return session

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pending", [False, True])
    async def test_last_viewer_releases_call_started_by_its_thumbnail(self, camera, pending):
        _wire_hass(camera)
        self.prepare(camera)
        if pending:
            camera._pending_candidates["viewer"] = []
        else:
            ws = MagicMock()
            ws.close = AsyncMock()
            camera._webrtc_sessions["viewer"] = (ws, MagicMock())

        assert await camera._refresh_snapshot() == b"jpeg"
        camera.coordinator.async_stop_video.assert_not_awaited()
        assert camera._viewer_started_video
        with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
            camera.close_webrtc_session("viewer")
            await camera._hangup_task
        camera.coordinator.async_stop_video.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_thumbnail_alone_releases_its_call(self, camera):
        self.prepare(camera)
        await camera._refresh_snapshot()
        camera.coordinator.async_stop_video.assert_awaited_once()
        assert not camera._viewer_started_video

    @pytest.mark.asyncio
    async def test_thumbnail_does_not_adopt_an_existing_manual_call(self, camera):
        session = self.prepare(camera)
        camera.coordinator.video_session = session
        camera._pending_candidates["viewer"] = []
        await camera._refresh_snapshot()
        assert not camera._viewer_started_video
        camera.coordinator.async_stop_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_incoming_ring_is_preserved_when_thumbnail_finishes(self, camera):
        session = self.prepare(camera)

        async def ring_during_capture():
            camera.coordinator.inbound_ring_pending = True
            return b"jpeg"

        session.rtp_receiver.get_jpeg_frame.side_effect = ring_during_capture
        await camera._refresh_snapshot()
        assert not camera._viewer_started_video
        camera.coordinator.async_stop_video.assert_not_awaited()


async def test_snapshot_transfers_to_rtsp_consumer_without_hanging_it_up(camera):
    _wire_hass(camera)
    TestSnapshotViewerHandoff.prepare(camera)
    camera.coordinator.rtsp_server = MagicMock(client_count=1)
    await camera._refresh_snapshot()
    camera.coordinator.async_stop_video.assert_not_awaited()
    camera.coordinator.async_ensure_video.assert_awaited_once_with(enable_audio=False, entrance_address=None)
    assert camera._stream_hangup_task is not None
    camera._stream_hangup_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await camera._stream_hangup_task


async def test_viewer_adopts_call_started_by_a_recording(camera):
    _wire_hass(camera)
    camera.coordinator.video_session = MagicMock(consumer_owned=True)
    camera.coordinator.async_ensure_video = AsyncMock(return_value=False)
    ws = MagicMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    ws.__aiter__.return_value = []
    session = MagicMock(ws_connect=AsyncMock(return_value=ws))
    with patch("custom_components.comelit_intercom.camera.go2rtc_endpoint", return_value=(session, "http://127.0.0.1")):
        await camera.async_handle_async_webrtc_offer("fake", "viewer", MagicMock())
    assert camera._viewer_started_video
    assert camera._owned_session is camera.coordinator.video_session
    with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
        camera.close_webrtc_session("viewer")
        await camera._hangup_task
    camera.coordinator.async_stop_video.assert_awaited_once()


async def test_media_recovery_transfers_viewer_cleanup_to_replacement_call(camera):
    camera._viewer_started_video = True
    camera._owned_session = MagicMock()
    camera.coordinator.video_session = MagicMock(consumer_owned=True)
    camera.async_refresh_providers = AsyncMock()
    camera.async_write_ha_state = MagicMock()
    await camera._async_video_state_changed()
    assert camera._owned_session is camera.coordinator.video_session


async def test_last_viewer_does_not_interrupt_an_active_clip(camera):
    from types import SimpleNamespace

    camera._viewer_started_video = True
    camera.coordinator.video_session = MagicMock(consumer_owned=True)
    camera._owned_session = camera.coordinator.video_session
    camera.coordinator.clip_recorder = SimpleNamespace(active=True, session=camera.coordinator.video_session)
    with patch("custom_components.comelit_intercom.camera.VIEWER_HANGUP_DELAY", 0):
        await camera._hangup_after_last_viewer()
    camera.coordinator.async_stop_video.assert_not_awaited()


async def test_new_session_still_skips_cached_first_picture_then_reuses_warm_session(camera):
    from custom_components.comelit_intercom.snapshot import INITIAL_STILL_SETTLE

    session = MagicMock(active=True)
    session.rtp_receiver.get_jpeg_frame = AsyncMock(side_effect=[b"previous-call", b"fresh-call", b"warm-call"])
    camera.coordinator.video_session = session
    with patch("custom_components.comelit_intercom.camera.asyncio.sleep", new=AsyncMock()) as settle:
        assert await camera._get_still_frame(session) == b"fresh-call"
        assert await camera._get_still_frame(session) == b"warm-call"
    settle.assert_awaited_once_with(INITIAL_STILL_SETTLE)


MICROPHONE_OFFER = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0 8\r\na=sendonly\r\n"


@pytest.mark.parametrize(
    ("offer", "expected"),
    [
        (MICROPHONE_OFFER, True),
        (MICROPHONE_OFFER + "m=video 0 UDP/TLS/RTP/SAVPF 96\r\n", True),
        (MICROPHONE_OFFER + "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=inactive\r\n", True),
        (MICROPHONE_OFFER + "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n", False),
        (MICROPHONE_OFFER.replace("sendonly", "recvonly"), False),
        ("v=0\r\na=recvonly\r\nm=audio 9 UDP/TLS/RTP/SAVPF 8\r\n", False),
        ("v=0\r\n", False),
    ],
)
def test_native_microphone_offer_classification(offer, expected):
    from custom_components.comelit_intercom.camera import _microphone_only_offer

    assert _microphone_only_offer(offer) is expected


@pytest.mark.parametrize("state", ["idle", "passive", "ended"])
async def test_late_app_microphone_never_starts_an_intercom_call(camera, state):
    if state != "idle":
        camera.coordinator.video_session = MagicMock(active=state != "ended", answered=False, manual_audio_used=False)
    sent = []
    with patch("custom_components.comelit_intercom.camera.go2rtc_endpoint") as endpoint:
        await camera.async_handle_async_webrtc_offer(MICROPHONE_OFFER, "late-native-mic", sent.append)
    camera.coordinator.async_ensure_video.assert_not_awaited()
    endpoint.assert_not_called()
    assert sent[0].code == "conversation_required"
    assert not camera._viewer_intents


@pytest.mark.parametrize("native", [True, False])
async def test_app_microphone_reuses_an_explicitly_started_conversation(camera, native):
    _wire_hass(camera)
    camera.coordinator.video_session = MagicMock(active=True, answered=native, manual_audio_used=not native)
    ws = _FakeWs([])
    with patch(
        "custom_components.comelit_intercom.camera.go2rtc_endpoint",
        return_value=(_session_with_ws(ws), "http://localhost:11984"),
    ):
        await camera.async_handle_async_webrtc_offer(MICROPHONE_OFFER, "native-mic", lambda _message: None)
    camera.coordinator.async_ensure_video.assert_not_awaited()
    assert ws.sent == [{"type": "webrtc", "value": {"type": "offer", "sdp": MICROPHONE_OFFER, "ice_servers": []}}]
    camera.close_webrtc_session("native-mic")
    await asyncio.sleep(0)


async def test_end_during_native_microphone_setup_does_not_attach_to_a_replacement_call(camera):
    _wire_hass(camera)
    original = camera.coordinator.video_session = MagicMock(active=True, answered=True)
    ws = _FakeWs([])

    async def connect(*_args, **_kwargs):
        original.active = False
        camera.coordinator.video_session = MagicMock(active=True, answered=True)
        return ws

    endpoint = MagicMock(ws_connect=AsyncMock(side_effect=connect))
    sent = []
    with patch(
        "custom_components.comelit_intercom.camera.go2rtc_endpoint", return_value=(endpoint, "http://localhost:11984")
    ):
        await camera.async_handle_async_webrtc_offer(MICROPHONE_OFFER, "old-native-mic", sent.append)
    assert ws.closed and not ws.sent
    assert sent[0].code == "conversation_ended"
    assert not camera._viewer_intents
    camera.coordinator.async_ensure_video.assert_not_awaited()


@pytest.mark.parametrize("microphone", [False, True])
async def test_go2rtc_receives_fresh_ha_stun_and_turn_configuration_for_every_peer(camera, microphone, caplog):
    _wire_hass(camera)
    camera.coordinator.video_session = MagicMock(active=True, answered=True)
    configs = [
        WebRTCClientConfiguration(
            configuration=RTCConfiguration(ice_servers=[RTCIceServer(urls=["stun:stun.example:3478"])])
        ),
        WebRTCClientConfiguration(
            configuration=RTCConfiguration(
                ice_servers=[
                    RTCIceServer(
                        urls=["turn:relay.example:3478?transport=udp", "turns:relay.example:443?transport=tcp"],
                        username="ephemeral-user",
                        credential="private-test-credential",
                    )
                ]
            )
        ),
    ]
    camera.async_get_webrtc_client_configuration.side_effect = configs
    offer = MICROPHONE_OFFER if microphone else "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n"
    for i, config in enumerate(configs):
        ws = _FakeWs([])
        with patch(
            "custom_components.comelit_intercom.camera.go2rtc_endpoint",
            return_value=(_session_with_ws(ws), "http://localhost:11984"),
        ):
            await camera.async_handle_async_webrtc_offer(offer, f"peer-{i}", lambda _msg: None)
        assert ws.sent[0] == {
            "type": "webrtc",
            "value": {
                "type": "offer",
                "sdp": offer,
                "ice_servers": [server.to_dict() for server in config.configuration.ice_servers],
            },
        }
        camera.close_webrtc_session(f"peer-{i}")
        await asyncio.sleep(0)
    assert camera.async_get_webrtc_client_configuration.call_count == 2
    assert "private-test-credential" not in caplog.text


async def test_structured_go2rtc_answer_without_sdp_is_reported(camera):
    _wire_hass(camera)
    ws = _FakeWs([_FakeWsMsg({"type": "webrtc", "value": {"type": "answer"}})])
    sent = []
    with patch(
        "custom_components.comelit_intercom.camera.go2rtc_endpoint",
        return_value=(_session_with_ws(ws), "http://localhost:11984"),
    ):
        await camera.async_handle_async_webrtc_offer("sdp", "bad-answer", sent.append)
        await asyncio.sleep(0)
    assert sent[0].code == "invalid_answer"
    camera.close_webrtc_session("bad-answer")
    await asyncio.sleep(0)
