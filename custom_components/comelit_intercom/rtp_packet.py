"""Validated RTP headers, shared by incoming audio and video paths."""

from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RtpPacket:
    """An RTP packet with all optional header fields removed from its payload."""

    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    marker: bool
    payload: bytes


def parse_rtp_packet(raw: bytes) -> RtpPacket | None:
    """Validate RTP v2, including CSRCs, extensions and trailing padding."""
    if len(raw) < 12 or raw[0] >> 6 != 2 or 192 <= raw[1] <= 223:
        return None  # RTCP is not audio/video RTP.
    offset = 12 + 4 * (raw[0] & 15)
    if offset > len(raw):
        return None
    if raw[0] & 0x10:
        if offset + 4 > len(raw):
            return None
        offset += 4 + 4 * struct.unpack_from("!H", raw, offset + 2)[0]
        if offset > len(raw):
            return None
    end = len(raw)
    if raw[0] & 0x20:
        padding = raw[-1]
        if padding == 0 or padding > end - offset:
            return None
        end -= padding
    if offset >= end:
        return None
    sequence, timestamp, ssrc = struct.unpack_from("!HII", raw, 2)
    return RtpPacket(raw[1] & 127, sequence, timestamp, ssrc, bool(raw[1] & 128), raw[offset:end])
