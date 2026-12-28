---
name: hunt-smartscripts
description: Autonomic-first repo-specific multi-harness SmartScript hunter and empirical Jev 1.16.0 tuner. Zero babysitting required; /hunt-smartscripts is an optional power-user override.
autonomic_hooks: ["post_wave", "pattern_miner"]
produces: ["HuntedToolManifestV1"]
consumes: ["IntentGapBundleV1", "ShatterSlicePlanV1"]
triggers: ["hunt-smartscripts", "tool-hunt", "smartscript-discovery"]
cli_verb: "fractalpus hunt-smartscripts"
---

# Autonomic SmartScript Hunter (`hunt-smartscripts`)

> **Autonomic First — Zero Babysitting:** This organ activates autonomously via runtime hooks, bus telemetry, and wave triggers whenever recurring workflows emerge inside a repository. `/hunt-smartscripts` is only an optional power-user override to inspect, force-synthesize, or export tools manually.

## What It Does

1. **Repo-Scoped Multi-Harness Scan (`scan_repo`):**
   - Inspects local, repo-scoped traces from Antigravity, Claude Code, Codex CLI, `.ops/` tool/exec receipts, and recent git commit history.
   - Collaborates across Fractalpus organs (existing `ComposableRegistry`, `auto_composer` portal catalog, and stack detection for Python / Rust / Node-TS / Blood).
   - **Strict Airgap:** Automatically adds hunter artifact paths to `.git/info/exclude` (never modifies tracked `.gitignore`), isolates strictly to `repo_root`, and scrubs secrets **before** analysis or storage.
2. **DRY Composable Tool Synthesis (`synthesize_from_scan`):**
   - Synthesizes parameterized `smartscript.v2` Hybrid DAGs blending:
     - `det` — deterministic programmatic code (Python / Blood / repo-native)
     - `embedded_s2` — uncapped OpenRouter DeepSeek V4.1-1214 `:floor` (`provider.sort="price"`, zero `max_tokens`/`effort="none"`/USD caps)
     - `jev_s1` — calibrated hosted `jev-1.16.0` decision node (`noul` / `choice` / `score`, G9 compliant)
   - Registers every tool into `.ops/smartscripts/composable_registry.json` with typed schemas and immutable `<id>@<sha256>` refs for recursive nesting (`Tool A -> Tool B -> Tool C`).
   - Supports `--export-upstream` to package portable, secret-scrubbed generic tools.
3. **Empirical Jev 1.16.0 Auto-Tuning Loop (`tune_node` / `rollback_node`):**
   - Runs `jev-craft` jaggedness linting, cyclic `Choice` option permutation checks, fail-closed `SS-09..SS-11` perturbation sensitivity (`PASS`/`FAIL`/`CANNOT_TELL` must flip downstream behavior), and threshold calibration on real labeled outcomes (including `SS-31` prevented-failure penalties).
   - Promotes only empirically improved, sensitive nodes with tamper-evident SHA-256 receipts and instant rollback.

## Optional Power-User CLI Overrides

```bash
# Scan current repo traces (airgapped via .git/info/exclude)
fractalpus hunt-smartscripts scan --repo-root . --json

# Synthesize reusable tools and optionally export generic ones upstream
fractalpus hunt-smartscripts synthesize --repo-root . --min-count 2 --export-upstream ./exports --json

# Empirically calibrate a Jev 1.16.0 decision node (or roll back)
fractalpus hunt-smartscripts tune-jev --repo-root . --node-id jev_s1_gate --input outcomes.json --json
fractalpus hunt-smartscripts tune-jev --repo-root . --node-id jev_s1_gate --rollback --json
```
