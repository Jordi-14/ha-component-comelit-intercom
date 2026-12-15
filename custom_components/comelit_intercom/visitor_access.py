"""Explicit, expiring visitor access modes, disarmed on every integration load."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from .coordinator import ComelitLocalCoordinator
    from .models import Door


class VisitorAccess:
    """One dispatch per native ring, with no retry of uncertain commands."""

    def __init__(self, owner: ComelitLocalCoordinator) -> None:
        self.owner = owner
        self.mode = "off"
        self.expires_at = 0.0
        self.target: Door | None = None
        self.entrance_address: str | None = None
        self.last_result = "disarmed"
        self._generation = 0
        self._busy = False
        self._seen: set[tuple[str, int]] = set()

    def cancel(self) -> None:
        self._generation += 1
        self.mode = "off"
        self.target = None
        self.entrance_address = None
        self.expires_at = 0
        self.last_result = "disarmed"

    def arm(self, mode: str, door_id: int | None, minutes: int = 5, entrance_address: str | None = None) -> None:
        self.cancel()
        if mode == "off":
            return
        if mode not in ("next_visitor", "doctor") or not 1 <= minutes <= 120:
            raise HomeAssistantError("Choose next_visitor or doctor for 1-120 minutes")
        if not self.owner.config_entry.options.get("allow_auto_open", False):
            raise HomeAssistantError("Enable optional automatic opening in Configure first")
        if self.owner.config_entry.options.get("door_strategy") != "transaction":
            raise HomeAssistantError("Automatic opening requires matched transaction control mode")
        if self.owner.config_entry.options.get("multi_entrance", False):
            raise HomeAssistantError(
                "Automatic opening is unavailable for shared selector routes; use verified manual entrance control"
            )
        config = self.owner.device_config
        target = (
            next((door for door in config.doors if door.id == door_id and not door.is_actuator), None)
            if config
            else None
        )
        if target is None:
            raise HomeAssistantError("Choose one configured entrance door ID; actuators are not supported")
        assert config is not None
        source = entrance_address or config.caller_address
        if source not in {item.address for item in config.entrances}:
            raise HomeAssistantError("Choose one discovered native entrance address")
        self.entrance_address = source
        self.mode, self.target = mode, target
        self.expires_at = time.monotonic() + minutes * 60
        self._seen.clear()
        self.last_result = "armed"

    def native_ring(self, entrance: str, timestamp: int) -> None:
        """Only native CTP ring handlers may trigger this method."""
        if self.mode == "off":
            return
        if time.monotonic() >= self.expires_at:
            self.cancel()
            self.last_result = "expired"
            return
        config = self.owner.device_config
        if not config or entrance != self.entrance_address:
            return
        key = (entrance, timestamp)
        if key in self._seen or self._busy or self.target is None:
            return
        self._seen.add(key)
        # Bound history even if a panel generates a new ID for every ring.
        if len(self._seen) > 256:
            self.cancel()
            self.last_result = "ring_limit"
            return
        target, generation = self.target, self._generation
        if self.mode == "next_visitor":
            self.mode = "off"  # consume before scheduling, including uncertain delivery
        self._busy = True
        self.owner.config_entry.async_create_background_task(
            self.owner.hass,
            self._dispatch(target, generation, self.owner._video_stop_generation),
            "comelit-visitor-access",
        )

    async def _dispatch(self, target: Door, generation: int, stop_generation: int) -> None:
        try:
            # Permit an immediately following Stop/disarm to cancel before dispatch.
            await asyncio.sleep(0)
            if (
                generation != self._generation
                or stop_generation != self.owner._video_stop_generation
                or self.owner._shutting_down
            ):
                return
            if time.monotonic() >= self.expires_at:
                return
            self.last_result = "dispatching"
            await self.owner._async_shared_control(target)
            self.last_result = "completed_check_control_result"
        except Exception:
            self.last_result = "failed_no_retry"
        finally:
            self._busy = False
