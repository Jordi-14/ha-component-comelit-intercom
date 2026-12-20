"""Comelit Local integration for Home Assistant."""

from __future__ import annotations

import contextlib
import logging
import time
from functools import partial
from pathlib import Path
from typing import Any

import homeassistant.helpers.config_validation as cv
import probatio as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)

from .const import DEFAULT_PORT, DOMAIN, INTEGRATION_VERSION
from .coordinator import ComelitLocalConfigEntry, ComelitLocalCoordinator
from .exceptions import (
    AuthenticationError,
)
from .exceptions import (
    ConnectionComelitError as ComelitConnectionError,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.ASSIST_SATELLITE,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


OPEN_ENTRANCE_SCHEMA = vol.Schema(
    {
        vol.Required("label"): cv.string,
        vol.Optional("stop_after", default=False): cv.boolean,
        vol.Optional("relay"): cv.positive_int,
        vol.Optional("verify", default=True): cv.boolean,
        vol.Optional("config_entry_id"): cv.string,
    }
)


CALIBRATE_CAMERA_SCHEMA = vol.Schema(
    {
        vol.Required("label"): cv.string,
        vol.Optional("config_entry_id"): cv.string,
    }
)


PROBE_SELECTOR_SCHEMA = vol.Schema(
    {
        vol.Optional("cycles", default=3): vol.All(vol.Coerce(int), vol.Range(min=1, max=6)),
        vol.Optional("config_entry_id"): cv.string,
    }
)


def _service_target_entries(hass: HomeAssistant, entry_id: str | None) -> list[ComelitLocalConfigEntry]:
    """Return the loaded Comelit entries a service call should target."""
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            raise HomeAssistantError(f"Unknown or unloaded Comelit entry: {entry_id}")
        return [entry]
    targets = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None) is not None]
    if len(targets) > 1:
        raise HomeAssistantError("Several Comelit entries are loaded — pass config_entry_id")
    if not targets:
        raise HomeAssistantError("No loaded Comelit entries found")
    return targets


async def _async_handle_open_entrance(hass: HomeAssistant, call: ServiceCall) -> None:
    """Route comelit_intercom.open_entrance to the coordinator (v2 chips / automations)."""
    entry = _service_target_entries(hass, call.data.get("config_entry_id"))[0]
    try:
        await entry.runtime_data.async_open_entrance(
            call.data["label"],
            stop_after=call.data["stop_after"],
            relay=call.data.get("relay"),
            verify=call.data["verify"],
        )
    except RuntimeError as err:
        raise HomeAssistantError(str(err)) from err


async def _async_handle_calibrate_camera(hass: HomeAssistant, call: ServiceCall) -> None:
    """Store the live view as the reference for an entrance camera slot."""
    entry = _service_target_entries(hass, call.data.get("config_entry_id"))[0]
    try:
        await entry.runtime_data.async_calibrate_camera(call.data["label"])
    except RuntimeError as err:
        raise HomeAssistantError(str(err)) from err


async def _async_handle_probe_selector(hass: HomeAssistant, call: ServiceCall) -> None:
    """Measure whether one call from rest advances the selector relay."""
    entry = _service_target_entries(hass, call.data.get("config_entry_id"))[0]
    try:
        results = await entry.runtime_data.async_probe_selector(call.data["cycles"])
    except RuntimeError as err:
        raise HomeAssistantError(str(err)) from err
    _LOGGER.info("Selector probe finished: %s", results)


CLIP_SCHEMA = vol.Schema(
    {
        vol.Optional("duration", default=15): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
        vol.Optional("audio", default=False): cv.boolean,
        vol.Optional("config_entry_id"): cv.string,
    }
)


async def _async_handle_record_clip(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entry = _service_target_entries(hass, call.data.get("config_entry_id"))[0]
    clip = await entry.runtime_data.clip_recorder.record(call.data["duration"], call.data["audio"])
    return {
        "media_content_id": clip,
        "duration": entry.runtime_data.clip_recorder.last_duration,
        "audio_included": entry.runtime_data.clip_recorder.last_audio_included,
    }


VISITOR_ACCESS_SCHEMA = vol.Schema(
    {
        vol.Required("mode"): vol.In(["off", "next_visitor", "doctor"]),
        vol.Optional("door_id"): vol.Coerce(int),
        vol.Optional("entrance_address"): cv.string,
        vol.Optional("minutes", default=5): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
        vol.Optional("config_entry_id"): cv.string,
    }
)


async def _async_handle_visitor_access(hass: HomeAssistant, call: ServiceCall) -> None:
    entry = _service_target_entries(hass, call.data.get("config_entry_id"))[0]
    entry.runtime_data.visitor_access.arm(
        call.data["mode"], call.data.get("door_id"), call.data["minutes"], call.data.get("entrance_address")
    )


SESSION_SCHEMA = vol.Schema({vol.Optional("config_entry_id"): cv.string})


async def _async_handle_session_status(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Read transport health without requesting media or touching the panel."""
    coordinator = _service_target_entries(hass, call.data.get("config_entry_id"))[0].runtime_data
    session = coordinator.video_session
    receiver = session.rtp_receiver if session else None
    now = time.monotonic()

    def age(timestamp: float | None) -> float | None:
        return round(max(0, now - timestamp), 1) if timestamp is not None else None

    return {
        "connected": bool(coordinator._client and coordinator._client.connected),
        "session_active": bool(session and session.active),
        "answered": coordinator._inbound_answered,
        "ring_pending": coordinator.inbound_ring_pending,
        "ring_age": age(coordinator._last_ring_mono),
        "ring_id": (
            f"{coordinator._pending_inbound_ring}:{coordinator._pending_ring_ts}:{coordinator._last_ring_mono}"
            if coordinator.inbound_ring_pending
            else None
        ),
        "listener_active": bool(coordinator._vip_listener and coordinator._vip_listener.is_running),
        "video_age": age(receiver.last_video_packet_at) if receiver else None,
        "audio_age": age(receiver.last_audio_packet_at) if receiver else None,
        "video_packets": receiver.video_packet_count if receiver else 0,
        "audio_packets": receiver._audio_packet_count if receiver else 0,
        "microphone_frames": receiver.audio_tx_real_count if receiver else 0,
        "renewals": session.renewal_count if session else 0,
    }


async def _async_handle_reset_connection(hass: HomeAssistant, call: ServiceCall) -> None:
    """Deliberately stop media and rebuild HA's registration without opening a door."""
    coordinator = _service_target_entries(hass, call.data.get("config_entry_id"))[0].runtime_data
    connection = websocket_api.current_connection.get()
    if connection is not None and not connection.user.is_admin:
        coordinator.conversation.require_owner(connection)
    coordinator.conversation.clear()
    coordinator.request_video_stop()
    async with coordinator._video_start_lock:
        await coordinator._async_stop_video_locked(reason="connection reset")
        coordinator._consumer_failures.clear()
        coordinator._media_recovery_attempts.clear()
        await coordinator._reconnect()
        await coordinator._notify_video_state_change()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "comelit_intercom/conversation",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("client_id"): vol.All(cv.string, vol.Length(min=8, max=128)),
        vol.Required("action"): vol.In(["status", "answer", "end"]),
        vol.Optional("ring_id"): vol.Any(None, cv.string),
        vol.Optional("native_microphone", default=False): cv.boolean,
    }
)
@websocket_api.async_response
async def websocket_conversation(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Use authenticated user/device context, never a caller-supplied user id."""
    from homeassistant.components.camera import get_camera_from_entity_id

    from .camera import ComelitIntercomCamera

    camera = get_camera_from_entity_id(hass, msg["entity_id"])
    if not isinstance(camera, ComelitIntercomCamera):
        raise HomeAssistantError("Select a Comelit camera")
    policy = POLICY_READ if msg["action"] == "status" else POLICY_CONTROL
    if not connection.user.permissions.check_entity(msg["entity_id"], policy):
        raise HomeAssistantError("You do not have permission to control this intercom")
    coordinator = camera.coordinator
    ownership = coordinator.conversation
    if msg["action"] == "answer":
        await ownership.answer(connection, msg["client_id"], msg.get("ring_id"), msg["native_microphone"])
    elif msg["action"] == "end":
        await ownership.end(connection, msg["client_id"])
    call = ServiceCall(hass, DOMAIN, "session_status", {"config_entry_id": coordinator.config_entry.entry_id})
    result = await _async_handle_session_status(hass, call)
    connection.send_result(msg["id"], {**(result or {}), **ownership.status(connection, msg["client_id"])})


PHONE_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("action"): vol.In(["ring", "dismiss"]),
        vol.Required("notify_service"): vol.All(cv.string, vol.Match(r"^notify\.mobile_app_[a-z0-9_]+$")),
        vol.Required("ring_event"): cv.string,
        vol.Optional("doorbell_entity"): cv.entity_id,
        vol.Optional("image_entity"): cv.entity_id,
        vol.Optional("dashboard_url", default="/comelit-test/phone"): cv.string,
        vol.Optional("notification_style", default="normal"): vol.In(["normal", "prominent"]),
    }
)


async def _async_handle_phone_notification(hass: HomeAssistant, call: ServiceCall) -> None:
    coordinator = _service_target_entries(hass, call.data["config_entry_id"])[0].runtime_data
    if call.data["action"] == "ring" and not {"doorbell_entity", "image_entity"} <= call.data.keys():
        raise HomeAssistantError("Choose the doorbell event and ring image entities")
    await coordinator.phone_notifications.notify(dict(call.data))


_CARD_URL = "/comelit_intercom/comelit-intercom-card.js"
_CARD_PATH = str(Path(__file__).parent / "www" / "comelit-intercom-card.js")

_DOORBELL_CARD_URL = "/comelit_intercom/comelit-doorbell-card.js"
_DOORBELL_CARD_PATH = str(Path(__file__).parent / "www" / "comelit-doorbell-card.js")


async def _register_static_path(hass: HomeAssistant, url: str, path: str) -> None:
    """Register a static file path."""
    from homeassistant.components.http import StaticPathConfig

    await hass.http.async_register_static_paths([StaticPathConfig(url, path, cache_headers=True)])


async def _init_resource(hass: HomeAssistant, url: str, version: str) -> None:
    """Add the card JS to Lovelace resources (GUI mode) or extra JS (YAML mode)."""
    from homeassistant.components.frontend import add_extra_js_url
    from homeassistant.components.lovelace.const import LOVELACE_DATA
    from homeassistant.components.lovelace.resources import (
        ResourceStorageCollection,
        ResourceYAMLCollection,
    )

    # LOVELACE_DATA is Lovelace's declared HassKey; the old string lookup with
    # an attribute/dict fallback predates it.  In YAML mode the collection is
    # read-only (ResourceYAMLCollection), which is why every mutation below is
    # guarded by an isinstance check and falls back to add_extra_js_url.
    resources: ResourceStorageCollection | ResourceYAMLCollection = hass.data[LOVELACE_DATA].resources
    await resources.async_get_info()

    url_versioned = f"{url}?v={version}"

    for item in resources.async_items():
        if not item.get("url", "").startswith(url):
            continue
        if item["url"].endswith(version):
            return  # already up to date
        if isinstance(resources, ResourceStorageCollection):
            await resources.async_update_item(item["id"], {"res_type": "module", "url": url_versioned})
        else:
            item["url"] = url_versioned
        _LOGGER.debug("Updated Lovelace resource to %s", url_versioned)
        return

    if isinstance(resources, ResourceStorageCollection):
        await resources.async_create_item({"res_type": "module", "url": url_versioned})
        _LOGGER.debug("Added Lovelace resource: %s", url_versioned)
    else:
        add_extra_js_url(hass, url_versioned)
        _LOGGER.debug("Added extra JS module: %s", url_versioned)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the Lovelace card static files and add them to resources."""
    websocket_api.async_register_command(hass, websocket_conversation)
    hass.services.async_register(
        DOMAIN, "phone_notification", partial(_async_handle_phone_notification, hass), schema=PHONE_SCHEMA
    )
    version = INTEGRATION_VERSION
    for url, path in (
        (_CARD_URL, _CARD_PATH),
        (_DOORBELL_CARD_URL, _DOORBELL_CARD_PATH),
    ):
        await _register_static_path(hass, url, path)
        await _init_resource(hass, url, str(version))
        _LOGGER.info("Comelit card registered at %s", url)
    hass.services.async_register(
        DOMAIN,
        "open_entrance",
        partial(_async_handle_open_entrance, hass),
        schema=OPEN_ENTRANCE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "calibrate_camera",
        partial(_async_handle_calibrate_camera, hass),
        schema=CALIBRATE_CAMERA_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "probe_selector",
        partial(_async_handle_probe_selector, hass),
        schema=PROBE_SELECTOR_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "record_clip",
        partial(_async_handle_record_clip, hass),
        schema=CLIP_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "set_visitor_access", partial(_async_handle_visitor_access, hass), schema=VISITOR_ACCESS_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        "session_status",
        partial(_async_handle_session_status, hass),
        schema=SESSION_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "reset_connection",
        partial(_async_handle_reset_connection, hass),
        schema=SESSION_SCHEMA,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ComelitLocalConfigEntry) -> bool:
    """Set up Comelit Local from a config entry."""
    coordinator = ComelitLocalCoordinator(
        hass,
        entry,
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        token=entry.data[CONF_TOKEN],
    )

    try:
        await coordinator.async_setup()
    except AuthenticationError as err:
        with contextlib.suppress(Exception):
            await coordinator.async_shutdown()
        raise ConfigEntryAuthFailed(f"Authentication failed for Comelit device: {err}") from err
    except (TimeoutError, ComelitConnectionError, OSError) as err:
        with contextlib.suppress(Exception):
            await coordinator.async_shutdown()
        raise ConfigEntryNotReady(f"Failed to connect to Comelit device: {err}") from err
    except Exception as err:
        with contextlib.suppress(Exception):
            await coordinator.async_shutdown()
        raise ConfigEntryNotReady(f"Unexpected error setting up Comelit device: {err}") from err

    entry.runtime_data = coordinator
    coordinator.incoming_recovery.start()

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await coordinator.async_shutdown()
        raise

    # No update listener here: the options flow subclasses
    # OptionsFlowWithReload, which schedules the reload itself.  Registering
    # both is rejected by Home Assistant.

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ComelitLocalConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ComelitLocalConfigEntry) -> None:
    """Clean up when a config entry is fully removed.

    The device-side push registration (DEVICE_TOKEN) has no unregistration
    protocol, so device-side cleanup is not possible. This hook exists to
    satisfy HA's resource-lifecycle expectations and to allow future cleanup
    if the protocol is extended.
    """
    _LOGGER.info("Comelit Intercom entry removed: %s (%s)", entry.title, entry.entry_id)
