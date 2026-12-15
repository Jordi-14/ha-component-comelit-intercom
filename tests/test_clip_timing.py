"""Real local FFmpeg regression: a late IDR must not shorten a requested clip."""

import asyncio
import contextlib
import re
import shutil
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import patch

import av
import pytest

from custom_components.comelit_intercom.recording import ClipRecorder
from custom_components.comelit_intercom.rtsp_server import LocalRtspServer


def synthetic_nals():
    codec = av.CodecContext.create("libx264", "w")
    codec.width, codec.height, codec.pix_fmt = 64, 48, "yuv420p"
    codec.time_base = Fraction(1, 15)
    codec.framerate = Fraction(15, 1)
    codec.gop_size = 15
    codec.max_b_frames = 0
    codec.options = {"preset": "ultrafast", "tune": "zerolatency"}
    packets = []
    for i in range(45):
        frame = av.VideoFrame(64, 48, "yuv420p")
        for index, plane in enumerate(frame.planes):
            plane.update(bytes([90 if index == 0 else 128]) * plane.buffer_size)
        frame.pts = i
        frame.time_base = codec.time_base
        packets.extend(codec.encode(frame))
    packets.extend(codec.encode(None))
    return [nal for nal in re.split(b"\x00\x00\x00?\x01", b"".join(bytes(p) for p in packets)) if nal]


@pytest.mark.parametrize("audio", [False, True])
async def test_late_keyframe_preserves_requested_clip_duration_and_zero_origin(tmp_path, audio):
    binary = shutil.which("ffmpeg")
    if binary is None:
        pytest.skip("FFmpeg executable required for local media regression")
    nals = synthetic_nals()
    server = LocalRtspServer(port=0)
    await server.start()
    server._latest_sps = next(n for n in nals if n[0] & 31 == 7)
    server._latest_pps = next(n for n in nals if n[0] & 31 == 8)
    server.mark_ready()

    async def feed():
        timestamp = 0
        leading = [n for n in nals if n[0] & 31 == 1]
        # The decoder sees interframes first; the first usable keyframe is late.
        for i in range(45):
            server.nal_queue.put_nowait((timestamp, leading[i % len(leading)]))
            timestamp += 6000
            await asyncio.sleep(1 / 15)
        while True:
            for nal in nals:
                server.nal_queue.put_nowait((timestamp, nal))
                if nal[0] & 31 in (1, 5):
                    timestamp += 6000
                    await asyncio.sleep(1 / 15)
                else:
                    await asyncio.sleep(0)

    async def sound():
        while True:
            server.audio_queue.put_nowait(b"\xd5" * 160)
            await asyncio.sleep(0.02)

    producer = asyncio.create_task(feed())
    audio_producer = asyncio.create_task(sound()) if audio else None
    call = SimpleNamespace(
        active=True,
        _inbound=True,
        rtp_receiver=SimpleNamespace(_audio_packet_count=1, last_audio_packet_at=asyncio.get_running_loop().time()),
    )

    async def executor(fn):
        return await asyncio.to_thread(fn)

    owner = SimpleNamespace(
        video_session=call,
        rtsp_url=server.rtsp_url,
        hass=SimpleNamespace(
            config=SimpleNamespace(media_dirs={"local": str(tmp_path)}), async_add_executor_job=executor
        ),
    )
    recorder = ClipRecorder(owner)
    try:
        with patch("custom_components.comelit_intercom.recording.ffmpeg_binary", return_value=binary):
            async with asyncio.timeout(25):
                uri = await recorder.record(duration=2, audio=audio, session=call)
        assert uri.startswith("media-source://media_source/local/comelit_intercom/")
        path = next(tmp_path.rglob("*.mp4"))
        with av.open(str(path)) as clip:
            assert clip.start_time is not None and abs(clip.start_time) < 200_000
            video = clip.streams.video[0]
            assert video.duration is not None and video.time_base is not None
            video_duration = float(video.duration * video.time_base)
            assert 1.8 <= video_duration <= 2.2
            # AAC priming, seek preroll and the final padded frame can extend
            # container time without adding video. Bound them in codec frames.
            padding = 3 * 1024 / clip.streams.audio[0].codec_context.sample_rate if audio else 0
            assert clip.duration is not None and 1.8 <= clip.duration / av.time_base <= 2.2 + padding
            assert len(clip.streams.audio) == int(audio)
            if audio:
                assert clip.streams.audio[0].codec_context.name == "aac"
            assert sum(1 for _ in clip.decode(video=0)) >= 25
        assert recorder.last_duration is not None and recorder.last_duration >= 1.8
        assert len(list(tmp_path.rglob("*.mp4"))) == 1  # no capture/partial left behind
    finally:
        if audio_producer is not None:
            audio_producer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await audio_producer
        producer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await producer
        await recorder.stop()
        await server.stop()
