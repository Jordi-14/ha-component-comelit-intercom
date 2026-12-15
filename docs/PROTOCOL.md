# ICONA protocol implementation reference

This describes the current beta implementation. The [historical capture notes](research/PROTOCOL_NOTES_2026-12-14.md)
and [hardware findings](MT6741W.md) retain provenance and model-specific evidence;
they are not alternate runtime modes.

## Transport and channels

The ICONA connection uses TCP port 64100. Each message has an eight-byte header:
`00 06`, little-endian body length, little-endian request/channel identifier and
two zero bytes. JSON authentication/configuration messages and binary channel
traffic share this connection.

The client opens logical UAUT, UCFG, CTPP/CSPB, UDPM and RTPC channels as needed.
Device-assigned media channel identifiers are separate from logical ViP addresses
and CTP transaction connections. A channel-placeholder handles device-initiated
RTPC opens. Pending channel tasks and partially started media resources are
released on startup cancellation.

Home Assistant owns one authenticated client per config entry. The native ring
listener and a live video session hand off the CTPP reader. Matched control
subscribers receive their own connection's responses before unrelated signaling
is queued for the listener/session.

## CTP framing

`ctp.py` encodes/decodes:

| Field | Encoding |
|---|---|
| Flags | byte: SYN/data, DATA, ACK or FIN combinations |
| Version | byte `18` |
| Connection | two bytes; peer view flips bit 7 of the first byte |
| Sequence / acknowledgment | independent bytes, modulo 256 |
| Body length | big-endian uint16, excluding padding/trailer |
| Body | opcode followed by operation fields |
| Padding | zero bytes to a four-byte body boundary |
| Trailer | `ff ff ff ff`, source address (10 bytes), destination address (10 bytes) |

The integer called `timestamp` in some encoders is a packed connection/sequence/
acknowledgment word; it is not a media timestamp. REGISTER includes the header's
own 16-bit connection identifier in its body. The encoder has no fixed historic
connection ID or default timestamp.

ACKs of DATA acknowledge the received sequence plus one. Empty DATA does not
consume a sequence number; its acknowledgment preserves that sequence. These
frame-derived acknowledgments do not advance a replacement call's counters.
Retired connection traffic is acknowledged using its own connection/addresses.

## Registration and calls

`ctpp_register` performs response-driven idle registration and returns incoming
rings to their owning listener. The manual-call initialization handler shares
the explicit REGISTER encoder. The registration lease renews while idle, and
connection health/recovery is bounded.

Calls have their own connection and counters. Outbound calls target a known
entrance; a missing address is an error, never a guess at our apartment. A native
ring supplies its actual entrance/counter and starts passive video without
answering other receivers. Answer uses the hardware's captured SETUP_ACK format.
6741W and 6701W differ here; they are installation profiles rather than legacy
control strategies.

Manual 6741W audio enables voice and re-offers audio on the audio RTPC handle,
not the video handle. Voice-on and voice-off are explicit encoder operations:
voice-off is not called renewal. Similarly the audio media stop bit is an
explicit stop operation, not a refresh flag. The ordinary 6741W path sends no
selector ZERO; selector handshakes remain specific hardware operations.

One session serves matching consumers. A different entrance cannot steal it.
Generation/identity checks prevent a late release/completion/hangup from stopping
a replacement. Native call failure does not originate a substitute manual call.

## Control transactions

Every door/actuator action uses `execute_control` on the shared CTPP registration.
The operation is sent once on a distinct connection:

- Door: opcode `002d`, ten-byte target address, one-byte output.
- Actuator: opcode `0020`, one-byte module, one-byte output. The implicit module
  is 255 and has the same hardware identity as explicit module 255.

The matcher requires the responding peer connection, source/destination and the
next expected acknowledgment. A matched RELEASE (`000e`) cause 0 is accepted;
a nonzero cause is refused. ACK-only, timeout, disconnection or possible partial
write is uncertain. Cleanup closes only the transaction. An incoming call that
reuses its connection displaces the transaction and must not be closed by it.

During an unanswered native ring, an entrance release answers first. A failed
answer sends no door command. An unrelated actuator does not answer a visitor.
Visitor policy calls this same API; it has no separate wire implementation.
Protocol acceptance never establishes the physical contact/latch position.

## Media

The single RTP parser validates version, CSRCs, extensions and padding and rejects
RTCP. H.264 and G.711 media use current UDPM/RTPC identifiers. PCMU is normalized
to PCMA before RTSP/Assist fanout. Source packet timestamps/freshness are measured
before RTSP comfort silence; a persistent WebRTC audio track is not proof of
entrance audio.

The persistent RTSP server maintains monotonic output timing across calls. HA's
go2rtc session/URL supplies its authenticated native connection; there is no
fixed-port fallback. Browser microphone capture requires a secure context and
permission. Audible microphone frames yield Assist ownership; digital mute does
not.

Clips capture finite MPEG-TS, wait for an actual H.264 keyframe and remux a trimmed,
rebased MP4. Packet timestamps, rather than a stream's potentially undecodable
leading P frames, determine the video interval. AAC codec padding can extend the
container slightly beyond that interval. Cleanup/retention are bounded.

## Verification limits

Captured frames, fake-panel transactions, synthetic local FFmpeg media, current
HA API tests and scoped HA media checks validate software behavior. Physical
release, real ring/selector routing and intelligible speech require on-site
acceptance. The source-audio behavior near 90 seconds remains inconsistent;
registration keepalive, call leases and local watchdogs are different timers.
No unknown opcode or arbitrary periodic call restart is presented as a proven
fix.

See the [architecture](ARCHITECTURE.md), [test guide](beta_testing.md) and
[license/source notices](../THIRD_PARTY_NOTICES.md).
