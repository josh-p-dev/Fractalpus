---
name: smartscripts
description: "Unified Gen-3 SmartScripts lifecycle: consent-first trace hunt & mining, Fractal Algebra smartscript.v2 composition/distillation, Shadow-Canary graduation, 3-tier privacy airlock, N-1 rollback, and fractalpus do execution."
autonomic_hooks: ["post_tool_use", "pattern_graduation", "post_wave", "pattern_miner"]
produces: ["HuntedToolManifestV1", "MicroMindBlueprintV1", "SquadForgeManifestV1"]
consumes: ["IntentGapBundleV1", "ShatterSlicePlanV1", "TrialBriefV1"]
triggers: ["smartscripts", "hunt-smartscripts", "compose-now", "auto-composer", "smartscript-v2", "cerebellum-distill"]
cli_verb: "fractalpus smartscripts"
---

# `/smartscripts` — Unified Gen-3 Autonomic SmartScripts Lifecycle

> **Rev 82 Autonomic Brain — Zero Babysitting:** `/smartscripts` consolidates trace hunting, in-the-moment composition, and `smartscript.v2` portal synthesis into a single autonomic skill backed by `Smartscript-Depot v0.2.1+` and `fractalpus/cerebellum/`. **Blood S0** motif mining, hosted **`jev-1.16.0`** S1 calibrated gates (`https://api.typesafe.ai/v1/systemone`, never local or `$0`), and **`$0.02/1M` DeepSeek `:floor` S2** (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`) trigger automatically across runtime/wave/tool hooks rather than waiting on a shelf for manual slash commands.

## 1. Hunt & Mine (Consent-First, `<3.0s` Bounded Scanner)
- Runs via `fractalpus smartscripts hunt --json` with a hard **`<3.0s` (`--budget-ms 3000`) wall-clock budget** using an mtime-indexed, tail-buffered scanner.
- **Consent-First Default (`unasked`):** Never scans private transcripts without explicit user consent. Supported scopes:
  - `unasked` (default): refuses private transcript scans until explicitly configured.
  - `ops_wal_only`: mines only local `.ops/` WAL and tool receipts.
  - `repo_scoped_transcripts`: mines transcripts strictly scoped to the active repository.
  - `full_antigravity_local`: mines local Antigravity traces on this machine.
  - `multi_harness_all`: mines supported multi-harness local traces (Antigravity, Claude Code, Codex CLI) plus repo history.
- **Consent Mode:** `once` (single hunt cycle) vs `standing` (persistent local or global authorization).
- **Pre-Analysis Secret Scrubbing:** Redacts API keys, tokens, credentials, and machine-local paths **before** motif analysis, synthesis, or storage.

## 2. Consent Management
Consent state lives in `~/.config/fractalpus/trace_consent.json` (global) and `.ops/smartscripts_consent.json` (repo-local override). Manage it directly:

```bash
# Inspect active local and global consent state
fractalpus smartscripts consent show --repo-root . --json

# Grant repo-scoped or global standing/once consent
fractalpus smartscripts consent set --scope repo_scoped_transcripts --mode standing --repo-root . --json
fractalpus smartscripts consent set --scope ops_wal_only --mode once --global --json

# Revoke local or global consent immediately
fractalpus smartscripts consent revoke --repo-root . --json
fractalpus smartscripts consent revoke --global --json
```

## 3. Compose & Distill (`Smartscript-Depot v0.2.1+` & `fractalpus/cerebellum/`)
Composes real executable **`smartscript.v2`** Hybrid DAGs using **Fractal Algebra** combinators (`Pipe >>`, `FanOut |`, `Race`, `Speculate`, `Gate`, `Distill`) with **zero phantom stubs** and full `graphlib.TopologicalSorter` acyclicity + `visited_stack` recursion checks.

| Gear / Organ | Runtime & Contract | Role in `smartscript.v2` DAGs |
| :--- | :--- | :--- |
| **System 0 — Blood S0 / Stdlib** (`<5ms`, `$0`, fail-closed) | Optional Native Blood S0 leaves (`blood:status`, `blood:bus`, `blood:architect`, `blood:doctor`, `blood:humanizer`, `blood:podcast`) + `graphlib.TopologicalSorter` | Enforces DAG acyclicity, zero invented depth/concurrency caps, G9 no-timer/no-polling ban, secret scrubbing, and `$node.output_key` wiring continuity. |
| **System 1 — Hosted `jev-1.16.0`** (`https://api.typesafe.ai/v1/systemone`) | Paid hosted API emitting calibrated 3-outcome (`act` / `escalate` / `hold`) `jev_s1` gates with hash-chained `.ops/jev_receipts.jsonl` receipts | Never blind binary `0.5` cutoffs and never misrepresented as local/offline; must pass `SS-09..SS-11` perturbation sensitivity before graduation. |
| **System 2 — OpenRouter `:floor`** | `deepseek/deepseek-v4.1-flash-1214:floor` via `provider.sort="price"` (`allow_fallbacks=True`) | Uncapped structured JSON synthesis (`embedded_s2` nodes) with mandatory `redact_egress_text` pre-egress privacy scrubbing and zero invented `max_tokens` or USD caps. |
| **Ghost Hands (`/cul`)** | `browse_swarm`, `visual_qa`, `computer_do`, `desktop_do` | Autonomous Tier-A browser/desktop actuation & visual QA (Tier-B human gate fail-closed; `.ops/captures/` strictly out of git). |
| **Sovereign `HyperSquadRunner`** | `fractalpus.sovereign.hyper_squad_runner.HyperSquadRunner` | High-throughput parallel S2 reasoning governed by OS RAM/CPU and AIMD HTTP `429`/`Retry-After` backpressure. |
| **`DeliverableQAGate`** | `fractalpus deliverable-qa verify` | Fail-closed signed `DeliverableQAReceiptV1` verification at DAG exit boundaries. |

## 4. 3-Stage Graduation & Safety Ratchet
1. **Stage 1 — S0 Airgap & Dry-Run Proof:** Writes hunter/staging artifacts into `.ops/smartscripts/` protected via `.git/info/exclude` (never mutating tracked `.gitignore`). Validates DAG topology, G9 compliance, secret scrubbing, and deterministic dry-run execution.
2. **Stage 2 — Shadow-Canary & `SS-09..SS-11` Gate:** Runs **Shadow-Canary** verification via **Cerebellum** (`fractalpus.cerebellum.shadow_canary`) alongside fail-closed **`SS-09..SS-11`** perturbation sensitivity audits on every `jev_s1` node (`act` / `escalate` / `hold` must flip on evidence inversion and stay stable across cyclic `choice` permutations).
3. **Stage 3 — Auto-Activate in `fractalpus do` & N-1 Rollback:** Promoted packs auto-activate inside **`fractalpus do`** execution with instant **N-1 rollback** (`fractalpus smartscripts rollback <id>`). If a graduated pack hits `>=2` consecutive live failures, **`SelfHealer`** automatically isolates/rolls it back to the prior known-good N-1 snapshot and triggers repair telemetry.

## 5. 3-Tier Privacy & Cross-Project Airlock
Promote validated packs explicitly across airlock tiers with `fractalpus smartscripts promote <id> --tier 1|2|3`:

| Tier | Destination | Privacy & Safety Contract |
| :--- | :--- | :--- |
| **Tier 1 (Repo-Local)** | `.ops/smartscripts/` | Airgapped via `.git/info/exclude` (never tracked in `.gitignore`). Stays strictly local to one repository. |
| **Tier 2 (Cross-Project Local)** | `~/.smartscript-depot/packs/` | Secret-scrubbed, zero machine-local absolute paths, reusable across local repositories on the same machine. |
| **Tier 3 (Public Upstream)** | `josh-p-dev/Smartscript-Depot` | **Always requires explicit `--confirm-public-pr`**; refused fail-closed without it. Full public hygiene and secret scan enforced before PR creation. |

## 6. Cross-Link: `/jev` Calibration & Perturbation Mastery
Every `jev_s1` node embedded in a SmartScript uses the hosted **`jev-1.16.0`** System-One contract documented in `/jev`:
- Tune and roll back decision nodes with **`fractalpus jev-craft tune|rollback`**.
- Check cyclic `Choice` permutation stability (`SS-10`), polarity-flip sensitivity (`SS-09`), non-degenerate 3-outcome bands (`act` / `escalate` / `hold`, `SS-11`), and outcome calibration metrics (**Brier score**, **F1**, and **SS-31** prevented-failure credit).

## 7. Verified CLI Recipes
```bash
# 1. Hunt & mine recurring workflows (bounded <3.0s scanner, dry-run or live)
fractalpus smartscripts hunt --repo-root . --budget-ms 3000 --json
fractalpus smartscripts hunt --repo-root . --scope ops_wal_only --dry-run --json

# 2. Compose a smartscript.v2 workflow DAG from inline JSON or a file
fractalpus smartscripts compose --name verify-gate --steps-json ./steps.json --json

# 3. Promote across 3-tier airlock (Tier 3 strictly requires --confirm-public-pr)
fractalpus smartscripts promote my-pack --tier 1 --repo-root . --json
fractalpus smartscripts promote my-pack --tier 2 --repo-root . --json
fractalpus smartscripts promote my-pack --tier 3 --confirm-public-pr --repo-root . --json

# 4. Instant N-1 rollback & pack listing
fractalpus smartscripts rollback my-pack --repo-root . --json
fractalpus smartscripts list

# 5. Execute graduated SmartScripts via fractalpus do
fractalpus do "run verify-gate"

# 6. Cross-organism portal catalog, crystallization, Jev calibration & QA verification
fractalpus compose catalog --json
fractalpus compose portal --goal "verify lint, tests, and SS-09..11 perturbation gates" --graduate --json
fractalpus crystallize --traces .ops/cognitive_traces.jsonl --min-occurrences 2 --promote --json
fractalpus jev-craft lint --input pack.json --json
fractalpus jev-craft tune --help
fractalpus jev-craft rollback --help
fractalpus perturbation audit --repo . --json
fractalpus deliverable-qa verify --kind <kind> --artifact <path> --out .ops/qa_receipt.json --json
```
