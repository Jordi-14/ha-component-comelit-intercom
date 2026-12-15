"""Standard capabilities use fake calls; tests never dispatch physical commands."""

import asyncio
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.comelit_intercom.call_audio import CallAudio
from custom_components.comelit_intercom.camera import ComelitIntercomCamera
from custom_components.comelit_intercom.config_reader import _parse_config
from custom_components.comelit_intercom.ctp import build_ctp_packet
from custom_components.comelit_intercom.models import DeviceConfig, Door, NativeEntrance
from custom_components.comelit_intercom.recording import ClipRecorder, prune_clips
from custom_components.comelit_intercom.rtp_receiver import RtpReceiver
from custom_components.comelit_intercom.rtsp_server import _ULAW_TO_ALAW
from custom_components.comelit_intercom.video_call import VideoCallSession
from custom_components.comelit_intercom.visitor_access import VisitorAccess


def owner(options=None):
    receiver = RtpReceiver("127.0.0.1")
    call = SimpleNamespace(active=True, _inbound=True, rtp_receiver=receiver, entrance_address="SB100001")
    return SimpleNamespace(
        config_entry=MagicMock(options=options or {}, unique_id="entry"),
        host="127.0.0.1",
        _inbound_answered=True,
        video_session=call,
        _video_stop_generation=0,
        _shutting_down=False,
        device_config=DeviceConfig(
            caller_address="SB100001",
            doors=[Door(7, 0, "Door", "SB000001", 0)],
            entrances=[NativeEntrance("SB100001", "Lobby")],
        ),
        hass=MagicMock(),
        async_open_door=AsyncMock(),
        rtsp_url="rtsp://127.0.0.1:8554/test",
        rtsp_server=SimpleNamespace(client_count=0),
        inbound_ring_pending=False,
        async_stop_video=AsyncMock(),
        async_ensure_video=AsyncMock(return_value=False),
    )


def test_parse_native_entrances_deduplicates_and_preserves_primary():
    config = _parse_config(
        {
            "vip": {
                "user-parameters": {
                    "entrance-address-book": [
                        {"apt-address": "SB100001", "name": "Lobby"},
                        {"apt-address": "SB100002", "name": "Gate"},
                        {"apt-address": "SB100001"},
                        {"apt-address": ""},
                        {"apt-address": "x" * 11},
                        None,
                    ]
                }
            }
        }
    )
    assert config.caller_address == "SB100001"
    assert [(e.address, e.name) for e in config.entrances] == [("SB100001", "Lobby"), ("SB100002", "Gate")]


def test_native_camera_keeps_primary_id_and_never_uses_another_target_frame():
    o = owner()
    primary = ComelitIntercomCamera(o, "id")
    other = ComelitIntercomCamera(o, "id", "SB100002", "Gate")
    assert primary.unique_id == "entry_intercom_camera"
    assert other.unique_id == "entry_intercom_camera_entrance_SB100002"
    assert primary._matching_session() is o.video_session
    assert other._matching_session() is None


async def test_video_only_upgrade_is_idempotent_and_does_not_place_another_call():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig(apt_address="SB000001"), enable_audio=False)
    session._active = True
    session._outbound_entrance = "SB100001"
    session._rtpc1_server_id = 123
    session._start_outbound_audio = MagicMock()
    await session.async_enable_manual_audio()
    await session.async_enable_manual_audio()
    assert client.send_binary.await_count == 2
    assert all(call.args[1][0] != 0xC0 for call in client.send_binary.call_args_list)
    assert session.manual_audio_used
    session._start_outbound_audio.assert_called_once()


async def test_video_only_6741w_readiness_does_not_send_voice():
    client = MagicMock(send_binary=AsyncMock())
    session = VideoCallSession(client, DeviceConfig(), enable_audio=False, protocol_profile="6741w")
    await session._send_initial_acceptance(MagicMock(), "SB0000010", "SB100001", 1)
    client.send_binary.assert_not_awaited()


def test_empty_data_frame_ack_does_not_consume_a_sequence_or_drift_on_retransmit():
    session = VideoCallSession(MagicMock(), DeviceConfig())
    session._call_counter = original = 0x6E264B65
    frame = build_ctp_packet(
        flags=0x40,
        connection=b"\xe5K",
        sequence=110,
        acknowledgement=39,
        body=b"",
        source="SB100001",
        destination="SB0000010",
    )
    expected = 0x6E274B65
    assert session._monitor_ack_timestamp(frame) == expected
    assert session._monitor_ack_timestamp(frame) == expected
    assert session._call_counter == original


def test_pcmu_is_normalized_to_pcma_for_rtsp_and_independent_subscribers():
    receiver = RtpReceiver("127.0.0.1")
    output = []
    remove = receiver.subscribe_audio(output.append)
    receiver._rtsp_audio_queue = asyncio.Queue()
    payload = bytes(range(256))
    packet = struct.pack("!BBHII", 0x80, 0, 1, 0, 123) + payload
    receiver._process_audio_rtp(packet, 0)
    assert receiver._rtsp_audio_queue.get_nowait() == payload.translate(_ULAW_TO_ALAW) == output[0]
    remove()
    receiver._process_audio_rtp(packet, 0)
    assert len(output) == 1


@pytest.mark.parametrize("condition", ["manual", "unanswered", "ended"])
async def test_assist_never_creates_or_answers_a_call(condition):
    o = owner()
    if condition == "manual":
        o.video_session._inbound = False
    if condition == "unanswered":
        o._inbound_answered = False
    if condition == "ended":
        o.video_session.active = False
    audio = CallAudio(o)
    with pytest.raises(HomeAssistantError):
        await audio.play(b"\xd5" * 160)
    o.async_ensure_video.assert_not_awaited()


async def test_announcement_yields_to_browser_mic_and_restores_audio_queue():
    o = owner()
    previous = asyncio.Queue()
    receiver = o.video_session.rtp_receiver
    receiver.attach_backchannel_queue(previous)

    async def mic_takes_over(_):
        previous.put_nowait(b"speech")

    with patch(
        "custom_components.comelit_intercom.call_audio.asyncio.sleep", new=AsyncMock(side_effect=mic_takes_over)
    ):
        with pytest.raises(HomeAssistantError, match="ownership"):
            await CallAudio(o).play(b"\xd5" * 320)
    assert receiver._backchannel_queue is previous


@pytest.mark.parametrize("condition", ["actuator", "unknown", "selector"])
def test_automatic_opening_requires_one_valid_hardware_target(condition):
    o = owner()
    if condition == "actuator":
        o.device_config.doors[0].is_actuator = True
    if condition == "selector":
        o.config_entry.options = {"multi_entrance": True}
    with pytest.raises(HomeAssistantError):
        VisitorAccess(o).arm("next_visitor", 99 if condition == "unknown" else 7)
    o.async_open_door.assert_not_awaited()


@pytest.mark.parametrize("mode", ["next_visitor", "doctor"])
async def test_visitor_access_dispatches_once_per_ring_and_never_retries_uncertain(mode):
    o = owner()
    tasks = []

    def schedule(hass, coro, name):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    o.config_entry.async_create_background_task.side_effect = schedule
    o.async_open_door.side_effect = TimeoutError("delivery uncertain")
    access = VisitorAccess(o)
    access.arm(mode, 7)
    access.native_ring("SB100001", 123)
    access.native_ring("SB100001", 123)
    await asyncio.gather(*tasks)
    access.native_ring("SB100001", 123)
    assert o.async_open_door.await_count == 1
    assert access.last_result == "failed_no_retry"
    assert access.mode == ("off" if mode == "next_visitor" else "doctor")


async def test_stop_disarm_and_expiry_prevent_pending_auto_dispatch():
    o = owner()
    tasks = []

    def schedule(hass, coro, name):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    o.config_entry.async_create_background_task.side_effect = schedule
    access = VisitorAccess(o)
    access.arm("doctor", 7)
    access.native_ring("SB100001", 123)
    access.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    o.async_open_door.assert_not_awaited()
    access.arm("next_visitor", 7)
    access.expires_at = 0
    access.native_ring("SB100001", 456)
    assert access.mode == "off"


def test_clip_retention_only_prunes_owned_names_and_leaves_other_media(tmp_path):
    for i in range(52):
        path = tmp_path / f"20261215T000000Z_{i:012x}.mp4"
        path.write_bytes(b"video")
        os.utime(path, (time.time() - i, time.time() - i))
    other = tmp_path / "family.mp4"
    other.write_bytes(b"keep")
    prune_clips(tmp_path)
    assert len(list(tmp_path.glob("*.mp4"))) == 51
    assert other.read_bytes() == b"keep"


async def test_clip_uses_existing_session_and_authenticated_media_without_answering(tmp_path):
    o = owner()
    o.hass.config.media_dirs = {"local": str(tmp_path)}

    async def executor(fn):
        return fn()

    o.hass.async_add_executor_job = executor
    process = SimpleNamespace(returncode=None, stdout=asyncio.StreamReader())

    async def wait():
        process.returncode = 0
        return 0

    process.wait = wait
    process.stdout.feed_eof()

    async def launch(*args, **kwargs):
        Path(args[-1]).write_bytes(b"fake mp4")
        assert "-an" in args and "-c:v" in args and "copy" in args
        assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
        return process

    with (
        patch("custom_components.comelit_intercom.recording.ffmpeg_binary", return_value="/fake/ffmpeg"),
        patch("custom_components.comelit_intercom.recording.clip_timeline", return_value=(0.0, 5.0)),
        patch(
            "custom_components.comelit_intercom.recording.asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=launch),
        ),
    ):
        result = await ClipRecorder(o).record(5, session=o.video_session)
    assert result.startswith("media-source://media_source/local/comelit_intercom/")
    o.async_ensure_video.assert_not_awaited()
    o.async_stop_video.assert_not_awaited()
    assert len(list(tmp_path.rglob("*.mp4"))) == 1


async def test_clip_failure_cleans_partial_and_terminates_process(tmp_path):
    o = owner()
    o.hass.config.media_dirs = {"local": str(tmp_path)}

    async def executor(fn):
        return fn()

    o.hass.async_add_executor_job = executor
    recorder = ClipRecorder(o)
    o.video_session.active = False
    with pytest.raises(HomeAssistantError):
        await recorder.record()
    assert not recorder.active and recorder.last_clip is None
    assert not list(tmp_path.rglob("*.mp4"))


async def test_assist_pipeline_uses_bounded_normalized_audio_and_removes_subscription():
    from custom_components.comelit_intercom.assist_satellite import ComelitSatellite
    from homeassistant.components.assist_satellite import AssistSatelliteAnnouncement

    o = owner()
    o.call_audio = CallAudio(o)
    satellite = ComelitSatellite(o, "id")
    satellite._speak = AsyncMock()
    satellite.tts_response_finished = MagicMock()
    turns = 0

    async def accept(stream):
        nonlocal turns
        turns += 1
        packet = struct.pack("!BBHII", 0x80, 8, turns, 0, 123) + b"\xd5" * 160
        o.video_session.rtp_receiver._process_audio_rtp(packet, 8)
        pcm = await anext(stream)
        assert len(pcm) == 640  # 20 ms, mono PCM16 at 16 kHz
        await stream.aclose()
        satellite._turn = {"heard": turns == 1, "token": "fake" if turns == 1 else None}

    satellite.async_accept_pipeline_from_satellite = AsyncMock(side_effect=accept)
    await satellite.async_start_conversation(AssistSatelliteAnnouncement("", "", "", None, "tts"))
    assert turns == 2
    satellite._speak.assert_awaited_once_with("fake", None)
    assert not o.video_session.rtp_receiver._audio_subscribers
    assert satellite._audio.empty()
    o.async_ensure_video.assert_not_awaited()


async def test_delayed_announcement_cannot_play_into_a_replacement_call():
    o = owner()
    previous = o.video_session
    o.video_session = SimpleNamespace(active=True, _inbound=True, rtp_receiver=RtpReceiver("127.0.0.1"))
    with pytest.raises(HomeAssistantError, match="original"):
        await CallAudio(o).play(b"\xd5" * 160, call=previous)
    assert o.video_session.rtp_receiver._backchannel_queue is None


async def test_cancelled_clip_terminates_process_and_removes_partial(tmp_path):
    o = owner()
    o.hass.config.media_dirs = {"local": str(tmp_path)}

    async def executor(fn):
        return fn()

    o.hass.async_add_executor_job = executor
    process = SimpleNamespace(returncode=None, stdout=asyncio.StreamReader())
    launched = asyncio.Event()
    finished = asyncio.Event()

    async def wait():
        await finished.wait()
        return process.returncode

    def terminate():
        process.returncode = -15
        finished.set()

    process.wait = wait
    process.terminate = MagicMock(side_effect=terminate)

    async def launch(*args, **kwargs):
        Path(args[-1]).write_bytes(b"partial")
        launched.set()
        return process

    recorder = ClipRecorder(o)
    with (
        patch("custom_components.comelit_intercom.recording.ffmpeg_binary", return_value="/fake/ffmpeg"),
        patch(
            "custom_components.comelit_intercom.recording.asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=launch),
        ),
    ):
        task = asyncio.create_task(recorder.record(session=o.video_session))
        await launched.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    process.terminate.assert_called_once()
    assert not recorder.active
    assert not list(tmp_path.rglob("*.mp4"))


def test_automatic_opening_matches_only_the_explicit_native_source():
    o = owner()
    o.device_config.entrances.append(NativeEntrance("SB100002", "Gate"))
    access = VisitorAccess(o)
    access.arm("next_visitor", 7)
    access.native_ring("SB100002", 123)
    assert access.mode == "next_visitor"
    o.config_entry.async_create_background_task.assert_not_called()


async def test_passive_ring_with_no_source_audio_does_not_wait_on_an_advertised_track():
    o = owner()
    recorder = ClipRecorder(o)
    assert await recorder._audio_available(o.video_session, wait=False) is False
    o.video_session.rtp_receiver._audio_packet_count = 1
    o.video_session.rtp_receiver.last_audio_packet_at = time.monotonic()
    assert await recorder._audio_available(o.video_session, wait=False) is True


async def test_disarm_cancels_an_opening_waiting_for_signaling():
    o = owner()
    entered = asyncio.Event()
    physical_write = asyncio.Event()

    async def pending_answer(target):
        entered.set()
        await asyncio.sleep(10)
        physical_write.set()

    o.async_open_door.side_effect = pending_answer
    o.config_entry.async_create_background_task.side_effect = lambda hass, coro, name: asyncio.create_task(coro)
    access = VisitorAccess(o)
    access.arm("doctor", 7)
    access.native_ring("SB100001", 123)
    task = access._task
    await entered.wait()
    access.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not physical_write.is_set()
    assert access.mode == "off" and access.last_result == "disarmed"


async def test_internal_ring_end_retains_doctor_mode_for_the_next_native_ring():
    o = owner()
    o.config_entry.async_create_background_task.side_effect = lambda hass, coro, name: asyncio.create_task(coro)
    access = VisitorAccess(o)
    access.arm("doctor", 7)
    access.native_ring("SB100001", 123)
    await access._task
    access.cancel_pending()
    assert access.mode == "doctor"
    access.native_ring("SB100001", 124)
    await access._task
    assert o.async_open_door.await_count == 2


async def test_muted_viewer_does_not_block_an_announcement():
    o = owner()
    previous = asyncio.Queue()
    previous.put_nowait(b"\xd5\x55" * 80)
    o.video_session.rtp_receiver.attach_backchannel_queue(previous)
    with patch("custom_components.comelit_intercom.call_audio.asyncio.sleep", new=AsyncMock()):
        await CallAudio(o).play(b"\xd5" * 160)
    assert o.video_session.rtp_receiver._backchannel_queue is previous
    assert previous.empty()


def test_audible_microphone_frames_are_preserved_for_immediate_handoff():
    from custom_components.comelit_intercom.call_audio import microphone_has_audio

    queue = asyncio.Queue()
    packets = [b"\xd5" * 160, b"\x10" * 160]
    for packet in packets:
        queue.put_nowait(packet)
    assert microphone_has_audio(queue)
    assert [queue.get_nowait(), queue.get_nowait()] == packets
