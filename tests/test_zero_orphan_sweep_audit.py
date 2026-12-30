"""Behavioral tests for scripts/orphan_sweep_audit.py and `fractalpus orphan-sweep`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_SCRIPT = REPO_ROOT / "scripts" / "orphan_sweep_audit.py"


def _write_file(root: Path, rel_path: str, content: str) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_orphan_sweep_detects_unwired_production_module(tmp_path: Path) -> None:
    _write_file(tmp_path, "fractalpus/__init__.py", "")
    _write_file(
        tmp_path,
        "fractalpus/cli.py",
        "def main() -> int:\n    return 0\n",
    )
    _write_file(
        tmp_path,
        "fractalpus/dead_orphan.py",
        "def unused_helper() -> int:\n    return 42\n",
    )

    proc = subprocess.run(
        [sys.executable, str(AUDIT_SCRIPT), "--repo-root", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is False
    assert payload["zero_caller_production_orphans"] >= 1
    orphan_files = [item["file"] for item in payload["orphans"]]
    assert "fractalpus/dead_orphan.py" in orphan_files


def test_orphan_sweep_passes_for_clean_wired_repo(tmp_path: Path) -> None:
    _write_file(tmp_path, "fractalpus/__init__.py", "")
    _write_file(
        tmp_path,
        "fractalpus/live_worker.py",
        "def run_work() -> int:\n    return 7\n",
    )
    _write_file(
        tmp_path,
        "fractalpus/cli.py",
        (
            "from fractalpus.live_worker import run_work\n\n"
            "def main() -> int:\n"
            "    return run_work()\n"
        ),
    )

    proc = subprocess.run(
        [sys.executable, str(AUDIT_SCRIPT), "--repo-root", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["zero_caller_production_orphans"] == 0
    assert payload["orphans"] == []


def test_cli_orphan_sweep_entrypoint_end_to_end(tmp_path: Path) -> None:
    _write_file(tmp_path, "fractalpus/__init__.py", "")
    _write_file(
        tmp_path,
        "fractalpus/live_worker.py",
        "def run_work() -> int:\n    return 0\n",
    )
    _write_file(
        tmp_path,
        "fractalpus/cli.py",
        (
            "from fractalpus.live_worker import run_work\n\n"
            "def main() -> int:\n"
            "    return run_work()\n"
        ),
    )

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "orphan-sweep", "--repo-root", str(tmp_path), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "1.0"
    assert payload["passed"] is True
    assert payload["zero_caller_production_orphans"] == 0


def test_fractalpus_cli_live_entrypoint_invokes_orphan_sweep(tmp_path: Path, capsys) -> None:
    import fractalpus.commands as commands_mod
    from scripts import fractalpus_cli

    discovered = commands_mod.discover_commands()
    assert "orphan-sweep" in discovered
    assert discovered["orphan-sweep"].name == "orphan-sweep"

    _write_file(tmp_path, "fractalpus/__init__.py", "")
    _write_file(
        tmp_path,
        "fractalpus/live_worker.py",
        "def run_work() -> int:\n    return 0\n",
    )
    _write_file(
        tmp_path,
        "fractalpus/cli.py",
        (
            "from fractalpus.live_worker import run_work\n\n"
            "def main() -> int:\n"
            "    return run_work()\n"
        ),
    )

    rc = fractalpus_cli.main(["orphan-sweep", "--repo-root", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["schema_version"] == "1.0"
    assert payload["passed"] is True
    assert payload["zero_caller_production_orphans"] == 0

