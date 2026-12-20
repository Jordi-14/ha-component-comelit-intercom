"""Exercise audible gain, clipping, live state and talkback revocation."""

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.comelit_intercom.coordinator import ComelitLocalCoordinator
from custom_components.comelit_intercom.number import ComelitAudioGain
from custom_components.comelit_intercom.rtsp_server import (
    LocalRtspServer,
    _alaw2linear,
    _linear2alaw,
    _microphone_gain_table,
)


@pytest.mark.parametrize("db", [-12, -6, 0, 6, 12])
def test_gain_preserves_silence_scales_audio_and_clips_safely(db):
    ratio = 10 ** (db / 20)
    table = _microphone_gain_table(ratio)
    assert len(table) == 256
    assert table[0xD5] == 0xD5 and table[0x55] == 0x55
    sample = _linear2alaw(1000)
    assert abs(_alaw2linear(table[sample]) / _alaw2linear(sample) - ratio) < ratio * 0.08
    assert max(abs(_alaw2linear(x)) for x in table) <= 32768
    if db == 0:
        assert table == bytes(range(256))


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, -12.1, 12.1])
async def test_gain_entities_reject_invalid_values(value):
    coordinator = MagicMock()
    entity = ComelitAudioGain(coordinator, "entry", microphone=True)
    with pytest.raises(ValueError):
        await entity.async_set_native_value(value)
    coordinator.async_set_microphone_gain.assert_not_called()


async def test_gain_numbers_apply_both_directions_live_and_persist_without_call_restart():
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    server = LocalRtspServer()
    coordinator.rtsp_server = server
    coordinator._rtsp_server = server
    coordinator._notify_video_state_change = AsyncMock()
    coordinator.hass.config_entries.async_update_entry.side_effect = lambda entry, options: setattr(
        entry, "options", options
    )

    async def mic(gain):
        await ComelitLocalCoordinator.async_set_microphone_gain(coordinator, gain)

    coordinator.async_set_microphone_gain = mic
    outgoing = ComelitAudioGain(coordinator, "entry", microphone=True)
    incoming = ComelitAudioGain(coordinator, "entry", microphone=False)
    incoming.hass = coordinator.hass
    await outgoing.async_set_native_value(-6)
    await incoming.async_set_native_value(6)
    assert outgoing.native_value == -6 and incoming.native_value == 6
    assert server._microphone_gain_table == _microphone_gain_table(10 ** (-6 / 20))
    assert server._entrance_gain_table == _microphone_gain_table(10 ** (6 / 20))
    assert coordinator.config_entry.options["entrance_audio_gain_db"] == 6
    coordinator.async_stop_video.assert_not_called()
    coordinator.async_start_video.assert_not_called()


async def test_revoking_microphone_discards_queued_speech_and_future_packets():
    server = LocalRtspServer()
    server.backchannel_queue.put_nowait(b"old voice")
    server.set_microphone_enabled(False)
    assert server.backchannel_queue.empty()
    rtp = bytes([0x80, 8]) + bytes(10) + b"new voice"
    server._on_backchannel_rtp(rtp)
    assert server.backchannel_queue.empty()
    server.set_microphone_enabled(True)
    server._on_backchannel_rtp(rtp)
    assert server.backchannel_queue.get_nowait() == b"new voice"
