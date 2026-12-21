"""Standalone unit tests for quick_onboard.py --summary flag (Issue #919)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import quick_onboard  # noqa: E402


def test_parser_summary_flag_default_and_enabled() -> None:
    parser = quick_onboard._build_parser()
    assert parser.parse_args([]).summary is False
    assert parser.parse_args(["--summary"]).summary is True


def test_summary_compact_single_line_text(tmp_path: Path, capsys) -> None:
    exit_code = quick_onboard.main(["--repo", str(tmp_path), "--summary"])
    captured = capsys.readouterr()

    assert exit_code == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    for token in (
        "[quick_onboard]",
        "status=OK",
        "schema=2.0",
        "created=4",
        "warnings=0",
        "doctor_ok=True",
        "dry_run=False",
        "airgap=False",
        "elapsed_ms=",
    ):
        assert token in line
    assert captured.err == ""


def test_summary_json_compact_single_line(tmp_path: Path, capsys) -> None:
    exit_code = quick_onboard.main(["--repo", str(tmp_path), "--summary", "--json"])
    captured = capsys.readouterr()

    assert exit_code == 0
    raw = captured.out.strip()
    assert "\n" not in raw
    payload = json.loads(raw)
    assert set(payload.keys()) == {
        "ok",
        "schema_version",
        "created_count",
        "warnings_count",
        "doctor_ok",
        "dry_run",
        "airgap",
        "elapsed_ms",
    }
    assert payload["ok"] is True
    assert payload["schema_version"] == "2.0"
    assert payload["created_count"] == 4
    assert payload["warnings_count"] == 0
    assert payload["doctor_ok"] is True
    assert payload["dry_run"] is False
    assert payload["airgap"] is False
    assert isinstance(payload["elapsed_ms"], (int, float))


def test_default_output_unchanged(tmp_path: Path, capsys) -> None:
    exit_code = quick_onboard.main(["--repo", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.out.startswith("[OK] onboarded ")


def test_json_without_summary_unchanged(tmp_path: Path, capsys) -> None:
    exit_code = quick_onboard.main(["--repo", str(tmp_path), "--json"])
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert "created_files" in payload
    assert "repo_root" in payload
    assert "warnings" in payload
    assert payload["ok"] is True


def test_summary_dry_run_airgap_and_target_schema(tmp_path: Path, capsys) -> None:
    exit_code = quick_onboard.main(
        [
            "--repo",
            str(tmp_path),
            "--dry-run",
            "--airgap",
            "--target-schema",
            "1.0",
            "--summary",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    line = captured.out.strip()
    assert "status=OK" in line
    assert "schema=1.0" in line
    assert "dry_run=True" in line
    assert "airgap=True" in line
    assert not (tmp_path / ".ops").exists()


def test_summary_warning_case_returns_exit_code_1(tmp_path: Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    # Write invalid JSON to trigger a doctor warning.
    (ops_dir / "fractalpus.json").write_text("{not-valid-json", encoding="utf-8")

    exit_code = quick_onboard.main(["--repo", str(tmp_path), "--summary"])
    captured = capsys.readouterr()

    assert exit_code == 1
    lines = captured.out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert "[quick_onboard]" in line
    assert "status=WARN" in line
    assert "doctor_ok=False" in line
    assert "warnings=1" in line
