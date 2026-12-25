# Absolute Zero (AZR) Self-Play Autocurriculum

## 1. Overview

`fractalpus/autocurriculum.py` implements an Absolute Zero (AZR) self-play autocurriculum for program reasoning and synthesis in pure Python 3.10+ stdlib (`python -I` compatible, zero `eval()`/`exec()`).

All task generation, solving, and verification are grounded in bounded AST execution via `fractalpus.invention_synthesizer`:

- **Bounded Execution:** `eval_ast` enforces `MAX_AST_DEPTH=10` and `MAX_EVAL_STEPS=512` to guarantee termination and deterministic step accounting.
- **Program Synthesis:** `CEGISSynthesizer` synthesizes candidate `ASTNode` programs from `TraceExample` specifications.
- **Capsule Distillation:** `CapsuleArchive`, `build_capsule`, and `verify_capsule_integrity` persist tamper-verified `InventionCapsule` artifacts for cross-generation reuse.

---

## 2. Reasoning Task Modes & `AZRTask` Schema

`TASK_TYPES = ("deduction", "abduction", "induction")` defines the three complementary reasoning modes:

| Mode | Given | Target | Verification Criterion |
| :--- | :--- | :--- | :--- |
| **`deduction`** | `program_ast` + `inputs` | `expected_output` | Candidate value equals `eval_ast(program_ast, inputs)` |
| **`abduction`** | `program_ast` + `expected_output` | Input environment `Mapping[str, Any]` | `eval_ast(program_ast, candidate)` equals `expected_output` |
| **`induction`** | `examples` (`>= 2` `TraceExample`s) | `ASTNode` program | Candidate `ASTNode` matches `examples` and adversarial probes against `program_ast` |

### `AZRTask` (`@dataclass(frozen=True)`)

```python
@dataclass(frozen=True)
class AZRTask:
    task_id: str
    task_type: str  # "deduction" | "abduction" | "induction"
    program_ast: ASTNode
    input_vars: tuple[str, ...]
    inputs: dict[str, Any]
    expected_output: Any
    examples: tuple[TraceExample, ...]
    difficulty: int  # 1..5
    generation: int  # >= 0
    parent_task_id: str | None = None
```

`__post_init__` validates `task_type in TASK_TYPES`, `difficulty >= 1`, `generation >= 0`, and `program_ast` compatibility with `eval_ast`.

---

## 3. `ZPDProposer` & Learnability Reward Curve

`ZPDProposer` (default `zpd_low=0.25`, `zpd_high=0.75`, `seed=20261220`) keeps proposed tasks in the Zone of Proximal Development (ZPD):

- **Difficulty Ratcheting:** `target_difficulty(recent_solve_rate, current_difficulty)` ratchets difficulty up by `1` when `recent_solve_rate > zpd_high`, down by `1` when `recent_solve_rate < zpd_low`, and holds otherwise, clamped to `[1, 5]`.
- **Learnability Reward Curve:** Shaped reward follows `1.0 - abs(2.0 * p - 1.0)`, peaking at `1.0` when solve rate `p = 0.50` and tapering to `0.0` at `p = 0.0` (unsolvable) or `p = 1.0` (trivial).
- **Deterministic Proposal:** `propose_task(...)` and `propose_batch(...)` generate non-trivial `AZRTask` instances grounded in `eval_ast` while avoiding any `program_signature` in `excluded_program_hashes`.

---

## 4. `AdversarialTestVerifier` (`Sol-Ver`)

`AdversarialTestVerifier` (`max_steps=512`, `n_adversarial_probes=4`) performs independent bounded verification (`verify_solution(task, candidate) -> VerificationVerdict`) without `eval()`/`exec()`:

- **Boundary & Counterexample Falsification:** Probes edge cases—including zeros, negatives, modulus boundaries, and threshold edges—to falsify overfitted or incomplete candidates.
- **Trivial Constant Rejection:** Rejects degenerate constant-only `ASTNode` candidates (`rejected_trivial=True`) whenever `task.program_ast` is non-constant.
- **Verdict Output:** Returns `VerificationVerdict(task_id, task_type, passed, accuracy, reward, rejected_trivial, reason, steps_used)`.

---

## 5. `AutocurriculumEngine` Generational Loop

`AutocurriculumEngine` orchestrates self-play across generations:

- **Curriculum Modes:**
  - `static`: Fixed difficulty baseline.
  - `random`: Uniformly sampled task difficulties/types.
  - `zpd_ratchet`: Adaptive ZPD difficulty ratcheting driven by `GenerationMetrics.solve_rate`.
- **Generational Step (`step_generation` / `run`):** Proposes a batch, solves each task via `solve_task` (combining bounded `eval_ast`, `CEGISSynthesizer`, and `CapsuleArchive`), verifies with `AdversarialTestVerifier`, records `GenerationMetrics`, and archives solved programs as tamper-verified capsules.
- **Repo-Airgapped Reuse:** Capsules are stored and verified locally via `CapsuleArchive` and `verify_capsule_integrity` without network or external dependencies.
- **Zero-Overlap Train/Eval Split:** `program_signature(node)` computes the canonical SHA-256 hex digest of `ast_to_dict(node)`. Passing held-out signatures via `excluded_program_hashes` guarantees zero overlap between training proposals and blind evaluation suites.

---

## 6. CLI Usage

Run the deterministic self-test (exercising `deduction`, `abduction`, `induction`, ZPD ratcheting, and tamper-free capsules):

```bash
python -I -m fractalpus.autocurriculum --self-test
```

Outputs compact JSON (`{"ok": true, ...}`) and exits `0` on pass, `1` on failure.
