"""Config flow for Comelit Local integration."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_TOKEN
from homeassistant.helpers import selector

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .auth import authenticate
from .client import IconaBridgeClient
from .config_reader import get_device_config
from .const import (
    CONF_APT_SUBADDRESS,
    CONF_CAMERA_LABEL_1,
    CONF_CAMERA_LABEL_2,
    CONF_CREATE_USER,
    CONF_ENABLE_NOTIFICATIONS,
    CONF_HTTP_PORT,
    CONF_MICROPHONE_GAIN,
    CONF_VIDEO_QUALITY,
    DEFAULT_CAMERA_LABEL_1,
    DEFAULT_CAMERA_LABEL_2,
    DEFAULT_HTTP_PORT,
    DEFAULT_MICROPHONE_GAIN,
    DEFAULT_PORT,
    DEFAULT_VIDEO_QUALITY,
    DOMAIN,
    MICROPHONE_GAIN_PROFILES,
    VIDEO_QUALITY_PROFILES,
)
from .exceptions import (
    AuthenticationError,
)
from .exceptions import (
    ConnectionComelitError as ComelitConnectionError,
)
from .provisioning import provision_user
from .token import extract_token

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("name", default=""): str,
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Optional(CONF_HTTP_PORT, default=DEFAULT_HTTP_PORT): int,
        vol.Optional(CONF_TOKEN, default=""): str,
        vol.Optional(CONF_PASSWORD, default="comelit"): str,
        vol.Optional(CONF_CREATE_USER, default=False): bool,
    }
)


class ComelitLocalConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Comelit Local."""

    VERSION = 2
    MINOR_VERSION = 2

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow handler."""
        return ComelitLocalOptionsFlow(config_entry)

    def _existing_device(self, host: str) -> bool:
        return any(
            entry.data.get(CONF_HOST) == host or entry.data.get("device_id") == self._validated_device_id
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            name = user_input.get("name", "").strip()
            host = user_input[CONF_HOST]
            port = user_input.get(CONF_PORT, DEFAULT_PORT)
            http_port = user_input.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT)
            token = user_input.get(CONF_TOKEN, "").strip()
            password = user_input.get(CONF_PASSWORD, "comelit")
            title = name if name else f"Comelit {host}"

            # Create a dedicated device user, or reuse an existing token.
            # Provisioning gives Home Assistant its own ViP identity so it
            # does not share one with a phone (two listeners on one identity
            # kick each other off the device).
            if not token and user_input.get(CONF_CREATE_USER):
                try:
                    token = await provision_user(
                        host,
                        password,
                        http_port,
                        port,
                        self.hass,
                        name=title,
                    )
                except Exception as err:
                    _LOGGER.exception(
                        "User provisioning failed: %s", err
                    )  # nosemgrep: python-logger-credential-disclosure
                    errors["base"] = "provisioning_failed"
            elif not token:
                try:
                    token = await extract_token(host, password, http_port, self.hass)
                except Exception as err:
                    _LOGGER.exception(
                        "Token extraction failed: %s", err
                    )  # nosemgrep: python-logger-credential-disclosure
                    errors["base"] = "token_extraction_failed"

            if not errors:
                client = IconaBridgeClient(host, port)
                try:
                    await asyncio.wait_for(client.connect(), timeout=10)
                    await asyncio.wait_for(authenticate(client, token), timeout=10)
                    config = await asyncio.wait_for(get_device_config(client), timeout=10)
                    self._validated_device_id = config.apt_address or host
                except AuthenticationError:
                    _LOGGER.warning("Authentication failed for %s", host)
                    errors["base"] = "invalid_auth"
                except (TimeoutError, ComelitConnectionError, OSError) as err:
                    _LOGGER.warning("Connection failed for %s: %s", host, err)
                    errors["base"] = "cannot_connect"
                finally:
                    await client.disconnect()

            if not errors:
                if self._existing_device(host):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(self._validated_device_id)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_TOKEN: token,
                        CONF_HTTP_PORT: http_port,
                        "device_id": self._validated_device_id,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> config_entries.ConfigFlowResult:
        """Handle DHCP discovery of a Comelit device."""
        host = discovery_info.ip
        mac = discovery_info.macaddress
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})
        self.context["title_placeholders"] = {"host": host}
        self._discovered_host = host
        return await self.async_step_dhcp_confirm()

    async def async_step_dhcp_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm DHCP-discovered device and collect credentials."""
        errors: dict[str, str] = {}
        host = self._discovered_host
        port = DEFAULT_PORT
        http_port = DEFAULT_HTTP_PORT

        if user_input is not None:
            token = user_input.get(CONF_TOKEN, "").strip()
            password = user_input.get(CONF_PASSWORD, "comelit")

            if not token:
                try:
                    token = await extract_token(host, password, http_port, self.hass)
                except Exception as err:
                    _LOGGER.exception(
                        "Token extraction failed: %s", err
                    )  # nosemgrep: python-logger-credential-disclosure
                    errors["base"] = "token_extraction_failed"

            if not errors:
                client = IconaBridgeClient(host, port)
                try:
                    await asyncio.wait_for(client.connect(), timeout=10)
                    await asyncio.wait_for(authenticate(client, token), timeout=10)
                    config = await asyncio.wait_for(get_device_config(client), timeout=10)
                    self._validated_device_id = config.apt_address or host
                except AuthenticationError:
                    _LOGGER.warning("Authentication failed for discovered device %s", host)
                    errors["base"] = "invalid_auth"
                except (TimeoutError, ComelitConnectionError, OSError) as err:
                    _LOGGER.warning("Connection failed for discovered device %s: %s", host, err)
                    errors["base"] = "cannot_connect"
                finally:
                    await client.disconnect()

            if not errors:
                if self._existing_device(host):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(self._validated_device_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Comelit {host}",
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_TOKEN: token,
                        CONF_HTTP_PORT: http_port,
                        "device_id": self._validated_device_id,
                    },
                )

        return self.async_show_form(
            step_id="dhcp_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_TOKEN, default=""): str,
                    vol.Optional(CONF_PASSWORD, default="comelit"): str,
                }
            ),
            description_placeholders={"host": host},
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> config_entries.ConfigFlowResult:
        """Initiate reauthentication when the stored token becomes invalid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle reauthentication — re-enter token or password."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        host = reauth_entry.data[CONF_HOST]
        port = reauth_entry.data.get(CONF_PORT, DEFAULT_PORT)
        http_port = reauth_entry.data.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT)

        if user_input is not None:
            token = user_input.get(CONF_TOKEN, "").strip()
            password = user_input.get(CONF_PASSWORD, "comelit")

            if not token:
                try:
                    token = await extract_token(host, password, http_port, self.hass)
                except Exception as err:
                    _LOGGER.exception(
                        "Token extraction failed during reauth: %s", err
                    )  # nosemgrep: python-logger-credential-disclosure
                    errors["base"] = "token_extraction_failed"

            if not errors:
                client = IconaBridgeClient(host, port)
                try:
                    await asyncio.wait_for(client.connect(), timeout=10)
                    await asyncio.wait_for(authenticate(client, token), timeout=10)
                    config = await asyncio.wait_for(get_device_config(client), timeout=10)
                    self._validated_device_id = config.apt_address or host
                except AuthenticationError:
                    _LOGGER.warning("Reauth failed for %s", host)
                    errors["base"] = "invalid_auth"
                except (TimeoutError, ComelitConnectionError, OSError) as err:
                    _LOGGER.warning("Connection failed during reauth for %s: %s", host, err)
                    errors["base"] = "cannot_connect"
                finally:
                    await client.disconnect()

            if not errors:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={CONF_TOKEN: token},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_TOKEN, default=""): str,
                    vol.Optional(CONF_PASSWORD, default="comelit"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle reconfiguration — change host/port/token without delete+re-add."""
        errors: dict[str, str] = {}
        reconfigure_entry = self._get_reconfigure_entry()
        current = reconfigure_entry.data

        if user_input is not None:
            host = user_input[CONF_HOST]
            port = user_input.get(CONF_PORT, DEFAULT_PORT)
            http_port = user_input.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT)
            token = user_input.get(CONF_TOKEN, "").strip()
            password = user_input.get(CONF_PASSWORD, "comelit")

            if not token:
                try:
                    token = await extract_token(host, password, http_port, self.hass)
                except Exception as err:
                    _LOGGER.exception(
                        "Token extraction failed during reconfigure: %s", err
                    )  # nosemgrep: python-logger-credential-disclosure
                    errors["base"] = "token_extraction_failed"

            if not errors:
                client = IconaBridgeClient(host, port)
                try:
                    await asyncio.wait_for(client.connect(), timeout=10)
                    await asyncio.wait_for(authenticate(client, token), timeout=10)
                    config = await asyncio.wait_for(get_device_config(client), timeout=10)
                    self._validated_device_id = config.apt_address or host
                except AuthenticationError:
                    _LOGGER.warning("Authentication failed during reconfigure for %s", host)
                    errors["base"] = "invalid_auth"
                except (TimeoutError, ComelitConnectionError, OSError) as err:
                    _LOGGER.warning("Connection failed during reconfigure for %s: %s", host, err)
                    errors["base"] = "cannot_connect"
                finally:
                    await client.disconnect()

            if not errors:
                stored = current.get("device_id")
                if stored and stored != self._validated_device_id:
                    return self.async_abort(reason="another_device")
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data_updates={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_TOKEN: token,
                        CONF_HTTP_PORT: http_port,
                        "device_id": self._validated_device_id,
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=current.get(CONF_HOST, "")): str,
                    vol.Optional(CONF_PORT, default=current.get(CONF_PORT, DEFAULT_PORT)): int,
                    vol.Optional(CONF_HTTP_PORT, default=current.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT)): int,
                    vol.Optional(CONF_TOKEN, default=""): str,
                    vol.Optional(CONF_PASSWORD, default="comelit"): str,
                }
            ),
            errors=errors,
        )


class ComelitLocalOptionsFlow(config_entries.OptionsFlowWithReload):
    """Handle options for Comelit Local (e.g. enable/disable notifications).

    OptionsFlowWithReload reloads the entry itself when options change; an
    explicit update listener is the deprecated way to do that and HA refuses
    to allow both.
    """

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Show the options form."""
        if user_input is not None:
            options = {**self._config_entry.options, **user_input}
            if not user_input.get("incoming_call_sensor"):
                options.pop("incoming_call_sensor", None)
            return self.async_create_entry(title="", data=options)

        current = self._config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True)
        label_1 = self._config_entry.options.get(CONF_CAMERA_LABEL_1) or DEFAULT_CAMERA_LABEL_1
        label_2 = self._config_entry.options.get(CONF_CAMERA_LABEL_2) or DEFAULT_CAMERA_LABEL_2
        subaddress = self._config_entry.options.get(CONF_APT_SUBADDRESS) or ""
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ENABLE_NOTIFICATIONS, default=current): bool,
                    vol.Optional(
                        "incoming_call_sensor",
                        **(
                            {"default": self._config_entry.options["incoming_call_sensor"]}
                            if self._config_entry.options.get("incoming_call_sensor")
                            else {}
                        ),
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="binary_sensor")),
                    vol.Required(
                        CONF_VIDEO_QUALITY,
                        default=self._config_entry.options.get(CONF_VIDEO_QUALITY, DEFAULT_VIDEO_QUALITY),
                    ): vol.In(VIDEO_QUALITY_PROFILES),
                    vol.Required(
                        CONF_MICROPHONE_GAIN,
                        default=self._config_entry.options.get(CONF_MICROPHONE_GAIN, DEFAULT_MICROPHONE_GAIN),
                    ): vol.In(MICROPHONE_GAIN_PROFILES),
                    vol.Optional(CONF_CAMERA_LABEL_1, default=label_1): str,
                    vol.Optional(CONF_CAMERA_LABEL_2, default=label_2): str,
                    vol.Optional(CONF_APT_SUBADDRESS, default=str(subaddress)): str,
                    vol.Required(
                        "door_strategy", default=self._config_entry.options.get("door_strategy", "auto")
                    ): vol.In(["auto", "legacy", "standalone", "transaction"]),
                    vol.Required(
                        "protocol_profile", default=self._config_entry.options.get("protocol_profile", "6741w")
                    ): vol.In(["6741w", "6701w"]),
                    vol.Required("audio_reoffer", default=self._config_entry.options.get("audio_reoffer", True)): bool,
                    vol.Required(
                        "native_entrances", default=self._config_entry.options.get("native_entrances", False)
                    ): bool,
                    vol.Required(
                        "record_on_ring", default=self._config_entry.options.get("record_on_ring", False)
                    ): bool,
                    vol.Required("record_audio", default=self._config_entry.options.get("record_audio", False)): bool,
                    vol.Required(
                        "ring_clip_duration", default=self._config_entry.options.get("ring_clip_duration", 15)
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
                    vol.Required("enable_assist", default=self._config_entry.options.get("enable_assist", False)): bool,
                    vol.Required(
                        "allow_auto_open", default=self._config_entry.options.get("allow_auto_open", False)
                    ): bool,
                    vol.Required("ring_video", default=self._config_entry.options.get("ring_video", False)): bool,
                    vol.Required(
                        "shared_panel_mode", default=self._config_entry.options.get("shared_panel_mode", False)
                    ): bool,
                    vol.Required(
                        "multi_entrance", default=self._config_entry.options.get("multi_entrance", False)
                    ): bool,
                }
            ),
        )
