"""The one control path, native answer ownership and standard capability surface."""

import asyncio
import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom.config_flow import ComelitLocalOptionsFlow, STEP_USER_DATA_SCHEMA
from custom_components.comelit_intercom.control import ControlResult, ControlStatus
from custom_components.comelit_intercom.exceptions import DoorOpenError
from custom_components.comelit_intercom.models import DeviceConfig, Door
from tests.test_coordinator import _make_coordinator


def coordinator():
    owner = _make_coordinator(with_client=True)
    owner._config = DeviceConfig(apt_address="SB000001", apt_subaddress=1, caller_address="SB100001")
    owner._client.get_channel.return_value = MagicMock(is_open=True)
    return owner


def door(actuator=False):
    return Door(0, 0, "Entrance", "SB100001", 2, is_actuator=actuator, module_index=17 if actuator else None)


@pytest.mark.parametrize("actuator", [False, True])
async def test_all_controls_use_the_matched_shared_transaction(actuator):
    owner = coordinator()
    target = door(actuator)
    result = ControlResult(
        ControlStatus.ACCEPTED, target.apt_address, target.output_index, target.module_index, True, 0
    )
    with patch(
        "custom_components.comelit_intercom.coordinator.execute_control", new=AsyncMock(return_value=result)
    ) as run:
        await owner.async_open_door(target)
    run.assert_awaited_once_with(owner._client, owner._client.get_channel.return_value, "SB0000011", target)
    assert owner.last_control_result is result


async def test_refused_control_reports_evidence_and_never_retries():
    owner = coordinator()
    result = ControlResult(ControlStatus.REFUSED, "SB100001", 2, dispatched=True, cause=8)
    with patch(
        "custom_components.comelit_intercom.coordinator.execute_control", new=AsyncMock(return_value=result)
    ) as run:
        with pytest.raises(DoorOpenError, match="cause 8"):
            await owner.async_open_door(door())
    assert run.await_count == 1
    assert owner.last_control_result is result


async def test_uncertain_delivery_is_not_repeated():
    owner = coordinator()
    result = ControlResult(ControlStatus.UNCERTAIN, "SB100001", 2, dispatched=True)
    with patch(
        "custom_components.comelit_intercom.coordinator.execute_control", new=AsyncMock(return_value=result)
    ) as run:
        with pytest.raises(DoorOpenError, match="uncertain"):
            await owner.async_open_door(door())
    assert run.await_count == 1
    assert owner.last_control_result.status is ControlStatus.UNCERTAIN


async def test_unanswered_native_ring_is_answered_before_one_control_transaction():
    owner = coordinator()
    owner._pending_inbound_ring = "SB100001"
    session = owner._video_session = MagicMock(active=True)
    order = []

    async def answer(wait_audio):
        assert wait_audio is False
        order.append("answer")
        return True

    owner.async_answer_inbound = AsyncMock(side_effect=answer)
    owner._async_shared_control = AsyncMock(side_effect=lambda target: order.append("control"))
    await owner.async_open_door(door())
    assert order == ["answer", "control"]
    owner.config_entry.async_create_background_task.assert_called_once()
    assert owner._video_session is session


async def test_failed_answer_cannot_dispatch_a_door_command():
    owner = coordinator()
    owner._pending_inbound_ring = "SB100001"
    owner.async_answer_inbound = AsyncMock(return_value=False)
    owner._async_shared_control = AsyncMock()
    with pytest.raises(DoorOpenError, match="no door command"):
        await owner.async_open_door(door())
    owner._async_shared_control.assert_not_awaited()


async def test_actuator_does_not_answer_an_unrelated_ring():
    owner = coordinator()
    owner._pending_inbound_ring = "SB100001"
    owner.async_answer_inbound = AsyncMock()
    owner._async_shared_control = AsyncMock()
    await owner.async_open_door(door(True))
    owner.async_answer_inbound.assert_not_awaited()
    owner._async_shared_control.assert_awaited_once()


async def test_relay_override_selects_only_the_requested_output():
    owner = coordinator()
    owner._async_shared_control = AsyncMock()
    target = door()
    await owner.async_open_door(target, relay=8)
    owner._async_shared_control.assert_awaited_once_with(dataclasses.replace(target, output_index=8))


async def test_door_hangup_cannot_end_a_replacement_call():
    owner = coordinator()
    original = MagicMock()
    owner._video_session = MagicMock()
    owner.async_stop_video = AsyncMock()
    with patch("custom_components.comelit_intercom.coordinator.DOOR_ANSWER_HANGUP_DELAY", 0):
        await owner._hangup_after_door_open(original)
    owner.async_stop_video.assert_not_awaited()


async def test_internal_call_end_keeps_doctor_policy_but_explicit_stop_disarms():
    owner = coordinator()
    owner.visitor_access = MagicMock()
    owner.request_video_stop(by_user=False)
    owner.visitor_access.cancel_pending.assert_called_once()
    owner.visitor_access.cancel.assert_not_called()
    owner.request_video_stop()
    owner.visitor_access.cancel.assert_called_once()


async def test_implementation_choices_and_enable_gates_are_not_in_the_options_form():
    entry = MagicMock(options={})
    form = await ComelitLocalOptionsFlow(entry).async_step_init()
    keys = {getattr(key, "schema", key) for key in form["data_schema"].schema}
    retired = {
        "door_strategy",
        "audio_reoffer",
        "frame_acks",
        "native_entrances",
        "enable_assist",
        "allow_auto_open",
        "enable_notifications",
    }
    assert not keys & retired
    assert {"protocol_profile", "record_on_ring", "incoming_call_sensor"} <= keys
    assert "create_dedicated_user" not in {getattr(key, "schema", key) for key in STEP_USER_DATA_SCHEMA.schema}


async def test_owned_native_call_uses_in_call_data_without_competing_transaction():
    owner = coordinator()
    target = door()
    result = ControlResult(ControlStatus.ACCEPTED, target.apt_address, target.output_index, dispatched=True)
    session = owner._video_session = MagicMock(
        active=True,
        _inbound=True,
        entrance_address=target.apt_address,
        async_open_door_in_call=AsyncMock(return_value=result),
    )
    with patch("custom_components.comelit_intercom.coordinator.execute_control", new=AsyncMock()) as outside:
        await owner.async_open_door(target)
    session.async_open_door_in_call.assert_awaited_once_with(target)
    outside.assert_not_awaited()
    assert owner._video_session is session


async def test_manual_call_is_released_before_a_separate_door_transaction():
    owner = coordinator()
    target = door()
    owner._video_session = MagicMock(active=True, _inbound=False, entrance_address=target.apt_address)
    order = []
    owner._async_stop_video_locked = AsyncMock(side_effect=lambda **kwargs: order.append("stop"))
    result = ControlResult(ControlStatus.ACCEPTED, target.apt_address, target.output_index, dispatched=True)

    async def control(*args):
        order.append("control")
        return result

    with patch("custom_components.comelit_intercom.coordinator.execute_control", new=control):
        await owner.async_open_door(target)
    assert order == ["stop", "control"]
    owner._async_stop_video_locked.assert_awaited_once_with(
        restore_listener=True, reason="manual view ended for door control"
    )


async def test_actuator_keeps_its_addressed_transaction_instead_of_using_native_peer_scope():
    owner = coordinator()
    target = door(True)
    session = owner._video_session = MagicMock(active=True, _inbound=True, entrance_address=target.apt_address)
    owner._async_stop_video_locked = AsyncMock()
    result = ControlResult(ControlStatus.ACCEPTED, target.apt_address, target.output_index, target.module_index, True)
    with patch(
        "custom_components.comelit_intercom.coordinator.execute_control", new=AsyncMock(return_value=result)
    ) as run:
        await owner.async_open_door(target)
    session.async_open_door_in_call.assert_not_called()
    run.assert_awaited_once_with(owner._client, owner._client.get_channel.return_value, "SB0000011", target)
    owner._async_stop_video_locked.assert_awaited_once_with(
        restore_listener=True, reason="native view ended for actuator control"
    )
