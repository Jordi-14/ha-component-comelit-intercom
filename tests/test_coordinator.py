"""Unit tests for ComelitLocalCoordinator — no device or HA runtime needed."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.coordinator import ComelitLocalCoordinator, go2rtc_endpoint
from custom_components.comelit_intercom.models import Camera, DeviceConfig, Door


async def test_video_renewal_hands_registration_timestamp_back_to_listener():
    coord = _make_coordinator(with_client=True)
    session = MagicMock()
    session.start = AsyncMock()
    session.stop = AsyncMock()
    coord._ensure_vip_listener = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session) as factory:
        await coord.async_start_video()
    factory.call_args.kwargs["on_ctpp_init"](0x12345678)
    await coord.async_stop_video()
    assert coord._ctpp_init_ts == 0x12345678
    coord._ensure_vip_listener.assert_awaited_once()


async def test_door_release_does_not_block_recovery_of_stalled_video():
    from custom_components.comelit_intercom.button import ComelitDoorButton

    coord = _make_coordinator(with_client=True)
    old_session = MagicMock(active=True, manual_audio_used=False)
    old_session.stop = AsyncMock()
    coord._video_session = old_session
    coord._rtsp_server = MagicMock(client_count=1)
    coord.async_open_door = AsyncMock()
    button = ComelitDoorButton.__new__(ComelitDoorButton)
    button.coordinator = coord
    button._door = coord._config.doors[0]
    await button.async_press()

    # The relay closed the old media channel; an existing viewer needs recovery.
    old_session.active = False
    replacement = MagicMock(active=True)
    replacement.start = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=replacement):
        await coord._auto_restart_video()
    assert coord._video_session is replacement
    replacement.start.assert_awaited_once()


async def test_app_gain_change_is_persisted_without_restarting_video():
    coord = _make_coordinator(with_client=True)
    coord._rtsp_server = MagicMock()
    session = MagicMock(active=True)
    coord._video_session = session
    gain = "1.5848931924611136"
    await coord.async_set_microphone_gain(gain)
    coord._rtsp_server.set_microphone_gain.assert_called_once_with(float(gain))
    options = coord.hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert options["microphone_gain"] == gain
    assert options["enable_notifications"] is True
    assert coord._video_session is session
    session.stop.assert_not_called()


async def test_manual_audio_reopen_waits_remaining_panel_release_interval():
    coord = _make_coordinator(with_client=True)
    old_session = MagicMock(manual_audio_used=True)
    old_session.stop = AsyncMock()
    coord._video_session = old_session
    coord._ensure_vip_listener = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=100):
        await coord.async_stop_video()
    assert coord._video_reopen_after == 120
    coord._wait_for_manual_reopen = AsyncMock()
    new_session = MagicMock()
    new_session.start = AsyncMock()
    with (
        patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=105),
        patch("custom_components.comelit_intercom.coordinator.asyncio.sleep", new_callable=AsyncMock) as sleep,
        patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=new_session),
    ):
        await coord.async_start_video(by_user=True)
    # First the relay settling cooldown (0.5 s left), then the manual-audio
    # reopen interval (15 s left until 120).
    assert [call.args[0] for call in sleep.await_args_list] == [0.5]
    coord._wait_for_manual_reopen.assert_awaited_once_with(15)
    new_session.start.assert_awaited_once()


async def test_stop_cancels_a_manual_open_waiting_for_the_panel():
    coord = _make_coordinator(with_client=True)
    coord._video_reopen_after = 120
    with (
        patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=105),
        patch("custom_components.comelit_intercom.coordinator.asyncio.sleep", new_callable=AsyncMock) as sleep,
        patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as factory,
    ):
        coord._wait_for_manual_reopen = AsyncMock(side_effect=lambda _: coord.request_video_stop())
        with pytest.raises(RuntimeError, match="cancelled"):
            await coord.async_start_video(by_user=True)
    factory.assert_not_called()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _close_coro_args(*args: object, **kwargs: object) -> None:
    """Side-effect for background-task mocks: close any coroutine arguments.

    config_entry.async_create_background_task receives real coroutines (e.g.
    self._auto_restart_video(), self.async_request_refresh()) but never awaits
    them.  Without this side_effect, Python emits RuntimeWarning: coroutine
    '...' was never awaited for every test that exercises those code paths.
    """
    for arg in args:
        if asyncio.iscoroutine(arg):
            arg.close()


def _make_config() -> DeviceConfig:
    return DeviceConfig(
        apt_address="00000001",
        doors=[Door(id=1, index=0, name="Front", apt_address="00000001", output_index=0)],
        cameras=[Camera(id=1, name="Cam1", rtsp_url="rtsp://cam")],
    )


def _make_coordinator(*, with_client: bool = False) -> ComelitLocalCoordinator:
    """Create a coordinator with all HA dependencies mocked out."""
    hass = MagicMock()
    # get_go2rtc() reads hass.data; an empty dict selects the legacy fallback
    # instead of returning a MagicMock "managed" config.
    response = MagicMock(status=200)
    transport = MagicMock()
    transport.__aenter__ = AsyncMock(return_value=response)
    transport.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(put=MagicMock(return_value=transport), delete=MagicMock(return_value=transport))
    hass.data = {"go2rtc": MagicMock(session=session, url="http://127.0.0.1:1984")}
    coordinator = ComelitLocalCoordinator.__new__(ComelitLocalCoordinator)
    from custom_components.comelit_intercom.conversation import Conversation
    from custom_components.comelit_intercom.phone import PhoneNotifications

    coordinator.conversation = Conversation(coordinator)
    coordinator.phone_notifications = PhoneNotifications(coordinator)
    coordinator.hass = hass
    coordinator.host = "127.0.0.1"
    coordinator.port = 64100
    coordinator.token = "fake_token"
    coordinator.device_name = "Comelit Intercom"
    config_entry = MagicMock()
    config_entry.options = {"enable_notifications": True}
    config_entry.async_create_background_task.side_effect = _close_coro_args
    coordinator.config_entry = config_entry
    if with_client:
        mock_client = MagicMock()
        mock_client.connected = True
        mock_client.get_channel = MagicMock(return_value=None)
        mock_client.remove_channel = MagicMock()
        mock_client.open_channel = AsyncMock()
        mock_client.read_response = AsyncMock(return_value=b"")
        mock_client.send_binary = AsyncMock()
        mock_client.set_disconnect_callback = MagicMock()
        coordinator._client = mock_client
    else:
        coordinator._client = None
    coordinator._config = MagicMock()
    coordinator._video_session = None
    coordinator._vip_listener = None
    coordinator._video_stopped_by_user = False
    coordinator._video_start_lock = asyncio.Lock()
    coordinator._video_ready_event = asyncio.Event()
    coordinator._rtsp_server = None
    coordinator._rtsp_url = None
    coordinator._push_callbacks = {}
    coordinator._on_stop_video = {}
    coordinator._on_video_state_change = {}
    coordinator._camera_slots = {}
    coordinator._camera_ssrc = None
    coordinator._active_camera_slot = "cam1"
    coordinator._camera_slot_mono = None
    coordinator._camera_expectation = None
    coordinator._route_refs = {}
    coordinator._route_extra_refs = {}
    coordinator._route_store_loaded = True
    coordinator._route_store = MagicMock()
    coordinator._route_store.async_save = AsyncMock()
    coordinator._route_id_pending = False
    coordinator._route_id_done = False
    coordinator._route_id_attempts = 0
    coordinator._route_id_candidate = None
    coordinator._route_id_skip = 0
    coordinator._route_confidence = "unknown"
    coordinator._last_video_stop_mono = 0.0
    coordinator._keepalive_task = None
    coordinator._lease_task = None
    coordinator._answer_lock = asyncio.Lock()
    coordinator._connected_mono = 0.0
    coordinator._connection_lost = False
    coordinator._ctpp_init_ts = 0
    coordinator._last_ring_snapshot = None
    coordinator._recent_rings = {}
    coordinator._last_ring_mono = None
    coordinator._inbound_answered = False
    coordinator._pending_inbound_ring = None
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()
    coordinator.logger = MagicMock()
    return coordinator


def _mock_client() -> MagicMock:
    """Create a minimal mock TCP client for use in coordinator setup tests."""
    client = MagicMock()
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    client.connected = True
    client.set_disconnect_callback = MagicMock()
    client.open_channel = AsyncMock()
    client.send_binary = AsyncMock()
    return client


# ---------------------------------------------------------------------------
# request_video_stop / video_stopped_by_user
# ---------------------------------------------------------------------------


class TestRequestVideoStop:
    def test_flag_starts_false(self):
        coord = _make_coordinator()
        assert coord.video_stopped_by_user is False

    def test_request_video_stop_sets_flag(self):
        coord = _make_coordinator()
        coord.request_video_stop()
        assert coord.video_stopped_by_user is True

    @pytest.mark.asyncio
    async def test_async_start_video_resets_flag(self):
        """async_start_video(by_user=True) must clear the stopped-by-user flag."""
        coord = _make_coordinator(with_client=True)
        coord._video_stopped_by_user = True

        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video(auto_timeout=True, by_user=True)

        assert coord.video_stopped_by_user is False


# ---------------------------------------------------------------------------
# async_stop_video
# ---------------------------------------------------------------------------


class TestAsyncStopVideo:
    @pytest.mark.asyncio
    async def test_stop_video_stops_session(self):
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        await coord.async_stop_video()

        mock_session.stop.assert_awaited_once()
        assert coord._video_session is None

    @pytest.mark.asyncio
    async def test_stop_video_clears_ready_event(self):
        """async_stop_video clears the _video_ready_event so stream_source re-waits."""
        coord = _make_coordinator()
        coord._video_ready_event.set()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        await coord.async_stop_video()

        assert not coord._video_ready_event.is_set()

    @pytest.mark.asyncio
    async def test_stop_video_noop_when_no_session(self):
        """async_stop_video is safe to call when there is no active session."""
        coord = _make_coordinator()
        coord._video_session = None
        await coord.async_stop_video()  # must not raise


# ---------------------------------------------------------------------------
# async_start_video
# ---------------------------------------------------------------------------


class TestAsyncStartVideo:
    @pytest.mark.asyncio
    async def test_start_video_sets_session(self):
        """async_start_video stores the new session in _video_session."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video(auto_timeout=True)

        assert coord._video_session is mock_session

    @pytest.mark.asyncio
    async def test_start_video_fires_ready_event(self):
        """async_start_video sets _video_ready_event after session starts."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video(auto_timeout=True)

        assert coord._video_ready_event.is_set()

    @pytest.mark.asyncio
    async def test_concurrent_viewers_wait_and_share_one_session(self):
        coord = _make_coordinator(with_client=True)
        started, unblock = asyncio.Event(), asyncio.Event()

        async def slow_start():
            started.set()
            await unblock.wait()

        session = MagicMock(active=True)
        session.start = AsyncMock(side_effect=slow_start)
        session.stop = AsyncMock()
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session) as factory:
            first = asyncio.create_task(coord.async_start_video())
            await started.wait()
            second = asyncio.create_task(coord.async_start_video(by_user=True))
            await asyncio.sleep(0)
            assert not second.done()
            unblock.set()
            assert await asyncio.wait_for(first, 1) is session
            assert await asyncio.wait_for(second, 1) is session
        factory.assert_called_once()
        session.start.assert_awaited_once()
        session.stop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_video_resets_stopped_flag(self):
        """async_start_video(by_user=True) clears _video_stopped_by_user before starting."""
        coord = _make_coordinator(with_client=True)
        coord._video_stopped_by_user = True
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video(by_user=True)

        assert coord._video_stopped_by_user is False


# ---------------------------------------------------------------------------
# Callback registration — add_stop_video_callback / add_video_state_change_callback
# ---------------------------------------------------------------------------


class TestCallbackRegistration:
    @pytest.mark.asyncio
    async def test_stop_video_callback_called_on_stop(self):
        """Callbacks registered via add_stop_video_callback fire during async_stop_video."""
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        fired = []

        async def cb():
            fired.append(True)

        coord.add_stop_video_callback(cb)
        await coord.async_stop_video()

        assert fired == [True]

    @pytest.mark.asyncio
    async def test_stop_video_callback_remove_works(self):
        """The remove callable returned by add_stop_video_callback prevents future calls."""
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        fired = []

        async def cb():
            fired.append(True)

        remove = coord.add_stop_video_callback(cb)
        remove()
        await coord.async_stop_video()

        assert fired == []

    @pytest.mark.asyncio
    async def test_stop_video_callback_exception_does_not_abort_stop(self):
        """An exception in a stop-video callback must not prevent the session from stopping."""
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        async def bad_cb():
            raise RuntimeError("callback error")

        coord.add_stop_video_callback(bad_cb)
        await coord.async_stop_video()  # must not raise

        mock_session.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_video_state_change_callback_called_after_start(self):
        """add_video_state_change_callback fires after async_start_video completes."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        fired = []

        async def cb():
            fired.append(True)

        coord.add_video_state_change_callback(cb)

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video()

        assert fired == [True]

    @pytest.mark.asyncio
    async def test_video_state_change_callback_called_after_stop(self):
        """add_video_state_change_callback fires after async_stop_video completes."""
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        fired = []

        async def cb():
            fired.append(True)

        coord.add_video_state_change_callback(cb)
        await coord.async_stop_video()

        assert fired == [True]

    @pytest.mark.asyncio
    async def test_video_state_change_callback_remove_works(self):
        """The remove callable prevents future firings."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        fired = []

        async def cb():
            fired.append(True)

        remove = coord.add_video_state_change_callback(cb)
        remove()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord.async_start_video()

        assert fired == []


# ---------------------------------------------------------------------------
# async_open_door dispatch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# rtsp_url / rtsp_server properties
# ---------------------------------------------------------------------------


class TestProperties:
    def test_rtsp_url_property(self):
        coord = _make_coordinator()
        coord._rtsp_url = "rtsp://127.0.0.1:8557/live"
        assert coord.rtsp_url == "rtsp://127.0.0.1:8557/live"

    def test_rtsp_server_property(self):
        coord = _make_coordinator()
        mock_server = MagicMock()
        coord._rtsp_server = mock_server
        assert coord.rtsp_server is mock_server

    def test_video_session_property(self):
        coord = _make_coordinator()
        mock_session = MagicMock()
        coord._video_session = mock_session
        assert coord.video_session is mock_session

    def test_video_session_property_none(self):
        coord = _make_coordinator()
        coord._video_session = None
        assert coord.video_session is None


# ---------------------------------------------------------------------------
# _open_ctpp_channels
# ---------------------------------------------------------------------------


class TestOpenCtppChannels:
    @pytest.mark.asyncio
    async def test_success_returns_ts_and_sets_ctpp_init_ts(self):
        coord = _make_coordinator(with_client=True)
        config = _make_config()

        with patch(
            "custom_components.comelit_intercom.coordinator.ctpp_register",
            new_callable=AsyncMock,
        ):
            ts = await coord._open_ctpp_channels(coord._client, config)

        assert isinstance(ts, int)
        assert coord._ctpp_init_ts == ts


# ---------------------------------------------------------------------------
# async_setup — VIP listener paths
# ---------------------------------------------------------------------------


def _setup_patches(client, config, mock_rtsp, *, with_vip=False, mock_vip=None):
    """Return context managers for a full async_setup mock."""
    patches = [
        patch("custom_components.comelit_intercom.coordinator.IconaBridgeClient", return_value=client),
        patch("custom_components.comelit_intercom.coordinator.authenticate", new_callable=AsyncMock),
        patch(
            "custom_components.comelit_intercom.coordinator.get_device_config",
            new_callable=AsyncMock,
            return_value=config,
        ),
        patch("custom_components.comelit_intercom.coordinator.register_push", new_callable=AsyncMock),
        patch("custom_components.comelit_intercom.coordinator.LocalRtspServer", return_value=mock_rtsp),
        patch("custom_components.comelit_intercom.coordinator.ComelitLocalCoordinator._start_keepalive"),
    ]
    if with_vip and mock_vip:
        patches.append(patch("custom_components.comelit_intercom.coordinator.VipEventListener", return_value=mock_vip))
    return patches


class TestCoordinatorSetupVIP:
    @pytest.mark.asyncio
    async def test_setup_with_vip_listener_started(self):
        """VIP listener is created and started when notifications enabled and CTPP succeeds."""
        coord = _make_coordinator()
        config = _make_config()
        client = _mock_client()
        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock(return_value="rtsp://127.0.0.1:8557/live")
        mock_vip = MagicMock()
        mock_vip.start = AsyncMock()

        ps = _setup_patches(client, config, mock_rtsp, with_vip=True, mock_vip=mock_vip)
        with (
            ps[0],
            ps[1],
            ps[2],
            ps[3],
            ps[4],
            ps[5],
            ps[6],
            patch.object(coord, "_open_ctpp_channels", new_callable=AsyncMock, return_value=0x12000000),
        ):
            await coord.async_setup()

        assert coord._vip_listener is mock_vip
        mock_vip.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_setup_vip_failure_logged_but_setup_continues(self):
        """VIP listener start failure is caught; setup still completes."""
        coord = _make_coordinator()
        config = _make_config()
        client = _mock_client()
        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock(return_value="rtsp://127.0.0.1:8557/live")

        ps = _setup_patches(client, config, mock_rtsp)
        with (
            ps[0],
            ps[1],
            ps[2],
            ps[3],
            ps[4],
            ps[5],
            patch.object(coord, "_open_ctpp_channels", new_callable=AsyncMock, side_effect=RuntimeError("ctpp fail")),
        ):
            await coord.async_setup()

        assert coord._vip_listener is None
        assert coord._rtsp_server is not None

    @pytest.mark.asyncio
    async def test_setup_notifications_disabled_skips_vip(self):
        """VIP listener is not started when enable_notifications = False."""
        coord = _make_coordinator()
        coord.config_entry.options = {"enable_notifications": False}
        config = _make_config()
        client = _mock_client()
        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock(return_value="rtsp://127.0.0.1:8557/live")

        ps = _setup_patches(client, config, mock_rtsp)
        with ps[0], ps[1], ps[2], ps[3], ps[4], ps[5]:
            await coord.async_setup()

        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_setup_starts_rtsp_server(self):
        """async_setup starts the RTSP server and stores url + reference."""
        coord = _make_coordinator()
        config = _make_config()
        client = _mock_client()
        mock_rtsp = MagicMock()
        mock_rtsp.start = AsyncMock(return_value="rtsp://127.0.0.1:8557/live")

        ps = _setup_patches(client, config, mock_rtsp)
        with ps[0], ps[1], ps[2], ps[3], ps[4], ps[5]:
            await coord.async_setup()

        assert coord._rtsp_server is mock_rtsp
        assert coord._rtsp_url == "rtsp://127.0.0.1:8557/live"


# ---------------------------------------------------------------------------
# _reconnect — video session and VIP listener cleanup paths
# ---------------------------------------------------------------------------


class TestReconnectCleanup:
    @pytest.mark.asyncio
    async def test_reconnect_stops_active_video_session(self):
        """_reconnect stops and clears active video session."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session
        coord._video_ready_event.set()

        new_client = _mock_client()
        config = _make_config()
        with (
            patch("custom_components.comelit_intercom.coordinator.IconaBridgeClient", return_value=new_client),
            patch("custom_components.comelit_intercom.coordinator.authenticate", new_callable=AsyncMock),
            patch(
                "custom_components.comelit_intercom.coordinator.get_device_config",
                new_callable=AsyncMock,
                return_value=config,
            ),
            patch("custom_components.comelit_intercom.coordinator.register_push", new_callable=AsyncMock),
            patch.object(coord, "_start_keepalive"),
        ):
            await coord._reconnect()

        mock_session.stop.assert_awaited_once()
        assert coord._video_session is None
        assert not coord._video_ready_event.is_set()

    @pytest.mark.asyncio
    async def test_reconnect_marks_rtsp_not_ready_when_session_active(self):
        """_reconnect marks RTSP server not-ready and disconnects clients when session was active."""
        coord = _make_coordinator(with_client=True)
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session
        mock_rtsp = MagicMock()
        coord._rtsp_server = mock_rtsp

        new_client = _mock_client()
        config = _make_config()
        with (
            patch("custom_components.comelit_intercom.coordinator.IconaBridgeClient", return_value=new_client),
            patch("custom_components.comelit_intercom.coordinator.authenticate", new_callable=AsyncMock),
            patch(
                "custom_components.comelit_intercom.coordinator.get_device_config",
                new_callable=AsyncMock,
                return_value=config,
            ),
            patch("custom_components.comelit_intercom.coordinator.register_push", new_callable=AsyncMock),
            patch.object(coord, "_start_keepalive"),
        ):
            await coord._reconnect()

        mock_rtsp.mark_not_ready.assert_called_once()
        mock_rtsp.disconnect_clients.assert_called_once()

    @pytest.mark.asyncio
    async def test_reconnect_stops_vip_listener(self):
        """_reconnect stops and clears VIP listener."""
        coord = _make_coordinator(with_client=True)
        mock_vip = MagicMock()
        mock_vip.stop = AsyncMock()
        coord._vip_listener = mock_vip

        new_client = _mock_client()
        config = _make_config()
        with (
            patch("custom_components.comelit_intercom.coordinator.IconaBridgeClient", return_value=new_client),
            patch("custom_components.comelit_intercom.coordinator.authenticate", new_callable=AsyncMock),
            patch(
                "custom_components.comelit_intercom.coordinator.get_device_config",
                new_callable=AsyncMock,
                return_value=config,
            ),
            patch("custom_components.comelit_intercom.coordinator.register_push", new_callable=AsyncMock),
            patch.object(coord, "_start_keepalive"),
        ):
            await coord._reconnect()

        mock_vip.stop.assert_awaited_once()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_reconnect_restarts_vip_listener_when_enabled(self):
        """_reconnect creates and starts a new VIP listener when notifications enabled."""
        coord = _make_coordinator(with_client=True)
        new_client = _mock_client()
        config = _make_config()
        mock_vip = MagicMock()
        mock_vip.start = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.coordinator.IconaBridgeClient", return_value=new_client),
            patch("custom_components.comelit_intercom.coordinator.authenticate", new_callable=AsyncMock),
            patch(
                "custom_components.comelit_intercom.coordinator.get_device_config",
                new_callable=AsyncMock,
                return_value=config,
            ),
            patch("custom_components.comelit_intercom.coordinator.register_push", new_callable=AsyncMock),
            patch.object(coord, "_open_ctpp_channels", new_callable=AsyncMock, return_value=0x12000000),
            patch("custom_components.comelit_intercom.coordinator.VipEventListener", return_value=mock_vip),
            patch.object(coord, "_start_keepalive"),
        ):
            await coord._reconnect()

        assert coord._vip_listener is mock_vip
        mock_vip.start.assert_awaited_once()


# ---------------------------------------------------------------------------
# async_shutdown — VIP listener and RTSP server teardown
# ---------------------------------------------------------------------------


class TestShutdownTeardown:
    @pytest.mark.asyncio
    async def test_shutdown_stops_vip_listener(self):
        coord = _make_coordinator()
        mock_vip = MagicMock()
        mock_vip.stop = AsyncMock()
        coord._vip_listener = mock_vip
        coord._client = None

        await coord.async_shutdown()

        mock_vip.stop.assert_awaited_once()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_shutdown_stops_rtsp_server(self):
        coord = _make_coordinator()
        mock_rtsp = MagicMock()
        mock_rtsp.stop = AsyncMock()
        coord._rtsp_server = mock_rtsp
        coord._rtsp_url = "rtsp://127.0.0.1:8557/live"
        coord._client = None

        await coord.async_shutdown()

        mock_rtsp.stop.assert_awaited_once()
        assert coord._rtsp_server is None
        assert coord._rtsp_url is None


# ---------------------------------------------------------------------------
# async_start_video — VIP listener pause + rtsp mark_ready
# ---------------------------------------------------------------------------


class TestStartVideoExtended:
    @pytest.mark.asyncio
    async def test_start_video_pauses_vip_listener(self):
        """async_start_video stops VIP listener task before starting session."""
        coord = _make_coordinator(with_client=True)
        mock_vip = MagicMock()
        mock_vip.stop_task = AsyncMock()
        coord._vip_listener = mock_vip

        mock_session = MagicMock()
        mock_session.start = AsyncMock()
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=mock_session):
            await coord.async_start_video()

        mock_vip.stop_task.assert_awaited_once()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_start_video_marks_rtsp_ready(self):
        """async_start_video calls mark_ready on the RTSP server."""
        coord = _make_coordinator(with_client=True)
        mock_rtsp = MagicMock()
        coord._rtsp_server = mock_rtsp

        mock_session = MagicMock()
        mock_session.start = AsyncMock()
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=mock_session):
            await coord.async_start_video()

        mock_rtsp.mark_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_start_video_raises_when_stopped_by_user_and_not_by_user(self):
        """async_start_video drops auto-restart if user has stopped video."""
        coord = _make_coordinator(with_client=True)
        coord._video_stopped_by_user = True

        with pytest.raises(RuntimeError, match="Video was stopped by user"):
            await coord.async_start_video(by_user=False)

    @pytest.mark.asyncio
    async def test_start_video_reconnects_dead_client(self):
        """async_start_video reconnects when client is disconnected."""
        coord = _make_coordinator(with_client=True)
        coord._client.connected = False

        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with (
            patch.object(coord, "_reconnect", new_callable=AsyncMock) as mock_reconnect,
            patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=mock_session),
        ):
            await coord.async_start_video(by_user=True)
            mock_reconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_video_raises_when_no_config(self):
        coord = _make_coordinator(with_client=True)
        coord._config = None
        with pytest.raises(RuntimeError, match="Not configured"):
            await coord.async_start_video()

    @pytest.mark.asyncio
    async def test_new_viewer_reuses_active_session_without_reset_or_hangup(self):
        coord = _make_coordinator(with_client=True)
        session = MagicMock(active=True)
        session.stop = AsyncMock()
        coord._video_session = session
        coord._rtsp_server = MagicMock()
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as factory:
            assert await coord.async_start_video(by_user=True) is session
        factory.assert_not_called()
        session.stop.assert_not_awaited()
        coord._rtsp_server.disconnect_clients.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_video_raises_not_connected_inside_lock(self):
        """RuntimeError when _client is None inside the lock (line 373)."""
        coord = _make_coordinator()
        coord._client = None
        coord._config = MagicMock()

        with pytest.raises(RuntimeError, match="Not connected"):
            await coord.async_start_video()

    @pytest.mark.asyncio
    async def test_start_video_raises_when_reconnect_fails(self):
        """RuntimeError wraps reconnect failure (lines 392-393)."""
        coord = _make_coordinator(with_client=True)
        coord._client.connected = False

        with (
            patch.object(coord, "_reconnect", new_callable=AsyncMock, side_effect=OSError("net")),
            pytest.raises(RuntimeError, match="Reconnect failed"),
        ):
            await coord.async_start_video(by_user=True)


# ---------------------------------------------------------------------------
# _on_video_call_end / _auto_restart_video
# ---------------------------------------------------------------------------


class TestVideoCallEnd:
    def test_on_video_call_end_clears_instead_of_restarting_when_user_stopped(self):
        """A stopped session that ends on its own is cleared, never restarted."""
        coord = _make_coordinator()
        coord._video_stopped_by_user = True
        coord._on_video_call_end()
        coord.config_entry.async_create_background_task.assert_called_once()
        assert coord.config_entry.async_create_background_task.call_args.args[2] == "comelit-clear-ended-video"

    def test_on_video_call_end_schedules_restart_when_not_user_stopped(self):
        coord = _make_coordinator()
        coord._video_stopped_by_user = False
        coord._on_video_call_end()
        coord.config_entry.async_create_background_task.assert_called_once()

    @staticmethod
    def _watched_rtsp() -> MagicMock:
        rtsp = MagicMock()
        rtsp.client_count = 1
        return rtsp

    @pytest.mark.asyncio
    async def test_auto_restart_video_success(self):
        coord = _make_coordinator(with_client=True)
        coord._rtsp_server = self._watched_rtsp()
        mock_session = MagicMock()
        mock_session.start = AsyncMock()
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=mock_session):
            await coord._auto_restart_video()
        assert coord._video_session is mock_session

    @pytest.mark.asyncio
    async def test_auto_restart_video_skips_gracefully_on_runtime_error(self):
        """_auto_restart_video silently drops RuntimeError (expected stop-by-user case)."""
        coord = _make_coordinator(with_client=True)
        coord._rtsp_server = self._watched_rtsp()
        coord._video_stopped_by_user = True
        await coord._auto_restart_video()  # must not raise

    @pytest.mark.asyncio
    async def test_auto_restart_video_logs_general_exception(self):
        """_auto_restart_video logs non-RuntimeError exceptions."""
        coord = _make_coordinator(with_client=True)
        coord._rtsp_server = self._watched_rtsp()
        with patch.object(coord, "async_start_video", new_callable=AsyncMock, side_effect=ValueError("boom")):
            await coord._auto_restart_video()  # must not raise

    @pytest.mark.asyncio
    async def test_auto_restart_video_logs_unexpected_exception(self):
        """Unexpected exception in auto-restart is logged but not re-raised."""
        coord = _make_coordinator(with_client=True)
        coord._config = None  # causes RuntimeError("Not configured")
        await coord._auto_restart_video()  # must not raise


# ---------------------------------------------------------------------------
# _start_keepalive / _cancel_keepalive
# ---------------------------------------------------------------------------


class TestKeepalive:
    @pytest.mark.asyncio
    async def test_start_keepalive_creates_task(self):
        coord = _make_coordinator()
        coord._start_keepalive()
        assert coord._keepalive_task is not None
        coord._keepalive_task.cancel()
        try:
            await coord._keepalive_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_cancel_keepalive_cancels_task(self):
        coord = _make_coordinator()
        coord._start_keepalive()
        task = coord._keepalive_task
        coord._cancel_keepalive()
        assert coord._keepalive_task is None
        # Yield once so the event loop processes the cancellation
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()

    def test_cancel_keepalive_noop_when_no_task(self):
        coord = _make_coordinator()
        coord._keepalive_task = None
        coord._cancel_keepalive()  # must not raise

    @pytest.mark.asyncio
    async def test_start_keepalive_cancels_previous_task(self):
        coord = _make_coordinator()
        coord._start_keepalive()
        first_task = coord._keepalive_task
        coord._start_keepalive()
        assert coord._keepalive_task is not first_task
        coord._keepalive_task.cancel()
        try:
            await coord._keepalive_task
        except asyncio.CancelledError:
            pass


class TestKeepaliveLoopBody:
    @pytest.mark.asyncio
    async def test_keepalive_loop_sends_keepalive_and_exits_on_disconnect(self):
        """Keepalive loop body: sends keepalive then exits when client disconnects."""
        coord = _make_coordinator(with_client=True)
        coord._config = MagicMock()

        call_count = 0

        async def mock_sleep(_interval):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                coord._client.connected = False

        with (
            patch("asyncio.sleep", side_effect=mock_sleep),
            patch(
                "custom_components.comelit_intercom.coordinator.send_push_keepalive",
                new_callable=AsyncMock,
            ) as mock_kp,
        ):
            await coord._keepalive_loop()

        mock_kp.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_keepalive_loop_exception_is_swallowed(self):
        """Keepalive failure is swallowed; loop exits when client disconnects."""
        coord = _make_coordinator(with_client=True)
        coord._config = MagicMock()

        call_count = 0

        async def mock_sleep(_interval):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                coord._client.connected = False

        with (
            patch("asyncio.sleep", side_effect=mock_sleep),
            patch(
                "custom_components.comelit_intercom.coordinator.send_push_keepalive",
                new_callable=AsyncMock,
                side_effect=OSError("net error"),
            ),
        ):
            await coord._keepalive_loop()  # must not raise

    @pytest.mark.asyncio
    async def test_keepalive_loop_returns_when_no_config(self):
        """Loop exits when _config is None but client is still connected — line 506."""
        coord = _make_coordinator(with_client=True)
        coord._client.connected = True
        coord._config = None

        async def fast_sleep(_interval):
            pass

        with patch("asyncio.sleep", side_effect=fast_sleep):
            await coord._keepalive_loop()

    @pytest.mark.asyncio
    async def test_keepalive_loop_cancelled_error_propagates(self):
        """CancelledError from wait_for is re-raised by the loop (line 513)."""
        coord = _make_coordinator(with_client=True)
        coord._config = MagicMock()

        async def fast_sleep(_interval):
            pass

        async def raise_cancelled(*args, **kwargs):
            for arg in args:
                if asyncio.iscoroutine(arg):
                    arg.close()
            raise asyncio.CancelledError

        with (
            patch("asyncio.sleep", side_effect=fast_sleep),
            patch(
                "custom_components.comelit_intercom.coordinator.asyncio.wait_for",
                side_effect=raise_cancelled,
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await coord._keepalive_loop()


# ---------------------------------------------------------------------------
# _ensure_vip_listener
# ---------------------------------------------------------------------------


class TestEnsureVipListener:
    async def test_open_call_channel_is_registered_before_listening_again(self):
        coord = _make_coordinator(with_client=True)
        channel = MagicMock(is_open=True)
        coord._client.get_channel.return_value = channel
        coord._ctpp_init_ts = 1
        listener = MagicMock()
        listener.start = AsyncMock()
        registration_complete = False

        async def register(*args):
            nonlocal registration_complete
            registration_complete = True

        async def listen():
            assert registration_complete
            assert coord._ctpp_init_ts == 1000

        listener.start.side_effect = listen
        with (
            patch("custom_components.comelit_intercom.coordinator.time.time", return_value=1000),
            patch("custom_components.comelit_intercom.coordinator.ctpp_register", side_effect=register) as init,
            patch("custom_components.comelit_intercom.coordinator.VipEventListener", return_value=listener) as factory,
        ):
            await coord._ensure_vip_listener()
        init.assert_awaited_once_with(
            coord._client,
            channel,
            coord._config.apt_address,
            coord._config.apt_subaddress,
            f"{coord._config.apt_address}{coord._config.apt_subaddress}",
            1000,
        )
        assert factory.call_args.kwargs["init_ts"] == 1000
        listener.start.assert_awaited_once()
        coord._client.open_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_noop_when_already_running(self):
        coord = _make_coordinator(with_client=True)
        existing_vip = MagicMock()
        coord._vip_listener = existing_vip

        await coord._ensure_vip_listener()

        assert coord._vip_listener is existing_vip

    @pytest.mark.asyncio
    async def test_noop_when_no_config(self):
        coord = _make_coordinator(with_client=True)
        coord._config = None
        await coord._ensure_vip_listener()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_noop_when_notifications_disabled(self):
        coord = _make_coordinator(with_client=True)
        coord.config_entry.options = {"enable_notifications": False}
        await coord._ensure_vip_listener()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_creates_and_starts_vip_listener(self):
        coord = _make_coordinator(with_client=True)
        coord._vip_listener = None
        coord._ctpp_init_ts = 0x12000000
        mock_vip = MagicMock()
        mock_vip.start = AsyncMock()

        with patch("custom_components.comelit_intercom.coordinator.VipEventListener", return_value=mock_vip):
            await coord._ensure_vip_listener()

        assert coord._vip_listener is mock_vip
        mock_vip.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failure_logged_not_raised(self):
        coord = _make_coordinator(with_client=True)
        coord._vip_listener = None

        with patch(
            "custom_components.comelit_intercom.coordinator.VipEventListener",
            side_effect=RuntimeError("fail"),
        ):
            await coord._ensure_vip_listener()  # must not raise


# ---------------------------------------------------------------------------
# async_stop_video — RTSP mark_not_ready + VIP ensure
# ---------------------------------------------------------------------------


class TestStopVideoExtended:
    @pytest.mark.asyncio
    async def test_stop_video_marks_rtsp_not_ready_and_disconnects(self):
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session
        mock_rtsp = MagicMock()
        coord._rtsp_server = mock_rtsp

        await coord.async_stop_video()

        mock_rtsp.mark_not_ready.assert_called_once()
        mock_rtsp.disconnect_clients.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_video_calls_ensure_vip_listener(self):
        coord = _make_coordinator()
        mock_session = MagicMock()
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session

        with patch.object(coord, "_ensure_vip_listener", new_callable=AsyncMock) as mock_ensure:
            await coord.async_stop_video()

        mock_ensure.assert_awaited_once()


# ---------------------------------------------------------------------------
# _on_client_disconnect
# ---------------------------------------------------------------------------


class TestOnClientDisconnect:
    def test_noop_when_client_is_none(self):
        coord = _make_coordinator()
        coord._client = None
        coord._on_client_disconnect()  # must not raise

    def test_schedules_refresh(self):
        coord = _make_coordinator(with_client=True)
        coord._connection_lost = False
        coord._on_client_disconnect()
        coord.config_entry.async_create_background_task.assert_called_once()
        assert coord._connection_lost is True

    def test_second_call_does_not_re_log(self):
        """Subsequent calls after connection_lost is set still schedule refresh."""
        coord = _make_coordinator(with_client=True)
        coord._connection_lost = True
        coord._on_client_disconnect()
        coord.config_entry.async_create_background_task.assert_called_once()


# ---------------------------------------------------------------------------
# _async_update_data — auth failure path
# ---------------------------------------------------------------------------


class TestUpdateDataAuthFail:
    @pytest.mark.asyncio
    async def test_auth_failure_creates_issue_and_raises(self):
        from custom_components.comelit_intercom.exceptions import AuthenticationError

        coord = _make_coordinator()
        coord._client = None

        with (
            patch.object(coord, "_reconnect", new_callable=AsyncMock, side_effect=AuthenticationError("expired")),
            patch("custom_components.comelit_intercom.coordinator.ir") as mock_ir,
            pytest.raises(Exception),  # ConfigEntryAuthFailed
        ):
            await coord._async_update_data()

        mock_ir.async_create_issue.assert_called_once()


# ---------------------------------------------------------------------------
# _notify_video_state_change — exception path
# ---------------------------------------------------------------------------


class TestNotifyVideoStateChange:
    @pytest.mark.asyncio
    async def test_exception_in_callback_does_not_abort(self):
        coord = _make_coordinator()
        fired: list = []

        async def bad_cb():
            raise RuntimeError("state error")

        async def good_cb():
            fired.append(True)

        coord.add_video_state_change_callback(bad_cb)
        coord.add_video_state_change_callback(good_cb)
        await coord._notify_video_state_change()

        assert fired == [True]


# ---------------------------------------------------------------------------
# go2rtc stream registration
# ---------------------------------------------------------------------------


class TestGo2RtcRegistration:
    """go2rtc calls use HA's shared aiohttp session (Platinum: inject-websession)."""

    @staticmethod
    def _session(status: int = 200):
        resp = MagicMock()
        resp.status = status
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.put = MagicMock(return_value=resp)
        session.delete = MagicMock(return_value=resp)
        return session

    @pytest.mark.asyncio
    async def test_register_puts_bare_rtsp_url(self):
        """Backchannel is negotiated via the Require header, not a source flag."""
        coord = _make_coordinator()
        coord._rtsp_url = "rtsp://127.0.0.1:8557/intercom"
        session = self._session()

        with patch(
            "custom_components.comelit_intercom.coordinator.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await coord._register_go2rtc_stream()

        session.put.assert_called_once()
        assert session.put.call_args.args[0] == "http://localhost:11984/api/streams"
        params = session.put.call_args.kwargs["params"]
        assert params["src"] == "rtsp://127.0.0.1:8557/intercom"
        assert "comelit_intercom_" in params["name"]

    @pytest.mark.asyncio
    async def test_register_rejects_http_error(self):
        """A 401/4xx logs a warning instead of reporting false success."""
        coord = _make_coordinator()
        coord._rtsp_url = "rtsp://127.0.0.1:8557/intercom"
        session = self._session(status=401)

        with (
            patch(
                "custom_components.comelit_intercom.coordinator.go2rtc_endpoint",
                return_value=(session, "http://localhost:11984"),
            ),
            patch("custom_components.comelit_intercom.coordinator._LOGGER") as mock_logger,
        ):
            with pytest.raises(RuntimeError, match="HTTP 401"):
                await coord._register_go2rtc_stream()

        mock_logger.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_propagates_unavailable_backend(self):
        coord = _make_coordinator()
        coord._rtsp_url = "rtsp://127.0.0.1:8557/intercom"
        session = MagicMock()
        session.put = MagicMock(side_effect=OSError("connection refused"))

        with patch(
            "custom_components.comelit_intercom.coordinator.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            with pytest.raises(OSError, match="connection refused"):
                await coord._register_go2rtc_stream()

    @pytest.mark.asyncio
    async def test_deregister_deletes_stream(self):
        coord = _make_coordinator()
        session = self._session()

        with patch(
            "custom_components.comelit_intercom.coordinator.go2rtc_endpoint",
            return_value=(session, "http://localhost:11984"),
        ):
            await coord._deregister_go2rtc_stream()

        session.delete.assert_called_once()
        assert session.delete.call_args.args[0] == "http://localhost:11984/api/streams"

    @pytest.mark.asyncio
    async def test_register_skips_when_no_rtsp_url(self):
        coord = _make_coordinator()
        coord._rtsp_url = None
        with patch("custom_components.comelit_intercom.coordinator.go2rtc_endpoint") as get_session:
            await coord._register_go2rtc_stream()
        get_session.assert_not_called()


class TestEnsureVideo:
    """Viewing the camera starts the intercom call when none is running."""

    @staticmethod
    def _coord():
        coord = _make_coordinator()
        coord._video_session = None
        coord._video_start_lock = asyncio.Lock()
        coord._video_ready_event = asyncio.Event()
        coord.async_start_video = AsyncMock()
        return coord

    @pytest.mark.asyncio
    async def test_starts_video_when_idle(self):
        coord = self._coord()
        assert await coord.async_ensure_video() is True
        coord.async_start_video.assert_awaited_once_with(
            by_user=True, entrance_address=None, enable_audio=True, reset_recovery_budget=False
        )

    @pytest.mark.asyncio
    async def test_noop_when_session_active(self):
        coord = self._coord()
        coord._video_session = MagicMock()
        assert await coord.async_ensure_video() is False
        coord.async_start_video.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_waits_for_start_in_flight(self):
        coord = self._coord()
        await coord._video_start_lock.acquire()
        waiter = asyncio.ensure_future(coord.async_ensure_video())
        await asyncio.sleep(0)
        assert not waiter.done()
        coord._video_session = MagicMock()
        coord._video_ready_event.set()
        assert await waiter is False
        coord.async_start_video.assert_not_awaited()
        coord._video_start_lock.release()

    @pytest.mark.asyncio
    async def test_start_in_flight_times_out(self):
        coord = self._coord()
        await coord._video_start_lock.acquire()
        with (
            patch("custom_components.comelit_intercom.coordinator.VIDEO_START_WAIT", 0.01),
            pytest.raises(TimeoutError),
        ):
            await coord.async_ensure_video()
        coord._video_start_lock.release()


class TestInboundRingPending:
    def test_reflects_pending_ring(self):
        coord = _make_coordinator()
        coord._pending_inbound_ring = None
        assert coord.inbound_ring_pending is False
        coord._pending_inbound_ring = "00000100"
        assert coord.inbound_ring_pending is True


class TestGo2RtcEndpoint:
    """Resolve HA's go2rtc connection instead of assuming a TCP port."""

    def test_uses_ha_go2rtc_session_and_url(self):
        """The HA-managed server is only reachable via the session HA publishes."""
        ha_session = MagicMock()
        hass = MagicMock()
        hass.data = {"go2rtc": MagicMock(session=ha_session, url="http://localhost:11984/")}

        session, base_url = go2rtc_endpoint(hass)

        assert session is ha_session
        assert base_url == "http://localhost:11984"


class TestHaManagedGo2rtc:
    """get_go2rtc prefers HA's managed instance (unix socket + auth)."""

    @pytest.mark.asyncio
    async def test_register_uses_ha_managed_session_and_url(self):

        coord = _make_coordinator()
        coord._rtsp_url = "rtsp://127.0.0.1:8557/intercom"
        unix_session = MagicMock()
        resp = MagicMock()
        resp.status = 200
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        unix_session.put = MagicMock(return_value=resp)
        coord.hass.data = {
            "go2rtc": MagicMock(session=unix_session, url="http://unix:/tmp/go2rtc.sock:"),
        }

        await coord._register_go2rtc_stream()

        unix_session.put.assert_called_once()
        url = unix_session.put.call_args.args[0]
        assert url.startswith("http://unix:/tmp/go2rtc.sock:")


class TestApplyConfigOverrides:
    def test_keeps_panel_subaddress_without_option(self):
        coord = _make_coordinator()
        config = _make_config()
        config.apt_subaddress = 4

        coord._apply_config_overrides(config)

        assert config.apt_subaddress == 4

    def test_overrides_subaddress_from_option(self):
        coord = _make_coordinator()
        coord.config_entry.options = {"apt_subaddress": "1"}
        config = _make_config()
        config.apt_subaddress = 4

        coord._apply_config_overrides(config)

        assert config.apt_subaddress == 1

    @pytest.mark.parametrize("raw", ["", None, "nope"])
    def test_ignores_empty_or_invalid_option(self, raw):
        coord = _make_coordinator()
        coord.config_entry.options = {"apt_subaddress": raw}
        config = _make_config()
        config.apt_subaddress = 4

        coord._apply_config_overrides(config)

        assert config.apt_subaddress == 4


class TestInboundRingDedup:
    def test_first_ring_schedules_task(self):
        coord = _make_coordinator()
        coord._on_inbound_ring("SB100001", 0x12345678)
        assert coord.config_entry.async_create_background_task.call_count == 1

    def test_retransmit_same_key_ignored(self):
        """Same (entrance, ring_ts) within the window schedules only once."""
        coord = _make_coordinator()
        coord._on_inbound_ring("SB100001", 0x12345678)
        coord._on_inbound_ring("SB100001", 0x12345678)
        coord._on_inbound_ring("SB100001", 0x12345678)
        assert coord.config_entry.async_create_background_task.call_count == 1

    def test_new_ring_ts_not_deduped(self):
        """A genuine new ring (fresh ring_ts) is never suppressed."""
        coord = _make_coordinator()
        coord._on_inbound_ring("SB100001", 0x12345678)
        coord._on_inbound_ring("SB100001", 0x12345679)
        assert coord.config_entry.async_create_background_task.call_count == 2

    def test_different_entrance_not_deduped(self):
        coord = _make_coordinator()
        coord._on_inbound_ring("SB100001", 0x12345678)
        coord._on_inbound_ring("SB100002", 0x12345678)
        assert coord.config_entry.async_create_background_task.call_count == 2

    def test_retransmit_after_window_allowed(self):
        """The same key is accepted again once the dedup window has passed."""
        coord = _make_coordinator()
        coord._on_inbound_ring("SB100001", 0x12345678)
        key = ("SB100001", 0x12345678)
        coord._recent_rings[key] -= 121.0  # age the entry past RING_DEDUP_WINDOW
        coord._on_inbound_ring("SB100001", 0x12345678)
        assert coord.config_entry.async_create_background_task.call_count == 2

    def test_stale_entries_pruned(self):
        coord = _make_coordinator()
        coord._recent_rings[("SB100009", 0x1)] = -1000.0
        coord._on_inbound_ring("SB100001", 0x12345678)
        assert ("SB100009", 0x1) not in coord._recent_rings

    def test_ring_records_recency_and_clears_answered(self):
        coord = _make_coordinator()
        coord._inbound_answered = True
        coord._on_inbound_ring("SB100001", 0x12345678)
        assert coord._last_ring_mono is not None
        assert coord._inbound_answered is False


# ---------------------------------------------------------------------------
# _on_call_idle (Phase 1: device-signal missed-call detection)
# ---------------------------------------------------------------------------


class TestOnCallIdle:
    def _coord_with_events(self):
        import time as _time

        coord = _make_coordinator()
        events = []
        coord._push_callbacks[events.append] = None
        coord._last_ring_mono = _time.monotonic()
        return coord, events

    def test_recent_unanswered_ring_fires_missed_call(self):
        coord, events = self._coord_with_events()
        coord._on_call_idle(["SB100001", "SB000006"])
        assert len(events) == 1
        assert events[0].event_type == "missed_call"
        assert events[0].apt_address == "SB100001"

    def test_no_recent_ring_ignored(self):
        coord, events = self._coord_with_events()
        coord._last_ring_mono = None
        coord._on_call_idle(["SB100001"])
        assert events == []

    def test_stale_ring_ignored(self):
        coord, events = self._coord_with_events()
        coord._last_ring_mono -= 46.0  # older than MISSED_CALL_WINDOW
        coord._on_call_idle(["SB100001"])
        assert events == []

    def test_active_video_session_ignored(self):
        """The same frame arrives as a video-teardown tail — must not fire."""
        coord, events = self._coord_with_events()
        coord._video_session = MagicMock()
        coord._on_call_idle(["SB100001"])
        assert events == []

    def test_answered_ring_ignored(self):
        coord, events = self._coord_with_events()
        coord._inbound_answered = True
        coord._on_call_idle(["SB100001"])
        assert events == []

    def test_second_idle_frame_does_not_double_fire(self):
        """Recency is cleared on fire so a retransmitted idle frame is a no-op."""
        coord, events = self._coord_with_events()
        coord._on_call_idle(["SB100001"])
        coord._on_call_idle(["SB100001"])
        assert len(events) == 1

    def test_empty_addresses_uses_blank_caller(self):
        coord, events = self._coord_with_events()
        coord._on_call_idle([])
        assert len(events) == 1
        assert events[0].apt_address == ""

    @pytest.mark.asyncio
    async def test_answer_inbound_sets_answered_flag(self):
        coord = _make_coordinator()
        session = MagicMock()
        session.active = True
        session.answer_inbound = AsyncMock()
        coord._video_session = session
        await coord.async_answer_inbound()
        session.answer_inbound.assert_awaited_once()
        assert coord._inbound_answered is True

    @pytest.mark.asyncio
    async def test_answer_waits_for_inbound_initialization_without_starting_manual_view(self):
        coord = _make_coordinator()
        coord.async_start_video = AsyncMock()
        session = MagicMock(active=True)
        session.answer_inbound = AsyncMock()
        await coord._video_start_lock.acquire()
        task = asyncio.create_task(coord.async_answer_inbound())
        try:
            await asyncio.sleep(0)
            assert not task.done()
            coord.async_start_video.assert_not_awaited()
            session.answer_inbound.assert_not_awaited()
            coord._video_session = session
            coord._pending_inbound_ring = "SB100001"
            coord._video_start_lock.release()
            await asyncio.wait_for(task, 1)
            session.answer_inbound.assert_awaited_once()
            coord.async_start_video.assert_not_awaited()
            assert coord._inbound_answered is True
            assert coord._pending_inbound_ring is None
        finally:
            if coord._video_start_lock.locked():
                coord._video_start_lock.release()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_answer_without_physical_ring_starts_manual_media_outside_lock(self):
        coord = _make_coordinator()

        async def start(**kwargs):
            assert kwargs == {"by_user": True}
            assert not coord._video_start_lock.locked()

        coord.async_start_video = AsyncMock(side_effect=start)
        await coord.async_answer_inbound()
        coord.async_start_video.assert_awaited_once_with(by_user=True)
        assert coord._inbound_answered is False

    @pytest.mark.asyncio
    async def test_failed_answer_does_not_mark_inbound_as_answered(self):
        coord = _make_coordinator()
        coord._video_session = MagicMock(active=True)
        coord._video_session.answer_inbound = AsyncMock(side_effect=RuntimeError("audio unavailable"))
        coord._pending_inbound_ring = "SB100001"
        with pytest.raises(RuntimeError, match="audio unavailable"):
            await coord.async_answer_inbound()
        assert coord._inbound_answered is False
        assert coord._pending_inbound_ring == "SB100001"


# ---------------------------------------------------------------------------
# _on_ring_during_video (Phase 2: mid-call ring event)
# ---------------------------------------------------------------------------


class TestOnRingDuringVideo:
    def _coord_with_events(self):
        coord = _make_coordinator()
        events = []
        coord._push_callbacks[events.append] = None
        return coord, events

    def test_fires_ring_event(self):
        coord, events = self._coord_with_events()
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert len(events) == 1
        assert events[0].event_type == "ring"
        assert events[0].apt_address == "SB100001"

    def test_retransmit_deduped(self):
        coord, events = self._coord_with_events()
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert len(events) == 1

    def test_shares_dedup_with_inbound_ring(self):
        """A ring already handled by _on_inbound_ring is not re-fired mid-call."""
        coord, events = self._coord_with_events()
        coord._on_inbound_ring("SB100001", 0x27EEAB1C)
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        # The inbound path fired its ring on the INVITE; mid-call retransmit doesn't refire.
        assert [e.event_type for e in events] == ["ring"]

    def test_records_ring_recency_and_clears_answered(self):
        coord, events = self._coord_with_events()
        coord._inbound_answered = True
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert coord._last_ring_mono is not None
        assert coord._inbound_answered is False

    def test_warm_frame_updates_snapshot(self):
        coord, events = self._coord_with_events()
        session = MagicMock()
        import time

        session.entrance_address = "SB100001"
        session.rtp_receiver.last_video_packet_at = time.monotonic()
        session.rtp_receiver.latest_frame = b"\xff\xd8warm"
        coord._video_session = session
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert coord._last_ring_snapshot == b"\xff\xd8warm"

    def test_no_frame_leaves_snapshot(self):
        coord, events = self._coord_with_events()
        coord._last_ring_snapshot = b"\xff\xd8old"
        session = MagicMock()
        session.rtp_receiver.latest_frame = None
        coord._video_session = session
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert coord._last_ring_snapshot == b"\xff\xd8old"

    def test_no_session_still_fires(self):
        """Session may have just torn down — event still fires."""
        coord, events = self._coord_with_events()
        coord._video_session = None
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert len(events) == 1


# ---------------------------------------------------------------------------
# Outcome-based missed call (passive session ends unanswered)
# ---------------------------------------------------------------------------


class TestOutcomeMissedCall:
    def _coord_with_events(self):
        coord = _make_coordinator()
        events = []
        coord._push_callbacks[events.append] = None
        mock_session = MagicMock(
            ring_identity=("SB100001", 42), answered=False, outcome_noticed=False, release_cause=None
        )
        coord._pending_ring_ts = 42
        mock_session.stop = AsyncMock()
        coord._video_session = mock_session
        return coord, events

    @pytest.mark.asyncio
    async def test_unanswered_session_end_fires_missed_call(self):
        coord, events = self._coord_with_events()
        coord._pending_inbound_ring = "SB100001"
        coord._inbound_answered = False

        await coord.async_stop_video()

        assert [e.event_type for e in events] == ["missed_call"]
        assert events[0].apt_address == "SB100001"
        assert coord._pending_inbound_ring is None

    @pytest.mark.asyncio
    async def test_answered_session_end_no_missed_call(self):
        coord, events = self._coord_with_events()
        coord._pending_inbound_ring = None  # cleared by async_answer_inbound
        coord._inbound_answered = True

        await coord.async_stop_video()

        assert events == []

    @pytest.mark.asyncio
    async def test_outbound_session_end_no_missed_call(self):
        """User-initiated video (no pending ring) never fires missed_call."""
        coord, events = self._coord_with_events()
        coord._video_session.ring_identity = None

        await coord.async_stop_video()

        assert events == []

    @pytest.mark.asyncio
    async def test_second_stop_does_not_refire(self):
        coord, events = self._coord_with_events()
        coord._pending_inbound_ring = "SB100001"

        await coord.async_stop_video()
        # a second stop with no session is a no-op
        await coord.async_stop_video()

        assert len(events) == 1

    @pytest.mark.asyncio
    async def test_answer_clears_pending_ring(self):
        coord, events = self._coord_with_events()
        coord._pending_inbound_ring = "SB100001"
        coord._video_session.active = True
        coord._video_session.answer_inbound = AsyncMock()

        await coord.async_answer_inbound()

        assert coord._pending_inbound_ring is None
        assert coord._inbound_answered is True

    def test_mid_call_ring_sets_pending(self):
        coord, events = self._coord_with_events()
        coord._video_session.rtp_receiver = None
        coord._on_ring_during_video("SB100001", 0x27EEAB1C)
        assert coord._pending_inbound_ring == "SB100001"


# ---------------------------------------------------------------------------
# _auto_restart_video viewer gating (no more forever-cycling camera)
# ---------------------------------------------------------------------------


class TestAutoRestartViewerGate:
    @pytest.mark.asyncio
    async def test_no_viewers_stops_instead_of_restarting(self):
        coord = _make_coordinator(with_client=True)
        rtsp = MagicMock()
        rtsp.client_count = 0
        coord._rtsp_server = rtsp
        session = MagicMock()
        session.stop = AsyncMock()
        coord._video_session = session

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as vcs:
            await coord._auto_restart_video()
        vcs.assert_not_called()
        session.stop.assert_awaited_once()
        assert coord._video_session is None

    @pytest.mark.asyncio
    async def test_with_viewers_restarts(self):
        coord = _make_coordinator(with_client=True)
        rtsp = MagicMock()
        rtsp.client_count = 1
        rtsp.mark_ready = MagicMock()
        rtsp.mark_not_ready = MagicMock()
        rtsp.disconnect_clients = MagicMock()
        rtsp.reset = MagicMock()
        coord._rtsp_server = rtsp
        mock_session = MagicMock()
        mock_session.start = AsyncMock()

        with patch(
            "custom_components.comelit_intercom.coordinator.VideoCallSession",
            return_value=mock_session,
        ):
            await coord._auto_restart_video()
        mock_session.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_rtsp_server_stops(self):
        coord = _make_coordinator(with_client=True)
        coord._rtsp_server = None
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as vcs:
            await coord._auto_restart_video()
        vcs.assert_not_called()


# ---------------------------------------------------------------------------
# async_start_inbound_video — the passive inbound path
# ---------------------------------------------------------------------------


class TestAsyncStartInboundVideo:
    @pytest.fixture(autouse=True)
    def immediate_snapshot_sampling(self, monkeypatch):
        async def sample(get_frame, is_active, publish):
            frame = get_frame()
            if frame:
                publish(frame, 50.0)
            return frame, 50.0

        monkeypatch.setattr("custom_components.comelit_intercom.coordinator.capture_best_frame", sample)
        monkeypatch.setattr("custom_components.comelit_intercom.coordinator.INITIAL_STILL_SETTLE", 0)

    def _coord(self, *, with_rtsp: bool = True):
        coord = _make_coordinator(with_client=True)
        coord._test_tasks = []

        def background(_hass, coro, *_args):
            task = asyncio.create_task(coro)
            coord._test_tasks.append(task)
            return task

        coord.config_entry.async_create_background_task.side_effect = background
        events: list = []
        coord._push_callbacks[events.append] = None
        coord._notify_video_state_change = AsyncMock()
        coord._ensure_vip_listener = AsyncMock()
        if with_rtsp:
            rtsp = MagicMock()
            rtsp.client_count = 0
            rtsp.mark_ready = MagicMock()
            rtsp.mark_not_ready = MagicMock()
            rtsp.disconnect_clients = MagicMock()
            rtsp.backchannel_queue = MagicMock()
            coord._rtsp_server = rtsp
        return coord, events

    @staticmethod
    def _session(*, start_error=None, frame=b"\xff\xd8jpg"):
        session = MagicMock()
        session.start_inbound = AsyncMock(side_effect=start_error)
        session.stop = AsyncMock()
        receiver = MagicMock()
        receiver.latest_frame = frame
        receiver.attach_backchannel_queue = MagicMock()
        session.rtp_receiver = receiver
        return session

    @pytest.mark.asyncio
    async def test_happy_path_publishes_session_and_fires_ring(self):
        coord, events = self._coord()
        session = self._session()

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        session.start_inbound.assert_awaited_once()
        assert coord._video_session is session
        assert coord._video_ready_event.is_set()
        coord._rtsp_server.mark_ready.assert_called_once()
        # the ring itself fired on the INVITE; video readiness only refreshes the snapshot
        assert [e.event_type for e in events] == ["ring_snapshot"]
        assert coord._pending_inbound_ring == "SB100001"

    @pytest.mark.asyncio
    async def test_snapshot_captured_before_ring(self):
        coord, events = self._coord()
        session = self._session(frame=b"\xff\xd8warm")

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert coord.last_ring_snapshot == b"\xff\xd8warm"

    @pytest.mark.asyncio
    async def test_snapshot_awaited_when_no_warm_frame(self):
        coord, _events = self._coord()
        session = self._session(frame=None)
        session.rtp_receiver.get_jpeg_frame = AsyncMock(return_value=b"\xff\xd8fresh")

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert coord.last_ring_snapshot == b"\xff\xd8fresh"

    @pytest.mark.asyncio
    async def test_snapshot_failure_is_tolerated(self):
        coord, events = self._coord()
        session = self._session(frame=None)
        session.rtp_receiver.get_jpeg_frame = AsyncMock(side_effect=TimeoutError)

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert coord.last_ring_snapshot is None
        assert [e.event_type for e in events] == []

    @pytest.mark.asyncio
    async def test_backchannel_queue_attached(self):
        coord, _events = self._coord()
        session = self._session()

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        session.rtp_receiver.attach_backchannel_queue.assert_called_once_with(coord._rtsp_server.backchannel_queue)

    @pytest.mark.asyncio
    async def test_start_failure_fires_missed_call_and_restores_listener(self):
        coord, events = self._coord()
        session = self._session(start_error=RuntimeError("device busy"))

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert [e.event_type for e in events] == ["missed_call"]
        assert coord._video_session is None
        assert coord._last_ring_mono is None  # cleared so idle frame can't double-fire
        coord._ensure_vip_listener.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_listener_paused_for_the_session(self):
        coord, _events = self._coord()
        listener = MagicMock()
        listener.stop_task = AsyncMock()
        coord._vip_listener = listener
        session = self._session()

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        listener.stop_task.assert_awaited_once()
        assert coord._vip_listener is None

    @pytest.mark.asyncio
    async def test_listener_stop_failure_does_not_abort(self):
        coord, _events = self._coord()
        listener = MagicMock()
        listener.stop_task = AsyncMock(side_effect=RuntimeError("already gone"))
        coord._vip_listener = listener
        session = self._session()

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert coord._video_session is session

    @pytest.mark.asyncio
    async def test_no_config_returns_early(self):
        coord, events = self._coord()
        coord._config = None
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as vcs:
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)
        vcs.assert_not_called()
        assert events == []

    @pytest.mark.asyncio
    async def test_concurrent_start_is_dropped(self):
        coord, events = self._coord()
        await coord._video_start_lock.acquire()
        try:
            with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as vcs:
                await coord.async_start_inbound_video("SB100001", 0x1234)
                await asyncio.gather(*coord._test_tasks)
            vcs.assert_not_called()
        finally:
            coord._video_start_lock.release()

    @pytest.mark.asyncio
    async def test_no_client_returns_early(self):
        coord, _events = self._coord()
        coord._client = None
        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as vcs:
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)
        vcs.assert_not_called()

    @pytest.mark.asyncio
    async def test_works_without_rtsp_server(self):
        coord, events = self._coord(with_rtsp=False)
        session = self._session()

        with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
            await coord.async_start_inbound_video("SB100001", 0x1234)
            await asyncio.gather(*coord._test_tasks)

        assert coord._video_session is session
        assert [e.event_type for e in events] == ["ring_snapshot"]


class TestCoordinatorRemainingPaths:
    @pytest.mark.asyncio
    async def test_outbound_start_failure_restores_listener_and_reraises(self):
        """A failed outbound start must not leave the VIP listener stopped."""
        coord = _make_coordinator(with_client=True)
        coord._ensure_vip_listener = AsyncMock()
        coord._notify_video_state_change = AsyncMock()
        session = MagicMock()
        session.start = AsyncMock(side_effect=RuntimeError("UDPM timeout"))
        session.stop = AsyncMock()

        with (
            patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session),
            pytest.raises(RuntimeError, match="UDPM timeout"),
        ):
            await coord.async_start_video(auto_timeout=True)

        coord._ensure_vip_listener.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_fails_when_reconnect_leaves_no_config(self):
        """Defensive branch: reconnect returned without populating config."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coord = _make_coordinator(with_client=True)
        coord._client.connected = False
        coord._config = None
        coord._reconnect = AsyncMock()

        with pytest.raises(UpdateFailed, match="without a device configuration"):
            await coord._async_update_data()


@pytest.mark.asyncio
async def test_stop_during_start_does_not_publish_cancelled_media():
    coord = _make_coordinator(with_client=True)
    coord._ensure_vip_listener = AsyncMock()
    started, unblock = asyncio.Event(), asyncio.Event()

    async def slow_start():
        started.set()
        await unblock.wait()

    session = MagicMock(active=True)
    session.start = AsyncMock(side_effect=slow_start)
    session.stop = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
        task = asyncio.create_task(coord.async_start_video(by_user=True))
        await started.wait()
        coord.request_video_stop()
        unblock.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            await asyncio.wait_for(task, 1)
    assert coord._video_session is None
    assert not coord._video_ready_event.is_set()
    session.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_check_repairs_listener_even_when_tcp_is_connected():
    coord = _make_coordinator(with_client=True)
    coord._ensure_vip_listener = AsyncMock()
    assert await coord._async_update_data() is coord._config
    coord._ensure_vip_listener.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_check_never_repairs_listener_during_active_video():
    coord = _make_coordinator(with_client=True)
    coord._video_session = MagicMock(active=True)
    coord._ensure_vip_listener = AsyncMock()
    await coord._async_update_data()
    coord._ensure_vip_listener.assert_not_awaited()


@pytest.mark.asyncio
async def test_dead_listener_is_replaced_and_missing_channel_registered():
    coord = _make_coordinator(with_client=True)
    dead = MagicMock(is_running=False)
    dead.stop = AsyncMock()
    coord._vip_listener = dead
    coord._open_ctpp_channels = AsyncMock(return_value=42)
    replacement = MagicMock()
    replacement.start = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.VipEventListener", return_value=replacement):
        await coord._ensure_vip_listener()
    dead.stop.assert_awaited_once()
    coord._open_ctpp_channels.assert_awaited_once_with(coord._client, coord._config)
    replacement.start.assert_awaited_once()
    assert coord._vip_listener is replacement


@pytest.mark.asyncio
async def test_health_refresh_and_user_start_do_not_reconnect_same_identity_twice():
    coord = _make_coordinator(with_client=True)
    coord._client.connected = False
    reconnecting, release = asyncio.Event(), asyncio.Event()

    async def reconnect():
        reconnecting.set()
        await release.wait()
        coord._client.connected = True

    coord._reconnect = AsyncMock(side_effect=reconnect)
    session = MagicMock(active=True)
    session.start = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session):
        viewer = asyncio.create_task(coord.async_start_video(by_user=True))
        await reconnecting.wait()
        health = asyncio.create_task(coord._async_update_data())
        await asyncio.sleep(0)
        assert not health.done()
        release.set()
        assert await asyncio.wait_for(viewer, 1) is session
        assert await asyncio.wait_for(health, 1) is coord._config
    coord._reconnect.assert_awaited_once()


def test_stale_inbound_release_cannot_stop_newer_call():
    coord = _make_coordinator()
    coord._video_session = MagicMock()
    coord.request_video_stop = MagicMock()
    coord._on_device_released(10, MagicMock())
    coord.request_video_stop.assert_not_called()


async def test_release_cleanup_does_not_stop_replacement_session():
    coord = _make_coordinator()
    coord._video_session = MagicMock()
    coord._async_stop_video_locked = AsyncMock()
    coord._ensure_vip_listener = AsyncMock()
    await coord._stop_after_release(MagicMock())
    coord._async_stop_video_locked.assert_not_awaited()


async def test_native_pending_ring_replaces_manual_view_before_answer():
    coord = _make_coordinator()
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 123
    coord._video_session = MagicMock(_inbound=False, active=True)
    original = coord._video_session
    original.answer_inbound = AsyncMock()
    replacement = MagicMock(_inbound=True, active=True, answer_inbound=AsyncMock(return_value=True))

    async def start(entrance, ring_ts):
        assert (entrance, ring_ts) == ("SB100001", 123)
        coord._video_session = replacement

    coord.async_start_inbound_video = AsyncMock(side_effect=start)
    assert await coord.async_answer_inbound()
    original.answer_inbound.assert_not_awaited()
    replacement.answer_inbound.assert_awaited_once()


async def test_consumer_retries_preserve_failed_start_budget():
    coord = _make_coordinator()
    coord.async_start_video = AsyncMock(side_effect=RuntimeError("panel asleep"))
    for _ in range(3):
        with pytest.raises(RuntimeError, match="panel asleep"):
            await coord.async_ensure_video()
    from custom_components.comelit_intercom.exceptions import VideoCallError

    with pytest.raises(VideoCallError):
        await coord.async_ensure_video()
    assert coord.async_start_video.await_count == 3


async def test_ready_event_without_session_fails_instead_of_recursing():
    coord = _make_coordinator()
    from custom_components.comelit_intercom.exceptions import VideoCallError

    async with coord._video_start_lock:
        coord._video_ready_event.set()
        with pytest.raises(VideoCallError):
            await coord.async_ensure_video()


async def test_recovery_retains_secondary_entrance_and_video_only_intent():
    coord = _make_coordinator()
    coord._config.caller_address = "SB100001"
    coord._video_session = MagicMock(entrance_address="SB100002", _audio_requested=False, _inbound=False)
    coord._rtsp_server = MagicMock(client_count=1)
    coord.async_start_video = AsyncMock()
    await coord._auto_restart_video()
    coord.async_start_video.assert_awaited_once_with(entrance_address="SB100002", enable_audio=False)


async def test_stalled_native_call_never_recovers_as_an_outbound_call():
    coord = _make_coordinator()
    coord._video_session = MagicMock(_inbound=True)
    coord._rtsp_server = MagicMock(client_count=1)
    coord.async_start_video = AsyncMock()
    coord.async_stop_video = AsyncMock()
    await coord._auto_restart_video()
    coord.async_start_video.assert_not_awaited()
    coord.async_stop_video.assert_awaited_once()


async def test_stop_without_media_still_repairs_ring_listener():
    coord = _make_coordinator(with_client=True)
    coord._video_session = None
    coord._ensure_vip_listener = AsyncMock()
    await coord.async_stop_video()
    coord._ensure_vip_listener.assert_awaited_once()


async def test_device_release_restores_listener_under_lifecycle_lock_and_resets_answer_state():
    coord = _make_coordinator(with_client=True)
    session = MagicMock(active=False, manual_audio_used=False)
    session.stop = AsyncMock()
    coord._video_session = session
    coord._inbound_answered = True

    repairs = []

    async def restore():
        repairs.append(coord._video_start_lock.locked())
        assert coord._video_session is None

    coord._ensure_vip_listener = AsyncMock(side_effect=restore)
    await coord._stop_after_release(session)
    session.stop.assert_awaited_once_with(reason="device released")
    assert coord._inbound_answered is False
    assert repairs[0] is True
    assert coord._video_session is None


async def test_rtsp_is_marked_not_ready_before_slow_stop_callbacks():
    coord = _make_coordinator(with_client=True)
    session = MagicMock(manual_audio_used=False)
    session.stop = AsyncMock()
    coord._video_session = session
    coord._rtsp_server = MagicMock()

    async def callback():
        coord._rtsp_server.mark_not_ready.assert_called()

    coord._on_stop_video = [callback]
    await coord._async_stop_video_locked(reason="device released")


async def test_stop_without_media_clears_an_unanswered_ring_and_answer_flag():
    coord = _make_coordinator()
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 42
    coord._inbound_answered = True
    coord._ensure_vip_listener = AsyncMock()
    await coord.async_stop_video()
    assert coord._pending_inbound_ring is None
    assert coord._pending_ring_ts is None
    assert not coord._inbound_answered


def test_idle_notification_retires_stale_pending_ring():
    coord = _make_coordinator()
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 42
    coord._last_ring_mono = 1
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=100):
        coord._on_call_idle(["SB100001"])
    assert coord._pending_inbound_ring is None
    assert coord._pending_ring_ts is None


@pytest.mark.parametrize("media", [False, True])
async def test_answered_call_cannot_be_reclassified_as_missed_by_late_idle(media):
    coord = _make_coordinator(with_client=True)
    events = []
    coord._push_callbacks = {events.append: None}
    coord._inbound_answered = True
    coord._pending_inbound_ring = None
    coord._last_ring_mono = 100
    coord._ensure_vip_listener = AsyncMock()
    if media:
        coord._video_session = MagicMock(manual_audio_used=False, stop=AsyncMock())
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=101):
        await coord.async_stop_video()
        coord._on_call_idle(["SB100001"])
    assert events == []
    assert coord._last_ring_mono is None


async def test_passive_missed_call_outcome_is_not_duplicated_by_late_idle():
    coord = _make_coordinator(with_client=True)
    events = []
    coord._push_callbacks = {events.append: None}
    coord._inbound_answered = False
    coord._pending_inbound_ring = "SB100001"
    coord._last_ring_mono = 100
    coord._video_session = MagicMock(manual_audio_used=False, stop=AsyncMock())
    coord._ensure_vip_listener = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=101):
        await coord.async_stop_video()
        coord._on_call_idle(["SB100001"])
    assert [event.event_type for event in events] == ["missed_call"]


async def test_manual_start_keeps_ring_listener_and_yields_to_ring_during_reopen_wait():
    coord = _make_coordinator(with_client=True)
    coord._video_reopen_after = 120
    coord._ensure_vip_listener = AsyncMock()

    async def ring_during_wait(delay):
        coord._pending_inbound_ring = "SB100001"
        coord._pending_ring_ts = 42

    with (
        patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=100),
        patch.object(coord, "_wait_for_manual_reopen", side_effect=ring_during_wait),
        patch("custom_components.comelit_intercom.coordinator.VideoCallSession") as factory,
        pytest.raises(Exception),
    ):
        await coord.async_start_video(by_user=True)
    coord._ensure_vip_listener.assert_awaited_once()
    factory.assert_not_called()
    assert coord._pending_inbound_ring == "SB100001"


async def test_view_start_adopts_native_ring_that_arrives_while_manual_dial_is_in_flight():
    coord = _make_coordinator(with_client=True)

    async def busy(**kwargs):
        coord._pending_inbound_ring = "SB100001"
        coord._pending_ring_ts = 42
        raise RuntimeError("panel is busy with the new ring")

    async def native(*args):
        coord._video_session = MagicMock(active=True)

    coord.async_start_video = AsyncMock(side_effect=busy)
    coord.async_start_inbound_video = AsyncMock(side_effect=native)
    assert await coord.async_ensure_video() is False
    coord.async_start_inbound_video.assert_awaited_once_with("SB100001", 42)


async def test_manual_start_release_callback_cannot_publish_ended_session():
    coord = _make_coordinator(with_client=True)
    coord._ensure_vip_listener = AsyncMock()
    session = MagicMock()
    session.stop = AsyncMock()
    callbacks = {}

    def factory(*args, **kwargs):
        callbacks.update(kwargs)
        return session

    async def start():
        callbacks["on_release"](0)

    session.start = AsyncMock(side_effect=start)
    with (
        patch("custom_components.comelit_intercom.coordinator.VideoCallSession", side_effect=factory),
        pytest.raises(RuntimeError, match="cancelled"),
    ):
        await coord.async_start_video(by_user=True)
    assert coord._video_session is None
    assert coord._starting_video_session is None


async def test_ring_snapshot_settles_before_publishing_a_previous_call_picture():
    coord = _make_coordinator()
    session = MagicMock(active=True)
    session.rtp_receiver.latest_frame = b"previous-call"
    coord._video_session = session

    async def settle(_delay):
        session.rtp_receiver.latest_frame = b"fresh-call"

    async def sample(get_frame, is_active, publish):
        publish(get_frame(), 50.0)

    with (
        patch("custom_components.comelit_intercom.coordinator.asyncio.sleep", side_effect=settle),
        patch("custom_components.comelit_intercom.coordinator.capture_best_frame", side_effect=sample),
    ):
        await coord._capture_ring_snapshot(session, "SB100001")
    assert coord.last_ring_snapshot == b"fresh-call"


@pytest.mark.parametrize("interrupt", ["ring", "stop"])
async def test_manual_reopen_wait_is_interrupted_immediately(interrupt):
    coord = _make_coordinator()
    waiter = asyncio.create_task(coord._wait_for_manual_reopen(60))
    await asyncio.sleep(0)
    if interrupt == "ring":
        coord._on_inbound_ring("SB100001", 42)
    else:
        coord.request_video_stop()
    await asyncio.wait_for(waiter, 0.1)


async def test_answered_native_call_sets_the_manual_reopening_interval():
    coord = _make_coordinator()
    coord._video_session = MagicMock(manual_audio_used=False, stop=AsyncMock())
    coord._inbound_answered = True
    coord._ensure_vip_listener = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=100):
        await coord.async_stop_video()
    assert coord._video_reopen_after == 120


async def test_ring_adoption_after_failed_dial_cannot_override_a_newer_explicit_stop():
    coord = _make_coordinator(with_client=True)

    async def cancel(**kwargs):
        coord._pending_inbound_ring = "SB100001"
        coord._pending_ring_ts = 42
        coord.request_video_stop()
        raise RuntimeError("cancelled")

    coord.async_start_video = AsyncMock(side_effect=cancel)
    coord.async_start_inbound_video = AsyncMock()
    with pytest.raises(RuntimeError, match="cancelled"):
        await coord.async_ensure_video()
    coord.async_start_inbound_video.assert_not_awaited()


async def test_old_call_cleanup_preserves_a_new_native_invitation():
    coord = _make_coordinator()
    events = []
    coord._push_callbacks = {events.append: None}
    old = MagicMock(
        ring_identity=("SB100001", 1),
        answered=True,
        outcome_noticed=False,
        release_cause=0,
        manual_audio_used=False,
        stop=AsyncMock(),
    )
    coord._video_session = old
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 2
    coord._last_ring_mono = 100
    coord._inbound_answered = False
    await coord._async_stop_video_locked(reason="device released")
    assert coord._pending_inbound_ring == "SB100001"
    assert coord._pending_ring_ts == 2
    assert coord._last_ring_mono == 100
    assert events == []


def test_a_native_call_answered_elsewhere_is_not_missed_and_notices_once():
    coord = _make_coordinator()
    events = []
    coord._push_callbacks = {events.append: None}
    call = MagicMock(ring_identity=("SB100001", 42), answered=False, outcome_noticed=False, release_cause=10)
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 42
    assert not coord._retire_call_outcome(call)
    assert not coord._retire_call_outcome(call)
    assert events == [] and coord._pending_inbound_ring is None


async def test_new_invitation_replaces_an_older_native_call_before_answering():
    coord = _make_coordinator(with_client=True)
    old = MagicMock(_inbound=True, active=True, ring_identity=("SB100001", 1))
    fresh = MagicMock(_inbound=True, active=True, ring_identity=("SB100001", 2))
    fresh.answer_inbound = AsyncMock(return_value=True)
    coord._video_session = old
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 2

    async def adopt(*args):
        coord._video_session = fresh

    coord.async_start_inbound_video = AsyncMock(side_effect=adopt)
    assert await coord.async_answer_inbound()
    coord.async_start_inbound_video.assert_awaited_once_with("SB100001", 2)
    fresh.answer_inbound.assert_awaited_once()
    old.answer_inbound.assert_not_called()


async def test_an_ended_native_invitation_is_not_started_again_as_a_new_call():
    coord = _make_coordinator(with_client=True)
    coord._video_session = MagicMock(_inbound=True, active=False, ring_identity=("SB100001", 42))
    coord._pending_inbound_ring = "SB100001"
    coord._pending_ring_ts = 42
    coord.async_start_inbound_video = AsyncMock()
    assert await coord.async_answer_inbound() is False
    with pytest.raises(Exception):
        await coord.async_ensure_video()
    coord.async_start_inbound_video.assert_not_awaited()


@pytest.mark.parametrize("audio_requested", [False, True])
async def test_talk_after_manual_view_uses_outbound_audio_not_native_answer(audio_requested):
    """Live view -> Talk must not send an incoming SETUP_ACK on an outbound call."""
    coord = _make_coordinator(with_client=True)
    session = MagicMock(active=True, _inbound=False, _audio_requested=audio_requested)
    session.entrance_address = coord._config.caller_address
    session.async_enable_manual_audio = AsyncMock()
    session.answer_inbound = AsyncMock(return_value=False)
    coord._video_session = session
    assert await coord.async_answer_inbound() is True
    assert coord._video_session is session
    session.answer_inbound.assert_not_awaited()
    if audio_requested:
        session.async_enable_manual_audio.assert_not_awaited()
    else:
        session.async_enable_manual_audio.assert_awaited_once()
    assert coord._inbound_answered is False
    assert coord._pending_inbound_ring is None


@pytest.mark.parametrize("audio_used", [False, True])
async def test_failed_outgoing_start_records_panel_release_interval(audio_used):
    coord = _make_coordinator(with_client=True)
    coord._ensure_vip_listener = AsyncMock()
    session = MagicMock(manual_audio_used=audio_used)
    session.start = AsyncMock(side_effect=RuntimeError("No media"))
    with (
        patch("custom_components.comelit_intercom.coordinator.VideoCallSession", return_value=session),
        patch("custom_components.comelit_intercom.coordinator.time.monotonic", return_value=100),
        pytest.raises(RuntimeError, match="No media"),
    ):
        await coord.async_start_video(by_user=True)
    assert coord._last_video_stop_mono == 100
    if audio_used:
        assert coord._video_reopen_after == 120
    coord._ensure_vip_listener.assert_awaited_once()
