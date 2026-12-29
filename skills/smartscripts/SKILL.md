---
name: smartscripts
description: >-
  Create, inspect, promote, roll back, and run fast reusable workflows backed
  by Smartscript-Depot v0.4+.
autonomic_hooks: ["post_tool_use", "pattern_graduation", "post_wave", "pattern_miner"]
triggers: ["smartscripts", "hunt-smartscripts", "compose-now", "auto-composer"]
cli_verb: "fractalpus smartscripts"
---

# `/smartscripts` — Reusable Workflows (`Smartscript-Depot v0.4+`)

Create, inspect, promote, roll back, and execute fast reusable workflows powered by lean **`Smartscript-Depot v0.4+`**. Workflows combine deterministic local steps (`$0`, fast), optional hosted **`jev-1.16.0`** decision gates (`https://api.typesafe.ai/v1/systemone`, paid API — never local or `$0`), and optional OpenRouter `:floor` synthesis (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`).

## 1. Consent-First Trace Hunting

`fractalpus smartscripts hunt` scans for repeated workflows within a `<3s` budget (`--budget-ms 3000`). Private transcripts are **never** scanned unless you explicitly opt in.

Supported consent scopes:
- `unasked` *(default)* — refuses private transcript scans.
- `ops_wal_only` — reads only local `.ops/` logs and tool receipts.
- `repo_scoped_transcripts` — reads transcripts for the current repository only.
- `full_antigravity_local` — reads local Antigravity traces.
- `multi_harness_all` — reads supported local traces across harnesses.

Secrets, tokens, and local home paths are redacted before analysis or storage.

```bash
# Inspect consent settings
fractalpus smartscripts consent show --repo-root . --json

# Grant once or standing consent
fractalpus smartscripts consent set --scope repo_scoped_transcripts --mode standing --repo-root . --json
fractalpus smartscripts consent set --scope ops_wal_only --mode once --global --json

# Revoke immediately
fractalpus smartscripts consent revoke --repo-root . --json
fractalpus smartscripts consent revoke --global --json
```

## 2. Privacy & Promotion Tiers

Promote tested workflows explicitly with `fractalpus smartscripts promote <id> --tier 1|2|3`:

| Tier | Location | Safety Rules |
| :--- | :--- | :--- |
| **Tier 1 (Repo-Local)** | `.ops/smartscripts/` | Excluded via `.git/info/exclude`; stays strictly inside this repo. |
| **Tier 2 (Local Cross-Project)** | `~/.smartscript-depot/packs/` | Secret-scrubbed with no host-local absolute paths; reusable across repos on this machine. |
| **Tier 3 (Public Upstream)** | `josh-p-dev/Smartscript-Depot` | Always requires explicit `--confirm-public-pr`; fails closed without it after secret/hygiene checks. |

Promoted workflows can be rolled back to their previous known-good version anytime (`fractalpus smartscripts rollback <id>`).

## 3. Common Commands

```bash
# Hunt repeated workflows (fast <3s scan)
fractalpus smartscripts hunt --repo-root . --budget-ms 3000 --json
fractalpus smartscripts hunt --repo-root . --scope ops_wal_only --dry-run --json

# Compose a workflow from a JSON step definition
fractalpus smartscripts compose --name verify-gate --steps-json ./steps.json --json

# List available workflows
fractalpus smartscripts list

# Promote across tiers (Tier 3 strictly requires --confirm-public-pr)
fractalpus smartscripts promote my-pack --tier 1 --repo-root . --json
fractalpus smartscripts promote my-pack --tier 2 --repo-root . --json
fractalpus smartscripts promote my-pack --tier 3 --confirm-public-pr --repo-root . --json

# Roll back to the previous version
fractalpus smartscripts rollback my-pack --repo-root . --json

# Run a workflow
fractalpus do "run verify-gate"

# Check calibration and quality gates
fractalpus jev-craft lint --input pack.json --json
fractalpus perturbation audit --repo . --json
fractalpus deliverable-qa verify --kind <kind> --artifact <path> --out .ops/qa_receipt.json --json
```
