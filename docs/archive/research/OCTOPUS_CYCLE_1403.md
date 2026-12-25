# Addendum IV Octopus Cycle Integrator (`#1403`, Epic `#1227`)

Single stdlib-only (`PYTHONPATH=""` safe) CLI orchestrating the three Addendum IV engines into one resumable, checkpointed experiment:

1. **Stage 1 (`#1398`)** — `scripts/possibility_frontier.py` (with automatic fallback to sibling worktree `council-frontier-1398` if unmerged)
2. **Stage 2 (`#1396`)** — `benchmarks/anti_fractalpus_sim.py`
3. **Stage 3 (`#1397`)** — `scripts/grand_experiment_1397.py` (with automatic fallback to sibling worktree `council-grand-exp-1397` if unmerged)
4. **Stage 4 (Grandchild + Counterfactual Ablation)** — Feeds Stage 3 deltas back into Stage 1 via `--feedback-json`, reranks the same frozen backlog to pick a distinct problem `C != B`, runs `C` through Stage 2 + Stage 3, then forks history with `--ablate-discovery <A>` and records `capability_delta_diff`, `failure_delta_diff`, and `gain_survived_removal`.

## Architecture & Stages

Checkpointed sequentially to `<state-dir>/checkpoint.json`:

1. `stage1_frontier_b`
2. `stage2_sim_b`
3. `stage3_grand_exp_b`
4. `stage4_feedback_rerank_c`
5. `stage4_sim_c`
6. `stage4_grand_exp_c`
7. `stage4_ablation_c`
8. `story`

With `--resume`, any stage already marked `"completed"` in `checkpoint.json` is skipped without invoking its subprocess and recorded in `skipped_stages_on_resume`.

## Reproduce Command

```powershell
$env:PYTHONPATH=""
python scripts/octopus_cycle.py --repo-root . --state-dir .ops/octopus_cycle_1403 --format json
python scripts/octopus_cycle.py --repo-root . --state-dir .ops/octopus_cycle_1403 --resume --format json
```

## Real End-to-End Receipt (`parent_run_id: fc61a8c98436`)

- **Run 1:** exit `0`, all 8 stages completed, `skipped_stages_on_resume: []`
- **Run 2 (`--resume`):** exit `0`, all 8 stages skipped (`skipped_stages_on_resume` contains all 8 stages, zero duplicate work)
- **`problem_b`:** `#1003 Enforce holdout gate before promoting prompt updates` (score `1.05`)
- **`problem_c`:** `#1002 Automate CI failure triage classification` (score `1.2`)
- **Ablation (`graveyard_recall`):** `capability_delta_diff: 0.2`, `failure_delta_diff: 1.0`, `gain_survived_removal: false`, `refused_sentence: null`

### Shortest True Story

> Yesterday we couldn't afford B (#1003 Enforce holdout gate before promoting prompt updates).
> Today we invented A (graveyard_recall).
> A changed the price of B (capability_delta=1.0, failure_delta=-5.0).
> We used the difference to discover C (#1002 Automate CI failure triage classification).
> Here is what happened in the universe where we never invented A: capability_delta dropped by 0.2 and failures changed by 1.0.

## Unit Tests

```powershell
$env:PYTHONPATH=""
pytest tests/test_octopus_cycle.py -v
# 5 passed in 6.10s
```

## Addendum VI (`#1430`): Discovery-Specific Counterfactual Deltas

`stage4_ablation_c` previously attributed any aggregate drop from `grand_experiment_1397.py --ablate-discovery <A>` directly to problem `C` without checking whether `<A>` actually linked to `C`'s `matched_primitives`.

- **Fail-Closed Probe Validation:** `EXECUTABLE_ABLATION_PROBES` maps each supported discovery (`graveyard_recall`, `ci_failure_triage`, `holdout_gate`, `prompt_retirement`, `scar_bench`) to its canonical primitive aliases. Unknown `--ablate-discovery` values exit non-zero with an explicit error on stderr before any stage runs.
- **Causal Gating (`causal_link_to_c`):** `stage4_ablation_c` always records `raw_capability_delta_diff`, `raw_failure_delta_diff`, and `matched_c_primitives`. When `matched_c_primitives` does not intersect `EXECUTABLE_ABLATION_PROBES[ablate_discovery]`, `capability_delta_diff` and `failure_delta_diff` are gated to `0.0` and `gain_survived_removal` is set to `true`, triggering the honest `REFUSED:` line in `_format_story`.
