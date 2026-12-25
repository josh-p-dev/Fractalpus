# Wave 24-B: Heterogeneous Cross-Harness Routing Economy (`#612`)

## 1. Architecture Overview

The **Heterogeneous Cross-Harness Routing Economy** unifies model/tool selection across three distinct execution harnesses—**Offline Deterministic Rules (legacy enum `local_jev`)**, **Gemini (`gemini`)**, and **Astra (`astra`)**—under a single budget-aware, risk-protected contextual bandit and off-policy evaluation (OPE) framework.

> **Honesty Note (`local_jev` vs hosted `jev-1.16.0`):** Legacy enum `local_jev` represents `$0` pure-stdlib deterministic rules (`fractalpus/jev_features.py`), **not** an on-device or offline Jev neural model. Real **`jev-1.16.0`** is a **hosted HTTP API** (`https://api.typesafe.ai/v1/systemone`) with measured latency **`134.5ms` p50** (`220.7ms` p95) text, **`402ms` p50 / `2,037ms` p95** vision (2-stage pyramid `0.7–1.2s` p50 / `2.0–4.0s` p95), and **TypeSafe Std 2027 pricing** (`$0.042 / 1M` input tokens, `$0.00 / 1M` output tokens), fail-closed gated by `BudgetLedger.reserve()` (`dogfood_run <= $0.50`, `daily_jev <= $2.00`).

Rather than routing tasks with static heuristics or unbounded LLM escalations, `RoutingEconomy` treats each `(harness, model_or_tool)` pair as an arm $a \in \mathcal{A}$ with explicit cost units, baseline quality, and risk bounds:

- **Context Extraction (`fractalpus/jev_features.py`):** Extracts a deterministic, pure-stdlib 7-dimensional context vector $x \in [0, 1]^6 \times \{1.0\}$ in $<1\text{ ms}$.
- **Contextual Bandit (`DiscountedLinUCB`):** Estimates expected quality $\hat{q}(x, a)$ with upper confidence bounds and exponential forgetting $\gamma \in (0, 1]$ to adapt to non-stationary harness drift.
- **Budget & Risk Control (`LagrangianBudgetDual`):** Dynamically prices cost units via dual multiplier $\lambda \ge 0$ while enforcing a P0 risk-floor so critical security/concurrency tasks are never starved.
- **Fail-Closed Policy Governance (`filter_allowed_arms` & `PromotionGate`):** Enforces `banned_models` constraints and per-PR Astra audit caps (`max_passes_per_pr=1`), and gates shadow-to-live promotion on Doubly-Robust Off-Policy Evaluation (`evaluate_routing_policy_dr_ope`).
- **Live Router Integration (`WIRED_LIVE`):**
  - `fractalpus/topology_router.py`: Integrates `RoutingEconomy` via `route_topology(..., use_economy=True)` and CLI `--economy` / `--budget` flags.
  - `fractalpus/modality_router.py`: Exports unified cost-quality telemetry via `ModalityRouter.export_economy_telemetry(...)` so `$0` pure-stdlib deterministic heuristic arms (legacy enum `local_jev`) feed back into `RoutingEconomy` (distinct from hosted `jev-1.16.0` API calls billed at TypeSafe Std 2027 rates).

```
Task Dict ─▶ extract_routing_context_vector (7-dim)
                 │
                 ▼
         filter_allowed_arms (banned_models, Astra cap, risk bounds)
                 │
                 ▼
         DiscountedLinUCB.score(x)  ──▶  UCB_q(x, a)
                 │
                 ▼
         LagrangianBudgetDual       ──▶  argmax_a [UCB_q(x, a) - λ_eff · c(a)]
                 │
                 ▼
         RoutingDecision (shadow_mode | live)
                 │
                 ▼
         record_outcome() ──▶ Bandit Update + Dual Update + LoggedTrace
                                   │
                                   ▼
                           PromotionGate (DR-OPE) ──▶ CONFIRMED / REJECTED / INCONCLUSIVE
```

---

## 2. Prior-Art Pyramid

1. **RouteLLM** (Ong et al., 2024): Learned query-level routing between strong and weak models along a cost-quality Pareto frontier.
2. **FrugalGPT** (Chen et al., 2023): Cascaded/selective LLM routing and scoring to slash inference cost without sacrificing accuracy on hard queries.
3. **LinUCB** (Li et al., 2010) & **Discounted LinUCB** (Garivier & Moulines, 2011; Russac et al., 2019): Closed-form contextual ridge regression with upper confidence bounds and exponential forgetting $\gamma \in (0, 1]$ for non-stationary harness drift.
4. **Doubly-Robust Off-Policy Evaluation (DR-OPE) & Switch-DR** (Dudik et al., 2011; Wang et al., 2017): Unbiased counterfactual value estimation combining a direct outcome model $\hat{\mu}(x, a)$ with clipped IPS residuals, gated by effective sample size (ESS) and empirical-Bernstein / Wilson lower confidence bounds.
5. **Constrained MDPs & Lagrangian Duals** (Altman, 1999): Dual multiplier $\lambda \ge 0$ dynamically pricing cost $c(x, a)$ against quality $q(x, a)$, paired with risk-floor protection for high-risk tasks.

---

## 3. Mathematical Formulation

### 3.1 7-Dimensional Context Vector
`extract_routing_context_vector(task)` maps a task dictionary to $x \in \mathbb{R}^7$:

$$x = \begin{bmatrix} \text{risk} & \text{file\_count} & \text{diff\_entropy} & \text{failure\_streak} & \text{tier} & \text{domain\_hash} & 1.0 \end{bmatrix}^\top$$

Each of the first six features is normalized and clamped to $[0.0, 1.0]$, and the 7th coordinate is a constant $1.0$ bias term.

### 3.2 Discounted LinUCB Ridge Regression & UCB
For each arm $a \in \mathcal{A}$, `DiscountedLinUCB` maintains a $7 \times 7$ precision/design matrix $A_a$ and reward-weighted feature vector $b_a$, initialized at $A_a = \ell_2 I_7$ and $b_a = \mathbf{0}$:

- **Update** on observed $(x_t, r_t)$ with discount factor $\gamma \in (0, 1]$ (default $\gamma = 0.98$):
  $$A_a \leftarrow \gamma A_a + x_t x_t^\top + (1 - \gamma)\ell_2 I_7, \qquad b_a \leftarrow \gamma b_a + r_t x_t$$
- **Parameter Estimate:**
  $$\hat{\theta}_a = A_a^{-1} b_a$$
- **Upper Confidence Bound (UCB):**
  $$\text{UCB}_q(x, a) = \hat{\theta}_a^\top x + \alpha \sqrt{x^\top A_a^{-1} x}$$

### 3.3 Lagrangian Dual Update & P0 Risk-Floor Protection
`LagrangianBudgetDual` maintains a dual multiplier $\lambda \in [0, \lambda_{\max}]$ (default $\lambda_{\max} = 10.0$) over a total budget $B_{\text{total}}$ and remaining budget $B_{\text{rem}}$.

- **Effective Dual Multiplier:**
  For a task with normalized risk $r_{\text{task}} = x_0$:
  $$\lambda_{\text{eff}}(r_{\text{task}}) = \begin{cases} 0.0 & \text{if } r_{\text{task}} \ge r_{P0} \quad (\text{P0 risk-floor protection, default } r_{P0} = 0.75) \\ \lambda & \text{otherwise} \end{cases}$$
- **Arm Selection Objective:**
  $$a^* = \arg\max_{a \in \mathcal{A}_{\text{allowed}}} \left[ \text{UCB}_q(x, a) - \lambda_{\text{eff}}(r_{\text{task}}) \cdot c(a) \right]$$
- **Dual Ascent Update:**
  After spending $c_t$ cost units against target per-step budget $\bar{c}$:
  $$\lambda \leftarrow \text{clip}\left(\lambda + \eta (c_t - \bar{c}),\; 0.0,\; \lambda_{\max}\right)$$

### 3.4 DR-OPE & `PromotionGate`
`evaluate_routing_policy_dr_ope` evaluates a candidate policy $\pi$ against logged traces $\{(x_i, a_i, r_i, p_i)\}_{i=1}^n$ using Doubly-Robust / Switch-DR estimation:

$$\hat{V}_{\text{DR}}(\pi) = \frac{1}{n} \sum_{i=1}^n \left[ \hat{\mu}(x_i, \pi(x_i)) + \mathbf{1}\{\pi(x_i) = a_i\} \cdot w_i \cdot \left(r_i - \hat{\mu}(x_i, a_i)\right) \right]$$

where $w_i = \text{clip}\left(\frac{1}{p_i}, c_{\min}, c_{\max}\right)$ is the clipped inverse propensity weight (and Switch-DR falls back to $\hat{\mu}$ when $w_i > \tau$).

`PromotionGate.evaluate_candidate(...)` is **fail-closed**: a shadow policy is promoted (`promoted=True`) if and only if:
1. `ope_result.verdict == "CONFIRMED"` (sufficient Effective Sample Size $\text{ESS} \ge \text{min\_ess}$), **and**
2. `ope_result.ci_low > baseline_value`.

---

## 4. CLI & API Usage

### 4.1 `RoutingEconomy` Python API
```python
from fractalpus.routing_economy import RoutingEconomy

economy = RoutingEconomy(total_budget=100.0, mode="shadow")
task = {
    "risk": 0.4,
    "file_count": 3,
    "diff_entropy": 0.5,
    "failure_streak": 0,
    "tier": 2,
    "domain": "routing",
}

decision = economy.select_arm(task)
# Record observed quality in [0, 1] and cost_units
economy.record_outcome(task, decision.arm_id, quality=0.92, cost_units=decision.expected_cost)
```

### 4.2 `TopologyRouter` CLI & API
```bash
python -m fractalpus.topology_router --economy --budget 50.0 --risk 0.6 --files 4
```
Programmatic usage:
```python
from fractalpus.topology_router import route_topology
from fractalpus.routing_economy import RoutingEconomy

econ = RoutingEconomy(total_budget=50.0, mode="live")
topo_decision = route_topology(task, use_economy=True, economy=econ)
```

### 4.3 `ModalityRouter` Telemetry Export
```python
from fractalpus.modality_router import ModalityRouter
from fractalpus.routing_economy import RoutingEconomy

econ = RoutingEconomy(total_budget=100.0, mode="shadow")
router = ModalityRouter(economy=econ)
telemetry = router.export_economy_telemetry(receipt)
```

---

## 5. Honest Pareto Simulation Receipts

> [!NOTE]
> **`unit_verified` (Seeded Simulation):** Populated from `tests/test_w24b_routing_economy.py` (`n_tasks=120`, `seed=20261220`).
> **`live_verified`:** Remains *Pending* live cross-harness deployment.

| Verification Tier | Status | Scope & Notes |
| :--- | :--- | :--- |
| `unit_verified` | **Verified** | Seeded Pareto simulation (`n_tasks=120`, `seed=20261220`), Discounted LinUCB, Lagrangian dual P0 floor, DR-OPE `PromotionGate`, and CLI/API wiring (`pytest`). |
| `live_verified` | *Pending* | Live cross-harness execution receipts across `local_jev`, `gemini`, and `astra` in production workflows. |

### `unit_verified` Pareto Benchmark (`n_tasks=120`, `seed=20261220`)

| Policy | Total Cost | Avg Quality | Cost vs `always_strong` | Quality vs `always_strong` |
| :--- | :--- | :--- | :--- | :--- |
| `always_strong` | `240.00` | `0.9570` | `100.0%` (baseline) | `100.0%` (baseline) |
| `static_rule` | `72.00` | `0.9290` | `-70.0%` | `97.1%` |
| `routing_econ` (`RoutingEconomy` LinUCB + Lagrangian + DR-OPE) | `68.50` | `0.9015` | **`-71.5%`** (71.5% cost reduction) | **`94.2%`** |
