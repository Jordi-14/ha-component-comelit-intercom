"""Immediate text alerts, then authenticated image updates for live invitations."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .coordinator import ComelitLocalCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass
class Notice:
    """One invitation on one phone; dismissal never affects other phones."""

    service: str
    ring: str
    invitation: str
    tag: str
    active: bool = True


class PhoneNotifications:
    def __init__(self, coordinator: ComelitLocalCoordinator) -> None:
        self.coordinator = coordinator
        self.notices: dict[tuple[str, str], Notice] = {}
        self._finished: set[tuple[str, str]] = set()

    async def _send(self, service: str, **data: Any) -> None:
        domain, name = service.split(".", 1)
        await self.coordinator.hass.services.async_call(domain, name, data, blocking=True)

    def retire(self) -> None:
        """Invalidate before awaiting push delivery, so no image can revive it."""
        notices = list(self.notices.values())
        self.notices.clear()
        for notice in notices:
            notice.active = False
            self._finished.add((notice.service, notice.ring))
        if len(self._finished) > 128:
            self._finished = {(notice.service, notice.ring) for notice in notices}

        async def clear() -> None:
            for notice in notices:
                try:
                    await self._send(notice.service, message="clear_notification", data={"tag": notice.tag})
                except HomeAssistantError:
                    _LOGGER.warning("Could not clear an ended intercom notification")

        if notices:
            self.coordinator.config_entry.async_create_background_task(
                self.coordinator.hass, clear(), "comelit-clear-alerts"
            )

    async def dismiss(self, service: str, ring: str) -> None:
        self._finished.add((service, ring))
        notice = self.notices.pop((service, ring), None)
        if notice is not None:
            notice.active = False
            await self._send(service, message="clear_notification", data={"tag": notice.tag})

    def _live(self, notice: Notice, event_entity: str) -> bool:
        event = self.coordinator.hass.states.get(event_entity)
        return bool(
            notice.active
            and self.coordinator._last_ring_mono is not None
            and time.monotonic() - self.coordinator._last_ring_mono < 30
            and event
            and event.state == notice.ring
            and self.coordinator.conversation.ring_id == notice.invitation
        )

    def _fresh(self, image_entity: str, ring: str) -> bool:
        image = self.coordinator.hass.states.get(image_entity)
        stamp, started = dt_util.parse_datetime(image.state) if image else None, dt_util.parse_datetime(ring)
        return bool(stamp and started and stamp >= started)

    async def notify(self, data: dict[str, Any]) -> None:
        service, ring = data["notify_service"], data["ring_event"]
        if data["action"] == "dismiss":
            await self.dismiss(service, ring)
            return
        c = self.coordinator
        invitation = c.conversation.ring_id
        if invitation is None or c._last_ring_mono is None:
            return
        if (service, ring) in self.notices or (service, ring) in self._finished:
            return
        notice = Notice(service, ring, invitation, f"comelit-{c.config_entry.entry_id}-{ring}")
        if not self._live(notice, data["doorbell_entity"]):
            return
        self.notices[(service, ring)] = notice
        path = data["dashboard_url"]
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise HomeAssistantError("Use a relative HA dashboard path")
        route = urlsplit(path)
        query = [
            (key, value)
            for key, value in parse_qsl(route.query, keep_blank_values=True)
            if key not in {"comelit_answer", "comelit_entry"}
        ]
        query.extend([("comelit_answer", ring), ("comelit_entry", c.config_entry.entry_id)])
        answer = urlunsplit(route._replace(query=urlencode(query)))
        payload: dict[str, Any] = {
            "url": path,
            "tag": notice.tag,
            "group": "comelit-intercom",
            "notification_icon": "mdi:doorbell-video",
            "color": "#42c797",
            "push": {"interruption-level": "time-sensitive" if data["notification_style"] == "prominent" else "active"},
            "action_data": {"config_entry_id": c.config_entry.entry_id, "notify_service": service, "ring_event": ring},
            "actions": [
                {
                    "action": "URI",
                    "title": "Answer",
                    "uri": answer,
                    "authenticationRequired": True,
                    "icon": "sfsymbols:phone.fill",
                },
                {
                    "action": "COMELIT_DISMISS",
                    "title": "Dismiss",
                    "icon": "sfsymbols:xmark.circle",
                    "destructive": True,
                },
            ],
        }
        fresh = self._fresh(data["image_entity"], ring)
        if fresh:
            payload.update(
                image=f"/api/image_proxy/{data['image_entity']}?{urlencode({'v': ring})}",
                attachment={"content-type": "jpeg"},
            )
        try:
            await self._send(
                service,
                title="Door intercom",
                message="Someone is at the entrance. Answer to talk, or dismiss this alert.",
                data=payload,
            )
        except HomeAssistantError:
            notice.active = False
            self.notices.pop((service, ring), None)
            raise
        if not self._live(notice, data["doorbell_entity"]):
            await self._send(service, message="clear_notification", data={"tag": notice.tag})
            return
        if not fresh:
            c.config_entry.async_create_background_task(
                c.hass, self._enrich(notice, data, payload), "comelit-alert-preview"
            )

    async def _enrich(self, notice: Notice, data: dict[str, Any], payload: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(10):
                while self._live(notice, data["doorbell_entity"]):
                    if self._fresh(data["image_entity"], notice.ring):
                        payload = {
                            **payload,
                            "image": f"/api/image_proxy/{data['image_entity']}?{urlencode({'v': notice.ring})}",
                            "attachment": {"content-type": "jpeg"},
                            "push": {"sound": "none", "interruption-level": "passive"},
                        }
                        await self._send(
                            notice.service,
                            title="Door intercom",
                            message="Someone is at the entrance. Answer to talk, or dismiss this alert.",
                            data=payload,
                        )
                        # A dismissal/answer may race the push request itself.
                        if not self._live(notice, data["doorbell_entity"]):
                            await self._send(notice.service, message="clear_notification", data={"tag": notice.tag})
                        return
                    await asyncio.sleep(0.1)
        except TimeoutError:
            return
        except HomeAssistantError:
            _LOGGER.warning("Could not update the intercom notification preview")
