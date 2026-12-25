# Invention Synthesizer & Hash-Pinned Executable Capsules

This document specifies the bounded pure-expression AST, CEGIS/SyGuS synthesizer loop, compositional `H-4` recombination, and hash-pinned, repo-isolated executable capsules.

---

## 1. Bounded Pure-Expression AST Grammar

Expressions are represented as immutable/structured `ASTNode` trees evaluated by `eval_ast` with **zero `eval` / `exec`**.

### Resource & Safety Bounds

- `MAX_AST_DEPTH = 10` — maximum allowed tree depth; deeper trees are rejected.
- `MAX_EVAL_STEPS = 512` — maximum evaluation steps per `eval_ast` call; exceeding this limit aborts evaluation to guarantee termination.

### Supported Operations

| Category | Ops | Notes |
| --- | --- | --- |
| Leaves | `CONST`, `VAR` | Literal value or bound variable lookup |
| Arithmetic | `ADD`, `SUB`, `MUL`, `MOD` | Pure integer/numeric operations |
| Comparison | `EQ`, `NE`, `LT`, `LE`, `GT`, `GE` | Boolean comparison predicates |
| Boolean | `AND`, `OR`, `NOT` | Logical connectives |
| Control | `IF` | Conditional (`IF(cond, then_expr, else_expr)`) |

### Serialization & Evaluation

- `ast_to_dict(node)` — serializes an `ASTNode` into a JSON-safe dictionary.
- `ast_from_dict(data)` — deserializes a dictionary back into an `ASTNode`, enforcing depth and op validity.
- `eval_ast(node, env)` — pure recursive/iterative interpreter over `ASTNode` using `env` for `VAR` bindings, bounded by `MAX_AST_DEPTH` and `MAX_EVAL_STEPS`, with zero `eval` or `exec`.

---

## 2. CEGIS / SyGuS Synthesizer Loop

The `CEGISSynthesizer` implements Counterexample-Guided Inductive Synthesis (CEGIS) / Syntax-Guided Synthesis (SyGuS) over the bounded AST grammar.

### Core Types

- `TraceExample` — input-output / trace example used to constrain candidate programs.
- `SynthesisResult` — outcome of a synthesis run (synthesized `ASTNode`, success/failure status, iteration/counterexample metadata).
- `CEGISSynthesizer` — synthesizer engine maintaining a counterexample pool and candidate search.

### Search Primitives & Verification

- `modulus_shift` — primitive template/operator for modular arithmetic shifts (`MOD` + offset).
- `phase_threshold` — primitive template/operator for threshold/phase boundary conditions.
- **Counterexample pool + `verifier_fn`**:
  1. Candidate ASTs are synthesized against the current counterexample pool of `TraceExample`s.
  2. Each candidate is checked by `verifier_fn`.
  3. If `verifier_fn` rejects the candidate and returns a counterexample, that counterexample is added to the pool and the loop repeats.
  4. Synthesis succeeds when a candidate satisfies all examples and passes `verifier_fn`.

---

## 3. Compositional `H-4` Recombination

Synthesized primitives and prior capsules can be recombined into higher-order expressions:

- `compose_primitives` — combines existing AST primitives using `AND`, `OR`, and `IF` combinators while respecting `MAX_AST_DEPTH = 10`.
- **Automatic `prior_capsules` composition** — `CEGISSynthesizer` can draw from previously verified `prior_capsules` as building blocks during synthesis, enabling incremental `H-4` compositional reuse.

---

## 4. Hash-Pinned Executable Capsules & Repo-Isolated `CapsuleArchive`

Verified synthesized programs are packaged as tamper-evident, repo-isolated capsules.

### Capsule Lifecycle & Integrity

- `InventionCapsule` — immutable/structured record holding the synthesized AST, metadata, repository identifier, and content hash.
- `build_capsule(...)` — constructs an `InventionCapsule` and pins its cryptographic hash.
- `verify_capsule_integrity(capsule)` — recomputes and verifies the capsule's pinned hash; raises `CapsuleTamperError` on mismatch.
- `execute_capsule(capsule, env)` — verifies integrity (and repo airgap) before evaluating the capsule's AST via `eval_ast`.

### Security Exceptions

- `CapsuleTamperError` — raised when capsule contents do not match the pinned hash.
- `RepoAirgapError` — raised when a capsule is loaded or executed across a mismatched repository boundary.

### Repo-Isolated `CapsuleArchive`

`CapsuleArchive` persists and retrieves capsules with strict per-repository isolation:

- `_safe_repo_slug(repo)` — normalizes repository identifiers into filesystem-safe, isolated directory slugs.
- `save_capsule(capsule)` — persists a verified capsule under its repo slug.
- `load_capsule(capsule_id, repo)` — loads a capsule from the repo's isolated archive, enforcing fail-closed tamper (`CapsuleTamperError`) and airgap (`RepoAirgapError`) checks.
- `list_capsules(repo)` — lists capsules belonging strictly to the specified repository slug.
