"""Console health reads and explicit resets cannot actuate hardware outputs."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.comelit_intercom import _async_handle_reset_connection, _async_handle_session_status


async def test_health_read_reports_actual_source_freshness_without_starting_media():
    owner = MagicMock(_last_ring_mono=None)
    receiver = MagicMock(
        last_video_packet_at=99.5,
        last_audio_packet_at=5.0,
        video_packet_count=200,
        _audio_packet_count=10,
        audio_tx_real_count=400,
    )
    owner.video_session = MagicMock(active=True, rtp_receiver=receiver, renewal_count=1)
    owner._inbound_answered = True
    owner.inbound_ring_pending = False
    entry = MagicMock(runtime_data=owner)
    with (
        patch("custom_components.comelit_intercom._service_target_entries", return_value=[entry]),
        patch("custom_components.comelit_intercom.time.monotonic", return_value=100),
    ):
        response = await _async_handle_session_status(MagicMock(), MagicMock(data={}))
    assert response["video_age"] == 0.5
    assert response["audio_age"] == 95.0
    assert response["microphone_frames"] == 400
    owner.async_start_video.assert_not_called()
    owner.async_open_door.assert_not_called()


async def test_health_when_idle_does_not_invent_fresh_audio_or_video():
    owner = MagicMock(video_session=None, _last_ring_mono=None, inbound_ring_pending=False)
    entry = MagicMock(runtime_data=owner)
    with patch("custom_components.comelit_intercom._service_target_entries", return_value=[entry]):
        response = await _async_handle_session_status(MagicMock(), MagicMock(data={}))
    assert response["session_active"] is False
    assert response["audio_age"] is None
    assert response["video_age"] is None


async def test_reset_serializes_stop_and_registration_reconnect_and_clears_failed_start_budget():
    owner = MagicMock()
    owner._video_start_lock = asyncio.Lock()
    owner._consumer_failures = [1, 2]
    owner._media_recovery_attempts = [1, 2]

    async def reconnect():
        assert owner._video_start_lock.locked()
        owner._async_stop_video_locked.assert_awaited_once_with(reason="connection reset")
        assert not owner._consumer_failures
        assert not owner._media_recovery_attempts

    owner._async_stop_video_locked = AsyncMock()
    owner._reconnect = AsyncMock(side_effect=reconnect)
    owner._notify_video_state_change = AsyncMock()
    entry = MagicMock(runtime_data=owner)
    with patch("custom_components.comelit_intercom._service_target_entries", return_value=[entry]):
        await _async_handle_reset_connection(MagicMock(), MagicMock(data={}))
    owner.request_video_stop.assert_called_once()
    owner._reconnect.assert_awaited_once()
    owner._notify_video_state_change.assert_awaited_once()
    owner.async_open_door.assert_not_called()
    owner.async_start_video.assert_not_called()


async def test_ring_health_uses_server_monotonic_age_and_stable_invitation_identity():
    owner = MagicMock(video_session=None, _last_ring_mono=97.5, inbound_ring_pending=True)
    owner._pending_inbound_ring = "SB100001"
    owner._pending_ring_ts = 42
    with (
        patch(
            "custom_components.comelit_intercom._service_target_entries", return_value=[MagicMock(runtime_data=owner)]
        ),
        patch("custom_components.comelit_intercom.time.monotonic", return_value=100),
    ):
        response = await _async_handle_session_status(MagicMock(), MagicMock(data={}))
    assert response["ring_age"] == 2.5
    assert response["ring_id"] == "SB100001:42:97.5"
