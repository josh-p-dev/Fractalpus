"""Tests for DG-3 (#8495): architect cones auto-discovery and architect scan git churn."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.architect import ast_conflict_cones, contention_radar


def _write_sample_repo(root: Path) -> None:
    (root / "pkg_a").mkdir(parents=True, exist_ok=True)
    (root / "pkg_b").mkdir(parents=True, exist_ok=True)
    (root / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg_b" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg_a" / "core.py").write_text(
        "def shared_value() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (root / "pkg_b" / "consumer.py").write_text(
        "from pkg_a.core import shared_value\n\n\ndef compute() -> int:\n    return shared_value() + 1\n",
        encoding="utf-8",
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def test_architect_cones_auto_discovers_lanes_with_positional_path(tmp_path: Path, capsys) -> None:
    _write_sample_repo(tmp_path)
    exit_code = ast_conflict_cones.main([str(tmp_path), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["lane_source"] == "auto_discovered"
    assert payload["lanes_analyzed"] >= 2
    assert isinstance(payload["cones"], list)
    lane_names = {c["lane"] for c in payload["cones"]}
    assert {"pkg_a", "pkg_b"}.issubset(lane_names)


def test_architect_cones_explicit_lanes_preserves_contract(tmp_path: Path, capsys) -> None:
    _write_sample_repo(tmp_path)
    lanes_json = json.dumps(
        [
            {"lane": "alpha", "owned_globs": ["pkg_a/**"]},
            {"lane": "beta", "owned_globs": ["pkg_b/**"]},
        ]
    )
    exit_code = ast_conflict_cones.main(["--repo", str(tmp_path), "--lanes", lanes_json, "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["lane_source"] == "explicit"
    assert payload["lanes_analyzed"] == 2
    lane_names = {c["lane"] for c in payload["cones"]}
    assert lane_names == {"alpha", "beta"}


def test_architect_scan_reports_git_churn_in_real_git_repo(tmp_path: Path) -> None:
    _write_sample_repo(tmp_path)
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.name", "Test User")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial commit")

    (tmp_path / "pkg_a" / "core.py").write_text(
        "def shared_value() -> int:\n    return 99\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "pkg_a/core.py")
    _git(tmp_path, "commit", "-m", "update core")

    report = contention_radar.scan_contention(tmp_path)
    assert report["git_available"] is True
    assert report["commits_analyzed"] >= 2
    entries = report.get("top_locks") or report.get("hotspots") or []
    assert any(int(h.get("commit_touches", 0)) >= 1 for h in entries)


def test_architect_scan_non_git_dir_honestly_reports_unavailable(tmp_path: Path) -> None:
    _write_sample_repo(tmp_path)
    report = contention_radar.scan_contention(tmp_path)
    assert report["git_available"] is False
    assert report["commits_analyzed"] == 0
