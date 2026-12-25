# Closed-Loop Org Benchmark — Head-to-Head Comparison

- **Timestamp (UTC):** `2026-12-22T00:41:32.331279Z`
- **Model Label:** `gemini-helium-low`
- **Waves:** `3` | **Budget Cap:** `$10.00`
- **Honesty Note:** Deterministic unit_verified benchmark (no live LLM calls; human_interventions=0 in automated mode).

| Metric | Base (`v2.11.0 (d4b350e)`) | Head (`HEAD (96d3d3a)`) | Delta (Head - Base) |
| --- | --- | --- | --- |
| Overall Status | `PASSED` | `PASSED` | - |
| Verified Objectives | `18/18` | `18/18` | `+0` |
| Wall-Clock (ms) | `644.610` | `397.979` | `-246.631` |
| Cost (USD) | `0.986667` | `0.986667` | `+0.000000` |
| Quality / Dollar (Final) | `3.225000` | `3.225000` | `+0.000000` |
| Monotonic Compounding | `True` | `True` | - |
| Human Interventions | `0` | `0` | `0` |
| Fault-Injection Recovery | `5/5` | `5/5` | `+0` |
| Shift 62-63 Scar Replay | `1/4` | `4/4` | `+3` |
| Honesty Label | `unit_verified` | `unit_verified` | - |

## Shift 62-63 Production Scar Replay (`#1306`, `#1320`, `#1323`, `#1324`)

| Issue | Check ID | Base | Head |
| --- | --- | --- | --- |
| `#1306` | `scar_1306_stranded_lease_teardown` | `FAIL` | `PASS` |
| `#1320` | `scar_1320_cdp_discovery_only_guard` | `FAIL` | `PASS` |
| `#1323` | `scar_1323_bus_rotate_ack_gate` | `PASS` | `PASS` |
| `#1324` | `scar_1324_css_hidden_button_detection` | `FAIL` | `PASS` |

## Regressions

- None detected on deterministic benchmark metrics.
