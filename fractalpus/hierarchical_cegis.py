"""Hierarchical CEGIS Synthesizer with ShinkaEvolve island-deme search.

Provides:
1. HierarchicalSynthesisConfig: configuration for island-deme evolutionary CEGIS.
2. HierarchicalCEGISSynthesizer: drop-in replacement for CEGISSynthesizer with:
   - ShinkaEvolve island-deme evolutionary search & periodic ring migration
   - Canonical-hash novelty deduplication
   - UCB1 bandit mutator selection interleaving fresh templates and compressed primitives
   - Graceful/lazy integration with fractalpus.proof_verifier (W21-B)
   - Graceful/lazy integration with fractalpus.library_compressor
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from fractalpus.invention_synthesizer import (
    MAX_AST_DEPTH,
    ASTNode,
    CapsuleTamperError,
    InventionCapsule,
    SynthesisResult,
    TraceExample,
    _ast_depth,
    ast_from_dict,
    ast_to_dict,
    compose_primitives,
    eval_ast,
    verify_capsule_integrity,
)


def _lazy_verify_ast_node_safety(node: ASTNode, input_vars: Sequence[str]) -> bool:
    """Prune unsafe ASTs via fractalpus.proof_verifier if available."""
    try:
        from fractalpus.proof_verifier import Interval, verify_ast_node_safety  # type: ignore
    except ImportError:
        return True

    try:
        domains = {v: Interval(-1_000_000, 1_000_000) for v in input_vars}
        res = verify_ast_node_safety(node, domains)
    except Exception:
        return False

    if isinstance(res, bool):
        return res
    for attr in ("proved", "safe", "is_safe", "verified", "all_passed", "ok"):
        if hasattr(res, attr):
            return bool(getattr(res, attr))
    return bool(res)


def _lazy_compress_capsules(
    prior_capsules: Sequence[InventionCapsule],
) -> list[tuple[ASTNode, tuple[str, ...]]]:
    """Extract compressed primitives from prior_capsules via LibraryCompressor if available."""
    if not prior_capsules:
        return []
    try:
        from fractalpus.library_compressor import LibraryCompressor  # type: ignore
    except ImportError:
        return []

    corpus: list[ASTNode] = []
    cap_ids: list[str] = []
    for cap in prior_capsules:
        try:
            verify_capsule_integrity(cap)
            corpus.append(ast_from_dict(cap.ast_dict))
            cap_ids.append(cap.capsule_id)
        except (CapsuleTamperError, ValueError):
            continue

    if len(corpus) < 2:
        return []

    try:
        compressor = LibraryCompressor(min_utility=1.5, max_primitives=16, max_arity=4)
        report = compressor.compress_corpus(corpus)
        primitives = getattr(report, "primitives", ())
        out: list[tuple[ASTNode, tuple[str, ...]]] = []
        for prim in primitives:
            body = getattr(prim, "body", None)
            if isinstance(body, ASTNode):
                out.append((body, tuple(cap_ids[:2])))
        return out
    except Exception:
        return []


@dataclass(frozen=True)
class HierarchicalSynthesisConfig:
    """Configuration for HierarchicalCEGISSynthesizer."""

    inner_max_depth: int = 4
    max_effective_depth: int = 8
    num_demes: int = 4
    population_per_deme: int = 12
    max_generations: int = 16
    max_eval_budget: int = 192
    novelty_dedup: bool = True
    use_proof_pruning: bool = True


def _canonical_ast_hash(node: ASTNode) -> str:
    """Compute a canonical SHA-256 hash of an ASTNode."""
    payload = json.dumps(ast_to_dict(node), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class _Individual:
    node: ASTNode
    composed_from: tuple[str, ...]
    fitness: float = 0.0


class _UCB1Bandit:
    """UCB1 multi-armed bandit for mutator operator selection."""

    def __init__(self, arms: Sequence[str], exploration: float = 1.414) -> None:
        self.arms = list(arms)
        self.exploration = exploration
        self.pulls: dict[str, int] = {a: 0 for a in self.arms}
        self.rewards: dict[str, float] = {a: 0.0 for a in self.arms}
        self.total_pulls: int = 0

    def select(self, rng: random.Random) -> str:
        untried = [a for a in self.arms if self.pulls[a] == 0]
        if untried:
            return rng.choice(untried)
        best_arm = self.arms[0]
        best_score = -1.0
        log_total = math.log(self.total_pulls + 1)
        for arm in self.arms:
            n = self.pulls[arm]
            avg = self.rewards[arm] / n
            score = avg + self.exploration * math.sqrt(log_total / n)
            if score > best_score:
                best_score = score
                best_arm = arm
        return best_arm

    def update(self, arm: str, reward: float) -> None:
        self.pulls[arm] += 1
        self.rewards[arm] += reward
        self.total_pulls += 1


class HierarchicalCEGISSynthesizer:
    """Hierarchical CEGIS synthesizer using ShinkaEvolve island-deme search."""

    def __init__(
        self,
        config: HierarchicalSynthesisConfig | None = None,
        *,
        seed: int = 42,
        max_depth: int | None = None,
        max_iterations: int | None = None,
    ) -> None:
        self.config = config or HierarchicalSynthesisConfig()
        self.seed = seed
        self._max_effective_depth = min(
            max_depth if max_depth is not None else self.config.max_effective_depth,
            MAX_AST_DEPTH,
        )
        self._max_eval_budget = min(
            max_iterations if max_iterations is not None else self.config.max_eval_budget,
            self.config.max_eval_budget,
        )

    def _matches_all(self, node: ASTNode, examples: Sequence[TraceExample]) -> bool:
        for ex in examples:
            try:
                out = eval_ast(node, ex.inputs)
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                return False
            if isinstance(out, bool) != isinstance(ex.output, bool):
                return False
            if out != ex.output:
                return False
        return True

    def _score_node(self, node: ASTNode, examples: Sequence[TraceExample]) -> float:
        if not examples:
            return 1.0
        hits = 0
        for ex in examples:
            try:
                out = eval_ast(node, ex.inputs)
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                continue
            if isinstance(out, bool) == isinstance(ex.output, bool) and out == ex.output:
                hits += 1
        return (hits / len(examples)) - 0.001 * _ast_depth(node)

    def _build_leaf_templates(
        self,
        examples: Sequence[TraceExample],
        input_vars: Sequence[str],
        mod_choices: Sequence[int],
        threshold_candidates: Sequence[int] | None,
    ) -> tuple[list[ASTNode], list[ASTNode], list[ASTNode]]:
        thresh_vals: list[int]
        if threshold_candidates is not None:
            thresh_vals = list(dict.fromkeys(threshold_candidates))
        else:
            seen: set[int] = {0, 1}
            for ex in examples:
                for v in input_vars:
                    val = ex.inputs.get(v)
                    if isinstance(val, int) and not isinstance(val, bool):
                        seen.update((val - 1, val, val + 1))
            thresh_vals = sorted(seen)

        thresh_nodes: list[ASTNode] = []
        for v in input_vars:
            v_node = ASTNode("VAR", (v,))
            for t in thresh_vals:
                t_node = ASTNode("CONST", (t,))
                for cmp_op in ("EQ", "NE", "LT", "LE", "GT", "GE"):
                    n = ASTNode(cmp_op, (v_node, t_node))
                    if _ast_depth(n) <= self.config.inner_max_depth:
                        thresh_nodes.append(n)

        mod_nodes: list[ASTNode] = []
        for m in mod_choices:
            if m == 0:
                continue
            m_node = ASTNode("CONST", (m,))
            for v in input_vars:
                mod_expr = ASTNode("MOD", (ASTNode("VAR", (v,)), m_node))
                for r in range(abs(m)):
                    n = ASTNode("EQ", (mod_expr, ASTNode("CONST", (r,))))
                    if _ast_depth(n) <= self.config.inner_max_depth:
                        mod_nodes.append(n)

        arith_nodes: list[ASTNode] = [
            ASTNode("CONST", (True,)),
            ASTNode("CONST", (False,)),
            ASTNode("CONST", (0,)),
            ASTNode("CONST", (1,)),
        ]
        for v in input_vars:
            arith_nodes.append(ASTNode("VAR", (v,)))
        for i, v1 in enumerate(input_vars):
            for v2 in input_vars[i + 1 :]:
                for op in ("ADD", "SUB", "MUL"):
                    n = ASTNode(op, (ASTNode("VAR", (v1,)), ASTNode("VAR", (v2,))))
                    if _ast_depth(n) <= self.config.inner_max_depth:
                        arith_nodes.append(n)

        return thresh_nodes, mod_nodes, arith_nodes

    def _extract_capsule_seeds(
        self,
        prior_capsules: Sequence[InventionCapsule],
    ) -> list[tuple[ASTNode, tuple[str, ...]]]:
        seeds: list[tuple[ASTNode, tuple[str, ...]]] = []
        for cap in prior_capsules:
            try:
                verify_capsule_integrity(cap)
                seeds.append((ast_from_dict(cap.ast_dict), (cap.capsule_id,)))
            except (CapsuleTamperError, ValueError):
                continue
        for i, cap_a in enumerate(prior_capsules):
            for cap_b in prior_capsules[i + 1 :]:
                for op in ("AND", "OR"):
                    try:
                        node = compose_primitives(cap_a, cap_b, op=op)
                        if _ast_depth(node) <= self._max_effective_depth:
                            seeds.append((node, (cap_a.capsule_id, cap_b.capsule_id)))
                    except (CapsuleTamperError, ValueError):
                        continue
        seeds.extend(_lazy_compress_capsules(prior_capsules))
        return seeds

    def _mutate(
        self,
        arm: str,
        parent: _Individual | None,
        rng: random.Random,
        thresh_nodes: Sequence[ASTNode],
        mod_nodes: Sequence[ASTNode],
        arith_nodes: Sequence[ASTNode],
        capsule_seeds: Sequence[tuple[ASTNode, tuple[str, ...]]],
    ) -> tuple[ASTNode, tuple[str, ...]]:
        if arm == "fresh_thresh" and thresh_nodes:
            return rng.choice(thresh_nodes), ()
        if arm == "fresh_mod" and mod_nodes:
            return rng.choice(mod_nodes), ()
        if arm == "capsule_or_compressed" and capsule_seeds:
            return rng.choice(capsule_seeds)
        if arm == "compound_if_mul_not":
            cond = rng.choice(thresh_nodes) if thresh_nodes else ASTNode("CONST", (True,))
            if rng.random() < 0.4 and thresh_nodes:
                return ASTNode("NOT", (cond,)), ()
            t_branch = rng.choice(arith_nodes) if arith_nodes else ASTNode("CONST", (1,))
            f_branch = rng.choice(arith_nodes) if arith_nodes else ASTNode("CONST", (0,))
            return ASTNode("IF", (cond, t_branch, f_branch)), ()

        # crossover_and_or or fallback
        left = parent.node if parent is not None else (
            rng.choice(thresh_nodes) if thresh_nodes else ASTNode("CONST", (True,))
        )
        right_pool = list(mod_nodes) + list(thresh_nodes)
        right = rng.choice(right_pool) if right_pool else ASTNode("CONST", (False,))
        op = rng.choice(("AND", "OR"))
        composed = ASTNode(op, (left, right))
        if _ast_depth(composed) <= self._max_effective_depth:
            return composed, parent.composed_from if parent is not None else ()
        return right, ()

    def synthesize(
        self,
        examples: Sequence[TraceExample],
        input_vars: Sequence[str],
        *,
        mod_choices: Sequence[int] = (5, 7, 11),
        threshold_candidates: Sequence[int] | None = None,
        prior_capsules: Sequence[InventionCapsule] = (),
        verifier_fn: Callable[[ASTNode], TraceExample | None] | None = None,
    ) -> SynthesisResult:
        """Synthesize an ASTNode satisfying all examples and verifier_fn."""
        rng = random.Random(self.seed)
        pool = list(examples)
        thresh_nodes, mod_nodes, arith_nodes = self._build_leaf_templates(
            pool, input_vars, mod_choices, threshold_candidates
        )
        capsule_seeds = self._extract_capsule_seeds(prior_capsules)

        seen_hashes: set[str] = set()
        eval_count = 0
        counterexamples_checked = 0

        def _try_accept(
            node: ASTNode, composed_from: tuple[str, ...]
        ) -> tuple[bool, float, SynthesisResult | None]:
            nonlocal eval_count, counterexamples_checked
            if eval_count >= self._max_eval_budget:
                return False, -1.0, None
            if _ast_depth(node) > self._max_effective_depth:
                return False, -1.0, None
            if self.config.use_proof_pruning and not _lazy_verify_ast_node_safety(
                node, input_vars
            ):
                return False, -1.0, None
            if self.config.novelty_dedup:
                h = _canonical_ast_hash(node)
                if h in seen_hashes:
                    return False, -1.0, None
                seen_hashes.add(h)

            eval_count += 1
            if self._matches_all(node, pool):
                if verifier_fn is None:
                    return True, 1.0, SynthesisResult(
                        program=node,
                        verified=True,
                        iterations=eval_count,
                        counterexamples_checked=counterexamples_checked,
                        composed_from=composed_from,
                    )
                ce = verifier_fn(node)
                if ce is None:
                    return True, 1.0, SynthesisResult(
                        program=node,
                        verified=True,
                        iterations=eval_count,
                        counterexamples_checked=counterexamples_checked,
                        composed_from=composed_from,
                    )
                counterexamples_checked += 1
                pool.append(ce)
            return True, self._score_node(node, pool), None

        arms = (
            "fresh_thresh",
            "fresh_mod",
            "compound_if_mul_not",
            "capsule_or_compressed",
            "crossover_and_or",
        )
        bandit = _UCB1Bandit(arms)
        demes: list[list[_Individual]] = [[] for _ in range(max(1, self.config.num_demes))]

        # Seed initial demes, interleaving capsule_seeds and fresh templates
        seed_queue: list[tuple[ASTNode, tuple[str, ...]]] = []
        max_len = max(len(capsule_seeds), len(thresh_nodes), len(mod_nodes), 1)
        for i in range(max_len):
            if i < len(capsule_seeds):
                seed_queue.append(capsule_seeds[i])
            if i < len(thresh_nodes):
                seed_queue.append((thresh_nodes[i], ()))
            if i < len(mod_nodes):
                seed_queue.append((mod_nodes[i], ()))

        sq_idx = 0
        for deme in demes:
            while len(deme) < self.config.population_per_deme and eval_count < self._max_eval_budget:
                if sq_idx < len(seed_queue):
                    node, comp = seed_queue[sq_idx]
                    sq_idx += 1
                else:
                    arm = bandit.select(rng)
                    node, comp = self._mutate(
                        arm, None, rng, thresh_nodes, mod_nodes, arith_nodes, capsule_seeds
                    )
                accepted, fitness, result = _try_accept(node, comp)
                if result is not None:
                    return result
                if accepted:
                    deme.append(_Individual(node=node, composed_from=comp, fitness=fitness))
                elif sq_idx >= len(seed_queue):
                    break

        # Island-deme evolutionary generations
        for gen in range(self.config.max_generations):
            if eval_count >= self._max_eval_budget:
                break
            for deme in demes:
                if eval_count >= self._max_eval_budget:
                    break
                parent = max(deme, key=lambda ind: ind.fitness) if deme else None
                arm = bandit.select(rng)
                node, comp = self._mutate(
                    arm, parent, rng, thresh_nodes, mod_nodes, arith_nodes, capsule_seeds
                )
                accepted, fitness, result = _try_accept(node, comp)
                if result is not None:
                    return result
                if accepted:
                    bandit.update(arm, max(0.0, fitness))
                    deme.append(_Individual(node=node, composed_from=comp, fitness=fitness))
                    if len(deme) > self.config.population_per_deme:
                        deme.sort(key=lambda ind: ind.fitness, reverse=True)
                        del deme[self.config.population_per_deme :]
                else:
                    bandit.update(arm, 0.0)

            # Periodic ring migration every 4 generations
            if (gen + 1) % 4 == 0 and len(demes) > 1:
                migrants = [
                    max(d, key=lambda ind: ind.fitness) if d else None for d in demes
                ]
                for idx, migrant in enumerate(migrants):
                    if migrant is not None:
                        target = demes[(idx + 1) % len(demes)]
                        target.append(migrant)

        best_ind: _Individual | None = None
        for deme in demes:
            for ind in deme:
                if best_ind is None or ind.fitness > best_ind.fitness:
                    best_ind = ind

        return SynthesisResult(
            program=best_ind.node if best_ind is not None else ASTNode("CONST", (False,)),
            verified=False,
            iterations=eval_count,
            counterexamples_checked=counterexamples_checked,
            composed_from=best_ind.composed_from if best_ind is not None else (),
        )


def _run_self_test() -> int:
    synth = HierarchicalCEGISSynthesizer()
    examples = [
        TraceExample(inputs={"x": 0}, output=True),
        TraceExample(inputs={"x": 5}, output=True),
        TraceExample(inputs={"x": 3}, output=False),
        TraceExample(inputs={"x": 7}, output=False),
    ]
    res = synth.synthesize(examples, ["x"], mod_choices=(5,))
    assert res.verified, f"Expected verified=True, got {res}"
    assert res.iterations <= synth.config.max_eval_budget
    print(f"hierarchical_cegis self-test OK (iterations={res.iterations})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hierarchical CEGIS Synthesizer")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
