"""Unit and integration tests for the proprioception autopilot subsystem and CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.subsystems import discover_autopilot_subsystems
from fractalpus.autopilot.subsystems.proprioception import (
    LATEST_REL_PATH,
    load_latest_proprioception,
    run_proprioception,
)
from fractalpus.commands import get_command_spec
from fractalpus.commands.proprioception_cmd import cmd_proprioception, register_parser


def _parse_cli_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    return parser.parse_args(argv)


def _install_fake_proprioception_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    probe_fn: Any,
    critic_fn: Any,
    reflexes_fn: Any,
) -> None:
    pkg = types.ModuleType("fractalpus.autopilot.proprioception")
    pkg.__path__ = []  # type: ignore[attr-defined]

    probes_mod = types.ModuleType("fractalpus.autopilot.proprioception.probes")
    probes_mod.collect_proprioception_snapshot = probe_fn  # type: ignore[attr-defined]

    critic_mod = types.ModuleType("fractalpus.autopilot.proprioception.critic")
    critic_mod.evaluate_proprioception = critic_fn  # type: ignore[attr-defined]

    reflexes_mod = types.ModuleType("fractalpus.autopilot.proprioception.reflexes")
    reflexes_mod.execute_reflexes = reflexes_fn  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.proprioception", pkg)
    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.proprioception.probes", probes_mod)
    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.proprioception.critic", critic_mod)
    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.proprioception.reflexes", reflexes_mod)


def _block_proprioception_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod_name in (
        "fractalpus.autopilot.proprioception.probes",
        "fractalpus.autopilot.proprioception.critic",
        "fractalpus.autopilot.proprioception.reflexes",
    ):
        monkeypatch.setitem(sys.modules, mod_name, None)  # type: ignore[arg-type]


def test_discover_autopilot_subsystems_finds_proprioception() -> None:
    subsystems = discover_autopilot_subsystems()
    assert "proprioception" in subsystems
    spec = subsystems["proprioception"]
    assert spec["name"] == "proprioception"
    assert spec["cadence_sec"] == 60.0
    assert spec["timeout_sec"] == 25.0
    assert callable(spec["run"])


def test_run_proprioception_waiting_for_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _block_proprioception_deps(monkeypatch)

    receipt = run_proprioception(tmp_path)

    assert receipt["status"] == "waiting_for_dependencies"
    assert receipt["classification"] == "waiting_for_dependencies"
    assert receipt["probe_elapsed_ms"] == 0.0
    assert receipt["founder_interventions_per_shift"] is None
    assert receipt["signals_count"] == 0
    assert receipt["actions_taken"] == []
    assert receipt["latencies"] == {}
    assert isinstance(receipt["missing_dependencies"], list)
    assert len(receipt["missing_dependencies"]) >= 1

    latest_path = tmp_path / LATEST_REL_PATH
    assert latest_path.is_file()
    persisted = json.loads(latest_path.read_text(encoding="utf-8"))
    assert persisted == receipt
    assert load_latest_proprioception(tmp_path) == receipt


def test_run_proprioception_pipeline_default_and_dry_run_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_probe(repo_root: Path, config: Any = None) -> dict[str, Any]:
        calls.append({"stage": "probe", "repo_root": Path(repo_root), "config": config})
        return {
            "signals_count": 3,
            "latencies": {
                "bus_launch": {"p50_ms": 120.0, "p95_ms": 240.0},
                "bus_retire": {"p50_ms": 80.0, "p95_ms": 160.0},
                "autopilot": {"p50_ms": 45.0, "p95_ms": 95.0},
                "doctor": {"p50_ms": 300.0, "p95_ms": 410.0},
            },
        }

    def fake_critic(snapshot: dict[str, Any], config: Any = None) -> dict[str, Any]:
        calls.append({"stage": "critic", "snapshot": snapshot, "config": config})
        return {
            "classification": "degraded",
            "founder_interventions_per_shift": 0,
            "signals_count": snapshot["signals_count"],
            "latencies": snapshot["latencies"],
        }

    def fake_reflexes(
        verdict: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        repo_root: Path,
        dry_run: bool,
    ) -> dict[str, Any]:
        calls.append(
            {
                "stage": "reflexes",
                "verdict": verdict,
                "snapshot": snapshot,
                "repo_root": Path(repo_root),
                "dry_run": dry_run,
            }
        )
        return {
            "actions_taken": ["bus tidy --dry-run"] if dry_run else ["bus tidy"],
        }

    _install_fake_proprioception_pipeline(
        monkeypatch,
        probe_fn=fake_probe,
        critic_fn=fake_critic,
        reflexes_fn=fake_reflexes,
    )

    # Default in subsystem is dry_run=False.
    receipt_live = run_proprioception(tmp_path)
    assert receipt_live["status"] == "ok"
    assert receipt_live["dry_run"] is False
    assert receipt_live["classification"] == "degraded"
    assert receipt_live["founder_interventions_per_shift"] == 0
    assert receipt_live["signals_count"] == 3
    assert receipt_live["actions_taken"] == ["bus tidy"]
    assert receipt_live["latencies"]["bus_launch"] == {"p50_ms": 120.0, "p95_ms": 240.0}
    assert isinstance(receipt_live["probe_elapsed_ms"], float)
    assert receipt_live["probe_elapsed_ms"] >= 0.0
    assert calls[0]["stage"] == "probe"
    assert calls[0]["repo_root"] == tmp_path
    assert calls[1]["stage"] == "critic"
    assert calls[1]["snapshot"]["signals_count"] == 3
    assert calls[2]["stage"] == "reflexes"
    assert calls[2]["dry_run"] is False

    persisted = json.loads((tmp_path / LATEST_REL_PATH).read_text(encoding="utf-8"))
    assert persisted == receipt_live

    # Overridable via config={"dry_run": True}.
    calls.clear()
    receipt_cfg_dry = run_proprioception(tmp_path, config={"dry_run": True})
    assert receipt_cfg_dry["dry_run"] is True
    assert receipt_cfg_dry["actions_taken"] == ["bus tidy --dry-run"]
    assert calls[2]["dry_run"] is True

    # Overridable via explicit kwarg dry_run=True.
    calls.clear()
    receipt_kw_dry = run_proprioception(tmp_path, config={"dry_run": False}, dry_run=True)
    assert receipt_kw_dry["dry_run"] is True
    assert receipt_kw_dry["actions_taken"] == ["bus tidy --dry-run"]
    assert calls[2]["dry_run"] is True


def test_run_proprioception_probe_exception_returns_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom_probe(repo_root: Path, config: Any = None) -> dict[str, Any]:
        raise RuntimeError(f"probe exploded for {repo_root.name}")

    _install_fake_proprioception_pipeline(
        monkeypatch,
        probe_fn=boom_probe,
        critic_fn=lambda snapshot, config=None: {},
        reflexes_fn=lambda verdict, snapshot, repo_root, dry_run: [],
    )

    receipt = run_proprioception(tmp_path)
    assert receipt["status"] == "error"
    assert receipt["classification"] == "error"
    assert "RuntimeError" in receipt["error"]
    assert "probe exploded" in receipt["error"]

    persisted = json.loads((tmp_path / LATEST_REL_PATH).read_text(encoding="utf-8"))
    assert persisted["status"] == "error"


def test_get_command_spec_discovers_proprioception() -> None:
    spec = get_command_spec("proprioception")
    assert spec is not None
    assert spec.name == "proprioception"
    assert spec.group == "autopilot"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_cli_json_fresh_and_existing_latest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_proprioception_deps(monkeypatch)

    # Fresh repo without latest file runs dry-run cycle and emits JSON.
    args_fresh = _parse_cli_args(["proprioception", "--repo", str(tmp_path), "--json"])
    rc_fresh = cmd_proprioception(args_fresh)
    assert rc_fresh == 0
    payload_fresh = json.loads(capsys.readouterr().out)
    assert payload_fresh["status"] == "waiting_for_dependencies"
    assert payload_fresh["dry_run"] is True

    # Existing latest file is read without re-running probes.
    stored = {
        "status": "ok",
        "classification": "healthy",
        "probe_elapsed_ms": 14.5,
        "founder_interventions_per_shift": 0,
        "signals_count": 2,
        "actions_taken": [],
        "latencies": {"autopilot": {"p50_ms": 10.0, "p95_ms": 20.0}},
        "timestamp_utc": "2026-12-28T00:00:00Z",
    }
    latest_path = tmp_path / LATEST_REL_PATH
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.write_text(json.dumps(stored), encoding="utf-8")

    args_existing = _parse_cli_args(["proprioception", "--repo", str(tmp_path), "--json"])
    rc_existing = cmd_proprioception(args_existing)
    assert rc_existing == 0
    payload_existing = json.loads(capsys.readouterr().out)
    assert payload_existing == stored


def test_cli_run_once_dry_run_apply_and_heal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_dry_runs: list[bool | None] = []

    def fake_reflexes(
        verdict: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        repo_root: Path,
        dry_run: bool,
    ) -> dict[str, Any]:
        seen_dry_runs.append(dry_run)
        return {"actions_taken": ["dry"] if dry_run else ["applied"]}

    _install_fake_proprioception_pipeline(
        monkeypatch,
        probe_fn=lambda repo_root, config=None: {"signals_count": 1, "latencies": {}},
        critic_fn=lambda snapshot, config=None: {
            "classification": "healthy",
            "founder_interventions_per_shift": 0,
            "signals_count": 1,
            "latencies": {},
        },
        reflexes_fn=fake_reflexes,
    )

    rc_dry = cmd_proprioception(
        _parse_cli_args(["proprioception", "--repo", str(tmp_path), "--run-once", "--json"])
    )
    assert rc_dry == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    rc_apply = cmd_proprioception(
        _parse_cli_args(
            ["proprioception", "--repo", str(tmp_path), "--run-once", "--apply", "--json"]
        )
    )
    assert rc_apply == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is False

    rc_heal = cmd_proprioception(
        _parse_cli_args(
            ["proprioception", "--repo", str(tmp_path), "--run-once", "--heal", "--json"]
        )
    )
    assert rc_heal == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is False

    assert seen_dry_runs == [True, False, False]


def test_cli_kpi_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stored = {
        "status": "ok",
        "classification": "healthy",
        "probe_elapsed_ms": 22.25,
        "founder_interventions_per_shift": 0,
        "signals_count": 4,
        "actions_taken": [],
        "latencies": {
            "bus_launch": {"p50_ms": 110.0, "p95_ms": 220.0},
            "bus_retire": {"p50_ms": 50.0, "p95_ms": 90.0},
            "autopilot": {"p50_ms": 15.0, "p95_ms": 30.0},
            "doctor": {"p50_ms": 200.0, "p95_ms": 350.0},
        },
        "timestamp_utc": "2026-12-28T00:00:00Z",
    }
    latest_path = tmp_path / LATEST_REL_PATH
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.write_text(json.dumps(stored), encoding="utf-8")

    rc_json = cmd_proprioception(
        _parse_cli_args(["proprioception", "--repo", str(tmp_path), "--kpi", "--json"])
    )
    assert rc_json == 0
    kpi = json.loads(capsys.readouterr().out)
    assert kpi["founder_interventions_per_shift"] == 0
    assert kpi["target_founder_interventions_per_shift"] == 0
    assert kpi["org_health"] == "healthy"
    assert kpi["latencies"] == stored["latencies"]

    rc_text = cmd_proprioception(
        _parse_cli_args(["proprioception", "--repo", str(tmp_path), "--kpi"])
    )
    assert rc_text == 0
    out = capsys.readouterr().out
    assert "founder_interventions_per_shift" in out
    assert "org_health: healthy" in out
    assert "bus launch:" in out
    assert "bus retire:" in out
    assert "autopilot:" in out
    assert "doctor:" in out


def test_cli_subprocess_smoke(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "proprioception", "--repo", str(tmp_path), "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["status"] in {"ok", "waiting_for_dependencies"}
    assert "classification" in payload
    assert "latencies" in payload


def test_run_proprioception_real_pipeline_end_to_end(tmp_path: Path) -> None:
    """Exercise the real probes + critic + reflexes modules together without mocking entrypoints."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    telemetry_path = ops_dir / "bus_telemetry.jsonl"
    telemetry_path.write_text(
        json.dumps(
            {
                "operation": "bus launch",
                "duration_ms": 142.5,
                "timestamp_utc": "2026-12-28T12:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    receipt = run_proprioception(tmp_path, dry_run=True)

    assert receipt["status"] == "ok"
    assert "missing_dependencies" not in receipt
    assert receipt["classification"] in {"healthy", "drift_warning", "critical_org_failure"}
    assert receipt["health_state"] == receipt["classification"]
    assert isinstance(receipt["probe_elapsed_ms"], float)
    assert receipt["probe_elapsed_ms"] > 0.0
    assert isinstance(receipt["founder_interventions_per_shift"], int)
    assert receipt["signals_count"] >= 1
    assert isinstance(receipt["actions_taken"], list)
    assert isinstance(receipt["latencies"], dict)
    assert "bus launch" in receipt["latencies"]
    assert receipt["latencies"]["bus launch"]["p50_ms"] == 142.5
    assert isinstance(receipt["model_receipts"], list)
    assert "degraded_reason" in receipt
    assert isinstance(receipt["snapshot"], dict)
    assert isinstance(receipt["verdict"], dict)
    assert isinstance(receipt["reflexes"], dict)

    # Receipt must be strictly JSON-serializable for CLI --json output.
    encoded = json.dumps(receipt, indent=2)
    assert json.loads(encoded)["status"] == "ok"

    persisted = load_latest_proprioception(tmp_path)
    assert persisted is not None
    assert persisted["status"] == "ok"
    assert persisted["latencies"]["bus launch"]["p50_ms"] == 142.5
