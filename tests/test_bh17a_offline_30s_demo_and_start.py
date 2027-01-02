"""Behavioral tests for BH-17A (#9573): offline $0 30-second demo & start."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

_ETA_PATTERN = re.compile(r"\bETA\b|~\s*\d+\s*min|\bestimated time\b", re.IGNORECASE)
_REQUIRED_TOOL_IDS = {"claude", "codex", "gh", "blood", "smartscript-depot"}


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")
    return repo


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_demo_json_and_text_offline_zero_mutations_no_eta(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    before = _snapshot_tree(repo)

    proc_json = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "demo", "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    payload = json.loads(proc_json.stdout)
    assert payload["offline"] is True
    assert payload["cost_usd"] == 0
    assert payload["network_calls"] == 0
    assert isinstance(payload["capability_cards"], list)
    assert _REQUIRED_TOOL_IDS.issubset({c["id"] for c in payload["capability_cards"]})
    assert payload["dry_run_preview"]["read_only"] is True
    assert payload["dry_run_preview"]["offline"] is True
    assert payload["dry_run_preview"]["cost_usd"] == 0
    assert payload["dry_run_preview"]["network_calls"] == 0
    assert isinstance(payload["next_steps"], list) and len(payload["next_steps"]) >= 1
    assert not _ETA_PATTERN.search(proc_json.stdout)

    proc_text = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "demo", "--repo-root", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_text.returncode == 0, proc_text.stderr
    assert "Local Capability Cards (offline, $0, zero network calls)" in proc_text.stdout
    assert "Safe Dry-Run Wave Preview (read-only, $0)" in proc_text.stdout
    assert not _ETA_PATTERN.search(proc_text.stdout)

    after = _snapshot_tree(repo)
    assert after == before


def test_start_json_and_text_offline_no_eta(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    proc_json = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "start",
            "--repo-root",
            str(repo),
            "--non-interactive",
            "--skip-demo",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    payload = json.loads(proc_json.stdout)
    assert payload["offline"] is True
    assert payload["cost_usd"] == 0
    assert payload["network_calls"] == 0
    assert isinstance(payload["capability_cards"], list)
    assert _REQUIRED_TOOL_IDS.issubset({c["id"] for c in payload["capability_cards"]})
    assert payload["dry_run_preview"]["read_only"] is True
    assert payload["dry_run_preview"]["offline"] is True
    assert payload["dry_run_preview"]["cost_usd"] == 0
    assert payload["dry_run_preview"]["network_calls"] == 0
    assert isinstance(payload["next_steps"], list) and len(payload["next_steps"]) >= 1
    assert not _ETA_PATTERN.search(proc_json.stdout)

    proc_text = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "start",
            "--repo-root",
            str(repo),
            "--non-interactive",
            "--skip-demo",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_text.returncode == 0, proc_text.stderr
    assert "Safe Dry-Run Wave Preview (read-only, $0, zero network calls):" in proc_text.stdout
    assert "Plain-English Next Steps:" in proc_text.stdout
    assert not _ETA_PATTERN.search(proc_text.stdout)
