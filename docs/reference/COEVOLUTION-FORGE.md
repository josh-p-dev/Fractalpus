# Coevolution Forge (`fractalpus/coevolution_forge.py`)

Closed-loop co-evolutionary synthesis and verification engine. Runs a pure Python 3.10+ stdlib (`python -I` compatible) loop that co-evolves program solvers and adversarial test verifiers with Zone of Proximal Development (ZPD) targeting, static proof verification, causal replay, and statistical evaluation gates.

## Architecture & Module Fusion

`CoevolutionForge` integrates five core subsystems:

- **`autocurriculum`**: `ZPDProposer`, `AZRTask`, `AdversarialTestVerifier`, `program_signature` — proposes tasks calibrated to the solver's ZPD and evolves adversarial test cases.
- **`proof_verifier`**: `verify_ast_node_safety`, `Interval` — statically verifies AST node safety and interval bounds before or alongside execution.
- **`causal_replay`**: `CausalSCM`, `CausalNode`, `ExecutionDAG` — models execution causality and replays counterfactual/causal traces.
- **`eval_firewall`**: `exact_mcnemar_test`, `paired_bootstrap_ci`, `sha256_canonical` — enforces paired statistical significance and canonical hashing on holdout evaluations.
- **`invention_synthesizer`**: `CEGISSynthesizer`, `ASTNode`, `eval_ast` — counterexample-guided inductive synthesis and AST evaluation.

## Public API

### `ForgeConfig`
Configuration dataclass for a co-evolution run:
- `generations: int = 10` — maximum number of co-evolution generations.
- `population_size: int = 8` — candidate population size per generation.
- `zpd_target_pass_rate: float = 0.65` — target solver pass rate for ZPD task calibration.
- `verifier_collapse_threshold: float = 0.95` — threshold above which a verifier's trivial pass or fail rate triggers collapse detection.
- `seed: int = 42` — deterministic PRNG seed.

### `CoevolutionGenerationReceipt`
Per-generation telemetry record:
- `generation: int` — zero-based generation index.
- `solver_pass_rate: float` — fraction of tasks passed by the solver population.
- `adversarial_kill_rate: float` — fraction of candidate solvers killed by adversarial tests.
- `proof_verified_count: int` — number of candidates passing static AST safety verification.
- `causal_replays_used: int` — number of causal replay evaluations executed.
- `verifier_collapsed: bool` — `True` if the verifier exhibited trivial pass or fail rate `> verifier_collapse_threshold`.

### `ForgeResult`
Final run outcome:
- `best_solver_id: str` — identifier of the top-performing solver.
- `best_verifier_id: str` — identifier of the top-performing adversarial verifier.
- `holdout_pass_rate: float` — pass rate of the best solver on the holdout set.
- `receipts: tuple[CoevolutionGenerationReceipt, ...]` — ordered tuple of generation receipts.
- `status: Literal["completed", "killed_verifier_collapse"]` — terminal run status.

### `CoevolutionForge(config: ForgeConfig | None = None)`
- `step_generation(gen: int) -> CoevolutionGenerationReceipt` — executes a single co-evolution generation and returns its receipt.
- `run() -> ForgeResult` — runs up to `config.generations` steps and returns the final `ForgeResult`.

## Verifier-Collapse Guardrail

If `>= 2` consecutive generations record `verifier_collapsed == True` (indicating a degenerate verifier with a trivial pass or fail rate exceeding `verifier_collapse_threshold`), `CoevolutionForge.run()` aborts early and returns `ForgeResult(..., status="killed_verifier_collapse")`.

## CLI Entrypoint

- `main(argv=None) -> int` — supports `--self-test` for deterministic, isolated (`python -I`) self-verification.
