# ADR-001: v3.0.0 Living Organism SLOC & Anti-Bloat Budget

- **Status:** Accepted | **Date:** 2026-12-24 | **Tracking:** Pillar 6 / `#1554`
- **Scope:** `v2.15.0` (`af637f60aee5f19f65e012d0abe5d7d87f4e920a`) -> `v3.0.0-rc` (`fdd6be6dc025212e4128a81cded83a6cd1d81052`) + Wave 3.1b (`#1553`)

## 1. Context & Baseline Measurements

`v3.0.0` introduces the Living Organism runtime while deleting superseded subsystems. This ADR locks a reproducible SLOC baseline, reconciles net growth against deletions, records the Wave 3.1b ledger, and sets anti-bloat invariants.

Canonical SLOC uses Python `tokenize`, excluding `{COMMENT, NL, ENCODING, ENDMARKER, NEWLINE}` (zero tokenizer errors on both commits):

| Bucket | Files | Raw LOC (`base -> rc`, delta) | Strict SLOC (`base -> rc`, delta) |
| :--- | :--- | :--- | :--- |
| `fractalpus/` | `101 -> 110` | `75,345 -> 89,516` (`+14,171`, `+18.81%`) | `63,901 -> 77,620` (`+13,719`, `+21.47%`) |
| `scripts/` | `94 -> 69` | `106,647 -> 104,801` (`-1,846`, `-1.73%`) | `93,262 -> 92,278` (`-984`, `-1.06%`) |
| `hooks/` | `10 -> 12` | `14,017 -> 18,275` (`+4,258`, `+30.38%`) | `12,110 -> 15,812` (`+3,702`, `+30.57%`) |
| **Combined** | **`205 -> 191` (`-14`)** | **`196,009 -> 212,592` (`+16,583`, `+8.46%`)** | **`169,273 -> 185,710` (`+16,437`, `+9.71%`)** |
| `tests/` | `388 -> 416` | `158,394 -> 175,466` (`+17,072`, `+10.78%`) | `130,767 -> 144,716` (`+13,949`, `+10.67%`) |

> **Footnote:** Wave 3 cited `174,183 -> 188,992` (`+14,809`, `+8.50%`). `raw_loc` matches exactly (`196,009 -> 212,592`). Non-blank non-`#`-comment gives `173,583 -> 188,585`; strict `tokenize` gives `169,273 -> 185,710` (`+9.71%`; with `NEWLINE`: `169,644 -> 186,115`). Strict `tokenize` is canonical.

## 2. Decision — Deletion & Consolidation Budget

In `af637f6..fdd6be6` (`54` prod deleted, `3` renamed, `40` added, `102` modified):

- **Web Cockpit (`fractalpus/cockpit/`):** `8 -> 0` files, `5,458 -> 0` raw, `3,669 -> 0` SLOC (`-100%`). Deleted: `__init__.py`, `anomaly.py`, `controls.py`, `event_bus.py`, `fleet_bridge.py`, `server.py`, `state_index.py`, `static_ui.py`.
- **Ghost Hands prod (`*ghost_hands*`):** `32 -> 28` files (`-4`), `23,087 -> 22,936` raw (`-151`), `19,761 -> 19,561` SLOC (`-200`, `-1.01%`). Deleted: `visual_qa_engine.py` (`-1,626`), `live_cockpit_qa.py` (`-1,290`), `visual_hunt.py` (`-1,098`), `visual_repair.py` (`-917`), `autocurriculum.py` (`-768`).
- **Other large deletions:** `skill_compiler.py` (`-1,550`), `stigmergy_compiler.py` (`-1,174`), `trace_jit.py` (`-767`).
- **`scripts/` -> `benchmarks/` (`8` renames, `R057`–`R100`):** `cul_cdp_multitab_bench.py`, `cul_hwnd_scaling_bench.py`, `north_star_cul_demo.py`, `topology_race.py`, `octopus_cycle.py`, `rsi_live_transfer_benchmark.py`, `rsi_recursion_experiment.py`, `rsi_transfer_eval.py`. Pre-W3b: `duplicate_non_shims: 2 -> 0`, `test_only: 54 -> 17`.

### Wave 3.1b Remediation Ledger (`#1553`)

Distinct from the committed `fdd6be6` baseline, `13` remaining `test_only` scripts totaling **`7,690` raw LOC / `6,645` strict SLOC** are scheduled for purge or relocation. Projected combined prod strict SLOC after `#1553`: **`185,710 - 6,645 = 179,065`** (`+9,792` vs `v2.15.0`, **`+5.78%`**).

| Script (`scripts/`) | Raw LOC | Strict SLOC | Script (`scripts/`) | Raw LOC | Strict SLOC |
| :--- | ---: | ---: | :--- | ---: | ---: |
| `rsi_lesson_registry.py` | 1,175 | 1,037 | `mutation_check.py` | 849 | 760 |
| `rotation_resilience.py` | 688 | 611 | `prompt_retirement_audit.py` | 705 | 595 |
| `velocity_telemetry.py` | 635 | 560 | `autonomous_scientist_cli.py` | 604 | 522 |
| `rolling_ledger.py` | 600 | 518 | `coswarm_zero_trust_check.py` | 605 | 516 |
| `fact_card.py` | 610 | 512 | `race_to_router_ingest.py` | 371 | 300 |
| `browser_farm_plan.py` | 305 | 261 | `baseline_scorer.py` | 288 | 239 |
| `evidence_capsule.py` | 255 | 214 | **Total (13 scripts)** | **7,690** | **6,645** |

## 3. Budget Justification — Net-New Living Organism Core

The entire `+16,437` strict SLOC delta at `fdd6be6` reconciles exactly across the `v3.0.0` core subsystems and remaining production code:

| Subsystem / Module | Files | Raw LOC (`base -> rc`) | Strict SLOC (`base -> rc`) | Delta | Rationale |
| :--- | :--- | :--- | :--- | ---: | :--- |
| `fractalpus/rsi/` | `4 -> 20` | `1,931 -> 13,672` | `1,697 -> 11,886` | `+10,189` | Closed-loop RSI telemetry & mutation |
| `fractalpus/ghost_hands/` | `17 -> 16` | `14,464 -> 13,188` | `12,342 -> 11,275` | `-1,067` | Pruned legacy visual QA surface |
| `fractalpus/smartscripts/` | `7 -> 10` | `6,319 -> 12,998` | `5,625 -> 11,499` | `+5,874` | Unified deterministic tool runtime |
| `fractalpus/blackboard_g1.py` | `1 -> 1` | `1,345 -> 1,897` | `1,179 -> 1,662` | `+483` | CRDT blackboard state convergence |
| `fractalpus/specialization_selector.py` | `0 -> 1` | `0 -> 1,109` | `0 -> 952` | `+952` | Role/model specialization routing |
| `fractalpus/shift_capsule.py` | `0 -> 1` | `0 -> 734` | `0 -> 635` | `+635` | Lossless shift handoff capsules |
| `hooks/_hook_envelope.py` | `0 -> 1` | `0 -> 773` | `0 -> 674` | `+674` | Bounded hook I/O envelope contract |
| `hooks/_shell_split.py` | `0 -> 1` | `0 -> 870` | `0 -> 709` | `+709` | Safe shell command tokenization |
| **Core subsystems subtotal** | — | — | — | **`+18,449`** | — |
| **All other prod files (net)** | — | — | — | **`-2,012`** | Net of deletions & core helpers |
| **Combined prod reconciliation** | **`205 -> 191`** | **`196,009 -> 212,592`** | **`169,273 -> 185,710`** | **`+16,437`** | Exact match to `af637f6..fdd6be6` |

Note: `fractalpus/blackboard_crdt.py` does not exist; CRDT blackboard logic lives in `fractalpus/blackboard_g1.py` (tested by `tests/test_blackboard_crdt.py`). Inside the `-2,012` net delta across remaining prod files, growth in `scripts/graveyard_graph.py` (`+2,412`), `scripts/scar_harvester.py` (`+1,471`), `fractalpus/doctor.py` (`+1,407`), `fractalpus/worktree_ops.py` (`+1,127`), `scripts/org_bus.py` (`+1,104`), and `fractalpus/train_autopilot.py` (`+1,046`) is more than offset by the cockpit, compiler, and benchmark deletions above.

## 4. Ongoing SLOC & Anti-Bloat Invariants (`v3.0.0+`)

1. **Zero-stub & anti-theater gates:** `borax_stub_audit.py --strict` and `anti_theater_guard.py --strict` must pass on every PR touching production code.
2. **Public hygiene guards (`check_public_hygiene.py`):**
   - `AG-6.3` (**Web Cockpit UI Asset Guard**): blocks re-introduction of deleted `fractalpus/cockpit/` UI assets.
   - `NC-6.3` (**Prod-Paired Test-Deletion Guard**): prevents deleting *live tests* while the corresponding production module remains intact.
3. **`docs/` non-Python byte ceiling (`AG-6.2`):** Non-Python `docs/` moved from `226` files / `2,048,453` bytes (`af637f6`) to `221` files / `2,015,829` bytes (`fdd6be6`), a pre-ADR delta of `-5` files / `-32,624` bytes (`-1.59%`). With this ADR strictly under `32,623` bytes, total `docs/` stays net-negative relative to `v2.15.0`.
4. **Sunset & consolidation rule (Reason+Expiry):** Any new production module > `500` strict SLOC that is not wired into a runtime entrypoint must carry a tracked `Reason+Expiry` review date or be relocated to `benchmarks/` / purged within one release cycle.

## 5. Verification & Consequences

- **Reproducibility:** Recompute strict `tokenize` SLOC against `af637f6` and `fdd6be6` with `git ls-tree -r --name-only` over `fractalpus/`, `scripts/`, `hooks/`, and `tests/`, tokenizing each `.py` blob and excluding `{COMMENT, NL, ENCODING, ENDMARKER, NEWLINE}`.
- **Consequences:** Accepted net growth is bounded (`+9.71%` at `fdd6be6`, projected `+5.78%` after `#1553`), while removing the web cockpit and consolidating Ghost Hands keeps the repository smaller in file count (`-14` prod files) and net-negative in non-Python `docs/` bytes.
