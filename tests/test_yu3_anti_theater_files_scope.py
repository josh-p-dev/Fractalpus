"""Tests for YU-3: scripts/anti_theater_guard.py --files scope leak fix (#7682)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts import anti_theater_guard

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "anti_theater_guard.py"

_CLEAN_TEST = """\
def test_real_behavior():
    result = 2 + 2
    assert result == 4
"""

_SLOP_TEST = """\
def test_broken_slop(
    pass
"""


def _setup_temp_repo(tmp_path: Path) -> tuple[Path, Path]:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    clean_file = tests_dir / "test_clean.py"
    clean_file.write_text(_CLEAN_TEST, encoding="utf-8")
    slop_file = tests_dir / "test_slop.py"
    slop_file.write_text(_SLOP_TEST, encoding="utf-8")
    return clean_file, slop_file


def test_files_scopes_scan_tdd_slop_guard_and_ignores_unrelated_slop(tmp_path: Path) -> None:
    clean_file, _slop_file = _setup_temp_repo(tmp_path)

    captured: dict[str, object] = {}
    import fractalpus.anti_sandbag_auditor as auditor

    real_fn = auditor.scan_tdd_slop_guard

    def _spy(repo_root: Path | str, **kwargs: object) -> dict[str, object]:
        captured["target_paths"] = kwargs.get("target_paths")
        return real_fn(repo_root, **kwargs)  # type: ignore[arg-type]

    orig = auditor.scan_tdd_slop_guard
    auditor.scan_tdd_slop_guard = _spy
    try:
        rc = anti_theater_guard.main(
            [
                "--repo-root",
                str(tmp_path),
                "--include-tests",
                "--strict",
                "--skip-organ-wiring",
                "--files",
                str(clean_file),
            ]
        )
    finally:
        auditor.scan_tdd_slop_guard = orig

    assert rc == 0
    assert captured["target_paths"] == [str(clean_file)]


def test_without_files_still_catches_slop_full_repo(tmp_path: Path) -> None:
    _setup_temp_repo(tmp_path)

    rc = anti_theater_guard.main(
        [
            "--repo-root",
            str(tmp_path),
            "--include-tests",
            "--strict",
            "--skip-organ-wiring",
        ]
    )

    assert rc == 1


def test_cli_with_files_returns_zero_when_only_unrelated_file_has_slop(tmp_path: Path) -> None:
    clean_file, _slop_file = _setup_temp_repo(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(_SCRIPT),
            "--repo-root",
            str(tmp_path),
            "--include-tests",
            "--strict",
            "--skip-organ-wiring",
            "--format",
            "json",
            "--files",
            str(clean_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["tdd_slop_guard"]["scanned_files"] == 1
    assert payload["tdd_slop_guard"]["passed"] is True
    assert payload["tdd_slop_guard"]["findings"] == []
