"""Optional recovery hint from a separate physical doorbell sensor."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.event import async_track_state_change_event

if TYPE_CHECKING:
    from .coordinator import ComelitLocalCoordinator

CONF_INCOMING_SENSOR = "incoming_call_sensor"
_LOGGER = logging.getLogger(__name__)

RING_HINT_SECONDS = 45.0
RING_GRACE_SECONDS = 0.75


class IncomingRecovery:
    """Repair idle registration without manufacturing a call from a sensor."""

    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        self.coordinator = coordinator
        self.hint_at: float | None = None
        self.last_action = "idle"

    def start(self) -> None:
        """Register an explicitly selected sensor; its initial state is not a ring."""
        sensor = self.coordinator.config_entry.options.get(CONF_INCOMING_SENSOR)
        if isinstance(sensor, str) and sensor.startswith("binary_sensor."):
            remove = async_track_state_change_event(self.coordinator.hass, sensor, self._changed)
            self.coordinator.config_entry.async_on_unload(remove)

    @property
    def pending(self) -> bool:
        return self.hint_at is not None and time.monotonic() - self.hint_at < RING_HINT_SECONDS

    def clear(self) -> None:
        self.hint_at = None

    def _changed(self, event: Any) -> None:
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        if new is None or new.state != "on" or (old is not None and old.state == "on"):
            return
        self.hint_at = now = time.monotonic()
        self.last_action = "waiting_for_native_call"
        owner = self.coordinator
        owner.config_entry.async_create_background_task(
            owner.hass, self.recover(now, owner._video_stop_generation), "comelit-external-ring-recovery"
        )

    async def recover(self, hint: float, generation: int) -> None:
        """Give native signaling a head start, then repair only an idle registration."""
        await asyncio.sleep(RING_GRACE_SECONDS)
        owner = self.coordinator
        async with owner._video_start_lock:
            if self.hint_at != hint or not self.pending or owner._video_stop_generation != generation:
                self.last_action = "cancelled"
                return
            if owner.video_session is not None or owner.inbound_ring_pending:
                self.last_action = "native_or_media_active"
                return
            if owner._last_ring_mono is not None and owner._last_ring_mono >= hint - 2:
                self.last_action = "native_call_seen"
                self.clear()
                return
            if not owner.config_entry.options.get("enable_notifications", True):
                self.last_action = "notifications_disabled"
                return
            try:
                self.last_action = await owner.async_refresh_idle_registration()
            except Exception:
                self.last_action = "failed"
                _LOGGER.debug("Incoming registration recovery failed", exc_info=True)
