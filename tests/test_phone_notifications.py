"""Exercise the actual phone blueprint templates without notifying a phone."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.template import Template
from homeassistant.util import yaml as yaml_util

PATH = Path(__file__).parents[1] / "blueprints/automation/comelit_intercom/phone_doorbell.yaml"
INPUTS = {
    "doorbell_event": "event.test_ring",
    "ring_image": "image.test_ring",
    "notify_service": "notify.mobile_app_test_phone",
    "dashboard_url": "/comelit-test/phone",
    "config_entry_id": "test-entry",
}


def render(value, variables, hass):
    if isinstance(value, dict):
        return {key: render(item, variables, hass) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, variables, hass) for item in value]
    return Template(value, hass).async_render(variables) if isinstance(value, str) else value


@pytest.mark.parametrize("fresh", [True, False])
async def test_phone_notice_only_attaches_a_fresh_ring_image(tmp_path, fresh):
    hass = HomeAssistant(str(tmp_path))
    raw = yaml_util.load_yaml(str(PATH))
    Blueprint(raw, expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA)
    config = yaml_util.substitute(raw, INPUTS)
    ring = datetime.now(UTC) - timedelta(seconds=5)
    event = State("event.test_ring", ring.isoformat(), {"event_type": "ring"})
    hass.states.async_set("event.test_ring", event.state, event.attributes)
    hass.states.async_set("image.test_ring", (ring + timedelta(seconds=2 if fresh else -60)).isoformat())
    variables = {
        **config["variables"],
        "trigger": SimpleNamespace(id="ring", from_state=State("event.test_ring", "unknown"), to_state=event),
    }
    steps = config["actions"][0]["default"]
    assert render(steps[0]["value_template"], variables, hass)
    for step in steps:
        if "variables" in step:
            for name, value in step["variables"].items():
                variables[name] = render(value, variables, hass)
    data = render(steps[-1]["data"], variables, hass)["data"]
    assert ("image" in data) is fresh
    assert data["tag"] == f"comelit-doorbell-{event.state}"
    assert data["url"] == "/comelit-test/phone"
    assert data["actions"][0]["uri"].startswith("/comelit-test/phone?")
    assert data["actions"][0]["authenticationRequired"]
    assert "comelit_answer=" in data["actions"][0]["uri"]
    assert "comelit_entry=test-entry" in data["actions"][0]["uri"]
    assert data["actions"][1]["action"] == "COMELIT_DISMISS"
    if fresh:
        assert data["image"].startswith("/api/image_proxy/image.test_ring?")
    # A superseding ring aborts this older notification before it is sent.
    hass.states.async_set("event.test_ring", datetime.now(UTC).isoformat())
    assert not render(steps[3]["value_template"], variables, hass)


async def test_dismiss_is_scoped_to_its_notification_and_never_touches_panel(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    config = yaml_util.substitute(yaml_util.load_yaml(str(PATH)), INPUTS)
    branch = config["actions"][0]["choose"][0]
    data = {
        "doorbell_entity": "event.test_ring",
        "notify_service": "notify.mobile_app_test_phone",
        "ring_event": "2026-12-20T15:00:00+00:00",
        "tag": "comelit-doorbell-2026-12-20T15:00:00+00:00",
    }
    variables = {
        **config["variables"],
        "trigger": SimpleNamespace(id="dismiss", event=SimpleNamespace(data={"action_data": data})),
    }
    assert render(branch["conditions"], variables, hass)
    variables["dismissed"] = render(branch["sequence"][0]["variables"]["dismissed"], variables, hass)
    assert render(branch["sequence"][1]["value_template"], variables, hass)
    request = render(branch["sequence"][2], variables, hass)
    assert request == {
        "action": "notify.mobile_app_test_phone",
        "data": {"message": "clear_notification", "data": {"tag": data["tag"]}},
    }
    data["doorbell_entity"] = "event.some_other_intercom"
    assert not render(branch["conditions"], variables, hass)
    data["doorbell_entity"] = "event.test_ring"
    data["notify_service"] = "notify.mobile_app_other_phone"
    assert not render(branch["conditions"], variables, hass)
