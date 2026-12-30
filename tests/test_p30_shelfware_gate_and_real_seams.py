"""Behavioral tests for P30-2: CLI-barrier shelfware gate and real runtime seams."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor
from fractalpus.ghost_hands import runtime as gh_runtime
from fractalpus.smartscripts import dag_executor

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHECKER_PATH = _REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_organ_wiring_p30", _CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_py(root: Path, rel_path: str, content: str) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_runtime_reachable_no_cli_blocks_cli_dispatchers(tmp_path: Path) -> None:
    checker = _load_checker()

    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/ghost_hands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/commands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/autopilot/__init__.py", "")

    _write_py(
        tmp_path,
        "fractalpus/ghost_hands/direct_engine.py",
        "def run_direct() -> bool:\n    return True\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/ghost_hands/cli_only_engine.py",
        "def run_cli_only() -> bool:\n    return True\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/ghost_hands/script_cli_only.py",
        "def run_script_cli_only() -> bool:\n    return True\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/commands/foo_cmd.py",
        "from fractalpus.ghost_hands.cli_only_engine import run_cli_only\n\n"
        "def dispatch() -> bool:\n    return run_cli_only()\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/cli.py",
        "from fractalpus.commands.foo_cmd import dispatch\n\n"
        "def main() -> bool:\n    return dispatch()\n",
    )
    _write_py(
        tmp_path,
        "scripts/fractalpus_cli.py",
        "from fractalpus.ghost_hands.script_cli_only import run_script_cli_only\n\n"
        "def main() -> bool:\n    return run_script_cli_only()\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/autopilot/daemon_supervisor.py",
        "from fractalpus.cli import main as cli_main\n"
        "from fractalpus.ghost_hands.direct_engine import run_direct\n"
        "from scripts.fractalpus_cli import main as script_cli_main\n\n"
        "def run() -> bool:\n"
        "    return bool(run_direct() and cli_main() and script_cli_main())\n",
    )

    py_graph = checker._build_python_graph(tmp_path)
    reachable = py_graph["reachable_from"]
    no_cli = py_graph["runtime_reachable_no_cli"]

    assert "fractalpus.ghost_hands.direct_engine" in no_cli
    assert "fractalpus.ghost_hands.cli_only_engine" in reachable
    assert "fractalpus.ghost_hands.cli_only_engine" not in no_cli
    assert "fractalpus.ghost_hands.script_cli_only" in reachable
    assert "fractalpus.ghost_hands.script_cli_only" not in no_cli


def test_is_cli_shelfware_candidate_covers_required_packages() -> None:
    checker = _load_checker()

    assert checker._is_cli_shelfware_candidate("fractalpus/ghost_hands/live_fleet_scheduler.py")
    assert checker._is_cli_shelfware_candidate("fractalpus/upgrade_cells/fleet_upgrade_convergence.py")
    assert checker._is_cli_shelfware_candidate("fractalpus/quality/some_gate.py")

    assert not checker._is_cli_shelfware_candidate("fractalpus/ghost_hands/__init__.py")
    assert not checker._is_cli_shelfware_candidate("fractalpus/upgrade_cells/__init__.py")
    assert not checker._is_cli_shelfware_candidate("fractalpus/quality/__init__.py")


def test_phase_27_28_engines_wired_into_real_seams() -> None:
    ghost_hands_engines = (
        "fractalpus.ghost_hands.live_fleet_scheduler",
        "fractalpus.ghost_hands.fabric_four_axis_proof",
        "fractalpus.ghost_hands.live_headroom_controller",
        "fractalpus.ghost_hands.continuous_purity_monitor",
        "fractalpus.ghost_hands.founder_showcase_orchestrator",
    )
    for organ_id in ghost_hands_engines:
        assert organ_id in gh_runtime.WIRED_ORGAN_IDS

    assert callable(gh_runtime.probe_host_headroom)
    assert callable(gh_runtime.run_four_axis_proof)
    assert callable(gh_runtime.sample_live_telemetry)
    assert callable(gh_runtime.run_founder_showcase)
    assert callable(gh_runtime.ContinuousPurityMonitor)
    assert callable(gh_runtime.LiveFleetScheduler)
    assert callable(gh_runtime.LiveHeadroomController)

    assert callable(daemon_supervisor.verify_fleet_convergence)
    assert callable(dag_executor.measure_compounding_delta)


def test_tick_organ_wiring_live_mode_and_offline_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = object.__new__(daemon_supervisor.AutopilotDaemonSupervisor)
    supervisor.repo_dir = tmp_path

    dry_res = supervisor._run_tick_organ_wiring(dry_run=True)
    assert dry_res.get("dry_run") is True

    captured: list[dict[str, Any]] = []

    def _fake_tick_wiring(repo_dir: Path, **kwargs: Any) -> dict[str, Any]:
        captured.append({"repo_dir": repo_dir, **kwargs})
        return {
            "execution_mode": "live" if kwargs.get("live") else "dry_run",
            "s2_floor_arbitrage": {"dispatches": []},
            "smartscript_auto_heal": {"detected_skills": [], "outcomes": []},
        }

    def _fake_fleet_convergence(**kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "repos": [str(r) for r in kwargs.get("repos", [])]}

    monkeypatch.setattr(daemon_supervisor, "run_autopilot_tick_wiring", _fake_tick_wiring)
    monkeypatch.setattr(daemon_supervisor, "verify_fleet_convergence", _fake_fleet_convergence)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-placeholder")
    live_res = supervisor._run_tick_organ_wiring(dry_run=False)
    assert live_res.get("execution_mode") != "unit_local"
    assert len(captured) == 1
    assert captured[0].get("live") is True
    assert callable(captured[0].get("executor"))

    captured.clear()
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    offline_res = supervisor._run_tick_organ_wiring(dry_run=False)
    assert offline_res.get("execution_mode") != "unit_local"
    assert len(captured) == 1
    assert not captured[0].get("live")
