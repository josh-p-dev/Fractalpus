# Wave 20: L-5 Heterogeneous Tiering & Adaptive Topology Arena

**Epic References:** Mega-Epic `M` (`#360`), Mega-Epic `L` (`#359`), `#316`, `#346`  
**Generated (UTC):** `2026-12-20T14:22:53Z`  
**Benchmark:** `topology_arena_l5` (`seed=2026`, `n_tasks=24` paired tasks, `6` per stratum across `parallel`, `sequential`, `hierarchical`, `hybrid`)  
**Overall Verdict (`adaptive_router` vs `single_agent`):** **INCONCLUSIVE**

---

## 1. W19-D `L-4` Falsification Context

In Wave 19-D (`L-4`), homogeneous 4-tier hierarchy underperformed simpler baselines:

- `fractalpus_4tier`: **`0.375` `pass@1`** at **`1.51x` token cost**
- `flat_peer_guild`: **`0.542` `pass@1`**
- `strong_single_agent`: **`0.500` `pass@1`**

`L-5` addresses this falsification along two axes:
1. **Heterogeneous Tiering (`heterogeneous_4tier`):** Replacing uniform model/tier allocation with role-appropriate tiering to reduce coordination overhead (`mean_coord_tokens`: `620.0` vs `970.0` in `homogeneous_4tier`; `mean_tokens`: `4132.0` vs `5138.4`).
2. **Adaptive Topology Routing (`adaptive_router`):** Routing tasks dynamically across `parallel`, `sequential`, `hierarchical`, and `hybrid` DAGs instead of forcing every task through a fixed 4-tier hierarchy.

---

## 2. Measured `L-5` Pareto Frontier Evidence

### 2.1 Arm Summaries (`n = 24` paired tasks)

| Arm | `pass@1` | Wilson 95% CI | Mean Tokens | Mean Coord Tokens | Mean Latency (s) | Provenance |
|---|---:|---|---:|---:|---:|---|
| `single_agent` | `0.5000` (`12/24`) | `[0.3143, 0.6857]` | `3348.0` (`3347.96`) | `0.0` | `32.21` | `simulated` |
| `flat_peer_guild` | `0.7083` (`17/24`) | `[0.5083, 0.8509]` | `3782.7` (`3782.67`) | `420.0` | `25.68` | `simulated` |
| `homogeneous_4tier` | `0.4583` (`11/24`) | `[0.2789, 0.6493]` | `5138.4` (`5138.38`) | `970.0` | `42.86` | `simulated` |
| `heterogeneous_4tier` | `0.4583` (`11/24`) | `[0.2789, 0.6493]` | `4132.0` (`4132.00`) | `620.0` | `33.23` | `simulated` |
| `adaptive_router` | `0.7083` (`17/24`) | `[0.5083, 0.8509]` | `3487.7` (`3487.71`) | `340.0` | `24.37` | `simulated` |

**Pareto Frontier over `(latency_s, tokens, pass@1)`:** `single_agent`, `adaptive_router`.

### 2.2 Paired Comparisons

| Comparison | Discordant (`+/-`) | Delta `pass@1` | Paired Bootstrap 95% CI | McNemar Exact `p` | Sign-Flip `p` | Verdict |
|---|---:|---:|---|---:|---:|---|
| `flat_peer_guild_vs_single_agent` | `7 / 2` | `+0.2083` | `[-0.0417, +0.4167]` | `0.1797` (`0.179687`) | `0.1797` (`0.179688`) | **INCONCLUSIVE** |
| `homogeneous_4tier_vs_single_agent` | `3 / 4` | `-0.0417` | `[-0.2500, +0.1667]` | `1.0000` | `1.0000` | **INCONCLUSIVE** |
| `heterogeneous_4tier_vs_single_agent` | `3 / 4` | `-0.0417` | `[-0.2500, +0.1667]` | `1.0000` | `1.0000` | **INCONCLUSIVE** |
| `adaptive_router_vs_single_agent` | `8 / 3` | `+0.2083` | `[-0.0417, +0.4583]` | `0.2266` (`0.226563`) | `0.2266` (`0.226562`) | **INCONCLUSIVE** |
| `single_agent_vs_homogeneous_4tier` | `4 / 3` | `+0.0417` | `[-0.1667, +0.2500]` | `1.0000` | `1.0000` | **INCONCLUSIVE** |
| `flat_peer_guild_vs_homogeneous_4tier` | `8 / 2` | `+0.2500` | `[+0.0000, +0.4583]` | `0.1094` (`0.109375`) | `0.1094` (`0.109375`) | **INCONCLUSIVE** |
| `heterogeneous_4tier_vs_homogeneous_4tier` | `2 / 2` | `+0.0000` | `[-0.1667, +0.1667]` | `1.0000` | `1.0000` | **INCONCLUSIVE** |
| `adaptive_router_vs_homogeneous_4tier` | `9 / 3` | `+0.2500` | `[-0.0417, +0.5000]` | `0.1460` (`0.145996`) | `0.1460` (`0.145996`) | **INCONCLUSIVE** |

Every paired comparison carries `p > 0.05` and a bootstrap 95% CI spanning `0.0`, so the overall verdict is **INCONCLUSIVE** at `n = 24`.

---

## 3. Honesty Ladder Separation

- **`unit_verified`:** Benchmark script syntax and deterministic execution (`seed=2026`, `n_tasks=24`) completed and emitted `evaluation_report.json`, `evaluation_report.md`, and `receipts_sha256.json`.
- **`measured_benefit`:** **Simulated only** (`provenance: "simulated"`, `router_available: true`).
- **`live_verified`:** **NOT yet live-verified** with real LLM calls.

---

## 4. Exact Command Receipts & SHA-256 Provenance

Command (relative paths only):

```bash
python benchmarks/topology_arena_l5.py --output-dir runs/topology_arena_l5
```

Artifact SHA-256 hashes (`receipts_sha256.json`):

- `evaluation_report.json`: `cf48161f47fb947b04ef5136f8842431763a2408388874a34378941c707e33f6`
- `evaluation_report.md`: `1c65a96d09a38fcbc517cf86bae30ea171769b6cd11162d96a4778a24fbc7d2f`
