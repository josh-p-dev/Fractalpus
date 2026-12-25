# Hierarchical CEGIS & Library Compression

Fractalpus Wave 22-A introduces **Hierarchical CEGIS** (`fractalpus/hierarchical_cegis.py`) and **DreamCoder-style Library Compression** (`fractalpus/library_compressor.py`) to synthesize deep, reusable, and formally verified AST programs without hitting single-shot depth ceilings or `prior_capsules` starvation.

## Architecture Overview

1. **Bounded Pure-Expression AST (`fractalpus/invention_synthesizer.py`)**
   - Pure-stdlib `ASTNode` with `MAX_AST_DEPTH = 10` and `MAX_EVAL_STEPS = 512` (zero `eval`/`exec`).
   - Supported ops: `CONST`, `VAR`, `ADD`, `SUB`, `MUL`, `MOD`, `EQ`, `NE`, `LT`, `LE`, `GT`, `GE`, `AND`, `OR`, `NOT`, `IF`.
   - Hash-pinned `InventionCapsule` serialization and integrity verification via `build_capsule` and `verify_capsule_integrity`.

2. **Library Compression (`fractalpus/library_compressor.py`)**
   - **Structural Anti-Unification (Plotkin LGG):** `LibraryCompressor.anti_unify(ast_a, ast_b)` computes the least general generalization of two `ASTNode`s, introducing deterministic `_hole_*` `VAR` placeholders and returning `(pattern, subst_a, subst_b)`.
   - **Corpus Compression:** `LibraryCompressor.compress_corpus(programs, source_ids=(), input_domains=None)` extracts reusable `CompressedPrimitive` abstractions from subtrees of depth `>= 2` whose utility `(match_count * (pat_size - 1)) / max(1, pat_size + arity)` meets `min_utility`.
   - **Optional Safety Filtering:** When `input_domains` is provided, candidate primitives are checked with `verify_ast_node_safety(pat, intervals)` from `fractalpus.proof_verifier`.
   - **Expansion & Capsule Export:** `expand_primitive(primitive, args)` instantiates a `CompressedPrimitive` with concrete `ASTNode` arguments; `to_capsule(primitive, ...)` exports it as a hash-pinned `InventionCapsule`.

3. **Hierarchical CEGIS Synthesizer (`fractalpus/hierarchical_cegis.py`)**
   - **Drop-in Compatibility:** `HierarchicalCEGISSynthesizer` implements the `synthesize(examples, input_vars, *, mod_choices=(5, 7, 11), threshold_candidates=None, prior_capsules=(), verifier_fn=None) -> SynthesisResult` interface for `AutocurriculumEngine(..., synthesizer=...)`.
   - **ShinkaEvolve Island-Deme Search:** Maintains `num_demes` isolated subpopulations (`population_per_deme` each) with periodic ring migration every 4 generations.
   - **Interleaved Seeding (Fixing `prior_capsules` Starvation):** Interleaves `prior_capsules`, composed capsule pairs, compressed primitives (via `_lazy_compress_capsules`), and fresh threshold/modulo templates when seeding demes.
   - **UCB1 Bandit Mutator Selection:** `_UCB1Bandit` balances five mutation arms: `fresh_thresh`, `fresh_mod`, `compound_if_mul_not`, `capsule_or_compressed`, and `crossover_and_or`.
   - **Pre-Eval Pruning & Novelty Dedup:**
     - `use_proof_pruning`: Lazily invokes `verify_ast_node_safety` (`fractalpus.proof_verifier`) before counting against `max_eval_budget`.
     - `novelty_dedup`: Deduplicates candidate ASTs by canonical SHA-256 hash (`_canonical_ast_hash`).

## API Reference

### `fractalpus/library_compressor.py`

- **`CompressedPrimitive`** (frozen dataclass)
  - Fields: `primitive_id: str`, `name: str`, `arity: int`, `body: ASTNode`, `depth_saved: int`, `compression_utility: float`, `source_capsule_ids: tuple[str, ...]`, `certificate_sha256: str`.
- **`CompressionReport`** (frozen dataclass)
  - Fields: `corpus_size: int`, `extracted_primitives: int`, `total_depth_saved: int`, `compression_ratio: float`, `original_max_depth: int`, `effective_max_depth: int`, `primitive_ids: tuple[str, ...]`.
- **`LibraryCompressor(min_utility=1.5, max_primitives=16, max_arity=4)`**
  - `anti_unify(ast_a: ASTNode, ast_b: ASTNode) -> tuple[ASTNode, dict[str, ASTNode], dict[str, ASTNode]]`
  - `expand_primitive(primitive: CompressedPrimitive, args: Sequence[ASTNode]) -> ASTNode`
  - `compress_corpus(programs: Sequence[ASTNode], source_ids: Sequence[str] = (), input_domains: Mapping[str, Any] | None = None) -> tuple[list[CompressedPrimitive], CompressionReport]`
  - `to_capsule(primitive: CompressedPrimitive, *, repo_id: str = "fractalpus", domain_tags: Sequence[str] = ("compressed-primitive",)) -> InventionCapsule`
- **Self-test:** `python -I fractalpus/library_compressor.py --self-test`

### `fractalpus/hierarchical_cegis.py`

- **`HierarchicalSynthesisConfig`** (frozen dataclass)
  - `inner_max_depth: int = 4`
  - `max_effective_depth: int = 8`
  - `num_demes: int = 4`
  - `population_per_deme: int = 12`
  - `max_generations: int = 16`
  - `max_eval_budget: int = 192`
  - `novelty_dedup: bool = True`
  - `use_proof_pruning: bool = True`
- **`HierarchicalCEGISSynthesizer(config=None, *, seed=42, max_depth=None, max_iterations=None)`**
  - `synthesize(examples, input_vars, *, mod_choices=(5, 7, 11), threshold_candidates=None, prior_capsules=(), verifier_fn=None) -> SynthesisResult`
