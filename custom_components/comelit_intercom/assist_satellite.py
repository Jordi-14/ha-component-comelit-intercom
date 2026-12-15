"""Opt-in Home Assistant Assist interface on an already answered native ring."""

from __future__ import annotations

import asyncio
import contextlib
import struct
from typing import TYPE_CHECKING, Any

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.components.assist_satellite import (
    AssistSatelliteAnnouncement,
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
    AssistSatelliteEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ComelitLocalConfigEntry, ComelitLocalCoordinator
from .entity import ComelitEntity
from .rtsp_server import _alaw2linear

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from .video_call import VideoCallSession

_PCM16K = tuple(struct.pack("<hh", _alaw2linear(value), _alaw2linear(value)) for value in range(256))


async def async_setup_entry(
    hass: HomeAssistant, entry: ComelitLocalConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if entry.options.get("enable_assist", False):
        async_add_entities([ComelitSatellite(entry.runtime_data, entry.entry_id)])


class ComelitSatellite(ComelitEntity, AssistSatelliteEntity):
    _attr_translation_key = "entrance_assist"
    _attr_supported_features = AssistSatelliteEntityFeature.ANNOUNCE | AssistSatelliteEntityFeature.START_CONVERSATION

    def __init__(self, coordinator: ComelitLocalCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{coordinator.config_entry.unique_id or coordinator.host}_assist"
        self._audio: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
        self._turn: dict[str, Any] = {}
        self._conversation_lock = asyncio.Lock()

    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        return AssistSatelliteConfiguration(available_wake_words=[], active_wake_words=[], max_active_wake_words=0)

    async def async_set_configuration(self, config: AssistSatelliteConfiguration) -> None:
        if config.active_wake_words:
            raise HomeAssistantError("The Comelit entrance has no wake-word engine")

    async def _speak(self, token: str | None, url: str | None) -> None:
        audio = self.coordinator.call_audio
        call = audio.require_call()
        stream = tts.async_get_stream(self.hass, token) if token else None
        if stream is not None:
            data = bytearray()
            async with asyncio.timeout(30):
                async for chunk in stream.async_stream_result():
                    data.extend(chunk)
                    if len(data) > 10_000_000:
                        raise HomeAssistantError("Announcement exceeds the audio size limit")
            alaw = await audio.convert(data=bytes(data))
        else:
            alaw = await audio.convert(source=url)
        await audio.play(alaw, call=call)

    async def async_announce(self, announcement: AssistSatelliteAnnouncement) -> None:
        await self._speak(announcement.tts_token, announcement.media_id)

    def _on_audio(self, alaw: bytes) -> None:
        if self._audio.full():
            self._audio.get_nowait()
        self._audio.put_nowait(b"".join(_PCM16K[value] for value in alaw))

    async def _stream(self, call: VideoCallSession) -> AsyncIterator[bytes]:
        quiet = 0
        while call is self.coordinator.video_session and call.active and quiet < 25:
            receiver = call.rtp_receiver
            if (
                receiver is not None
                and receiver._backchannel_queue is not None
                and not receiver._backchannel_queue.empty()
            ):
                raise HomeAssistantError("The browser microphone took audio ownership")
            try:
                yield await asyncio.wait_for(self._audio.get(), 0.2)
                quiet = 0
            except TimeoutError:
                quiet += 1

    async def async_start_conversation(self, start_announcement: AssistSatelliteAnnouncement) -> None:
        if self._conversation_lock.locked():
            raise HomeAssistantError("An entrance conversation is already active")
        async with self._conversation_lock:
            call = self.coordinator.call_audio.require_call()
            receiver = call.rtp_receiver
            assert receiver is not None
            if start_announcement.message or start_announcement.media_id:
                await self.async_announce(start_announcement)
            try:
                async with asyncio.timeout(120):
                    for _ in range(10):
                        self._turn = {}
                        while not self._audio.empty():
                            self._audio.get_nowait()
                        remove = receiver.subscribe_audio(self._on_audio)
                        try:
                            await self.async_accept_pipeline_from_satellite(self._stream(call))
                        finally:
                            remove()
                        if call is not self.coordinator.video_session or not call.active:
                            return
                        if token := self._turn.get("token"):
                            try:
                                await self._speak(token, None)
                            finally:
                                self.tts_response_finished()
                        if not self._turn.get("heard") or self._turn.get("error"):
                            return
            except TimeoutError:
                return
            finally:
                self._turn.clear()
                with contextlib.suppress(asyncio.QueueEmpty):
                    while True:
                        self._audio.get_nowait()

    def on_pipeline_event(self, event: PipelineEvent) -> None:
        data = event.data or {}
        if event.type is PipelineEventType.STT_END:
            self._turn["heard"] = bool((data.get("stt_output") or {}).get("text"))
        elif event.type is PipelineEventType.TTS_END:
            self._turn["token"] = (data.get("tts_output") or {}).get("token")
        elif event.type is PipelineEventType.ERROR:
            self._turn["error"] = True
