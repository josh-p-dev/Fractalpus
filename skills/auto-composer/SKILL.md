---
name: auto-composer
description: "Thinking With Portals: recursively compose SmartScripts, embedded S2 JSON reasoning, Jev S1 calibrated gates, and Blood verifiers into graduated smartscript.v2 DAGs."
---

# Auto-Composer ("Thinking With Portals")

Compose existing SmartScripts, self-registering CLI cells, and native Blood verbs into higher-order recursive `PortalCompositionV1` DAGs that compile cleanly into `smartscript.v2` Hybrid DAGs.

## 3-Gear Yin-Yang Pipeline

1. **Discover (`discover_portal_catalog`):** Loads `.ops/smartscripts/capability_index.json`, graduated `*.portal.json` compositions, registered CLI cells, and native Blood verbs (`humanizer`, `podcast`, `status`, `bus`, `architect`, `doctor`).
2. **Synthesize — Gear 2A (S2, fail-open):** Generates a `PortalCompositionV1` graph chaining `SmartScript A -> embedded_s2 (structured JSON) -> jev_s1 (calibrated branch/gate) -> SmartScript B -> Blood verifier`. Falls back cleanly to a deterministic topological keyword synthesizer when offline.
3. **Appraise — Gear 1 (Jev S1, fail-open):** Scores `covers_goal`, `unnecessary_complexity`, `missing_safety_gate`, and `portal_reuse_score` before graduation.
4. **Verify — Gear 0 (Blood / Stdlib S0, fail-closed):**
   - Rejects DAG cycles (`graphlib.TopologicalSorter`) and recursive composition cycles (`visited_stack`).
   - Rejects unknown or unhealthy `target_id`s unless `needs_synthesis: true`.
   - Enforces G9 parity (zero clock/timer/cron triggers).
   - Scrubs secret-leaking strings and checks `$node.output_key` wiring continuity.
5. **Compile & Graduate:** Renders a `smartscript.v2` Hybrid DAG (`render_smartscript_v2_dag`) and atomically graduates it to `.ops/smartscripts/<id>.portal.json` with SHA-256 content hash and parent lineage.

## CLI Usage (stdin/stdout pipeable)

```bash
# Inspect all discoverable portals
fractalpus compose catalog --json

# Synthesize a portal plan for a goal
fractalpus compose plan --goal "run py-lint and py-test with calibrated gate" --json

# Compile to smartscript.v2 and graduate to .ops/smartscripts/
fractalpus compose portal --goal "verify python lint and tests" --graduate --json

# Pipe a plan directly into Gear-0 S0 verification
fractalpus compose plan --goal "pulse check" --json | fractalpus compose verify --input - --json
```
