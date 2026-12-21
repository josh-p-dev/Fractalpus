"""Focused tests for compact single-line JSON ``--summary`` output in repo_graph."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import repo_graph


@pytest.fixture()
def sample_repo(tmp_path: Path) -> Path:
    """Create a small two-file Python repository with a call edge."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "leaf.py").write_text(
        "def helper(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "caller.py").write_text(
        "from pkg.leaf import helper\n\ndef run(x: int) -> int:\n    return helper(x)\n",
        encoding="utf-8",
    )
    return tmp_path


def _assert_compact_summary_line(raw: str, expected_keys: set[str]) -> dict[str, int]:
    lines = raw.splitlines()
    assert len(lines) == 1, f"expected single-line output, got {len(lines)} lines: {raw!r}"
    line = lines[0]
    assert len(line.encode("utf-8")) < 2048
    payload = json.loads(line)
    assert isinstance(payload, dict)
    assert set(payload.keys()) == expected_keys
    for k, v in payload.items():
        assert isinstance(v, int) and not isinstance(v, bool), f"{k} must be int, got {v!r}"
    return payload


def test_summary_build_search_impact_callers_callees(
    sample_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = sample_repo / ".ops" / "cache" / "code_graph.db"

    rc = repo_graph.main(["--repo", str(sample_repo), "--db", str(db), "--build", "--summary"])
    assert rc == 0
    data = _assert_compact_summary_line(capsys.readouterr().out, {"built_files"})
    assert data["built_files"] == 3

    rc = repo_graph.main(["--repo", str(sample_repo), "--db", str(db), "--search", "helper", "--summary"])
    assert rc == 0
    data = _assert_compact_summary_line(capsys.readouterr().out, {"search"})
    assert data["search"] >= 1

    rc = repo_graph.main(
        ["--repo", str(sample_repo), "--db", str(db), "--impact", "pkg/leaf.py", "--summary"]
    )
    assert rc == 0
    data = _assert_compact_summary_line(capsys.readouterr().out, {"impact"})
    assert data["impact"] >= 1

    rc = repo_graph.main(
        ["--repo", str(sample_repo), "--db", str(db), "--callers", "helper", "--summary"]
    )
    assert rc == 0
    data = _assert_compact_summary_line(capsys.readouterr().out, {"callers"})
    assert data["callers"] >= 1

    rc = repo_graph.main(
        ["--repo", str(sample_repo), "--db", str(db), "--callees", "run", "--summary"]
    )
    assert rc == 0
    data = _assert_compact_summary_line(capsys.readouterr().out, {"callees"})
    assert data["callees"] >= 1


def test_summary_with_json_matches_summary_only(
    sample_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = sample_repo / ".ops" / "cache" / "code_graph.db"
    args_base = ["--repo", str(sample_repo), "--db", str(db), "--build", "--summary"]

    assert repo_graph.main(args_base) == 0
    out_summary_only = capsys.readouterr().out

    assert repo_graph.main([*args_base, "--json"]) == 0
    out_summary_json = capsys.readouterr().out

    assert out_summary_only == out_summary_json
    data = _assert_compact_summary_line(out_summary_json, {"built_files"})
    assert data["built_files"] == 3


def test_non_summary_outputs_backward_compatible(
    sample_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = sample_repo / ".ops" / "cache" / "code_graph.db"

    assert repo_graph.main(["--repo", str(sample_repo), "--db", str(db), "--build"]) == 0
    plain = capsys.readouterr().out
    assert plain == "built_files: 3\n"

    assert repo_graph.main(["--repo", str(sample_repo), "--db", str(db), "--build", "--json"]) == 0
    raw_json = capsys.readouterr().out
    assert raw_json == '{\n  "built_files": 3\n}\n'
    assert json.loads(raw_json) == {"built_files": 3}


def test_subprocess_direct_script_summary(sample_repo: Path) -> None:
    script = Path(repo_graph.__file__).resolve()
    db = sample_repo / ".ops" / "cache" / "code_graph.db"
    proc = subprocess.run(
        [sys.executable, str(script), "--repo", str(sample_repo), "--db", str(db), "--build", "--summary"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = _assert_compact_summary_line(proc.stdout, {"built_files"})
    assert data["built_files"] == 3
