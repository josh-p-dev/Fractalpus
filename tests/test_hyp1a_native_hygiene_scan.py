"""Native Blood S0 hygiene_scan_s0 contract tests (HYP-1A #9625)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "hygiene_scan_s0"
LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _find_blood_exe() -> str | None:
    if not LOCATOR.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    candidate = proc.stdout.strip().splitlines()
    if not candidate:
        return None
    exe = Path(candidate[-1].strip())
    return str(exe) if exe.is_file() else None


def _find_release_binary() -> Path | None:
    for candidate in (
        CRATE_DIR / "hygiene_scan_s0.exe",
        CRATE_DIR / "hygiene_scan_s0",
        CRATE_DIR / "target" / "release" / "hygiene_scan_s0.exe",
        CRATE_DIR / "target" / "release" / "hygiene_scan_s0",
    ):
        if candidate.is_file():
            return candidate
    return None


def _run_hygiene_scan(
    args: list[str],
    tmp_path: Path,
) -> subprocess.CompletedProcess[str]:
    release_bin = _find_release_binary()
    if release_bin is not None:
        return subprocess.run(
            [str(release_bin), *args],
            cwd=str(CRATE_DIR),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    blood_exe = _find_blood_exe()
    if blood_exe is None:
        pytest.skip("Blood toolchain not available")
    iso_db = tmp_path / "blood_iso_db"
    return subprocess.run(
        [blood_exe, "--db", str(iso_db), "run", "--", *args],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _require_blood_or_binary() -> None:
    if _find_release_binary() is None and _find_blood_exe() is None:
        pytest.skip("Blood toolchain and release binary not available")


def test_hygiene_scan_clean_file_passes(tmp_path: Path) -> None:
    _require_blood_or_binary()
    clean_file = tmp_path / "clean.txt"
    clean_file.write_text("all clean\nno leaks here\n", encoding="utf-8")

    proc = _run_hygiene_scan(["--json", "--paths", str(clean_file)], tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["scanned_count"] == 1
    assert payload["findings"] == []


def test_hygiene_scan_catches_windows_home_fixture(tmp_path: Path) -> None:
    _require_blood_or_binary()
    target = tmp_path / "win_leak.txt"
    synthetic_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\project\n"
    target.write_text("cfg = " + synthetic_path, encoding="utf-8")

    proc = _run_hygiene_scan(["--json", "--paths", str(target)], tmp_path)
    assert proc.returncode == 1, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is False
    assert payload["scanned_count"] == 1
    assert len(payload["findings"]) >= 1
    assert payload["findings"][0]["kind"] == "windows_user_path"


def test_hygiene_scan_catches_macos_home_fixture(tmp_path: Path) -> None:
    _require_blood_or_binary()
    target = tmp_path / "mac_leak.txt"
    synthetic_path = "/" + "Users" + "/" + "bob" + "/workspace\n"
    target.write_text("root = " + synthetic_path, encoding="utf-8")

    proc = _run_hygiene_scan(["--json", "--paths", str(target)], tmp_path)
    assert proc.returncode == 1, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is False
    assert payload["scanned_count"] == 1
    assert any(f["kind"] == "macos_user_path" for f in payload["findings"])


def test_hygiene_scan_catches_secret_token_fixture(tmp_path: Path) -> None:
    _require_blood_or_binary()
    target = tmp_path / "secret.env"
    synthetic_token = "ghp" + "_" + "0123456789abcdefghij0123"
    target.write_text("TOKEN=" + synthetic_token + "\n", encoding="utf-8")

    proc = _run_hygiene_scan(["--json", "--paths", str(target)], tmp_path)
    assert proc.returncode == 1, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is False
    assert payload["scanned_count"] == 1
    assert any(f["kind"] == "github_pat" for f in payload["findings"])


def test_hygiene_scan_catches_utf8_bom_fixture(tmp_path: Path) -> None:
    _require_blood_or_binary()
    target = tmp_path / "bom.txt"
    target.write_bytes(b"\xef\xbb\xbfhello world\n")

    proc = _run_hygiene_scan(["--json", "--paths", str(target)], tmp_path)
    assert proc.returncode == 1, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is False
    assert payload["scanned_count"] == 1
    assert any(f["kind"] == "utf8_bom" for f in payload["findings"])


def test_hygiene_scan_health_subcommand(tmp_path: Path) -> None:
    _require_blood_or_binary()
    proc = _run_hygiene_scan(["health"], tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["package"] == "hygiene_scan_s0"
    assert payload["engine"] == "hygiene_scan_s0"
    assert payload["unsafe_free"] is True
