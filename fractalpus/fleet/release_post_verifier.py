"""Post-release verification: fail-closed SHA-256, isolated venv install, and smoke canary."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0.0"
DEFAULT_GITHUB_API_BASE = "https://api.github.com"
DEFAULT_CANARY_CMD = ("fractalpus", "doctor", "--json")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]+)\s+\*?(.+)$")


class ChecksumVerificationError(ValueError):
    """Raised when fail-closed SHA-256 verification fails."""


@dataclasses.dataclass
class ReleaseVerificationReceipt:
    """Structured receipt emitted by post-release verification."""

    schema_version: str
    release_tag: str
    asset_name: str
    expected_sha256: str
    actual_sha256: str
    checksum_verified: bool
    venv_install_ok: bool
    canary_ok: bool
    overall_ok: bool
    error: str
    duration_ms: float
    timestamp_utc: str
    install_exit_code: int | None = None
    install_duration_ms: float | None = None
    install_stdout: str = ""
    install_stderr: str = ""
    canary_exit_code: int | None = None
    canary_duration_ms: float | None = None
    canary_output: str = ""
    canary_stderr: str = ""
    venv_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


@dataclasses.dataclass
class RepoConvergenceResult:
    """Per-repository live parity and version convergence verification result."""

    repo_name: str
    expected_version: str
    actual_version: str
    parity_ok: bool
    version_matched: bool
    converged: bool
    rollback_triggered: bool
    rollback_ok: bool | None = None
    error: str = ""
    details: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class FleetConvergenceReceipt:
    """Structured receipt emitted by post-release fleet convergence verification."""

    schema_version: str
    release_tag: str
    expected_version: str
    converged: bool
    rollback_triggered: bool
    mismatched_repos: list[str]
    repo_results: list[RepoConvergenceResult]
    timestamp_utc: str
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_hex64(digest: str, *, context: str = "checksum") -> str:
    normalized = digest.strip().lower()
    if not normalized:
        raise ChecksumVerificationError(f"Empty SHA-256 digest for {context}")
    if not _HEX64_RE.fullmatch(normalized):
        raise ChecksumVerificationError(
            f"Malformed SHA-256 digest for {context}: expected 64 hex chars, got {len(normalized)}"
        )
    return normalized


def compute_sha256(file_path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    if not file_path.is_file():
        raise ChecksumVerificationError(f"Asset file not found: {file_path}")
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def parse_checksum_manifest(manifest_path: Path) -> dict[str, str]:
    """Parse a standard SHA256SUMS / .sha256 manifest file into {filename: sha256_hex}.

    Accepts `<64-hex>  <filename>` and `<64-hex> *<filename>` lines.
    Fails closed if the file is missing or contains any malformed entry.
    """
    if not manifest_path.is_file():
        raise ChecksumVerificationError(f"Checksum manifest not found: {manifest_path}")
    text = manifest_path.read_text(encoding="utf-8")
    entries: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _CHECKSUM_LINE_RE.match(line)
        if not match:
            raise ChecksumVerificationError(
                f"Malformed checksum line {line_no} in {manifest_path.name}: {raw_line!r}"
            )
        raw_digest, raw_name = match.group(1), match.group(2).strip()
        if not raw_name:
            raise ChecksumVerificationError(
                f"Missing asset filename on line {line_no} in {manifest_path.name}"
            )
        digest = _validate_hex64(raw_digest, context=f"{manifest_path.name}:{line_no} ({raw_name})")
        # Normalize basename to match release asset names reliably.
        key = Path(raw_name).name
        entries[key] = digest
    if not entries:
        raise ChecksumVerificationError(f"Checksum manifest is empty: {manifest_path}")
    return entries


def resolve_expected_sha256(
    asset_name: str,
    *,
    checksum_file: Path | None = None,
    expected_sha256: str | None = None,
    expected_checksums: Mapping[str, str] | None = None,
) -> str:
    """Resolve and strictly validate the expected SHA-256 digest for an asset."""
    if expected_sha256 is not None:
        return _validate_hex64(expected_sha256, context=f"asset {asset_name}")
    if expected_checksums is not None:
        if asset_name not in expected_checksums:
            raise ChecksumVerificationError(
                f"Missing SHA-256 entry for asset {asset_name!r} in expected checksum map"
            )
        return _validate_hex64(expected_checksums[asset_name], context=f"asset {asset_name}")
    if checksum_file is not None:
        manifest = parse_checksum_manifest(checksum_file)
        if asset_name not in manifest:
            raise ChecksumVerificationError(
                f"Missing SHA-256 entry for asset {asset_name!r} in {checksum_file.name}"
            )
        return manifest[asset_name]
    raise ChecksumVerificationError(
        f"No checksum source provided for asset {asset_name!r} (fail-closed)"
    )


def venv_python_path(venv_dir: Path) -> Path:
    """Return the Python executable path inside a virtualenv (Windows & POSIX)."""
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def venv_script_path(venv_dir: Path, command_name: str) -> Path:
    """Return the console script path inside a virtualenv (Windows & POSIX)."""
    if os.name == "nt":
        scripts_dir = venv_dir / "Scripts"
        for suffix in (".exe", ".cmd", ".bat", ""):
            candidate = scripts_dir / f"{command_name}{suffix}"
            if candidate.exists():
                return candidate
        return scripts_dir / f"{command_name}.exe"
    return venv_dir / "bin" / command_name


def _resolve_canary_command(venv_dir: Path, canary_cmd: Sequence[str]) -> list[str]:
    if not canary_cmd:
        raise ValueError("canary_cmd must not be empty")
    exe = canary_cmd[0]
    args = list(canary_cmd[1:])
    if exe in ("python", "python3"):
        return [str(venv_python_path(venv_dir)), *args]
    script = venv_script_path(venv_dir, exe)
    return [str(script), *args]


class ReleasePostVerifier:
    """Verifies a release wheel/asset via fail-closed SHA-256, isolated venv, and smoke canary."""

    def __init__(self, *, github_api_base: str = DEFAULT_GITHUB_API_BASE) -> None:
        self.github_api_base = github_api_base.rstrip("/")

    def verify_local_release(
        self,
        asset_path: str | Path,
        *,
        release_tag: str = "local",
        checksum_file: str | Path | None = None,
        expected_sha256: str | None = None,
        expected_checksums: Mapping[str, str] | None = None,
        no_deps: bool = False,
        canary_cmd: Sequence[str] = DEFAULT_CANARY_CMD,
        expect_json: bool | None = None,
        keep_venv: bool = False,
        install_timeout_s: float = 180.0,
        canary_timeout_s: float = 60.0,
    ) -> ReleaseVerificationReceipt:
        """Verify a local release wheel/asset end-to-end.

        Fail-closed invariant: if SHA-256 verification fails for any reason,
        no virtualenv is created and no pip install is attempted.
        """
        started = time.perf_counter()
        asset = Path(asset_path)
        asset_name = asset.name
        checksum_path = Path(checksum_file) if checksum_file is not None else None
        resolved_expected = ""
        actual_sha256 = ""

        # Step 1: Fail-closed SHA-256 verification BEFORE creating any venv.
        try:
            resolved_expected = resolve_expected_sha256(
                asset_name,
                checksum_file=checksum_path,
                expected_sha256=expected_sha256,
                expected_checksums=expected_checksums,
            )
            actual_sha256 = compute_sha256(asset)
            if not hmac.compare_digest(resolved_expected, actual_sha256):
                return ReleaseVerificationReceipt(
                    schema_version=SCHEMA_VERSION,
                    release_tag=release_tag,
                    asset_name=asset_name,
                    expected_sha256=resolved_expected,
                    actual_sha256=actual_sha256,
                    checksum_verified=False,
                    venv_install_ok=False,
                    canary_ok=False,
                    overall_ok=False,
                    error=(
                        f"SHA-256 mismatch for {asset_name}: "
                        f"expected {resolved_expected}, got {actual_sha256}"
                    ),
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    timestamp_utc=_utc_now_iso(),
                )
        except ChecksumVerificationError as exc:
            return ReleaseVerificationReceipt(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                asset_name=asset_name,
                expected_sha256=resolved_expected,
                actual_sha256=actual_sha256,
                checksum_verified=False,
                venv_install_ok=False,
                canary_ok=False,
                overall_ok=False,
                error=str(exc),
                duration_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )

        # Step 2: Fresh isolated virtualenv wheel install.
        venv_dir = Path(tempfile.mkdtemp(prefix="fractalpus-release-verify-"))
        venv_path_str = str(venv_dir) if keep_venv else None
        install_exit_code: int | None = None
        install_duration_ms: float | None = None
        install_stdout = ""
        install_stderr = ""
        canary_exit_code: int | None = None
        canary_duration_ms: float | None = None
        canary_output = ""
        canary_stderr = ""
        venv_install_ok = False
        canary_ok = False
        error = ""

        try:
            create_proc = subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                capture_output=True,
                text=True,
                timeout=install_timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if create_proc.returncode != 0:
                install_exit_code = create_proc.returncode
                install_stdout = create_proc.stdout
                install_stderr = create_proc.stderr
                error = f"Failed to create isolated venv (exit {create_proc.returncode})"
            else:
                py_exe = venv_python_path(venv_dir)
                pip_cmd = [str(py_exe), "-m", "pip", "install", "--no-input"]
                if no_deps:
                    pip_cmd.append("--no-deps")
                pip_cmd.append(str(asset.resolve()))

                install_start = time.perf_counter()
                install_proc = subprocess.run(
                    pip_cmd,
                    capture_output=True,
                    text=True,
                    timeout=install_timeout_s,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                install_duration_ms = (time.perf_counter() - install_start) * 1000.0
                install_exit_code = install_proc.returncode
                install_stdout = install_proc.stdout
                install_stderr = install_proc.stderr
                if install_proc.returncode != 0:
                    error = f"Wheel install failed (exit {install_proc.returncode})"
                else:
                    venv_install_ok = True

            # Step 3: Post-install smoke canary inside isolated venv.
            if venv_install_ok:
                should_expect_json = (
                    expect_json if expect_json is not None else ("--json" in canary_cmd)
                )
                cmd = _resolve_canary_command(venv_dir, canary_cmd)
                canary_start = time.perf_counter()
                try:
                    canary_proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=canary_timeout_s,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    canary_duration_ms = (time.perf_counter() - canary_start) * 1000.0
                    canary_exit_code = canary_proc.returncode
                    canary_output = canary_proc.stdout
                    canary_stderr = canary_proc.stderr
                    if canary_proc.returncode != 0:
                        error = f"Smoke canary exited non-zero (exit {canary_proc.returncode})"
                    elif should_expect_json:
                        try:
                            json.loads(canary_output)
                        except json.JSONDecodeError as exc:
                            error = f"Smoke canary did not emit valid JSON: {exc}"
                        else:
                            canary_ok = True
                    else:
                        canary_ok = True
                except FileNotFoundError as exc:
                    canary_duration_ms = (time.perf_counter() - canary_start) * 1000.0
                    error = f"Smoke canary executable not found: {exc}"
                except subprocess.TimeoutExpired:
                    canary_duration_ms = (time.perf_counter() - canary_start) * 1000.0
                    error = f"Smoke canary timed out after {canary_timeout_s}s"
        except subprocess.TimeoutExpired:
            error = f"Virtualenv setup/install timed out after {install_timeout_s}s"
        finally:
            if not keep_venv:
                shutil.rmtree(venv_dir, ignore_errors=True)

        overall_ok = venv_install_ok and canary_ok
        return ReleaseVerificationReceipt(
            schema_version=SCHEMA_VERSION,
            release_tag=release_tag,
            asset_name=asset_name,
            expected_sha256=resolved_expected,
            actual_sha256=actual_sha256,
            checksum_verified=True,
            venv_install_ok=venv_install_ok,
            canary_ok=canary_ok,
            overall_ok=overall_ok,
            error=error,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            timestamp_utc=_utc_now_iso(),
            install_exit_code=install_exit_code,
            install_duration_ms=install_duration_ms,
            install_stdout=install_stdout,
            install_stderr=install_stderr,
            canary_exit_code=canary_exit_code,
            canary_duration_ms=canary_duration_ms,
            canary_output=canary_output,
            canary_stderr=canary_stderr,
            venv_path=venv_path_str,
        )

    def _github_get_json(self, url: str, *, token: str | None = None) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "fractalpus-release-post-verifier",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _download_file(self, url: str, dest: Path, *, token: str | None = None) -> None:
        headers = {"User-Agent": "fractalpus-release-post-verifier"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as out:
            shutil.copyfileobj(resp, out)

    def verify_github_release(
        self,
        repo: str,
        release_tag: str,
        *,
        asset_name: str | None = None,
        checksum_asset_name: str = "SHA256SUMS",
        token: str | None = None,
        no_deps: bool = False,
        canary_cmd: Sequence[str] = DEFAULT_CANARY_CMD,
        expect_json: bool | None = None,
        keep_venv: bool = False,
    ) -> ReleaseVerificationReceipt:
        """Fetch a GitHub release's wheel + checksum manifest and verify locally."""
        started = time.perf_counter()
        url = f"{self.github_api_base}/repos/{repo}/releases/tags/{release_tag}"
        try:
            release_data = self._github_get_json(url, token=token)
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
            return ReleaseVerificationReceipt(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                asset_name=asset_name or "",
                expected_sha256="",
                actual_sha256="",
                checksum_verified=False,
                venv_install_ok=False,
                canary_ok=False,
                overall_ok=False,
                error=f"Failed to fetch GitHub release {repo}@{release_tag}: {exc}",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )

        assets = release_data.get("assets") or []
        by_name = {a.get("name"): a for a in assets if isinstance(a, dict) and a.get("name")}

        selected_name = asset_name
        if not selected_name:
            wheels = [name for name in by_name if name.endswith(".whl")]
            if len(wheels) == 1:
                selected_name = wheels[0]
            else:
                return ReleaseVerificationReceipt(
                    schema_version=SCHEMA_VERSION,
                    release_tag=release_tag,
                    asset_name="",
                    expected_sha256="",
                    actual_sha256="",
                    checksum_verified=False,
                    venv_install_ok=False,
                    canary_ok=False,
                    overall_ok=False,
                    error=(
                        f"Could not uniquely select wheel asset from {repo}@{release_tag}; "
                        f"found {len(wheels)} wheel(s)"
                    ),
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    timestamp_utc=_utc_now_iso(),
                )

        if selected_name not in by_name:
            return ReleaseVerificationReceipt(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                asset_name=selected_name,
                expected_sha256="",
                actual_sha256="",
                checksum_verified=False,
                venv_install_ok=False,
                canary_ok=False,
                overall_ok=False,
                error=f"Asset {selected_name!r} not found in release {repo}@{release_tag}",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )

        if checksum_asset_name not in by_name:
            return ReleaseVerificationReceipt(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                asset_name=selected_name,
                expected_sha256="",
                actual_sha256="",
                checksum_verified=False,
                venv_install_ok=False,
                canary_ok=False,
                overall_ok=False,
                error=(
                    f"Checksum manifest {checksum_asset_name!r} missing from release "
                    f"{repo}@{release_tag} (fail-closed)"
                ),
                duration_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )

        dl_dir = Path(tempfile.mkdtemp(prefix="fractalpus-release-dl-"))
        try:
            asset_dest = dl_dir / selected_name
            checksum_dest = dl_dir / checksum_asset_name
            self._download_file(by_name[selected_name]["browser_download_url"], asset_dest, token=token)
            self._download_file(
                by_name[checksum_asset_name]["browser_download_url"], checksum_dest, token=token
            )
            return self.verify_local_release(
                asset_dest,
                release_tag=release_tag,
                checksum_file=checksum_dest,
                no_deps=no_deps,
                canary_cmd=canary_cmd,
                expect_json=expect_json,
                keep_venv=keep_venv,
            )
        except (urllib.error.URLError, OSError, KeyError) as exc:
            return ReleaseVerificationReceipt(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                asset_name=selected_name,
                expected_sha256="",
                actual_sha256="",
                checksum_verified=False,
                venv_install_ok=False,
                canary_ok=False,
                overall_ok=False,
                error=f"Failed downloading release artifacts for {repo}@{release_tag}: {exc}",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )
        finally:
            shutil.rmtree(dl_dir, ignore_errors=True)

    def verify_fleet_convergence(
        self,
        repos: Sequence[Any],
        *,
        expected_version: str,
        release_tag: str = "",
        probe_fn: Callable[[Any], Mapping[str, Any] | str] | None = None,
        rollback_fn: Callable[[Any, str], Any] | None = None,
    ) -> FleetConvergenceReceipt:
        """Verify live version convergence and parity across enrolled downstream repos.

        When any repository reports a version mismatch or parity failure, marks
        ``converged=False`` and ``rollback_triggered=True``, records the repo in
        ``mismatched_repos``, and invokes ``rollback_fn(repo, reason)`` if supplied.
        """
        started = time.perf_counter()
        repo_results: list[RepoConvergenceResult] = []
        mismatched_repos: list[str] = []
        any_rollback_triggered = False

        for repo in repos:
            repo_name = _extract_repo_name(repo)
            actual_version = ""
            parity_ok = False
            error = ""
            details: dict[str, Any] = {}

            try:
                raw_probe = probe_fn(repo) if probe_fn is not None else _default_probe_repo(repo)
            except Exception as exc:  # noqa: BLE001 - isolate probe_fn failures per repo
                error = f"Probe failed for {repo_name}: {exc}"
            else:
                if isinstance(raw_probe, str):
                    actual_version = raw_probe.strip()
                    parity_ok = True
                elif isinstance(raw_probe, Mapping):
                    actual_version = str(
                        raw_probe.get("version") or raw_probe.get("actual_version") or ""
                    ).strip()
                    exit_code = raw_probe.get("exit_code")
                    cmd_ok = exit_code is None or exit_code == 0
                    parity_ok = cmd_ok and bool(raw_probe.get("parity_ok", True))
                    error = str(raw_probe.get("error", ""))
                    if not cmd_ok and not error:
                        error = f"Probe exited with status {exit_code}"
                    details = dict(raw_probe)
                else:
                    actual_version = str(raw_probe).strip()
                    parity_ok = bool(actual_version)

            expected_clean = expected_version.strip()
            version_matched = bool(expected_clean) and actual_version == expected_clean
            repo_converged = version_matched and parity_ok
            rollback_triggered = False
            rollback_ok: bool | None = None

            if not repo_converged:
                mismatched_repos.append(repo_name)
                reasons: list[str] = []
                if not version_matched:
                    reasons.append(
                        f"version mismatch (expected {expected_version!r}, got {actual_version!r})"
                    )
                if not parity_ok:
                    reasons.append("parity check failed")
                if error:
                    reasons.append(error)
                reason = "; ".join(reasons)
                if not error:
                    error = reason

                rollback_triggered = True
                any_rollback_triggered = True
                if rollback_fn is not None:
                    try:
                        rb_outcome = rollback_fn(repo, reason)
                    except Exception as exc:  # noqa: BLE001 - record rollback_fn failures in receipt
                        rollback_ok = False
                        error = f"{error}; rollback failed: {exc}"
                    else:
                        if isinstance(rb_outcome, bool):
                            rollback_ok = rb_outcome
                        elif isinstance(rb_outcome, Mapping):
                            rollback_ok = bool(
                                rb_outcome.get("ok", rb_outcome.get("rollback_ok", True))
                            )
                        elif rb_outcome is None:
                            rollback_ok = True
                        else:
                            rollback_ok = bool(rb_outcome)

            repo_results.append(
                RepoConvergenceResult(
                    repo_name=repo_name,
                    expected_version=expected_version,
                    actual_version=actual_version,
                    parity_ok=parity_ok,
                    version_matched=version_matched,
                    converged=repo_converged,
                    rollback_triggered=rollback_triggered,
                    rollback_ok=rollback_ok,
                    error=error,
                    details=details,
                )
            )

        all_converged = not mismatched_repos
        return FleetConvergenceReceipt(
            schema_version=SCHEMA_VERSION,
            release_tag=release_tag,
            expected_version=expected_version,
            converged=all_converged,
            rollback_triggered=any_rollback_triggered,
            mismatched_repos=mismatched_repos,
            repo_results=repo_results,
            timestamp_utc=_utc_now_iso(),
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )


def _extract_repo_name(repo: Any) -> str:
    if isinstance(repo, str):
        return repo
    if isinstance(repo, Mapping):
        for key in ("name", "repo_name", "repo", "path"):
            val = repo.get(key)
            if val:
                return str(val)
        return str(repo)
    for attr in ("name", "repo_name", "repo", "path"):
        val = getattr(repo, attr, None)
        if val:
            return str(val)
    return str(repo)


def _default_probe_repo(repo: Any) -> dict[str, Any]:
    probe_cmd: Any = None
    repo_path: str | Path | None = None
    if isinstance(repo, Mapping):
        probe_cmd = repo.get("probe_command")
        repo_path = repo.get("path")
    elif not isinstance(repo, str):
        probe_cmd = getattr(repo, "probe_command", None)
        repo_path = getattr(repo, "path", None)

    if isinstance(probe_cmd, str):
        cmd = shlex.split(probe_cmd)
    elif isinstance(probe_cmd, Sequence) and not isinstance(probe_cmd, (bytes, bytearray)):
        cmd = [str(part) for part in probe_cmd]
    else:
        cmd = [sys.executable, "-m", "fractalpus", "status", "--json"]

    cwd = str(repo_path) if repo_path else None
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"version": "", "parity_ok": False, "error": str(exc)}

    stdout = proc.stdout.strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, Mapping):
            version = str(payload.get("version") or payload.get("actual_version") or "").strip()
            parity_ok = proc.returncode == 0 and bool(payload.get("parity_ok", True))
            return {
                **dict(payload),
                "version": version,
                "parity_ok": parity_ok,
                "exit_code": proc.returncode,
            }

    return {
        "version": stdout if proc.returncode == 0 else "",
        "parity_ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stderr": proc.stderr.strip(),
        "error": "" if proc.returncode == 0 else f"Probe exited with status {proc.returncode}",
    }


def verify_fleet_convergence(
    repos: Sequence[Any],
    *,
    expected_version: str,
    release_tag: str = "",
    probe_fn: Callable[[Any], Mapping[str, Any] | str] | None = None,
    rollback_fn: Callable[[Any, str], Any] | None = None,
    verifier: ReleasePostVerifier | None = None,
) -> FleetConvergenceReceipt:
    """Convenience wrapper around :meth:`ReleasePostVerifier.verify_fleet_convergence`."""
    active_verifier = verifier if verifier is not None else ReleasePostVerifier()
    return active_verifier.verify_fleet_convergence(
        repos,
        expected_version=expected_version,
        release_tag=release_tag,
        probe_fn=probe_fn,
        rollback_fn=rollback_fn,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release-post-verifier",
        description="Fail-closed post-release SHA-256, isolated venv install, and smoke canary verifier.",
    )
    parser.add_argument("--local-asset", help="Path to local wheel/tarball/asset to verify.")
    parser.add_argument("--checksum-file", help="Path to SHA256SUMS / .sha256 manifest file.")
    parser.add_argument("--expected-sha256", help="Explicit expected 64-hex SHA-256 digest.")
    parser.add_argument("--repo", help="GitHub repository (owner/name) for remote release verification.")
    parser.add_argument("--release-tag", default="local", help="Release tag (e.g. v1.2.3).")
    parser.add_argument("--asset-name", help="Specific asset name inside a GitHub release.")
    parser.add_argument(
        "--checksum-asset-name",
        default="SHA256SUMS",
        help="Checksum manifest asset name inside a GitHub release.",
    )
    parser.add_argument(
        "--github-api-base",
        default=DEFAULT_GITHUB_API_BASE,
        help="GitHub API base URL (default: https://api.github.com).",
    )
    parser.add_argument(
        "--no-deps",
        action="store_true",
        help="Install wheel with pip --no-deps (offline/local verification).",
    )
    parser.add_argument(
        "--canary-cmd",
        help="Smoke canary command to run inside isolated venv (e.g. 'fractalpus doctor --json').",
    )
    parser.add_argument("--keep-venv", action="store_true", help="Keep temporary virtualenv on disk.")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not args.local_asset and not args.repo:
        parser.error("Provide either --local-asset or --repo.")

    verifier = ReleasePostVerifier(github_api_base=args.github_api_base)
    canary_cmd = tuple(shlex.split(args.canary_cmd)) if args.canary_cmd else DEFAULT_CANARY_CMD

    if args.local_asset:
        receipt = verifier.verify_local_release(
            args.local_asset,
            release_tag=args.release_tag,
            checksum_file=args.checksum_file,
            expected_sha256=args.expected_sha256,
            no_deps=args.no_deps,
            canary_cmd=canary_cmd,
            keep_venv=args.keep_venv,
        )
    else:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        receipt = verifier.verify_github_release(
            args.repo,
            args.release_tag,
            asset_name=args.asset_name,
            checksum_asset_name=args.checksum_asset_name,
            token=token,
            no_deps=args.no_deps,
            canary_cmd=canary_cmd,
            keep_venv=args.keep_venv,
        )

    if args.json:
        print(receipt.to_json())
    else:
        status = "PASS" if receipt.overall_ok else "FAIL"
        print(
            f"[{status}] {receipt.release_tag} {receipt.asset_name} "
            f"checksum={receipt.checksum_verified} venv={receipt.venv_install_ok} "
            f"canary={receipt.canary_ok}"
        )
        if receipt.error:
            print(f"ERROR: {receipt.error}", file=sys.stderr)

    return 0 if receipt.overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
