"""Dynamic verification tests for the v5.00 Parallelism-80 strangler decompositions.

Covers:
- Dynamic LOC budgets for the 3 thin facades (<450 LOC) and all discovered cells (<750 LOC).
- Non-empty ``__all__``, ``__dir__()`` superset, PEP 562 ``__getattr__``, and live
  ``get_facade_module()`` binding.
- ``python -I`` / ``PYTHONPATH=""`` import isolation sanity for each facade.
- Real ``monkeypatch.setattr(facade, ...)`` propagation for all 3 facades
  (``sleep_engine``, ``autophagy``, and ``heartbeat_supervisor``).
- Pure/non-destructive behavioral smoke checks for each facade.
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

FACADE_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "fractalpus.consolidation.sleep_engine",
        "fractalpus.consolidation.sleep_engine_cells",
        "fractalpus/consolidation/sleep_engine.py",
        "fractalpus/consolidation/sleep_engine_cells",
    ),
    (
        "fractalpus.consolidation.autophagy",
        "fractalpus.consolidation.autophagy_cells",
        "fractalpus/consolidation/autophagy.py",
        "fractalpus/consolidation/autophagy_cells",
    ),
    (
        "fractalpus.autopilot.heartbeat_supervisor",
        "fractalpus.autopilot.heartbeat_cells",
        "fractalpus/autopilot/heartbeat_supervisor.py",
        "fractalpus/autopilot/heartbeat_cells",
    ),
)

FACADE_MAX_LOC = 450
CELL_MAX_LOC = 750


def _count_loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8-sig").splitlines())


@pytest.mark.parametrize("facade_name,cells_pkg,facade_rel,cells_rel", FACADE_SPECS)
def test_facade_loc_budget(
    facade_name: str, cells_pkg: str, facade_rel: str, cells_rel: str
) -> None:
    facade_path = REPO_ROOT / facade_rel
    assert facade_path.is_file(), f"missing facade: {facade_path}"
    loc = _count_loc(facade_path)
    assert loc < FACADE_MAX_LOC, f"{facade_name} facade is {loc} LOC (limit < {FACADE_MAX_LOC})"


@pytest.mark.parametrize("facade_name,cells_pkg,facade_rel,cells_rel", FACADE_SPECS)
def test_discovered_cells_loc_budget(
    facade_name: str, cells_pkg: str, facade_rel: str, cells_rel: str
) -> None:
    cells_dir = REPO_ROOT / cells_rel
    assert cells_dir.is_dir(), f"missing cells dir: {cells_dir}"
    cell_files = sorted(cells_dir.glob("*.py"))
    assert cell_files, f"no cell Python files discovered in {cells_dir}"
    oversized = [
        (p.name, _count_loc(p)) for p in cell_files if _count_loc(p) >= CELL_MAX_LOC
    ]
    assert not oversized, f"{cells_pkg} cells exceed <{CELL_MAX_LOC} LOC: {oversized}"


@pytest.mark.parametrize("facade_name,cells_pkg,facade_rel,cells_rel", FACADE_SPECS)
def test_facade_exports_dir_and_live_binding(
    facade_name: str, cells_pkg: str, facade_rel: str, cells_rel: str
) -> None:
    facade_mod = importlib.import_module(facade_name)
    cells_mod = importlib.import_module(cells_pkg)

    exports = list(getattr(facade_mod, "__all__", ()))
    assert exports, f"{facade_name}.__all__ must be non-empty"
    for sym in exports:
        assert hasattr(facade_mod, sym), f"{facade_name} missing __all__ symbol {sym!r}"
        getattr(facade_mod, sym)

    dir_names = set(dir(facade_mod))
    assert set(exports).issubset(dir_names), f"{facade_name}.__dir__() missing __all__ entries"

    discovered_syms = set(cells_mod.list_exported_symbols())
    assert discovered_syms, f"{cells_pkg}.list_exported_symbols() returned empty"
    assert discovered_syms.issubset(dir_names), (
        f"{facade_name}.__dir__() missing discovered cell symbols: "
        f"{sorted(discovered_syms - dir_names)[:10]}"
    )

    assert cells_mod.get_facade_module() is facade_mod

    missing_attr = "__definitely_missing_v500_symbol__"
    with pytest.raises(AttributeError):
        getattr(facade_mod, missing_attr)


@pytest.mark.parametrize("facade_name,cells_pkg,facade_rel,cells_rel", FACADE_SPECS)
def test_facade_import_isolation(
    facade_name: str, cells_pkg: str, facade_rel: str, cells_rel: str
) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    code = (
        "import importlib, sys; "
        f"mod = importlib.import_module({facade_name!r}); "
        f"cells = importlib.import_module({cells_pkg!r}); "
        "assert mod.__all__; "
        "assert cells.get_facade_module() is mod; "
        "assert all(hasattr(mod, name) for name in mod.__all__); "
        "sys.exit(0)"
    )
    # Run from repo root with -I (isolated mode) and empty PYTHONPATH.
    # Because -I omits CWD from sys.path, verify the package can still be imported
    # when only repo root is explicitly added after startup, with zero repo-internal
    # sys.path mutation side effects.
    isolated_code = (
        "import sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        + code
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", isolated_code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Isolated import failed for {facade_name} (rc={proc.returncode}): "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )


@pytest.mark.parametrize("facade_name,cells_pkg,facade_rel,cells_rel", FACADE_SPECS)
def test_facade_direct_script_without_installed_package(
    facade_name: str, cells_pkg: str, facade_rel: str, cells_rel: str
) -> None:
    # -I hides the checkout from sys.path and -S excludes any installed wheel.
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / facade_rel), "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Direct execution failed for {facade_name}: {proc.stderr}"


def test_sleep_engine_monkeypatch_routes_through_facade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    se = importlib.import_module("fractalpus.consolidation.sleep_engine")
    seen_globs: list[str] = []

    def fake_normalize(pattern: str) -> str:
        seen_globs.append(pattern)
        return "sentinel/same.py"

    monkeypatch.setattr(se, "normalize_glob", fake_normalize)
    assert se.globs_overlap("fractalpus/a.py", "fractalpus/b.py") is True
    assert seen_globs == ["fractalpus/a.py", "fractalpus/b.py"]

    overlap_calls: list[tuple[str, str]] = []

    def fake_overlap(glob_a: str, glob_b: str) -> bool:
        overlap_calls.append((glob_a, glob_b))
        return True

    monkeypatch.setattr(se, "globs_overlap", fake_overlap)
    ok, conflicts = se.verify_lanes_disjoint(
        [
            {"lane_id": "l1", "owned_globs": ["x.py"]},
            {"lane_id": "l2", "owned_globs": ["y.py"]},
        ]
    )
    assert ok is False
    assert len(conflicts) == 1
    assert overlap_calls == [("sentinel/same.py", "sentinel/same.py")]

    monkeypatch.setattr(se, "verify_lanes_disjoint", lambda _lanes: (False, [{"lane_a": "x"}]))
    with pytest.raises(RuntimeError, match="partition_disjoint_lanes"):
        se.partition_disjoint_lanes([{"lane_id": "l1", "priority": "P1", "owned_globs": ["x.py"]}])


def test_sleep_stage1_honors_extended_import_denylist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    se = importlib.import_module("fractalpus.consolidation.sleep_engine")
    row = {"workflow_name": "inspect-status", "commands": [["git", "status"]]}
    (tmp_path / "trajectories.wal.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    def distill() -> dict[str, Any]:
        return se._stage1_trajectory_distillation(tmp_path, dry_run=True, min_motif_occurrences=1)

    # The compiler emits "from typing import Any". Exercise plain imports too.
    assert distill()["shadow_verified_count"] == 1
    assert se._validate_post_wave_script_ast("import typing") == (True, "ok")
    monkeypatch.setattr(se, "_POST_WAVE_FORBIDDEN_IMPORTS", se._POST_WAVE_FORBIDDEN_IMPORTS | {"typing"})

    rejected = distill()
    assert rejected["compiled_skills"] == []
    assert rejected["shadow_verified_count"] == 0
    assert [m["reason"] for m in rejected["rejected_motifs"]] == ["forbidden_import_from: typing"]
    assert se._validate_post_wave_script_ast("import typing") == (False, "forbidden_import: typing")


def test_autophagy_monkeypatch_routes_through_facade(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    autophagy = importlib.import_module("fractalpus.consolidation.autophagy")
    called: list[str] = []

    def fake_cement(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called.append("cement")
        return {"cement_tests": [{"path": "tests/test_sentinel.py", "reason": "patched"}]}

    def fake_drift(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called.append("drift")
        return {"literal_drifts": []}

    def fake_shelfware(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called.append("shelfware")
        return {"borax_shelfware_organs": []}

    def fake_stagnant(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called.append("stagnant")
        return {"stagnant_overlays": [], "stagnant_organs": []}

    fixed_now = datetime(2031, 4, 5, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(autophagy, "detect_cement_tests", fake_cement)
    monkeypatch.setattr(autophagy, "scan_ssot_literal_drift", fake_drift)
    monkeypatch.setattr(autophagy, "detect_borax_shelfware_organs", fake_shelfware)
    monkeypatch.setattr(autophagy, "detect_stagnant_overlays_and_organs", fake_stagnant)
    monkeypatch.setattr(autophagy, "_utc_now", lambda: fixed_now)

    receipt = autophagy.run_autophagy_sweep(
        tmp_path,
        ops_dir=tmp_path / ".ops",
        dry_run=True,
        emit_graveyard=False,
    )
    assert called == ["cement", "drift", "shelfware", "stagnant"]
    assert receipt["entropy_reaper_pr"]["branch_name"] == "refactor/autophagy-20310405"


@pytest.mark.parametrize("override", ["guard_ids", "guard_predicate", "retirement_veto"])
def test_autophagy_sweep_honors_protection_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, override: str
) -> None:
    autophagy = importlib.import_module("fractalpus.consolidation.autophagy")
    history = tmp_path / ".ops" / "consolidation" / "organ_release_history.jsonl"
    history.parent.mkdir(parents=True)
    organ_id = "review_candidate"
    # Qualify for both comparative retirement and legacy release stagnation.
    row = {
        "organ_id": organ_id,
        "invoked": 2,
        "effective": 0,
        "redundant": True,
        "consecutive_non_dominating_releases": 2,
    }
    history.write_text(
        "".join(json.dumps({**row, "wave_id": wave}) + "\n" for wave in ("wave-1", "wave-2")),
        encoding="utf-8",
    )

    def sweep() -> dict[str, Any]:
        return autophagy.run_autophagy_sweep(tmp_path, dry_run=True, emit_graveyard=False)

    baseline = sweep()
    assert baseline["borax_shelfware"]["compost_ids"] == [organ_id]
    assert baseline["stagnant_overlays_and_organs"]["compost_ids"] == [organ_id]

    if override == "guard_ids":
        monkeypatch.setattr(
            autophagy, "PREVENTION_GUARD_ORGAN_IDS", autophagy.PREVENTION_GUARD_ORGAN_IDS | {organ_id}
        )
    elif override == "guard_predicate":
        monkeypatch.setattr(autophagy, "is_prevention_guard", lambda oid, record=None: oid == organ_id)
    else:
        monkeypatch.setattr(
            autophagy, "is_eligible_for_comparative_retirement", lambda **kwargs: (False, "policy_veto")
        )

    receipt = sweep()
    shelfware = receipt["borax_shelfware"]
    assert shelfware["compost_ids"] == []
    assert receipt["stagnant_overlays_and_organs"]["compost_ids"] == []
    if override == "retirement_veto":
        assert shelfware["active_low_effect_ids"] == [organ_id]
        assert shelfware["active_low_effect_organs"][0]["reason"] == "policy_veto"
    else:
        assert organ_id in {guard["organ_id"] for guard in shelfware["protected_prevention_guards"]}


def test_heartbeat_monkeypatch_routes_through_facade(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hb = importlib.import_module("fractalpus.autopilot.heartbeat_supervisor")

    fake_time = SimpleNamespace(
        time=lambda: 1700000000.0,
        gmtime=lambda ts=None: __import__("time").gmtime(ts),
        strftime=__import__("time").strftime,
    )
    monkeypatch.setattr(hb, "time", fake_time)
    assert hb._now_ts() == 1700000000.0
    assert hb._utc_iso() == "2023-11-14T22:13:20Z"

    monkeypatch.setattr(hb, "INACTIVE_CARD_STATUSES", frozenset({"parked_forever"}))
    assert hb._is_card_inactive({"status": "parked_forever"}) is True
    assert hb._is_card_inactive({"status": "done"}) is False

    seen: list[tuple[dict[str, Any], float, float]] = []

    def fake_recent(card: dict[str, Any], *, now_ts: float, recent_minutes: float) -> bool:
        seen.append((card, now_ts, recent_minutes))
        return True

    monkeypatch.setattr(hb, "_worktree_has_recent_unpushed_work", fake_recent)
    assert hb._worktree_has_recent_edits(tmp_path, now=1234.0, grace_sec=1800.0) is True
    assert seen == [({"worktree": tmp_path}, 1234.0, 30.0)]


def test_sleep_engine_behavioral_smoke() -> None:
    se = importlib.import_module("fractalpus.consolidation.sleep_engine")
    assert se.normalize_glob("fractalpus/consolidation/") == "fractalpus/consolidation/**"
    assert se.globs_overlap("fractalpus/a/**", "fractalpus/a/b.py") is True
    assert se.globs_overlap("fractalpus/a/x.py", "fractalpus/b/y.py") is False

    lanes = [
        {"lane_id": "lane-1", "priority": "P1", "owned_globs": ["fractalpus/a/**"]},
        {"lane_id": "lane-2", "priority": "P2", "owned_globs": ["fractalpus/a/file.py"]},
        {"lane_id": "lane-3", "priority": "P2", "owned_globs": ["fractalpus/b/**"]},
    ]
    ok, conflicts = se.verify_lanes_disjoint(lanes[:2])
    assert ok is False
    assert len(conflicts) == 1
    admitted = se.partition_disjoint_lanes(lanes)
    ok_after, conflicts_after = se.verify_lanes_disjoint(admitted)
    assert ok_after is True
    assert conflicts_after == []
    assert {lane["lane_id"] for lane in admitted} == {"lane-1", "lane-3"}


def test_autophagy_behavioral_smoke(tmp_path: Path) -> None:
    autophagy = importlib.import_module("fractalpus.consolidation.autophagy")
    assert autophagy.is_prevention_guard("immutable_rails") is True
    assert autophagy.is_prevention_guard("ordinary_experiment_organ") is False
    assert autophagy.has_observed_benefit({"violations_caught": 2}) is True
    assert autophagy.has_observed_benefit({"violations_caught": 0}) is False

    plan = autophagy.build_entropy_reaper_pr_plan(tmp_path, {}, dry_run=True)
    assert isinstance(plan, dict)
    assert plan["status"] == "clean"
    assert plan["immutable_rails_ok"] is True
    assert plan["branch_name"].startswith("refactor/autophagy-")


def test_heartbeat_behavioral_smoke(tmp_path: Path) -> None:
    hb = importlib.import_module("fractalpus.autopilot.heartbeat_supervisor")
    assert ".." not in hb._safe_inbox_cid("../../evil/../cid")
    assert hb._is_card_inactive({"status": "retired"}) is True
    assert hb._is_card_inactive({"status": "active"}) is False
    assert hb._is_standing_by_or_cos({"role": "chief_of_staff"}) is True

    target = tmp_path / "state" / "hb_smoke.json"
    payload = {"ok": True, "count": 3}
    hb._write_json_atomic(target, payload)
    assert hb._read_json(target, {}) == payload
