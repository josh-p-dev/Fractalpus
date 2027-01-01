"""Adversarial tests for anti_theater_guard TDD_SLOP_GUARD diagnostics and SHA hex-digest length exemption."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "anti_theater_guard.py"


def _run_guard(target_repo: Path, target_file: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(GUARD_SCRIPT),
            "--repo-root",
            str(target_repo),
            "--files",
            str(target_file),
            "--include-tests",
            "--strict",
            "--skip-organ-wiring",
            "--format",
            "text",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_sha_hex_digest_lengths_are_exempt(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    sample = tests_dir / "test_digest_lengths.py"
    sample.write_text(
        (
            "import hashlib\n"
            "\n"
            "\n"
            "def test_crypto_digest_hex_lengths() -> None:\n"
            "    digest_sha256 = hashlib.sha256(b'alpha').hexdigest()\n"
            "    digest_sha384 = hashlib.sha384(b'alpha').hexdigest()\n"
            "    digest_sha512 = hashlib.sha512(b'alpha').hexdigest()\n"
            "    assert len(digest_sha256) == 64\n"
            "    assert len(digest_sha384) == 96\n"
            "    assert len(digest_sha512) == 128\n"
        ),
        encoding="utf-8",
    )

    proc = _run_guard(tmp_path, sample)
    assert proc.returncode == 0, f"Expected exit 0, got {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    assert "TDD_SLOP_GUARD: PASS (0 finding(s), 0 parse error(s))" in proc.stdout


def test_non_digest_len_64_is_flagged_with_exact_location(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    sample = tests_dir / "test_collection_count.py"
    sample.write_text(
        (
            "def test_hardcoded_collection_count() -> None:\n"
            "    items = list(range(64))\n"
            "    assert len(items) == 64\n"
        ),
        encoding="utf-8",
    )

    proc = _run_guard(tmp_path, sample)
    assert proc.returncode == 1, f"Expected exit 1, got {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    assert "TDD_SLOP_GUARD: FAIL" in proc.stdout
    assert "test_collection_count.py:3 HARDCODED_COUNT_PROSE_SLOP:" in proc.stdout


def test_digest_with_non_sha_length_is_flagged_fail_closed(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    sample = tests_dir / "test_bad_digest_length.py"
    sample.write_text(
        (
            "def test_non_standard_digest_length() -> None:\n"
            "    digest_sha256 = 'a' * 42\n"
            "    assert len(digest_sha256) == 42\n"
        ),
        encoding="utf-8",
    )

    proc = _run_guard(tmp_path, sample)
    assert proc.returncode == 1, f"Expected exit 1, got {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    assert "TDD_SLOP_GUARD: FAIL" in proc.stdout
    assert "test_bad_digest_length.py:3 HARDCODED_COUNT_PROSE_SLOP:" in proc.stdout
