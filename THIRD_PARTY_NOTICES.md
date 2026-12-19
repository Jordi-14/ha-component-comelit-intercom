# Third-party notices

The combined integration is distributed under GPL-3.0, continuing the original
nicolas-fricke/Jordi-14 project. Apache-2.0 and MIT source portions retain their
original license conditions. See LICENSE and LICENSE-APACHE-2.0 in the component.

The intercom core descends from antoiba86/hass-comelit-intercom-local and
mnestrud/comelit-man (Apache-2.0), with protocol research from madchicken's
comelit-client and the community. The beta adapts these pinned sources:

- [Danimal4326/comelit-man](https://github.com/Danimal4326/comelit-man/tree/06fc216aab75d2536448980fc7af1ef7904f05f5): Apache-2.0: call answer/release, registration and HA media integration.
- [cuchipandy/comelit-cuchicodex](https://github.com/cuchipandy/comelit-cuchicodex/tree/24a29b5): Apache-2.0: MT-6741W media and call handling.
- [reydecopas/comelit-man](https://github.com/reydecopas/comelit-man/tree/698e57c9fc64b1fd104ee08b2a0714cd0dc9dfe7): Apache-2.0: camera selection and route verification.
- [superkekko/comelit-man-updated](https://github.com/superkekko/comelit-man-updated/tree/ca6a5bf07e621ca389c1cd86f08847a1da09474e): Apache-2.0: snapshot frame selection.
- [jfmlima/comelit-vip](https://github.com/jfmlima/comelit-vip/tree/787d1af6699369f6282eccf478240b369a7d68ab): MIT: pure CTP packet codec.
- [frenck/ha-component-comelit-intercom](https://github.com/frenck/ha-component-comelit-intercom/tree/a99e97da47f41e105bd917bf75aac463b50f5f33): GPL-3.0: local brand assets.
- [NunoFilipeSantos/ha-component-comelit-intercom](https://github.com/NunoFilipeSantos/ha-component-comelit-intercom/tree/1ac7ff6c0e0b7e2e60089582ae535ee2d7230b84): GPL-3.0: ring-only event/shared-panel design adapted to the new core.

Media setup and parser hardening were cross-checked against:

- [mmattia09/homeassistant-comelit](https://github.com/mmattia09/homeassistant-comelit/tree/792783c6ff4df7b6b49f9d7107110258d367309b): MIT; audio activation/re-offer sequence and RTP header validation.
- [zmanuel1234/homebridge-comelit-doorbell](https://github.com/zmanuel1234/homebridge-comelit-doorbell/tree/f804271f2cf89fceab87648549282fab02e7358b): Apache-2.0; call/media semantics and audio activation sequence.
- [cuchipandy incoming-session-recovery](https://github.com/cuchipandy/comelit-cuchicodex/tree/4f1b9e8581301d90d5889e93ca67af356e447233): Apache-2.0; refusal-event guard and capture-derived regression.

The new control matcher was cross-checked against the published CTP behavior
in ttmx/comelit-vip and zmanuel1234/homebridge-comelit-doorbell, and shared
registration findings in simllll/hass-comelit-icona. The packet codec in ctp.py
is adapted from Jorge Lima's MIT implementation; its notice follows.

MIT License

Copyright (c) 2026 Jorge Lima

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

Additional capabilities were independently implemented and cross-checked against:

- [MaxRink/comelit-vip](https://github.com/MaxRink/comelit-vip/tree/14e39f6c59a8d622d6212bcb0a7fe7d1e928d23f), MIT (Jorge Lima notice above): Home Assistant Assist satellite interface and G.711-to-pipeline audio pattern.
- mmattia09/homeassistant-comelit (MIT, revision above): per-entrance camera ownership and finite ring clips.
- zmanuel1234/homebridge-comelit-doorbell (Apache-2.0, revision above): expiring next-visitor/doctor modes and empty-DATA acknowledgment semantics.

The Assist adapter does not port speaker identification or cloud People APIs.
The clip implementation uses Home Assistant's FFmpeg and media storage.

MIT notice for the referenced comelit_local contributions:

MIT License

Copyright (c) 2026 comelit_local contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.


The December 19 console/lifecycle work was independently implemented and
cross-checked against these newer references:

- [zmanuel1234/homebridge-comelit-doorbell PR 153](https://github.com/zmanuel1234/homebridge-comelit-doorbell/pull/153), head `b33f66a25bed61e47c9b8c7265d4c39daac80d65`, Apache-2.0: terminal-call deduplication, panel reopening interval, native-call door control and viewer/recovery ownership.
- [mkorpar 6741W recovery branch](https://github.com/mkorpar/hass-comelit-icona/tree/f12c6b705334c9ba7d6beeeb65b08dfbd39c2328), GPL-3.0: incoming connection ownership and acknowledgment-based native unlock. Our on-demand calling remains supported.
- [Danimal4326/comelit-man PR 11](https://github.com/Danimal4326/comelit-man/pull/11), head `03ea5b646990f14d1de0562af05c3c4997041faf`, Apache-2.0: UI/audio playback behavior and RTPC1/RTPC2 routing cross-check.
- [mmattia09 ring-video commit](https://github.com/mmattia09/homeassistant-comelit/commit/725ed2691cb3ba43a09d8f20f7117c103074231b), MIT with retained Apache-2.0 portions: busy-ring ownership, new-ring startup races and stale first-picture behavior.
