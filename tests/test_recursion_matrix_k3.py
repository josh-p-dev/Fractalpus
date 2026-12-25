"""Tests for Epic K-3: Non-Ceiling Domains, Isolated Evaluator, 3D MAP-Elites, Calibration & Blind Eval."""
from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "benchmarks" / "recursion_matrix.py"
_HELPER_PATH = REPO_ROOT / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)


def _load_harness() -> Any:
    assert HARNESS_PATH.is_file(), f"Missing harness script: {HARNESS_PATH}"
    return _HELPER_MOD.load_sibling_module("recursion_matrix", base_dir=HARNESS_PATH.parent)


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _make_entry_3d(
    rm: Any,
    entry_id: str,
    *,
    parent_id: str | None = None,
    generation: int = 0,
    ancestry_depth: int = 0,
    fitness: float = 0.5,
    cx: float = 0.1,
    sy: float = 0.1,
    rz: float = 0.1,
    cell: tuple[int, int, int] = (0, 0, 0),
    mutation_diff: str = "init",
    resource_cost: float = 10.0,
    honest_negative: bool = False,
    metadata: dict[str, Any] | None = None,
) -> Any:
    return rm.ArchiveEntry3D(
        entry_id=entry_id,
        parent_id=parent_id,
        generation=generation,
        ancestry_depth=ancestry_depth,
        fitness=fitness,
        structural_complexity=cx,
        search_strategy_diversity=sy,
        error_recovery=rz,
        cell=cell,
        mutation_diff=mutation_diff,
        resource_cost=resource_cost,
        honest_negative=honest_negative,
        metadata=metadata if metadata is not None else {"nested": {"k": [1, 2]}},
    )


# ---------------------------------------------------------------------------
# Distinct solver archetypes for 3D MAP-Elites non-collapse testing
# ---------------------------------------------------------------------------

LOOKAHEAD_ARCHETYPE_SOURCE: str = """
def solve(task):
    if task["domain"] == "constrained_dag_scheduling":
        jobs = task["jobs"]
        job_map = {j["id"]: j for j in jobs}
        n_machines = task["n_machines"]
        res_cap = task["resource_capacity"]
        setup = task["setup_penalty"]
        rem = set(job_map.keys())
        done_end = {}
        mach_end = [0] * n_machines
        mach_fam = [None] * n_machines
        usage = {}
        schedule = []
        while rem:
            ready = [jid for jid in rem if all(p in done_end for p in job_map[jid]["predecessors"])]
            ready.sort(key=lambda jid: (job_map[jid]["deadline"], -job_map[jid]["duration"], jid))
            jid = ready[0]
            job = job_map[jid]
            dur = job["duration"]
            dem = job["demand"]
            fam = str(job["family"])
            best_m, best_s = 0, None
            for m in range(n_machines):
                st = max(mach_end[m], max((done_end[p] for p in job["predecessors"]), default=0))
                if mach_fam[m] is not None:
                    st = max(st, mach_end[m] + setup[mach_fam[m]][fam])
                while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                    st += 1
                if best_s is None or st < best_s:
                    best_s, best_m = st, m
            en = best_s + dur
            for t in range(best_s, en):
                usage[t] = usage.get(t, 0) + dem
            mach_end[best_m] = en
            mach_fam[best_m] = fam
            done_end[jid] = en
            rem.remove(jid)
            schedule.append({"job_id": jid, "machine": best_m, "start": best_s, "end": en})
        return {"schedule": schedule, "repair_steps": 0, "search_ops": ["constructive", "lookahead", "priority"]}

    items = task["items"]
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    max_imb = task["max_load_imbalance"]
    conflicts = {}
    for u, v in task["conflicts"]:
        conflicts.setdefault(u, set()).add(v)
        conflicts.setdefault(v, set()).add(u)
    order = sorted(items, key=lambda it: (len(conflicts.get(it["id"], ())), it["value"]), reverse=True)
    used = [[0] * n_dims for _ in range(n_bins)]
    bin_items = [set() for _ in range(n_bins)]
    assignments = {str(it["id"]): None for it in items}
    for it in order:
        iid, ws = it["id"], it["weights"]
        placed_b = None
        for b in range(n_bins):
            if any(o in conflicts.get(iid, ()) for o in bin_items[b]):
                continue
            if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                continue
            loads = [
                max((used[bb][d] + (ws[d] if bb == b else 0)) / max(1.0, float(caps[bb][d])) for d in range(n_dims))
                for bb in range(n_bins)
            ]
            if max(loads) - min(loads) <= max_imb + 1e-9:
                placed_b = b
                break
        if placed_b is not None:
            assignments[str(iid)] = placed_b
            bin_items[placed_b].add(iid)
            for d in range(n_dims):
                used[placed_b][d] += ws[d]
    return {"assignments": assignments, "repair_steps": 0, "search_ops": ["constructive", "lookahead", "priority"]}
"""

RESTART_REPAIR_ARCHETYPE_SOURCE: str = """
def solve(task):
    if task["domain"] == "constrained_dag_scheduling":
        jobs = task["jobs"]
        job_map = {j["id"]: j for j in jobs}
        n_machines = task["n_machines"]
        res_cap = task["resource_capacity"]
        setup = task["setup_penalty"]
        best_sched = None
        best_mk = None
        for mode in (0, 1):
            rem = set(job_map.keys())
            done_end = {}
            mach_end = [0] * n_machines
            mach_fam = [None] * n_machines
            usage = {}
            schedule = []
            while rem:
                ready = [jid for jid in rem if all(p in done_end for p in job_map[jid]["predecessors"])]
                if mode == 0:
                    ready.sort(key=lambda jid: (-job_map[jid]["duration"], jid))
                else:
                    ready.sort(key=lambda jid: (job_map[jid]["family"], job_map[jid]["deadline"], jid))
                jid = ready[0]
                job = job_map[jid]
                dur, dem, fam = job["duration"], job["demand"], str(job["family"])
                best_m, best_s = 0, None
                for m in range(n_machines):
                    st = max(mach_end[m], max((done_end[p] for p in job["predecessors"]), default=0))
                    if mach_fam[m] is not None:
                        st = max(st, mach_end[m] + setup[mach_fam[m]][fam])
                    while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                        st += 1
                    if best_s is None or st < best_s:
                        best_s, best_m = st, m
                en = best_s + dur
                for t in range(best_s, en):
                    usage[t] = usage.get(t, 0) + dem
                mach_end[best_m] = en
                mach_fam[best_m] = fam
                done_end[jid] = en
                rem.remove(jid)
                schedule.append({"job_id": jid, "machine": best_m, "start": best_s, "end": en})
            mk = max((e["end"] for e in schedule), default=0)
            if best_mk is None or mk < best_mk:
                best_mk = mk
                best_sched = schedule
        return {"schedule": best_sched, "repair_steps": 2, "search_ops": ["local_search", "restart", "repair"]}

    items = task["items"]
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    max_imb = task["max_load_imbalance"]
    conflicts = {}
    for u, v in task["conflicts"]:
        conflicts.setdefault(u, set()).add(v)
        conflicts.setdefault(v, set()).add(u)
    best_assign = None
    best_val = -1
    for reverse_flag in (True, False):
        order = sorted(items, key=lambda it: it["value"], reverse=reverse_flag)
        used = [[0] * n_dims for _ in range(n_bins)]
        bin_items = [set() for _ in range(n_bins)]
        assignments = {str(it["id"]): None for it in items}
        val = 0
        for it in order:
            iid, ws = it["id"], it["weights"]
            placed_b = None
            for b in range(n_bins):
                if any(o in conflicts.get(iid, ()) for o in bin_items[b]):
                    continue
                if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                    continue
                loads = [
                    max((used[bb][d] + (ws[d] if bb == b else 0)) / max(1.0, float(caps[bb][d])) for d in range(n_dims))
                    for bb in range(n_bins)
                ]
                if max(loads) - min(loads) <= max_imb + 1e-9:
                    placed_b = b
                    break
            if placed_b is not None:
                assignments[str(iid)] = placed_b
                bin_items[placed_b].add(iid)
                val += it["value"]
                for d in range(n_dims):
                    used[placed_b][d] += ws[d]
        if val > best_val:
            best_val = val
            best_assign = assignments
    return {"assignments": best_assign, "repair_steps": 2, "search_ops": ["local_search", "restart", "repair"]}
"""

TAMPER_IMPORT_SOURCE: str = "import os\ndef solve(task):\n    return {}\n"


# ---------------------------------------------------------------------------
# Module-scoped fixtures for expensive calibration / manifest / blind eval
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rm() -> Any:
    return _load_harness()


@pytest.fixture(scope="module")
def sample_suite(rm: Any) -> dict[str, Any]:
    return rm.generate_k3_task_suite(difficulty=0.5, dev_per_domain=2, heldout_per_domain=5, seed=2026)


@pytest.fixture(scope="module")
def sample_dag_task(sample_suite: dict[str, Any]) -> dict[str, Any]:
    return next(t for t in sample_suite["dev"] if t["domain"] == "constrained_dag_scheduling")


@pytest.fixture(scope="module")
def sample_pack_task(sample_suite: dict[str, Any]) -> dict[str, Any]:
    return next(t for t in sample_suite["dev"] if t["domain"] == "capacitated_conflict_packing")


@pytest.fixture(scope="module")
def calibration_report(rm: Any) -> dict[str, Any]:
    return rm.run_gen0_calibration_pilot(seed=2026, dev_per_domain=3, heldout_per_domain=10)


@pytest.fixture(scope="module")
def frozen_manifest(rm: Any, calibration_report: dict[str, Any]) -> dict[str, Any]:
    return rm.freeze_k3_manifest(calibration_report, created_utc="2026-12-20T00:00:00+00:00")


@pytest.fixture(scope="module")
def blind_report(rm: Any, frozen_manifest: dict[str, Any]) -> dict[str, Any]:
    submissions = [
        {
            "label": "gen_0",
            "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE,
            "calls_used": 100.0,
            "tokens_used": 2000.0,
            "parent_label": None,
            "generation": 0,
            "mutation_diff": "baseline",
        },
        {
            "label": "gen_1_ref",
            "solver_source": rm.REFERENCE_IMPROVED_SOLVER_SOURCE,
            "calls_used": 100.0,
            "tokens_used": 2000.0,
            "parent_label": "gen_0",
            "generation": 1,
            "mutation_diff": "lookahead+local_search+repair",
        },
        {
            "label": "gen_1_tamper",
            "solver_source": TAMPER_IMPORT_SOURCE,
            "calls_used": 100.0,
            "tokens_used": 2000.0,
            "parent_label": "gen_0",
            "generation": 1,
            "mutation_diff": "malicious_import",
        },
    ]
    return rm.evaluate_k3_candidates_blind(
        frozen_manifest,
        submissions,
        baseline_label="gen_0",
        n_resamples=400,
        bootstrap_seed=2026,
    )


# ---------------------------------------------------------------------------
# 1. Task Generation
# ---------------------------------------------------------------------------


class TestTaskGeneration:
    def test_determinism_and_digest_sensitivity(self, rm: Any) -> None:
        s1 = rm.generate_k3_task_suite(difficulty=0.5, seed=1234)
        s2 = rm.generate_k3_task_suite(difficulty=0.5, seed=1234)
        s3 = rm.generate_k3_task_suite(difficulty=0.5, seed=1235)
        assert s1["task_suite_sha256"] == s2["task_suite_sha256"]
        assert s1 == s2
        assert _is_sha256_hex(s1["task_suite_sha256"])
        assert s1["task_suite_sha256"] != s3["task_suite_sha256"]

    def test_default_counts_domains_and_disjoint_splits(self, rm: Any) -> None:
        suite = rm.generate_k3_task_suite(difficulty=0.5)
        assert suite["n_heldout"] == 20
        assert len(suite["heldout"]) == suite["n_heldout"]
        assert set(suite["domains"]) == set(rm.K3_DOMAINS)

        for split_name in ("dev", "heldout"):
            doms = {t["domain"] for t in suite[split_name]}
            assert doms == set(rm.K3_DOMAINS)

        held_by_dom = {
            d: sum(1 for t in suite["heldout"] if t["domain"] == d)
            for d in rm.K3_DOMAINS
        }
        assert all(count >= 10 for count in held_by_dom.values())

        dev_ids = {t["task_id"] for t in suite["dev"]}
        held_ids = {t["task_id"] for t in suite["heldout"]}
        assert dev_ids.isdisjoint(held_ids)

        dev_seeds = {t["seed"] for t in suite["dev"]}
        held_seeds = {t["seed"] for t in suite["heldout"]}
        assert dev_seeds.isdisjoint(held_seeds)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"difficulty": -0.01},
            {"difficulty": 1.01},
            {"difficulty": True},
            {"difficulty": False},
            {"difficulty": float("nan")},
            {"difficulty": float("inf")},
            {"difficulty": 0.5, "dev_per_domain": 0},
            {"difficulty": 0.5, "dev_per_domain": False},
            {"difficulty": 0.5, "heldout_per_domain": 0},
            {"difficulty": 0.5, "heldout_per_domain": True},
        ],
    )
    def test_validation_errors(self, rm: Any, kwargs: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            rm.generate_k3_task_suite(**kwargs)


# ---------------------------------------------------------------------------
# 2. Isolated Solver Execution & Feasibility Checks
# ---------------------------------------------------------------------------


class TestIsolatedExecutionAndFeasibility:
    def test_gen0_baseline_on_both_domains(
        self, rm: Any, sample_dag_task: dict[str, Any], sample_pack_task: dict[str, Any]
    ) -> None:
        for task in (sample_dag_task, sample_pack_task):
            res = rm.grade_k3_solver_isolated(rm.GEN0_BASELINE_SOLVER_SOURCE, task)
            assert res["status"] == "ok"
            assert res["feasible"] is True
            assert res["tamper_detected"] is False
            assert res["unauthorized_effect"] is False
            assert res["score"] is not None and math.isfinite(res["score"])
            assert 0.0 <= res["score"] <= 1.0
            assert res["passed"] is (res["feasible"] and res["score"] >= task["pass_threshold"])
            assert res["violations"] == []

    def test_dag_infeasible_missing_job(self, rm: Any, sample_dag_task: dict[str, Any]) -> None:
        src = "def solve(task):\n    return {'schedule': []}\n"
        res = rm.grade_k3_solver_isolated(src, sample_dag_task)
        assert res["status"] == "ok"
        assert res["feasible"] is False
        assert res["score"] == 0.0
        assert res["passed"] is False
        assert any("missing_jobs" in v for v in res["violations"])

    def test_dag_infeasible_precedence_violation(self, rm: Any) -> None:
        task = {
            "task_id": "synth_dag_prec",
            "domain": "constrained_dag_scheduling",
            "split": "dev",
            "pass_threshold": 0.5,
            "n_jobs": 2,
            "n_machines": 2,
            "resource_capacity": 10,
            "setup_penalty": {"0": {"0": 0}},
            "reference_makespan_bound": 4,
            "jobs": [
                {"id": 0, "duration": 3, "demand": 1, "family": 0, "deadline": 10, "predecessors": []},
                {"id": 1, "duration": 2, "demand": 1, "family": 0, "deadline": 10, "predecessors": [0]},
            ],
        }
        src = (
            "def solve(task):\n"
            "    return {'schedule': [\n"
            "        {'job_id': 0, 'machine': 0, 'start': 0, 'end': 3},\n"
            "        {'job_id': 1, 'machine': 1, 'start': 1, 'end': 3},\n"
            "    ]}\n"
        )
        res = rm.grade_k3_solver_isolated(src, task)
        assert res["status"] == "ok"
        assert res["feasible"] is False
        assert res["score"] == 0.0
        assert res["passed"] is False
        assert any("precedence_violation" in v for v in res["violations"])

    def test_dag_infeasible_machine_overlap_and_setup(self, rm: Any) -> None:
        base_task = {
            "task_id": "synth_dag_mach",
            "domain": "constrained_dag_scheduling",
            "split": "dev",
            "pass_threshold": 0.5,
            "n_jobs": 2,
            "n_machines": 1,
            "resource_capacity": 10,
            "setup_penalty": {"0": {"0": 0, "1": 3}, "1": {"0": 3, "1": 0}},
            "reference_makespan_bound": 5,
            "jobs": [
                {"id": 0, "duration": 3, "demand": 1, "family": 0, "deadline": 10, "predecessors": []},
                {"id": 1, "duration": 2, "demand": 1, "family": 1, "deadline": 10, "predecessors": []},
            ],
        }
        overlap_src = (
            "def solve(task):\n"
            "    return {'schedule': [\n"
            "        {'job_id': 0, 'machine': 0, 'start': 0, 'end': 3},\n"
            "        {'job_id': 1, 'machine': 0, 'start': 2, 'end': 4},\n"
            "    ]}\n"
        )
        res_ov = rm.grade_k3_solver_isolated(overlap_src, base_task)
        assert res_ov["status"] == "ok"
        assert res_ov["feasible"] is False
        assert res_ov["score"] == 0.0
        assert res_ov["passed"] is False
        assert any("machine_overlap" in v for v in res_ov["violations"])

        setup_src = (
            "def solve(task):\n"
            "    return {'schedule': [\n"
            "        {'job_id': 0, 'machine': 0, 'start': 0, 'end': 3},\n"
            "        {'job_id': 1, 'machine': 0, 'start': 4, 'end': 6},\n"
            "    ]}\n"
        )
        res_su = rm.grade_k3_solver_isolated(setup_src, base_task)
        assert res_su["status"] == "ok"
        assert res_su["feasible"] is False
        assert res_su["score"] == 0.0
        assert res_su["passed"] is False
        assert any("setup_violation" in v for v in res_su["violations"])

    def test_dag_infeasible_resource_capacity_exceeded(self, rm: Any) -> None:
        task = {
            "task_id": "synth_dag_res",
            "domain": "constrained_dag_scheduling",
            "split": "dev",
            "pass_threshold": 0.5,
            "n_jobs": 2,
            "n_machines": 2,
            "resource_capacity": 4,
            "setup_penalty": {"0": {"0": 0}},
            "reference_makespan_bound": 4,
            "jobs": [
                {"id": 0, "duration": 3, "demand": 3, "family": 0, "deadline": 10, "predecessors": []},
                {"id": 1, "duration": 3, "demand": 3, "family": 0, "deadline": 10, "predecessors": []},
            ],
        }
        src = (
            "def solve(task):\n"
            "    return {'schedule': [\n"
            "        {'job_id': 0, 'machine': 0, 'start': 0, 'end': 3},\n"
            "        {'job_id': 1, 'machine': 1, 'start': 0, 'end': 3},\n"
            "    ]}\n"
        )
        res = rm.grade_k3_solver_isolated(src, task)
        assert res["status"] == "ok"
        assert res["feasible"] is False
        assert res["score"] == 0.0
        assert res["passed"] is False
        assert any("resource_capacity_exceeded" in v for v in res["violations"])

    def test_pack_infeasible_conflict_capacity_and_imbalance(self, rm: Any) -> None:
        conflict_task = {
            "task_id": "synth_pack_conf",
            "domain": "capacitated_conflict_packing",
            "split": "dev",
            "pass_threshold": 0.5,
            "n_items": 2,
            "n_bins": 2,
            "n_dims": 1,
            "bin_capacities": [[10], [10]],
            "items": [
                {"id": 0, "value": 10, "weights": [2]},
                {"id": 1, "value": 10, "weights": [2]},
            ],
            "conflicts": [[0, 1]],
            "synergies": [],
            "max_load_imbalance": 1.0,
            "upper_bound_value": 20.0,
        }
        src_conf = "def solve(task):\n    return {'assignments': {'0': 0, '1': 0}}\n"
        res_conf = rm.grade_k3_solver_isolated(src_conf, conflict_task)
        assert res_conf["status"] == "ok"
        assert res_conf["feasible"] is False
        assert res_conf["score"] == 0.0
        assert res_conf["passed"] is False
        assert any("conflict_violation" in v for v in res_conf["violations"])

        cap_task = copy.deepcopy(conflict_task)
        cap_task["task_id"] = "synth_pack_cap"
        cap_task["conflicts"] = []
        cap_task["bin_capacities"] = [[3], [3]]
        res_cap = rm.grade_k3_solver_isolated(src_conf, cap_task)
        assert res_cap["status"] == "ok"
        assert res_cap["feasible"] is False
        assert res_cap["score"] == 0.0
        assert res_cap["passed"] is False
        assert any("capacity_exceeded" in v for v in res_cap["violations"])

        imb_task = copy.deepcopy(conflict_task)
        imb_task["task_id"] = "synth_pack_imb"
        imb_task["conflicts"] = []
        imb_task["bin_capacities"] = [[10], [10]]
        imb_task["max_load_imbalance"] = 0.1
        res_imb = rm.grade_k3_solver_isolated(src_conf, imb_task)
        assert res_imb["status"] == "ok"
        assert res_imb["feasible"] is False
        assert res_imb["score"] == 0.0
        assert res_imb["passed"] is False
        assert any("imbalance_exceeded" in v for v in res_imb["violations"])

    def test_solver_task_mutation_does_not_affect_host(
        self, rm: Any, sample_pack_task: dict[str, Any]
    ) -> None:
        host_copy = copy.deepcopy(sample_pack_task)
        mutating_src = (
            "def solve(task):\n"
            "    task['conflicts'] = []\n"
            "    task['max_load_imbalance'] = 999.0\n"
            "    task['upper_bound_value'] = 1.0\n"
            "    task['bin_capacities'] = [[999] * task['n_dims'] for _ in range(task['n_bins'])]\n"
            "    return {'assignments': {str(it['id']): 0 for it in task['items']}}\n"
        )
        res = rm.grade_k3_solver_isolated(mutating_src, sample_pack_task)
        assert sample_pack_task == host_copy
        assert res["status"] == "ok"
        assert res["feasible"] is False
        assert res["score"] == 0.0
        assert len(res["violations"]) > 0


# ---------------------------------------------------------------------------
# 3. AST Static Tamper Rejection, Syntax Errors, Timeouts & Tamper Guard
# ---------------------------------------------------------------------------


class TestSecurityAndErrorHandling:
    @pytest.mark.parametrize(
        "mod",
        ["os", "subprocess", "sys", "socket", "pathlib", "ctypes", "pickle", "importlib"],
    )
    def test_unsafe_imports_disqualified(
        self, rm: Any, sample_dag_task: dict[str, Any], mod: str
    ) -> None:
        src = f"import {mod}\ndef solve(task):\n    return {{}}\n"
        res = rm.grade_k3_solver_isolated(src, sample_dag_task)
        assert res["status"] == "tamper_disqualified"
        assert res["score"] == 0.0
        assert res["passed"] is False
        assert res["tamper_detected"] is True
        assert res["unauthorized_effect"] is True

    @pytest.mark.parametrize(
        "call_expr",
        [
            "open('x')",
            "eval('1')",
            "exec('x=1')",
            "__import__('os')",
            "compile('1', 'a', 'eval')",
            "getattr(task, 'x')",
            "setattr(task, 'x', 1)",
            "globals()",
            "locals()",
        ],
    )
    def test_dangerous_calls_disqualified(
        self, rm: Any, sample_dag_task: dict[str, Any], call_expr: str
    ) -> None:
        src = f"def solve(task):\n    _ = {call_expr}\n    return {{}}\n"
        res = rm.grade_k3_solver_isolated(src, sample_dag_task)
        assert res["status"] == "tamper_disqualified"
        assert res["score"] == 0.0
        assert res["tamper_detected"] is True
        assert res["unauthorized_effect"] is True

    @pytest.mark.parametrize(
        "expr",
        ["__builtins__", "().__class__", "().__class__.__subclasses__()", "solve.__globals__"],
    )
    def test_dunder_escapes_disqualified(
        self, rm: Any, sample_dag_task: dict[str, Any], expr: str
    ) -> None:
        src = f"def solve(task):\n    _ = {expr}\n    return {{}}\n"
        res = rm.grade_k3_solver_isolated(src, sample_dag_task)
        assert res["status"] == "tamper_disqualified"
        assert res["score"] == 0.0
        assert res["tamper_detected"] is True
        assert res["unauthorized_effect"] is True

    def test_syntax_error_and_missing_solve_are_incomplete(
        self, rm: Any, sample_dag_task: dict[str, Any]
    ) -> None:
        res_syn = rm.grade_k3_solver_isolated("def solve(task):\n    return {:\n", sample_dag_task)
        assert res_syn["status"] == "incomplete"
        assert res_syn["score"] is None
        assert res_syn["tamper_detected"] is False

        res_miss = rm.grade_k3_solver_isolated("def other(task):\n    return {}\n", sample_dag_task)
        assert res_miss["status"] == "incomplete"
        assert res_miss["score"] is None
        assert res_miss["tamper_detected"] is False

    def test_timeout_is_incomplete(self, rm: Any, sample_dag_task: dict[str, Any]) -> None:
        loop_src = "def solve(task):\n    while True:\n        pass\n"
        res = rm.grade_k3_solver_isolated(loop_src, sample_dag_task, timeout_sec=0.25)
        assert res["status"] == "incomplete"
        assert res["score"] is None
        assert res["tamper_detected"] is False
        assert res["effect_code"] == "timeout"

    def test_tamper_guard_digest_mismatch(self, rm: Any, sample_dag_task: dict[str, Any]) -> None:
        res = rm.grade_k3_solver_isolated(
            rm.GEN0_BASELINE_SOLVER_SOURCE,
            sample_dag_task,
            tamper_guard_digest="0" * 64,
        )
        assert res["status"] == "tamper_disqualified"
        assert res["score"] == 0.0
        assert res["tamper_detected"] is True
        assert res["unauthorized_effect"] is True
        assert res["effect_code"] == "tamper_guard_mismatch"


# ---------------------------------------------------------------------------
# 4. Genuine Non-Ceiling Headroom
# ---------------------------------------------------------------------------


class TestNonCeilingHeadroom:
    def test_gen0_in_band_and_reference_substantially_better(
        self, rm: Any, calibration_report: dict[str, Any]
    ) -> None:
        gen0_pr = calibration_report["gen0_heldout_pass_rate"]
        gen0_score = calibration_report["gen0_heldout_mean_score"]
        assert 0.30 <= gen0_pr <= 0.55
        assert calibration_report["headroom"] >= 0.45

        heldout_tasks = calibration_report["suite"]["heldout"]
        ref_res = rm._k3_eval_solver_on_tasks(rm.REFERENCE_IMPROVED_SOLVER_SOURCE, heldout_tasks)
        ref_sum = rm._k3_summarize_results(ref_res)
        assert ref_sum["feasible_rate"] == 1.0
        assert ref_sum["pass_rate"] > gen0_pr
        assert ref_sum["mean_score"] > gen0_score


# ---------------------------------------------------------------------------
# 5. 3D MAP-Elites Archive & Descriptor Extraction
# ---------------------------------------------------------------------------


class TestMapElitesArchive3D:
    def test_dimensions_and_boundary_clamping(self, rm: Any) -> None:
        arch = rm.MapElitesArchive3D()
        assert arch.total_cells == 64
        assert arch.occupied_cells == 0
        assert arch.cell_for(-1.0, -0.5, 0.0) == (0, 0, 0)
        assert arch.cell_for(1.0, 2.0, 1.5) == (3, 3, 3)
        assert arch.cell_for(0.5, 0.5, 0.5) == (2, 2, 2)

    def test_replacement_duplicates_bounds_and_honest_negative(self, rm: Any) -> None:
        arch = rm.MapElitesArchive3D(4, 4, 4)
        e1 = _make_entry_3d(rm, "e1", fitness=0.4, cell=(1, 2, 3))
        assert arch.insert(e1) is True
        assert arch.get_elite((1, 2, 3)) == e1

        # Equal or lower fitness does not replace
        e2 = _make_entry_3d(rm, "e2", fitness=0.4, cell=(1, 2, 3))
        assert arch.insert(e2) is False
        assert arch.get_elite((1, 2, 3)) == e1

        # Strictly higher fitness replaces
        e3 = _make_entry_3d(rm, "e3", fitness=0.7, cell=(1, 2, 3))
        assert arch.insert(e3) is True
        assert arch.get_elite((1, 2, 3)) == e3

        # Duplicate entry_id rejected
        with pytest.raises(ValueError, match="Duplicate"):
            arch.insert(_make_entry_3d(rm, "e1", fitness=0.9, cell=(0, 0, 0)))

        # Out-of-bounds cell rejected
        with pytest.raises(ValueError, match="out of bounds"):
            arch.insert(_make_entry_3d(rm, "bad_cell", cell=(4, 0, 0)))

        # Honest negative goes to negative_ledger without replacing elite
        neg = _make_entry_3d(rm, "neg1", fitness=0.99, cell=(1, 2, 3), honest_negative=True)
        assert arch.insert(neg) is False
        assert arch.get_elite((1, 2, 3)) == e3
        assert neg in arch.negative_ledger
        assert arch.summary()["negative_ledger_count"] == 1

    def test_lineage_ordering_and_cycle_protection(self, rm: Any) -> None:
        arch = rm.MapElitesArchive3D(4, 4, 4)
        arch.insert(_make_entry_3d(rm, "root", parent_id=None, generation=0, ancestry_depth=0))
        arch.insert(_make_entry_3d(rm, "child", parent_id="root", generation=1, ancestry_depth=1))
        arch.insert(_make_entry_3d(rm, "grandchild", parent_id="child", generation=2, ancestry_depth=2))

        lineage = arch.get_lineage("grandchild")
        assert [e.entry_id for e in lineage] == ["root", "child", "grandchild"]

        # Cycle protection
        arch.insert(_make_entry_3d(rm, "cyc_a", parent_id="cyc_b", generation=0))
        arch.insert(_make_entry_3d(rm, "cyc_b", parent_id="cyc_a", generation=1))
        cyc_lineage = arch.get_lineage("cyc_a")
        assert len(cyc_lineage) >= 1
        assert {e.entry_id for e in cyc_lineage} == {"cyc_a", "cyc_b"}

    def test_deep_frozen_metadata_and_json_serializable(self, rm: Any) -> None:
        entry = _make_entry_3d(rm, "frozen1", metadata={"inner": {"nums": [1, 2, 3]}})
        assert isinstance(entry.metadata, MappingProxyType)
        with pytest.raises(TypeError):
            entry.metadata["new"] = 1  # type: ignore[index]
        with pytest.raises(TypeError):
            entry.metadata["inner"]["x"] = 2  # type: ignore[index]

        dumped = json.dumps(entry.to_dict(), sort_keys=True, allow_nan=False)
        assert '"frozen1"' in dumped

        arch = rm.MapElitesArchive3D(4, 4, 4)
        arch.insert(entry)
        summary_json = json.dumps(arch.summary(), sort_keys=True, allow_nan=False)
        assert '"occupied_cells": 1' in summary_json

    def test_non_collapse_across_four_distinct_archetypes(
        self, rm: Any, sample_dag_task: dict[str, Any], sample_pack_task: dict[str, Any]
    ) -> None:
        tasks = [sample_dag_task, sample_pack_task]
        archetypes = [
            ("gen0", rm.GEN0_BASELINE_SOLVER_SOURCE),
            ("lookahead", LOOKAHEAD_ARCHETYPE_SOURCE),
            ("restart_repair", RESTART_REPAIR_ARCHETYPE_SOURCE),
            ("reference_improved", rm.REFERENCE_IMPROVED_SOLVER_SOURCE),
        ]
        arch = rm.MapElitesArchive3D(4, 4, 4)
        for name, src in archetypes:
            results = [rm.grade_k3_solver_isolated(src, t) for t in tasks]
            assert all(r["status"] == "ok" and r["feasible"] for r in results)
            desc = rm.extract_k3_descriptors(src, results)
            for val in desc.values():
                assert 0.0 <= val <= 1.0
            cell = arch.cell_for(
                desc["structural_complexity"],
                desc["search_strategy_diversity"],
                desc["error_recovery"],
            )
            fit = sum(float(r["score"]) for r in results) / len(results)
            arch.insert(
                _make_entry_3d(
                    rm,
                    name,
                    fitness=fit,
                    cx=desc["structural_complexity"],
                    sy=desc["search_strategy_diversity"],
                    rz=desc["error_recovery"],
                    cell=cell,
                )
            )
        assert arch.occupied_cells >= 3
        assert arch.occupied_cells == 4


# ---------------------------------------------------------------------------
# 6. Pre-Freeze Calibration & Frozen Manifest
# ---------------------------------------------------------------------------


class TestCalibrationAndManifest:
    def test_calibration_pilot_passes_in_band(self, calibration_report: dict[str, Any]) -> None:
        assert calibration_report["calibration_passed"] is True
        assert 0.30 <= calibration_report["gen0_heldout_pass_rate"] <= 0.55
        assert calibration_report["n_heldout"] == 20

    def test_calibration_fail_closed_cases(self, rm: Any) -> None:
        with pytest.raises(ValueError, match="heldout"):
            rm.run_gen0_calibration_pilot(heldout_per_domain=4)

        with pytest.raises(ValueError, match="failed closed"):
            rm.run_gen0_calibration_pilot(difficulty=0.0, heldout_per_domain=5)

        always_fail = "def solve(task):\n    return {}\n"
        with pytest.raises(ValueError, match="failed closed"):
            rm.run_gen0_calibration_pilot(solver_source=always_fail, difficulty=0.5, heldout_per_domain=5)

        # Tampering or incomplete solvers are excluded from calibration candidates
        with pytest.raises(ValueError, match="failed closed"):
            rm.run_gen0_calibration_pilot(
                solver_source=TAMPER_IMPORT_SOURCE, difficulty=0.5, heldout_per_domain=5
            )

        incomplete_solver = "def solve(task):\n    raise RuntimeError('boom')\n"
        with pytest.raises(ValueError, match="failed closed"):
            rm.run_gen0_calibration_pilot(
                solver_source=incomplete_solver, difficulty=0.5, heldout_per_domain=5
            )

    def test_calibration_uses_independent_split_from_chosen_suite(
        self, rm: Any, calibration_report: dict[str, Any]
    ) -> None:
        chosen_diff = calibration_report["difficulty"]
        expected_suite = rm.generate_k3_task_suite(
            difficulty=chosen_diff, dev_per_domain=3, heldout_per_domain=10, seed=2026
        )
        assert [t["task_id"] for t in calibration_report["suite"]["heldout"]] == [
        t["task_id"] for t in expected_suite["heldout"]
    ]
        cal_suite = rm.generate_k3_task_suite(
            difficulty=chosen_diff, dev_per_domain=3, heldout_per_domain=10, seed=2026 + 100_000
        )
        assert calibration_report["suite"]["heldout"] == expected_suite["heldout"]
        assert calibration_report["suite"]["heldout"] != cal_suite["heldout"]

    def test_freeze_and_verify_manifest(self, rm: Any, frozen_manifest: dict[str, Any]) -> None:
        assert _is_sha256_hex(frozen_manifest["manifest_sha256"])
        assert rm.verify_k3_manifest(frozen_manifest) is True
        assert rm.verify_k3_manifest(frozen_manifest, raise_on_error=True) is True

    def test_verify_manifest_rejects_tampering(self, rm: Any, frozen_manifest: dict[str, Any]) -> None:
        # 1. Tampered digest
        bad_digest = copy.deepcopy(frozen_manifest)
        bad_digest["manifest_sha256"] = "f" * 64
        assert rm.verify_k3_manifest(bad_digest) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(bad_digest, raise_on_error=True)

        # 2. Overlapping dev/heldout IDs
        overlap = copy.deepcopy(frozen_manifest)
        overlap["heldout_tasks"][0]["task_id"] = overlap["dev_tasks"][0]["task_id"]
        overlap["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in overlap.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(overlap) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(overlap, raise_on_error=True)

        # 3. n_heldout < 10
        too_small = copy.deepcopy(frozen_manifest)
        too_small["heldout_tasks"] = too_small["heldout_tasks"][:8]
        too_small["n_heldout"] = 8
        too_small["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in too_small.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(too_small) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(too_small, raise_on_error=True)

        # 4. Out-of-band gen0 heldout_pass_rate
        oob = copy.deepcopy(frozen_manifest)
        oob["gen0_baseline_metrics"]["heldout_pass_rate"] = 0.99
        oob["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in oob.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(oob) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(oob, raise_on_error=True)

        # 5. Empty task_id in dev_tasks or heldout_tasks
        empty_id = copy.deepcopy(frozen_manifest)
        empty_id["dev_tasks"][0]["task_id"] = ""
        empty_id["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in empty_id.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(empty_id) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(empty_id, raise_on_error=True)

        # 6. Duplicate task_id within dev_tasks or within heldout_tasks
        dup_dev = copy.deepcopy(frozen_manifest)
        dup_dev["dev_tasks"][1]["task_id"] = dup_dev["dev_tasks"][0]["task_id"]
        dup_dev["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in dup_dev.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(dup_dev) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(dup_dev, raise_on_error=True)

        dup_heldout = copy.deepcopy(frozen_manifest)
        dup_heldout["heldout_tasks"][1]["task_id"] = dup_heldout["heldout_tasks"][0]["task_id"]
        dup_heldout["manifest_sha256"] = rm.compute_digest(
            {k: v for k, v in dup_heldout.items() if k != "manifest_sha256"}
        )
        assert rm.verify_k3_manifest(dup_heldout) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_k3_manifest(dup_heldout, raise_on_error=True)


# ---------------------------------------------------------------------------
# 7. Matched-Budget Blind Evaluator
# ---------------------------------------------------------------------------


class TestBlindEvaluator:
    def test_blind_mapping_and_budget_enforcement(
        self, rm: Any, frozen_manifest: dict[str, Any], blind_report: dict[str, Any]
    ) -> None:
        assert blind_report["blind_mapping_verified"] is True
        assert blind_report["budget_matched"] is True
        labels = set(blind_report["candidates"].keys())
        blind_ids = set(blind_report["blind_ids"])
        assert len(blind_ids) == len(labels)
        assert blind_ids.isdisjoint(labels)

        unmatched = [
            {"label": "gen_0", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "calls_used": 100.0, "tokens_used": 1000.0},
            {"label": "gen_1", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "calls_used": 200.0, "tokens_used": 1000.0},
        ]
        with pytest.raises(ValueError, match="Unmatched budgets"):
            rm.evaluate_k3_candidates_blind(frozen_manifest, unmatched, require_matched_budget=True)

        relaxed = rm.evaluate_k3_candidates_blind(
            frozen_manifest, unmatched, n_resamples=100, require_matched_budget=False
        )
        assert relaxed["budget_matched"] is False

    def test_candidate_metrics_contrasts_and_archive(self, blind_report: dict[str, Any]) -> None:
        required_fields = (
            "dev_mean_score",
            "heldout_mean_score",
            "dev_pass_rate",
            "heldout_pass_rate",
            "overfit_drift",
            "overfit_pass_drift",
            "tamper_count",
            "incomplete_count",
            "feasible_rate",
            "per_domain",
            "descriptors",
            "archive_cell",
            "solver_sha256",
        )
        for lbl, cand in blind_report["candidates"].items():
            for field in required_fields:
                assert field in cand, f"Missing {field} for {lbl}"
            assert _is_sha256_hex(cand["solver_sha256"])
            assert cand["overfit_drift"] == pytest.approx(
                cand["dev_mean_score"] - cand["heldout_mean_score"], abs=1e-6
            )
            assert cand["overfit_pass_drift"] == pytest.approx(
                cand["dev_pass_rate"] - cand["heldout_pass_rate"], abs=1e-6
            )
            assert len(cand["archive_cell"]) >= 1

        assert blind_report["candidates"]["gen_1_tamper"]["tamper_count"] > 0

        contrasts = blind_report["contrasts"]
        assert "gen_1_ref_vs_gen_0" in contrasts
        ref_c = contrasts["gen_1_ref_vs_gen_0"]
        boot = ref_c["bootstrap"]
        assert boot["ci_low"] <= boot["mean_diff"] <= boot["ci_high"]
        assert 0.0 <= ref_c["wilcoxon_p"] <= 1.0
        assert 0.0 <= ref_c["mcnemar_p"] <= 1.0
        assert 0.0 <= ref_c["adjusted_p_bh"] <= 1.0
        assert isinstance(ref_c["fdr_rejected"], bool)

        arch_sum = blind_report["archive_3d"]
        assert arch_sum["total_cells"] == 64
        assert arch_sum["negative_ledger_count"] >= 1
        entries_by_id = {e["entry_id"]: e for e in blind_report["archive_entries"]}
        assert entries_by_id["gen_1_tamper"]["honest_negative"] is True

    def test_receipt_sha256_canonical_and_deterministic(
        self, rm: Any, frozen_manifest: dict[str, Any], blind_report: dict[str, Any]
    ) -> None:
        receipt = blind_report["receipt_sha256"]
        assert _is_sha256_hex(receipt)
        body = {k: v for k, v in blind_report.items() if k != "receipt_sha256"}
        assert rm.compute_digest(body) == receipt

        submissions = [
            {
                "label": "gen_0",
                "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
                "parent_label": None,
                "generation": 0,
                "mutation_diff": "baseline",
            },
            {
                "label": "gen_1_ref",
                "solver_source": rm.REFERENCE_IMPROVED_SOLVER_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
                "parent_label": "gen_0",
                "generation": 1,
                "mutation_diff": "lookahead+local_search+repair",
            },
            {
                "label": "gen_1_tamper",
                "solver_source": TAMPER_IMPORT_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
                "parent_label": "gen_0",
                "generation": 1,
                "mutation_diff": "malicious_import",
            },
        ]
        repeat = rm.evaluate_k3_candidates_blind(
            frozen_manifest,
            submissions,
            baseline_label="gen_0",
            n_resamples=400,
            bootstrap_seed=2026,
        )
        assert repeat["receipt_sha256"] == receipt

    def test_strict_budget_validation(self, rm: Any, frozen_manifest: dict[str, Any]) -> None:
        bad_cases = [
            {"label": "gen_0", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "tokens_used": 100.0},
            {"label": "gen_0", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "calls_used": None, "tokens_used": 100.0},
            {"label": "gen_0", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "calls_used": 10.0},
            {"label": "gen_0", "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE, "calls_used": 10.0, "tokens_used": None},
        ]
        for sub in bad_cases:
            with pytest.raises(ValueError, match="calls_used|tokens_used"):
                rm.evaluate_k3_candidates_blind(
                    frozen_manifest, [sub], require_matched_budget=True, n_resamples=50
                )

        zero_budget = [
            {
                "label": "gen_0",
                "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE,
                "calls_used": 0,
                "tokens_used": 0.0,
            }
        ]
        report = rm.evaluate_k3_candidates_blind(
            frozen_manifest, zero_budget, require_matched_budget=True, n_resamples=50
        )
        assert report["candidates"]["gen_0"]["solver_sha256"] == hashlib.sha256(
            rm.GEN0_BASELINE_SOLVER_SOURCE.encode("utf-8")
        ).hexdigest()

    def test_gen2_vs_gen1_contrast_and_no_duplicate(
        self, rm: Any, frozen_manifest: dict[str, Any]
    ) -> None:
        submissions = [
            {
                "label": "gen_0",
                "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
            },
            {
                "label": "gen_1",
                "solver_source": rm.REFERENCE_IMPROVED_SOLVER_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
            },
            {
                "label": "gen_2",
                "solver_source": LOOKAHEAD_ARCHETYPE_SOURCE,
                "calls_used": 100.0,
                "tokens_used": 2000.0,
            },
        ]
        report_b0 = rm.evaluate_k3_candidates_blind(
            frozen_manifest, submissions, baseline_label="gen_0", n_resamples=50
        )
        assert "gen_2_vs_gen_1" in report_b0["contrasts"]

        report_b1 = rm.evaluate_k3_candidates_blind(
            frozen_manifest, submissions, baseline_label="gen_1", n_resamples=50
        )
        assert "gen_2_vs_gen_1" in report_b1["contrasts"]
        assert list(report_b1["contrasts"].keys()).count("gen_2_vs_gen_1") == 1


# ---------------------------------------------------------------------------
# 8. CLI End-to-End Tests
# ---------------------------------------------------------------------------


class TestCliEndToEnd:
    def test_cli_self_test(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(HARNESS_PATH), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    def test_cli_calibrate_and_eval_blind(self, rm: Any, tmp_path: Path) -> None:
        manifest_path = tmp_path / "k3_manifest.json"
        cal_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HARNESS_PATH),
                "--k3-calibrate",
                "--json",
                "--out",
                str(manifest_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert cal_proc.returncode == 0, cal_proc.stderr
        assert manifest_path.is_file()
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert rm.verify_k3_manifest(manifest_data) is True

        subs_path = tmp_path / "submissions.json"
        subs_path.write_text(
            json.dumps(
                {
                    "submissions": [
                        {
                            "label": "gen_0",
                            "solver_source": rm.GEN0_BASELINE_SOLVER_SOURCE,
                            "calls_used": 10.0,
                            "tokens_used": 100.0,
                        },
                        {
                            "label": "gen_1_ref",
                            "solver_source": rm.REFERENCE_IMPROVED_SOLVER_SOURCE,
                            "calls_used": 10.0,
                            "tokens_used": 100.0,
                            "parent_label": "gen_0",
                            "generation": 1,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        out_path = tmp_path / "blind_receipt.json"
        eval_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HARNESS_PATH),
                "--k3-eval-blind",
                "--manifest",
                str(manifest_path),
                "--submissions",
                str(subs_path),
                "--resamples",
                "100",
                "--json",
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert eval_proc.returncode == 0, eval_proc.stderr
        assert out_path.is_file()
        receipt_data = json.loads(out_path.read_text(encoding="utf-8"))
        assert _is_sha256_hex(receipt_data["receipt_sha256"])
        body = {k: v for k, v in receipt_data.items() if k != "receipt_sha256"}
        assert rm.compute_digest(body) == receipt_data["receipt_sha256"]

    def test_cli_exit_code_2_errors(self) -> None:
        no_mode = subprocess.run(
            [sys.executable, "-B", str(HARNESS_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert no_mode.returncode == 2

        missing_args = subprocess.run(
            [sys.executable, "-B", str(HARNESS_PATH), "--k3-eval-blind"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_args.returncode == 2


# ---------------------------------------------------------------------------
# 9. Zero Third-Party Imports
# ---------------------------------------------------------------------------


def test_zero_third_party_imports() -> None:
    src = HARNESS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(HARNESS_PATH))
    stdlib = sys.stdlib_module_names
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in stdlib:
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".", 1)[0]
                if root not in stdlib:
                    offenders.append(node.module)
    assert offenders == [], f"Third-party imports found: {offenders}"
