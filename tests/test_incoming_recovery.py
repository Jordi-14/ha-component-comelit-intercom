"""A separate ring sensor is a hint, never a synthetic call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio
import pytest
from custom_components.comelit_intercom.incoming_recovery import IncomingRecovery


def owner():
    return SimpleNamespace(
        config_entry=MagicMock(options={}),
        hass=MagicMock(),
        _video_start_lock=asyncio.Lock(),
        _video_stop_generation=0,
        video_session=None,
        inbound_ring_pending=False,
        _last_ring_mono=None,
        async_refresh_idle_registration=AsyncMock(return_value="reregistered"),
    )


@pytest.mark.asyncio
async def test_missing_native_call_refreshes_only_idle_registration():
    o = owner()
    recovery = IncomingRecovery(o)
    recovery.hint_at = 100
    with (
        patch("custom_components.comelit_intercom.incoming_recovery.time.monotonic", return_value=101),
        patch("custom_components.comelit_intercom.incoming_recovery.asyncio.sleep", new=AsyncMock()),
    ):
        await recovery.recover(100, 0)
    o.async_refresh_idle_registration.assert_awaited_once()
    assert recovery.last_action == "reregistered"


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["media", "native", "stop", "expired", "disabled"])
async def test_recovery_never_competes_with_media_or_a_native_call(condition):
    o = owner()
    r = IncomingRecovery(o)
    r.hint_at = 100
    if condition == "media":
        o.video_session = object()
    if condition == "native":
        o.inbound_ring_pending = True
    if condition == "stop":
        o._video_stop_generation = 1
    if condition == "disabled":
        o.config_entry.options = {"enable_notifications": False}
    now = 146 if condition == "expired" else 101
    with (
        patch("custom_components.comelit_intercom.incoming_recovery.time.monotonic", return_value=now),
        patch("custom_components.comelit_intercom.incoming_recovery.asyncio.sleep", new=AsyncMock()),
    ):
        await r.recover(100, 0)
    o.async_refresh_idle_registration.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_call_during_grace_clears_hint_without_refresh():
    o = owner()
    o._last_ring_mono = 100
    r = IncomingRecovery(o)
    r.hint_at = 100
    with (
        patch("custom_components.comelit_intercom.incoming_recovery.time.monotonic", return_value=101),
        patch("custom_components.comelit_intercom.incoming_recovery.asyncio.sleep", new=AsyncMock()),
    ):
        await r.recover(100, 0)
    assert r.hint_at is None
    o.async_refresh_idle_registration.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_registration_is_reported_without_repeating():
    o = owner()
    o.async_refresh_idle_registration.side_effect = OSError("offline")
    r = IncomingRecovery(o)
    r.hint_at = 100
    with (
        patch("custom_components.comelit_intercom.incoming_recovery.time.monotonic", return_value=101),
        patch("custom_components.comelit_intercom.incoming_recovery.asyncio.sleep", new=AsyncMock()),
    ):
        await r.recover(100, 0)
    assert r.last_action == "failed"
    assert o.async_refresh_idle_registration.await_count == 1


def test_sensor_requires_new_on_edge_and_never_fires_comelit_events():
    o = owner()
    r = IncomingRecovery(o)
    o.config_entry.async_create_background_task.side_effect = lambda hass, coro, name: coro.close()
    event = SimpleNamespace(data={"old_state": SimpleNamespace(state="off"), "new_state": SimpleNamespace(state="on")})
    r._changed(event)
    assert o.config_entry.async_create_background_task.call_count == 1
    r._changed(
        SimpleNamespace(data={"old_state": SimpleNamespace(state="on"), "new_state": SimpleNamespace(state="on")})
    )
    assert o.config_entry.async_create_background_task.call_count == 1
    r.clear()
    assert r.hint_at is None


@pytest.mark.parametrize("old", [None, "unknown", "unavailable"])
def test_initial_or_restored_on_state_is_not_a_physical_ring(old):
    o = owner()
    r = IncomingRecovery(o)
    state = None if old is None else SimpleNamespace(state=old)
    r._changed(SimpleNamespace(data={"old_state": state, "new_state": SimpleNamespace(state="on")}))
    assert r.hint_at is None
    o.config_entry.async_create_background_task.assert_not_called()
