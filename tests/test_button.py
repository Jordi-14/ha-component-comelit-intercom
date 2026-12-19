"""Unit tests for button entities."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.button import (
    ComelitAnswerDoorbellButton,
    ComelitDoorButton,
    ComelitStartVideoButton,
    ComelitStopVideoButton,
    ComelitSwitchCameraButton,
)
from custom_components.comelit_intercom.exceptions import VideoCallError
from custom_components.comelit_intercom.models import Door


def _make_stop_button() -> ComelitStopVideoButton:
    """Create a ComelitStopVideoButton with a mocked coordinator."""
    coordinator = MagicMock()
    coordinator.async_stop_video = AsyncMock()
    coordinator.request_video_stop = MagicMock()

    btn = ComelitStopVideoButton.__new__(ComelitStopVideoButton)
    btn.coordinator = coordinator
    return btn


class TestComelitStopVideoButton:
    @pytest.mark.asyncio
    async def test_press_calls_request_video_stop_before_async_stop(self):
        """request_video_stop() must be called before async_stop_video().

        This ensures the prewarm loop sees the flag and aborts before
        async_stop_video() cancels it, preventing a race where a new session
        is established right after stop.
        """
        btn = _make_stop_button()
        call_order = []

        btn.coordinator.request_video_stop = MagicMock(side_effect=lambda: call_order.append("request_stop"))
        btn.coordinator.async_stop_video = AsyncMock(side_effect=lambda: call_order.append("async_stop"))

        await btn.async_press()

        assert call_order == ["request_stop", "async_stop"]

    @pytest.mark.asyncio
    async def test_press_does_not_raise_on_exception(self):
        """async_press must not propagate exceptions."""
        btn = _make_stop_button()
        btn.coordinator.async_stop_video = AsyncMock(side_effect=RuntimeError("stop failed"))

        await btn.async_press()  # should not raise


# ---------------------------------------------------------------------------
# ComelitDoorButton
# ---------------------------------------------------------------------------


def _make_door_button() -> ComelitDoorButton:
    coordinator = MagicMock()
    coordinator.async_open_door = AsyncMock()
    coordinator.request_video_stop = MagicMock()
    coordinator.async_stop_video = AsyncMock()
    coordinator.video_session = None

    door = Door(id=0, index=0, name="Main Gate", apt_address="SB100001", output_index=0)
    btn = ComelitDoorButton.__new__(ComelitDoorButton)
    btn.coordinator = coordinator
    btn._door = door
    btn.hass = MagicMock()
    return btn


class TestComelitDoorButton:
    @pytest.mark.asyncio
    async def test_press_calls_open_door(self):
        """async_press calls coordinator.async_open_door with the door."""
        btn = _make_door_button()
        await btn.async_press()
        btn.coordinator.async_open_door.assert_awaited_once_with(btn._door)

    @pytest.mark.asyncio
    async def test_press_does_not_schedule_stop_when_no_session(self):
        """No delayed stop is scheduled when no video session is active."""
        btn = _make_door_button()
        btn.coordinator.video_session = None

        await btn.async_press()

        btn.coordinator.config_entry.async_create_background_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_opening_door_keeps_video_recovery_enabled(self):
        btn = _make_door_button()
        btn.coordinator.video_session = MagicMock(active=True)
        await btn.async_press()
        btn.coordinator.async_open_door.assert_awaited_once_with(btn._door)
        btn.coordinator.request_video_stop.assert_not_called()
        btn.coordinator.async_stop_video.assert_not_awaited()
        btn.coordinator.config_entry.async_create_background_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_press_reports_door_open_failure(self):
        """An unsuccessful command must be visible to the caller."""
        btn = _make_door_button()
        btn.coordinator.async_open_door = AsyncMock(side_effect=RuntimeError("timeout"))

        with pytest.raises(RuntimeError, match="timeout"):
            await btn.async_press()


# ---------------------------------------------------------------------------
# Constructor coverage (via real __init__, not __new__)
# ---------------------------------------------------------------------------


class TestButtonConstructors:
    def test_door_button_init(self):
        coordinator = MagicMock()
        coordinator.config_entry.unique_id = "entry_abc"
        door = Door(id=0, index=3, name="Gate", apt_address="SB100001", output_index=0)
        btn = ComelitDoorButton(coordinator, door, "entry_abc")
        assert btn._attr_unique_id == "entry_abc_opendoor_SB100001_0"
        assert btn._door is door
        assert btn._entry_id == "entry_abc"
        assert btn._attr_name == "Gate"

    def test_start_video_button_init(self):
        coordinator = MagicMock()
        btn = ComelitStartVideoButton(coordinator, "entry_abc")
        assert btn._attr_unique_id == "entry_abc_video_start"
        assert btn._entry_id == "entry_abc"

    def test_stop_video_button_init(self):
        coordinator = MagicMock()
        btn = ComelitStopVideoButton(coordinator, "entry_abc")
        assert btn._attr_unique_id == "entry_abc_video_stop"
        assert btn._entry_id == "entry_abc"


# ---------------------------------------------------------------------------
# ComelitStartVideoButton.async_press
# ---------------------------------------------------------------------------


class TestComelitStartVideoButton:
    @pytest.mark.asyncio
    async def test_press_no_config_returns_early(self):
        coordinator = MagicMock()
        coordinator.device_config = None
        btn = ComelitStartVideoButton(coordinator, "entry_abc")
        await btn.async_press()
        coordinator.async_start_video.assert_not_called()

    @pytest.mark.asyncio
    async def test_press_starts_video(self):
        coordinator = MagicMock()
        coordinator.device_config = MagicMock()
        coordinator.inbound_ring_pending = False
        coordinator.async_start_video = AsyncMock()
        btn = ComelitStartVideoButton(coordinator, "entry_abc")
        await btn.async_press()
        coordinator.async_start_video.assert_awaited_once_with(by_user=True)

    @pytest.mark.asyncio
    async def test_press_does_not_raise_on_exception(self):
        coordinator = MagicMock()
        coordinator.device_config = MagicMock()
        coordinator.async_start_video = AsyncMock(side_effect=RuntimeError("fail"))
        btn = ComelitStartVideoButton(coordinator, "entry_abc")
        with pytest.raises(VideoCallError):
            await btn.async_press()


# ---------------------------------------------------------------------------
# async_setup_entry
# ---------------------------------------------------------------------------


class TestButtonSetupEntry:
    @pytest.mark.asyncio
    async def test_setup_entry_creates_entities_for_doors(self):
        from custom_components.comelit_intercom.button import async_setup_entry

        door = Door(id=0, index=0, name="Main", apt_address="SB100001", output_index=0)
        coordinator = MagicMock()
        coordinator.device_config = MagicMock(doors=[door])
        entry = MagicMock()
        entry.runtime_data = coordinator
        entry.entry_id = "entry_abc"
        added: list = []
        await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
        # 1 door button + start video + stop video + answer doorbell
        # + switch camera = 5
        assert len(added) == 5
        assert isinstance(added[0], ComelitDoorButton)
        assert isinstance(added[1], ComelitStartVideoButton)
        assert isinstance(added[2], ComelitStopVideoButton)
        assert isinstance(added[3], ComelitAnswerDoorbellButton)
        assert isinstance(added[4], ComelitSwitchCameraButton)

    @pytest.mark.asyncio
    async def test_setup_entry_no_config_adds_nothing(self):
        from custom_components.comelit_intercom.button import async_setup_entry

        coordinator = MagicMock()
        coordinator.device_config = None
        entry = MagicMock()
        entry.runtime_data = coordinator
        added: list = []
        await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
        assert len(added) == 0

    @pytest.mark.asyncio
    async def test_setup_entry_no_doors_still_adds_call_controls(self):
        from custom_components.comelit_intercom.button import async_setup_entry

        coordinator = MagicMock()
        coordinator.device_config = MagicMock(doors=[])
        entry = MagicMock()
        entry.runtime_data = coordinator
        entry.entry_id = "entry_abc"
        entry.options = {}
        added: list = []
        await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
        assert len(added) == 3


# ---------------------------------------------------------------------------
# ComelitAnswerDoorbellButton
# ---------------------------------------------------------------------------


def _make_answer_button() -> ComelitAnswerDoorbellButton:
    coordinator = MagicMock()
    coordinator.async_answer_inbound = AsyncMock()
    btn = ComelitAnswerDoorbellButton.__new__(ComelitAnswerDoorbellButton)
    btn.coordinator = coordinator
    return btn


class TestComelitAnswerDoorbellButton:
    @pytest.mark.asyncio
    async def test_press_answers_inbound_call(self):
        btn = _make_answer_button()
        await btn.async_press()
        btn.coordinator.async_answer_inbound.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_press_reports_answer_failure_to_service_caller(self):
        """Clients must not continue into WebRTC after a failed answer."""
        btn = _make_answer_button()
        btn.coordinator.async_answer_inbound = AsyncMock(side_effect=RuntimeError("no session"))
        with pytest.raises(VideoCallError):
            await btn.async_press()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [False, True])
async def test_specific_session_error_reaches_service_caller_unchanged(answer):
    coordinator = MagicMock()
    coordinator.device_config = MagicMock()
    coordinator.inbound_ring_pending = False
    specific = VideoCallError("Another manual session may be active")
    coordinator.async_start_video = AsyncMock(side_effect=specific)
    coordinator.async_answer_inbound = AsyncMock(side_effect=specific)
    button = (
        ComelitAnswerDoorbellButton(coordinator, "test") if answer else ComelitStartVideoButton(coordinator, "test")
    )
    with pytest.raises(VideoCallError) as caught:
        await button.async_press()
    assert caught.value is specific


async def test_view_button_preserves_a_pending_native_ring_without_answering_it():
    coordinator = MagicMock()
    coordinator.inbound_ring_pending = True
    coordinator.async_ensure_video = AsyncMock()
    coordinator.async_start_video = AsyncMock()
    await ComelitStartVideoButton(coordinator, "entry_abc").async_press()
    coordinator.async_ensure_video.assert_awaited_once_with(enable_audio=False)
    coordinator.async_start_video.assert_not_awaited()


async def test_answer_button_reports_a_refused_audio_connection():
    from custom_components.comelit_intercom.button import ComelitAnswerDoorbellButton
    from custom_components.comelit_intercom.exceptions import VideoCallError

    coordinator = MagicMock(async_answer_inbound=AsyncMock(return_value=False))
    with pytest.raises(VideoCallError, match="did not accept"):
        await ComelitAnswerDoorbellButton(coordinator, "entry_abc").async_press()
