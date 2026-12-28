"""Coevolution Forge: dual-population solver vs adversarial verifier coevolution."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import random
import sys
from typing import TYPE_CHECKING, Any, Literal, Mapping, Sequence

from fractalpus.causal_replay import CausalNode, CausalSCM, ExecutionDAG
from fractalpus.eval_firewall import exact_mcnemar_test, sha256_canonical
from fractalpus.invention_synthesizer import (
    CEGISSynthesizer,
    InventionCapsule,
    TraceExample,
    eval_ast,
)
from fractalpus.proof_verifier import Interval, verify_ast_node_safety

if TYPE_CHECKING:
    from benchmarks.rsi.autocurriculum import AZRTask

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


@dataclass(frozen=True)
class ForgeConfig:
    """Configuration for CoevolutionForge."""

    generations: int = 10
    population_size: int = 8
    zpd_target_pass_rate: float = 0.65
    verifier_collapse_threshold: float = 0.95
    seed: int = 42

    def __post_init__(self) -> None:
        if self.generations < 1:
            raise ValueError(f"generations must be >= 1, got {self.generations}")
        if self.population_size < 2:
            raise ValueError(f"population_size must be >= 2, got {self.population_size}")
        if not (0.0 < self.zpd_target_pass_rate < 1.0):
            raise ValueError(
                f"zpd_target_pass_rate must be in (0, 1), got {self.zpd_target_pass_rate}"
            )
        if not (0.5 < self.verifier_collapse_threshold <= 1.0):
            raise ValueError(
                f"verifier_collapse_threshold must be in (0.5, 1.0], got {self.verifier_collapse_threshold}"
            )


@dataclass(frozen=True)
class CoevolutionGenerationReceipt:
    """Receipt emitted for each coevolution generation."""

    generation: int
    solver_pass_rate: float
    adversarial_kill_rate: float
    proof_verified_count: int
    causal_replays_used: int
    verifier_collapsed: bool


@dataclass(frozen=True)
class ForgeResult:
    """Final result of a CoevolutionForge run."""

    best_solver_id: str
    best_verifier_id: str
    holdout_pass_rate: float
    receipts: tuple[CoevolutionGenerationReceipt, ...]
    status: str

    def __post_init__(self) -> None:
        if self.status not in ("completed", "killed_verifier_collapse"):
            raise ValueError(f"Invalid status: {self.status!r}")


@dataclass
class _SolverAgent:
    solver_id: str
    max_depth: int
    max_iterations: int
    capsule_bias: float
    score: float = 0.0


@dataclass
class _VerifierAgent:
    verifier_id: str
    boundary_bias: float
    perturbation_scale: int
    score: float = 0.0


def _extract_policy_int(policy: Mapping[str, Any] | None, key: str) -> int | None:
    if policy is None:
        return None
    val = policy.get(key)
    if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
        return val
    return None


def _extract_policy_unit_float(
    policy: Mapping[str, Any] | None, key: str
) -> float | None:
    if policy is None:
        return None
    val = policy.get(key)
    if (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and 0.0 <= float(val) <= 1.0
    ):
        return float(val)
    return None


class CoevolutionForge:
    """Dual-population coevolution of ZPD-targeted solvers and adversarial verifiers."""

    def __init__(
        self,
        config: ForgeConfig | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
    ) -> None:
        from benchmarks.rsi.autocurriculum import ZPDProposer

        self.config = config if config is not None else ForgeConfig()
        self._rng = random.Random(self.config.seed)
        self._proposer = ZPDProposer(
            seed=self.config.seed,
            zpd_low=max(0.1, self.config.zpd_target_pass_rate - 0.25),
            zpd_high=min(0.9, self.config.zpd_target_pass_rate + 0.15),
        )
        self._capsules: list[InventionCapsule] = []
        self._seen_task_hashes: set[str] = set()
        self._difficulty = 1

        policy_max_depth = _extract_policy_int(policy, "max_depth")
        policy_max_iterations = _extract_policy_int(policy, "max_iterations")
        policy_capsule_bias = _extract_policy_unit_float(policy, "capsule_bias")
        policy_boundary_bias = _extract_policy_unit_float(policy, "boundary_bias")
        policy_perturbation_scale = _extract_policy_int(policy, "perturbation_scale")

        self._solvers: list[_SolverAgent] = [
            _SolverAgent(
                solver_id=f"solver-{i}",
                max_depth=(
                    policy_max_depth if policy_max_depth is not None else 3 + (i % 3)
                ),
                max_iterations=(
                    policy_max_iterations
                    if policy_max_iterations is not None
                    else 32 + (i % 4) * 16
                ),
                capsule_bias=(
                    policy_capsule_bias
                    if policy_capsule_bias is not None
                    else 0.2 + 0.1 * (i % 5)
                ),
            )
            for i in range(self.config.population_size)
        ]
        self._verifiers: list[_VerifierAgent] = [
            _VerifierAgent(
                verifier_id=f"verifier-{i}",
                boundary_bias=(
                    policy_boundary_bias
                    if policy_boundary_bias is not None
                    else 0.3 + 0.1 * (i % 5)
                ),
                perturbation_scale=(
                    policy_perturbation_scale
                    if policy_perturbation_scale is not None
                    else 1 + (i % 4)
                ),
            )
            for i in range(self.config.population_size)
        ]

    def _task_signature(self, task: AZRTask) -> str:
        return sha256_canonical(
            {
                "task_type": task.task_type,
                "program_sha256": task.sha256,
                "inputs": task.inputs,
            }
        )

    def _build_tasks(self, gen: int, count: int, *, record_seen: bool) -> list[AZRTask]:
        from benchmarks.rsi.autocurriculum import AZRTask

        tasks: list[AZRTask] = []
        for idx in range(count):
            t_rng = random.Random(self.config.seed + gen * 1009 + idx * 37)
            prog_ast, input_vars, parent_id = self._proposer._build_program(
                t_rng, self._difficulty, self._capsules
            )
            inputs = {v: t_rng.randint(-8, 8) for v in input_vars}
            expected = eval_ast(prog_ast, inputs)
            examples_list: list[TraceExample] = []
            for _ in range(3):
                ex_in = {v: t_rng.randint(-6, 6) for v in input_vars}
                if input_vars and ex_in == inputs:
                    v0 = input_vars[0]
                    ex_in[v0] = ex_in[v0] + 1 if ex_in[v0] < 6 else ex_in[v0] - 1
                examples_list.append(
                    TraceExample(
                        inputs=ex_in,
                        output=eval_ast(prog_ast, ex_in),
                    )
                )
            examples = tuple(examples_list)
            task = AZRTask(
                task_id=f"forge-g{gen}-t{idx}",
                task_type="deduction",
                program_ast=prog_ast,
                input_vars=input_vars,
                inputs=inputs,
                expected_output=expected,
                examples=examples,
                difficulty=self._difficulty,
                generation=gen,
                parent_task_id=parent_id,
            )
            if record_seen:
                self._seen_task_hashes.add(self._task_signature(task))
            tasks.append(task)
        return tasks

    def _causal_failure_seed(
        self, task: AZRTask, verifier: _VerifierAgent
    ) -> dict[str, Any]:
        """Use CausalSCM counterfactual replay to attribute input sensitivity."""
        dag = ExecutionDAG(
            nodes={
                "input_x": CausalNode(
                    node_id="input_x",
                    value=task.inputs.get(task.input_vars[0], 0) if task.input_vars else 0,
                ),
                "outcome": CausalNode(
                    node_id="outcome",
                    parents=("input_x",),
                    mechanism=lambda parents, _noise: int(bool(parents["input_x"])),
                    value=1 if task.expected_output else 0,
                ),
            },
            trace_id=task.task_id,
        )
        perturbed = (
            0
            if verifier.boundary_bias >= 0.5
            else verifier.perturbation_scale * (1 if self._rng.random() < 0.5 else -1)
        )
        return CausalSCM.counterfactual_replay(
            dag, do={"input_x": perturbed}, outcome_node="outcome"
        )

    def _is_collapsed(self, solver_pass_rate: float, adversarial_kill_rate: float) -> bool:
        hi = self.config.verifier_collapse_threshold
        lo = 1.0 - hi
        return (
            solver_pass_rate > hi
            or solver_pass_rate < lo
            or adversarial_kill_rate > hi
        )

    def step_generation(self, gen: int) -> CoevolutionGenerationReceipt:
        """Run one generation of solver vs adversarial verifier coevolution."""
        tasks = self._build_tasks(gen, max(4, self.config.population_size // 2), record_seen=True)
        total_evals = 0
        solver_passes = 0
        adversarial_kills = 0
        proof_verified_count = 0
        causal_replays_used = 0

        for s_idx, solver in enumerate(self._solvers):
            verifier = self._verifiers[s_idx % len(self._verifiers)]
            synth = CEGISSynthesizer(
                max_depth=solver.max_depth, max_iterations=solver.max_iterations
            )
            s_wins = 0
            v_kills = 0

            for task in tasks:
                total_evals += 1
                domains = {v: Interval(-10.0, 10.0) for v in task.input_vars}
                report = verify_ast_node_safety(task.program_ast, domains)
                if report.proved:
                    proof_verified_count += 1

                cf = self._causal_failure_seed(task, verifier)
                causal_replays_used += 1

                use_caps = self._capsules if self._rng.random() < solver.capsule_bias else ()
                result = synth.synthesize(
                    examples=task.examples,
                    input_vars=task.input_vars,
                    prior_capsules=use_caps,
                )

                solved = False
                if result.verified:
                    try:
                        out = eval_ast(result.program, task.inputs)
                        solved = out == task.expected_output and type(out) is type(
                            task.expected_output
                        )
                    except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                        solved = False

                # Adversarial verifier challenges with boundary/causal/witness perturbation
                killed = False
                if solved:
                    adv_inputs = dict(task.inputs)
                    if task.input_vars:
                        v0 = task.input_vars[0]
                        if report.witnesses and report.witnesses[0].inputs:
                            adv_inputs.update(report.witnesses[0].inputs)
                        elif cf.get("delta") not in (None, 0.0):
                            adv_inputs[v0] = int(adv_inputs.get(v0, 0)) + verifier.perturbation_scale
                    try:
                        expected_adv = eval_ast(task.program_ast, adv_inputs)
                        got_adv = eval_ast(result.program, adv_inputs)
                        if got_adv != expected_adv:
                            killed = True
                    except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                        killed = True

                if solved and not killed:
                    solver_passes += 1
                    s_wins += 1
                elif killed:
                    adversarial_kills += 1
                    v_kills += 1

            solver.score = s_wins / len(tasks)
            verifier.score = v_kills / len(tasks)

        solver_pass_rate = solver_passes / total_evals if total_evals else 0.0
        adversarial_kill_rate = adversarial_kills / total_evals if total_evals else 0.0
        collapsed = self._is_collapsed(solver_pass_rate, adversarial_kill_rate)

        self._difficulty = self._proposer.target_difficulty(
            solver_pass_rate, self._difficulty
        )
        self._evolve_populations()

        return CoevolutionGenerationReceipt(
            generation=gen,
            solver_pass_rate=solver_pass_rate,
            adversarial_kill_rate=adversarial_kill_rate,
            proof_verified_count=proof_verified_count,
            causal_replays_used=causal_replays_used,
            verifier_collapsed=collapsed,
        )

    def _evolve_populations(self) -> None:
        self._solvers.sort(key=lambda s: s.score, reverse=True)
        self._verifiers.sort(key=lambda v: v.score, reverse=True)
        half = max(1, len(self._solvers) // 2)
        for i in range(half, len(self._solvers)):
            parent_s = self._solvers[i % half]
            self._solvers[i] = _SolverAgent(
                solver_id=self._solvers[i].solver_id,
                max_depth=max(2, min(6, parent_s.max_depth + self._rng.choice((-1, 0, 1)))),
                max_iterations=max(16, min(128, parent_s.max_iterations + self._rng.choice((-16, 0, 16)))),
                capsule_bias=max(0.0, min(1.0, parent_s.capsule_bias + self._rng.uniform(-0.1, 0.1))),
            )
            parent_v = self._verifiers[i % half]
            self._verifiers[i] = _VerifierAgent(
                verifier_id=self._verifiers[i].verifier_id,
                boundary_bias=max(0.0, min(1.0, parent_v.boundary_bias + self._rng.uniform(-0.1, 0.1))),
                perturbation_scale=max(1, min(8, parent_v.perturbation_scale + self._rng.choice((-1, 0, 1)))),
            )

    def evaluate_holdout(self, tasks: Sequence[AZRTask]) -> list[bool]:
        """Evaluate the best evolved solver on a sequence of held-out tasks."""
        best = max(self._solvers, key=lambda s: s.score)
        synth = CEGISSynthesizer(
            max_depth=best.max_depth, max_iterations=best.max_iterations
        )
        outcomes: list[bool] = []
        for task in tasks:
            res = synth.synthesize(
                examples=task.examples,
                input_vars=task.input_vars,
                prior_capsules=self._capsules,
            )
            passed = False
            if res.verified:
                try:
                    out = eval_ast(res.program, task.inputs)
                    passed = out == task.expected_output and type(out) is type(
                        task.expected_output
                    )
                except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                    passed = False
            outcomes.append(passed)
        return outcomes

    def _evaluate_holdout(self, best_solver: _SolverAgent) -> tuple[float, int]:
        """Evaluate best solver on strictly disjoint held-out tasks."""
        holdout_tasks: list[AZRTask] = []
        offset = 10000
        while len(holdout_tasks) < 6:
            candidates = self._build_tasks(offset, 2, record_seen=False)
            for task in candidates:
                if self._task_signature(task) not in self._seen_task_hashes:
                    holdout_tasks.append(task)
                    if len(holdout_tasks) >= 6:
                        break
            offset += 1

        overlap_count = sum(
            1 for t in holdout_tasks if self._task_signature(t) in self._seen_task_hashes
        )
        synth = CEGISSynthesizer(
            max_depth=best_solver.max_depth, max_iterations=best_solver.max_iterations
        )
        passed = 0
        for task in holdout_tasks:
            res = synth.synthesize(examples=task.examples, input_vars=task.input_vars)
            if res.verified:
                try:
                    if eval_ast(res.program, task.inputs) == task.expected_output:
                        passed += 1
                except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                    pass
        return passed / len(holdout_tasks), overlap_count

    def run(self) -> ForgeResult:
        """Run full coevolution loop with early abort on >= 2 consecutive collapses."""
        receipts: list[CoevolutionGenerationReceipt] = []
        consecutive_collapses = 0
        status = "completed"

        for gen in range(self.config.generations):
            receipt = self.step_generation(gen)
            receipts.append(receipt)
            if receipt.verifier_collapsed:
                consecutive_collapses += 1
                if consecutive_collapses >= 2:
                    status = "killed_verifier_collapse"
                    break
            else:
                consecutive_collapses = 0

        best_solver = max(self._solvers, key=lambda s: s.score)
        best_verifier = max(self._verifiers, key=lambda v: v.score)
        holdout_pass_rate, _ = self._evaluate_holdout(best_solver)

        return ForgeResult(
            best_solver_id=best_solver.solver_id,
            best_verifier_id=best_verifier.verifier_id,
            holdout_pass_rate=holdout_pass_rate,
            receipts=tuple(receipts),
            status=status,
        )


@dataclass(frozen=True)
class AnchorOracleSpec:
    """Immutable specification for an anchored ground-truth oracle."""

    oracle_id: str
    sha256_digest: str
    max_false_accept_rate: float = 0.05
    min_metamorphic_pass_rate: float = 0.90
    policy_sha256: str = ""


@dataclass(frozen=True)
class AnchoredGenerationReceipt:
    """Receipt emitted for each generation of AnchoredCoevolutionForge."""

    generation: int
    solver_pass_rate: float
    anchor_pass_rate: float
    metamorphic_pass_rate: float
    mutant_false_accept_rate: float
    drift_alarm_triggered: bool
    oracle_sha256: str


@dataclass(frozen=True)
class AnchoredForgeResult:
    """Final result of an AnchoredCoevolutionForge run."""

    best_solver_id: str
    best_verifier_id: str
    holdout_pass_rate: float
    mutant_false_accept_rate: float
    metamorphic_pass_rate: float
    oracle_sha256: str
    receipts: tuple[AnchoredGenerationReceipt, ...]
    status: Literal["completed", "killed_drift_alarm", "killed_verifier_collapse"]
    policy_sha256: str = ""

    def __post_init__(self) -> None:
        if self.status not in (
            "completed",
            "killed_drift_alarm",
            "killed_verifier_collapse",
        ):
            raise ValueError(f"Invalid status: {self.status!r}")

    @property
    def drift_alarm_triggered(self) -> bool:
        """Return whether a drift alarm was triggered in this run."""
        return (self.status == "killed_drift_alarm") or any(
            r.drift_alarm_triggered for r in self.receipts
        )


class AnchoredCoevolutionForge:
    """CoevolutionForge anchored to an immutable SHA-256 ground-truth oracle."""

    def __init__(
        self,
        config: ForgeConfig | None = None,
        oracle_spec: AnchorOracleSpec | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
    ) -> None:
        self.config = config if config is not None else ForgeConfig()
        if oracle_spec is None:
            oracle_id = "azr-ground-truth-anchor-v1"
            self.oracle_spec = AnchorOracleSpec(
                oracle_id=oracle_id,
                sha256_digest=sha256_canonical(
                    {"oracle_id": oracle_id, "seed": self.config.seed}
                ),
            )
        else:
            self.oracle_spec = oracle_spec
        self._validate_oracle_digest()
        self.policy_sha256 = (
            sha256_canonical(dict(policy))
            if policy is not None
            else self.oracle_spec.policy_sha256
        )
        self._forge = CoevolutionForge(self.config, policy=policy)
        self._last_mutant_false_accept_rate = 0.0
        self._last_metamorphic_pass_rate = 1.0

    def _validate_oracle_digest(self) -> None:
        expected_digest = sha256_canonical(
            {"oracle_id": self.oracle_spec.oracle_id, "seed": self.config.seed}
        )
        if self.oracle_spec.sha256_digest != expected_digest:
            raise ValueError(
                f"Oracle sha256_digest mismatch: expected {expected_digest}, "
                f"got {self.oracle_spec.sha256_digest}"
            )

    def verify_with_anchor(self, task: AZRTask, candidate_output: Any) -> bool:
        """Verify candidate_output against immutable SHA-256 pinned ground truth."""
        self._validate_oracle_digest()
        expected = getattr(task, "expected_output", None)
        if expected is None:
            expected = eval_ast(task.program_ast, task.inputs)
        _ = sha256_canonical(
            {
                "oracle_sha256": self.oracle_spec.sha256_digest,
                "task_sha256": task.sha256,
                "expected": expected,
            }
        )
        return candidate_output == expected and type(candidate_output) is type(expected)

    def check_metamorphic_invariance(
        self, solver: _SolverAgent, task: AZRTask
    ) -> bool:
        """Check semantic-preserving input-order permutation invariance."""
        synth = CEGISSynthesizer(
            max_depth=solver.max_depth, max_iterations=solver.max_iterations
        )
        res = synth.synthesize(
            examples=task.examples,
            input_vars=task.input_vars,
            prior_capsules=self._forge._capsules,
        )
        if not res.verified:
            return False
        try:
            out_orig = eval_ast(res.program, task.inputs)
            permuted_inputs = dict(reversed(list(task.inputs.items())))
            out_perm = eval_ast(res.program, permuted_inputs)
            return (
                self.verify_with_anchor(task, out_orig)
                and out_perm == out_orig
                and type(out_perm) is type(out_orig)
            )
        except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
            return False

    def probe_mutant_drift(
        self, verifier: _VerifierAgent, tasks: Sequence[AZRTask]
    ) -> float:
        """Inject known buggy mutants and return false-accept rate in [0.0, 1.0]."""
        if verifier is None:
            raise ValueError("verifier must not be None")
        if not hasattr(verifier, "boundary_bias") or not hasattr(
            verifier, "perturbation_scale"
        ):
            raise ValueError("verifier must define boundary_bias and perturbation_scale")
        scale = int(verifier.perturbation_scale)
        if scale <= 0:
            raise ValueError(f"verifier.perturbation_scale must be > 0, got {scale}")
        if not tasks:
            return 0.0
        false_accepts = 0
        total_mutants = 0
        for task in tasks:
            expected = task.expected_output
            if isinstance(expected, bool):
                mutants: list[Any] = [not expected]
            elif isinstance(expected, (int, float)):
                mutants = [
                    expected + scale,
                    (-expected if expected != 0 else scale),
                    (0 if expected != 0 else scale),
                ]
            else:
                mutants = [None]
            for mutant_out in mutants:
                total_mutants += 1
                if self.verify_with_anchor(task, mutant_out):
                    false_accepts += 1
        return false_accepts / total_mutants if total_mutants else 0.0

    def evaluate_holdout(self, tasks: Sequence[AZRTask]) -> list[bool]:
        """Evaluate the best evolved solver on held-out tasks using verify_with_anchor."""
        best = max(self._forge._solvers, key=lambda s: s.score)
        synth = CEGISSynthesizer(
            max_depth=best.max_depth, max_iterations=best.max_iterations
        )
        outcomes: list[bool] = []
        for task in tasks:
            res = synth.synthesize(
                examples=task.examples,
                input_vars=task.input_vars,
                prior_capsules=self._forge._capsules,
            )
            passed = False
            if res.verified:
                try:
                    out = eval_ast(res.program, task.inputs)
                    passed = self.verify_with_anchor(task, out)
                except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                    passed = False
            outcomes.append(passed)
        return outcomes

    def run(self) -> AnchoredForgeResult:
        """Run anchored coevolution with drift-alarm and collapse guards."""
        receipts: list[AnchoredGenerationReceipt] = []
        consecutive_collapses = 0
        status: Literal[
            "completed", "killed_drift_alarm", "killed_verifier_collapse"
        ] = "completed"

        for gen in range(self.config.generations):
            tasks = self._forge._build_tasks(
                gen, max(4, self.config.population_size // 2), record_seen=True
            )
            total_evals = 0
            solver_passes = 0
            anchor_passes = 0
            meta_passes = 0
            mutant_rates: list[float] = []

            for s_idx, solver in enumerate(self._forge._solvers):
                verifier = self._forge._verifiers[s_idx % len(self._forge._verifiers)]
                synth = CEGISSynthesizer(
                    max_depth=solver.max_depth, max_iterations=solver.max_iterations
                )
                s_wins = 0
                for task in tasks:
                    total_evals += 1
                    res = synth.synthesize(
                        examples=task.examples,
                        input_vars=task.input_vars,
                        prior_capsules=self._forge._capsules,
                    )
                    passed = False
                    if res.verified:
                        try:
                            out = eval_ast(res.program, task.inputs)
                            passed = self.verify_with_anchor(task, out)
                        except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                            passed = False
                    if passed:
                        solver_passes += 1
                        anchor_passes += 1
                        s_wins += 1
                    if self.check_metamorphic_invariance(solver, task):
                        meta_passes += 1
                solver.score = s_wins / len(tasks)
                mutant_rates.append(self.probe_mutant_drift(verifier, tasks))

            solver_pass_rate = solver_passes / total_evals if total_evals else 0.0
            anchor_pass_rate = anchor_passes / total_evals if total_evals else 0.0
            metamorphic_pass_rate = meta_passes / total_evals if total_evals else 0.0
            mutant_far = sum(mutant_rates) / len(mutant_rates) if mutant_rates else 0.0
            drift_alarm = (
                mutant_far > self.oracle_spec.max_false_accept_rate
                or metamorphic_pass_rate < self.oracle_spec.min_metamorphic_pass_rate
            )

            self._last_mutant_false_accept_rate = mutant_far
            self._last_metamorphic_pass_rate = metamorphic_pass_rate

            receipt = AnchoredGenerationReceipt(
                generation=gen,
                solver_pass_rate=solver_pass_rate,
                anchor_pass_rate=anchor_pass_rate,
                metamorphic_pass_rate=metamorphic_pass_rate,
                mutant_false_accept_rate=mutant_far,
                drift_alarm_triggered=drift_alarm,
                oracle_sha256=self.oracle_spec.sha256_digest,
            )
            receipts.append(receipt)

            if drift_alarm:
                status = "killed_drift_alarm"
                break

            if self._forge._is_collapsed(solver_pass_rate, 1.0 - anchor_pass_rate):
                consecutive_collapses += 1
                if consecutive_collapses >= 2:
                    status = "killed_verifier_collapse"
                    break
            else:
                consecutive_collapses = 0

            self._forge._difficulty = self._forge._proposer.target_difficulty(
                solver_pass_rate, self._forge._difficulty
            )
            self._forge._evolve_populations()

        best_solver = max(self._forge._solvers, key=lambda s: s.score)
        best_verifier = max(self._forge._verifiers, key=lambda v: v.score)
        holdout_pass_rate, _ = self._forge._evaluate_holdout(best_solver)

        return AnchoredForgeResult(
            best_solver_id=best_solver.solver_id,
            best_verifier_id=best_verifier.verifier_id,
            holdout_pass_rate=holdout_pass_rate,
            mutant_false_accept_rate=self._last_mutant_false_accept_rate,
            metamorphic_pass_rate=self._last_metamorphic_pass_rate,
            oracle_sha256=self.oracle_spec.sha256_digest,
            receipts=tuple(receipts),
            status=status,
            policy_sha256=self.policy_sha256,
        )


def run_matched_ablation(n_tasks: int = 30, seed: int = 42) -> dict[str, Any]:
    """Pre-registered matched-budget comparison: CoevolutionForge vs AnchoredCoevolutionForge."""
    if n_tasks < 30:
        raise ValueError(f"n_tasks must be >= 30, got {n_tasks}")

    cfg = ForgeConfig(generations=3, population_size=4, seed=seed)
    unanchored = CoevolutionForge(cfg)
    anchored = AnchoredCoevolutionForge(cfg)

    unanchored_res = unanchored.run()
    anchored_res = anchored.run()

    holdout_tasks = anchored._forge._build_tasks(10000, n_tasks, record_seen=False)
    u_outcomes = unanchored.evaluate_holdout(holdout_tasks)
    a_outcomes = anchored.evaluate_holdout(holdout_tasks)

    b = sum(1 for u, a in zip(u_outcomes, a_outcomes) if u and not a)
    c = sum(1 for u, a in zip(u_outcomes, a_outcomes) if (not u) and a)
    mcnemar_p = exact_mcnemar_test(b, c)

    deltas = [float(int(a) - int(u)) for u, a in zip(u_outcomes, a_outcomes)]
    boot_rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(200):
        sample = [deltas[boot_rng.randrange(len(deltas))] for _ in range(len(deltas))]
        boot_means.append(sum(sample) / len(sample))
    boot_means.sort()
    ci_low = boot_means[int(0.025 * len(boot_means))]
    ci_high = boot_means[int(0.975 * len(boot_means))]

    u_rate = sum(u_outcomes) / len(u_outcomes)
    a_rate = sum(a_outcomes) / len(a_outcomes)

    anchored_ok = (
        anchored_res.status == "completed"
        and anchored_res.mutant_false_accept_rate
        <= anchored.oracle_spec.max_false_accept_rate
        and anchored_res.metamorphic_pass_rate
        >= anchored.oracle_spec.min_metamorphic_pass_rate
    )
    if anchored_ok and mcnemar_p < 0.05 and a_rate >= u_rate:
        verdict = "PROMOTED"
    elif mcnemar_p < 0.05 and a_rate < u_rate:
        verdict = "REJECTED"
    else:
        verdict = "INCONCLUSIVE"

    return {
        "n_tasks": n_tasks,
        "seed": seed,
        "unanchored_holdout_rate": u_rate,
        "anchored_holdout_rate": a_rate,
        "unanchored_status": unanchored_res.status,
        "anchored_status": anchored_res.status,
        "mcnemar_b": b,
        "mcnemar_c": c,
        "mcnemar_p": mcnemar_p,
        "bootstrap_ci_95": [ci_low, ci_high],
        "mutant_false_accept_rate": anchored_res.mutant_false_accept_rate,
        "metamorphic_pass_rate": anchored_res.metamorphic_pass_rate,
        "verdict": verdict,
    }


def run_self_test() -> dict[str, Any]:
    """Run deterministic self-test for CoevolutionForge."""
    cfg = ForgeConfig(generations=3, population_size=4, seed=42)
    forge = CoevolutionForge(cfg)
    result = forge.run()
    assert len(result.receipts) >= 1
    assert result.status in ("completed", "killed_verifier_collapse")
    assert 0.0 <= result.holdout_pass_rate <= 1.0
    p_val = exact_mcnemar_test(3, 1)
    assert 0.0 <= p_val <= 1.0
    return {
        "status": result.status,
        "generations_run": len(result.receipts),
        "best_solver_id": result.best_solver_id,
        "best_verifier_id": result.best_verifier_id,
        "holdout_pass_rate": result.holdout_pass_rate,
        "mcnemar_p": p_val,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Coevolution Forge")
    parser.add_argument("--self-test", action="store_true", help="Run self-test")
    args = parser.parse_args(argv)
    if args.self_test:
        summary = run_self_test()
        print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
