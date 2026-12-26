"""Real behavioral tests for Rev-51 Lane 5 unified epistemic runtime wiring."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from fractalpus import ci_local
from fractalpus import commands as cli_commands
import fractalpus.epistemic as epistemic
from fractalpus.epistemic.capability_radar import (
    ActiveLaneContext,
    CapabilityBroadcastCard,
    CapabilityRadar,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_session_start_module():
    path = REPO_ROOT / "hooks" / "session_start.py"
    spec = importlib.util.spec_from_file_location("test_session_start_r51_5", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_minimal_ops_workspace(root: Path) -> Path:
    ops = root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    mission = {
        "schema_version": "1.0",
        "status": "active",
        "scope_repo": str(root.resolve()),
        "superseded_by": None,
        "revision": 1,
        "authorized_by": "test",
        "updated_utc": "2026-12-26T00:00:00Z",
    }
    (ops / "MISSION.json").write_text(json.dumps(mission), encoding="utf-8")
    (ops / "CURRENT.md").write_text("# Active Mission\nTest mission board.\n", encoding="utf-8")
    return ops


def test_unified_epistemic_package_exports_all_submodules_and_symbols() -> None:
    expected_submodules = (
        "arrival_tablets",
        "null_work_probe",
        "reopen_triggers",
        "capability_radar",
        "p3_trial_harness",
        "gen_crucible",
        "policy_tournament",
    )
    for sub in expected_submodules:
        mod = getattr(epistemic, sub)
        assert mod.__name__ == f"fractalpus.epistemic.{sub}"

    expected_symbols = (
        "ArrivalTablet",
        "FalsificationDiff",
        "TabletSuiteReport",
        "run_arrival_tablets",
        "probe_custom_runtime",
        "run_null_work_probe",
        "ReopenCondition",
        "ReopenTrigger",
        "ReopenTriggerRegistry",
        "CapabilityBroadcastCard",
        "CapabilityRadar",
        "ActiveLaneContext",
        "RadarPing",
        "P3TrialHarness",
        "P3Verdict",
        "FiveArmCrucibleRunner",
        "JudgeQualifier",
        "LostCivCrucible",
        "NicheArchive",
        "Step8AblationEvaluator",
        "SpeculativePolicyReplayEngine",
        "FlatLeaseDAGPolicy",
        "BlindDecompProtocol",
        "BeliefExtinctionTracker",
        "evaluate_flat_lease_challenge",
    )
    for sym in expected_symbols:
        assert getattr(epistemic, sym) is not None
        assert sym in epistemic.__all__

    with pytest.raises(AttributeError):
        _ = epistemic.nonexistent_epistemic_symbol


def test_session_start_turn0_epistemic_hint_silent_when_clean_and_fast(tmp_path: Path) -> None:
    ss = _load_session_start_module()
    _init_minimal_ops_workspace(tmp_path)

    # Empty temp workspace has no hot-path files and no radar/active_lane files.
    assert ss.build_epistemic_turn0_hint(tmp_path) == ""

    # Clean real repository produces zero false alerts and warm execution stays <5ms.
    _ = ss.build_epistemic_turn0_hint(REPO_ROOT, budget_ms=250.0)
    t0 = time.perf_counter()
    hint_repo = ss.build_epistemic_turn0_hint(REPO_ROOT, budget_ms=50.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hint_repo == ""
    assert elapsed_ms < 25.0  # generous CI ceiling; local warm is ~1.5ms


def test_session_start_turn0_epistemic_hint_emits_radar_ping_only_for_matching_lane(
    tmp_path: Path,
) -> None:
    ss = _load_session_start_module()
    ops = _init_minimal_ops_workspace(tmp_path)

    radar = CapabilityRadar(ops / "capability_radar.jsonl")
    radar.publish(
        CapabilityBroadcastCard(
            capability_id="null-work-gate-v1",
            measured_latency_ms=1.25,
            entry_command="fractalpus epistemic null-work --strict",
            affected_domains=("smartscripts",),
            supersedes=("manual-dry-run-check",),
            affected_globs=("fractalpus/smartscripts/*.py",),
            abstraction_tags=("capability_ledger",),
        )
    )

    # Unrelated lane receives zero spam.
    unrelated = ss.build_epistemic_turn0_hint(
        tmp_path,
        budget_ms=200.0,
        lane_context={
            "lane_id": "docs-lane",
            "open_files": ["README.md"],
            "open_domains": ["docs"],
        },
    )
    assert unrelated == ""

    # Matching lane receives concise [EPISTEMIC-RADAR] ping via active_lane.json.
    (ops / "active_lane.json").write_text(
        json.dumps(
            {
                "lane_id": "smartscripts-lane",
                "open_files": ["fractalpus/smartscripts/runtime.py"],
                "open_domains": ["smartscripts"],
            }
        ),
        encoding="utf-8",
    )
    matched = ss.build_epistemic_turn0_hint(tmp_path, budget_ms=200.0)
    assert "[EPISTEMIC-RADAR]" in matched
    assert "null-work-gate-v1" in matched

    # Full SessionStart injection includes the hint when active.
    resp = ss.build_session_injection({"cwd": str(tmp_path)})
    sys_msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[EPISTEMIC-RADAR]" in sys_msg
    assert "null-work-gate-v1" in sys_msg


def test_session_start_turn0_epistemic_hint_emits_falsification_diff_and_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ss = _load_session_start_module()
    _init_minimal_ops_workspace(tmp_path)

    fake_diff = SimpleNamespace(
        tablet_id="T-P0-FAKE-TEST",
        verdict="FALSIFIED",
        falsifies_assumption="dry-run never credits effective savings",
    )
    fake_report = SimpleNamespace(checked=1, diffs=[fake_diff])
    fake_mod = SimpleNamespace(run_arrival_tablets=lambda _root: fake_report)
    monkeypatch.setitem(sys.modules, "fractalpus.epistemic.arrival_tablets", fake_mod)

    hint = ss.build_epistemic_turn0_hint(tmp_path, budget_ms=200.0)
    assert "[EPISTEMIC-TABLET]" in hint
    assert "T-P0-FAKE-TEST" in hint
    assert "FALSIFIED" in hint

    # Fail-open when arrival_tablets raises at runtime.
    def _boom(_root):
        raise RuntimeError("simulated probe failure")

    monkeypatch.setitem(
        sys.modules,
        "fractalpus.epistemic.arrival_tablets",
        SimpleNamespace(run_arrival_tablets=_boom),
    )
    assert ss.build_epistemic_turn0_hint(tmp_path, budget_ms=200.0) == ""

    # Fail-open when fractalpus.epistemic is absent (setting sys.modules entry to None triggers ImportError).
    monkeypatch.setitem(sys.modules, "fractalpus.epistemic.arrival_tablets", None)
    assert ss.build_epistemic_turn0_hint(tmp_path, budget_ms=200.0) == ""


def test_session_start_isolated_python_self_test_passes() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-I", "hooks/session_start.py", "--self-test"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "PASS:" in proc.stdout


def test_ci_local_runs_null_work_probe_before_pytest(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()

    fast_steps = ci_local.build_fast_gate_steps(tmp_path, ["tests"])
    fast_names = [s["name"] for s in fast_steps]
    assert "null_work_probe" in fast_names
    assert fast_names.index("null_work_probe") < fast_names.index("pytest")

    parity_steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests"])
    parity_names = [s["name"] for s in parity_steps]
    assert "null_work_probe" in parity_names
    assert parity_names.index("null_work_probe") < parity_names.index("pytest")

    probe_step = next(s for s in parity_steps if s["name"] == "null_work_probe")
    proc = subprocess.run(
        probe_step["command"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["verdict"] == "CONFIRMED"


def test_epistemic_cli_cell_discovery_help_and_live_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = cli_commands.get_command_spec("epistemic")
    assert spec is not None
    assert spec.passthrough is True
    assert spec.dispatch is not None

    subcommands = (
        "tablets",
        "null-work",
        "radar",
        "reopen",
        "p3",
        "crucible",
        "tournament",
        "extinction",
    )
    assert spec.dispatch(["--help"]) == 0
    root_help = capsys.readouterr().out
    for sub in subcommands:
        assert sub in root_help

    for sub in subcommands:
        with pytest.raises(SystemExit) as exc_info:
            spec.dispatch([sub, "--help"])
        assert exc_info.value.code == 0
        capsys.readouterr()

    # Live JSON execution across every subcommand.
    assert spec.dispatch(["tablets", "--repo-root", str(REPO_ROOT), "--strict", "--json"]) == 0
    tablets_data = json.loads(capsys.readouterr().out)
    assert tablets_data["verdict"] == "CONFIRMED"

    assert spec.dispatch(["null-work", "--strict", "--json"]) == 0
    nw_data = json.loads(capsys.readouterr().out)
    assert nw_data["verdict"] == "CONFIRMED"

    assert spec.dispatch(["radar", "probe", "--json"]) == 0
    radar_data = json.loads(capsys.readouterr().out)
    assert radar_data["passed"] is True
    assert radar_data["effective_count"] == 0

    radar_store = tmp_path / "radar.jsonl"
    CapabilityRadar(radar_store).publish(
        CapabilityBroadcastCard(
            capability_id="cli-cap-1",
            measured_latency_ms=0.8,
            entry_command="fractalpus epistemic tablets",
            affected_domains=("epistemic",),
            supersedes=(),
        )
    )
    assert (
        spec.dispatch(
            ["radar", "match", "--store", str(radar_store), "--domain", "epistemic", "--json"]
        )
        == 0
    )
    match_data = json.loads(capsys.readouterr().out)
    assert len(match_data["pings"]) == 1

    assert spec.dispatch(["reopen", "probe", "--json"]) == 0
    reopen_data = json.loads(capsys.readouterr().out)
    assert reopen_data["passed"] is True

    assert spec.dispatch(["p3", "probe", "--json"]) == 0
    p3_probe_data = json.loads(capsys.readouterr().out)
    assert p3_probe_data["passed"] is True

    assert spec.dispatch(["p3", "evaluate", "--ledger", str(tmp_path / "p3.jsonl"), "--json"]) == 0
    p3_eval_data = json.loads(capsys.readouterr().out)
    assert p3_eval_data["verdict"] == "UNDERPOWERED"

    assert spec.dispatch(["crucible", "calibrate", "--json"]) == 0
    crucible_data = json.loads(capsys.readouterr().out)
    assert crucible_data["qualified"] is True

    assert spec.dispatch(["tournament", "status", "--json"]) == 0
    t_status = json.loads(capsys.readouterr().out)
    assert "event_replay" in t_status["modules"]

    assert spec.dispatch(["tournament", "replay", "--json"]) == 0
    t_replay = json.loads(capsys.readouterr().out)
    assert isinstance(t_replay, dict)

    assert spec.dispatch(["extinction", "evaluate", "--json"]) == 0
    ext_data = json.loads(capsys.readouterr().out)
    assert isinstance(ext_data, dict)
