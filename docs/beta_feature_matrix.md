# Beta capability matrix

The integration has one supported implementation. These capabilities are
available without feature-enable options:

| Capability | Standard implementation | Validation boundary |
|---|---|---|
| Door/actuator commands | Matched CTP connection, addresses, acknowledgment and RELEASE result; one dispatch, no uncertain retry | Fake panel/captured encoding; physical latch movement on-site |
| Events | Always-on registration/listener, ring-only doorbell, per-origin events and separate activity | Native state/dedup/renewal tests; real visitor acceptance on-site |
| Media | Shared call ownership, known entrance targets, source-audio diagnostics, mandatory voice/audio re-offer and frame-derived empty-DATA ACKs | Local packet/RTSP and HA media tests; 90-second source-audio issue remains |
| Previews | Video-only stills, viewer/recorder transfer, visible-card/tab lifecycle | Python and mocked DOM regressions |
| Entrances | Automatic entities for distinct ViP addresses; calibrated shared selectors are explicit topology | Address discovery/busy/route tests; selector hardware on-site |
| Recording | Finite HA-media MP4, keyframe timing, AAC when available, cleanup/retention | Real synthetic FFmpeg video/AAC timing plus HA sample clip |
| Assist | Standard satellite on an answered native ring, pipeline/audio ownership and bounded turns | Current HA API + fake PCM/TTS; real speech/pipeline on-site |
| Visitor access | Explicit expiring next-visitor/doctor actions, cancellation, same core transaction path | Fake callbacks only; never armed remotely |
| Onboarding | Instance-owned user or provided dedicated token; idempotent partial provisioning | Mocked web/activation flow; current beta credential kept |
| HA platform | HA 2026.12.2+, its go2rtc/stream/FFmpeg/Assist stack; clear setup failures | Current runtime, Ruff/mypy/hassfest/HACS |

Recording, preview and video-on-ring choices are user behavior policies. Hardware
profile, addresses and selector mappings describe the installation. None selects
a legacy implementation or hides a capability.

See [third-party notices](../THIRD_PARTY_NOTICES.md) for the pinned reference
implementations and their licenses, and [the test guide](beta_testing.md) for
procedures and known limits.
