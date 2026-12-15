# Architecture

One config entry owns one authenticated ICONA TCP client and one local RTSP
server. Native call, registration and control messages share the connection;
transaction matching prevents retired-call traffic or another control from
consuming a response that belongs elsewhere.

```mermaid
flowchart LR
    Entities[HA entities and actions] --> Coordinator
    Access[Expiring visitor policy] --> Coordinator
    Coordinator --> Control[Matched CTP transaction]
    Coordinator --> Calls[Call lifecycle]
    Listener[Native ring registration] --> Router
    Control --> Router
    Calls --> Router
    Router --> TCP[Shared ICONA connection]
    Calls --> RTP[Validated RTP]
    RTP --> RTSP[Local RTSP fanout]
    RTSP --> WebRTC[HA go2rtc and viewers]
    RTSP --> Clips[Finite capture and MP4 remux]
    Assist[HA Assist satellite] --> Audio[Exclusive call audio]
    Audio --> RTP
```

Controls use the same matched transaction engine for manual actions and visitor
policy. Registration identity, command connection IDs and actuator module/output
are separate concepts. ACK-only delivery is uncertain; a matched RELEASE cause
establishes panel acceptance/refusal. Physical lock position remains unknown.

A call has an owner identity and a stop generation. Consumers reuse a matching
active call; a different entrance reports busy. Native rings take priority and
never become guessed outbound calls. Consumer ownership can transfer from a
snapshot or recording to viewers, and follows a recovered session. Explicit
manual starts remain deliberate owner actions.

Every media path uses the same RTP parser. Audio is normalized to PCMA before
RTSP/Assist fanout; source freshness is measured before RTSP silence generation.
A still does not activate voice. A viewer can upgrade that existing call.

The recorder waits for an actual H.264 keyframe in a bounded capture snapshot,
records its requested interval, then uses packet timestamps to trim/rebase the
final MP4. It does not confuse undecodable leading P frames with usable video.
Its subprocesses, intermediate files, retention and call ownership are bounded.

Assist can use only an already answered native call. It does not place calls or
open doors. Audible microphone frames yield ownership back to the browser;
digital mute frames do not block an announcement. Visitor policy requires an
explicit arm action and cancels queued dispatch on Disarm/expiry/explicit Stop.
Normal native call endings retain a doctor policy while cancelling that call's
pending work.

HA's current APIs and managed services are required. There is no old-HA adapter,
phone-token selection, fixed-port go2rtc fallback, legacy door client, feature
flag matrix or migration layer. Hardware profiles and deliberate behavior
settings remain because installations and user intentions differ.
