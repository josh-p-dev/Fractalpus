"""Standalone tests for `scripts/repo_graph.py --summary`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import repo_graph  # noqa: E402


def _make_sample_repo(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "from a import alpha\n\ndef beta():\n    return alpha()\n",
        encoding="utf-8",
    )
    return tmp_path


def test_help_includes_summary_flag() -> None:
    parser = repo_graph._build_arg_parser()
    assert "--summary" in parser.format_help()


def test_summary_text_single_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_graph.main(
        [
            "--repo",
            str(repo),
            "--build",
            "--search",
            "alpha",
            "--impact",
            "a.py",
            "--callers",
            "alpha",
            "--callees",
            "b.py::beta",
            "--summary",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "built_files=2" in lines[0]
    assert "search=" in lines[0]
    assert "impact=" in lines[0]
    assert "callers=" in lines[0]
    assert "callees=" in lines[0]


def test_summary_json_compact_single_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_graph.main(
        [
            "--repo",
            str(repo),
            "--build",
            "--search",
            "alpha",
            "--impact",
            "a.py",
            "--callers",
            "alpha",
            "--callees",
            "b.py::beta",
            "--summary",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert lines[0] == json.dumps(parsed, separators=(",", ":"), sort_keys=True)
    assert parsed["built_files"] == 2
    assert isinstance(parsed["search"], int)
    assert isinstance(parsed["impact"], int)
    assert isinstance(parsed["callers"], int)
    assert isinstance(parsed["callees"], int)


def test_default_output_unchanged_without_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc_default = repo_graph.main(
        [
            "--repo",
            str(repo),
            "--build",
            "--search",
            "alpha",
            "--impact",
            "a.py",
            "--callers",
            "alpha",
            "--callees",
            "b.py::beta",
        ]
    )
    out_default = capsys.readouterr().out
    assert rc_default == 0
    lines = [line for line in out_default.splitlines() if line.strip()]
    assert len(lines) >= 5
    assert all(": " in line for line in lines)

    rc_json = repo_graph.main(
        [
            "--repo",
            str(repo),
            "--build",
            "--search",
            "alpha",
            "--impact",
            "a.py",
            "--callers",
            "alpha",
            "--callees",
            "b.py::beta",
            "--json",
        ]
    )
    out_json = capsys.readouterr().out
    assert rc_json == 0
    assert len(out_json.splitlines()) > 1
    parsed = json.loads(out_json)
    assert parsed["built_files"] == 2
    assert isinstance(parsed["search"], list)
    assert isinstance(parsed["impact"], list)
    assert isinstance(parsed["callers"], list)
    assert isinstance(parsed["callees"], list)
