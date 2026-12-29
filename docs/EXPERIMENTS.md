# Fractalpus Experiments & Benchmark Index

This document indexes Fractalpus's evaluation, benchmark, and experiment surfaces with explicit **Honesty Ladder** framing. Historical wave scoreboards have been removed from the root [`README.md`](../README.md) so the landing page stays current and concise.

## Honesty Ladder Framing

Every result is reported under its exact evidence tier:

- **`LIVE_VERIFIED`** — Verified against a live runtime, real subprocess/binary, or live hosted API call with attached command receipts.
- **`UNIT_VERIFIED`** — Verified via deterministic automated tests, synthetic fixtures, or offline replay harnesses (not claimed as live end-to-end proof).
- **`INCONCLUSIVE`** — Underpowered, ceiling-affected, or calibration-bounded runs where no reliable lift can be claimed.
- **`NEGATIVE`** — Runs where the hypothesis failed or regressed against baseline; kept openly to prevent repeating dead ends.

> Never conflate *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live*. Hosted **`jev-1.16.0`** calls (`https://api.typesafe.ai`) are external paid API invocations and are never claimed as local-only or `$0`.

## Where Benchmark & Experiment Artifacts Live

| Location | Contents |
| :--- | :--- |
| [`archive/research/README.md`](archive/research/README.md) | Historical wave experiment logs, mega-epic reports, negative/inconclusive trials, and archived research write-ups. |
| [`archive/research/experiments/`](archive/research/experiments/) | Individual wave and mega-epic experiment reports (`wave19`–`wave22`, `epic_*`). |
| [`archive/research/reports/`](archive/research/reports/) | Downstream crucible, arena, and public-surface audit reports. |
| [`archive/research/receipts/`](archive/research/receipts/) | Structured verification and arena receipt artifacts. |
| [`../benchmarks/`](../benchmarks/) | Benchmark harness scripts and evaluation entry points. |
| [`../CHANGELOG.md`](../CHANGELOG.md) | Release-by-release record of shipped changes and verified milestones. |

## Related Core Docs

- [`README.md`](README.md) — Documentation hub.
- [`CAPABILITIES-AND-ROADMAP.md`](CAPABILITIES-AND-ROADMAP.md) — Current capability verification status.
- [`GHOST-HANDS.md`](GHOST-HANDS.md) — Ghost Hands (`Ghost Hands v4`) verification matrix (`UNIT_VERIFIED` vs host-/API-dependent runtime surfaces).
