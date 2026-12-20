# Collective IQ Blackboard, Causal Graveyard, Plan Crossover & Civic Peer Accountability

> **Module:** `fractalpus.blackboard_g1` (Epic G-1, `#349`)  
> **Runtime:** Pure Python 3.10+ standard library (zero third-party runtime dependencies)  
> **Status:** Contract & documentation specified — execution receipts must be cited from live test runs (see [Falsification Protocol](#3-falsification-protocol-exp-g1-1exp-g1-4)).

---

## 1. Overview & Prior-Art Grounding

`fractalpus.blackboard_g1` unites two cross-disciplinary recombinations into a single, dependency-free module for multi-agent coordination, memory hygiene, falsifiable candidate selection, and peer review accountability:

- **Recombination 2 (`PlanSearch` + `S*` × 1-Pass `ColMAD` × Bi-Temporal Causal Graveyard):** Replaces repeated code sampling, unguided multi-round debate, and stale vector memory with natural-language plan diversification, execution-grounded distinguishing inputs, evidence-saturated 1-pass resolution, and anytime-valid scar quarantine.
- **Recombination 3 (`BTS`-as-Calibration × Receipt-Gated Counterexample Bounties × `MiniRep`/`RepuNet` Damping):** Replaces rubber-stamping and endless nitpick loops with execution-receipt bounties, slot-decayed fingerprint deduplication, Brier calibration, and damped historical reputation under a 1-pass audit cap.

### Architecture Flow

```mermaid
flowchart LR
    subgraph Core["fractalpus.blackboard_g1 (Pure Stdlib)"]
        BB["StigmergicBlackboard (TTL + Salience)"]
        CG["CausalGraveyard (Bi-Temporal + E-Process)"]
        PC["PlanCrossoverEngine (PlanSearch + S* + 1-Pass)"]
        PR["PeerReputationLedger (Receipts + Brier + Slashing)"]
    end

    subgraph Adapters["External Adapter Boundary"]
        RK["Semantic ranker(entry, now) -> float"]
        SB["Sandboxed candidate_fn & expected_predicate"]
        TR["Test Runner -> ExecutionReceipt (SHA-256)"]
        FS["Injected Path (Atomic Temp + fsync + replace)"]
    end

    RK -->|"scored after expiry filter"| BB
    SB -->|"executes branches & probes"| PC
    TR -->|"verified exit_code & digest"| PR
    FS <-->|"save / load JSON"| BB
    FS <-->|"save / load JSON"| CG
    FS <-->|"save / load JSON"| PR
    PC -->|"failure scars"| CG
    PR -->|"calibrated peer signals"| BB
```

### Subsystem Grounding

#### 1.1 Stigmergic Blackboard (`StigmergicBlackboard`)
Grounded in Pierre-Paul Grassé's (1959) **stigmergy** (indirect coordination via decaying environmental traces), **Hearsay-II** (Erman et al., 1980) opportunistic knowledge sources over a shared blackboard, and **`bMAS` / `LbMAS`** (`arXiv:2507.01701`, `arXiv:2510.01285`), which decouple a shared public blackboard from private agent reflection. Together these eliminate $O(N^2)$ all-to-all agent chatter and unbounded context bloat through TTL decay, salience ranking, strict `< 800`-character prompt injection budgets, and independent per-consumer delivery tracking.

#### 1.2 Bi-Temporal Causal Episodic Graveyard (`CausalGraveyard`)
Grounded in **`Zep` / `Graphiti`** (`arXiv:2501.13956`) bi-temporal edges (`valid_at` / `invalid_at`) paired with explicit causal ancestry and descendant links (`parent_scar_id`, `caused_by`, `episode_id`). To prevent noisy false-positive guards from permanently freezing valid work, scar health is monitored by a Wald (1945) **Sequential Probability Ratio Test (SPRT) / anytime-valid e-process** ($\alpha = 0.05$, quarantine threshold $1 / \alpha = 20.0$). This automatically quarantines noisy false-positive scars while preserving valid repeat-mistake guards without optional-stopping Type I error inflation.

#### 1.3 Plan-Space Search & 1-Pass Crossover (`PlanCrossoverEngine`)
Grounded in **`PlanSearch`** (`arXiv:2409.03733`) natural-language plan diversification before execution, **`S*`** (`arXiv:2502.14382`) executable distinguishing inputs that force behavioral divergence across candidate implementations, and 1-pass **`ColMAD` / `Dissent` / `Refute-or-Promote`** (`arXiv:2612.02981`, `arXiv:2604.19049`) evidence-saturation stopping.

> **Why unguided multi-round MAD is banned:** Empirical audits — *Debate or Vote* (`arXiv:2508.17536`), *Talk Isn't Always Cheap* (`arXiv:2509.05396`), and *Can LLM Agents Really Debate?* (`arXiv:2511.07784`) — show that under matched token budgets, unguided multi-round Multi-Agent Debate (MAD) behaves as a **martingale** whose gains stem almost entirely from majority voting, while sycophancy causes accuracy drops even when stronger models outnumber weaker ones. Consequently, `PlanCrossoverEngine` hard-gates resolution to `max_colmad_rounds == 1` and resolves ties strictly via execution witnesses and canonical ordering.

#### 1.4 Civic Peer Accountability (`PeerReputationLedger`)
Grounded in **Bayesian Truth Serum (`BTS`)** (Prelec, 2004) as revisited in *Bayesian Truth Serum for LLMs?* (ICML 2026 Workshop), **Brier scoring**, and **`MiniRep` / `RepuNet`** historical reputation damping (grouped with `AgentAuditor` / `BTS-for-LLMs` / `MiniRep` / `RepuNet`: `arXiv:2602.09341`, `arXiv:2609.39297`, `arXiv:2505.05029`). Because shared pretraining across LLM reviewers violates the conditional independence assumption required for raw BTS voting, raw BTS vote overrides underperform majority voting; therefore, BTS + Brier scoring is restricted strictly to **reviewer calibration, abstention, and reputation weighting**. Counterexample bounties are gated by cryptographic execution receipts (`exit_code != 0`, non-empty `failing_test`, matching SHA-256 output digest), deduplicated with slot decay per fingerprint, and bounded by a 1-pass audit cap.

---

## 2. Public API Contracts (`fractalpus.blackboard_g1`)

> **Fail-Closed Error Invariant:** The module never coerces missing, invalid, tampered, or stale inputs into silent passes. Invalid arguments, bad kinds, cyclic ancestry, out-of-range probabilities, or `max_colmad_rounds > 1` raise typed `ValueError`; unresolved/quarantined/invalidated states are represented explicitly.

### 2.1 `StigmergicBlackboard`

- **Constants:**
  - `ENTRY_KINDS: frozenset[str] = frozenset({"hypothesis", "verdict", "peer_signal", "attestation", "dispute"})`
  - `DEFAULT_INJECTION_BUDGET_CHARS: int = 799` (strict `< 800` characters)
- **`@dataclass(frozen=True) class BlackboardEntry`:**
  - `artifact_id: str`
  - `kind: str` (validated against `ENTRY_KINDS`)
  - `author_id: str`
  - `summary: str`
  - `salience: float` (`0.0 <= salience <= 1.0`)
  - `created_at: float` (epoch seconds)
  - `ttl_seconds: float` (`> 0`)
  - `scope_tags: tuple[str, ...] = ()`
  - `payload: dict[str, Any] = field(default_factory=dict)`
  - `is_expired(now: float) -> bool`
  - `ttl_decay_factor(now: float) -> float` (`max(0.0, 1.0 - age / ttl_seconds)`, `0.0` if expired)
- **`@dataclass class DeliveryRecord`:**
  - `artifact_id: str`, `consumer_id: str`, `delivered_at: float`, `consumed_at: float | None = None`
- **Methods on `StigmergicBlackboard`:**
  - `__init__(self, path: Path | str | None = None, ranker: Callable[[BlackboardEntry, float], float] | None = None, max_injection_chars: int = 799)` — enforces strict `< 800`-char ceiling; default ranker is `entry.salience * entry.ttl_decay_factor(now)`.
  - `publish(self, entry: BlackboardEntry) -> BlackboardEntry` — stores entry and persists atomically if `path` is set.
  - `deliver(self, artifact_id: str, consumer_id: str, now: float | None = None) -> DeliveryRecord` — keys strictly by `(artifact_id, consumer_id)`; delivering to consumer A never blocks or mutates consumer B; leaves `consumed_at = None` (`delivered != consumed`).
  - `acknowledge_consumed(self, artifact_id: str, consumer_id: str, now: float | None = None) -> DeliveryRecord` — sets `consumed_at` for `(artifact_id, consumer_id)` only after receipt.
  - `pending_for_consumer(self, consumer_id: str, now: float | None = None, include_delivered_unconsumed: bool = True) -> list[BlackboardEntry]` — returns non-expired entries not yet consumed by `consumer_id`.
  - `query_ranked(self, *, now: float | None = None, k: int = 5, consumer_id: str | None = None, scope_tags: Iterable[str] | None = None, kinds: Iterable[str] | None = None, exclude_consumed: bool = False) -> list[BlackboardEntry]` — **filters expired entries before ranking** (zero stale resurrection even with custom `ranker(entry, now) -> float`), filters optional `scope_tags`/`kinds`/unconsumed, sorts deterministically by `(-score, -created_at, artifact_id)`, returns top-`k`.
  - `render_injection(self, *, now: float | None = None, consumer_id: str | None = None, max_chars: int | None = None, k: int = 10, scope_tags: Iterable[str] | None = None) -> str` — renders ranked non-expired entries strictly under `< 800` chars (`len(rendered) < 800`).
  - `save(self) -> None` / `classmethod load(cls, path: Path | str, ranker: Callable[[BlackboardEntry, float], float] | None = None) -> StigmergicBlackboard` — atomic same-directory temp file + `flush` + `os.fsync` + `os.replace`.

### 2.2 `CausalGraveyard`

- **`@dataclass class CausalScar`:**
  - `scar_id: str`, `signature: str`, `summary: str`
  - `valid_at: float`, `invalid_at: float | None = None`
  - `parent_scar_id: str | None = None`, `caused_by: tuple[str, ...] = ()`, `episode_id: str = ""`, `scope_tags: tuple[str, ...] = ()`
  - `e_value: float = 1.0` (anytime-valid sequential test statistic)
  - `status: str = "active"` (`"active" | "quarantined" | "invalidated"`)
  - `true_prevent_count: int = 0`, `false_alarm_count: int = 0`
- **Methods on `CausalGraveyard`:**
  - `__init__(self, path: Path | str | None = None, quarantine_threshold: float = 20.0)` (`1 / alpha` for `alpha = 0.05`).
  - `record_scar(self, scar: CausalScar) -> CausalScar` — validates `parent_scar_id` is acyclic if present; persists atomically if `path` is set.
  - `invalidate_scar(self, scar_id: str, invalid_at: float) -> CausalScar` — sets bi-temporal `invalid_at` and updates status without erasing audit history.
  - `is_valid_at(self, scar: CausalScar, at_time: float) -> bool` — `scar.valid_at <= at_time and (scar.invalid_at is None or at_time < scar.invalid_at)`.
  - `update_guard_e_value(self, scar_id: str, *, false_positive: bool, lr_fp: float = 2.5, lr_tp: float = 0.5) -> CausalScar` — if `false_positive=True`, multiplies `e_value *= lr_fp` and increments `false_alarm_count`; else multiplies `e_value *= lr_tp` (unfloored to preserve the anytime-valid guarantee) and increments `true_prevent_count`. Automatically transitions `status = "quarantined"` when `e_value >= self.quarantine_threshold`.
  - `query_active(self, *, at_time: float | None = None, scope_tags: Iterable[str] | None = None, include_quarantined: bool = False) -> list[CausalScar]`
  - `causal_ancestry(self, scar_id: str) -> list[CausalScar]` — walks `parent_scar_id` chain to root with cycle guard.
  - `causal_descendants(self, scar_id: str) -> list[CausalScar]` — returns downstream scars linked via `parent_scar_id` or `caused_by`.
  - Atomic `save(self) -> None` / `classmethod load(cls, path: Path | str) -> CausalGraveyard`.

### 2.3 `PlanCrossoverEngine`

- **`@dataclass(frozen=True) class PlanBranch`:**
  - `branch_id: str`, `plan_summary: str`, `mechanisms: tuple[str, ...]`, `candidate_fn: Callable[[Any], Any]`, `confidence: float = 0.5`
- **`@dataclass(frozen=True) class DistinguishingInput`:**
  - `input_id: str`, `payload: Any`, `expected_predicate: Callable[[Any], bool]`, `description: str = ""`
- **`@dataclass(frozen=True) class CrossoverResult`:**
  - `selected_branch_id: str`, `branch_scores: dict[str, int]`, `distinguishing_witnesses: tuple[str, ...]`, `colmad_rounds_executed: int` (strictly `<= 1`), `evidence_saturated: bool`, `synthesized_mechanisms: tuple[str, ...]`, `order_invariant_digest: str` (canonical SHA-256)
- **Methods on `PlanCrossoverEngine`:**
  - `diversify_plans(self, branches: Sequence[PlanBranch], min_jaccard_distance: float = 0.25) -> list[PlanBranch]` — filters near-duplicate natural-language plans with canonical `branch_id` ordering.
  - `find_distinguishing_inputs(self, branches: Sequence[PlanBranch], probe_inputs: Sequence[DistinguishingInput]) -> list[DistinguishingInput]` — executes candidates (catching exceptions as distinct error signatures) and retains `S*` inputs whose outputs or pass-results differ across branches.
  - `evaluate_and_crossover(self, branches: Sequence[PlanBranch], probe_inputs: Sequence[DistinguishingInput], *, max_colmad_rounds: int = 1) -> CrossoverResult` — hard-gates `max_colmad_rounds == 1` (rejects `> 1`), canonicalizes branch order by `branch_id` before evaluation for strict permutation invariance, selects deterministically by `(-pass_count, -distinguishing_pass_count, branch_id)`, synthesizes non-conflicting `synthesized_mechanisms` from verified passing branches, and computes `order_invariant_digest`.

### 2.4 `PeerReputationLedger`

- **`@dataclass(frozen=True) class ExecutionReceipt`:**
  - `exit_code: int`, `failing_test: str`, `output_text: str`, `output_sha256: str`
  - `is_valid_counterexample() -> bool` — returns `True` iff `exit_code != 0`, `failing_test` is non-empty, and `hashlib.sha256(output_text.encode("utf-8")).hexdigest() == output_sha256`.
- **`@dataclass(frozen=True) class PeerAuditRecord`:**
  - `audit_id: str`, `reviewer_id: str`, `pr_id: str`, `predicted_defect_prob: float` (`0.0 <= p <= 1.0`), `claimed_defect: bool`, `actual_defect: bool | None = None`, `receipt: ExecutionReceipt | None = None`, `bounty_awarded: float = 0.0`, `brier_score: float | None = None`
- **Methods on `PeerReputationLedger`:**
  - `__init__(self, path: Path | str | None = None, initial_reputation: float = 1.0, min_reputation: float = 0.05, max_reputation: float = 2.0, max_audits_per_pr: int = 1, base_bounty: float = 10.0, slot_decay: float = 0.5, bounty_floor: float = 0.5)`
  - `submit_audit(self, *, audit_id: str, reviewer_id: str, pr_id: str, predicted_defect_prob: float, claimed_defect: bool, receipt: ExecutionReceipt | None = None) -> PeerAuditRecord` — enforces the strict 1-pass audit cap (`max_audits_per_pr == 1`, including on `load()`), requires valid counterexample receipt for bounty payout, and applies slot decay `base_bounty * (slot_decay ** prior_claims_on_fingerprint)` (bounded by `bounty_floor`) keyed on `(pr_id, failing_test, output_sha256)`.
  - `resolve_outcome(self, audit_id: str, *, actual_defect: bool) -> PeerAuditRecord` — computes Brier score `(predicted_defect_prob - (1.0 if actual_defect else 0.0)) ** 2` and updates reputation bounded in `[min_reputation, max_reputation]`:
    - **Rubber-stamper slash** (`not claimed_defect and actual_defect`): multiplicative penalty `*= 0.55`.
    - **Nitpicker slash** (`claimed_defect and not actual_defect`): multiplicative penalty `*= 0.65` and revokes unearned bounty.
    - **Calibrated hit / true clean pass:** bounded reputation reward (favoring receipt-backed true counterexamples).
  - `reputation(self, reviewer_id: str) -> float`
  - `mean_brier_score(self, reviewer_id: str) -> float | None`
  - `effective_vote_weight(self, reviewer_id: str) -> float` — `reputation * (1.0 - min(0.9, mean_brier))`.
  - Atomic `save(self) -> None` / `classmethod load(cls, path: Path | str) -> PeerReputationLedger`.

---

## 3. Falsification Protocol (`EXP-G1-1..EXP-G1-4`)

| Gate ID | Hypothesis / Test Scope | Pass Criteria | Fail Condition | Failure Mode Guarded |
|---|---|---|---|---|
| **EXP-G1-1** | Salience-ranked retrieval vs. FIFO on mixed-salience + expired corpus; delivery state; persistence; custom ranker | Beats FIFO precision@k; `0` expired resurrection (incl. custom ranker); `len(render_injection()) < 800`; `(artifact_id, consumer_id)` `delivered != consumed`; atomic `save`/`load` round-trip | Any expired entry returned, injection `>= 800` chars, consumer cross-blocking, or corrupted persistence | Stale context poisoning, prompt bloat, lost deliveries |
| **EXP-G1-2** | Bi-temporal point-in-time queries, causal graph traversal, and e-process auto-quarantine | Accurate `valid_at`/`invalid_at` filtering and ancestry/descendant traversal; noisy FP scar transitions to `"quarantined"`; valid repeat-mistake scar remains `"active"` | Cyclic ancestry accepted, invalidated scars resurrected, noisy FP scar stays active, or valid scar wrongly quarantined | False-positive guard lockouts & repeat-mistake regressions |
| **EXP-G1-3** | 2-branch `PlanSearch` + `S*` distinguishing-input selection vs. single-shot / correlated majority vote | Beats single-shot & correlated majority vote on seeded bug benchmark; 100% permutation invariance of selection & `order_invariant_digest`; `colmad_rounds_executed == 1`; rejects `max_colmad_rounds > 1`; synthesizes non-conflicting mechanisms | Order-dependent winner/digest, multi-round debate accepted, or distinguishing input ignored | Mode collapse, sycophantic debate drift, order bias |
| **EXP-G1-4** | Receipt-gated counterexample bounties, slot-decay deduplication, and Brier/reputation damping | Rejects missing, `exit_code == 0`, or tampered-SHA receipts; slot decay reduces duplicate fingerprint payouts; both rubber-stampers and nitpickers slashed below calibrated receipt-backed reviewers | Unverified bounty payout, full payout on duplicate fingerprint, or miscalibrated reviewers outranking calibrated peers | Sycophantic rubber-stamping, nitpick farming, bounty gaming |

### Reproduction Commands

```bash
# Run the full Epic G-1 falsification suite
pytest -q tests/test_blackboard_g1.py

# Target a single gate by keyword selector (replace pattern with matching test name)
pytest -q tests/test_blackboard_g1.py -k "exp_g1_1"

# Verify repository public hygiene (must exit 0)
python -B scripts/check_public_hygiene.py
```

*(Selector convention: `-k` filters against test names in `tests/test_blackboard_g1.py`; do not assume exact function names without inspecting the test file.)*

> **Honesty Note:** This document specifies the frozen architecture contract and falsification protocol only. It does **not** record executed test receipts and makes no claim that `tests/test_blackboard_g1.py` has already passed; attach live command outputs when verifying implementation PRs.

---

## 4. External Adapter Boundary

- **Zero External Dependencies:** `fractalpus.blackboard_g1` uses Python 3.10+ stdlib only.
- **Public-Safe Boundary:** Zero private coupling, zero hardcoded internal repositories, zero machine-local paths, and zero credentials or secrets.
- **Explicit Adapter Seams:**
  1. **Semantic Ranker (`ranker(entry, now) -> float`):** Optional scoring callback injected into `StigmergicBlackboard`; expiry filtering always executes *before* the callback runs.
  2. **Execution Sandbox (`candidate_fn`, `expected_predicate`):** Callables passed into `PlanCrossoverEngine` execute inside the caller's isolation boundary; the module catches raised exceptions as distinct error signatures.
  3. **Test Runner (`ExecutionReceipt`):** External test runners produce `exit_code`, `failing_test`, `output_text`, and `output_sha256`; `PeerReputationLedger` verifies digest integrity before awarding bounties.
  4. **Persistence Path (`path: Path | str | None`):** Callers inject target JSON paths; writes use same-directory temp file + `flush` + `os.fsync` + `os.replace`.
- **Repository Invariant:** `scripts/*.py` count remains strictly unchanged (`31`), and all module inputs obey fail-closed validation.

### Reason & Expiry for Key Design Invariants

| Invariant | Reason | Evidence That Would Revisit |
|---|---|---|
| `< 800`-char injection ceiling (`DEFAULT_INJECTION_BUDGET_CHARS = 799`) | Bounds prompt context overhead and forces salience discipline over log dumping | Controlled benchmarks showing larger injected windows improve task pass rate without raising latency or stale interference |
| `max_colmad_rounds == 1` | Prevents martingale drift and sycophancy tax observed in unguided multi-round MAD (`arXiv:2508.17536`, `arXiv:2509.05396`, `arXiv:2511.07784`) | Matched-budget empirical evidence that structured round `> 1` execution-grounded exchange beats 1-pass `S*` crossover |
| `quarantine_threshold = 20.0` (`alpha = 0.05`) | Standard anytime-valid Type I error control for sequential false-positive detection (Wald, 1945) | Long-horizon telemetry showing either excessive valid-scar quarantine (raise threshold) or unacceptable FP lag (tune `lr_fp`/`lr_tp`) |
| Raw BTS voting ban | Shared LLM pretraining breaks conditional independence required by Prelec (2004) | Empirical verification on decorrelated model ensembles demonstrating raw BTS outperforms majority voting on accuracy as well as calibration |
