"""Tests for the thin POSIX native bootstrapper in install.sh (#8395)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"


def _find_posix_sh() -> str | None:
    """Locate a POSIX sh binary if available on this host."""
    found = shutil.which("sh")
    if found:
        return found
    git_sh = Path(r"C:\Program Files\Git\bin\sh.exe")
    if git_sh.is_file():
        return str(git_sh)
    return None


def _sh_path(path: Path, sh_bin: str) -> str:
    """Convert a host path into a path suitable for the detected sh binary."""
    raw = str(path.resolve())
    if os.name == "nt" and "Git" in sh_bin and len(raw) >= 3 and raw[1:3] == ":\\":
        drive = raw[0].lower()
        rest = raw[3:].replace("\\", "/")
        return f"/{drive}/{rest}"
    return raw.replace("\\", "/")


def _run_install_sh(
    sh_bin: str,
    tmp_path: Path,
    os_name: str,
    arch: str,
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    """Run install.sh under POSIX sh with a deterministic uname shim."""
    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir(exist_ok=True)
    uname_shim = bin_dir / "uname"
    uname_shim.write_text(
        f'#!/bin/sh\ncase "$1" in\n  -s) printf \'%s\\n\' "{os_name}" ;;\n  -m) printf \'%s\\n\' "{arch}" ;;\n  *) printf \'%s %s\\n\' "{os_name}" "{arch}" ;;\nesac\n',
        encoding="utf-8",
    )
    uname_shim.chmod(0o755)
    shim_dir = _sh_path(bin_dir, sh_bin)
    script_path = _sh_path(INSTALL_SH, sh_bin)
    return subprocess.run(
        [
            sh_bin,
            "-c",
            'fake_bin="$1"; script="$2"; shift 2; export PATH="${fake_bin}:${PATH}"; exec sh "$script" "$@"',
            "_",
            shim_dir,
            script_path,
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_install_sh_exists_and_under_150_loc() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == "#!/bin/sh"
    assert "set -eu" in lines[:5]
    assert len(lines) < 150, f"install.sh must be <150 lines, got {len(lines)}"


def test_install_sh_no_bashisms() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "set -o pipefail" not in text
    assert "[[" not in text
    assert re.search(r"^\s*local\s+", text, re.MULTILINE) is None
    assert "declare -a" not in text
    assert "BASH_SOURCE" not in text


def test_install_sh_delegates_to_self_install_and_verifies_sha256() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "self-install" in text
    assert "SHA256SUMS.txt" in text
    assert "sha256sum" in text
    assert "shasum -a 256" in text
    assert "mktemp -d" in text
    assert "trap cleanup EXIT INT TERM" in text


def test_install_sh_posix_syntax_valid() -> None:
    sh_bin = _find_posix_sh()
    if sh_bin is None:
        pytest.skip("No POSIX sh binary available on this host")
    proc = subprocess.run(
        [sh_bin, "-n", _sh_path(INSTALL_SH, sh_bin)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"sh -n failed: {proc.stderr}"


def test_install_sh_rejects_unsupported_platform(tmp_path: Path) -> None:
    sh_bin = _find_posix_sh()
    if sh_bin is None:
        pytest.skip("No POSIX sh binary available on this host")
    proc = _run_install_sh(sh_bin, tmp_path, "FreeBSD", "mips64", ["--dry-run"])
    assert proc.returncode != 0
    assert "Unsupported platform: FreeBSD/mips64" in proc.stderr


def test_install_sh_dry_run_forwards_args(tmp_path: Path) -> None:
    sh_bin = _find_posix_sh()
    if sh_bin is None:
        pytest.skip("No POSIX sh binary available on this host")
    proc = _run_install_sh(
        sh_bin,
        tmp_path,
        "Linux",
        "x86_64",
        [
            "--base-url",
            f"file://{_sh_path(tmp_path, sh_bin)}",
            "--dry-run",
            "--",
            "--native-only",
            "--skip-path-update",
        ],
    )
    assert proc.returncode == 0, f"dry-run failed: {proc.stderr}"
    assert "dry-run: platform=linux-x86_64" in proc.stdout
    assert "asset=fractalpus-native-linux-x86_64" in proc.stdout
    assert "self-install --native-only --skip-path-update" in proc.stdout


def test_install_sh_fails_closed_on_missing_checksum(tmp_path: Path) -> None:
    sh_bin = _find_posix_sh()
    if sh_bin is None:
        pytest.skip("No POSIX sh binary available on this host")
    (tmp_path / "SHA256SUMS.txt").write_text(
        "deadbeef  other-binary-name\n",
        encoding="utf-8",
    )
    proc = _run_install_sh(
        sh_bin,
        tmp_path,
        "Linux",
        "x86_64",
        ["--base-url", f"file://{_sh_path(tmp_path, sh_bin)}"],
    )
    assert proc.returncode != 0
    assert "Missing checksum entry" in proc.stderr


def test_install_sh_fails_closed_on_tampered_binary(tmp_path: Path) -> None:
    sh_bin = _find_posix_sh()
    if sh_bin is None:
        pytest.skip("No POSIX sh binary available on this host")
    asset = "fractalpus-native-linux-x86_64"
    good_bytes = b"#!/bin/sh\necho good\n"
    expected_sha = hashlib.sha256(good_bytes).hexdigest()
    (tmp_path / asset).write_bytes(b"#!/bin/sh\necho tampered\n")
    (tmp_path / "SHA256SUMS.txt").write_text(
        f"{expected_sha}  {asset}\n",
        encoding="utf-8",
    )
    proc = _run_install_sh(
        sh_bin,
        tmp_path,
        "Linux",
        "x86_64",
        ["--base-url", f"file://{_sh_path(tmp_path, sh_bin)}"],
    )
    assert proc.returncode != 0
    assert "SHA-256 mismatch" in proc.stderr
