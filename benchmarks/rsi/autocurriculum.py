"""Absolute Zero (AZR) Autocurriculum Engine (Pure Python stdlib).

Implements:
1. `AZRTask`: Frozen task specification for deduction, abduction, and induction.
2. `ZPDProposer`: Zone of Proximal Development task proposer with learnability reward.
3. `AdversarialTestVerifier`: Bounded Sol-Ver verifier with boundary/counterexample probes.
4. `AutocurriculumEngine`: Propose -> Solve -> Verify -> Distill Capsule loop.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.invention_synthesizer import (
    ASTNode,
    CEGISSynthesizer,
    CapsuleArchive,
    InventionCapsule,
    MAX_EVAL_STEPS,
    TraceExample,
    ast_from_dict,
    ast_to_dict,
    build_capsule,
    eval_ast,
    verify_capsule_integrity,
)

TASK_TYPES: tuple[str, ...] = ("deduction", "abduction", "induction")


def program_signature(node: ASTNode) -> str:
    """Canonical SHA-256 hex digest of ast_to_dict(node) for zero-overlap splits."""
    canonical = json.dumps(ast_to_dict(node), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strict_equal(a: Any, b: Any) -> bool:
    """Compare values without conflating bool and int (True == 1)."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


@dataclass(frozen=True)
class AZRTask:
    """Frozen Absolute Zero task across deduction, abduction, or induction."""

    task_id: str
    task_type: str
    program_ast: ASTNode
    input_vars: tuple[str, ...]
    inputs: dict[str, Any]
    expected_output: Any
    examples: tuple[TraceExample, ...]
    difficulty: int
    generation: int
    parent_task_id: str | None = None

    @property
    def mode(self) -> str:
        return self.task_type

    @property
    def sha256(self) -> str:
        return program_signature(self.program_ast)

    def __post_init__(self) -> None:
        if self.task_type not in TASK_TYPES:
            raise ValueError(f"Invalid task_type: {self.task_type!r}")
        if self.difficulty < 1:
            raise ValueError(f"difficulty must be >= 1, got {self.difficulty}")
        if self.generation < 0:
            raise ValueError(f"generation must be >= 0, got {self.generation}")
        # Validate AST structure and eval_ast compatibility
        ast_to_dict(self.program_ast)
        if self.inputs and all(v in self.inputs for v in self.input_vars):
            eval_ast(self.program_ast, self.inputs)
        elif self.examples:
            eval_ast(self.program_ast, self.examples[0].inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "program_ast": ast_to_dict(self.program_ast),
            "input_vars": list(self.input_vars),
            "inputs": dict(self.inputs),
            "expected_output": self.expected_output,
            "examples": [
                {"inputs": dict(ex.inputs), "output": ex.output}
                for ex in self.examples
            ],
            "difficulty": self.difficulty,
            "generation": self.generation,
            "parent_task_id": self.parent_task_id,
            "sha256": self.sha256,
        }


class ZPDProposer:
    """Zone of Proximal Development (ZPD) task proposer."""

    def __init__(
        self,
        *,
        seed: int = 20261220,
        zpd_low: float = 0.25,
        zpd_high: float = 0.75,
    ) -> None:
        self.seed = seed
        self.zpd_low = zpd_low
        self.zpd_high = zpd_high
        self._current_difficulty = 1

    @staticmethod
    def learnability_reward(solve_rate: float) -> float:
        """Compute ZPD learnability reward: peaks at 1.0 when p=0.5, 0.0 at extremes."""
        if solve_rate <= 0.0 or solve_rate >= 1.0:
            return 0.0
        return 1.0 - abs(2.0 * solve_rate - 1.0)

    def target_difficulty(self, recent_solve_rate: float, current_difficulty: int) -> int:
        """Ratchet difficulty up if > zpd_high, down if < zpd_low, else hold in [1, 5]."""
        clamped = max(1, min(5, current_difficulty))
        if recent_solve_rate > self.zpd_high:
            return min(5, clamped + 1)
        if recent_solve_rate < self.zpd_low:
            return max(1, clamped - 1)
        return clamped

    def _build_program(
        self,
        rng: random.Random,
        difficulty: int,
        prior_capsules: Sequence[InventionCapsule],
    ) -> tuple[ASTNode, tuple[str, ...], str | None]:
        """Construct a non-trivial ASTNode scaled by difficulty (1..5)."""
        parent_id: str | None = None
        if difficulty <= 1:
            k = rng.randint(-20, 20)
            op = rng.choice(("ADD", "SUB", "MUL", "GT", "LT"))
            if op in ("ADD", "SUB", "MUL") and k == 0:
                k = rng.choice((-1, 1)) * rng.randint(1, 20)
            node = ASTNode(op, (ASTNode("VAR", ("x",)), ASTNode("CONST", (k,))))
            return node, ("x",), parent_id

        if difficulty == 2:
            k = rng.randint(2, 6)
            t = rng.randint(1, 5)
            choice = rng.randint(0, 2)
            if choice == 0:
                node = ASTNode(
                    "EQ",
                    (
                        ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (k,)))),
                        ASTNode("CONST", (0,)),
                    ),
                )
            elif choice == 1:
                node = ASTNode(
                    "AND",
                    (
                        ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (0,)))),
                        ASTNode("LT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (t + 4,)))),
                    ),
                )
            else:
                node = ASTNode(
                    "ADD",
                    (
                        ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))),
                        ASTNode("CONST", (t,)),
                    ),
                )
            return node, ("x",), parent_id

        if difficulty == 3:
            m = rng.randint(2, 5)
            t = rng.randint(1, 6)
            if rng.randint(0, 1) == 0:
                node = ASTNode(
                    "AND",
                    (
                        ASTNode(
                            "EQ",
                            (
                                ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (m,)))),
                                ASTNode("CONST", (0,)),
                            ),
                        ),
                        ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (t,)))),
                    ),
                )
                return node, ("x",), parent_id
            node = ASTNode(
                "ADD",
                (
                    ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (m,)))),
                    ASTNode("VAR", ("y",)),
                ),
            )
            return node, ("x", "y"), parent_id

        # Difficulty 4..5: compositional, optionally reusing verified prior_capsules
        if prior_capsules:
            valid_caps = []
            for cap in prior_capsules:
                try:
                    verify_capsule_integrity(cap)
                    valid_caps.append(cap)
                except Exception:
                    continue
            if len(valid_caps) >= 2:
                cap_a, cap_b = rng.sample(valid_caps, 2)
                node_a = ast_from_dict(cap_a.ast_dict)
                node_b = ast_from_dict(cap_b.ast_dict)
                op = rng.choice(("AND", "OR"))
                parent_id = cap_a.capsule_id
                vars_union = tuple(
                    dict.fromkeys(list(cap_a.input_vars) + list(cap_b.input_vars))
                )
                return ASTNode(op, (node_a, node_b)), vars_union, parent_id

        m1 = rng.randint(2, 4)
        m2 = rng.randint(3, 6)
        t = rng.randint(2, 8)
        if difficulty == 4:
            node = ASTNode(
                "OR",
                (
                    ASTNode(
                        "EQ",
                        (
                            ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (m1,)))),
                            ASTNode("CONST", (0,)),
                        ),
                    ),
                    ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (t,)))),
                ),
            )
            return node, ("x",), parent_id

        node = ASTNode(
            "AND",
            (
                ASTNode(
                    "EQ",
                    (
                        ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (m1,)))),
                        ASTNode("CONST", (0,)),
                    ),
                ),
                ASTNode(
                    "OR",
                    (
                        ASTNode(
                            "EQ",
                            (
                                ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (m2,)))),
                                ASTNode("CONST", (0,)),
                            ),
                        ),
                        ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (t,)))),
                    ),
                ),
            ),
        )
        return node, ("x",), parent_id

    @staticmethod
    def _is_non_trivial(node: ASTNode, input_vars: Sequence[str]) -> bool:
        """Reject constant/degenerate ASTs or ones that raise ZeroDivisionError."""
        sample_vals = [-3, -1, 0, 1, 2, 3, 4, 6, 9, 12]
        outputs: list[Any] = []
        for val in sample_vals:
            env = {v: val + idx for idx, v in enumerate(input_vars)}
            try:
                out = eval_ast(node, env)
            except (ZeroDivisionError, ValueError, RuntimeError):
                return False
            outputs.append(out)
        first = outputs[0]
        return any(not _strict_equal(o, first) for o in outputs[1:])

    def propose_task(
        self,
        *,
        generation: int,
        task_type: str,
        difficulty: int,
        prior_capsules: Sequence[InventionCapsule] = (),
        excluded_program_hashes: AbstractSet[str] = frozenset(),
    ) -> AZRTask:
        """Generate a deterministic, non-trivial AZRTask; never collides with excluded hashes."""
        if task_type not in TASK_TYPES:
            raise ValueError(f"Unsupported task_type: {task_type!r}")
        diff = max(1, min(5, difficulty))

        for attempt in range(256):
            effective_diff = min(5, diff + (attempt // 64))
            rng = random.Random(
                f"{self.seed}:{generation}:{task_type}:{effective_diff}:{attempt}"
            )
            prog, input_vars, parent_id = self._build_program(
                rng, effective_diff, prior_capsules
            )
            sig = program_signature(prog)
            if sig in excluded_program_hashes:
                continue
            if not self._is_non_trivial(prog, input_vars):
                continue

            # Build deterministic trace examples
            examples: list[TraceExample] = []
            probe_ints = [-2, 0, 1, 2, 3, 4, 6, 8, 9, 12]
            for idx in range(6):
                env = {
                    v: probe_ints[(idx + v_i * 2) % len(probe_ints)]
                    for v_i, v in enumerate(input_vars)
                }
                out = eval_ast(prog, env)
                examples.append(TraceExample(inputs=env, output=out))

            query_env = {
                v: rng.randint(-5, 12) for v in input_vars
            }
            expected = eval_ast(prog, query_env)
            task_id = f"azr_g{generation}_{task_type[:3]}_{sig[:10]}"
            return AZRTask(
                task_id=task_id,
                task_type=task_type,
                program_ast=prog,
                input_vars=input_vars,
                inputs=query_env,
                expected_output=expected,
                examples=tuple(examples),
                difficulty=diff,
                generation=generation,
                parent_task_id=parent_id,
            )

        raise RuntimeError(
            f"Failed to propose non-colliding task after 256 attempts "
            f"(generation={generation}, task_type={task_type}, difficulty={diff})"
        )

    def propose_batch(
        self,
        *,
        generation: int,
        batch_size: int,
        recent_solve_rate: float,
        prior_capsules: Sequence[InventionCapsule] = (),
        excluded_program_hashes: AbstractSet[str] = frozenset(),
    ) -> list[AZRTask]:
        """Propose a balanced batch of tasks at the ZPD-ratcheted difficulty."""
        self._current_difficulty = self.target_difficulty(
            recent_solve_rate, self._current_difficulty
        )
        tasks: list[AZRTask] = []
        local_excluded = set(excluded_program_hashes)
        for i in range(batch_size):
            t_type = TASK_TYPES[i % len(TASK_TYPES)]
            task = self.propose_task(
                generation=generation,
                task_type=t_type,
                difficulty=self._current_difficulty,
                prior_capsules=prior_capsules,
                excluded_program_hashes=local_excluded,
            )
            local_excluded.add(task.sha256)
            tasks.append(task)
        return tasks


@dataclass(frozen=True)
class VerificationVerdict:
    """Result of independent bounded adversarial verification."""

    task_id: str
    task_type: str
    passed: bool
    accuracy: float
    reward: float
    rejected_trivial: bool
    reason: str
    steps_used: int


class AdversarialTestVerifier:
    """Independent Sol-Ver verifier with boundary/counterexample probes."""

    def __init__(
        self,
        *,
        max_steps: int = MAX_EVAL_STEPS,
        n_adversarial_probes: int = 4,
        seed: int = 20261220,
    ) -> None:
        self.max_steps = max_steps
        self.n_adversarial_probes = n_adversarial_probes
        self.seed = seed

    def _adversarial_envs(self, task: AZRTask) -> list[dict[str, Any]]:
        """Generate boundary & counterexample inputs (zeros, negatives, mod edges)."""
        boundary_vals = [0, -1, -7, 2, 3, 5, 10, -10]
        rng = random.Random(f"{self.seed}:{task.task_id}")
        envs: list[dict[str, Any]] = []
        for i in range(self.n_adversarial_probes):
            env: dict[str, Any] = {}
            for v_idx, var in enumerate(task.input_vars):
                if i < len(boundary_vals):
                    env[var] = boundary_vals[(i + v_idx) % len(boundary_vals)]
                else:
                    env[var] = rng.randint(-15, 15)
            envs.append(env)
        return envs

    @staticmethod
    def _is_constant_ast(node: ASTNode) -> bool:
        return node.op == "CONST"

    def verify_solution(
        self,
        task: AZRTask,
        candidate: ASTNode | Mapping[str, Any] | Any,
    ) -> VerificationVerdict:
        """Verify candidate solution using bounded eval_ast (ZERO eval/exec)."""
        if task.task_type == "deduction":
            expected = eval_ast(task.program_ast, task.inputs, max_steps=self.max_steps)
            ok = _strict_equal(candidate, expected)
            return VerificationVerdict(
                task_id=task.task_id,
                task_type=task.task_type,
                passed=ok,
                accuracy=1.0 if ok else 0.0,
                reward=1.0 if ok else 0.0,
                rejected_trivial=False,
                reason="exact_match" if ok else f"expected {expected!r}, got {candidate!r}",
                steps_used=1,
            )

        if task.task_type == "abduction":
            if not isinstance(candidate, Mapping):
                return VerificationVerdict(
                    task_id=task.task_id,
                    task_type=task.task_type,
                    passed=False,
                    accuracy=0.0,
                    reward=0.0,
                    rejected_trivial=False,
                    reason="abduction candidate must be a Mapping",
                    steps_used=0,
                )
            if not all(v in candidate for v in task.input_vars):
                return VerificationVerdict(
                    task_id=task.task_id,
                    task_type=task.task_type,
                    passed=False,
                    accuracy=0.0,
                    reward=0.0,
                    rejected_trivial=False,
                    reason="abduction candidate missing required input_vars",
                    steps_used=0,
                )
            try:
                out = eval_ast(task.program_ast, candidate, max_steps=self.max_steps)
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError) as exc:
                return VerificationVerdict(
                    task_id=task.task_id,
                    task_type=task.task_type,
                    passed=False,
                    accuracy=0.0,
                    reward=0.0,
                    rejected_trivial=False,
                    reason=f"eval_error: {exc}",
                    steps_used=1,
                )
            ok = _strict_equal(out, task.expected_output)
            return VerificationVerdict(
                task_id=task.task_id,
                task_type=task.task_type,
                passed=ok,
                accuracy=1.0 if ok else 0.0,
                reward=1.0 if ok else 0.0,
                rejected_trivial=False,
                reason="abduction_satisfied" if ok else f"got {out!r}, expected {task.expected_output!r}",
                steps_used=1,
            )

        # Induction
        if not isinstance(candidate, ASTNode):
            return VerificationVerdict(
                task_id=task.task_id,
                task_type=task.task_type,
                passed=False,
                accuracy=0.0,
                reward=0.0,
                rejected_trivial=False,
                reason="induction candidate must be an ASTNode",
                steps_used=0,
            )
        if self._is_constant_ast(candidate) and not self._is_constant_ast(task.program_ast):
            return VerificationVerdict(
                task_id=task.task_id,
                task_type=task.task_type,
                passed=False,
                accuracy=0.0,
                reward=0.0,
                rejected_trivial=True,
                reason="rejected_constant_hypothesis",
                steps_used=1,
            )

        probes: list[dict[str, Any]] = [dict(ex.inputs) for ex in task.examples]
        if task.inputs:
            probes.append(dict(task.inputs))
        probes.extend(self._adversarial_envs(task))

        matches = 0
        steps = 0
        for env in probes:
            steps += 1
            try:
                expected = eval_ast(task.program_ast, env, max_steps=self.max_steps)
                actual = eval_ast(candidate, env, max_steps=self.max_steps)
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                continue
            if _strict_equal(actual, expected):
                matches += 1

        accuracy = matches / len(probes) if probes else 0.0
        passed = matches == len(probes) and len(probes) > 0
        return VerificationVerdict(
            task_id=task.task_id,
            task_type=task.task_type,
            passed=passed,
            accuracy=accuracy,
            reward=1.0 if passed else accuracy * 0.5,
            rejected_trivial=False,
            reason="all_probes_passed" if passed else f"passed {matches}/{len(probes)} probes",
            steps_used=steps,
        )


@dataclass(frozen=True)
class GenerationMetrics:
    """Metrics for one generation of the AZR autocurriculum."""

    generation: int
    tasks_proposed: int
    tasks_solved: int
    solve_rate: float
    mean_difficulty: float
    mean_reward: float
    capsules_archived: int


class AutocurriculumEngine:
    """Propose -> Solve -> Adversarial Verify -> Distill Capsule loop."""

    def __init__(
        self,
        *,
        repo_id: str = "fractalpus-azr",
        archive_dir: Path | str | None = None,
        seed: int = 20261220,
        curriculum_mode: str = "zpd_ratchet",
        proposer: ZPDProposer | None = None,
        verifier: AdversarialTestVerifier | None = None,
        synthesizer: CEGISSynthesizer | None = None,
    ) -> None:
        if curriculum_mode not in ("static", "random", "zpd_ratchet"):
            raise ValueError(f"Invalid curriculum_mode: {curriculum_mode!r}")
        self.repo_id = repo_id
        self.seed = seed
        self.curriculum_mode = curriculum_mode
        if archive_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="azr_archive_")
            self.archive_dir = Path(self._temp_dir.name)
        else:
            self._temp_dir = None
            self.archive_dir = Path(archive_dir)
        self.archive = CapsuleArchive(self.archive_dir, repo_id)
        self.proposer = proposer or ZPDProposer(seed=seed)
        self.verifier = verifier or AdversarialTestVerifier(seed=seed)
        self.synthesizer = synthesizer or CEGISSynthesizer(max_depth=4, max_iterations=64)
        self._recent_solve_rate = 0.5
        self._rng = random.Random(seed)
        self.proposed_program_hashes: set[str] = set()

    def _prior_capsules(self) -> list[InventionCapsule]:
        if self.curriculum_mode != "zpd_ratchet":
            return []
        return self.archive.list_capsules()

    def solve_task(self, task: AZRTask) -> tuple[Any, int]:
        """Solve deduction, abduction, or induction using bounded eval_ast & CEGIS."""
        if task.task_type == "deduction":
            val = eval_ast(task.program_ast, task.inputs)
            return val, 1

        if task.task_type == "abduction":
            search_vals = [0, 1, -1, 2, -2, 3, 4, 5, 6, 7, 8, 9, 10, -3, -5]
            for idx, v0 in enumerate(search_vals):
                if len(task.input_vars) == 1:
                    env = {task.input_vars[0]: v0}
                    try:
                        if _strict_equal(eval_ast(task.program_ast, env), task.expected_output):
                            return env, idx + 1
                    except (ZeroDivisionError, ValueError, RuntimeError):
                        continue
                else:
                    for v1 in search_vals[:8]:
                        env = {task.input_vars[0]: v0, task.input_vars[1]: v1}
                        for extra_v in task.input_vars[2:]:
                            env[extra_v] = 0
                        try:
                            if _strict_equal(eval_ast(task.program_ast, env), task.expected_output):
                                return env, idx + 1
                        except (ZeroDivisionError, ValueError, RuntimeError):
                            continue
            return {}, len(search_vals)

        # Induction
        prior = self._prior_capsules()
        result = self.synthesizer.synthesize(
            task.examples,
            task.input_vars,
            prior_capsules=prior,
        )
        return result.program, result.iterations

    def _distill_capsule(self, task: AZRTask, candidate: ASTNode, verdict: VerificationVerdict) -> bool:
        if self.curriculum_mode != "zpd_ratchet" or not verdict.passed:
            return False
        if not isinstance(candidate, ASTNode):
            return False
        cap = build_capsule(
            name=f"azr_{task.task_id}",
            program=candidate,
            input_vars=task.input_vars,
            repo_id=self.repo_id,
            domain_tags=("azr", task.task_type, f"d{task.difficulty}"),
            parent_capsule_ids=(task.parent_task_id,) if task.parent_task_id else (),
            verification_summary={"accuracy": verdict.accuracy, "generation": task.generation},
        )
        self.archive.save_capsule(cap)
        return True

    def step_generation(
        self,
        generation: int,
        *,
        batch_size: int = 6,
        excluded_program_hashes: AbstractSet[str] = frozenset(),
    ) -> GenerationMetrics:
        """Run one generation: propose -> solve -> verify -> distill."""
        prior = self._prior_capsules()
        combined_excluded = set(excluded_program_hashes) | self.proposed_program_hashes

        if self.curriculum_mode == "static":
            tasks = []
            for i in range(batch_size):
                t_type = TASK_TYPES[i % len(TASK_TYPES)]
                t = self.proposer.propose_task(
                    generation=generation,
                    task_type=t_type,
                    difficulty=1,
                    prior_capsules=(),
                    excluded_program_hashes=combined_excluded,
                )
                combined_excluded.add(t.sha256)
                tasks.append(t)
        elif self.curriculum_mode == "random":
            tasks = []
            for i in range(batch_size):
                t_type = TASK_TYPES[i % len(TASK_TYPES)]
                diff = self._rng.randint(1, 5)
                t = self.proposer.propose_task(
                    generation=generation,
                    task_type=t_type,
                    difficulty=diff,
                    prior_capsules=(),
                    excluded_program_hashes=combined_excluded,
                )
                combined_excluded.add(t.sha256)
                tasks.append(t)
        else:
            tasks = self.proposer.propose_batch(
                generation=generation,
                batch_size=batch_size,
                recent_solve_rate=self._recent_solve_rate,
                prior_capsules=prior,
                excluded_program_hashes=combined_excluded,
            )

        solved = 0
        total_reward = 0.0
        archived = 0
        for task in tasks:
            self.proposed_program_hashes.add(task.sha256)
            candidate, _ = self.solve_task(task)
            verdict = self.verifier.verify_solution(task, candidate)
            if verdict.passed:
                solved += 1
                if task.task_type == "induction" and self._distill_capsule(task, candidate, verdict):
                    archived += 1
            total_reward += verdict.reward

        solve_rate = solved / len(tasks) if tasks else 0.0
        self._recent_solve_rate = solve_rate
        mean_diff = sum(t.difficulty for t in tasks) / len(tasks) if tasks else 0.0
        mean_rew = total_reward / len(tasks) if tasks else 0.0
        return GenerationMetrics(
            generation=generation,
            tasks_proposed=len(tasks),
            tasks_solved=solved,
            solve_rate=solve_rate,
            mean_difficulty=mean_diff,
            mean_reward=mean_rew,
            capsules_archived=archived,
        )

    def run(
        self,
        *,
        n_generations: int = 5,
        batch_size: int = 6,
        excluded_program_hashes: AbstractSet[str] = frozenset(),
    ) -> list[GenerationMetrics]:
        """Run n_generations of the autocurriculum."""
        return [
            self.step_generation(
                g,
                batch_size=batch_size,
                excluded_program_hashes=excluded_program_hashes,
            )
            for g in range(n_generations)
        ]

    def evaluate_tasks(self, tasks: Sequence[AZRTask]) -> list[VerificationVerdict]:
        """Evaluate the current engine on a held-out list of AZRTasks."""
        verdicts: list[VerificationVerdict] = []
        for task in tasks:
            candidate, _ = self.solve_task(task)
            verdicts.append(self.verifier.verify_solution(task, candidate))
        return verdicts


_LAZY_FORGE_EXPORTS = frozenset({
    "CoevolutionForge",
    "CoevolutionGenerationReceipt",
    "ForgeConfig",
    "ForgeResult",
})


def __getattr__(name: str) -> Any:
    if name in _LAZY_FORGE_EXPORTS:
        from benchmarks.rsi import coevolution_forge as _cf

        value = getattr(_cf, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run_coevolution_forge(config: Any = None) -> Any:
    """Run the co-evolutionary solver/verifier forge and return its ForgeResult."""
    from benchmarks.rsi.coevolution_forge import CoevolutionForge

    return CoevolutionForge(config=config).run()


def replenish_arena_suite(
    arena: Any,
    retired_suite_id: str,
    *,
    verifier_votes: Sequence[Any] | None = None,
) -> Any:
    """Bridge ZPD hard-task generation to replenish a retired saturated FrontierArenaV2 suite."""
    from fractalpus.frontier_arena_v2 import FrontierArenaV2

    target_arena = arena if arena is not None else FrontierArenaV2()
    return target_arena.replenish_suite(retired_suite_id, verifier_votes=verifier_votes)


def run_frontier_arena_self_test() -> dict[str, Any]:
    """Run FrontierArenaV2 deterministic self-test via live runtime bridge."""
    from fractalpus.frontier_arena_v2 import FrontierArenaV2

    result = FrontierArenaV2().run_self_test()
    if "ok" not in result:
        result["ok"] = bool(
            result.get("leaderboard")
            and result.get("step1", {}).get("replenished_suites")
        )
    return result


def run_self_test() -> dict[str, Any]:
    """Deterministic self-test exercising deduction, abduction, induction, ZPD, and capsules."""
    with tempfile.TemporaryDirectory(prefix="azr_selftest_") as tmpdir:
        engine = AutocurriculumEngine(
            repo_id="azr-selftest",
            archive_dir=tmpdir,
            seed=20261220,
            curriculum_mode="zpd_ratchet",
        )
        metrics = engine.run(n_generations=3, batch_size=6)
        capsules = engine.archive.list_capsules()
        all_valid = all(verify_capsule_integrity(c) for c in capsules)
        total_solved = sum(m.tasks_solved for m in metrics)
        ok = (
            len(metrics) == 3
            and total_solved > 0
            and len(capsules) > 0
            and all_valid
            and ZPDProposer.learnability_reward(0.5) == 1.0
            and ZPDProposer.learnability_reward(0.0) == 0.0
        )
        return {
            "ok": ok,
            "generations": len(metrics),
            "total_solved": total_solved,
            "capsules_archived": len(capsules),
            "final_mean_difficulty": metrics[-1].mean_difficulty,
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AZR Autocurriculum CLI")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run deterministic self-test and print compact JSON.",
    )
    parser.add_argument(
        "--frontier-arena-self-test",
        action="store_true",
        help="Run FrontierArenaV2 deterministic self-test and print compact JSON.",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        result = run_self_test()
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0 if result.get("ok") else 1
    if args.frontier_arena_self_test:
        result = run_frontier_arena_self_test()
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0 if result.get("ok") else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
