"""Finite opt-in clips stored in Home Assistant's authenticated media directory."""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import signal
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
        self.session: VideoCallSession | None = None
        self.last_clip: str | None = None
        self.last_result = "idle"
        self.last_duration: float | None = None
        self.last_audio_included = False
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
        capture = folder / filename.replace(".mp4", ".capture.ts")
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
            self.session = session
            if audio:
                audio = await self._audio_available(session, wait=owned and not session._inbound)
            self.last_audio_included = audio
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
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
            ]
            args += ["-map", "0:a:0?", "-c:a", "aac", "-ac", "1"] if audio else ["-an"]
            args += ["-flush_packets", "1", "-f", "mpegts", "-n", str(capture)]
            self.last_result = "recording"
            await self._capture(args, session, duration)
            offset, available = await self.owner.hass.async_add_executor_job(lambda: clip_timeline(capture))
            if available <= 0:
                raise HomeAssistantError("No decodable video was recorded")
            await self._normalize(binary, capture, temporary, offset, min(duration, available), audio)
            _, actual_duration = await self.owner.hass.async_add_executor_job(lambda: clip_timeline(temporary))
            self.last_duration = actual_duration
            if actual_duration <= 0:
                raise HomeAssistantError("The final clip contains no decodable video")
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
            await self.owner.hass.async_add_executor_job(lambda: capture.unlink(missing_ok=True))
            self.active = False
            if (
                (owned or getattr(session, "consumer_owned", False) is True)
                and session is self.owner.video_session
                and not self.owner.inbound_ring_pending
            ):
                await asyncio.sleep(0.5)
                server = self.owner.rtsp_server
                pending = bool(getattr(self.owner, "_viewer_intents", set())) or any(
                    deadline > time.monotonic() for deadline in getattr(self.owner, "_stream_intents", {}).values()
                )
                if (server is None or server.client_count == 0) and not pending:
                    await self.owner.async_stop_video()
            self.session = None

    async def _audio_available(self, session: VideoCallSession, *, wait: bool) -> bool:
        """An advertised RTSP audio track can be silent forever during a passive ring."""
        deadline = time.monotonic() + (2 if wait else 0)
        while True:
            receiver = session.rtp_receiver
            last = receiver.last_audio_packet_at if receiver else None
            if receiver and receiver._audio_packet_count and last is not None and time.monotonic() - last < 2:
                return True
            if time.monotonic() >= deadline or session is not self.owner.video_session or not session.active:
                return False
            await asyncio.sleep(0.1)

    async def _capture(self, args: list[str], session: VideoCallSession, duration: int) -> None:
        """Count recording time after the first written keyframe, not RTSP startup."""
        process = self._process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        first_frame: float | None = None
        controlled_stop = False
        async with asyncio.timeout(duration + 40):
            while process.returncode is None:
                if first_frame is None and await self.owner.hass.async_add_executor_job(
                    lambda: capture_has_keyframe(Path(args[-1]))
                ):
                    first_frame = time.monotonic()
                ended = session is not self.owner.video_session or not session.active
                enough = first_frame is not None and time.monotonic() - first_frame >= duration + 0.2
                if ended or enough:
                    controlled_stop = True
                    with contextlib.suppress(ProcessLookupError):
                        process.send_signal(signal.SIGINT)
                    await asyncio.wait_for(process.wait(), 5)
                    break
                try:
                    await asyncio.wait_for(process.wait(), 0.1)
                except TimeoutError:
                    continue
        if process.returncode != 0 and not (controlled_stop and process.returncode == 255):
            raise HomeAssistantError("FFmpeg could not finish the Comelit capture")

    async def _normalize(
        self, binary: str, capture: Path, output: Path, offset: float, duration: float, audio: bool
    ) -> None:
        """Trim from the first decodable video frame and rebase the finished file."""
        args = [
            binary,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-analyzeduration",
            "20000000",
            "-probesize",
            "8388608",
            "-ss",
            f"{offset:.6f}",
            "-i",
            str(capture),
            "-t",
            f"{duration:.6f}",
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
        ]
        args += ["-map", "0:a:0?", "-c:a", "copy"] if audio else ["-an"]
        args += ["-avoid_negative_ts", "make_zero", "-movflags", "+faststart", "-n", str(output)]
        process = self._process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        async with asyncio.timeout(15):
            await process.wait()
        if process.returncode != 0:
            raise HomeAssistantError("FFmpeg could not finalize the Comelit clip")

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
    partial = re.compile(r"^\d{8}T\d{6}Z_[0-9a-f]{12}\.(?:partial\.mp4|capture\.ts)$")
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


def clip_timeline(path: Path) -> tuple[float, float]:
    """Use actual keyframe packets; a TS stream can begin with undecodable P frames."""
    import av

    with av.open(str(path), mode="r", options={"analyzeduration": "20000000", "probesize": "8388608"}) as clip:
        if not clip.streams.video:
            return 0.0, 0.0
        origin = (clip.start_time or 0) / av.time_base
        first: float | None = None
        end = 0.0
        for packet in clip.demux(video=0):
            if packet.pts is None or packet.time_base is None or not packet.size:
                continue
            pts = float(packet.pts * packet.time_base)
            if first is None:
                if not packet.is_keyframe:
                    continue
                first = pts
            end = max(end, pts + float((packet.duration or 0) * packet.time_base))
        if first is None:
            return 0.0, 0.0
        return max(0.0, first - origin), max(0.0, end - first)


def capture_has_keyframe(path: Path) -> bool:
    """Probe a bounded snapshot of a growing TS without consuming the shared RTSP source."""
    import av

    try:
        with path.open("rb") as source:
            data = source.read(4 * 1024 * 1024)
        with av.open(io.BytesIO(data), mode="r", format="mpegts") as capture:
            if not capture.streams.video:
                return False
            for packet in capture.demux(video=0):
                if packet.is_keyframe and any(
                    nal and nal[0] & 31 == 5 for nal in re.split(b"\x00\x00\x00?\x01", bytes(packet))
                ):
                    return True
    except OSError, ValueError, av.error.FFmpegError:
        return False
    return False
