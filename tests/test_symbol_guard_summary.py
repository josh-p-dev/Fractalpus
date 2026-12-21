"""Targeted unit tests for `--summary` flag on scripts/symbol_guard.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import symbol_guard as sg  # noqa: E402


def _make_sample_repo(root: Path) -> Path:
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "clean_a.py").write_text(
        "def run() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "clean_b.py").write_text(
        "def helper() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (pkg / "broken.py").write_text(
        "def existing() -> int:\n    return 2\n",
        encoding="utf-8",
    )
    return root


def test_help_lists_summary(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        sg.main(["--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--summary" in captured.out


def test_valid_targets_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_sample_repo(tmp_path)
    rc = sg.main(
        [
            "--repo-root",
            str(tmp_path),
            "--path",
            "pkg/clean_a.py",
            "--path",
            "pkg/clean_b.py",
            "--summary",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert "Checked: 2 (VALID=2, INVALID=0)" in captured.out
    assert "Categories: none" in captured.out
    assert "clean_a.py" not in captured.out
    assert "clean_b.py" not in captured.out


def test_invalid_targets_summary_compact_and_accurate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_sample_repo(tmp_path)

    rc_default = sg.main(
        [
            "--repo-root",
            str(tmp_path),
            "--path",
            "pkg/clean_a.py",
            "--path",
            "pkg/missing.py",
            "--path",
            "pkg/broken.py",
            "--line",
            "999",
        ]
    )
    default_out = capsys.readouterr().out

    rc_summary = sg.main(
        [
            "--repo-root",
            str(tmp_path),
            "--path",
            "pkg/clean_a.py",
            "--path",
            "pkg/missing.py",
            "--path",
            "pkg/broken.py",
            "--line",
            "999",
            "--summary",
        ]
    )
    summary_out = capsys.readouterr().out

    assert rc_default == 1
    assert rc_summary == 1
    assert "Categories:" in summary_out
    assert "HALLUCINATED_PATH: 1" in summary_out
    assert "LINE_OUT_OF_RANGE: 2" in summary_out
    assert "Affected files (3):" in summary_out
    assert "pkg/missing.py: 1" in summary_out
    assert "pkg/broken.py: 1" in summary_out
    assert len(summary_out) < len(default_out)


def test_default_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_sample_repo(tmp_path)
    rc = sg.main(
        [
            "--repo-root",
            str(tmp_path),
            "--path",
            "pkg/clean_a.py",
            "--path",
            "pkg/missing.py",
        ]
    )
    captured = capsys.readouterr()

    expected = (
        sg._format_human_report(
            [
                sg.validate_target(tmp_path, "pkg/clean_a.py"),
                sg.validate_target(tmp_path, "pkg/missing.py"),
            ]
        )
        + "\n"
    )
    assert rc == 1
    assert captured.out == expected


def test_json_precedence_and_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_sample_repo(tmp_path)
    rc = sg.main(
        [
            "--repo-root",
            str(tmp_path),
            "--path",
            "pkg/clean_a.py",
            "--json",
            "--summary",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert isinstance(payload, list)
    assert len(payload) == 1
    assert payload[0]["status"] == "VALID"
    assert payload[0]["rel_path"] == "pkg/clean_a.py"
