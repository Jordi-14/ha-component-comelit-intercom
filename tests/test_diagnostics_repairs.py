"""Unit tests for diagnostics and repairs platforms."""

from __future__ import annotations

from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest

from custom_components.comelit_intercom.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_intercom.repairs import async_create_fix_flow
from custom_components.comelit_intercom.rtp_receiver import RtpReceiver


async def test_media_diagnostics_report_received_size_and_audio_flow():
    entry = _make_entry(session_active=True)
    entry.options = {"video_quality": "high"}
    receiver = entry.runtime_data.video_session.rtp_receiver
    receiver.video_dimensions = (1024, 608)
    receiver.last_video_packet_at = None
    receiver._audio_packet_count = 120
    receiver.audio_tx_real_count = 110
    receiver.audio_tx_silence_count = 10
    entry.runtime_data.rtsp_server.backchannel_rx_count = 115
    result = await async_get_config_entry_diagnostics(MagicMock(), entry)
    assert result["video"]["requested_quality"] == "high"
    assert result["video"]["received_dimensions"] == (1024, 608)
    assert result["video"]["audio_rx_packets"] == 120
    assert result["video"]["mic_rx_packets"] == 115
    assert result["video"]["mic_tx_frames"] == 110
    assert result["video"]["silence_tx_frames"] == 10


# ---------------------------------------------------------------------------
# diagnostics
# ---------------------------------------------------------------------------


def _make_entry(*, connected: bool = True, has_config: bool = True, session_active: bool = False):
    coordinator = MagicMock()
    coordinator._client = MagicMock()
    coordinator._client.connected = connected
    coordinator._client.last_received_at = None
    coordinator._client.channel_diagnostics = {}
    coordinator._client.protocol_trace = []
    coordinator._client.unrouted_binary_frames = 0
    coordinator._last_push_probe_at = None
    coordinator._media_recovery_attempts = []
    coordinator._connection_lost = False
    coordinator.clip_recorder = SimpleNamespace(
        active=False, last_result="idle", last_duration=None, last_audio_included=False
    )
    coordinator.visitor_access = SimpleNamespace(mode="off", expires_at=0, last_result="disarmed")
    coordinator._selector_phase = "idle"
    coordinator._selector_probe_results = []
    coordinator._consumer_failures = []
    coordinator.incoming_recovery = SimpleNamespace(pending=False, last_action="idle")
    coordinator._vip_listener = MagicMock() if connected else None
    if coordinator._vip_listener:
        coordinator._vip_listener.last_message_at = None
    coordinator.video_session = MagicMock() if session_active else None
    if session_active:
        coordinator.video_session.active = True
        coordinator.video_session.rtp_receiver = RtpReceiver("127.0.0.1")
        coordinator.video_session.renewal_count = 0
        coordinator.video_session.audio_enable_count = 0
        coordinator.video_session.protocol_trace = []
        coordinator.video_session.rtp_receiver.last_video_packet_at = None
    coordinator.rtsp_url = "rtsp://127.0.0.1:8557/live"
    coordinator.rtsp_server = MagicMock(backchannel_rx_count=0)

    if has_config:
        coordinator.device_config = MagicMock()
        coordinator.device_config.apt_address = "SB000006"
        coordinator.device_config.apt_subaddress = 1
        coordinator.device_config.caller_address = "SB100001"
        coordinator.device_config.doors = [
            SimpleNamespace(id=1, name="Door", is_actuator=False),
            SimpleNamespace(id=2, name="Gate", is_actuator=False),
        ]
        coordinator.device_config.cameras = [MagicMock()]
    else:
        coordinator.device_config = None

    entry = MagicMock()
    entry.runtime_data = coordinator
    entry.options = {}
    entry.data = {"host": "192.168.1.111", "port": 64100, "token": "secret_token_here"}
    return entry


class TestDiagnostics:
    @pytest.mark.asyncio
    async def test_returns_dict(self):
        entry = _make_entry()
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_redacts_token(self):
        entry = _make_entry()
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["config"].get("token") == "**REDACTED**"

    @pytest.mark.asyncio
    async def test_includes_device_config(self):
        entry = _make_entry(has_config=True)
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["device_config"]["apt_address"] == "SB000006"
        assert result["device_config"]["door_count"] == 2
        assert result["device_config"]["camera_count"] == 1

    @pytest.mark.asyncio
    async def test_device_config_none_when_not_loaded(self):
        entry = _make_entry(has_config=False)
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["device_config"] is None

    @pytest.mark.asyncio
    async def test_connection_state_connected(self):
        entry = _make_entry(connected=True)
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["connection"]["connected"] is True
        assert result["connection"]["vip_listener_active"] is True

    @pytest.mark.asyncio
    async def test_video_session_active(self):
        entry = _make_entry(session_active=True)
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["video"]["session_active"] is True

    @pytest.mark.asyncio
    async def test_video_session_inactive(self):
        entry = _make_entry(session_active=False)
        result = await async_get_config_entry_diagnostics(MagicMock(), entry)
        assert result["video"]["session_active"] is False


# ---------------------------------------------------------------------------
# repairs
# ---------------------------------------------------------------------------


class TestRepairs:
    @pytest.mark.asyncio
    async def test_auth_failed_returns_confirm_flow(self):
        flow = await async_create_fix_flow(MagicMock(), "auth_failed", None)
        # Should return a ConfirmRepairFlow (real or stub)
        assert flow is not None

    @pytest.mark.asyncio
    async def test_unknown_issue_raises_value_error(self):
        with pytest.raises(ValueError, match="Unknown issue"):
            await async_create_fix_flow(MagicMock(), "nonexistent_issue", None)


async def test_diagnostics_are_json_serializable():
    import json

    result = await async_get_config_entry_diagnostics(MagicMock(), _make_entry(session_active=True))
    assert "secret_token_here" not in json.dumps(result)
