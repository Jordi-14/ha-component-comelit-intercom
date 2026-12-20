"""Ownership races and media authorization use real authenticated identities."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.comelit_intercom.conversation import Conversation, audio_sends


def owner_fixture():
    coordinator = MagicMock(
        inbound_ring_pending=True, _pending_inbound_ring="SB1", _pending_ring_ts=42, _last_ring_mono=time.monotonic()
    )
    coordinator.hass.loop = asyncio.get_running_loop()
    coordinator.async_answer_inbound = AsyncMock(return_value=True)
    coordinator.async_stop_video = AsyncMock()
    ownership = Conversation(coordinator)
    alice = SimpleNamespace(user=SimpleNamespace(id="alice"), refresh_token_id="phone", remote="192.0.2.1")
    bob = SimpleNamespace(user=SimpleNamespace(id="bob"), refresh_token_id="other", remote="192.0.2.1")
    return ownership, coordinator, alice, bob


async def test_two_simultaneous_answers_have_one_owner_and_one_handshake():
    own, c, alice, bob = owner_fixture()
    outcomes = await asyncio.gather(
        own.answer(alice, "phone-one", own.ring_id, True),
        own.answer(bob, "phone-two", own.ring_id, True),
        return_exceptions=True,
    )
    assert outcomes[0] is None and isinstance(outcomes[1], HomeAssistantError)
    c.async_answer_inbound.assert_awaited_once()
    assert own.status(alice, "phone-one")["owned_by_you"]
    assert not own.status(bob, "phone-two")["owned_by_you"]
    with pytest.raises(HomeAssistantError):
        await own.end(bob, "phone-two")
    c.async_stop_video.assert_not_awaited()
    own.clear()


async def test_same_login_on_another_device_cannot_claim_or_end():
    own, c, alice, _ = owner_fixture()
    other = SimpleNamespace(user=alice.user, refresh_token_id="mac", remote=alice.remote)
    await own.answer(alice, "phone-one", own.ring_id, True)
    with pytest.raises(HomeAssistantError):
        await own.answer(other, "phone-one", own.ring_id, False)
    with pytest.raises(HomeAssistantError):
        await own.end(other, "phone-one")
    assert not own.authorize_microphone(other, "v=0", True)
    own.clear()


async def test_native_mic_requires_same_app_auth_and_one_transmitter():
    own, c, alice, bob = owner_fixture()
    await own.answer(alice, "phone-one", own.ring_id, True)
    native = SimpleNamespace(user=alice.user, refresh_token_id=alice.refresh_token_id, remote=alice.remote)
    assert own.authorize_microphone(native, "v=0", True)
    assert not own.authorize_microphone(bob, "v=0", True)
    close = MagicMock()
    own.attach_microphone("peer-one", close)
    assert own.authorize_microphone(native, "v=0", True)
    replacement = MagicMock()
    own.attach_microphone("peer-two", replacement)
    close.assert_called_once()
    own.clear()
    replacement.assert_called_once()
    assert not own.authorize_microphone(native, "v=0", True)


async def test_browser_mic_requires_owner_connection_and_matching_card():
    own, c, alice, bob = owner_fixture()
    await own.answer(alice, "phone-one", own.ring_id, False)
    sdp = "v=0\r\na=x-comelit-client:phone-one\r\n"
    assert own.authorize_microphone(alice, sdp, False)
    assert not own.authorize_microphone(bob, sdp, False)
    assert not own.authorize_microphone(alice, sdp.replace("phone-one", "other-tab"), False)
    assert not own.authorize_microphone(alice, sdp, True)
    own.clear()


async def test_stale_ring_never_falls_back_to_manual_dial():
    own, c, alice, _ = owner_fixture()
    with pytest.raises(HomeAssistantError):
        await own.answer(alice, "phone-one", "expired", False)
    c.async_answer_inbound.assert_not_awaited()
    assert own.connection is None


async def test_failed_answer_releases_reservation_for_next_device():
    own, c, alice, bob = owner_fixture()
    c.async_answer_inbound.side_effect = [False, True]
    with pytest.raises(HomeAssistantError):
        await own.answer(alice, "phone-one", own.ring_id, False)
    assert own.connection is None
    await own.answer(bob, "phone-two", own.ring_id, False)
    assert own.owns(bob, "phone-two")
    own.clear()


async def test_new_ring_revokes_answer_in_progress():
    own, c, alice, _ = owner_fixture()

    async def answering():
        own.clear()
        return True

    c.async_answer_inbound.side_effect = answering
    with pytest.raises(HomeAssistantError, match="changed"):
        await own.answer(alice, "phone-one", own.ring_id, False)
    assert own.connection is None


@pytest.mark.parametrize(
    ("direction", "expected"), [("sendonly", True), ("sendrecv", True), ("recvonly", False), ("inactive", False)]
)
def test_sdp_transmission_direction(direction, expected):
    assert audio_sends(f"v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 8\r\na={direction}\r\n") is expected
    assert not audio_sends("v=0\r\nm=audio 0 UDP/TLS/RTP/SAVPF 8\r\na=sendrecv\r\n")


async def test_disconnected_owner_lease_releases_media_and_restores_listener():
    own, c, alice, _ = owner_fixture()
    tasks = []

    def background(_hass, coroutine, _name):
        tasks.append(asyncio.create_task(coroutine))

    c.config_entry.async_create_background_task.side_effect = background
    await own.answer(alice, "phone-one", own.ring_id, True)
    close = MagicMock()
    own.attach_microphone("mic", close)
    own._deadline = 0
    own._expired()
    await asyncio.gather(*tasks)
    assert own.connection is None
    close.assert_called_once()
    c.async_stop_video.assert_awaited_once()


async def test_spectator_status_cannot_extend_owner_lease():
    own, c, alice, bob = owner_fixture()
    await own.answer(alice, "phone-one", own.ring_id, False)
    deadline = own._deadline
    own.status(bob, "phone-two")
    assert own._deadline == deadline
    own.clear()
