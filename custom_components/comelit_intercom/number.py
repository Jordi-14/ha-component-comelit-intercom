"""Number entities for Comelit dashboard previews."""

from __future__ import annotations

import math

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_ENTRANCE_GAIN,
    CONF_MICROPHONE_GAIN,
    DEFAULT_STILL_PREVIEW_INTERVAL,
    DOMAIN,
    MAX_AUDIO_GAIN_DB,
    MAX_STILL_PREVIEW_INTERVAL,
    MIN_AUDIO_GAIN_DB,
    MIN_STILL_PREVIEW_INTERVAL,
    STILL_PREVIEW_INTERVAL_STEP,
)
from .coordinator import ComelitLocalCoordinator
from .entity import ComelitEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the still-preview interval number."""
    coordinator: ComelitLocalCoordinator = entry.runtime_data
    async_add_entities(
        [
            ComelitStillPreviewInterval(coordinator),
            ComelitAudioGain(coordinator, entry.entry_id, microphone=True),
            ComelitAudioGain(coordinator, entry.entry_id, microphone=False),
        ]
    )


class ComelitAudioGain(ComelitEntity, NumberEntity):
    """Persistent, live software gain shared by all viewers of this entry."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = MIN_AUDIO_GAIN_DB
    _attr_native_max_value = MAX_AUDIO_GAIN_DB
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "dB"

    def __init__(self, coordinator: ComelitLocalCoordinator, entry_id: str, *, microphone: bool) -> None:
        super().__init__(coordinator, entry_id)
        self._microphone = microphone
        self._attr_translation_key = "microphone_gain" if microphone else "entrance_audio_gain"
        self._attr_icon = "mdi:microphone" if microphone else "mdi:volume-high"
        self._attr_unique_id = f"{entry_id}_{self._attr_translation_key}"

    @property
    def native_value(self) -> float:
        if self._microphone:
            return round(
                20 * math.log10(float(self.coordinator.config_entry.options.get(CONF_MICROPHONE_GAIN, "1"))), 2
            )
        return float(self.coordinator.config_entry.options.get(CONF_ENTRANCE_GAIN, 0))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        async def changed() -> None:
            self.async_write_ha_state()

        self.async_on_remove(self.coordinator.add_video_state_change_callback(changed))

    async def async_set_native_value(self, value: float) -> None:
        if not math.isfinite(value) or not MIN_AUDIO_GAIN_DB <= value <= MAX_AUDIO_GAIN_DB:
            raise ValueError("Gain must be between -12 and +12 dB")
        if self._microphone:
            await self.coordinator.async_set_microphone_gain(str(10 ** (value / 20)))
        else:
            if self.coordinator.rtsp_server:
                self.coordinator.rtsp_server.set_entrance_gain(10 ** (value / 20))
            self.hass.config_entries.async_update_entry(
                self.coordinator.config_entry,
                options={**self.coordinator.config_entry.options, CONF_ENTRANCE_GAIN: value},
            )
            await self.coordinator._notify_video_state_change()


class ComelitStillPreviewInterval(RestoreNumber):
    """Select minutes between stills, with zero meaning live video."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:timer-outline"
    _attr_translation_key = "still_preview_interval"
    _attr_mode = NumberMode.BOX
    _attr_should_poll = False
    _attr_native_min_value = MIN_STILL_PREVIEW_INTERVAL
    _attr_native_max_value = MAX_STILL_PREVIEW_INTERVAL
    _attr_native_step = STILL_PREVIEW_INTERVAL_STEP
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        """Initialize the interval with a conservative default."""
        entry_unique_id = coordinator.config_entry.unique_id or coordinator.host
        self._attr_unique_id = f"{entry_unique_id}_still_preview_interval"
        self._attr_native_value = DEFAULT_STILL_PREVIEW_INTERVAL
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_unique_id)},
            name=f"Comelit Intercom ({coordinator.host})",
            manufacturer="Comelit",
            model="ICONA Bridge",
        )

    async def async_added_to_hass(self) -> None:
        """Restore the user's previous interval."""
        await super().async_added_to_hass()
        if (
            last_number := await self.async_get_last_number_data()
        ) is not None and last_number.native_value is not None:
            self._attr_native_value = self._normalized(last_number.native_value)

    async def async_set_native_value(self, value: float) -> None:
        """Store a valid half-minute interval."""
        self._attr_native_value = self._normalized(value)
        self.async_write_ha_state()

    @staticmethod
    def _normalized(value: float) -> float:
        """Clamp and round a value to a supported half-minute step."""
        stepped = round(float(value) / STILL_PREVIEW_INTERVAL_STEP)
        normalized = stepped * STILL_PREVIEW_INTERVAL_STEP
        return min(
            MAX_STILL_PREVIEW_INTERVAL,
            max(MIN_STILL_PREVIEW_INTERVAL, normalized),
        )
