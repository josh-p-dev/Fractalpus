---
name: compose-now
description: Autonomic-first in-the-moment "Step Back From Your Fan" composition reflex. Detects repeated or parallel tool patterns mid-flight, reuses existing tools, or synthesizes nested smartscript.v2 DAGs automatically.
autonomic_hooks: ["pre_tool_use", "post_tool_use", "repeated_pattern"]
produces: ["TrialBriefV1"]
consumes: ["ShatterSlicePlanV1", "HuntedToolManifestV1"]
triggers: ["compose-now", "step-back", "smartscript-dag", "fan-out-collapse"]
cli_verb: "fractalpus smartscripts"
---

# Autonomic In-The-Moment Composition Reflex (`compose-now`)

> **Autonomic First — Zero Babysitting:** This is NOT a forgettable prompt reminder. It is a runtime sensor and decision engine (`fractalpus/smartscripts_hunter/composition_reflex.py`) triggered automatically from tool/wave/turn telemetry. `/compose-now` is an optional power-user override to invoke or dry-run a reflex check directly.

## Mid-Flight 3-Path Decision Flow

1. **Reuse Existing (`action="reuse_existing"`):**
   - Checks `.ops/smartscripts/composable_registry.json` for an active component matching the current intent.
   - Immediately returns the exact parameterized invocation template.
2. **Extract Composable Component Now (`action="compose_now"`):**
   - When an agent or parallel swarm performs `>= 2` similar or parallelizable patterns, computes deterministic amortization Value-of-Information (`compute_amortization_voi`).
   - Passes through a hosted `jev-1.16.0` 3-outcome gate (`act` / `escalate` / `hold`).
   - On `act`, synthesizes a DRY, parameterized, nested `smartscript.v2` DAG combining:
     - deterministic code (`det`),
     - uncapped OpenRouter DeepSeek V4.1-1214 `:floor` (`provider.sort="price"`, zero caps),
     - calibrated `jev-1.16.0` decision node (`jev_s1`),
     - optional `call` nodes referencing already-registered components (`<id>@<sha256>`).
   - Registers the new component so Tool A can immediately compose inside Tool B (`Tool A -> Tool B -> Tool C`).
3. **Forced Metacognition Gravity-Well Challenge:**
   - Every `compose_now` or `reuse_existing` decision emits a structured `gravity_well_challenge` naming the exact pattern or tool and requiring either a concrete `pivot_to_tool` OR a falsifiable `justified_override` with `reason + expiry`.
   - Every prevented ad-hoc repeat and override is logged into `.ops/smartscripts_hunter/ss31_interventions.jsonl` (`SS-31` intervention telemetry).
4. **Escalate or Hold (`action="escalate_dag"` / `"hold_ad_hoc"`):**
   - Complex multi-tool fan-outs escalate with a proposed DAG blueprint.
   - One-off or negative-VoI patterns execute ad-hoc without unnecessary synthesis.

## Optional Power-User CLI Override

```bash
# Evaluate a mid-flight tool event window
fractalpus hunt-smartscripts reflex-check --repo-root . --input events.json --json

# Dry-run without registering synthesized components
fractalpus hunt-smartscripts reflex-check --repo-root . --input events.json --dry-run --json
```
