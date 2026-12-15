"""One validated RTP parser for incoming media and the microphone backchannel."""

import struct
import pytest
from custom_components.comelit_intercom.rtp_packet import parse_rtp_packet


@pytest.mark.parametrize("count", [0, 1, 15])
@pytest.mark.parametrize("marker", [False, True])
def test_optional_fields_are_removed_without_losing_media_metadata(count, marker):
    header = struct.pack("!BBHII", 0xB0 | count, 8 | int(marker) * 128, 65535, 0x12345678, 77)
    raw = header + b"\x00" * (count * 4) + struct.pack("!HH", 0xBEDE, 1) + b"extra"[:4] + b"media" + b"\x00\x02"
    packet = parse_rtp_packet(raw)
    assert packet is not None
    assert (packet.sequence, packet.timestamp, packet.ssrc, packet.marker, packet.payload) == (
        65535,
        0x12345678,
        77,
        marker,
        b"media",
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\x80" * 11,
        b"\x40" + b"\x00" * 20,
        b"\x80\xc8" + b"\x00" * 20,
        b"\x8f\x08" + b"\x00" * 10,
        b"\xa0\x08" + b"\x00" * 11,
    ],
)
def test_invalid_or_rtcp_packets_are_rejected(raw):
    assert parse_rtp_packet(raw) is None
