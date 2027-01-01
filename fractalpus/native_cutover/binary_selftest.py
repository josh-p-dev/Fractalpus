"""Cross-OS native binary self-test and CNSA 2.0 SHA-384 integrity harness."""

from __future__ import annotations

import hashlib
import hmac
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

_CHUNK_SIZE = 65536
_DEFAULT_WINDOWS_PATHEXT = ".exe;.cmd;.bat;.com;.ps1"
_FALLBACK_WINDOWS_SUFFIXES = frozenset({".exe", ".cmd", ".bat", ".com"})


@dataclass(frozen=True)
class BinarySelftestResult:
    """Result of executing the native binary self-test and SHA-384 verification."""

    ok: bool
    error: str | None
    sha384: str | None
    version: str | None
    returncode: int | None
    binary_path: str
    stdout: str = ""
    stderr: str = ""


def compute_file_sha384(binary_path: str | os.PathLike[str]) -> str:
    """Compute the lowercase hex SHA-384 digest of a file by streaming chunks."""
    digest = hashlib.sha384()
    with Path(binary_path).open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _windows_executable_suffixes() -> frozenset[str]:
    raw_pathext = os.environ.get("PATHEXT", _DEFAULT_WINDOWS_PATHEXT)
    suffixes = {
        entry.strip().lower()
        for entry in raw_pathext.split(";")
        if entry.strip()
    }
    return frozenset(suffixes | _FALLBACK_WINDOWS_SUFFIXES)


def is_executable_file(path: Path) -> bool:
    """Return True if *path* exists, is a regular file, and is executable on this OS."""
    try:
        if not path.is_file():
            return False
        if not os.access(path, os.X_OK):
            return False
        if os.name == "nt":
            return path.suffix.lower() in _windows_executable_suffixes()
        return bool(path.stat().st_mode & 0o111)
    except OSError:
        return False


def _extract_version_line(stdout: str, stderr: str) -> str:
    combined = (stdout or stderr).strip()
    if not combined:
        return ""
    for line in combined.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def run_native_binary_selftest(
    binary_path: str | os.PathLike[str],
    expected_sha384: str | None = None,
    expected_version: str | None = None,
    *,
    timeout_seconds: float = 10.0,
) -> BinarySelftestResult:
    """Verify binary executability, CNSA 2.0 SHA-384 digest, and ``--version`` probe."""
    path = Path(binary_path)
    path_str = str(path)

    if not is_executable_file(path):
        return BinarySelftestResult(
            ok=False,
            error="BINARY_UNEXECUTABLE",
            sha384=None,
            version=None,
            returncode=None,
            binary_path=path_str,
        )

    try:
        actual_sha384 = compute_file_sha384(path)
    except OSError:
        return BinarySelftestResult(
            ok=False,
            error="BINARY_UNEXECUTABLE",
            sha384=None,
            version=None,
            returncode=None,
            binary_path=path_str,
        )

    if expected_sha384 is not None:
        normalized_expected = expected_sha384.strip().lower()
        if not hmac.compare_digest(actual_sha384, normalized_expected):
            return BinarySelftestResult(
                ok=False,
                error="SHA384_MISMATCH",
                sha384=actual_sha384,
                version=None,
                returncode=None,
                binary_path=path_str,
            )

    try:
        proc = subprocess.run(
            [path_str, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except OSError:
        return BinarySelftestResult(
            ok=False,
            error="BINARY_UNEXECUTABLE",
            sha384=actual_sha384,
            version=None,
            returncode=None,
            binary_path=path_str,
        )
    except subprocess.TimeoutExpired as exc:
        return BinarySelftestResult(
            ok=False,
            error="VERSION_PROBE_TIMEOUT",
            sha384=actual_sha384,
            version=None,
            returncode=None,
            binary_path=path_str,
            stdout=exc.stdout if isinstance(exc.stdout, str) else "",
            stderr=exc.stderr if isinstance(exc.stderr, str) else "",
        )

    if proc.returncode != 0:
        return BinarySelftestResult(
            ok=False,
            error="VERSION_PROBE_FAILED",
            sha384=actual_sha384,
            version=None,
            returncode=proc.returncode,
            binary_path=path_str,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

    version = _extract_version_line(proc.stdout, proc.stderr)
    if expected_version is not None and version != expected_version.strip():
        return BinarySelftestResult(
            ok=False,
            error="VERSION_MISMATCH",
            sha384=actual_sha384,
            version=version,
            returncode=proc.returncode,
            binary_path=path_str,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

    return BinarySelftestResult(
        ok=True,
        error=None,
        sha384=actual_sha384,
        version=version,
        returncode=proc.returncode,
        binary_path=path_str,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
