"""Deterministic identities for configured hardware controls."""

from .models import Door


def door_unique_id(entry_unique_id: str, door: Door) -> str:
    kind = "actuator" if door.is_actuator else "opendoor"
    module = f"_{255 if door.module_index is None else door.module_index}" if door.is_actuator else ""
    return f"{entry_unique_id}_{kind}_{door.apt_address}_{door.output_index}{module}"
