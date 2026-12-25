# Stigmergy Workflow Compiler (`stigmergy_compiler` + `PheromoneBlackboard`)

**Module:** `fractalpus/stigmergy_compiler.py`  
**Runtime:** Pure Python 3.10+ standard library only (`python -I` compatible, zero third-party dependencies).

---

## 1. Architecture Overview

The Stigmergy Workflow Compiler combines two complementary mechanisms for low-overhead, deterministic multi-agent orchestration:

1. **System-2 → System-1 FSM Compilation (`TrajectoryMiner` → `CompiledFSMWorkflow`):**
   - Mines repeated multi-turn agent trajectories into deterministic finite-state machine (FSM) workflows (`CompiledFSMWorkflow`).
   - Gates compilation on empirical **Behavior-Outcome Freedom** ($F \in [0, 1]$) so that only routine, low-entropy workflows ($F \le \text{max\_freedom}$, default `0.35`) are ossified into zero-token FSMs, while high-freedom creative tasks are rejected (`CompilationGateError`).
   - Compiles directly into `SmartScriptManifest` (`fractalpus.smartscripts.compiler`) without modifying `fractalpus/smartscripts/*` or `fractalpus/skill_compiler.py`.
   - Executes deterministically at **0 LLM tokens** via `execute_fsm(...)` with fail-closed integrity, input schema, precondition, guard, and postcondition checks.

2. **Stigmergic Coordination (`PheromoneBlackboard`):**
   - Replaces high-token broadcast/point-to-point coordination messages with an atomic, repo-isolated JSON blackboard using `attract`, `repel`, and `claim` pheromones.
   - Applies exponential temporal decay so stale signals and expired claims fade automatically, enabling lock-free-style race-safe task claiming and fast stall recovery.

3. **Zero-Leakage Firewall (`sanitize_public_text`):**
   - Strips or rejects (`LeakageError` in `strict=True` mode) machine-local paths, secret-like tokens, and private identifiers before any text is persisted to the blackboard or emitted in public artifacts.

---

## 2. Mathematical Foundations

### 2.1 Behavior-Outcome Freedom ($F \in [0, 1]$)

Given a corpus of successful trajectories, each observed state $s$ (prefix/step-position and observation key) has $N(s)$ total outgoing transitions and $N(s, a)$ transitions taking action signature $a = (\text{modality}, \text{action}, \text{sorted\_param\_keys})$, with empirical probability:

$$p(a \mid s) = \frac{N(s, a)}{N(s)}$$

Let $K(s)$ be the number of distinct action signatures observed at state $s$. The per-state conditional entropy is:

$$H(A \mid S = s) = -\sum_{a} p(a \mid s) \log_2 p(a \mid s)$$

Normalized per-state conditional entropy:

$$\tilde{H}(A \mid S = s) = \begin{cases} 0.0 & \text{if } K(s) \le 1 \\ \dfrac{H(A \mid S = s)}{\log_2 K(s)} & \text{if } K(s) > 1 \end{cases}$$

The aggregate empirical Behavior-Outcome Freedom is the transition-weighted average across all states, clamped to $[0.0, 1.0]$:

$$F = \text{clamp}\!\left(\sum_{s} \frac{N(s)}{N_{\text{total}}} \tilde{H}(A \mid S = s),\; 0.0,\; 1.0\right)$$

- **Empty traces / zero successful transitions:** `compute_behavior_freedom([]) -> 0.0` (while `compile_fsm_smartscript([])` raises `CompilationGateError`).
- **Single deterministic path ($K(s) = 1$ everywhere):** $F = 0.0$.
- **Uniform high-branching ($K(s) \ge 2$ equally likely actions everywhere):** $F = 1.0$.

### 2.2 Exponential Pheromone Decay

Each pheromone entry deposited at time $t_0$ with initial strength $\tau_0 \ge 0$ decays exponentially at rate $\lambda \ge 0$:

$$\tau(t) = \tau_0 \cdot e^{-\lambda \cdot \max(0.0,\, t - t_0)}$$

- Entries whose decayed strength falls below `prune_threshold` (default `1e-6`) are pruned on write.
- `now: float | None` is injectable across `deposit`, `sense`, `claim_task`, `release_claim`, and `deposit_repulsion` for deterministic testing.

---

## 3. API & SmartScripts Interop

### 3.1 `TrajectoryMiner`
- Accepts sequences of `WorkflowTrajectory` or normalized trajectory dicts (`trajectory_id`, `inputs`, `steps`, `outputs`, `success`, `source_trajectory_ids`).
- Extracts action signatures `(modality, action, sorted_param_keys)` from successful traces to build `FSMState` nodes and `FSMTransition` edges (respecting `min_support`, default `2`).
- Uses failed traces to synthesize `failure_fallback_state` transitions when a state+action repeatedly fails and recovers via an alternative action.
- Parameterizes varying constant arguments into `{{input_key}}` templates, infers `InputParamSpec` (checking `bool` before `int`), and synthesizes `SkillCondition` guards.

### 3.2 `compute_behavior_freedom(traces) -> float`
- Computes $F \in [0.0, 1.0]$ over successful trajectories as defined in Section 2.1.

### 3.3 `compile_fsm_smartscript(traces, *, max_freedom: float = 0.35, ...) -> CompiledFSMWorkflow`
- Computes `F = compute_behavior_freedom(traces)`.
- Compiles **only** when `F <= max_freedom` and at least one successful trace exists; otherwise raises `CompilationGateError` (a `ValueError` subclass) with structured metadata (`freedom`, `max_freedom`, `reason="behavior_freedom_exceeded"`).
- Companion `try_compile_fsm_smartscript(...)` returns `(CompiledFSMWorkflow | None, dict[str, Any])` for non-throwing inspection.

### 3.4 `CompiledFSMWorkflow` & `to_smartscript_manifest(...)`
- `CompiledFSMWorkflow` stores `skill_id`, `workflow_name`, `version`, `behavior_freedom`, `max_freedom`, `states`, `initial_state`, `terminal_states`, `input_schema`, `preconditions`, `postconditions`, `source_trajectory_ids`, `provenance`, `compiled_at_utc`, and `fsm_sha256`.
- `compute_sha256() -> str` computes canonical JSON SHA-256 over the deterministic FSM structure; `verify_integrity() -> tuple[bool, str]` performs fail-closed verification.
- `to_smartscript_manifest(self, *, script_filename: str = "", script_sha256: str = "") -> SmartScriptManifest`:
  - Maps primary compiled FSM transitions to `SmartScriptStep` objects (`when` guards, `{{input_key}}` params, `avg_tokens_used=0`).
  - Validates every step with `validate_step_safety(step)` (raises `CompilationGateError` on unsafe steps).
  - Seals and returns `SmartScriptManifest` compatible with `generate_script_source(manifest)` and `manifest.verify_integrity()`.

### 3.5 `execute_fsm(workflow, inputs, tool_handlers, *, max_steps=64) -> FSMExecutionResult`
Zero-token deterministic executor with fail-closed gates:
1. Verify `workflow.verify_integrity()` (`escalate_to_llm=True, reason="integrity_failed"`).
2. Validate `inputs` against `workflow.input_schema` (`reason="input_validation_failed"`).
3. Evaluate `workflow.preconditions` via `_evaluate_condition` (`reason="precondition_failed"`).
4. Walk FSM from `initial_state` up to `max_steps`, selecting the first matching guarded transition and invoking `tool_handlers[transition.action](rendered_params)` with `tokens_used=0` (routing to `failure_fallback_state` or escalating on `guard_violation`, `max_steps_exceeded`, or `tool_failure`).
5. Evaluate `workflow.postconditions` upon reaching `terminal_states` (`reason="postcondition_failed"`).
6. Return `FSMExecutionResult(success, tokens_used=0, escalate_to_llm, escalation_reason, visited_states, outputs, receipt_sha256)`.

### 3.6 `PheromoneBlackboard`
- **Repo Isolation:** Store path is namespaced by sanitized `repo_id` (`<store_dir>/<safe_repo_id>.pheromones.json`). Traversal or invalid `repo_id` values raise `ValueError`.
- **Atomic Concurrency:** `claim_task(...)` uses an exclusive lockfile (`os.O_CREAT | os.O_EXCL | os.O_WRONLY` with bounded retry/stale-lock recovery) around read-modify-write + `tempfile.NamedTemporaryFile` + `os.fsync` + `os.replace`.
- **Methods:**
  - `deposit(key, strength, kind="attract", *, agent_id="system", reason="", now=None) -> PheromoneEntry` (`kind` in `{"attract", "repel", "claim"}`).
  - `sense(key, *, now=None) -> PheromoneSignal` (returns decayed `attract`, `repel`, `claim`, `net_score = attract - repel`, `active_claims`, `is_claimed`).
  - `claim_task(agent_id, candidates, *, ttl_s=60.0, now=None) -> str | None` (skips active claims by other agents and net-repelled candidates; picks highest `net_score`).
  - `release_claim(agent_id, key, *, now=None) -> bool`
  - `deposit_repulsion(key, strength, *, reason, now=None)`

---

## 4. Zero-Leakage Firewall (`sanitize_public_text`)

`sanitize_public_text(text: str, *, strict: bool = False, private_terms: Sequence[str] = ()) -> str`

Detects and redacts (or raises `LeakageError(ValueError)` when `strict=True`):
- Windows user and drive-letter local paths
- macOS/Linux home paths
- Secret patterns (`sk-...`, `ghp_...`, `github_pat_...`, `glpat-...`, `AIzaSy...`, `hf_...`, `AKIA...`, `xox[baprs]-...`, PEM private key headers)
- Caller-supplied `private_terms`

---

## 5. CLI Self-Test

Run standalone verification with isolated Python:

```bash
python -I -m fractalpus.stigmergy_compiler --self-test
```

Outputs a JSON receipt and exits `0` on pass, `1` on failure.
