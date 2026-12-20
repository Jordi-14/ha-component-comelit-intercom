"""Authenticated device ownership of a shared intercom conversation."""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.components.websocket_api import ActiveConnection

    from .coordinator import ComelitLocalCoordinator

OWNER_LEASE = 30


def audio_sends(sdp: str) -> bool:
    """Whether the offer permits the client to transmit an audio track."""
    directions = {"a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive"}
    sections = re.split(r"(?m)^m=", sdp.replace("\r\n", "\n"))
    default = next((line for line in sections[0].splitlines() if line in directions), "a=sendrecv")
    for section in sections[1:]:
        lines = section.splitlines()
        fields = lines[0].split() if lines else []
        if len(fields) < 2 or fields[0] != "audio" or fields[1].split("/")[0] == "0":
            continue
        if next((line for line in lines[1:] if line in directions), default) in {"a=sendonly", "a=sendrecv"}:
            return True
    return False


class Conversation:
    """Reserve before answering, authorize media, and release failed/stale owners."""

    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        self.coordinator = coordinator
        self.connection: ActiveConnection | None = None
        self.client: str | None = None
        self.native = False
        self.accepted = False
        self._lock = asyncio.Lock()
        self._lease: asyncio.TimerHandle | None = None
        self._deadline = 0.0
        self._microphones: dict[str, Callable[[], None]] = {}

    @property
    def ring_id(self) -> str | None:
        c = self.coordinator
        if not c.inbound_ring_pending:
            return None
        return f"{c._pending_inbound_ring}:{c._pending_ring_ts}:{c._last_ring_mono}"

    def owns(self, connection: ActiveConnection | None, client: str | None = None) -> bool:
        return (
            self.connection is not None and connection is self.connection and (client is None or client == self.client)
        )

    def status(self, connection: ActiveConnection, client: str) -> dict[str, Any]:
        own = self.owns(connection, client)
        if own:
            self._renew()
        c = self.coordinator
        return {
            "occupied": self.connection is not None,
            "owned_by_you": own,
            "answering": own and not self.accepted,
            "manual_reopen_wait": round(max(0, c._video_reopen_after - time.monotonic()), 1)
            if own and not self.accepted and not c.inbound_ring_pending
            else 0,
            "ring_id": self.ring_id,
            "ring_pending": c.inbound_ring_pending,
            "ring_age": max(0, time.monotonic() - c._last_ring_mono) if c._last_ring_mono is not None else None,
        }

    def _renew(self) -> None:
        self._deadline = time.monotonic() + OWNER_LEASE
        if self._lease:
            self._lease.cancel()
        self._lease = self.coordinator.hass.loop.call_later(OWNER_LEASE, self._expired)

    def _expired(self) -> None:
        connection, client = self.connection, self.client

        async def end() -> None:
            async with self._lock:
                if self.owns(connection, client) and time.monotonic() >= self._deadline:
                    self.clear()
                    self.coordinator.request_video_stop(by_user=False)
                    await self.coordinator.async_stop_video()

        self.coordinator.config_entry.async_create_background_task(
            self.coordinator.hass, end(), "comelit-owner-expired"
        )

    def clear(self) -> None:
        """Immediately revoke transmit peers before awaiting any device cleanup."""
        if self._lease:
            self._lease.cancel()
        self._lease = None
        self.connection = None
        self.client = None
        self.accepted = False
        self.native = False
        if self.coordinator.rtsp_server:
            self.coordinator.rtsp_server.set_microphone_enabled(False)
        peers, self._microphones = self._microphones, {}
        for close in peers.values():
            close()

    async def answer(self, connection: ActiveConnection, client: str, ring_id: str | None, native: bool) -> None:
        async with self._lock:
            if self.connection is not None:
                if self.owns(connection, client) and self.accepted:
                    self._renew()
                    return
                raise HomeAssistantError("This conversation is already being answered on another device")
            current = self.ring_id
            if ring_id != current or (
                current
                and (
                    self.coordinator._last_ring_mono is None or time.monotonic() - self.coordinator._last_ring_mono > 30
                )
            ):
                raise HomeAssistantError("That invitation has ended or changed")
            self.connection, self.client, self.native = connection, client, native
            self._renew()
            try:
                if not await self.coordinator.async_answer_inbound():
                    raise HomeAssistantError("The intercom did not accept the conversation")
                if not self.owns(connection, client):
                    raise HomeAssistantError("The invitation changed while answering")
                self.accepted = True
                self._renew()
                self.coordinator.phone_notifications.retire()
            except BaseException:
                if self.owns(connection, client):
                    self.clear()
                raise

    async def end(self, connection: ActiveConnection, client: str) -> None:
        async with self._lock:
            if not self.owns(connection, client):
                raise HomeAssistantError("Only the answering device can end this conversation")
            self.clear()
            self.coordinator.request_video_stop()
            await self.coordinator.async_stop_video()

    def authorize_microphone(self, connection: ActiveConnection | None, sdp: str, native_only: bool) -> bool:
        if connection is None or self.connection is None or not self.accepted:
            return False
        if native_only:
            owner = self.connection
            # The native app uses a separate websocket with its own session,
            # but the same authenticated app token and device network path.
            return bool(
                self.native
                and owner.refresh_token_id
                and connection.user.id == owner.user.id
                and connection.refresh_token_id == owner.refresh_token_id
                and connection.remote == owner.remote
            )
        client = re.search(r"(?m)^a=x-comelit-client:([^\r\n]+)", sdp)
        return bool(client and self.owns(connection, client.group(1)))

    def attach_microphone(self, session_id: str, close: Callable[[], None]) -> None:
        # A quick unmute/retry may arrive before the previous peer's teardown.
        # Replace only the already authenticated owner's old transmitter.
        peers, self._microphones = self._microphones, {}
        if self.coordinator.rtsp_server:
            self.coordinator.rtsp_server.set_microphone_enabled(False)
        for previous in peers.values():
            previous()
        self._microphones[session_id] = close
        if self.coordinator.rtsp_server:
            self.coordinator.rtsp_server.set_microphone_enabled(True)

    def microphone_active(self, session_id: str) -> bool:
        return self.accepted and session_id in self._microphones

    def require_owner(self, connection: ActiveConnection | None) -> None:
        if self.connection is not None and not self.owns(connection):
            raise HomeAssistantError("The answering device owns this conversation")

    def detach_microphone(self, session_id: str) -> None:
        self._microphones.pop(session_id, None)
        if not self._microphones and self.coordinator.rtsp_server:
            self.coordinator.rtsp_server.set_microphone_enabled(False)
