# Ghost Hands Counterfactual Browser Gauntlet (`#1358`, Epic `#1093`)

A bounded, reusable parallel counterfactual browser gauntlet that evaluates the
same user objective (`load_fresh_report`) across 6 controlled application
variants in isolated contexts.

## Variants

| ID | Expected | Description |
| --- | --- | --- |
| `healthy` | `PASS` | Single visible button updates DOM with fresh report token |
| `hidden_display_none` | `FAIL` | Primary button hidden via CSS `display:none` |
| `disconnected_handler` | `FAIL` | Visible button with disconnected click handler |
| `stale_data` | `FAIL` | Interaction returns stale cached data |
| `duplicate_control_name` | `FAIL` | Two controls share the identical accessible name `Load Report` |
| `offline_as_empty` | `FAIL` | Offline network failure masquerades as an empty result |

## Usage

Deterministic self-test (no external browser required):

```bash
python scripts/cul_counterfactual_gauntlet.py --mode both --self-test --json --output receipt.json
```

Live CDP browser mode (reuses `fractalpus.ghost_hands.cdp_channel` isolated tabs):

```bash
python scripts/cul_counterfactual_gauntlet.py --mode both --use-browser --json --output receipt.json
```

## Receipt Schema (`fractalpus.ghost_hands.counterfactual_gauntlet.v1`)

- `correct_outcomes`, `false_positives`, `false_negatives`
- `sequential_ms`, `parallel_ms`, `speedup_ratio`
- `foreground_interference` (must be `0`)
- `variants`: per-variant result list
