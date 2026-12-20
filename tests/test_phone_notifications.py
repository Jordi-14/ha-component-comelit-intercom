"""Immediate alerts, quiet fresh images and dismissal/answer races."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint
from homeassistant.core import HomeAssistant
from homeassistant.util import yaml as yaml_util

from custom_components.comelit_intercom.phone import PhoneNotifications

PATH = Path(__file__).parents[1] / "blueprints/automation/comelit_intercom/phone_doorbell.yaml"


def fixture(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    tasks = []

    def background(_hass, coroutine, _name):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    c = SimpleNamespace(
        hass=hass,
        conversation=SimpleNamespace(ring_id="invitation-one"),
        _last_ring_mono=time.monotonic(),
        config_entry=SimpleNamespace(entry_id="entry", async_create_background_task=background),
    )
    manager = PhoneNotifications(c)
    manager._send = AsyncMock()
    ring = datetime.now(UTC).isoformat()
    hass.states.async_set("event.ring", ring, {"event_type": "ring"})
    hass.states.async_set("image.ring", (datetime.now(UTC) - timedelta(days=1)).isoformat())
    data = {
        "action": "ring",
        "ring_event": ring,
        "doorbell_entity": "event.ring",
        "image_entity": "image.ring",
        "notify_service": "notify.mobile_app_phone",
        "dashboard_url": "/comelit-test/phone",
        "notification_style": "normal",
    }
    return manager, hass, data, tasks


async def test_blueprint_validates_and_does_not_wait_for_media():
    raw = yaml_util.load_yaml(str(PATH))
    Blueprint(raw, expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA)
    assert "wait_template" not in PATH.read_text()
    assert raw["blueprint"]["input"]["notification_style"]["default"] == "normal"


async def test_text_sends_before_photo_then_same_tag_gets_quiet_authenticated_image(tmp_path):
    manager, hass, data, tasks = fixture(tmp_path)
    await manager.notify(data)
    assert manager._send.await_count == 1
    first = manager._send.call_args.kwargs["data"]
    assert "image" not in first
    hass.states.async_set("image.ring", datetime.now(UTC).isoformat())
    await tasks[0]
    second = manager._send.call_args.kwargs["data"]
    assert second["tag"] == first["tag"]
    assert second["image"].startswith("/api/image_proxy/image.ring?")
    assert second["push"] == {"sound": "none", "interruption-level": "passive"}
    assert "entity_id" not in second and "video" not in second
    manager.retire()
    await asyncio.gather(*tasks)


async def test_dismiss_before_photo_cannot_revive_notification_or_stop_panel(tmp_path):
    manager, hass, data, tasks = fixture(tmp_path)
    await manager.notify(data)
    await manager.dismiss(data["notify_service"], data["ring_event"])
    hass.states.async_set("image.ring", datetime.now(UTC).isoformat())
    await asyncio.gather(*tasks)
    assert manager._send.await_count == 2
    assert manager._send.call_args.kwargs["message"] == "clear_notification"


async def test_answered_call_does_not_get_late_photo(tmp_path):
    manager, hass, data, tasks = fixture(tmp_path)
    await manager.notify(data)
    manager.coordinator.conversation.ring_id = None
    manager.retire()
    hass.states.async_set("image.ring", datetime.now(UTC).isoformat())
    await asyncio.gather(*tasks)
    assert all(
        call.kwargs.get("message") == "clear_notification" or "image" not in call.kwargs["data"]
        for call in manager._send.call_args_list
    )


async def test_duplicate_delivery_and_other_phone_dismissal_are_scoped(tmp_path):
    manager, hass, data, tasks = fixture(tmp_path)
    await manager.notify(data)
    await manager.notify(data)
    await manager.dismiss("notify.mobile_app_someone_else", data["ring_event"])
    assert manager._send.await_count == 1
    assert next(iter(manager.notices.values())).active
    manager.retire()
    await asyncio.gather(*tasks)


async def test_newer_ring_cannot_receive_an_old_invitation_image(tmp_path):
    manager, hass, data, tasks = fixture(tmp_path)
    await manager.notify(data)
    manager.coordinator.conversation.ring_id = "invitation-two"
    hass.states.async_set("image.ring", datetime.now(UTC).isoformat())
    await asyncio.gather(*tasks)
    assert manager._send.await_count == 1
    manager.retire()
    await asyncio.gather(*tasks)


async def test_popup_answer_url_keeps_query_before_fragment_and_replaces_stale_invitation(tmp_path):
    from urllib.parse import parse_qs, urlsplit

    manager, hass, data, tasks = fixture(tmp_path)
    data["dashboard_url"] = "/dashboard-all/seguretat?theme=night&comelit_answer=old&comelit_entry=other#videoporter"
    hass.states.async_set("image.ring", datetime.now(UTC).isoformat())
    await manager.notify(data)
    payload = manager._send.call_args.kwargs["data"]
    answer = urlsplit(payload["actions"][0]["uri"])
    assert answer.path == "/dashboard-all/seguretat"
    assert answer.fragment == "videoporter"
    assert parse_qs(answer.query) == {
        "theme": ["night"],
        "comelit_answer": [data["ring_event"]],
        "comelit_entry": ["entry"],
    }
    assert payload["url"] == data["dashboard_url"]
    manager.retire()
    await asyncio.gather(*tasks)
