"""Behavioral regression tests for E2 clamps, scar harvester, thin shims, and ci_local."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(REPO_ROOT))


def _load_script_module(module_name: str, rel_path: str) -> Any:
    script_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None, f"Failed to load {script_path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. ts_01: fractalpus/jev_triage_reflex.py (window_size no longer clamped to 3)
# ---------------------------------------------------------------------------


def test_ts01_mine_smartscript_candidates_honors_window_size(tmp_path: Path) -> None:
    from fractalpus.jev_triage_reflex import mine_smartscript_candidates

    traces_file = tmp_path / "cognitive_traces.jsonl"
    cycle = [
        {"command": "git status"},
        {"command": "pytest -q"},
        {"command": "ruff check ."},
        {"command": "git diff"},
    ]
    rows = cycle * 4
    traces_file.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )

    candidates_w2 = mine_smartscript_candidates(
        traces_file,
        min_repeats=3,
        window_size=2,
    )
    assert candidates_w2, "Expected repeated 1..2-step candidates"
    assert all(len(c.sequence) <= 2 for c in candidates_w2)
    assert not any(len(c.sequence) == 3 for c in candidates_w2)

    candidates_w4 = mine_smartscript_candidates(
        traces_file,
        min_repeats=3,
        window_size=4,
    )
    assert any(len(c.sequence) == 4 for c in candidates_w4), (
        "Expected 4-step candidate when window_size=4 (degenerate 3-clamp must be gone)"
    )


# ---------------------------------------------------------------------------
# 2. ts_02: fractalpus/doctor.py (no artificial 6-worker cap)
# ---------------------------------------------------------------------------


def test_ts02_doctor_worker_sizing_exceeds_six_on_multicore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import doctor

    monkeypatch.setattr(os, "cpu_count", lambda: 16)

    recorded_workers: list[int | None] = []

    class RecordingExecutor(RealThreadPoolExecutor):
        def __init__(self, max_workers: int | None = None, *args: Any, **kwargs: Any) -> None:
            recorded_workers.append(max_workers)
            super().__init__(max_workers=max_workers, *args, **kwargs)

    monkeypatch.setattr(doctor, "ThreadPoolExecutor", RecordingExecutor)

    report = doctor.run_doctor(repo_root=tmp_path)
    assert len(report["checks"]) == len(doctor.CHECK_IDS)
    assert recorded_workers, "Expected ThreadPoolExecutor to be invoked"
    assert recorded_workers[0] is not None and recorded_workers[0] > 6


# ---------------------------------------------------------------------------
# 3. ts_04: fractalpus/live_probes.py (DEFAULT_MAX_WORKERS unclamped)
# ---------------------------------------------------------------------------


def test_ts04_live_probes_default_max_workers_unclamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import live_probes

    try:
        monkeypatch.setattr(os, "cpu_count", lambda: 16)
        reloaded = importlib.reload(live_probes)
        assert reloaded.DEFAULT_MAX_WORKERS == 16

        result = reloaded.run_live_probes(skip_live=True, max_workers=32)
        assert isinstance(result, dict)
        assert "probes" in result
    finally:
        monkeypatch.undo()
        importlib.reload(live_probes)


# ---------------------------------------------------------------------------
# 4. ts_06: scripts/jev_tile_search.py (unclamped workers + Retry-After pacer)
# ---------------------------------------------------------------------------


def test_ts06_jev_tile_search_worker_resolution_and_pacer() -> None:
    mod = _load_script_module("test_e2_jev_tile_search", "scripts/jev_tile_search.py")

    budget = mod.SearchBudget(max_requests=20)
    assert mod._resolve_max_workers(12, budget) == 12

    budget_override = mod.SearchBudget(max_requests=20, max_workers=10)
    assert mod._resolve_max_workers(12, budget_override) == 10
    assert mod._resolve_max_workers(12, budget, max_workers=10) == 10

    is_429, retry_s = mod._extract_retry_after_seconds(
        SimpleNamespace(http_status=429, retry_after_s=0.05)
    )
    assert is_429 is True
    assert retry_s == pytest.approx(0.05)

    is_429_text, retry_none = mod._extract_retry_after_seconds(
        SimpleNamespace(fallback_reason="http_429_rate_limit")
    )
    assert is_429_text is True
    assert retry_none is None

    is_ok, retry_ok = mod._extract_retry_after_seconds(
        SimpleNamespace(http_status=200, fallback_reason="")
    )
    assert is_ok is False
    assert retry_ok is None

    pacer = mod._RetryAfterPacer()
    t0 = time.monotonic()
    pacer.note_retry_after(0.01)
    assert pacer.wait_if_needed() is True
    assert time.monotonic() - t0 >= 0.005

    pacer.note_retry_after(5.0)
    short_deadline = time.monotonic() + 0.005
    assert pacer.wait_if_needed(deadline_mono=short_deadline) is False


# ---------------------------------------------------------------------------
# 5. ts_07: fractalpus/portal_composer.py (--reflex no longer clamped at 3)
# ---------------------------------------------------------------------------


def test_ts07_portal_composer_reflex_respects_max_combos_above_three(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus import portal_composer

    rc = portal_composer.main(
        [
            "--repo",
            str(REPO_ROOT),
            "--reflex",
            "--max-combos",
            "5",
            "--max-chars",
            "8000",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    combos = payload.get("portal_combos", [])
    assert len(combos) > 3, f"Expected > 3 portal_combos, got {len(combos)}"


# ---------------------------------------------------------------------------
# 6. ts_14: scripts/scar_harvester.py (runnable regression contract, no skip/TODO/assert False)
# ---------------------------------------------------------------------------


def test_ts14_scar_harvester_generates_runnable_regression_test(tmp_path: Path) -> None:
    mod = _load_script_module("test_e2_scar_harvester", "scripts/scar_harvester.py")

    scar_id = "a1b2c3d4e5f60123"
    synthetic_record = {
        "id": scar_id,
        "status": "open",
        "severity": "P1",
        "category": "concurrency",
        "source_pr": "#999",
        "title": "Synthetic worker clamp regression",
        "counterexample": "window_size=4 was clamped to 3",
        "expected_behavior": "window_size=4 mines 4-step sequences",
        "affected_paths": ["fractalpus/jev_triage_reflex.py"],
        "confidence": 0.95,
    }

    plan = mod.build_draft_actions_plan([synthetic_record], dry_run=True)
    assert mod.validate_draft_actions_plan(plan) == []
    actions = plan["actions"]
    assert len(actions) == 1

    stub_code = actions[0]["pytest_stub"]
    assert "@pytest.mark.skip" not in stub_code
    assert "TODO: implement regression" not in stub_code

    tree = ast.parse(stub_code)
    assert not mod._has_pytest_mark_skip(tree)
    assert not mod._has_unconditional_assert_false(tree)

    generated_file = tmp_path / f"test_scar_{scar_id}.py"
    generated_file.write_text(stub_code, encoding="utf-8")

    spec = importlib.util.spec_from_file_location("generated_scar_test", generated_file)
    assert spec is not None and spec.loader is not None
    gen_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_mod)

    test_fn = getattr(gen_mod, f"test_scar_{scar_id}_regression_contract")
    test_fn()


# ---------------------------------------------------------------------------
# 7. sk_15: thin CLI shims (<= 15 lines, --help exits 0) + memory_rollup import
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "scripts/jev_triage_reflex.py",
        "scripts/shift_compactor.py",
        "scripts/auto_pr_visual_reflex.py",
    ],
)
def test_sk15_thin_shims_are_concise_and_cli_runnable(rel_path: str) -> None:
    shim_path = REPO_ROOT / rel_path
    lines = shim_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 15, f"{rel_path} has {len(lines)} lines (expected <= 15)"

    proc = subprocess.run(
        [sys.executable, str(shim_path), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"{rel_path} --help failed: {proc.stderr}"


def test_sk15_memory_rollup_imports_cleanly() -> None:
    mod = importlib.import_module("fractalpus.memory_rollup")
    assert mod is not None


# ---------------------------------------------------------------------------
# 8. ci_local.py: filters non-existent targets & drops deleted test reference
# ---------------------------------------------------------------------------


def test_ci_local_filters_nonexistent_targets_and_drops_deleted_test(tmp_path: Path) -> None:
    from fractalpus import ci_local

    existing = tmp_path / "tests" / "test_real.py"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("def test_ok(): assert True\n", encoding="utf-8")

    filtered = ci_local._filter_existing_targets(
        tmp_path,
        [
            "tests/test_real.py",
            "tests/test_does_not_exist.py",
            "tests/test_real.py",
        ],
    )
    assert filtered == ["tests/test_real.py"]

    ci_local_source = (REPO_ROOT / "fractalpus" / "ci_local.py").read_text(encoding="utf-8")
    assert "test_research_and_planning.py" not in ci_local_source
    for rel_test in ci_local.PCP_REGRESSION_TESTS:
        assert (REPO_ROOT / rel_test).is_file(), f"Missing PCP regression test: {rel_test}"


def test_ci_local_includes_tdd_slop_guard_step() -> None:
    from fractalpus import ci_local

    steps = ci_local.build_pre_pr_parity_steps(
        REPO_ROOT,
        ["tests/test_exorcism_e2_clamps_and_scars.py"],
    )
    assert any(step["name"] == "tdd_slop_guard" for step in steps)
