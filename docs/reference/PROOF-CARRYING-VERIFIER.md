# Proof-Carrying Verifier (`fractalpus/proof_verifier.py`)

## Overview

`fractalpus/proof_verifier.py` implements a fail-closed, pure Python 3.10+ stdlib (`python -I` compatible) verification and certification layer for Fractalpus. It imports `fractalpus.invention_synthesizer` and `fractalpus.rsi.policy_mutator` read-only and provides static safety proofs, cryptographic proof-carrying certificates, regime-precondition transfer gating, and declarative operational invariant checking.

---

## Architecture

The verifier combines four complementary mechanisms:

1. **AutoSpec+ Interval Abstract Interpreter**
   - Evaluates `ASTNode` expressions and `EVOLVE-BLOCK` Python ASTs over abstract `Interval(lo, hi)` domains rather than concrete values alone.
   - Tracks worst-case static step bounds, division/modulo-by-zero reachability, output range bounds, and monotonicity in designated variables.
   - Emits concrete `CounterexampleWitness` objects whenever a safety obligation fails.

2. **Proof-Carrying Certificates (PCC)**
   - Binds a subject (`InventionCapsule` or `PolicyProgram`) to its verified safety obligations, input domain specifications, and optional regime precondition via SHA-256 (`subject_sha256`, `spec_sha256`, `proof_sha256`).
   - Enforces fail-closed semantics: `certify_capsule` and `certify_policy` raise `ProofVerificationError` if any obligation fails, and `verify_certificate` independently re-runs the underlying safety checks in addition to validating hashes.

3. **Regime-Precondition Soundness Gate (`RegimePreconditionGate`)**
   - Infers structural regime preconditions (e.g., periodic residue vs. piecewise-monotonic threshold) strictly from `train_pairs` with zero test-pair access.
   - Prevents unsound cross-regime capsule transfers (such as applying a `modulus_shift` capsule to a `phase_threshold` world) by checking both certificate validity and target `train_pairs` compatibility, returning an explicit `CounterexampleWitness` on rejection.

4. **NSVIF Constraint Checker (`NSVIFConstraintChecker`)**
   - Evaluates built-in and declarative operational invariants against a runtime context, including `disjoint_file_ownership`, `zero_forbidden_paths`, `zero_banned_models`, and `budget_non_negative`.

---

## API Reference

### 1. Interval Abstract Interpreter & Safety Obligations

- `Interval(lo: float, hi: float)` (frozen dataclass)
  - `contains(val: float) -> bool`
  - `is_bottom() -> bool`
  - `overlaps_zero() -> bool`
  - Abstract transformers: `add`, `sub`, `mul`, `mod`, `join`, `meet`
- `CounterexampleWitness(kind: str, inputs: dict[str, Any], detail: str, expected: Any = None, observed: Any = None)` (frozen dataclass, `.to_dict()`)
- `ProofObligationResult(obligation: str, proved: bool, detail: str, witness: CounterexampleWitness | None = None)` (frozen dataclass, `.to_dict()`)
- `AbstractEvalReport(proved: bool, worst_case_steps: int, output_interval: Interval | None, obligations: tuple[ProofObligationResult, ...], witnesses: tuple[CounterexampleWitness, ...])`
- `verify_ast_node_safety(node: ASTNode, input_domains: Mapping[str, Interval], *, max_steps: int = MAX_EVAL_STEPS) -> AbstractEvalReport`
  - Proves: (1) static worst-case step bound `<= max_steps`, (2) zero division/modulo-by-zero reachable on `input_domains`, (3) bounded output interval. Emits `CounterexampleWitness` on failure.
- `verify_policy_safety(program: PolicyProgram, *, input_domains: Mapping[str, Interval] | None = None, bounds: tuple[float, float] | None = None, monotonic_var: str | None = None, max_steps: int = 250) -> AbstractEvalReport`
  - Parses `EVOLVE-BLOCK` Python AST (`ast.parse`) via `extract_evolve_block` / `validate_policy_ast`.
  - Proves: (1) termination / bounded steps (no loops/recursion), (2) zero div/mod-by-zero on `input_domains`, (3) output range within `bounds`, (4) monotonicity in `monotonic_var` via symbolic/interval derivative or bounded grid with counterexample witness on violation.

### 2. Proof-Carrying Certificates (PCC)

- `ProofVerificationError(ValueError)`
- `ProofCertificate(certificate_id: str, subject_kind: str, subject_id: str, subject_sha256: str, spec_sha256: str, obligations: tuple[ProofObligationResult, ...], regime_precondition: dict[str, Any] | None, proof_sha256: str, schema_version: str = "1.0.0", created_utc: str = "")` (frozen dataclass, `.to_dict()`, `.from_dict()`)
- `certify_capsule(capsule: InventionCapsule, input_domains: Mapping[str, Interval], *, train_pairs: Sequence[tuple[int, int]] = (), regime_tag: str = "") -> ProofCertificate`
  - Verifies `verify_capsule_integrity(capsule)`, checks `verify_ast_node_safety`, synthesizes regime precondition from `train_pairs` if provided, and binds SHA-256 over AST + domain specs + obligations + precondition. Raises `ProofVerificationError` if any safety obligation fails.
- `certify_policy(program: PolicyProgram, *, input_domains: Mapping[str, Interval] | None = None, bounds: tuple[float, float] | None = None, monotonic_var: str | None = None) -> ProofCertificate`
  - Verifies `validate_policy_ast` + `verify_policy_safety`, binds SHA-256 over `evolve_block_hash` + domain specs + obligations. Raises `ProofVerificationError` if unproved.
- `verify_certificate(cert: ProofCertificate, subject: InventionCapsule | PolicyProgram, *, input_domains: Mapping[str, Interval] | None = None, bounds: tuple[float, float] | None = None, monotonic_var: str | None = None) -> tuple[bool, str]`
  - Fail-closed: checks `proof_sha256`, `subject_sha256`, and independently re-runs `verify_ast_node_safety` / `verify_policy_safety`.

### 3. Regime-Precondition Soundness Gate (`RegimePreconditionGate`)

- `RegimePrecondition(regime_tag: str, has_periodic_residue: bool, modulus_candidates: tuple[int, ...], piecewise_monotonic_threshold: bool, input_interval: Interval, confidence: float, spec_sha256: str)`
- `RegimePreconditionGate`
  - `infer_precondition(train_pairs: Sequence[tuple[int, int]], *, regime_tag: str = "") -> RegimePrecondition` (strictly from `train_pairs`, zero test-pair access)
  - `check_transfer(capsule: InventionCapsule, cert: ProofCertificate, target_train_pairs: Sequence[tuple[int, int]]) -> tuple[bool, str, CounterexampleWitness | None]`
    - Verifies `verify_certificate(cert, capsule)` and checks that `target_train_pairs` satisfies the capsule's `regime_precondition` plus bounded counterexample refutation on `target_train_pairs`.

### 4. NSVIF Constraint Checker (`NSVIFConstraintChecker`)

- `NSVIFConstraint(name: str, kind: str, description: str, params: dict[str, Any])`
- `NSVIFViolation(constraint_name: str, detail: str, witness: CounterexampleWitness)`
- `NSVIFReport(passed: bool, checked_count: int, violations: tuple[NSVIFViolation, ...])`
- `NSVIFConstraintChecker`
  - Built-in + declarative rules: `disjoint_file_ownership`, `zero_forbidden_paths`, `zero_banned_models`, `budget_non_negative`
  - `check(context: Mapping[str, Any]) -> NSVIFReport`

---

## CLI & `--self-test` Usage

Run the built-in self-test suite in isolated mode (`python -I`):

```bash
python -I -m fractalpus.proof_verifier --self-test
```

On success, the command prints a JSON summary to stdout and exits with status `0`.
