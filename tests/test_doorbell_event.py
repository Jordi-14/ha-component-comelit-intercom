"""Tests for the doorbell event entity and shared panel mode switch."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytest.importorskip(
    "homeassistant.components.event",
    reason="Home Assistant is required for event entity tests",
)

from homeassistant.components.event import EventDeviceClass  # noqa: E402

from custom_components.comelit_intercom.event import (  # noqa: E402
    ComelitDoorbellEvent,
)
from custom_components.comelit_intercom.switch import (  # noqa: E402
    ComelitSharedPanelModeSwitch,
)
from custom_components.comelit_intercom.video.models import PushEvent  # noqa: E402


@pytest.fixture
def coordinator() -> MagicMock:
    """Return a coordinator with stable device identity fields."""
    instance = MagicMock()
    instance.entry.unique_id = "comelit-test"
    instance.host = "192.0.2.10"
    instance.shared_panel_mode = False
    return instance


def test_doorbell_event_metadata(coordinator: MagicMock) -> None:
    """The entity is a doorbell that only reports rings."""
    entity = ComelitDoorbellEvent(coordinator)

    assert entity.device_class is EventDeviceClass.DOORBELL
    assert entity.event_types == ["ring"]
    assert entity.unique_id == "comelit-test_doorbell_event"


def test_doorbell_event_fires_only_for_rings(coordinator: MagicMock) -> None:
    """Door-open and call-ended notifications must not look like presses."""
    entity = ComelitDoorbellEvent(coordinator)
    entity._trigger_event = MagicMock()
    entity.async_write_ha_state = MagicMock()

    entity._handle_push(PushEvent(event_type="door_opened"))
    entity._handle_push(PushEvent(event_type="call_ended"))
    entity._trigger_event.assert_not_called()

    entity._handle_push(PushEvent(event_type="ring", apt_address="SB000001"))
    entity._trigger_event.assert_called_once_with("ring", {"address": "SB000001"})
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_shared_panel_switch_updates_the_coordinator(
    coordinator: MagicMock,
) -> None:
    """The switch is off by default and mirrors its state to the coordinator."""
    entity = ComelitSharedPanelModeSwitch(coordinator)
    entity.async_write_ha_state = MagicMock()

    assert entity.is_on is False
    assert entity.unique_id == "comelit-test_shared_panel_mode"

    await entity.async_turn_on()
    assert coordinator.shared_panel_mode is True

    await entity.async_turn_off()
    assert coordinator.shared_panel_mode is False
