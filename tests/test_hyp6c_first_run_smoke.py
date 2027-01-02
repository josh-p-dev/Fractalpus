"""Adversarial falsification tests for ``fractalpus smoke-check`` (HYP-6C, #9636)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.first_run_smoke_cmd import COMMAND_SPEC

REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_healthy_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": 1}, indent=2),
        encoding="utf-8",
    )
    return repo_dir


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for current, dirnames, filenames in os.walk(root):
        dirnames.sort()
        cur_path = Path(current)
        for name in sorted(filenames):
            fpath = cur_path / name
            st = fpath.stat()
            rel = str(fpath.relative_to(root))
            snap[rel] = (st.st_mtime_ns, st.st_size)
    return snap


def _run_smoke_cli(repo_dir: Path, *, as_json: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "fractalpus.cli",
        "smoke-check",
        "--repo",
        str(repo_dir),
    ]
    if as_json:
        cmd.append("--json")
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_command_spec_registered() -> None:
    assert COMMAND_SPEC.name == "smoke-check"
    assert COMMAND_SPEC.register_parser is not None
    assert COMMAND_SPEC.handler is not None


def test_discover_commands_exposes_and_runs_smoke_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_healthy_repo(tmp_path / "discovered")

    commands = discover_commands()
    assert "smoke-check" in commands
    spec = commands["smoke-check"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(["smoke-check", "--repo", str(repo), "--json"])
    assert args.func is spec.handler
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["passed_count"] == 5
    assert payload["failed_count"] == 0
    assert [c["name"] for c in payload["checks"]] == [
        "git",
        "python",
        "config",
        "bus",
        "smartscripts",
    ]


def test_healthy_repo_passes_under_2s_and_is_read_only(tmp_path: Path) -> None:
    repo = _init_healthy_repo(tmp_path / "healthy")
    before = _snapshot_tree(repo)

    t0 = time.perf_counter()
    proc = _run_smoke_cli(repo, as_json=True)
    wall_s = time.perf_counter() - t0

    after = _snapshot_tree(repo)
    assert after == before, "smoke-check mutated repository files on disk"

    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stdout}\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["failed_count"] == 0
    assert payload["passed_count"] == 5
    assert isinstance(payload["elapsed_ms"], (int, float))
    assert payload["elapsed_ms"] < 2000.0
    assert wall_s < 10.0

    names = [c["name"] for c in payload["checks"]]
    assert names == ["git", "python", "config", "bus", "smartscripts"]
    assert all(c["ok"] is True for c in payload["checks"])


def test_corrupt_config_exits_1_with_fix_hint(tmp_path: Path) -> None:
    repo = _init_healthy_repo(tmp_path / "corrupt")
    (repo / ".ops" / "fractalpus.json").write_text("{not valid json", encoding="utf-8")

    proc = _run_smoke_cli(repo, as_json=True)
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["failed_count"] >= 1

    config_checks = [c for c in payload["checks"] if c["name"] == "config"]
    assert len(config_checks) == 1
    cfg = config_checks[0]
    assert cfg["ok"] is False
    assert ".ops/fractalpus.json" in cfg["fix_hint"]


def test_human_output_shows_checklist_and_fix_hint(tmp_path: Path) -> None:
    repo = _init_healthy_repo(tmp_path / "human_fail")
    (repo / ".ops" / "fractalpus.json").unlink()

    proc = _run_smoke_cli(repo, as_json=False)
    assert proc.returncode == 1
    assert "[FAIL] config:" in proc.stdout
    assert "Fix:" in proc.stdout
    assert "[PASS] python:" in proc.stdout


def test_missing_git_fails_with_git_init_hint(tmp_path: Path) -> None:
    repo = tmp_path / "nogit"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps({"ok": True}), encoding="utf-8")

    proc = _run_smoke_cli(repo, as_json=True)
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    git_check = next(c for c in payload["checks"] if c["name"] == "git")
    assert git_check["ok"] is False
    assert "git init" in git_check["fix_hint"]
