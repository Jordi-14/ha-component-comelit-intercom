"""Relay configuration and credential lifetime, without testing crypto primitives."""

import base64
from unittest.mock import MagicMock, patch

import pytest
from webrtc_models import RTCIceServer

from custom_components.comelit_intercom.camera import ComelitIntercomCamera
from custom_components.comelit_intercom.config_flow import ComelitLocalOptionsFlow
from custom_components.comelit_intercom.relay import (
    CONF_TURN_SECRET,
    CONF_TURN_SERVER,
    TURN_CREDENTIAL_TTL,
    turn_ice_server,
    validate_turn_server,
)

URL = "turns:relay.example:5349?transport=tcp"
SECRET = "test-shared-secret-that-stays-on-ha-only"


@pytest.mark.parametrize(
    "url",
    [
        "turn:relay.example?transport=tcp",
        "https://relay.example",
        "turns:relay.example",
        "turns:user:pass@relay.example?transport=tcp",
        "turns:relay.example:bad?transport=tcp",
        "turns:relay.example/path?transport=tcp",
        "turns:relay.example?transport=udp",
    ],
)
def test_relay_requires_tls_without_embedded_credentials(url):
    with pytest.raises(ValueError):
        validate_turn_server(url)


def test_temporary_credential_has_bounded_lifetime_and_never_exposes_shared_secret():
    with patch("custom_components.comelit_intercom.relay.time.time", return_value=1000):
        server = turn_ice_server({CONF_TURN_SERVER: URL, CONF_TURN_SECRET: SECRET}, "entry-one")
    assert server.urls == [URL]
    assert server.username == f"{1000 + TURN_CREDENTIAL_TTL}:entry-one"
    assert len(base64.b64decode(server.credential)) == 20
    assert SECRET not in str(server.to_dict())
    assert turn_ice_server({}, "entry-one") is None


def test_camera_uses_its_own_namespace_and_fresh_temporary_relay_credentials():
    coordinator = MagicMock()
    coordinator.config_entry.options = {CONF_TURN_SERVER: URL, CONF_TURN_SECRET: SECRET}
    camera = ComelitIntercomCamera(coordinator, "entry-one")
    with patch("custom_components.comelit_intercom.relay.time.time", return_value=1000):
        first = camera._async_get_webrtc_client_configuration()
    with patch("custom_components.comelit_intercom.relay.time.time", return_value=1060):
        second = camera._async_get_webrtc_client_configuration()
    assert first.configuration.ice_servers[0].username != second.configuration.ice_servers[0].username
    assert SECRET not in str(first.to_frontend_dict())


def test_entry_relay_preserves_has_standard_global_ice_configuration():
    coordinator = MagicMock()
    coordinator.config_entry.options = {CONF_TURN_SERVER: URL, CONF_TURN_SECRET: SECRET}
    camera = ComelitIntercomCamera(coordinator, "entry-one")
    camera.hass = MagicMock()
    stun = RTCIceServer(urls=["stun:stun.example:3478"])
    with patch("homeassistant.components.camera.entity.async_get_ice_servers", return_value=[stun]):
        result = camera.async_get_webrtc_client_configuration()
    assert result.configuration.ice_servers[0].urls == [URL]
    assert result.configuration.ice_servers[-1] is stun
    assert SECRET not in str(result.to_frontend_dict())


async def test_relay_secret_is_saved_without_being_echoed_as_a_form_default():
    entry = MagicMock(options={CONF_TURN_SERVER: URL, CONF_TURN_SECRET: SECRET, "ring_video": True})
    flow = ComelitLocalOptionsFlow(entry)
    form = await flow.async_step_init()
    secret_key = next(k for k in form["data_schema"].schema if k.schema == CONF_TURN_SECRET)
    assert secret_key.default() == ""
    result = await flow.async_step_init({"microphone_gain": "1", CONF_TURN_SECRET: ""})
    assert result["data"][CONF_TURN_SECRET] == SECRET
    assert result["data"]["ring_video"] is True
    result = await flow.async_step_init({CONF_TURN_SERVER: ""})
    assert CONF_TURN_SECRET not in result["data"]
    assert CONF_TURN_SERVER not in result["data"]


async def test_options_refuse_a_relay_without_a_private_secret():
    result = await ComelitLocalOptionsFlow(MagicMock(options={})).async_step_init({CONF_TURN_SERVER: URL})
    assert result["type"] == "form"
    assert result["errors"]["base"] == "invalid_turn"
