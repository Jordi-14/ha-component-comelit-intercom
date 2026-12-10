"""Doorbell event entity for Comelit intercoms."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ComelitDataUpdateCoordinator
from .video.models import PushEvent

EVENT_RING = "ring"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the doorbell event entity."""
    coordinator: ComelitDataUpdateCoordinator = entry.runtime_data
    async_add_entities([ComelitDoorbellEvent(coordinator)])


class ComelitDoorbellEvent(EventEntity):
    """Fires when someone rings the flat at an entrance panel.

    Only rings are exposed: HomeKit and other doorbell consumers treat every
    event of a doorbell entity as a press, so door-open or call-ended
    notifications would cause false chimes.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = [EVENT_RING]
    _attr_should_poll = False

    def __init__(self, coordinator: ComelitDataUpdateCoordinator) -> None:
        """Initialize the doorbell event."""
        self._coordinator = coordinator
        entry_unique_id = coordinator.entry.unique_id or coordinator.host
        self._attr_unique_id = f"{entry_unique_id}_doorbell_event"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_unique_id)})

    async def async_added_to_hass(self) -> None:
        """Subscribe to intercom push notifications."""
        await super().async_added_to_hass()
        self.async_on_remove(self._coordinator.add_push_callback(self._handle_push))

    @callback
    def _handle_push(self, event: PushEvent) -> None:
        """Trigger the event for doorbell rings."""
        if event.event_type != EVENT_RING:
            return
        self._trigger_event(EVENT_RING, {"address": event.apt_address})
        self.async_write_ha_state()
