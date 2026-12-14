"""Select entity for the entrance panel's camera/door selector relay."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ComelitLocalConfigEntry, ComelitLocalCoordinator
from .entity import ComelitEntity

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitLocalConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the camera selector select entity."""
    coordinator = entry.runtime_data
    config = coordinator.device_config
    if not config:
        return
    if config.doors and entry.options.get("multi_entrance", False):
        async_add_entities([ComelitCameraSelector(coordinator, entry.entry_id)])


class ComelitCameraSelector(ComelitEntity, SelectEntity):
    """Select which entrance camera (and door) the panel streams and opens.

    Panel routing model (field-measured 2026-11-27): the relay position is
    physical state the panel never reports, and it is not predictable from
    the client side — a call can advance it or not. The decoded frames of
    each session are fingerprinted and compared against the references per
    slot; that identification — persisted across restarts — is what this
    entity shows. Selecting an option starts a session if none is running
    and toggles at most once towards it.
    """

    _attr_translation_key = "camera_selector"

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the camera selector entity."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_camera_selector"
        self._remove_state_callback: Callable[[], None] | None = None

    @property
    def options(self) -> list[str]:
        """Return the two user-labelled camera slots."""
        labels = self.coordinator.camera_labels()
        return [labels["cam1"], labels["cam2"]]

    @property
    def current_option(self) -> str | None:
        """Return the label of the verified active camera, if known.

        An unverified slot is only the last route that could be proven, and
        the relay may have moved since (field-measured 2026-12-12: the label
        said Camera 2 over a Camera 1 image, so selecting Camera 2 was a
        silent no-op). While a fresh round is still running the previous
        label stays visible; once it fails, the entity reports unknown
        instead of a stale camera.
        """
        if not self.coordinator.route_verified and not self.coordinator.route_identification_pending:
            return None
        slot = self.coordinator.active_camera_slot
        if slot is None:
            return None
        return self.coordinator.camera_labels().get(slot)

    async def async_select_option(self, option: str) -> None:
        """Reach the requested camera with at most one selector toggle.

        Panel model (field-measured 2026-11-27): a stop+start can advance
        the relay one step, but not reliably, so reaching a camera needs a
        live session first — start one, wait for its frames to be
        identified, and toggle only when the confirmed panel is not the
        requested one. When the view is inconclusive the stored slot is not
        trustworthy (it may already be stale), so the option always moves
        the relay once instead of silently doing nothing; the live image is
        the ground truth for manual control.
        """
        slot = self.coordinator.slot_for_label(option)
        if slot is None:
            _LOGGER.warning("Unknown camera option: %s", option)
            return
        session = self.coordinator.video_session
        if session is None or not session.active:
            await self.coordinator.async_start_video(auto_timeout=True, by_user=True)
        confidence = await self.coordinator.async_wait_for_route()
        if confidence in ("unknown", "fallback", "timeout"):
            _LOGGER.warning(
                "Camera selector: could not verify the streaming panel (%s) — "
                "advancing the relay once; check the live view",
                confidence,
            )
            await self.coordinator.async_toggle_camera_selection()
            return
        if self.coordinator.active_camera_slot == slot:
            _LOGGER.debug("Camera %s (%s) already selected", option, slot)
            return
        await self.coordinator.async_toggle_camera_selection()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose selector diagnostics (SSRC tracking state)."""
        return {
            "active_slot": self.coordinator.active_camera_slot,
            "video_ssrc": self.coordinator.camera_ssrc,
            "slot_map": {f"0x{ssrc:08X}": slot for ssrc, slot in self.coordinator.camera_slot_map.items()},
            "route_identification_pending": self.coordinator.route_identification_pending,
            "route_confidence": self.coordinator.route_confidence,
            "route_references": {
                slot: f"0x{reference:016X}" for slot, reference in self.coordinator.route_references.items()
            },
            "route_extra_references": {
                slot: [f"0x{reference:016X}" for reference in references]
                for slot, references in self.coordinator.route_extra_references.items()
            },
        }

    async def _async_video_state_changed(self) -> None:
        """Refresh HA state when the active camera slot may have changed."""
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register the slot-change listener once added to hass."""
        await super().async_added_to_hass()
        self._remove_state_callback = self.coordinator.add_video_state_change_callback(self._async_video_state_changed)
        # Pick up whatever the coordinator already learned before we existed
        # (e.g. after an entity-platform reload mid-session).
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the slot-change listener."""
        if self._remove_state_callback is not None:
            self._remove_state_callback()
            self._remove_state_callback = None
