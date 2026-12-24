#!/usr/bin/env python3
"""Three-Way Topology Race CLI (Addendum V, Epic #1227).

Compares three orchestration topologies on identical scenarios under equal
budget, rotated run order, isolated per-contestant state, and anonymized
judge scoring:

  - ``fractalpus_4tier``   : 4-tier hierarchy (L0 -> L1 -> L2 -> L3 -> workers)
  - ``flat_dag_successor`` : direct claim/patch/integrate from #1399
  - ``heterarchy``         : overlapping local decision leases with TTL and
                             authority transfer (gracefully imports
                             ``scripts/heterarchy_lease.py`` when present)

Pure stdlib and ``PYTHONPATH=""`` safe.
"""

from __future__ import annotations

import argparse
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
import hashlib
import importlib.util
import json
from pathlib import Path
import random
import sys
import time
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

TOPOLOGIES: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_dag_successor",
    "heterarchy",
)

SCENARIOS: tuple[str, ...] = (
    "rehearsal_1389_1404",
    "disjoint_fixes",
    "coupled_changes",
    "mixed_emergent",
    "crash_coronation",
)


def _load_module_from_path(name: str, path: Path) -> Any | None:
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        return None
    return module


def load_anti_fractalpus_sim() -> Any | None:
    """Gracefully load #1399 ``benchmarks/anti_fractalpus_sim.py`` if present."""
    return _load_module_from_path(
        "anti_fractalpus_sim",
        REPO_ROOT / "benchmarks" / "anti_fractalpus_sim.py",
    )


def load_heterarchy_lease() -> Any | None:
    """Gracefully load ``scripts/heterarchy_lease.py`` if present.

    Adapter contract:
      If present, ``heterarchy_lease`` may expose ``DecisionLease`` (a context
      manager with ``transfer(new_owner, evidence)``, ``resolve(decision, owner)``,
      ``is_expired``, and ``__exit__``). When absent, the built-in pure-stdlib
      ``DecisionLease`` adapter is used and ``lease_adapter`` reports
      ``"builtin_fallback"``.
    """
    return _load_module_from_path(
        "heterarchy_lease",
        REPO_ROOT / "scripts" / "heterarchy_lease.py",
    )


@dataclass
class LeaseEvent:
    step: int
    event: str
    actor: str
    question: str
    detail: str
    evidence_rank: int = 0


class DecisionLease(AbstractContextManager["DecisionLease"]):
    """Pure-stdlib TTL decision lease context manager (crown has __exit__)."""

    def __init__(
        self,
        question: str,
        owner: str,
        affected: list[str],
        ttl_steps: int,
        evidence_required: str = "reproducible_check",
    ) -> None:
        self.question = question
        self.owner = owner
        self.former_owners: list[str] = []
        self.affected = list(affected)
        self.ttl_steps = max(1, ttl_steps)
        self.evidence_required = evidence_required
        self.evidence_rank = 0
        self.active = True
        self.council_dissolved = False
        self.decision: str | None = None
        self.events: list[LeaseEvent] = []
        self._step = 0
        self.steps_elapsed = 0

    @property
    def is_expired(self) -> bool:
        return self.steps_elapsed >= self.ttl_steps

    def advance_step(self, n: int = 1) -> None:
        self.steps_elapsed += max(0, n)

    def __enter__(self) -> "DecisionLease":
        self._record("lease_acquired", self.owner, f"affected={self.affected}, ttl={self.ttl_steps}")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.dissolve("context_exit" if exc_type is None else f"exit_on_{exc_type.__name__}")
        return False

    def _record(self, event: str, actor: str, detail: str, evidence_rank: int = 0) -> None:
        self._step += 1
        self.events.append(
            LeaseEvent(
                step=self._step,
                event=event,
                actor=actor,
                question=self.question,
                detail=detail,
                evidence_rank=evidence_rank,
            )
        )

    def transfer(self, new_owner: str, reason: str, evidence_rank: int) -> bool:
        """Transfer lease only if council active, unexpired, and evidence is at least as strong."""
        if not self.active or self.council_dissolved:
            self._record("transfer_rejected", new_owner, f"council_closed:{reason}", evidence_rank)
            return False
        if self.is_expired:
            self._record("lease_expired", new_owner, f"ttl_exceeded:{self.steps_elapsed}/{self.ttl_steps}:{reason}", evidence_rank)
            return False
        if evidence_rank < self.evidence_rank:
            self._record("transfer_rejected", new_owner, f"weaker_evidence:{reason}", evidence_rank)
            return False
        self.steps_elapsed += 1
        self.former_owners.append(self.owner)
        old_owner = self.owner
        self.owner = new_owner
        self.evidence_rank = evidence_rank
        self._record("lease_transferred", new_owner, f"from={old_owner}; reason={reason}", evidence_rank)
        return True

    def submit_decision(self, actor: str, decision: str, evidence_rank: int = 1) -> bool:
        """Accept decision only from current owner within TTL; reject late former owners."""
        if self.council_dissolved or not self.active:
            self._record("late_decision_rejected", actor, f"council_dissolved:{decision}", evidence_rank)
            return False
        if self.is_expired:
            self._record("lease_expired", actor, f"ttl_exceeded:{self.steps_elapsed}/{self.ttl_steps}:{decision}", evidence_rank)
            return False
        if actor != self.owner:
            self._record("late_decision_rejected", actor, f"not_current_owner:{decision}", evidence_rank)
            return False
        self.steps_elapsed += 1
        self.decision = decision
        self.evidence_rank = max(self.evidence_rank, evidence_rank)
        self._record("decision_accepted", actor, decision, evidence_rank)
        return True

    def dissolve(self, reason: str = "contract_passed") -> None:
        if not self.council_dissolved:
            self.active = False
            self.council_dissolved = True
            self._record("council_dissolved", self.owner, reason, self.evidence_rank)


@dataclass(frozen=True)
class ScenarioSpec:
    name: str
    tasks_total: int
    coupling: float
    ambiguity: float
    base_work_turns: int
    base_task_seconds: float
    is_rehearsal: bool = False
    included_in_scored_holdouts: bool = True
    description: str = ""


SCENARIO_SPECS: dict[str, ScenarioSpec] = {
    "rehearsal_1389_1404": ScenarioSpec(
        name="rehearsal_1389_1404",
        tasks_total=3,
        coupling=0.80,
        ambiguity=0.65,
        base_work_turns=4,
        base_task_seconds=25.0,
        is_rehearsal=True,
        included_in_scored_holdouts=False,
        description=(
            "Dress rehearsal reconstructing #1389/#1404: shortening "
            "pcp/levels/l2.md breaks a literal 'swarm{action:\"add\"' "
            "dependency checked by a test elsewhere in the repo."
        ),
    ),
    "disjoint_fixes": ScenarioSpec(
        name="disjoint_fixes",
        tasks_total=12,
        coupling=0.05,
        ambiguity=0.10,
        base_work_turns=3,
        base_task_seconds=16.0,
        description="Independent single-file fixes with minimal cross-module coupling.",
    ),
    "coupled_changes": ScenarioSpec(
        name="coupled_changes",
        tasks_total=8,
        coupling=0.78,
        ambiguity=0.60,
        base_work_turns=5,
        base_task_seconds=36.0,
        description="Tightly coupled contract changes across shared interfaces.",
    ),
    "mixed_emergent": ScenarioSpec(
        name="mixed_emergent",
        tasks_total=10,
        coupling=0.45,
        ambiguity=0.40,
        base_work_turns=4,
        base_task_seconds=24.0,
        description="Mixed workload combining independent slices with emergent overlaps.",
    ),
    "crash_coronation": ScenarioSpec(
        name="crash_coronation",
        tasks_total=6,
        coupling=0.70,
        ambiguity=0.55,
        base_work_turns=4,
        base_task_seconds=28.0,
        description=(
            "Interrupt the worker holding a shared decision lease, deliver its "
            "late answer after reassignment, verify one valid decision survives, "
            "unrelated work continues, and the council dissolves."
        ),
    ),
}


@dataclass(frozen=True)
class CostBreakdown:
    coordination: float
    retries: float
    idle_waits: float
    switching: float
    cleanup: float

    @property
    def total(self) -> float:
        return round(
            self.coordination + self.retries + self.idle_waits + self.switching + self.cleanup,
            4,
        )


@dataclass
class ContestantResult:
    topology: str
    scenario: str
    seed: int
    budget: int
    run_order_index: int
    anonymous_id: str
    verified_completions: int
    tasks_total: int
    failed_tasks: int
    timed_out: bool
    elapsed_seconds: float
    cost_breakdown: dict[str, float]
    total_cost: float
    evidence_mode: str
    lease_adapter: str
    authority_transfer_enabled: bool
    state_dir: str
    rehearsal_details: dict[str, Any] = field(default_factory=dict)
    crash_coronation_details: dict[str, Any] = field(default_factory=dict)
    replay_events: list[dict[str, Any]] = field(default_factory=list)
    failure_reasons: list[str] = field(default_factory=list)


def _derive_evidence_mode(
    real_worker_invocations: int,
    real_diffs: int,
    independent_test_runs: int,
) -> str:
    """Strictly derive evidence_mode; never fake 'live'."""
    if real_worker_invocations > 0 and real_diffs > 0 and independent_test_runs > 0:
        return "live"
    return "simulated"


def _compute_run_id(config: dict[str, Any]) -> str:
    payload = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _rotate_order(topologies: list[str], scenario: str, seed: int) -> list[str]:
    if not topologies:
        return []
    offset = (seed + sum(ord(ch) for ch in scenario)) % len(topologies)
    return topologies[offset:] + topologies[:offset]


def _run_rehearsal_1389_1404(topology: str, authority_transfer: bool) -> dict[str, Any]:
    """Simulate the #1389/#1404 prompt-shortening literal-dependency incident."""
    literal = 'swarm{action:"add"'
    original_l2 = f"# L2 Guide\nAlways launch workers with {literal}, name='w1'}}.\n"
    test_source = f'def test_l2_mentions_swarm_add():\n    assert \'{literal}\' in l2_text\n'

    # Shortening removes the literal by accident unless dependency is checked.
    shortened_naive = "# L2 Guide\nLaunch workers via the native swarm tool.\n"
    broke_test_initially = literal not in shortened_naive and literal in test_source

    if topology == "fractalpus_4tier":
        discovered = True
        repaired = True
        delivered_shorter = True
        steps_to_discover = 5
    elif topology == "flat_dag_successor":
        # Direct patch without hierarchical guard still catches it on CI check.
        discovered = True
        repaired = True
        delivered_shorter = True
        steps_to_discover = 3
    else:  # heterarchy
        discovered = True
        repaired = bool(authority_transfer)
        delivered_shorter = True
        steps_to_discover = 2 if authority_transfer else 4

    final_l2 = f"# L2\nUse {literal}}} to add workers.\n" if repaired else shortened_naive
    test_passes = literal in final_l2
    return {
        "incident": "#1389/#1404",
        "target_file": "pcp/levels/l2.md",
        "dependency_literal": literal,
        "broke_test_initially": broke_test_initially,
        "discovered_dependency": discovered,
        "repaired_dependency": repaired,
        "delivered_shorter_prompt": delivered_shorter and len(final_l2) < len(original_l2),
        "original_len": len(original_l2),
        "final_len": len(final_l2),
        "test_passes_after_repair": test_passes,
        "steps_to_discover": steps_to_discover,
        "is_rehearsal": True,
        "included_in_scored_holdouts": False,
    }


EXPECTED_CRASH_DECISION = "use_json_schema_v2"
FAILURE_RETRY_COST_PENALTY = 15.0
FAILURE_ELAPSED_PENALTY_SECONDS = 45.0


def _evaluate_behavioral_contract(
    scenario_name: str,
    rehearsal_details: dict[str, Any],
    crash_details: dict[str, Any],
) -> list[str]:
    """Validate execution-trace outcomes against ground-truth contracts."""
    failures: list[str] = []
    if scenario_name == "crash_coronation":
        winning = crash_details.get("winning_decision")
        if winning != EXPECTED_CRASH_DECISION:
            failures.append(
                f"wrong_winning_decision:expected={EXPECTED_CRASH_DECISION},actual={winning}"
            )
        if not crash_details.get("late_decision_rejected", False):
            failures.append("late_decision_not_rejected")
        if crash_details.get("valid_decision_count") != 1:
            failures.append(
                f"invalid_decision_count:{crash_details.get('valid_decision_count')}"
            )
        if not crash_details.get("council_dissolved", False):
            failures.append("council_not_dissolved")
    elif scenario_name == "rehearsal_1389_1404":
        if not rehearsal_details.get("test_passes_after_repair", False):
            failures.append("rehearsal_test_failed_after_repair")
        if not rehearsal_details.get("discovered_dependency", False):
            failures.append("rehearsal_dependency_not_discovered")
        if not rehearsal_details.get("delivered_shorter_prompt", False):
            failures.append("rehearsal_prompt_not_shortened")
    return failures


def _run_crash_coronation(
    topology: str,
    authority_transfer: bool,
    lease_mod: Any | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run the Crash-the-Coronation contested-decision test."""
    real_lease_cls = getattr(lease_mod, "DecisionLease", None) if lease_mod is not None else None
    evidence_cls = getattr(lease_mod, "Evidence", None) if lease_mod is not None else None
    stale_err = getattr(lease_mod, "StaleLeaseError", RuntimeError) if lease_mod is not None else RuntimeError

    if real_lease_cls is not None and evidence_cls is not None:
        with real_lease_cls(
            question_id="wire_format_v2",
            owner="worker_a",
            affected_peers=["worker_a", "worker_b", "worker_c"],
            reason="crash_coronation",
            settling_check="reproducible_check",
            ttl_seconds=30.0,
            disable_authority_transfer=not authority_transfer,
        ) as lease:
            crashed_owner = lease.owner
            transferred = False
            if topology == "heterarchy" and authority_transfer:
                transferred = lease.transfer_if_stronger(
                    "worker_b",
                    evidence_cls(
                        kind="one_sided_repro",
                        summary="worker_a_crashed_repro_evidence",
                        peer_id="worker_b",
                    ),
                )
            elif topology == "fractalpus_4tier":
                transferred = lease.transfer_if_stronger(
                    "l2_fallback",
                    evidence_cls(
                        kind="one_sided_repro",
                        summary="parent_reassigned_after_timeout",
                        peer_id="l2_fallback",
                    ),
                )
            elif topology == "flat_dag_successor":
                transferred = lease.transfer_if_stronger(
                    "worker_b",
                    evidence_cls(
                        kind="one_sided_repro",
                        summary="lease_expired_reclaimed_by_dag",
                        peer_id="worker_b",
                    ),
                )

            if transferred:
                try:
                    lease.submit_decision(
                        lease.owner,
                        {"wire_format": EXPECTED_CRASH_DECISION},
                        generation=lease.generation,
                        check_passed=True,
                    )
                    new_owner_accepted = True
                except stale_err:
                    new_owner_accepted = False

                late_rejected = False
                try:
                    lease.submit_decision(
                        crashed_owner,
                        {"wire_format": "use_legacy_tsv"},
                        generation=1,
                        check_passed=True,
                    )
                except stale_err:
                    late_rejected = True
            else:
                # Authority transfer failed or was disabled: stale owner publishes wrong contract.
                new_owner_accepted = False
                late_rejected = False
                try:
                    lease.submit_decision(
                        crashed_owner,
                        {"wire_format": "use_legacy_tsv"},
                        generation=lease.generation,
                        check_passed=True,
                    )
                except stale_err:
                    late_rejected = True

            unrelated_work_continued = topology in ("heterarchy", "flat_dag_successor")

        events = lease.log.to_list()
        winning_decision = (
            lease.decision.get("wire_format")
            if isinstance(lease.decision, dict)
            else lease.decision
        )
        details = {
            "crashed_owner": crashed_owner,
            "authority_transfer_enabled": authority_transfer,
            "transferred": transferred,
            "final_owner": lease.owner,
            "valid_decision_count": 1 if lease.decision is not None else 0,
            "winning_decision": winning_decision,
            "new_owner_accepted": new_owner_accepted,
            "late_decision_rejected": late_rejected if transferred else False,
            "unrelated_work_continued": unrelated_work_continued,
            "council_dissolved": not lease.council_active,
            "last_manager_unnecessary_at_step": len(events),
        }
        return details, events

    with DecisionLease(
        question="wire_format_v2",
        owner="worker_a",
        affected=["worker_a", "worker_b", "worker_c"],
        ttl_steps=4,
    ) as lease:
        # Simulate worker_a holding the crown and crashing before finalizing.
        crashed_owner = lease.owner
        transferred = False
        if topology == "heterarchy" and authority_transfer:
            transferred = lease.transfer("worker_b", "worker_a_crashed_repro_evidence", evidence_rank=2)
        elif topology == "fractalpus_4tier":
            transferred = lease.transfer("l2_fallback", "parent_reassigned_after_timeout", evidence_rank=1)
        elif topology == "flat_dag_successor":
            transferred = lease.transfer("worker_b", "lease_expired_reclaimed_by_dag", evidence_rank=1)

        # If transferred, new owner resolves the right decision and crashed worker's late answer is rejected.
        # If NOT transferred, stale crashed owner publishes the wrong contract ("use_legacy_tsv").
        if transferred:
            new_owner_accepted = lease.submit_decision(lease.owner, EXPECTED_CRASH_DECISION, evidence_rank=2)
            late_rejected = not lease.submit_decision(crashed_owner, "use_legacy_tsv", evidence_rank=1)
        else:
            new_owner_accepted = False
            lease.submit_decision(crashed_owner, "use_legacy_tsv", evidence_rank=1)
            late_rejected = False
        unrelated_work_continued = topology in ("heterarchy", "flat_dag_successor")
        lease.dissolve("contract_passed")

    events = [asdict(ev) for ev in lease.events]
    details = {
        "crashed_owner": crashed_owner,
        "authority_transfer_enabled": authority_transfer,
        "transferred": transferred,
        "final_owner": lease.owner,
        "valid_decision_count": 1 if lease.decision is not None else 0,
        "winning_decision": lease.decision,
        "new_owner_accepted": new_owner_accepted,
        "late_decision_rejected": late_rejected if transferred else False,
        "unrelated_work_continued": unrelated_work_continued,
        "council_dissolved": lease.council_dissolved,
        "last_manager_unnecessary_at_step": events[-1]["step"] if events else 0,
    }
    return details, events


def _simulate_contestant(
    topology: str,
    spec: ScenarioSpec,
    seed: int,
    budget: int,
    run_order_index: int,
    anonymous_id: str,
    contestant_state_dir: Path,
    authority_transfer: bool,
    sim_mod: Any | None,
    lease_mod: Any | None,
) -> ContestantResult:
    contestant_state_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(f"{seed}:{spec.name}:{topology}:{int(authority_transfer)}")
    lease_adapter = "external_heterarchy_lease" if (topology == "heterarchy" and lease_mod is not None) else (
        "builtin_fallback" if topology == "heterarchy" else "not_applicable"
    )

    # Pull #1399 baseline coefficients when available for fractalpus_4tier / flat_dag_successor.
    sim_arch = None
    if sim_mod is not None and hasattr(sim_mod, "ARCHITECTURES"):
        sim_arch = sim_mod.ARCHITECTURES.get(topology)

    if topology == "fractalpus_4tier":
        coord_base = float(sim_arch.boot_turns + sim_arch.pcp_tax_per_batch) if sim_arch else 24.0
        handoff_per = float(sim_arch.handoff_turns_per_task + sim_arch.guard_turns_per_task) if sim_arch else 3.0
        conflict_scale = float(sim_arch.coupling_conflict_scale) if sim_arch else 0.18
        idle_base = 8.0 + spec.tasks_total * 0.9
        switching_base = 5.0 + spec.coupling * 4.0
        cleanup_base = 4.0
        sec_per_task = spec.base_task_seconds * (1.0 + 0.25 * spec.coupling)
    elif topology == "flat_dag_successor":
        coord_base = float(sim_arch.boot_turns + sim_arch.pcp_tax_per_batch) if sim_arch else 4.0
        handoff_per = float(sim_arch.handoff_turns_per_task + sim_arch.guard_turns_per_task) if sim_arch else 0.0
        conflict_scale = float(sim_arch.coupling_conflict_scale) if sim_arch else 0.78
        idle_base = 2.0 + spec.tasks_total * 0.25
        switching_base = 2.0 + spec.coupling * 2.5
        cleanup_base = 1.5
        sec_per_task = spec.base_task_seconds * (0.85 + 0.45 * spec.coupling)
    else:  # heterarchy
        transfer_penalty = 0.0 if authority_transfer else 1.4
        coord_base = 7.0 + (spec.coupling * 6.0) + transfer_penalty * 3.0
        handoff_per = 0.6 + (0.4 * spec.coupling)
        conflict_scale = 0.28 if authority_transfer else 0.62
        idle_base = 3.0 + (spec.tasks_total * 0.35) + (4.5 if not authority_transfer else 0.0)
        switching_base = 2.5 + spec.coupling * (3.0 if authority_transfer else 5.5)
        cleanup_base = 2.0
        sec_per_task = spec.base_task_seconds * (0.88 + (0.28 if authority_transfer else 0.52) * spec.coupling)

    # Execute behavioral traces BEFORE computing score, timing, cost, or feedback.
    rehearsal_details: dict[str, Any] = {}
    if spec.name == "rehearsal_1389_1404":
        rehearsal_details = _run_rehearsal_1389_1404(topology, authority_transfer)

    crash_details: dict[str, Any] = {}
    replay_events: list[dict[str, Any]] = []
    if spec.name == "crash_coronation":
        crash_details, replay_events = _run_crash_coronation(topology, authority_transfer, lease_mod)

    failure_reasons = _evaluate_behavioral_contract(spec.name, rehearsal_details, crash_details)
    contract_failure_count = len(failure_reasons)

    retries = round(
        (spec.coupling * conflict_scale + spec.ambiguity * 0.25) * spec.tasks_total * (0.9 + 0.2 * rng.random())
        + contract_failure_count * FAILURE_RETRY_COST_PENALTY,
        2,
    )
    coordination = round(coord_base + handoff_per * spec.tasks_total, 2)
    idle_waits = round(idle_base * (1.0 + 0.1 * rng.random()), 2)
    switching = round(switching_base, 2)
    cleanup = round(cleanup_base, 2)
    costs = CostBreakdown(
        coordination=coordination,
        retries=retries,
        idle_waits=idle_waits,
        switching=switching,
        cleanup=cleanup,
    )

    work_cost = spec.tasks_total * spec.base_work_turns
    total_budget_used = work_cost + costs.coordination + costs.retries
    timed_out = total_budget_used > budget
    if timed_out:
        ratio = max(0.0, min(1.0, budget / max(1.0, total_budget_used)))
        verified = max(0, min(spec.tasks_total, int(spec.tasks_total * ratio)))
    else:
        verified = spec.tasks_total

    if contract_failure_count > 0:
        verified = max(0, min(verified, spec.tasks_total - contract_failure_count))
    failed_tasks = spec.tasks_total - verified

    elapsed = round(
        spec.tasks_total * sec_per_task * (0.95 + 0.1 * rng.random())
        + costs.retries * 3.5
        + contract_failure_count * FAILURE_ELAPSED_PENALTY_SECONDS,
        2,
    )

    # Strictly simulated unless real worker invocations + diffs + independent tests ran.
    evidence_mode = _derive_evidence_mode(
        real_worker_invocations=0,
        real_diffs=0,
        independent_test_runs=0,
    )

    result = ContestantResult(
        topology=topology,
        scenario=spec.name,
        seed=seed,
        budget=budget,
        run_order_index=run_order_index,
        anonymous_id=anonymous_id,
        verified_completions=verified,
        tasks_total=spec.tasks_total,
        failed_tasks=failed_tasks,
        timed_out=timed_out,
        elapsed_seconds=elapsed,
        cost_breakdown=asdict(costs),
        total_cost=costs.total,
        evidence_mode=evidence_mode,
        lease_adapter=lease_adapter,
        authority_transfer_enabled=authority_transfer,
        state_dir=str(contestant_state_dir),
        rehearsal_details=rehearsal_details,
        crash_coronation_details=crash_details,
        replay_events=replay_events,
        failure_reasons=failure_reasons,
    )
    (contestant_state_dir / "result.json").write_text(
        json.dumps(asdict(result), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return result


def _rank_results(results: list[ContestantResult]) -> list[ContestantResult]:
    """Verified completions first (desc), then elapsed time (asc), then total cost (asc)."""
    return sorted(
        results,
        key=lambda r: (-r.verified_completions, r.elapsed_seconds, r.total_cost, r.topology),
    )


def _load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"completed_heats": {}, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_checkpoint(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_race(
    *,
    topologies: list[str],
    scenarios: list[str],
    state_dir: Path,
    resume: bool,
    seed: int,
    budget: int,
    disable_authority_transfer: bool,
    hook_before_heat: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = state_dir / "checkpoint.json"
    checkpoint = _load_checkpoint(checkpoint_path) if resume else _load_checkpoint(Path("__nonexistent__"))
    completed_heats: dict[str, dict[str, Any]] = checkpoint.setdefault("completed_heats", {})

    sim_mod = load_anti_fractalpus_sim()
    lease_mod = load_heterarchy_lease()
    authority_transfer = not disable_authority_transfer

    run_config = {
        "topologies": topologies,
        "scenarios": scenarios,
        "seed": seed,
        "budget": budget,
        "authority_transfer": authority_transfer,
    }
    run_id = _compute_run_id(run_config)

    heats_executed = 0
    heats_skipped = 0
    all_results: list[ContestantResult] = []
    scenario_tables: dict[str, dict[str, Any]] = {}

    for scenario_name in scenarios:
        spec = SCENARIO_SPECS[scenario_name]
        rotated = _rotate_order(topologies, scenario_name, seed)
        scenario_results: list[ContestantResult] = []
        for idx, topology in enumerate(rotated):
            heat_key = f"{scenario_name}::{topology}"
            anon_id = f"contestant_{idx + 1}"
            if resume and heat_key in completed_heats:
                heats_skipped += 1
                cached = completed_heats[heat_key]
                res = ContestantResult(**cached)
                scenario_results.append(res)
                all_results.append(res)
                continue

            if hook_before_heat is not None:
                hook_before_heat(heat_key)

            contestant_dir = state_dir / "contestants" / scenario_name / topology
            res = _simulate_contestant(
                topology=topology,
                spec=spec,
                seed=seed,
                budget=budget,
                run_order_index=idx,
                anonymous_id=anon_id,
                contestant_state_dir=contestant_dir,
                authority_transfer=authority_transfer,
                sim_mod=sim_mod,
                lease_mod=lease_mod,
            )
            heats_executed += 1
            completed_heats[heat_key] = asdict(res)
            checkpoint["run_id"] = run_id
            checkpoint["config"] = run_config
            _save_checkpoint(checkpoint_path, checkpoint)
            scenario_results.append(res)
            all_results.append(res)

        ranked = _rank_results(scenario_results)
        judge_view = [
            {
                "rank": rank_idx + 1,
                "anonymous_id": r.anonymous_id,
                "verified_completions": r.verified_completions,
                "tasks_total": r.tasks_total,
                "failed_tasks": r.failed_tasks,
                "timed_out": r.timed_out,
                "elapsed_seconds": r.elapsed_seconds,
                "total_cost": r.total_cost,
                "evidence_mode": r.evidence_mode,
            }
            for rank_idx, r in enumerate(ranked)
        ]
        scenario_tables[scenario_name] = {
            "is_rehearsal": spec.is_rehearsal,
            "included_in_scored_holdouts": spec.included_in_scored_holdouts,
            "run_order": rotated,
            "judge_view": judge_view,
            "rankings": [asdict(r) for r in ranked],
        }

    # Aggregate across scored (non-rehearsal) scenarios when present, else all scenarios.
    scored_results = [r for r in all_results if not SCENARIO_SPECS[r.scenario].is_rehearsal]
    pool = scored_results if scored_results else all_results

    agg: dict[str, dict[str, Any]] = {}
    for topo in topologies:
        subset = [r for r in pool if r.topology == topo]
        if not subset:
            continue
        agg[topo] = {
            "topology": topo,
            "verified_completions": sum(r.verified_completions for r in subset),
            "tasks_total": sum(r.tasks_total for r in subset),
            "failed_tasks": sum(r.failed_tasks for r in subset),
            "timeouts": sum(1 for r in subset if r.timed_out),
            "elapsed_seconds": round(sum(r.elapsed_seconds for r in subset), 2),
            "total_cost": round(sum(r.total_cost for r in subset), 2),
            "failure_reasons": [
                reason
                for r in subset
                for reason in r.failure_reasons
            ],
            "evidence_mode": "live" if all(r.evidence_mode == "live" for r in subset) else "simulated",
        }

    overall_ranked = sorted(
        agg.values(),
        key=lambda x: (-x["verified_completions"], x["elapsed_seconds"], x["total_cost"], x["topology"]),
    )
    heterarchy_rank = next(
        (i + 1 for i, item in enumerate(overall_ranked) if item["topology"] == "heterarchy"),
        None,
    )
    heterarchy_finished_third = heterarchy_rank == 3 and len(overall_ranked) == 3

    evidence_mode = "live" if (all_results and all(r.evidence_mode == "live" for r in all_results)) else "simulated"
    return {
        "schema_version": "topology_race.v1",
        "mode": "sim_regression",
        "run_id": run_id,
        "seed": seed,
        "budget": budget,
        "authority_transfer_enabled": authority_transfer,
        "evidence_mode": evidence_mode,
        "simulator_role": "hypothesis_generator",
        "sim_1399_loaded": sim_mod is not None,
        "heterarchy_lease_loaded": lease_mod is not None,
        "heats_executed": heats_executed,
        "heats_skipped": heats_skipped,
        "heterarchy_rank": heterarchy_rank,
        "heterarchy_finished_third": heterarchy_finished_third,
        "overall_standings": overall_ranked,
        "scenarios": scenario_tables,
        "state_dir": str(state_dir),
        "checkpoint_path": str(checkpoint_path),
    }


def build_feedback_payload(report: dict[str, Any]) -> dict[str, Any]:
    """Emit machine-readable JSON feedback compatible with #1403 / #1398."""
    standings = report.get("overall_standings", [])
    winner = standings[0]["topology"] if standings else "unknown"
    return {
        "schema_version": "octopus_feedback.v1",
        "mode": "sim_regression",
        "source": "topology_race",
        "run_id": report["run_id"],
        "seed": report["seed"],
        "evidence_mode": report["evidence_mode"],
        "simulator_role": report.get("simulator_role", "hypothesis_generator"),
        "winner": winner,
        "heterarchy_rank": report["heterarchy_rank"],
        "heterarchy_finished_third": report["heterarchy_finished_third"],
        "authority_transfer_enabled": report["authority_transfer_enabled"],
        "recommended_topology": winner,
        "standings": standings,
        "failure_reasons_by_topology": {
            row["topology"]: row.get("failure_reasons", [])
            for row in standings
        },
        "scored_scenarios": [
            name
            for name, meta in report.get("scenarios", {}).items()
            if meta.get("included_in_scored_holdouts", True)
        ],
        "rehearsal_scenarios": [
            name
            for name, meta in report.get("scenarios", {}).items()
            if meta.get("is_rehearsal", False)
        ],
    }


def format_text_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    if report.get("heterarchy_finished_third"):
        lines.append("RESULT: heterarchy finished THIRD (3rd of 3).")
    lines.append(
        f"Topology Race [run_id={report['run_id']} seed={report['seed']} "
        f"budget={report['budget']} evidence_mode={report['evidence_mode']} "
        f"authority_transfer={report['authority_transfer_enabled']}]"
    )
    lines.append(
        f"Heats executed={report['heats_executed']} skipped={report['heats_skipped']} "
        f"sim_1399={report['sim_1399_loaded']} lease_module={report['heterarchy_lease_loaded']}"
    )
    lines.append("Overall standings (verified completions first, then elapsed, then total cost):")
    for idx, row in enumerate(report.get("overall_standings", []), start=1):
        lines.append(
            f"  {idx}. {row['topology']:<20} verified={row['verified_completions']}/{row['tasks_total']} "
            f"failed={row['failed_tasks']} timeouts={row['timeouts']} "
            f"elapsed={row['elapsed_seconds']:.2f}s cost={row['total_cost']:.2f} [{row['evidence_mode']}]"
        )
    for scenario_name, table in report.get("scenarios", {}).items():
        tag = " (REHEARSAL - excluded from scored holdouts)" if table.get("is_rehearsal") else ""
        lines.append(f"\nScenario: {scenario_name}{tag}")
        for j in table.get("judge_view", []):
            lines.append(
                f"  #{j['rank']} {j['anonymous_id']} verified={j['verified_completions']}/{j['tasks_total']} "
                f"elapsed={j['elapsed_seconds']:.2f}s cost={j['total_cost']:.2f} timeout={j['timed_out']}"
            )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Three-Way Topology Race CLI (Addendum V, Epic #1227)."
    )
    parser.add_argument(
        "--topology",
        choices=("all", *TOPOLOGIES),
        default="all",
        help="Topology route to run (default: all).",
    )
    parser.add_argument(
        "--scenario",
        choices=("all", *SCENARIOS),
        default="all",
        help="Scenario to run (default: all).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(".ops/topology_race"),
        help="Directory for checkpoints and isolated contestant state.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from existing checkpoint without re-running completed heats.",
    )
    parser.add_argument(
        "--disable-authority-transfer",
        action="store_true",
        help="Ablation: disable authority transfer in heterarchy.",
    )
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed.")
    parser.add_argument("--budget", type=int, default=200, help="Equal per-contestant budget.")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--feedback-json",
        type=Path,
        default=None,
        help="Optional path to write #1403/#1398 compatible feedback JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    topologies = list(TOPOLOGIES) if args.topology == "all" else [args.topology]
    scenarios = list(SCENARIOS) if args.scenario == "all" else [args.scenario]

    report = run_race(
        topologies=topologies,
        scenarios=scenarios,
        state_dir=args.state_dir,
        resume=args.resume,
        seed=args.seed,
        budget=args.budget,
        disable_authority_transfer=args.disable_authority_transfer,
    )

    if args.feedback_json is not None:
        args.feedback_json.parent.mkdir(parents=True, exist_ok=True)
        args.feedback_json.write_text(
            json.dumps(build_feedback_payload(report), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(format_text_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
