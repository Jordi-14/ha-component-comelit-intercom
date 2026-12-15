"""Finite opt-in clips stored in Home Assistant's authenticated media directory."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.exceptions import HomeAssistantError

from .media_utils import ffmpeg_binary

if TYPE_CHECKING:
    from .coordinator import ComelitLocalCoordinator
    from .video_call import VideoCallSession


class ClipRecorder:
    """One bounded recorder per physical call owner; never answer a ring."""

    def __init__(self, owner: ComelitLocalCoordinator) -> None:
        self.owner = owner
        self.active = False
        self.last_clip: str | None = None
        self.last_result = "idle"
        self._process: asyncio.subprocess.Process | None = None

    async def record(self, duration: int = 15, audio: bool = False, session: VideoCallSession | None = None) -> str:
        if self.active:
            raise HomeAssistantError("A Comelit clip is already recording")
        if not 1 <= duration <= 120:
            raise HomeAssistantError("Clip duration must be between 1 and 120 seconds")
        dirs = self.owner.hass.config.media_dirs
        if not dirs:
            raise HomeAssistantError("Configure a Home Assistant media directory first")
        media_key, media_root = next(iter(dirs.items()))
        folder = Path(media_root) / "comelit_intercom"
        filename = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}_{uuid4().hex[:12]}.mp4"
        path = folder / filename
        temporary = folder / filename.replace(".mp4", ".partial.mp4")
        self.active = True
        self.last_result = "starting"
        owned = False
        try:
            await self.owner.hass.async_add_executor_job(lambda: folder.mkdir(parents=True, exist_ok=True))
            if session is None:
                owned = await self.owner.async_ensure_video(enable_audio=audio)
                session = self.owner.video_session
            if session is None or session is not self.owner.video_session or not session.active:
                raise HomeAssistantError("The Comelit call is no longer available")
            binary = ffmpeg_binary(self.owner.hass)
            args = [
                binary,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-rtsp_transport",
                "tcp",
                "-i",
                self.owner.rtsp_url or "",
                "-t",
                str(duration),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
            ]
            args += ["-map", "0:a:0?", "-c:a", "aac", "-ac", "1"] if audio else ["-an"]
            args += ["-movflags", "+faststart", "-n", str(temporary)]
            process = self._process = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            self.last_result = "recording"
            async with asyncio.timeout(duration + 45):
                while process.returncode is None:
                    if session is not self.owner.video_session or not session.active:
                        raise HomeAssistantError("The call ended before the clip completed")
                    try:
                        await asyncio.wait_for(process.wait(), timeout=0.5)
                    except TimeoutError:
                        continue
            if process.returncode != 0:
                raise HomeAssistantError("FFmpeg could not finish the Comelit clip")
            await self.owner.hass.async_add_executor_job(lambda: temporary.replace(path))
            await self.owner.hass.async_add_executor_job(lambda: prune_clips(folder))
            self.last_clip = f"media-source://media_source/{media_key}/comelit_intercom/{filename}"
            self.last_result = "saved"
            return self.last_clip
        except BaseException:
            self.last_result = "cancelled_or_failed"
            await self.stop()
            await self.owner.hass.async_add_executor_job(lambda: temporary.unlink(missing_ok=True))
            raise
        finally:
            await self.stop()
            self.active = False
            if owned and session is self.owner.video_session and not self.owner.inbound_ring_pending:
                await asyncio.sleep(0.5)
                server = self.owner.rtsp_server
                pending = bool(getattr(self.owner, "_viewer_intents", set())) or any(
                    deadline > time.monotonic() for deadline in getattr(self.owner, "_stream_intents", {}).values()
                )
                if (server is None or server.client_count == 0) and not pending:
                    await self.owner.async_stop_video()

    async def stop(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


def prune_clips(folder: Path) -> None:
    """Retain at most 50 owned clips for seven days; leave other files alone."""
    owned = re.compile(r"^\d{8}T\d{6}Z_[0-9a-f]{12}\.mp4$")
    partial = re.compile(r"^\d{8}T\d{6}Z_[0-9a-f]{12}\.partial\.mp4$")
    now = time.time()
    clips = sorted(
        (p for p in folder.iterdir() if owned.fullmatch(p.name) and not p.is_symlink()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for index, path in enumerate(clips):
        if index >= 50 or now - path.stat().st_mtime > 7 * 86400:
            path.unlink(missing_ok=True)
    for path in folder.iterdir():
        if partial.fullmatch(path.name) and not path.is_symlink() and now - path.stat().st_mtime > 86400:
            path.unlink(missing_ok=True)
