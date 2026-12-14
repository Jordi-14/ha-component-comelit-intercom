# Beta validation — 14 December 2026

Version: 2.0.0b1; branch: beta/full-intercom-v2; base: main c1bda8b.
Environment: CPython 3.14.7, Home Assistant 2026.12.2.

| Check | Result |
|---|---|
| Complete Python suite, hardware environment unset | 1,335 passed; 9 physical-device tests skipped |
| Browser answer-station tests | 8 passed |
| Ruff lint and formatting | Passed |
| Strict mypy | Passed across 43 source modules |
| Dashboard JavaScript syntax | Passed |
| Manifest/translation JSON and diff whitespace | Passed |

New fake-panel tests cover matched acceptance/refusal, wrong/stale replies,
sequence wrap, ACK-only uncertainty, disconnect, displacement, channel close,
ACK-write failure and actuator module/output variation. Upgrade tests cover
stable existing control identities, retained credentials/options, passive
rings, shared-panel access and bounded nested backup decompression.

Physical video, speech, control, other receivers and panel occupancy remain
for the staged [test guide](beta_testing.md). This validation did not install
the beta on HA or send an intercom control command. CI also runs Hassfest;
its remote result is separate from the local checks recorded here.
