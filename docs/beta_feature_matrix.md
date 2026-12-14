# Beta feature/source matrix

Base: Jordi-14 main `c1bda8b` (1.4.3). Beta: `beta/full-intercom-v2`, 2.0.0b1.
Exact upstream references and licenses are in [notices](../THIRD_PARTY_NOTICES.md).

| Capability missing from stable main | Beta implementation | Origin/reference | Validation |
|---|---|---|---|
| Ring-only and per-caller doorbells | event.py; separate activity events avoid false chimes | Nuno + mnestrud | event tests; physical ring pending |
| Shared panel access | camera.py, switch.py; cached stills, gated sources, passive rings | Nuno, adapted | camera/shared-panel tests; neighbor/receiver check pending |
| Two-way audio and answering | video_call.py, RTP/RTSP backchannel; two answer profiles | Danimal + cuchipandy | captured signaling/audio tests; audibility pending |
| Answer-station/native microphone | bundled card and camera capability | mnestrud + Danimal + cuchipandy | Node card tests; HTTPS browser test pending |
| Better ring snapshots | snapshot.py sampling and image entity | superkekko | snapshot tests; real image pending |
| Locks, sensors, counters and timestamps | lock.py, binary_sensor.py, sensor.py | mnestrud | entity tests; latch position explicitly unknown |
| Dedicated identity and web password | provisioning.py; setup/DHCP/reauth/reconfigure | mnestrud, extended | provisioning and flow tests; optional device provisioning pending |
| Registration recovery and ACKs | ctpp.py, vip_listener.py, coordinator leases | Danimal and maintained media forks | registration/call tests; idle-duration test pending |
| Actuator discovery/encoding | stable control discovery plus explicit module/output | existing fork + jfmlima | independent module/output wire tests |
| Bounded reads, shutdown and teardown | both transports; control operation deadlines | Jetschin + newer cores | client/transaction tests |
| Accepted/refused/uncertain completion | control.py and CTP codec; observer at single TCP reader | jfmlima MIT codec; ttmx/homebridge protocol cross-check | fake-panel tests including stale/wrong replies, wrap, displacement, disconnect |
| Shared-channel peer/TAP | configured peer selects shared CTP transaction, retaining target/output | simllll findings + structured CTP | transaction/config tests; consecutive real presses pending |
| Multi-entrance selection and door routing | calibrated select, route identification and services | reydecopas; replaces timing-only peer guess | routing/capture tests; installation calibration pending |
| Local branding | brand assets | frenck | archive/metadata check |
| Configurable extraction password | setup and reauthentication password fields | maintained core; covers comelit/admin/custom | token/flow tests |

The privacy card and stable entity identities are carried forward. Existing
entries keep compatibility door control and passive rings; new features can
be enabled separately. The branch does not silently provision a user or change
the web password during migration.

Version numbers across upstream forks are independent. Hardware-specific
claims remain tied to their documented devices and firmware. Automated tests
cannot establish physical speech, mechanical position or panel availability.
