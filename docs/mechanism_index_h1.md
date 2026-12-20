# Domain-Agnostic Mechanism Index & Obfuscated Isomorphism Transfer Benchmark (Epic H-1)

- **Epic:** `#357` (child of Mega-Epic H `#355`)
- **Primary Module:** `benchmarks/mechanism_index_h1.py`
- **Test Suite:** `tests/test_mechanism_index_h1.py`
- **Documentation:** `docs/mechanism_index_h1.md`
- **Hygiene Gate:** `scripts/check_public_hygiene.py`

---

## 1. Overview & Epic Context

Epic H-1 (`#357`) delivers the foundational **domain-agnostic mechanism index**, **bijectively obfuscated isomorphism benchmark**, and **non-throwing static method compiler** under Mega-Epic H (`#355`).

### Problem Statement

Retrieval and reuse benchmarks that present isomorphic problems using plain natural-language domain terms routinely overestimate true generalization. A system relying on **surface keyword memorization** (matching shared entity names, verbs, or domain jargon) can score high on plain benchmarks while failing completely when the same underlying causal mechanism appears in an unrelated target domain with unfamiliar vocabulary.

Epic H-1 isolates **deep structural transfer** from **surface lexical matching** by:
1. Representing each mechanism independently of its surface vocabulary across three competing structural encodings (`C1`, `C2`, `C3`), compared directly against a surface-keyword baseline (`B1`).
2. Applying deterministic **bijective symbol obfuscation** to eliminate lexical overlap (`lexical_overlap_obfuscated == 0.0`) while preserving exact relational, contract, and executable structure.
3. Validating candidate synthesized methods through a single-pass, non-throwing `StaticMethodCompiler` that enforces anti-smuggling, reference integrity, capability envelopes, acyclicity, and source-policy satisfiability before activation.

### Scope Boundaries

- **Runtime:** Pure Python 3.10+ standard library only.
- **Dependencies:** Zero external packages required at runtime.
- **Tooling Surface:** `scripts/*.py` count remains strictly unchanged at `31`.
- **Hygiene:** Public research citations, synthetic environments, and repo-relative paths only.

---

## 2. Theoretical Grounding & Anti-Memorization Discipline

### Structure-Mapping Theory (SMT) & Structure-Mapping Engine (SME)

This design draws directly on **Gentner's Structure-Mapping Theory (SMT, 1983)** and **Falkenhainer, Forbus & Gentner's Structure-Mapping Engine (SME, 1989)**:

- **Relational structure vs. surface attributes:** Analogy depends on aligning *relational predicates* (especially higher-order relations such as `CAUSES`, `GUARDS`, `CONSERVES`, `ORDERS`, and `ROLLS_BACK`) rather than matching unary *object attributes* (names, labels, or surface nouns).
- **Systematicity principle:** Humans and reliable structural mappers prefer connected systems of higher-order relations over isolated surface coincidences. A deep mechanism transfers cleanly when its causal graph, invariants, and state transitions align even after every domain symbol is renamed.

### Prior-Art Context

- **Altshuller's TRIZ (1984):** Catalogs domain-independent inventive principles so solutions from one engineering discipline can be retrieved and adapted to structurally analogous contradictions in another.
- **Ritchie & Hanna (1984):** Investigates domain-independent problem-solving analogies where abstract relational schemas guide cross-domain transfer rather than surface similarity.
- **FunSearch (Romera-Paredes et al., 2024) & AlphaEvolve (Novikov et al., 2025):** Demonstrate evolutionary search over structured, executable program representations evaluated by deterministic automated verifiers—motivating executable, statically checked mechanism templates (`C3` + `StaticMethodCompiler`) rather than free-form text claims.

### Anti-Memorization Discipline

Plain lexical benchmarks suffer from **surface leakage**: high overlap between source and target phrasing masks whether a retriever learned the invariant mechanism or simply memorized token co-occurrences. Bijective obfuscation breaks this shortcut. Because renaming every domain-specific identifier, keyword, entity, and predicate label 1-to-1 preserves the isomorphism mathematically while reducing surface overlap to `0.0%`, any drop in retrieval performance (`delta_leak`) directly quantifies reliance on surface memorization.

---

## 3. `MechanismRecord` Schema (`1.0.0`) & `IsomorphismPairGenerator`

### Versioned `MechanismRecord` Schema (`schema_version = "1.0.0"`)

Each indexed entry uses the versioned `MechanismRecord` schema:

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | `str` | Fixed schema version identifier (`"1.0.0"`). |
| `mechanism_id` | `str` | Stable canonical identifier (e.g., `"conservation_flow"`). |
| `name` | `str` | Human-readable mechanism title. |
| `domain` | `str` | Source domain label for the canonical record. |
| `preconditions` | `list[str]` | Required conditions before the mechanism can execute validly. |
| `core_invariant` | `str` | Preserved structural/mathematical law across all valid transitions. |
| `failure_modes` | `list[str]` | Known breakdown conditions when assumptions are violated. |
| `cost_profile` | `dict[str, object]` | Abstract time/space/coordination cost characterization. |
| `source_citation` | `str` | Public research reference or synthetic origin tag only. |
| `c1` | `GentnerRelationalGraph` | Higher-order relational graph representation (`C1`). |
| `c2` | `TypedContractSchema` | Typed contract and capability-envelope schema (`C2`). |
| `c3` | `MicroDSLTemplate` | Safe executable micro-DSL template (`C3`). |

### Five Deep Structural Mechanisms

The benchmark covers five distinct structural mechanisms, each instantiated across an unrelated source domain ($D_{\text{src}}$) and target domain ($D_{\text{tgt}}$):

| `mechanism_id` | Source Domain ($D_{\text{src}}$) | Target Domain ($D_{\text{tgt}}$) | Shared Deep Invariant |
| :--- | :--- | :--- | :--- |
| `conservation_flow` | Fluid / hydraulic network flow | Token-bucket budget accounting | Outflow cannot exceed accumulated inflow plus initial reserve; total quantity is conserved. |
| `lease_fenced_transition` | Distributed lock / storage fencing | Runner dispatch epoch fencing | Stale epoch holders cannot mutate state after a newer monotonic fencing token is issued. |
| `backpressure_queue` | Bounded producer-consumer ring buffer | Adaptive worker admission queue | Enqueue rejects or throttles once occupancy reaches capacity; dequeue restores headroom. |
| `non_commutative_catalyst` | Ordered chemical synthesis | Ordered compiler pass / build pipeline | Step ordering matters: applying stage $B$ before stage $A$ fails or violates required preconditions. |
| `hierarchical_rollback` | Nested database savepoint transaction | Multi-tier saga / worktree undo stack | Aborting an inner scope reverts only inner mutations while preserving committed outer state. |

### `BijectiveObfuscator(seed: int)`

`BijectiveObfuscator(seed)` builds a deterministic, seeded 1-to-1 bijection mapping every domain-specific identifier, keyword, entity, and predicate surface label in a target instance to disjoint opaque tokens drawn from `SYM_000..SYM_999`:

- **Determinism:** Identical `seed` and input vocabulary always yield the exact same mapping.
- **Bijectivity:** Every distinct source symbol maps to a unique opaque token, and the inverse mapping recovers the original symbol without collision.
- **Zero Lexical Overlap:** Surface overlap between the source problem vocabulary and the obfuscated target vocabulary is strictly `0.0` (`lexical_overlap_obfuscated == 0.0`).

### `IsomorphismPairGenerator(seed: int = 42)` API

- **`generate_pairs(num_pairs_per_mechanism: int = 2) -> list[IsomorphismPair]`**  
  Generates paired `(source, target_plain, target_obfuscated)` evaluation items. Each `IsomorphismPair` includes:
  - `mechanism_id`: Ground-truth mechanism label.
  - `bijection_map`: The exact 1-to-1 symbol map used for obfuscation.
  - `lexical_overlap_plain`: Measured surface overlap on the plain cross-domain pair.
  - `lexical_overlap_obfuscated`: Measured surface overlap on the obfuscated pair (asserted `== 0.0`).
  - `broken_assumptions: list[str]`: Explicit assumptions that break transfer if violated.

- **`compute_leakage_metric(pass_at_1_plain: float, pass_at_1_obfuscated: float, threshold: float = 0.15) -> LeakageReport`**  
  Quantifies reliance on surface keyword memorization:

  $$\Delta_{\text{leak}} = \text{Pass@1}_{\text{plain}} - \text{Pass@1}_{\text{obfuscated}}$$

  Sets `keyword_memorization_flagged = delta_leak > threshold` (strictly `> 0.15` under the default threshold).

---

## 4. Competing Representations (`C1`, `C2`, `C3`) vs Surface-Keyword Baseline (`B1`)

### `MechanismIndex` API

- `register(record: MechanismRecord)`: Registers a mechanism with deterministic deduplication by `mechanism_id` / canonical structural digest.
- `retrieve_b1_keyword(query_problem, top_k=1)`: Surface-keyword lexical overlap baseline (`B1`).
- `retrieve_c1_gentner(query_problem, top_k=1)`: Relational structure-mapping retrieval (`C1`).
- `retrieve_c2_contract(query_problem, top_k=1)`: Typed contract schema retrieval (`C2`).
- `retrieve_c3_dsl(query_problem, top_k=1)`: Trace-verified micro-DSL execution retrieval (`C3`).
- `retrieve_ensemble(query_problem, top_k=1)`: Combined ranking across structural retrievers.

### Side-by-Side Comparison

| Representation | Encoding | Matching Mechanism | Obfuscation Invariance | Key Strengths | Known Failure Modes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`B1` (Baseline)** | Surface token / keyword set | Lexical overlap score | **No** — collapses when vocabulary is renamed | Fast, interpretable on identical-domain wording | Severe surface memorization; fails under domain shift and bijective obfuscation |
| **`C1` (`GentnerRelationalGraph`)** | First-order predicates + higher-order relations | Canonical structural signature / graph isomorphism (`GentnerStructuralMapper`) | **Strict** (`score(G, obfuscate(G)) == 1.0`) | Captures causal topology directly; mirrors SMT/SME systematicity | Sensitive if structural graph extraction omits or mis-orders higher-order links |
| **`C2` (`TypedContractSchema`)** | Typed I/O invariants, pre/postconditions, capability envelope | Normalized type/invariant multiset & capability signature match (`ContractSchemaMatcher`) | **Strict** — symbol-name agnostic | Concise, auditable safety/effect contracts (`reads`, `writes`, `effects`, `idempotent`, `monotonic`, `bounded`) | Two mechanisms with similar envelopes may collide without dynamic traces |
| **`C3` (`MicroDSLTemplate`)** | Parameterized opcode AST/instruction template | Bounded pure-Python execution over source/target traces (`SafeMicroDSLExecutor`) | **Strict** — binds abstract slots to trace values | Dynamically verifies behavioral isomorphism without `eval`/`exec` | Requires representative execution traces; higher per-candidate check cost than `C1`/`C2` |

### `C1`: `GentnerRelationalGraph` & `GentnerStructuralMapper`

Encodes mechanisms using first-order relational predicates `Relation(arity, role_signature, order, args)` together with higher-order causal and structural relations:
- `CAUSES`
- `GUARDS`
- `CONSERVES`
- `ORDERS`
- `ROLLS_BACK`

By stripping surface object attributes and hashing the canonicalized relational structure (arity, order, role signatures, and incidence pattern), `GentnerStructuralMapper` guarantees exact renaming invariance:

```text
score(G, obfuscate(G)) == 1.0
```

### `C2`: `TypedContractSchema` & `ContractSchemaMatcher`

Encodes each mechanism as a normalized contract containing typed input/output invariants, preconditions, postconditions, state-transition signatures, and explicit capability-envelope properties:
- `reads`
- `writes`
- `effects`
- `idempotent`
- `monotonic`
- `bounded`

Matching operates on normalized type/invariant multisets and capability flags, ignoring surface symbol names.

### `C3`: `MicroDSLTemplate` & `SafeMicroDSLExecutor`

Executes parameterized templates in a **safe, pure-Python interpreter** with **no `eval` and no `exec`**, bounded by an explicit step budget. Only the following **12 whitelisted opcodes** are permitted:

`LOAD`, `ADD`, `SUB`, `CMP_LE`, `CMP_EQ`, `CMP_GT`, `GUARD`, `SET`, `PUSH`, `POP`, `EMIT`, `HALT`

To test candidate mechanism equivalence, `SafeMicroDSLExecutor` binds abstract template slots to target trace variables and runs the template deterministically across traces from both $D_{\text{src}}$ and $D_{\text{tgt}}$, verifying behavioral isomorphism directly.

---

## 5. `StaticMethodCompiler` Non-Throwing Single-Pass Architecture

### Data Contracts

- **Input — `MethodDraft`:** Structured candidate definition containing:
  `method_id`, `declared_effects`, `responsibility_envelope`, `grants`, `steps`, `references`, `source_policy`, `lenses`, `extra_fields`, `lifecycle_state`, `author_id`, `activator_id`.
- **Output — `CompileResult`:**
  `CompileResult(ok: bool, violations: list[CompilerViolation], violation_classes: list[str])`

The compiler **never raises or throws** on invalid draft content and **never halts on the first violation**. All five checks execute in a single pass so authors receive the complete diagnostic set at once.

### Single-Pass Pipeline

```mermaid
flowchart TD
    A["Input: MethodDraft"] --> B["Pass 1: SHAPE_ANTI_SMUGGLING (fields & split-authority)"]
    B --> C["Pass 2: DANGLING_REFERENCE (symbols, steps, resources)"]
    C --> D["Pass 3: CAPABILITY_ENVELOPE (effects subset of envelope intersect grants)"]
    D --> E["Pass 4: CYCLE_DETECTED (deterministic DFS / topo sort)"]
    E --> F["Pass 5: SOURCE_POLICY_UNSATISFIABLE (full-required vs lenses)"]
    F --> G["Aggregate ALL CompilerViolation entries (non-throwing)"]
    G --> H{"violations empty?"}
    H -- "Yes" --> I["CompileResult(ok=True, violations=[], violation_classes=[])"]
    H -- "No" --> J["CompileResult(ok=False, violations=[...], violation_classes=[...])"]
```

### Mandatory Violation Classes

| Violation Class | Rule Enforced | Typical Triggers |
| :--- | :--- | :--- |
| `SHAPE_ANTI_SMUGGLING` | Only allowed fields and valid required shapes may appear; activation requires split authority. | Unknown/smuggled authority keys such as `bypass_gate`, `force_activate`, `sudo`, `raw_exec`, `override_envelope`; malformed required fields; `author_id == activator_id` on activation. |
| `DANGLING_REFERENCE` | Every step, input, or output reference must resolve cleanly within the draft scope. | Referencing an undefined symbol, nonexistent step ID, or undeclared resource. |
| `CAPABILITY_ENVELOPE` | `declared_effects ⊆ (responsibility_envelope ∩ grants)` | Any declared effect missing from either `responsibility_envelope` or `grants`. |
| `CYCLE_DETECTED` | Dependency and call graphs must be acyclic (deterministic DFS / topological sort). | Direct self-loops (`step_a -> step_a`) or multi-node cycles (`step_a -> step_b -> step_a`). |
| `SOURCE_POLICY_UNSATISFIABLE` | When `source_policy == "full-required"`, lenses cannot be purely lossy. | All lenses have `kind == "lossy_semantic"` with zero `kind == "exact_primitive"` leaves. |

### Split-Authority Lifecycle Check

During activation (`lifecycle_state == "active"` or activation transition), the compiler enforces **split authority** by checking `author_id != activator_id`. A draft that attempts self-activation (`author_id == activator_id`) emits a `SHAPE_ANTI_SMUGGLING` violation so authoring and activation remain independent trust boundaries.

---

## 6. Falsification Protocol, Thresholds & Recombination Workflow

### Falsification Thresholds

The self-test falsification suite enforces the following deterministic assertions across all 5 mechanisms:

| Check | Required Threshold / Assertion |
| :--- | :--- |
| Obfuscation isolation | `lexical_overlap_obfuscated == 0.0` across all obfuscated pairs |
| Baseline collapse (`B1`) | `delta_leak > 0.50` and `keyword_memorization_flagged == True` |
| Structural preservation (`C1`, `C2`, `C3`) | For each of `C1`, `C2`, `C3`: `delta_leak <= 0.05` and `keyword_memorization_flagged == False` |
| Transfer advantage over `B1` | Each of `C1`, `C2`, `C3` beats `B1` on obfuscated `Pass@1` by `>= +0.15` (`+15%`) |
| Compiler multi-fault recall | One multi-fault `MethodDraft` triggers all 5 violation classes simultaneously without throwing |
| Compiler valid-draft admission | A clean valid `MethodDraft` returns `ok == True` and `violations == []` |

### Isolated Recombination & Transfer Workflow

1. **Freeze baseline:** Lock the plain and obfuscated pair set with a fixed seed (`seed=42`) before modifying any representation or scorer.
2. **Author transfer card:** Propose a minimal, testable change targeting a specific mechanism representation (`C1`, `C2`, `C3`) or compiler rule.
3. **Ablate / simplify:** Remove any component or heuristic that does not demonstrably improve obfuscated transfer or reduce false admissions.
4. **Record failures explicitly:** When a hypothesis fails falsification, record the exact command, seed, and metric delta to the causal graveyard rather than leaving silent regressions or untested merges.

---

## 7. CLI Usage & Verification Commands

Run all commands from the repository root using repo-relative paths:

```bash
# Run deterministic end-to-end falsification benchmark and emit JSON report
python -B benchmarks/mechanism_index_h1.py --self-test --json

# Run unit and falsification test suite
pytest -q tests/test_mechanism_index_h1.py

# Verify public-hygiene invariants (no private paths, usernames, secrets, or references)
python -B scripts/check_public_hygiene.py
```

### Exit Codes & JSON Contract

- **Exit code `0`:** All falsification assertions, tests, and hygiene checks passed.
- **Non-zero exit code:** One or more assertions, tests, or hygiene checks failed.
- **`--json` output contract:** Writes a single clean JSON object to stdout summarizing per-method plain vs. obfuscated `Pass@1`, `delta_leak`, `keyword_memorization_flagged`, `lexical_overlap_obfuscated`, `StaticMethodCompiler` multi-fault/clean-draft results, and the overall pass status.

---

## 8. Honesty Ladder

Documentation must never conflate specification with live-verified production behavior:

| Level | Meaning | Required Evidence |
| :--- | :--- | :--- |
| **`SPECIFIED`** | Interface, schema, invariants, and falsification thresholds are defined. | Reviewed design specification (`docs/mechanism_index_h1.md`) and frozen API contract. |
| **`IMPLEMENTED`** | Production-ready code exists in the target module and test files. | Committed code in `benchmarks/mechanism_index_h1.py` and `tests/test_mechanism_index_h1.py`. |
| **`UNIT_VERIFIED`** | Automated deterministic checks pass locally / in CI. | Exit code `0` receipts from `python -B benchmarks/mechanism_index_h1.py --self-test --json`, `pytest -q tests/test_mechanism_index_h1.py`, and `python -B scripts/check_public_hygiene.py`. |
| **`LIVE_VERIFIED`** | Verified end-to-end against real, non-synthetic workloads and live integration paths. | Production or live-staging telemetry receipts beyond the synthetic self-test suite (not claimed by this document). |

---

## 9. References (Public Research Only)

1. **Gentner, D. (1983).** *Structure-Mapping: A Theoretical Framework for Analogy.* Cognitive Science, 7(2), 155–170.
2. **Falkenhainer, B., Forbus, K. D., & Gentner, D. (1989).** *The Structure-Mapping Engine: Algorithm and Examples.* Artificial Intelligence, 41(1), 1–63.
3. **Altshuller, G. S. (1984).** *Creativity as an Exact Science: The Theory of the Solution of Inventive Problems (TRIZ).* Gordon and Breach.
4. **Ritchie, G. D., & Hanna, F. K. (1984).** *AM: A Case Study in AI Methodology.* Artificial Intelligence, 23(3), 249–268.
5. **Romera-Paredes, B., Barekatain, M., Novikov, A., Balog, M., Kumar, M. P., Dupont, E., Ruiz, F. J. R., Ellenberg, J. S., Wang, P., Fawzi, O., Kohli, P., & Fawzi, A. (2024).** *Mathematical discoveries from program search with large language models (FunSearch).* Nature, 625, 468–475.
6. **Novikov, A., Vũ, N., Eisenberger, M., Dupont, E., Huang, P.-S., Wagner, A. Z., Shirobokov, S., Kozlovskii, B., Ruiz, F. J. R., Mehrabian, A., Kumar, M. P., See, A., Chaudhuri, S., Holland, G., Davies, A., Nowozin, S., Kohli, P., & Balog, M. (2025).** *AlphaEvolve: A coding agent for scientific and algorithmic discovery.* arXiv:2506.13131.
