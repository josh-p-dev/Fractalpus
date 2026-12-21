# Wave 23-D: CUL v2 Visual PR Verification (`VisualPrGate`)

`VisualPrGate` (`fractalpus/cul/visual_pr_gate.py`) provides deterministic, cost-gated visual and structural regression verification for pull requests in both headless CI (`headless_ci`) and live owned-window DXGI capture (`live_dxgi`) modes.

---

## 1. Architecture (Box A + Box Z)

`VisualPrGate` combines two complementary layers:

### Box A — Perceptual Visual Regression + Structural Invariants
- **Pure-stdlib visual & structural comparator** supporting PNG, PPM, SVG, and HTML snapshots without heavy external browser dependencies.
- **Coarse-to-fine tile-grid comparison**: Computes normalized cross-correlation (NCC), an SSIM-proxy, and delta hashing per tile to prune unchanged tiles at `$0.00`.
- **SVG/DOM structural invariant checks**:
  - Valid XML parsing
  - Non-zero `viewBox`
  - Zero broken asset links
  - Zero blank-frame collapse
  - `prefers-reduced-motion` / zero `<script>` enforcement

### Box Z — Authorized Zero-Stealth CUL + Jev Coarse-to-Fine Pyramid
- **Fail-closed kill-switch**: Checks `FRACTALPUS_CUL_KILL_SWITCH` and `.ops/cul_kill_switch`, raising `KillSwitchError` immediately when active.
- **Owned-window DXGI capture**: Uses `NativeBridge` origin validation and Rust DXGI `cul_cli.exe` (`live_cockpit_qa.probe_rust_dxgi_cul`) for authorized, zero-stealth window capture.
- **`JevVisualPyramid` selective escalation**: Escalates changed regions of interest (ROIs) to a Tier-3 VLM **only** when local confidence is below `confidence_threshold` **and** `paid_budget_usd > 0` (with `allow_tier3_vlm=True`).

---

## 2. Tier 0–3 Escalation Pipeline

| Tier | Name | Cost | Purpose |
| --- | --- | --- | --- |
| **Tier 0** | Structural & Kill-Switch Invariants | `$0.00` | Kill-switch check, XML validity, non-zero `viewBox`, broken links, blank-frame collapse, `<script>` / reduced-motion checks. |
| **Tier 1** | Coarse-to-Fine Tile Grid (NCC + SSIM-proxy) | `$0.00` | Prunes unchanged tiles (`tiles_pruned / tiles_total`) and computes `tier1_confidence`. |
| **Tier 2** | Shifted-ROI Tolerance | `$0.00` | Evaluates localized pixel/ROI shifts against `roi_shift_tolerance_px` to distinguish layout jitter from true regressions. |
| **Tier 3** | Selective VLM Escalation (`JevVisualPyramid`) | Budget-gated | Invoked only if `tier1_confidence < confidence_threshold`, `allow_tier3_vlm=True`, and `paid_budget_usd > 0.0`. |

---

## 3. Configuration & `VisualPrReceipt` Schema

### `VisualPrGateConfig`
- `tile_grid: tuple[int, int] | None = None`
- `overlap_ratio: float = 0.20`
- `tile_diff_threshold: float = 0.02`
- `ssim_min_threshold: float = 0.92`
- `confidence_threshold: float = 0.85`
- `roi_shift_tolerance_px: int = 4`
- `paid_budget_usd: float = 0.0`
- `kill_switch_path: str | Path | None = None`
- `cul_cli_bin: str | Path | None = None`
- `hwnd: str | None = None`
- `allow_tier3_vlm: bool = False`

### `VisualPrReceipt` (`schema_version = "1.0"`)
- `schema_version`: `"1.0"`
- `verdict`: `"PASS" | "WARN" | "FAIL"`
- `mode`: `"headless_ci" | "live_dxgi"`
- `baseline_sha256`: SHA-256 digest of baseline artifact
- `candidate_sha256`: SHA-256 digest of candidate artifact
- `tiles_total`: Total tiles evaluated
- `tiles_pruned`: Unchanged tiles pruned at `$0.00`
- `prune_ratio`: `tiles_pruned / tiles_total`
- `mutated_tiles`: List of `TileDiffResult` (`tile_id`, `bbox_px`, `mean_abs_diff`, `ssim_proxy`, `ncc_score`, `mutated`, `shift_px`)
- `tier0_passed`: Boolean indicating Tier-0 structural & invariant pass
- `tier0_findings`: List of Tier-0 invariant findings
- `tier1_confidence`: Local confidence score from Tier-1 tile comparison
- `tier2_roi_shifts`: Detected ROI shift diagnostics
- `tier3_escalated`: Boolean indicating whether Tier-3 VLM was invoked
- `tier3_cost_usd`: Cost incurred by Tier-3 VLM
- `total_cost_usd`: Total verification cost in USD
- `kill_switch_clear`: Boolean confirming kill-switch was not triggered
- `zero_stealth_verified`: Boolean confirming authorized zero-stealth operation
- `dxgi_probe`: Optional DXGI probe metadata in `live_dxgi` mode
- `markdown_table`: Formatted PR comment summary table
- `timestamp_utc`: ISO-8601 UTC timestamp
- `to_dict() -> dict[str, Any]`: Serializes the receipt to a JSON-compatible dictionary

---

## 4. Pool & CLI Integration

### `cul_pool.run_visual_pr_gate`
`fractalpus/cul_pool.py` exposes `run_visual_pr_gate(...)` both as:
1. A module-level function delegating to `fractalpus.cul.visual_pr_gate.run_visual_pr_gate`.
2. A method on `CulSessionPool` that checks pool kill-switch state before delegating.

### `live_cockpit_qa --pr-verify`
`fractalpus/cul/live_cockpit_qa.py` provides `run_pr_verify_qa(baseline, candidate, ...)` and CLI flags:
```bash
python -m fractalpus.cul.live_cockpit_qa --pr-verify --baseline <baseline_path> --candidate <candidate_path>
```
Optional `--cul-bin` and `--hwnd` flags enable `probe_rust_dxgi_cul` integration for `live_dxgi` verification.

### `north_star_cul_demo --pr-gate-demo`
`scripts/north_star_cul_demo.py` provides `run_pr_gate_demo(...)` and the `--pr-gate-demo` CLI flag:
```bash
python scripts/north_star_cul_demo.py --pr-gate-demo
```
This exercises `VisualPrGate` on a clean pass pair as well as injected negative controls (broken XML, zero `viewBox`, pixel regression).
