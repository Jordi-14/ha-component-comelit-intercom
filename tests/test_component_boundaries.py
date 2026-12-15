"""Upgrade identities and the boundaries between passive events and media."""

import io
import gzip
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.camera import ComelitIntercomCamera
from custom_components.comelit_intercom.config_reader import _parse_config
from custom_components.comelit_intercom.control import ControlResult, ControlStatus
from custom_components.comelit_intercom.identity import door_unique_id
from custom_components.comelit_intercom.models import PushEvent
from custom_components.comelit_intercom.device_web import TokenExtractionError, read_users_cfg


def test_realistic_existing_door_and_module_identities_survive_parsing():
    config = _parse_config(
        {
            "vip": {
                "apt-address": "SB000001",
                "user-parameters": {
                    "opendoor-address-book": {"name": "Entrance", "apt-address": "SB100001", "output-index": 1},
                    "actuator-address-book": {
                        "name": "Actuator",
                        "apt-address": "SBIO0255",
                        "output-index": 1,
                        "module-index": 255,
                    },
                },
            }
        }
    )
    ids = {door_unique_id("192.0.2.10", d) for d in config.doors}
    assert ids == {"192.0.2.10_opendoor_SB100001_1", "192.0.2.10_actuator_SBIO0255_1_255"}


def coordinator():
    from tests.test_coordinator import _make_coordinator

    return _make_coordinator(with_client=True)


async def test_shared_control_reuses_transport_and_reports_refusal():
    from custom_components.comelit_intercom.models import Door
    from custom_components.comelit_intercom.exceptions import DoorOpenError

    coord = coordinator()
    coord._client.connected = True
    channel = MagicMock(is_open=True)
    coord._client.get_channel.return_value = channel
    result = ControlResult(ControlStatus.REFUSED, "SB100001", 1, dispatched=True, cause=3)
    with patch("custom_components.comelit_intercom.coordinator.execute_control", AsyncMock(return_value=result)) as run:
        with pytest.raises(DoorOpenError, match="cause 3"):
            await coord._async_shared_control(Door(0, 0, "Door", "SB100001", 1))
    assert coord.last_control_result is result
    assert run.call_args.args[0] is coord._client
    assert run.call_args.args[1] is channel
    coord._client.connect.assert_not_called()


async def test_shared_panel_idle_stills_do_not_start_a_call():
    coord = MagicMock()
    coord.config_entry.unique_id = "existing"
    coord.config_entry.options = {}
    coord.shared_panel_mode = True
    coord.video_session = None
    coord.async_start_video = AsyncMock()
    camera = ComelitIntercomCamera(coord, "entry")
    assert await camera.async_camera_image()
    assert await camera.stream_source() is None
    coord.async_start_video.assert_not_awaited()


def test_passive_rings_do_not_schedule_video():
    coord = coordinator()
    coord.ring_video = False
    events = []
    coord._push_callbacks[events.append] = None
    coord._on_inbound_ring("SB100001", 123)
    assert [event.event_type for event in events] == ["ring"]
    coord.config_entry.async_create_background_task.assert_not_called()


def test_nested_users_config_has_a_decompression_bound(monkeypatch):
    from custom_components.comelit_intercom import device_web

    monkeypatch.setattr(device_web, "MAX_USERS_BYTES", 128)
    content = gzip.compress(b"x" * 1000)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        member = tarfile.TarInfo("etc/comelit/users.cfg")
        member.size = len(content)
        tar.addfile(member, io.BytesIO(content))
    with pytest.raises(TokenExtractionError, match="size limit"):
        read_users_cfg(archive.getvalue())
