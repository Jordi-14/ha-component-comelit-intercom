"""Diagnostics support for Comelit Intercom."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_VIDEO_QUALITY, DEFAULT_VIDEO_QUALITY
from .coordinator import ComelitLocalConfigEntry

REDACT_KEYS = {"token", "password", "turn_shared_secret"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ComelitLocalConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    video = coordinator.video_session
    receiver = video.rtp_receiver if video else None
    rtsp = coordinator.rtsp_server
    return {
        "config": async_redact_data(dict(entry.data), REDACT_KEYS),
        "device_config": (
            {
                "apt_address": coordinator.device_config.apt_address,
                "apt_subaddress": coordinator.device_config.apt_subaddress,
                "caller_address": coordinator.device_config.caller_address,
                "door_count": len(coordinator.device_config.doors),
                "door_ids": [
                    {"id": door.id, "name": door.name, "is_actuator": door.is_actuator}
                    for door in coordinator.device_config.doors
                ],
                "camera_count": len(coordinator.device_config.cameras),
            }
            if coordinator.device_config
            else None
        ),
        "connection": {
            "connected": bool(coordinator._client and coordinator._client.connected),
            "connection_lost": coordinator._connection_lost,
            "incoming_recovery": {
                "hint_pending": coordinator.incoming_recovery.pending,
                "last_action": coordinator.incoming_recovery.last_action,
            },
            "last_tcp_message_age_s": (
                round(time.monotonic() - coordinator._client.last_received_at, 2)
                if coordinator._client and coordinator._client.last_received_at is not None
                else None
            ),
            "channels": coordinator._client.channel_diagnostics if coordinator._client else {},
            "protocol_trace": coordinator._client.protocol_trace if coordinator._client else [],
            "unrouted_binary_frames": coordinator._client.unrouted_binary_frames if coordinator._client else 0,
            "vip_listener_active": bool(coordinator._vip_listener and coordinator._vip_listener.is_running),
            "last_vip_message_age_s": (
                round(time.monotonic() - coordinator._vip_listener.last_message_at, 2)
                if coordinator._vip_listener and coordinator._vip_listener.last_message_at is not None
                else None
            ),
            "last_push_probe_age_s": (
                round(time.monotonic() - coordinator._last_push_probe_at, 2)
                if coordinator._last_push_probe_at is not None
                else None
            ),
            "media_recovery_attempts": len(coordinator._media_recovery_attempts),
        },
        "capabilities": {
            "native_entrance_count": len(coordinator.device_config.entrances) if coordinator.device_config else 0,
            "clip_active": coordinator.clip_recorder.active,
            "clip_result": coordinator.clip_recorder.last_result,
            "clip_duration_s": coordinator.clip_recorder.last_duration,
            "clip_audio_included": coordinator.clip_recorder.last_audio_included,
            "visitor_access_mode": coordinator.visitor_access.mode
            if time.monotonic() < coordinator.visitor_access.expires_at
            else "off",
            "visitor_access_result": coordinator.visitor_access.last_result,
            "selector_phase": getattr(coordinator, "_selector_phase", "idle"),
            "selector_probe_results": getattr(coordinator, "_selector_probe_results", []),
            "consumer_failed_starts": len(getattr(coordinator, "_consumer_failures", [])),
        },
        "video": {
            "requested_quality": entry.options.get(CONF_VIDEO_QUALITY, DEFAULT_VIDEO_QUALITY),
            "received_dimensions": receiver.video_dimensions if receiver else None,
            "video_rx_packets": receiver.video_packet_count if receiver else 0,
            "last_video_packet_age_s": (
                round(time.monotonic() - receiver.last_video_packet_at, 2)
                if receiver and receiver.last_video_packet_at is not None
                else None
            ),
            "audio_rx_packets": receiver._audio_packet_count if receiver else 0,
            "last_audio_packet_age_s": (
                round(time.monotonic() - receiver.last_audio_packet_at, 2)
                if receiver and receiver.last_audio_packet_at is not None
                else None
            ),
            "audio_ssrc": receiver.audio_ssrc if receiver else None,
            "audio_lost_packets": receiver.audio_lost_packets if receiver else 0,
            "audio_duplicate_packets": receiver.audio_duplicate_packets if receiver else 0,
            "audio_reordered_packets": receiver.audio_reordered_packets if receiver else 0,
            "raw_udp_packets": receiver.raw_udp_packets if receiver else 0,
            "raw_tcp_packets": receiver.raw_tcp_packets if receiver else 0,
            "discarded_udp_packets": receiver.discarded_udp_packets if receiver else 0,
            "invalid_rtp_packets": receiver.invalid_rtp_packets if receiver else 0,
            "media_handles": dict(receiver.media_handles) if receiver else {},
            "discarded_handles": dict(receiver.discarded_handles) if receiver else {},
            "renewals": video.renewal_count if video else 0,
            "audio_enables": video.audio_enable_count if video else 0,
            "protocol_trace": video.protocol_trace if video else [],
            "mic_rx_packets": rtsp.backchannel_rx_count if rtsp else 0,
            "mic_tx_frames": receiver.audio_tx_real_count if receiver else 0,
            "silence_tx_frames": receiver.audio_tx_silence_count if receiver else 0,
            "session_active": bool(coordinator.video_session and coordinator.video_session.active),
            "rtsp_url": coordinator.rtsp_url,
            "rtsp_server_running": coordinator.rtsp_server is not None,
        },
    }
