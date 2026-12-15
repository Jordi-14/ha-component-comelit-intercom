"""Exclusive, bounded audio playback within an already answered native call."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

from .media_utils import ffmpeg_binary

if TYPE_CHECKING:
    from .coordinator import ComelitLocalCoordinator
    from .video_call import VideoCallSession


def microphone_has_audio(queue: asyncio.Queue[bytes] | None) -> bool:
    """Discard digital mute frames; preserve audible input for the browser sender."""
    if queue is None:
        return False
    pending: list[bytes] = []
    while not queue.empty():
        pending.append(queue.get_nowait())
    audible = any(payload.strip(b"\xd5\x55") for payload in pending)
    if audible:
        for payload in pending:
            queue.put_nowait(payload)
    return audible


class CallAudio:
    def __init__(self, owner: ComelitLocalCoordinator) -> None:
        self.owner = owner
        self._lock = asyncio.Lock()

    def require_call(self) -> VideoCallSession:
        call = self.owner.video_session
        if (
            call is None
            or not call.active
            or not call._inbound
            or not self.owner._inbound_answered
            or call.rtp_receiver is None
        ):
            raise HomeAssistantError("Assist requires an already answered native doorbell call")
        return call

    async def convert(self, *, source: str | None = None, data: bytes | None = None) -> bytes:
        """Use HA's FFmpeg for at most 60 seconds of 8 kHz A-law."""
        self.require_call()
        if not source and not data:
            return b""
        binary = ffmpeg_binary(self.owner.hass)
        args = [
            binary,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0" if data is not None else source or "",
            "-t",
            "60",
            "-f",
            "alaw",
            "-ar",
            "8000",
            "-ac",
            "1",
            "pipe:1",
        ]
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(30):
                audio, _ = await process.communicate(data)
            if process.returncode != 0:
                raise HomeAssistantError("Could not convert the announcement audio")
            return audio[:480000]
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    async def play(self, alaw: bytes, *, call: VideoCallSession | None = None) -> None:
        """Replace the backchannel temporarily; browser microphone input wins."""
        if self._lock.locked():
            raise HomeAssistantError("Another entrance announcement is playing")
        async with self._lock:
            expected = self.require_call()
            if call is not None and call is not expected:
                raise HomeAssistantError("The original answered call ended")
            call = expected
            receiver = call.rtp_receiver
            assert receiver is not None
            previous = receiver._backchannel_queue
            if microphone_has_audio(previous):
                raise HomeAssistantError("The browser microphone is active")
            queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=10)
            receiver.attach_backchannel_queue(queue)
            try:
                for offset in range(0, min(len(alaw), 480000), 160):
                    if call is not self.owner.video_session or not call.active:
                        raise HomeAssistantError("The answered call ended")
                    if microphone_has_audio(previous):
                        raise HomeAssistantError("The browser microphone took audio ownership")
                    await queue.put(alaw[offset : offset + 160].ljust(160, b"\xd5"))
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.04)
            finally:
                receiver.attach_backchannel_queue(previous)
