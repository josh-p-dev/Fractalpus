"""Tests for scripts/r_lab_status.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import r_lab_status  # noqa: E402


def _touch(root: Path, rel_path: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# stub\n", encoding="utf-8")
    return path


def _by_id(report: dict) -> dict[str, dict]:
    return {item["id"]: item for item in report["items"]}


def test_empty_repo_all_pending(tmp_path: Path) -> None:
    report = r_lab_status.evaluate_r_lab_status(tmp_path)
    assert report["epic"] == 1227
    assert report["issue"] == 1271
    assert report["summary"] == {
        "total": 10,
        "graduated": 0,
        "partial": 0,
        "pending": 10,
    }
    assert all(item["status"] == "pending" for item in report["items"])
    assert all(item["scripts_present"] == [] for item in report["items"])
    assert all(item["tests_present"] == [] for item in report["items"])


def test_partial_item_reports_present_and_missing(tmp_path: Path) -> None:
    _touch(tmp_path, "scripts/shift_brief_cache.py")
    report = r_lab_status.evaluate_r_lab_status(tmp_path)
    items = _by_id(report)

    assert report["summary"]["partial"] == 1
    assert report["summary"]["pending"] == 9
    r2 = items["R2"]
    assert r2["status"] == "partial"
    assert r2["scripts_present"] == ["scripts/shift_brief_cache.py"]
    assert r2["scripts_missing"] == ["scripts/memory_rollup.py"]


def test_graduated_item_and_matching_tests(tmp_path: Path) -> None:
    _touch(tmp_path, "scripts/speculative_race.py")
    _touch(tmp_path, "tests/test_speculative_race.py")
    _touch(tmp_path, "scripts/r_lab_status.py")
    _touch(tmp_path, "tests/test_r_lab_status.py")

    report = r_lab_status.evaluate_r_lab_status(tmp_path)
    items = _by_id(report)

    assert report["summary"]["graduated"] == 2
    assert report["summary"]["pending"] == 8

    r3 = items["R3"]
    assert r3["status"] == "graduated"
    assert r3["scripts_missing"] == []
    assert r3["tests_present"] == ["tests/test_speculative_race.py"]

    r10 = items["R10"]
    assert r10["status"] == "graduated"
    assert r10["tests_present"] == ["tests/test_r_lab_status.py"]


def test_real_repo_root_has_ten_items_and_r10_graduated() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    report = r_lab_status.evaluate_r_lab_status(repo_root)

    assert len(report["items"]) == 10
    assert report["summary"]["total"] == 10
    assert _by_id(report)["R10"]["status"] == "graduated"


def test_cli_json_format(tmp_path: Path, capsys) -> None:
    _touch(tmp_path, "scripts/r_lab_status.py")
    exit_code = r_lab_status.main(["--repo-root", str(tmp_path), "--format", "json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["epic"] == 1227
    assert data["summary"]["total"] == 10
    assert _by_id(data)["R10"]["status"] == "graduated"


def test_cli_markdown_format(tmp_path: Path, capsys) -> None:
    exit_code = r_lab_status.main(["--repo-root", str(tmp_path), "--format", "markdown"])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "# Mega-Epic #1227" in captured.out
    assert "| R1 |" in captured.out
    assert "| R10 |" in captured.out
    assert "`pending`" in captured.out
