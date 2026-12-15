"""Wire protocol: header encoding/decoding, message types, serialization."""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, cast

from .const import VIDEO_FPS, VIDEO_HEIGHT, VIDEO_WIDTH

HEADER_SIZE = 8  # Fixed header size: magic(2) + length(2) + request_id(2) + padding(2)
HEADER_MAGIC = b"\x00\x06"  # All messages start with these magic bytes
ICONA_BRIDGE_PORT = 64100  # TCP port for ICONA Bridge protocol
NULL = b"\x00"

# CTPP init message magic byte sequences (from PCAP analysis)
_CTPP_INIT_FLAGS1 = bytes([0x00, 0x11])
_CTPP_INIT_FLAGS2 = bytes([0x00, 0x40])
_CTPP_INIT_CAPABILITY = bytes([0x18, 0xC2])  # protocol constant (PCAP-verified; echoed by device in renewals)
_CTPP_INIT_SEPARATOR = bytes([0x10, 0x0E])
_CTPP_INIT_ZERO_PAD = bytes([0x00, 0x00, 0x00, 0x00])
_CTPP_ADDR_WILDCARD = bytes([0xFF, 0xFF, 0xFF, 0xFF])
_CTPP_LEGACY_TS = bytes([0x5C, 0x8B, 0x2B, 0x73])  # hardcoded timestamp for door open flow


class MessageType(IntEnum):
    """Binary message type constants."""

    COMMAND = 0xABCD
    END = 0x01EF
    OPEN_DOOR_INIT = 0x18C0
    OPEN_DOOR = 0x1800
    OPEN_DOOR_CONFIRM = 0x1820


def advance_call_sequence(counter: int) -> int:
    """Advance CTP seq modulo 256 without carrying into the independent ACK."""
    return (counter & 0xFF00FFFF) | ((((counter >> 16) + 1) & 0xFF) << 16)


def encode_header(body_length: int, request_id: int = 0) -> bytes:
    """Encode an 8-byte ICONA Bridge packet header.

    Format: [0x00 0x06] [body_length LE uint16] [request_id LE uint16] [0x00 0x00]
    """
    header = bytearray(HEADER_SIZE)
    header[0:2] = HEADER_MAGIC
    header[2:4] = struct.pack("<H", body_length)  # '<H' = little-endian unsigned short
    header[4:6] = struct.pack("<H", request_id)
    header[6:8] = b"\x00\x00"  # Required padding
    return bytes(header)


def decode_header(data: bytes) -> tuple[int, int]:
    """Decode an 8-byte header. Returns (body_length, request_id)."""
    if len(data) < HEADER_SIZE:
        raise ValueError(f"Header too short: {len(data)} bytes")
    body_length = struct.unpack_from("<H", data, 2)[0]
    request_id = struct.unpack_from("<H", data, 4)[0]
    return body_length, request_id


def encode_json_message(msg: dict[str, Any], request_id: int) -> bytes:
    """Encode a JSON message with header. Uses compact JSON (no spaces)."""
    body = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    return encode_header(len(body), request_id) + body


def decode_json_body(body: bytes) -> dict[str, Any]:
    """Decode a JSON body."""
    return cast("dict[str, Any]", json.loads(body.decode("utf-8")))


def _null_terminated(s: str) -> bytes:
    """Encode a string as null-terminated ASCII bytes."""
    return s.encode("ascii") + NULL


def encode_channel_open(
    channel_name: str,
    channel_type_id: int,
    sequence: int,
    request_id: int,
    extra_data: str | None = None,
    trailing_byte: int = 0,
) -> bytes:
    """Encode a COMMAND (channel open) binary packet.

    Body layout (PCAP-verified):
      [MessageType.COMMAND as LE uint16] [sequence as LE uint16]
      [channel_type_id as LE uint32]
      [channel_name as ASCII (no null)]
      [request_id as LE uint16] [trailing_byte]
      [optional: 0x00 pad byte, extra_data length+1 as LE uint32, extra_data null-terminated]

    The 0x00 pad byte before extra_data is required by the device. Without it,
    extra_data lands at the wrong offset and the device ignores CTPP messages.
    Both PCAP and old (accidentally correct) code placed extra_data at body[20].
    """
    body = bytearray()
    body += struct.pack("<HH", MessageType.COMMAND, sequence)
    body += struct.pack("<I", channel_type_id)
    body += channel_name.encode("ascii")
    body += struct.pack("<H", request_id)
    body += bytes([trailing_byte])
    if extra_data:
        body += b"\x00"  # pad byte (PCAP-verified: present before extra_len)
        extra_bytes = extra_data.encode("ascii")
        body += struct.pack("<I", len(extra_bytes) + 1)
        body += extra_bytes + NULL
    return encode_header(len(body), 0) + body


def encode_channel_open_response(request_id: int) -> bytes:
    """Encode a COMMAND response to a device-initiated channel open.

    From PCAP: when the device opens a channel (e.g., RTPC after video config),
    the phone responds with a COMMAND response mirroring the device's request_id.

    Body: [0xABCD LE16] [seq=2 LE16] [0x04000000] [request_id LE16] [0x0000]
    """
    body = bytearray()
    body += struct.pack("<HH", MessageType.COMMAND, 2)  # seq=2
    body += struct.pack("<I", 4)
    body += struct.pack("<H", request_id)
    body += b"\x00\x00"
    return encode_header(len(body), 0) + bytes(body)


def encode_channel_close(sequence: int, server_channel_id: int = 0) -> bytes:
    """Encode an END (channel close) binary packet.

    server_channel_id: the device-assigned ID for the channel to close.
    Included as request_id in the header so the device can identify which
    channel is being closed and release its associated session state.
    """
    body = struct.pack("<H", MessageType.END) + struct.pack("<H", sequence)
    return encode_header(len(body), server_channel_id) + bytes(body)


def encode_media_end(server_channel_id: int, *, response: bool = False) -> bytes:
    """Close a media/control channel using the app's request-id-zero END format."""
    body = struct.pack("<HHIH", MessageType.END, 4 if response else 3, 4 if response else 2, server_channel_id)
    if response:
        body += b"\x00\x00"
    return encode_header(len(body), 0) + body


def parse_command_response(body: bytes) -> tuple[int, int, int]:
    """Parse a COMMAND response body.

    Returns (message_type, sequence, server_channel_id).
    """
    msg_type = struct.unpack_from("<H", body, 0)[0]
    seq = struct.unpack_from("<H", body, 2)[0]
    server_channel_id = 0
    if len(body) >= 10:
        server_channel_id = struct.unpack_from("<H", body, 8)[0]
    return msg_type, seq, server_channel_id


def is_json_body(body: bytes) -> bool:
    """Check if a response body is JSON (starts with '{')."""
    return len(body) > 0 and body[0:1] == b"{"


# --- Door open binary payloads ---


def ack_word(device_ts: int) -> int:
    """Return the LE32 word for our ACK of a device CTP frame.

    The 4 bytes after the prefix are [conn0, conn1, seq, ack].  An ACK flips
    the top bit of conn0 (the peer's view of the same connection), echoes the
    device's ack as our seq, and acknowledges the device's seq + 1.

    Unlike ``init_ts + RENEWAL_ACK_INCREMENT`` this tracks the device's own
    counters, so it stays valid for every periodic renewal check — not just the
    first one after the init.  Matches the CTP framing used by
    homebridge-comelit-doorbell (Apache-2.0), which keeps rings flowing on the
    same 6701W/6741W firmware.
    """
    c0 = (device_ts & 0xFF) ^ 0x80
    c1 = (device_ts >> 8) & 0xFF
    seq = (device_ts >> 16) & 0xFF
    ack = (device_ts >> 24) & 0xFF
    return c0 | (c1 << 8) | (ack << 16) | (((seq + 1) & 0xFF) << 24)


def fin_word(device_ts: int) -> int:
    """Like ack_word, for answering a device FIN with a FIN (seq not advanced)."""
    c0 = (device_ts & 0xFF) ^ 0x80
    c1 = (device_ts >> 8) & 0xFF
    seq = (device_ts >> 16) & 0xFF
    ack = (device_ts >> 24) & 0xFF
    return c0 | (c1 << 8) | (ack << 16) | (seq << 24)


def encode_ctpp_init(
    apt_address: str,
    apt_subaddress: int,
    timestamp: int | None = None,
    local_id: int | None = None,
) -> bytes:
    """Encode the CTPP channel init message (Phase A of door open).

    Sent after opening the CTPP channel. The timestamp fills bytes 2-5 and
    must be reused in subsequent ACKs so the device can match them to this
    init (bytes 2-3 act as a "session ID" that must stay consistent).

    The body is a CTP REGISTER (opcode 0x0040) followed by the 16-bit local
    connection id.  ``local_id=None`` keeps the historic fixed 0x18C2 used by
    the door/video flows; the VIP registration passes the header's own
    connection id (``timestamp & 0xFFFF``) so both fields agree.
    """
    addr_with_sub = f"{apt_address}{apt_subaddress}"
    buf = bytearray()
    buf += struct.pack("<H", 0x18C0)
    if timestamp is not None:
        buf += struct.pack("<I", timestamp)
    else:
        buf += _CTPP_LEGACY_TS
    buf += _CTPP_INIT_FLAGS1
    buf += _CTPP_INIT_FLAGS2
    buf += struct.pack("<H", local_id & 0xFFFF) if local_id is not None else _CTPP_INIT_CAPABILITY
    buf += _null_terminated(addr_with_sub)
    buf += _CTPP_INIT_SEPARATOR
    buf += _CTPP_INIT_ZERO_PAD
    buf += _CTPP_ADDR_WILDCARD
    buf += _null_terminated(addr_with_sub)
    buf += _null_terminated(apt_address)
    buf += b"\x00"
    return bytes(buf)


def encode_open_door(
    msg_type: MessageType,
    source_address: str,
    door_apt_address: str,
) -> bytes:
    """Encode an OPEN_DOOR or OPEN_DOOR_CONFIRM message (Phase B/D).

    ``source_address`` is the sender's registered ViP address (apt-address +
    apt-subaddress) — the same field the Android app fills with its own
    address in the PCAP-verified in-call door open (see
    ``encode_door_open_during_video``).
    """
    buf = bytearray()
    buf += struct.pack("<H", msg_type)
    buf += bytes([0x5C, 0x8B])
    buf += bytes([0x2C, 0x74, 0x00, 0x00])
    buf += bytes([0xFF, 0xFF, 0xFF, 0xFF])
    buf += _null_terminated(source_address)
    buf += _null_terminated(door_apt_address)
    buf += b"\x00"
    return bytes(buf)


def encode_door_init(
    source_address: str,
    output_index: int,
    door_apt_address: str,
) -> bytes:
    """Encode the door-specific init message (Phase C of door open).

    The relay is selected by the explicit ``output_index`` field; the address
    pair is sender (``source_address``, apt-address + apt-subaddress) then
    door.  Using apt-address + output-index as the sender only works where
    the two coincide — other firmware silently drops frames from an address
    that has no registration.
    """
    buf = bytearray()
    buf += bytes([0xC0, 0x18, 0x70, 0xAB])
    buf += bytes([0x29, 0x9F, 0x00, 0x0D])
    buf += bytes([0x00, 0x2D])
    buf += _null_terminated(door_apt_address)
    buf += b"\x00"
    buf += struct.pack("<I", output_index)
    buf += bytes([0xFF, 0xFF, 0xFF, 0xFF])
    buf += _null_terminated(source_address)
    buf += _null_terminated(door_apt_address)
    buf += b"\x00"
    return bytes(buf)


def encode_actuator_init(
    apt_address: str,
    output_index: int,
    actuator_apt_address: str,
    module_index: int = 255,
) -> bytes:
    """Encode actuator init message (alternative door type)."""
    buf = bytearray()
    buf += bytes([0xC0, 0x18, 0x45, 0xBE])
    buf += bytes([0x8F, 0x5C, 0x00, 0x04])
    if not 0 <= module_index <= 255 or not 0 <= output_index <= 255:
        raise ValueError("Actuator module and output must fit in one byte")
    buf += bytes([0x00, 0x20, module_index, output_index])
    buf += bytes([0xFF, 0xFF, 0xFF, 0xFF])
    buf += _null_terminated(f"{apt_address}{output_index}")
    buf += _null_terminated(actuator_apt_address)
    buf += b"\x00"
    return bytes(buf)


def encode_actuator_open(
    apt_address: str,
    output_index: int,
    actuator_apt_address: str,
    confirm: bool = False,
) -> bytes:
    """Encode actuator open/confirm message."""
    buf = bytearray()
    buf += bytes([0x20 if confirm else 0x00, 0x18, 0x45, 0xBE])
    buf += bytes([0x8F, 0x5C, 0x00, 0x04])
    buf += bytes([0xFF, 0xFF, 0xFF, 0xFF])
    buf += _null_terminated(f"{apt_address}{output_index}")
    buf += _null_terminated(actuator_apt_address)
    buf += b"\x00"
    return bytes(buf)


# --- Video call binary payloads ---

# Action codes used in CTPP video signaling messages
ACTION_CALL_INIT = 0x0028
ACTION_CODEC_NEG = 0x0008
ACTION_RTPC_LINK = 0x000A
ACTION_VIDEO_CONFIG = 0x001A
ACTION_PEER = 0x0070  # "accept call" / peer (answer sequence msg 1)
ACTION_CONFIG_ACK = 0x000E  # supplemental config ACK (answer sequence msg 2)
ACTION_HANGUP = 0x002D  # '-' = hangup
ACTION_DOOR_OPEN = 0x000D  # door open on active video CTPP channel (PCAP-verified)
ACTION_CALL_ACCEPTED = 0x0002  # device→app on outbound; app→device on inbound answer
ACTION_RTPC2_READY = 0x0003  # sent by app after RTPC2 opens on inbound answer (PCAP-verified)
ACTION_CALL_RELEASE = 0x000E  # app→device end-call on the active CTPP channel
ACTION_STOP_MEDIA = 0x0011  # stop audio/video media on the active call
MEDIA_CTRL_AUDIO = 8009
MEDIA_CTRL_VIDEO = 8010


def _build_ctpp_video_msg(
    prefix: int,
    timestamp: int,
    action: int,
    flags: int,
    caller: str,
    callee: str,
    extra: bytes = b"",
) -> bytes:
    """Build a CTPP video signaling binary message.

    Common structure:
      [prefix LE uint16] [timestamp LE uint32] [action BE uint16] [flags BE uint16]
      [extra bytes] [0xFFFFFFFF] [caller\\0] [callee\\0\\0]
    """
    buf = bytearray()
    buf += struct.pack("<H", prefix)
    buf += struct.pack("<I", timestamp)
    buf += struct.pack(">H", action)
    buf += struct.pack(">H", flags)
    buf += extra
    buf += b"\xff\xff\xff\xff"
    buf += _null_terminated(caller)
    buf += callee.encode("ascii") + b"\x00\x00"
    return bytes(buf)


def encode_call_init(caller: str, callee: str, timestamp: int) -> bytes:
    """Encode call initiation message (c018 prefix, action 0x0028).

    From PCAP the call init has a larger format with addresses before and
    after the separator, plus an "II" codec marker.
    """
    buf = bytearray()
    buf += struct.pack("<H", 0x18C0)
    buf += struct.pack("<I", timestamp)
    buf += struct.pack(">H", ACTION_CALL_INIT)
    buf += struct.pack(">H", 0x0001)
    buf += caller.encode("ascii") + b"\x00"
    buf += callee.encode("ascii") + b"\x00\x00"
    # 6-byte session block (flag + random session ID)
    buf += bytes([0x01, 0x20])
    buf += struct.pack("<I", timestamp ^ 0xC0D31185)
    buf += caller.encode("ascii") + b"\x00"
    buf += b"II"
    buf += b"\xff\xff\xff\xff"
    buf += caller.encode("ascii") + b"\x00"
    buf += callee.encode("ascii") + b"\x00\x00"
    return bytes(buf)


def encode_call_ack(caller: str, callee: str, timestamp: int, codec_param: int = 0x27) -> bytes:
    """Encode codec negotiation / call ack (4018 prefix, action 0x0008).

    Sent after receiving initial call responses.
    Extra bytes: 0x49='I' codec marker, 0x00, codec_param, padding.
    codec_param: 0x27 in MT-6741W manual and real incoming captures.
    An older incoming reference used 0x07; the direction alone does not
    determine these capability flags.
    """
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=ACTION_CODEC_NEG,
        flags=0x0003,
        caller=caller,
        callee=callee,
        extra=bytes([0x49, 0x00, codec_param, 0x00, 0x00, 0x00]),
    )


def encode_video_stop(
    caller: str,
    callee: str,
    rtpc2_req_id: int,
    timestamp: int,
    *,
    prefix: int = 0x1840,
) -> bytes:
    """Clear video parameters during the captured manual-view hangup sequence."""
    return _build_ctpp_video_msg(
        prefix=prefix,
        timestamp=timestamp,
        action=ACTION_VIDEO_CONFIG,
        flags=0x0011,
        caller=caller,
        callee=callee,
        extra=b"\x94\x02\x00\x00\x00\x00" + struct.pack("<H", rtpc2_req_id) + bytes(18),
    )


def encode_call_end(caller: str, callee: str, timestamp: int) -> bytes:
    """End manual viewing/audio using the MT-6741W app's captured hangup."""
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=0x0003,
        flags=0x000E,
        caller=caller,
        callee=callee,
        extra=b"\x00\x00",
    )


def encode_call_release(
    our_addr: str,
    entrance_addr: str,
    call_counter: int,
) -> bytes:
    """Encode RELEASE / end-call from our side on the active video CTPP channel.

    Byte-verified against test_switch_cam.py ``end_call()`` (mk_tap framing):

      [LE16 0x1840] [LE32 counter] [BE16 plen=3] [00 0E 00] [pad 1]
      [4x 0xFF] [dst = our_addr x10] [src = entrance_addr x10]

    This is the message the official app uses to end a manual view. The
    device only leaves the call state machine and advances the physical
    camera/door selector relay on the next call_init when the previous call
    was ended this way.
    """
    buf = bytearray()
    buf += struct.pack("<H", 0x1840)
    buf += struct.pack("<I", call_counter)
    buf += struct.pack(">H", 3)  # payload length
    buf += struct.pack(">H", ACTION_CALL_RELEASE)  # 00 0E
    buf += b"\x00"  # action terminator
    buf += b"\x00"  # pad payload to a 4-byte multiple
    buf += b"\xff\xff\xff\xff"
    buf += our_addr.encode("ascii").ljust(10, b"\x00")[:10]
    buf += entrance_addr.encode("ascii").ljust(10, b"\x00")[:10]
    return bytes(buf)


def encode_stop_media_during_video(
    our_addr: str,
    entrance_addr: str,
    call_counter: int,
    *,
    video: bool,
) -> bytes:
    """Encode stop-audio / stop-video on the active video CTPP channel.

    Byte-verified against test_switch_cam.py ``end_call()``:

      audio: [LE16 0x1840] [LE32 counter] [BE16 plen=10]
             [00 11] [98 02] [LE32 0] [LE16 8009]
      video: [LE16 0x1860] [LE32 counter] [BE16 plen=10]
             [00 11] [94 02] [LE32 0] [LE16 8010]

    Trailer matches mk_tap: separator + dst (our addr) + src (entrance).
    """
    buf = bytearray()
    buf += struct.pack("<H", 0x1860 if video else 0x1840)
    buf += struct.pack("<I", call_counter)
    buf += struct.pack(">H", 10)  # payload length
    buf += struct.pack(">H", ACTION_STOP_MEDIA)  # 00 11
    buf += bytes((0x94, 0x02) if video else (0x98, 0x02))
    buf += struct.pack("<I", 0)
    buf += struct.pack("<H", MEDIA_CTRL_VIDEO if video else MEDIA_CTRL_AUDIO)
    # mk_tap pads the payload to a 4-byte multiple before the separator.
    buf += b"\x00\x00"
    buf += b"\xff\xff\xff\xff"
    buf += our_addr.encode("ascii").ljust(10, b"\x00")[:10]
    buf += entrance_addr.encode("ascii").ljust(10, b"\x00")[:10]
    return bytes(buf)


def encode_rtpc_link(caller: str, callee: str, rtpc_req_id: int, timestamp: int, refresh: bool = False) -> bytes:
    """Encode RTPC link message (4018 prefix, action 0x000A).

    Links an RTPC channel to the active call.
    Extra: [first_byte 0x02] [4 zeros] [rtpc_req_id LE16] [2 zeros]

    When refresh=True (re-establishment after CALL_END), first_byte is 0x98
    instead of 0x18 (bit 7 set, PCAP-verified).
    """
    extra = bytearray()
    extra += bytes([0x98 if refresh else 0x18, 0x02, 0x00, 0x00, 0x00, 0x00])
    extra += struct.pack("<H", rtpc_req_id)
    extra += bytes([0x00, 0x00])
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=ACTION_RTPC_LINK,
        flags=0x0011,
        caller=caller,
        callee=callee,
        extra=bytes(extra),
    )


def encode_video_config(
    caller: str,
    callee: str,
    rtpc2_req_id: int,
    timestamp: int,
    width: int = VIDEO_WIDTH,
    height: int = VIDEO_HEIGHT,
    fps: int = VIDEO_FPS,
    secondary_width: int = 320,
    secondary_height: int = 240,
    bitrate_kbps: int = 192,
) -> bytes:
    """Encode video config trigger (4018 prefix, action 0x001A).

    This is the final message that triggers the device to start UDP video.
    Extra: [0x14 0x32] [4 zeros] [rtpc2_req_id LE16] [0xFFFF] [4 zeros]
           [width LE16] [height LE16] [secondary_width LE16] [secondary_height LE16] [fps LE16] [2 zeros]
    """
    extra = bytearray()
    extra += bytes([0x14, 0x32, 0x00, 0x00, 0x00, 0x00])
    extra += struct.pack("<H", rtpc2_req_id)
    extra += b"\xff\xff" + struct.pack("<I", bitrate_kbps)
    extra += struct.pack("<H", width)
    extra += struct.pack("<H", height)
    # Captured legacy calls use 320x240. The app's HD profile sets both
    # advertised resolution bounds to 1024x608 (MT-6741W screenshot).
    extra += struct.pack("<H", secondary_width)
    extra += struct.pack("<H", secondary_height)
    extra += struct.pack("<H", fps)
    extra += bytes([0x00, 0x00])
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=ACTION_VIDEO_CONFIG,
        flags=0x0011,
        caller=caller,
        callee=callee,
        extra=bytes(extra),
    )


def encode_call_response_ack(caller: str, callee: str, timestamp: int, prefix: int = 0x1800) -> bytes:
    """Encode an ACK for a device call response.

    From PCAP: ACK messages (0x1800/0x1820 prefix) use a shorter format
    WITHOUT the flags field:
      [prefix LE16] [timestamp LE32] [action=0x0000 BE16]
      [0xFFFFFFFF] [caller\\0] [callee\\0\\0]
    """
    buf = bytearray()
    buf += struct.pack("<H", prefix)
    buf += struct.pack("<I", timestamp)
    buf += struct.pack(">H", 0x0000)  # action = 0
    buf += b"\xff\xff\xff\xff"
    buf += _null_terminated(caller)
    buf += callee.encode("ascii") + b"\x00\x00"
    return bytes(buf)


def encode_answer_peer(
    caller: str,
    callee: str,
    timestamp: int,
    renewal: bool = False,
    inbound: bool = False,
    extended: bool = False,
) -> bytes:
    """Encode peer/accept message (action 0x70).

    Wire format (PCAP2-verified for both outbound and inbound):
      [prefix LE16] [timestamp LE32] [inner_len BE16] [0x0070 BE16]
      [caller\\0] [flag 0x01 0x00] [0x0000 if inbound] [0xFFFFFFFF]
      [caller\\0] [callee\\0\\0]

    Legacy outbound: callee=entrance_addr, no extra padding before separator.
    MT-6741W manual-view audio: callee=entrance_addr, extended=True adds
    the same two padding bytes as inbound (2026-10-28 app capture).
    Inbound:  callee=our_base_addr, extra 0x0000 padding before separator.
    Both formats include caller after the separator.

    Initial call: prefix=0x1840, flag=0x01
    Renewal:      prefix=0x1860, flag=0x00
    """
    prefix = 0x1860 if renewal else 0x1840
    flag = b"\x00\x00" if renewal else b"\x01\x00"
    inner_payload = caller.encode("ascii") + b"\x00" + flag
    buf = bytearray()
    buf += struct.pack("<H", prefix)
    buf += struct.pack("<I", timestamp)
    buf += struct.pack(">H", 2 + len(inner_payload))  # inner_len = action(2) + payload
    buf += struct.pack(">H", ACTION_PEER)  # 0x0070
    buf += inner_payload
    if inbound or extended:
        buf += b"\x00\x00"  # extra padding before separator (PCAP2-verified)
    buf += b"\xff\xff\xff\xff"
    buf += _null_terminated(caller)
    buf += callee.encode("ascii") + b"\x00\x00"
    return bytes(buf)


def encode_rtpc2_ready(caller: str, callee: str, timestamp: int) -> bytes:
    """Encode RTPC2-ready message (0x1840/0x0003, flags=0x000A).

    Sent immediately after RTPC2 opens on inbound answer calls. From PCAP:
    extra=b"\\x00\\x00". Purpose unknown; required by device to proceed.
    """
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=ACTION_RTPC2_READY,
        flags=0x000A,
        caller=caller,
        callee=callee,
        extra=b"\x00\x00",
    )


def encode_setup_ack(caller: str, callee: str, timestamp: int) -> bytes:
    """Encode the answer to an incoming call: CTP SETUP_ACK ``000c000000000000``.

    Byte-identical to what homebridge-comelit-doorbell (and the Comelit app's
    flow it mirrors) sends on the ring's connection, which a 6701W (fw 2.4.3)
    accepts — captured 2026-11-24: after it the panel sends its audio media
    request and VOICESTATUS, other receivers get RELEASE cause 10, and an
    in-call OPEN_DOOR then trips the gate.  The older 2-byte ``000c``
    (encode_call_accepted) preceded by VOICESTATUS was never accepted there.
    """
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=0x0008,  # body length
        flags=0x000C,  # opcode SETUP_ACK
        caller=caller,
        callee=callee,
        extra=b"\x00" * 6,
    )


def encode_call_accepted(caller: str, callee: str, timestamp: int) -> bytes:
    """Encode call-accepted message sent TO the device on inbound answer.

    On inbound calls the roles are reversed: the app sends ACTION_CALL_ACCEPTED
    (0x1840/0x0002, flags=0x000C) to the device instead of waiting to receive it.
    PCAP2-verified extra=b"\\x00\\x00" (4 total FF bytes = separator only).
    Sent after the PEER message.
    """
    return _build_ctpp_video_msg(
        prefix=0x1840,
        timestamp=timestamp,
        action=ACTION_CALL_ACCEPTED,
        flags=0x000C,
        caller=caller,
        callee=callee,
        extra=b"\x00\x00",
    )


def encode_door_open_during_video(
    our_addr: str,
    entrance_addr: str,
    call_counter: int,
    relay_index: int,
    *,
    callee: str | None = None,
) -> bytes:
    """Encode a door open command for use on an active video CTPP channel.

    PCAP-verified (camera_feed_with_open_door_local.pcap): during video the
    Android app sends a SINGLE 0x1840/0x000D message on the existing video
    CTPP channel — no separate channel open, no 6-step sequence.

    Body structure (48 bytes):
      [LE16 0x1840] [LE32 counter] [BE16 0x000D] [BE16 0x002D]
      [entrance_addr padded to 10] [LE32 relay_index] [4x 0xFF]
      [our_addr padded to 10] [callee padded to 10]

    The callee is the entrance for a call we started (manual viewing), but our
    apartment base address during an incoming call — per an official-app
    capture of an in-call open on an answered ring (cuchipandy/comelit-cuchicodex,
    Apache-2.0).

    relay_index: the door's output_index from the device config (PCAP shows 1
    for the only door on that device; use door.output_index for our device).
    """
    our_b = our_addr.encode("ascii").ljust(10, b"\x00")[:10]
    entr_b = entrance_addr.encode("ascii").ljust(10, b"\x00")[:10]
    buf = bytearray()
    buf += struct.pack("<H", 0x1840)
    buf += struct.pack("<I", call_counter)
    buf += struct.pack(">H", ACTION_DOOR_OPEN)
    buf += struct.pack(">H", 0x002D)
    buf += entr_b
    buf += struct.pack("<I", relay_index)
    buf += b"\xff\xff\xff\xff"
    buf += our_b
    buf += callee.encode("ascii").ljust(10, b"\x00")[:10] if callee is not None else entr_b
    return bytes(buf)


@dataclass
class RtpHeader:
    """Parsed RTP header fields."""

    version: int
    padding: bool
    extension: bool
    csrc_count: int
    marker: bool
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int


def decode_rtp_header(data: bytes) -> tuple[RtpHeader, bytes]:
    """Parse ICONA header + RTP header from a UDP video packet.

    Strips the 8-byte ICONA header, parses 12-byte RTP header,
    returns (RtpHeader, payload).
    """
    if len(data) < HEADER_SIZE + 12:
        raise ValueError(f"Packet too short for ICONA+RTP: {len(data)} bytes")

    # Skip ICONA 8-byte header
    rtp_data = data[HEADER_SIZE:]

    byte0 = rtp_data[0]
    byte1 = rtp_data[1]
    header = RtpHeader(
        version=(byte0 >> 6) & 0x03,
        padding=bool((byte0 >> 5) & 0x01),
        extension=bool((byte0 >> 4) & 0x01),
        csrc_count=byte0 & 0x0F,
        marker=bool((byte1 >> 7) & 0x01),
        payload_type=byte1 & 0x7F,
        sequence=struct.unpack(">H", rtp_data[2:4])[0],
        timestamp=struct.unpack(">I", rtp_data[4:8])[0],
        ssrc=struct.unpack(">I", rtp_data[8:12])[0],
    )

    payload = rtp_data[12:]
    return header, payload
