"""Switch entities for Comelit dashboard previews."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import ComelitLocalCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the automatic still-preview switch."""
    coordinator: ComelitLocalCoordinator = entry.runtime_data
    async_add_entities(
        [
            ComelitAutomaticStillPreviewsSwitch(coordinator),
            ComelitSharedPanelModeSwitch(coordinator),
            ComelitRingVideoSwitch(coordinator),
            ComelitAudioRecoverySwitch(coordinator),
            ComelitFrameAcksSwitch(coordinator),
        ]
    )


class ComelitAutomaticStillPreviewsSwitch(RestoreEntity, SwitchEntity):
    """Enable automatic previews in visible Comelit dashboard cards."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:camera-timer"
    _attr_translation_key = "automatic_still_previews"
    _attr_should_poll = False

    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        """Initialize the preview switch, disabled for privacy by default."""
        entry_unique_id = coordinator.config_entry.unique_id or coordinator.host
        self._attr_unique_id = f"{entry_unique_id}_automatic_still_previews"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_unique_id)},
            name=f"Comelit Intercom ({coordinator.host})",
            manufacturer="Comelit",
            model="ICONA Bridge",
        )

    async def async_added_to_hass(self) -> None:
        """Restore the user's previous preference."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            self._attr_is_on = last_state.state == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable dashboard-controlled previews."""
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable dashboard-controlled previews."""
        self._attr_is_on = False
        self.async_write_ha_state()


class ComelitPanelOptionSwitch(RestoreEntity, SwitchEntity):
    """A persistent option mirrored directly into the running coordinator."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    option: str

    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{coordinator.config_entry.unique_id or coordinator.host}_{self.option}"
        self._attr_is_on = bool(getattr(coordinator, self.option))
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.config_entry.unique_id or coordinator.host)}
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        self._attr_is_on = value
        setattr(self._coordinator, self.option, value)
        entry = self._coordinator.config_entry
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, self.option: value})
        self.async_write_ha_state()


class ComelitSharedPanelModeSwitch(ComelitPanelOptionSwitch):
    option = "shared_panel_mode"
    _attr_translation_key = "shared_panel_mode"
    _attr_icon = "mdi:account-group"


class ComelitRingVideoSwitch(ComelitPanelOptionSwitch):
    option = "ring_video"
    _attr_translation_key = "ring_video"
    _attr_icon = "mdi:video-switch"


class ComelitAudioRecoverySwitch(ComelitPanelOptionSwitch):
    """Select audio re-offer for newly started manual calls."""

    option = "audio_reoffer"
    _attr_translation_key = "audio_recovery"
    _attr_icon = "mdi:volume-sync"
    _attr_entity_category = EntityCategory.CONFIG


class ComelitFrameAcksSwitch(ComelitPanelOptionSwitch):
    """Opt-in A/B for frame-derived empty-DATA acknowledgments."""

    option = "frame_acks"
    _attr_translation_key = "frame_acks"
    _attr_icon = "mdi:swap-horizontal"
    _attr_entity_category = EntityCategory.CONFIG
