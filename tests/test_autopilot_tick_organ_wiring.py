"""Behavioral tests for Autopilot tick organ wiring and CLI cell."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.tick_organ_wiring import (
    DEFAULT_HISTORY_REL,
    DEFAULT_RECEIPT_REL,
    TickWorkload,
    read_last_tick_receipt,
    run_autopilot_tick_wiring,
)
from fractalpus.commands import autopilot_wire_cmd

_BANNED_CAP_TOKENS = ("MAX_WORKERS", "HARD_CAP_", "clamp_")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_git_repo(repo_root: Path) -> None:
    """Initialize a real git repository with an initial commit."""
    subprocess.run(
        ["git", "init"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_root / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md", "pyproject.toml", ".gitignore"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )


def _create_degraded_smartscript(store_dir: Path, worktree: Path, skill_id: str) -> Path:
    """Create a degraded POST_COMMIT_DEOPT SmartScript fixture with untracked DONE.json."""
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    health_payload = {
        "skill_id": skill_id,
        "health_state": "degraded",
        "skill_status": "degraded",
        "degraded": True,
        "deopt_code": "POST_COMMIT_DEOPT",
    }
    active_payload = {
        "skill_id": skill_id,
        "health_state": "degraded",
        "skill_status": "degraded",
        "status": "degraded",
        "degraded": True,
        "deopt_code": "POST_COMMIT_DEOPT",
    }
    (skill_dir / "health.json").write_text(
        json.dumps(health_payload, indent=2),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps(active_payload, indent=2),
        encoding="utf-8",
    )
    done_file = worktree / "DONE.json"
    done_file.write_text('{"status": "stale"}\n', encoding="utf-8")
    return done_file


def test_full_real_tick_cycle_hud_heal_and_s2_cache(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    store_dir = tmp_path / ".ops" / "smartscripts"
    done_file = _create_degraded_smartscript(store_dir, tmp_path, "demo-skill")
    workloads = [
        TickWorkload(workload="log_compression", prompt="compress tick log"),
    ]

    first = run_autopilot_tick_wiring(
        tmp_path,
        worktree=tmp_path,
        smartscript_store_dir=store_dir,
        workloads=workloads,
    )

    assert first["ok"] is True

    hud = first["hud_refresh"]
    assert hud["unavailable_count"] == 0
    for rel in (
        ".ops/organ_activation_audit.json",
        ".ops/orphan_sweep_audit.json",
        ".ops/depot_parity.json",
        ".ops/win_multiseat_research_receipt.json",
    ):
        receipt_file = tmp_path / rel
        assert receipt_file.is_file(), f"Missing HUD receipt: {rel}"
        parsed = json.loads(receipt_file.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)

    heal = first["smartscript_auto_heal"]
    assert heal["detected_count"] == 1
    assert heal["detected_skills"] == ["demo-skill"]
    assert heal["healed_count"] == 1
    assert heal["promoted_count"] == 1
    assert not done_file.exists()

    s2_first = first["s2_floor_arbitrage"]
    assert len(s2_first["dispatches"]) == 1
    assert s2_first["dispatches"][0]["cache_hit"] is False

    second = run_autopilot_tick_wiring(
        tmp_path,
        worktree=tmp_path,
        smartscript_store_dir=store_dir,
        workloads=workloads,
    )
    assert second["ok"] is True
    s2_second = second["s2_floor_arbitrage"]
    assert len(s2_second["dispatches"]) == 1
    dispatch2 = s2_second["dispatches"][0]
    assert dispatch2["cache_hit"] is True
    assert dispatch2["receipt"]["cache_savings_usd"] > 0
    scorecard = s2_second["scorecard"]
    assert scorecard["cache_hits"] >= 1


def test_atomic_receipt_and_honesty_ladder_provenance(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)

    unit_receipt = run_autopilot_tick_wiring(tmp_path, worktree=tmp_path)
    assert unit_receipt["execution_mode"] == "unit_local"
    assert unit_receipt["verification_tier"] == "unit_verified"

    receipt_path = tmp_path / DEFAULT_RECEIPT_REL
    history_path = tmp_path / DEFAULT_HISTORY_REL
    assert receipt_path.is_file()
    assert history_path.is_file()

    history_lines = [
        line for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(history_lines) >= 1
    assert isinstance(json.loads(history_lines[-1]), dict)

    last = read_last_tick_receipt(tmp_path)
    assert last == unit_receipt

    def _live_executor(slug: str, prompt: str, meta: dict[str, Any]) -> dict[str, Any]:
        return {"text": "ok", "model": slug}

    live_receipt = run_autopilot_tick_wiring(
        tmp_path,
        worktree=tmp_path,
        executor=_live_executor,
        live=True,
    )
    assert live_receipt["execution_mode"] == "live"
    assert live_receipt["verification_tier"] == "live_verified"


def test_dynamic_headroom_concurrency(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    receipt = run_autopilot_tick_wiring(tmp_path, worktree=tmp_path)
    s2 = receipt["s2_floor_arbitrage"]
    assert s2["recommended_concurrency"] >= 1
    headroom = s2["headroom"]
    assert headroom["available_ram_mb"] > 0
    assert headroom["logical_cores"] >= 1


def test_cli_autopilot_wire_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_git_repo(tmp_path)

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    autopilot_wire_cmd.register_parser(subparsers)

    for subcmd in ("tick", "status", "verify"):
        args = parser.parse_args(
            ["autopilot-wire", subcmd, "--repo-root", str(tmp_path), "--json"]
        )
        rc = autopilot_wire_cmd.cmd_autopilot_wire(args)
        assert rc == 0, f"subcommand {subcmd} exited with {rc}"
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert isinstance(payload, dict)
        assert payload.get("ok") is True


def test_clean_wheel_imports_and_zero_invented_caps() -> None:
    targets = [
        _REPO_ROOT / "fractalpus" / "autopilot" / "tick_organ_wiring.py",
        _REPO_ROOT / "fractalpus" / "commands" / "autopilot_wire_cmd.py",
    ]
    for path in targets:
        assert path.is_file(), f"Missing source file: {path}"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts."), (
                        f"Banned scripts.* import in {path}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("scripts."), (
                    f"Banned scripts.* import in {path}: {node.module}"
                )
            elif isinstance(node, ast.Name):
                for token in _BANNED_CAP_TOKENS:
                    assert token not in node.id, (
                        f"Banned cap identifier {node.id!r} in {path}"
                    )
            elif isinstance(node, ast.FunctionDef):
                for token in _BANNED_CAP_TOKENS:
                    assert token not in node.name, (
                        f"Banned cap function {node.name!r} in {path}"
                    )
