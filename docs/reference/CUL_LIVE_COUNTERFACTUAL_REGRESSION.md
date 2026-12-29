# Ghost Hands Live Counterfactual Regression Suite (#1370, Epic #1093)

Extends `#1360` (`scripts/cul_counterfactual_gauntlet.py`) into a live-capable
counterfactual regression suite with honest verification labeling, configurable
SLA gates, and safety checks:

1. **Rust capture & shared world-state daemon probes:** Probes optional live
   endpoints and labels receipts honestly as `live_verified` when reachable or
   `unit_verified` with graceful fallback when unreachable.
2. **Configurable SLA verdicts:** Enforces `max_false_positives`,
   `max_false_negatives`, and `max_latency_ms` thresholds against the run.
3. **Safety checks:** Verifies origin allowlist enforcement and kill-switch
   halting behavior.

## Usage

Deterministic self-test (no external daemon or capture endpoint required):

```bash
python scripts/cul_live_counterfactual_regression.py --self-test --json --output receipt.json
```

Live probe mode with custom SLA thresholds and kill-switch simulation:

```bash
python scripts/cul_live_counterfactual_regression.py \
  --rust-capture-endpoint http://127.0.0.1:8787 \
  --daemon-url http://127.0.0.1:8788 \
  --max-fp 0 \
  --max-fn 0 \
  --max-latency-ms 5000 \
  --simulate-kill-switch \
  --json --output receipt.json
```

## Receipt Schema (`fractalpus.ghost_hands.live_counterfactual_regression.v1`)

- `schema`: `fractalpus.ghost_hands.live_counterfactual_regression.v1`
- `verification_level`: `live_verified` or `unit_verified`
- `verdict`: `PASS` or `FAIL`
- `sla`: configured `max_false_positives`, `max_false_negatives`, `max_latency_ms`
- `metrics`: `correct_outcomes`, `false_positives`, `false_negatives`, `latency_ms`
- `probes`: Rust capture and shared world-state daemon reachability results
- `safety`: origin allowlist enforcement and kill-switch halt checks
- `variants`: per-variant counterfactual result list
