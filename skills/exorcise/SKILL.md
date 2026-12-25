---
name: exorcise
description: >-
  AI-native 5-phase brownfield repo exorcism council: harvest neutral facts,
  separate real invariants from AI-invented dogma, recover the original vision,
  losslessly compost cruft, and launch disjoint rescue lanes.
---

# `/exorcise` — Brownfield Repo Exorcism

Works on any polyglot repo (Python, JS/TS, Rust, Go) regardless of doc length — tiny 3-5 line files with subtle laundered hedges, massive docs, or zero instruction docs.

## Core Ethos — Programs vs. Intelligence & Human Supremacy
- **Programs** (`fractalpus.exorcist`) harvest neutral facts (`file:line`) and archive losslessly.
- **AI Intelligence** (investigators + optional `jev-1.16.0` rubrics) owns semantic judgment.
- **Forbidden:** invented file-size/bloat thresholds and naive regex/keyword policing of meaning.

### Fail-Closed 3-Bucket Safety Law (Anti-Pendulum)
- **Bucket A (`KEEP_REAL_INVARIANT`) — Protected:** Genuine security, auth, secrets, compliance, or data-integrity rules (`is_real_security_invariant` or `security_invariant_confidence >= 0.50` fails closed here; never silently deleted).
- **Bucket B (`CHALLENGE_SUSPECT_DEMON`):** AI dogma, laundered hedges (`is_laundered_hedge`), unjustified caps (`is_unjustified_ai_cap`), and bureaucratic theater (`is_bureaucratic_theater`) challenged with `file:line`.
- **Bucket C (`DISJOINT_RESCUE_PLAN`):** Disjoint parallel rescue lanes (`parallelism: "unlimited"`) with Honesty Ladder proof bars.

## 5-Phase Runbook

### Phase 1 — Harvest Ground Truth (Programs)
```bash
python -B -m fractalpus.exorcist --repo . --harvest --json-out .ops/exorcism/evidence_packet.json --council-manifest-out .ops/exorcism/council_manifest.json
```
*(Console script alias: `python -B -m fractalpus.cli exorcise --harvest ...`.)* Optional flags: `--max-files N` (default: unbounded, recorded via `file_scan_truncated` + `max_files` in `stats`), `--max-doc-chars N` (default `200000`), and council manifest options `--council-briefs-dir PATH`, `--parent-cid CID`, `--council-level LEVEL`, `--council-no-gh-issue`. Captures all instruction/vision/architecture/prompt docs regardless of size (including `pcp/**/*.md`, `skills/**/SKILL.md`, and `CLAUDE.md`), Git archaeology (earliest commits, `README.md` diff, abandoned branches, `TODO`/`FIXME`), neutral AST facts (hollow stubs, `NotImplementedError`, empty bodies, hardcoded numeric constants, silent `except`, stub-like return dicts, test mock-to-assert ratios, unreferenced modules), and `council_review_packets`. Never fabricates a score (`exorcism_score: null`).

### Phase 2 — Parallel AI Exorcism Council (Intelligence — `#unlimited`)
Launch all 4 disjoint Council investigators over `council_review_packets` as **real Fractalpus bus conversations** (native `invoke_subagent`, including `TypeName="research"`, is **BANNED** at L0/L1/L2 — coordinators may call `invoke_subagent` only for tool-native `browser`/`image-generator`; research subagents are L3 leaf-only):
```bash
fractalpus bus launch --manifest .ops/exorcism/council_manifest.json --parent-cid <CID>
# Push-First Comms v2: end your turn cleanly with ZERO polling loops or watch processes.
# Investigators push reactively via `send_message` / `fractalpus bus send`
# (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`,
# durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`).
# Singleton `fractalpus autopilot` (`supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).
fractalpus bus retire --manifest .ops/exorcism/council_manifest.json --archive
```
1. **`rule_archaeologist`:** Reads every instruction/prompt/architecture doc (even 3-line files) to split Bucket A invariants from Bucket B laundered hedges, unreasoned bans, and defensive minimalism.
2. **`vision_detective`:** Diffs earliest commits, original `README.md`/specs, and abandoned branches vs. current code to expose shrinkage (`intent_erosion_summary`).
3. **`theater_surgeon`:** Audits hollow bodies, hardcoded caps (`HARD_CAP_*`, `MAX_WORKERS = 2`), silent-clamping patterns (`clamp_*`, `min(requested, CAP)`), mock prod handlers, unreferenced modules, and mock-only tests.
4. **`dual_blade_skeptic` (`@skeptic`):** Protects real human safety/domain rules and flags learned helplessness disguised as "pragmatic simplicity".

Synthesize `.ops/exorcism/council_verdicts.json` and run:
```bash
python -B -m fractalpus.exorcist --repo . --council-verdicts .ops/exorcism/council_verdicts.json --report-out EXORCISM_REPORT.md
```
Optional: `--live-jev --jev-model jev-1.16.0 --receipts-path .ops/exorcism/jev_receipts.jsonl`, `--json-out PATH`, `--json`.

### Phase 3 — Original Dream Recovery Interview (Human Gate)
Present `EXORCISM_REPORT.md`: **Bucket A** protected rules first, plain-English **Bucket B** questions with exact `file:line` citations, then the **Box A + Box Z Uncapped Vision** question to recover the architecture the human actually wanted.

### Phase 4 — Lossless Composting & Vision Lock
Only after human confirmation (explicitly pass `--confirmed-id <id>` (repeatable), `--confirmed-ids-file <path>`, or `--yes-all-bucket-b`; omitting all three fails closed with exit `2`):
```bash
python -B -m fractalpus.exorcist --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --confirmed-id <judgment-id> --report-out EXORCISM_REPORT.md
```
Or, when the human has explicitly approved every Bucket B candidate:
```bash
python -B -m fractalpus.exorcist --repo . --council-verdicts .ops/exorcism/council_verdicts.json --apply-compost --yes-all-bucket-b --report-out EXORCISM_REPORT.md
```
Optional `--archive-dir PATH` (default `.ops/exorcism_archive/<timestamp>/`); exits `2` in harvest-only mode or when no confirmation selector is given. Archives originals byte-for-byte + SHA-256 `archive_manifest.json` before edits (recording rollback status in the manifest if post-write Bucket A verification triggers rollback), verifies 100% Bucket A preservation, and skips no-op files whose post-protection edit set is empty.

### Phase 5 — Unleash `#unlimited` Disjoint Rescue
Feed **Bucket C (`DISJOINT_RESCUE_PLAN`)** into `/l0` and `/research-plan` for strictly disjoint parallel builders (`L0 -> L1 -> L2 -> Mode A L3 -> Native /swarm`, `L4+` ceiling, `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`, `topology.sniper_max_files: 20` for focused fixes, `parallelism: "unlimited"`, Honesty Ladder: `unit_verified` != `live_verified`).

### Optional — Polyglot Modularization (`/exorcise --modularize`)
Run the polyglot Amdahl Contention Radar and generate safe Strangler-Fig cellular split plans for monolith god-files (always dry-run in `/exorcise`, never mutates source files):
```bash
python -B -m fractalpus.exorcist --repo . --modularize --dry-run --json
```
Optional flags:
- `--modularize-top-n N` — number of top monolith lock files to plan for (default: `3`).
- `--modularize-target <path>` — explicit target file(s) to plan for (repeatable).
- `--dry-run` — explicitly mark modularization as preview-only (no files written).

Works in harvest-only mode as well as with `--live-jev` or `--council-verdicts`, adding a `## Modularization Plan (Strangler-Fig Cellular Splits)` section to the Markdown report and `"modularize_plan"` to the JSON payload.
