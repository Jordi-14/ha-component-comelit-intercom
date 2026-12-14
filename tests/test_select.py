"""Unit tests for the entrance camera selector entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from custom_components.comelit_intercom.select import ComelitCameraSelector


def _make_selector(
    slot: str | None,
    *,
    verified: bool = True,
    pending: bool = False,
) -> ComelitCameraSelector:
    """Build a selector with a mocked coordinator and known active slot."""
    coordinator = MagicMock()
    coordinator.active_camera_slot = slot
    coordinator.route_verified = verified
    coordinator.route_identification_pending = pending
    coordinator.route_confidence = "measured" if verified else "unknown"
    coordinator.camera_labels.return_value = {
        "cam1": "Urbanización",
        "cam2": "Casa",
    }
    coordinator.slot_for_label.side_effect = lambda label: {"Urbanización": "cam1", "Casa": "cam2"}.get(label)
    coordinator.video_session = MagicMock(active=True)
    coordinator.async_wait_for_route = AsyncMock(return_value="measured")
    coordinator.async_toggle_camera_selection = AsyncMock()

    selector = ComelitCameraSelector.__new__(ComelitCameraSelector)
    selector.coordinator = coordinator
    selector._entry_id = "entry_abc"
    return selector


def test_options_are_the_two_labels():
    selector = _make_selector("cam1")
    assert selector.options == ["Urbanización", "Casa"]


def test_current_option_follows_the_active_slot():
    assert _make_selector("cam2").current_option == "Casa"
    assert _make_selector(None).current_option is None


def test_current_option_hides_an_unverified_slot():
    """A stale route must not be presented as the active camera."""
    assert _make_selector("cam2", verified=False).current_option is None


def test_current_option_keeps_the_label_while_re_identifying():
    assert _make_selector("cam2", verified=False, pending=True).current_option == "Casa"


async def test_selecting_the_active_camera_does_not_toggle():
    selector = _make_selector("cam2")

    await selector.async_select_option("Casa")

    selector.coordinator.async_toggle_camera_selection.assert_not_awaited()


async def test_selecting_the_other_camera_toggles_once():
    selector = _make_selector("cam2")

    await selector.async_select_option("Urbanización")

    selector.coordinator.async_toggle_camera_selection.assert_awaited_once()


async def test_inconclusive_view_advances_once_towards_another_camera():
    selector = _make_selector("cam1")
    selector.coordinator.async_wait_for_route = AsyncMock(return_value="unknown")

    await selector.async_select_option("Casa")

    selector.coordinator.async_toggle_camera_selection.assert_awaited_once()


async def test_inconclusive_view_still_toggles_when_the_stale_slot_matches():
    """Field 2026-12-12: the label said Camera 2 over a Camera 1 image.

    The stored slot is the last *verified* route, so after a failed round it
    may be stale. A matching option must still give the user one toggle
    instead of a silent no-op.
    """
    selector = _make_selector("cam2")
    selector.coordinator.async_wait_for_route = AsyncMock(return_value="fallback")

    await selector.async_select_option("Casa")

    selector.coordinator.async_toggle_camera_selection.assert_awaited_once()
