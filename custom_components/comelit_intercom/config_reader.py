"""Configuration retrieval and parsing via the UCFG channel."""

from __future__ import annotations

import logging
from typing import Any

from .channels import ChannelType, ViperMessageId
from .client import IconaBridgeClient
from .control_discovery import CONTROL_TYPE_ACTUATOR, extract_controls_from_vip
from .exceptions import ProtocolError
from .models import Camera, DeviceConfig, Door, NativeEntrance

_LOGGER = logging.getLogger(__name__)


async def get_device_config(client: IconaBridgeClient) -> DeviceConfig:
    """Fetch and parse device configuration from the UCFG channel."""
    channel = await client.open_channel("UCFG", ChannelType.UCFG)

    msg = {
        "message": "get-configuration",
        "addressbooks": "all",
        "message-type": "request",
        "message-id": int(ViperMessageId.UCFG),
    }

    _LOGGER.debug("UCFG get-configuration request: %s", msg)
    response = await client.send_json(channel, msg)
    code = response.get("response-code", 0)
    if code != 200:
        raise ProtocolError(f"Config request returned code {code}")

    try:
        config = _parse_config(response)
        config.apt_subaddress = int(config.apt_subaddress)
        source = f"{config.apt_address}{config.apt_subaddress}"
        if (
            not isinstance(config.apt_address, str)
            or not config.apt_address
            or config.apt_subaddress < 0
            or len(source.encode("ascii")) > 10
        ):
            raise ValueError("Invalid apartment address")
    except (ValueError, TypeError, AttributeError) as err:
        raise ProtocolError("Device returned an invalid ViP configuration") from err
    return config


def _parse_config(data: dict[str, Any]) -> DeviceConfig:
    """Parse the raw config JSON into a DeviceConfig."""
    config = DeviceConfig(raw=data)

    vip = data.get("vip", {})
    config.apt_address = vip.get("apt-address", "")
    config.apt_subaddress = vip.get("apt-subaddress", 0)

    user_params = vip.get("user-parameters", {})

    # Parse caller address from entrance-address-book (indoor/app unit address)
    entrance_book = user_params.get("entrance-address-book", [])
    if isinstance(entrance_book, dict):
        entrance_book = [entrance_book]
    elif not isinstance(entrance_book, list):
        entrance_book = []
    seen: set[str] = set()
    for item in entrance_book:
        if not isinstance(item, dict):
            continue
        address = item.get("apt-address")
        if (
            isinstance(address, str)
            and address
            and len(address) <= 10
            and address.isascii()
            and "\x00" not in address
            and address not in seen
        ):
            config.entrances.append(NativeEntrance(address, str(item.get("name") or f"Entrance {len(seen) + 1}")))
            seen.add(address)
    if entrance_book:
        config.caller_address = config.entrances[0].address if config.entrances else ""
        _LOGGER.debug("Caller address from entrance-address-book: %s", config.caller_address)

    for index, item in enumerate(extract_controls_from_vip(vip)):
        config.doors.append(
            Door(
                id=int(item.get("id", index)),
                index=index,
                name=str(item.get("name", "")),
                apt_address=str(item.get("apt-address", "")),
                output_index=int(item.get("output-index", 0)),
                secure_mode=bool(item.get("secure-mode", False)),
                is_actuator=item.get("control-type") == CONTROL_TYPE_ACTUATOR,
                module_index=item.get("module-index"),
            )
        )

    # Parse cameras from rtsp-camera-address-book
    camera_book = user_params.get("rtsp-camera-address-book", [])
    if isinstance(camera_book, dict):
        camera_book = [camera_book]
    for item in camera_book:
        config.cameras.append(
            Camera(
                id=item.get("id", 0),
                name=item.get("name", ""),
                rtsp_url=item.get("rtsp-url", ""),
                rtsp_user=item.get("rtsp-user", ""),
                rtsp_password=item.get("rtsp-password", ""),
            )
        )

    _LOGGER.info("Parsed config: %d doors, %d cameras", len(config.doors), len(config.cameras))
    return config
