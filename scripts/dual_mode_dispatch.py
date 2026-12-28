#!/usr/bin/env python3
"""Dual-mode native/Python dispatcher with fail-closed SHA-256 verification.

Provides:
- Platform canonical binary resolution aligned with the M4 Release Train.
- Fail-closed SHA-256 verification against SHA256SUMS.txt or JSON manifests.
- Transparent dual-mode dispatch with Exit-78 (NOT_YET_LINKED) replay fallback.
- Atomic BLOOD_CALLS JSONL telemetry and 4x circuit-breaker evaluation.
- CLI subcommands: dispatch, verify, record-blood-call, circuit-breaker.

Pure Python 3.10+ stdlib only; safe under ``python -I`` and ``python -B``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

def _load_native_policy() -> Any:
    """Import ``fractalpus.native_cutover.policy`` with isolated-mode fallback."""
    try:
        from fractalpus.native_cutover import policy as _pol

        return _pol
    except ImportError:
        policy_path = (
            Path(__file__).resolve().parent.parent
            / "fractalpus"
            / "native_cutover"
            / "policy.py"
        )
        mod_name = "_fractalpus_native_policy"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(mod_name, policy_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load native dispatch policy from {policy_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod


_POLICY: Any = _load_native_policy()

EXIT_NOT_YET_LINKED: int = int(_POLICY.EXIT_NOT_YET_LINKED)

VALID_TARGETS = (
    "cli",
    "pre-tool-use",
    "post-tool-use",
    "pre-invocation",
    "guard-safety",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_CHUNK_SIZE = 65536
_MANIFEST_FILENAMES = ("SHA256SUMS.txt", "manifest.json")
_DEFAULT_BIN_SUBDIRS = (
    ("fractalpus-native", "bin"),
    ("bin",),
    (".ops", "bin"),
)
_CI_BROKEN_HOURS_THRESHOLD = 72.0

_PLATFORM_BINARY_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("windows", "amd64"): ("fractalpus-native-windows-x86_64.exe", "fractalpus-native.exe"),
    ("windows", "x86_64"): ("fractalpus-native-windows-x86_64.exe", "fractalpus-native.exe"),
    ("darwin", "arm64"): ("fractalpus-native-macos-arm64", "fractalpus-native"),
    ("darwin", "aarch64"): ("fractalpus-native-macos-arm64", "fractalpus-native"),
    ("linux", "x86_64"): ("fractalpus-native-linux-x86_64", "fractalpus-native"),
    ("linux", "amd64"): ("fractalpus-native-linux-x86_64", "fractalpus-native"),
    ("linux", "arm64"): ("fractalpus-native-linux-arm64", "fractalpus-native"),
    ("linux", "aarch64"): ("fractalpus-native-linux-arm64", "fractalpus-native"),
}


@dataclasses.dataclass
class VerificationResult:
    """Result of fail-closed SHA-256 verification for a native binary."""

    verified: bool
    binary_path: str | None
    manifest_path: str | None
    expected_sha256: str | None
    actual_sha256: str | None
    platform_binary: str | None
    fallback_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "binary_path": self.binary_path,
            "manifest_path": self.manifest_path,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "platform_binary": self.platform_binary,
            "fallback_reason": self.fallback_reason,
        }


@dataclasses.dataclass
class DispatchResult:
    """Result of a dual-mode native or pure-Python dispatch."""

    mode: str
    exit_code: int
    stdout: str
    stderr: str
    sha256_verified: bool
    fallback_reason: str | None
    duration_ms: float
    command: list[str]
    target: str
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "sha256_verified": self.sha256_verified,
            "fallback_reason": self.fallback_reason,
            "duration_ms": self.duration_ms,
            "command": list(self.command),
            "target": self.target,
        }


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root)
    return _default_repo_root()


def _effective_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def resolve_platform_binary_name(
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(canonical_name, local_fallback_name)`` for supported platforms.

    Returns ``(None, None)`` for unsupported OS/architecture combinations.
    """
    norm_sys = (platform.system() if system is None else system).strip().lower()
    norm_mach = (platform.machine() if machine is None else machine).strip().lower()
    return _PLATFORM_BINARY_MAP.get((norm_sys, norm_mach), (None, None))


def _default_search_dirs(root: Path) -> list[Path]:
    return [root.joinpath(*parts) for parts in _DEFAULT_BIN_SUBDIRS]


def _resolve_binary_path(
    *,
    canonical_name: str,
    local_fallback_name: str,
    binary_path: Path | str | None,
    binary_dir: Path | str | None,
    root: Path,
    env_map: Mapping[str, str],
) -> Path | None:
    if binary_path is not None and str(binary_path).strip():
        candidate = Path(binary_path)
        return candidate if candidate.is_file() else None

    env_bin = env_map.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        return candidate if candidate.is_file() else None

    names = [canonical_name]
    if local_fallback_name != canonical_name:
        names.append(local_fallback_name)

    search_dirs: list[Path] = []
    if binary_dir is not None and str(binary_dir).strip():
        search_dirs.append(Path(binary_dir))
    else:
        env_bin_dir = env_map.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
        if env_bin_dir:
            search_dirs.append(Path(env_bin_dir))
        search_dirs.extend(_default_search_dirs(root))

    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate

    for name in names:
        found = shutil.which(name)
        if found:
            candidate = Path(found)
            if candidate.is_file():
                return candidate

    return None


def _resolve_manifest_path(
    *,
    manifest_path: Path | str | None,
    resolved_binary: Path,
    binary_dir: Path | str | None,
    root: Path,
    env_map: Mapping[str, str],
) -> Path | None:
    if manifest_path is not None and str(manifest_path).strip():
        candidate = Path(manifest_path)
        return candidate if candidate.is_file() else None

    env_manifest = env_map.get("FRACTALPUS_NATIVE_MANIFEST", "").strip()
    if env_manifest:
        candidate = Path(env_manifest)
        return candidate if candidate.is_file() else None

    search_dirs: list[Path] = [resolved_binary.parent]
    if binary_dir is not None and str(binary_dir).strip():
        bdir = Path(binary_dir)
        if bdir not in search_dirs:
            search_dirs.append(bdir)
    else:
        env_bin_dir = env_map.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
        if env_bin_dir:
            ebdir = Path(env_bin_dir)
            if ebdir not in search_dirs:
                search_dirs.append(ebdir)
    for d in _default_search_dirs(root):
        if d not in search_dirs:
            search_dirs.append(d)

    for directory in search_dirs:
        for filename in _MANIFEST_FILENAMES:
            candidate = directory / filename
            if candidate.is_file():
                return candidate

    return None


def _normalize_manifest_entry_name(name: str) -> str:
    norm = name.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.match(value.strip()))


def _parse_manifest_entries(manifest_file: Path) -> dict[str, str] | None:
    """Parse SHA256SUMS.txt or JSON manifest into ``{entry_name: sha256_lower}``.

    Returns ``None`` if the file cannot be read or is malformed.
    """
    try:
        raw_text = manifest_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    stripped = raw_text.lstrip()
    if not stripped:
        return None

    # JSON manifest detection by suffix or leading brace
    if manifest_file.suffix.lower() == ".json" or stripped.startswith("{"):
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None

        entries: dict[str, str] = {}
        binaries = data.get("binaries")
        if isinstance(binaries, dict):
            for key, val in binaries.items():
                if not isinstance(key, str):
                    continue
                if isinstance(val, str) and _is_valid_sha256_hex(val):
                    entries[_normalize_manifest_entry_name(key)] = val.strip().lower()
                elif isinstance(val, dict):
                    sha = val.get("sha256")
                    if _is_valid_sha256_hex(sha):
                        entries[_normalize_manifest_entry_name(key)] = sha.strip().lower()

        assets = data.get("assets")
        if isinstance(assets, list):
            for item in assets:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                sha = item.get("sha256")
                if isinstance(name, str) and _is_valid_sha256_hex(sha):
                    entries[_normalize_manifest_entry_name(name)] = sha.strip().lower()

        return entries

    # SHA256SUMS.txt format
    entries = {}
    for line in raw_text.splitlines():
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        match = _SHA256SUMS_LINE_RE.match(clean)
        if not match:
            continue
        digest, fname = match.group(1).lower(), _normalize_manifest_entry_name(match.group(2))
        if fname:
            entries[fname] = digest
    return entries


def _lookup_expected_sha256(
    entries: dict[str, str],
    candidate_names: list[str],
) -> str | None:
    if not entries:
        return None

    # Build basename lookup as fallback for relative paths in SHA256SUMS.txt
    basename_map: dict[str, str] = {}
    for key, digest in entries.items():
        base = key.rsplit("/", 1)[-1]
        basename_map.setdefault(base, digest)

    for raw_name in candidate_names:
        norm = _normalize_manifest_entry_name(raw_name)
        if not norm:
            continue
        if norm in entries:
            return entries[norm]
        base = norm.rsplit("/", 1)[-1]
        if base in basename_map:
            return basename_map[base]
    return None


def _compute_file_sha256(file_path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest().lower()


def verify_native_binary(
    binary_path: Path | str | None = None,
    manifest_path: Path | str | None = None,
    expected_name: str | None = None,
    system: str | None = None,
    machine: str | None = None,
    binary_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> VerificationResult:
    """Verify native binary integrity against a SHA-256 manifest (fail-closed)."""
    root = _resolve_repo_root(repo_root)
    env_map = _effective_env(env)

    canonical_name, local_fallback_name = resolve_platform_binary_name(system, machine)
    if canonical_name is None or local_fallback_name is None:
        return VerificationResult(
            verified=False,
            binary_path=str(binary_path) if binary_path is not None else None,
            manifest_path=str(manifest_path) if manifest_path is not None else None,
            expected_sha256=None,
            actual_sha256=None,
            platform_binary=None,
            fallback_reason="unsupported_platform",
        )

    resolved_binary = _resolve_binary_path(
        canonical_name=canonical_name,
        local_fallback_name=local_fallback_name,
        binary_path=binary_path,
        binary_dir=binary_dir,
        root=root,
        env_map=env_map,
    )
    if resolved_binary is None:
        return VerificationResult(
            verified=False,
            binary_path=str(binary_path) if binary_path is not None else None,
            manifest_path=str(manifest_path) if manifest_path is not None else None,
            expected_sha256=None,
            actual_sha256=None,
            platform_binary=canonical_name,
            fallback_reason="binary_missing",
        )

    resolved_manifest = _resolve_manifest_path(
        manifest_path=manifest_path,
        resolved_binary=resolved_binary,
        binary_dir=binary_dir,
        root=root,
        env_map=env_map,
    )
    if resolved_manifest is None:
        return VerificationResult(
            verified=False,
            binary_path=str(resolved_binary),
            manifest_path=str(manifest_path) if manifest_path is not None else None,
            expected_sha256=None,
            actual_sha256=None,
            platform_binary=canonical_name,
            fallback_reason="manifest_missing",
        )

    entries = _parse_manifest_entries(resolved_manifest)
    if entries is None:
        return VerificationResult(
            verified=False,
            binary_path=str(resolved_binary),
            manifest_path=str(resolved_manifest),
            expected_sha256=None,
            actual_sha256=None,
            platform_binary=canonical_name,
            fallback_reason="manifest_missing",
        )

    candidate_names: list[str] = []
    for name in (expected_name, resolved_binary.name, canonical_name, local_fallback_name):
        if name and name not in candidate_names:
            candidate_names.append(name)

    expected_sha256 = _lookup_expected_sha256(entries, candidate_names)
    if expected_sha256 is None or not _is_valid_sha256_hex(expected_sha256):
        return VerificationResult(
            verified=False,
            binary_path=str(resolved_binary),
            manifest_path=str(resolved_manifest),
            expected_sha256=None,
            actual_sha256=None,
            platform_binary=canonical_name,
            fallback_reason="manifest_missing",
        )

    actual_sha256 = _compute_file_sha256(resolved_binary)
    if actual_sha256 is None:
        return VerificationResult(
            verified=False,
            binary_path=str(resolved_binary),
            manifest_path=str(resolved_manifest),
            expected_sha256=expected_sha256,
            actual_sha256=None,
            platform_binary=canonical_name,
            fallback_reason="binary_missing",
        )

    if not hmac.compare_digest(actual_sha256.lower(), expected_sha256.lower()):
        return VerificationResult(
            verified=False,
            binary_path=str(resolved_binary),
            manifest_path=str(resolved_manifest),
            expected_sha256=expected_sha256,
            actual_sha256=actual_sha256,
            platform_binary=canonical_name,
            fallback_reason="sha256_mismatch",
        )

    return VerificationResult(
        verified=True,
        binary_path=str(resolved_binary),
        manifest_path=str(resolved_manifest),
        expected_sha256=expected_sha256,
        actual_sha256=actual_sha256,
        platform_binary=canonical_name,
        fallback_reason=None,
    )


def _resolve_telemetry_path(
    telemetry_path: Path | str | None,
    root: Path,
    env_map: Mapping[str, str],
) -> Path:
    if telemetry_path is not None and str(telemetry_path).strip():
        return Path(telemetry_path)
    env_path = env_map.get("FRACTALPUS_BLOOD_TELEMETRY_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return root / ".ops" / "telemetry" / "blood_calls.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record_blood_call(
    *,
    command: str,
    event_type: str = "compiler_call",
    outcome: str = "ok",
    retries: int = 0,
    duration_ms: float = 0.0,
    sha256_verified: bool = False,
    fallback_reason: str | None = None,
    mode: str = "native",
    worker_slot: str = "",
    telemetry_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Atomically append a single-line JSONL record to the BLOOD_CALLS telemetry log."""
    root = _resolve_repo_root(repo_root)
    env_map = _effective_env(env)
    path = _resolve_telemetry_path(telemetry_path, root, env_map)

    record: dict[str, Any] = {
        "timestamp_utc": _utc_now_iso(),
        "event_type": str(event_type),
        "command": str(command),
        "outcome": str(outcome),
        "retries": int(retries),
        "duration_ms": float(duration_ms),
        "sha256_verified": bool(sha256_verified),
        "fallback_reason": fallback_reason,
        "mode": str(mode),
        "worker_slot": str(worker_slot),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(str(path), flags, 0o644)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)

    return record


def _safe_record_telemetry(**kwargs: Any) -> None:
    try:
        record_blood_call(**kwargs)
    except OSError:
        pass


def evaluate_circuit_breaker(
    telemetry_path: Path | str | None = None,
    *,
    python_baseline_retries: float = 1.0,
    threshold_multiplier: float = 4.0,
    ci_broken_hours: float = 0.0,
    soundness_incidents: int = 0,
    blood_retry_rate: float | None = None,
) -> dict[str, Any]:
    """Evaluate the 4x Blood vs. Python retry circuit breaker (Hazard Guard #10)."""
    blood_calls_count = 0
    retry_values: list[float] = []

    if telemetry_path is not None:
        path = Path(telemetry_path)
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                content = ""
            for line in content.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("event_type") == "compiler_call":
                    blood_calls_count += 1
                    retries_val = entry.get("retries", 0)
                    if isinstance(retries_val, (int, float)) and not isinstance(retries_val, bool):
                        retry_values.append(float(retries_val))

    observed_retry_rate = (
        sum(retry_values) / len(retry_values) if retry_values else 0.0
    )
    effective_retry_rate = (
        float(blood_retry_rate) if blood_retry_rate is not None else observed_retry_rate
    )

    if python_baseline_retries > 0:
        retry_ratio = effective_retry_rate / python_baseline_retries
    else:
        retry_ratio = float("inf") if effective_retry_rate > 0 else 0.0

    reasons: list[str] = []
    if retry_ratio > threshold_multiplier:
        reasons.append(
            f"retry_ratio {retry_ratio:.4f} exceeded threshold_multiplier {threshold_multiplier:.4f}"
        )
    if ci_broken_hours > _CI_BROKEN_HOURS_THRESHOLD:
        reasons.append(
            f"ci_broken_hours {ci_broken_hours:.2f} exceeded {_CI_BROKEN_HOURS_THRESHOLD:.2f}"
        )
    if soundness_incidents > 0:
        reasons.append(f"soundness_incidents {soundness_incidents} > 0")

    tripped = bool(reasons)
    return {
        "tripped": tripped,
        "pause_wave2": tripped,
        "reasons": reasons,
        "blood_calls_count": blood_calls_count,
        "blood_retry_rate": effective_retry_rate,
        "python_baseline_retries": float(python_baseline_retries),
        "retry_ratio": retry_ratio,
        "threshold_multiplier": float(threshold_multiplier),
        "ci_broken_hours": float(ci_broken_hours),
        "soundness_incidents": int(soundness_incidents),
    }


def _build_native_command(target: str, binary_path: str, args: list[str]) -> list[str]:
    if target == "cli":
        return [binary_path, *args]
    if target == "pre-tool-use":
        return [binary_path, "hook-pre", *args]
    if target == "post-tool-use":
        return [binary_path, "hook-post", *args]
    if target == "pre-invocation":
        return [binary_path, "hook-pre-invocation", *args]
    if target == "guard-safety":
        return [binary_path, "hook-pre", *args]
    raise ValueError(f"Unsupported dispatch target: {target!r}")


def _build_python_command(target: str, root: Path, args: list[str]) -> list[str]:
    if target == "cli":
        cli_script = root / "scripts" / "fractalpus_cli.py"
        if cli_script.is_file():
            return [sys.executable, "-B", str(cli_script), *args]
        return [sys.executable, "-B", "-m", "fractalpus.cli", *args]
    if target == "pre-tool-use":
        dispatcher = root / "hooks" / "pre_tool_use_dispatcher.py"
        if dispatcher.is_file():
            return [sys.executable, "-B", str(dispatcher), *args]
        guard = root / "hooks" / "guard_universal_safety.py"
        return [sys.executable, "-B", str(guard), *args]
    if target == "post-tool-use":
        return [sys.executable, "-B", str(root / "hooks" / "post_tool_use_dispatcher.py"), *args]
    if target == "pre-invocation":
        return [sys.executable, "-B", str(root / "hooks" / "pre_invocation_dispatcher.py"), *args]
    if target == "guard-safety":
        return [sys.executable, "-B", str(root / "hooks" / "guard_universal_safety.py"), *args]
    raise ValueError(f"Unsupported dispatch target: {target!r}")


def _run_subprocess(
    command: list[str],
    *,
    stdin_bytes: bytes | None,
    env: Mapping[str, str] | None,
) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(
        command,
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env) if env is not None else None,
        check=False,
    )
    return proc.returncode, proc.stdout or b"", proc.stderr or b""


def _is_native_disabled(disable_native: bool | None, env_map: Mapping[str, str]) -> bool:
    if disable_native is True:
        return True
    if disable_native is False:
        return False
    if _POLICY.is_native_blood_disabled(env=env_map):
        return True
    return env_map.get("FRACTALPUS_DISABLE_NATIVE", "").strip().lower() in _POLICY.DEFAULT_OPT_OUT_TRUTHY


def dispatch(
    target: str,
    args: list[str] | None = None,
    *,
    stdin_bytes: bytes | None = None,
    binary_path: Path | str | None = None,
    binary_dir: Path | str | None = None,
    manifest_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    telemetry_path: Path | str | None = None,
    worker_slot: str = "",
    system: str | None = None,
    machine: str | None = None,
    disable_native: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> DispatchResult:
    """Dispatch a CLI or hook target via verified native binary or pure-Python fallback."""
    if target not in VALID_TARGETS:
        raise ValueError(f"Unsupported dispatch target: {target!r}")

    call_args = list(args) if args is not None else []
    root = _resolve_repo_root(repo_root)
    env_map = _effective_env(env)
    start_ns = time.perf_counter_ns()

    sha256_verified = False
    fallback_reason: str | None = None

    if _is_native_disabled(disable_native, env_map):
        fallback_reason = "native_disabled"
    else:
        verification = verify_native_binary(
            binary_path=binary_path,
            manifest_path=manifest_path,
            system=system,
            machine=machine,
            binary_dir=binary_dir,
            repo_root=root,
            env=env_map,
        )
        sha256_verified = verification.verified
        gate = _POLICY.evaluate_native_dispatch_gate(
            verified=verification.verified,
            has_binary=verification.binary_path is not None,
            tampered=(verification.fallback_reason == "sha256_mismatch"),
            verification_reason=verification.fallback_reason or "",
        )
        if gate.allow_native and verification.binary_path is not None:
            native_cmd = _build_native_command(target, verification.binary_path, call_args)
            exit_code: int | None = None
            out_bytes = b""
            err_bytes = b""
            os_error_msg: str | None = None
            try:
                exit_code, out_bytes, err_bytes = _run_subprocess(
                    native_cmd,
                    stdin_bytes=stdin_bytes,
                    env=env,
                )
            except OSError as exc:
                os_error_msg = str(exc)

            outcome = _POLICY.classify_native_process_outcome(
                returncode=exit_code,
                os_error=os_error_msg,
                fallback_on_nonzero=False,
            )
            if os_error_msg is not None:
                fallback_reason = "native_spawn_error"
            elif outcome.should_fallback or exit_code is None:
                fallback_reason = outcome.reason
            else:
                duration_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)
                result = DispatchResult(
                    mode="native",
                    exit_code=exit_code,
                    stdout=out_bytes.decode("utf-8", errors="replace"),
                    stderr=err_bytes.decode("utf-8", errors="replace"),
                    sha256_verified=True,
                    fallback_reason=None,
                    duration_ms=duration_ms,
                    command=native_cmd,
                    target=target,
                    stdout_bytes=out_bytes,
                    stderr_bytes=err_bytes,
                )
                _safe_record_telemetry(
                    command=" ".join(native_cmd),
                    event_type="dispatch",
                    outcome="ok" if exit_code == 0 else f"exit_{exit_code}",
                    retries=0,
                    duration_ms=duration_ms,
                    sha256_verified=True,
                    fallback_reason=None,
                    mode="native",
                    worker_slot=worker_slot,
                    telemetry_path=telemetry_path,
                    repo_root=root,
                    env=env_map,
                )
                return result
        else:
            fallback_reason = gate.reason

    python_cmd = _build_python_command(target, root, call_args)
    exit_code, out_bytes, err_bytes = _run_subprocess(
        python_cmd,
        stdin_bytes=stdin_bytes,
        env=env,
    )
    duration_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)

    result = DispatchResult(
        mode="python_fallback",
        exit_code=exit_code,
        stdout=out_bytes.decode("utf-8", errors="replace"),
        stderr=err_bytes.decode("utf-8", errors="replace"),
        sha256_verified=sha256_verified,
        fallback_reason=fallback_reason,
        duration_ms=duration_ms,
        command=python_cmd,
        target=target,
        stdout_bytes=out_bytes,
        stderr_bytes=err_bytes,
    )
    _safe_record_telemetry(
        command=" ".join(python_cmd),
        event_type="dispatch",
        outcome="ok" if exit_code == 0 else f"exit_{exit_code}",
        retries=0,
        duration_ms=duration_ms,
        sha256_verified=sha256_verified,
        fallback_reason=fallback_reason,
        mode="python_fallback",
        worker_slot=worker_slot,
        telemetry_path=telemetry_path,
        repo_root=root,
        env=env_map,
    )
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dual_mode_dispatch",
        description="Fractalpus dual-mode native/Python dispatcher and telemetry guard.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_dispatch = sub.add_parser("dispatch", help="Dispatch a CLI or hook target.")
    p_dispatch.add_argument("--target", required=True, choices=VALID_TARGETS)
    p_dispatch.add_argument("--binary-path", default=None)
    p_dispatch.add_argument("--binary-dir", default=None)
    p_dispatch.add_argument("--manifest-path", default=None)
    p_dispatch.add_argument("--telemetry-path", default=None)
    p_dispatch.add_argument("--worker-slot", default="")
    p_dispatch.add_argument("--system", default=None)
    p_dispatch.add_argument("--machine", default=None)
    p_dispatch.add_argument("--json", action="store_true", dest="as_json")
    p_dispatch.add_argument("args", nargs=argparse.REMAINDER)

    p_verify = sub.add_parser("verify", help="Verify native binary SHA-256 against manifest.")
    p_verify.add_argument("--binary-path", default=None)
    p_verify.add_argument("--binary-dir", default=None)
    p_verify.add_argument("--manifest-path", default=None)
    p_verify.add_argument("--system", default=None)
    p_verify.add_argument("--machine", default=None)
    p_verify.add_argument("--json", action="store_true", dest="as_json")

    p_record = sub.add_parser("record-blood-call", help="Append a BLOOD_CALLS telemetry record.")
    p_record.add_argument("--command", required=True)
    p_record.add_argument("--event-type", default="compiler_call")
    p_record.add_argument("--outcome", default="ok")
    p_record.add_argument("--retries", type=int, default=0)
    p_record.add_argument("--duration-ms", type=float, default=0.0)
    p_record.add_argument("--worker-slot", default="")
    p_record.add_argument("--telemetry-path", default=None)
    p_record.add_argument("--json", action="store_true", dest="as_json")

    p_cb = sub.add_parser("circuit-breaker", help="Evaluate the 4x Blood retry circuit breaker.")
    p_cb.add_argument("--telemetry-path", default=None)
    p_cb.add_argument("--python-baseline-retries", type=float, default=1.0)
    p_cb.add_argument("--threshold-multiplier", type=float, default=4.0)
    p_cb.add_argument("--blood-retry-rate", type=float, default=None)
    p_cb.add_argument("--ci-broken-hours", type=float, default=0.0)
    p_cb.add_argument("--soundness-incidents", type=int, default=0)
    p_cb.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _main_dispatch(ns: argparse.Namespace) -> int:
    raw_args = list(ns.args or [])
    if raw_args and raw_args[0] == "--":
        raw_args = raw_args[1:]

    stdin_bytes: bytes | None = None
    if not sys.stdin.isatty():
        stdin_bytes = sys.stdin.buffer.read()

    result = dispatch(
        target=ns.target,
        args=raw_args,
        stdin_bytes=stdin_bytes,
        binary_path=ns.binary_path,
        binary_dir=ns.binary_dir,
        manifest_path=ns.manifest_path,
        telemetry_path=ns.telemetry_path,
        worker_slot=ns.worker_slot,
        system=ns.system,
        machine=ns.machine,
    )

    if ns.as_json:
        sys.stdout.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        if result.stdout_bytes:
            sys.stdout.buffer.write(result.stdout_bytes)
            sys.stdout.buffer.flush()
        if result.stderr_bytes:
            sys.stderr.buffer.write(result.stderr_bytes)
            sys.stderr.buffer.flush()
    return int(result.exit_code)


def _main_verify(ns: argparse.Namespace) -> int:
    result = verify_native_binary(
        binary_path=ns.binary_path,
        manifest_path=ns.manifest_path,
        system=ns.system,
        machine=ns.machine,
        binary_dir=ns.binary_dir,
    )
    if ns.as_json:
        sys.stdout.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
    else:
        status = "VERIFIED" if result.verified else f"UNVERIFIED ({result.fallback_reason})"
        sys.stdout.write(f"{status}\n")
    return 0 if result.verified else 1


def _main_record(ns: argparse.Namespace) -> int:
    record = record_blood_call(
        command=ns.command,
        event_type=ns.event_type,
        outcome=ns.outcome,
        retries=ns.retries,
        duration_ms=ns.duration_ms,
        worker_slot=ns.worker_slot,
        telemetry_path=ns.telemetry_path,
    )
    if ns.as_json:
        sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
    return 0


def _main_circuit_breaker(ns: argparse.Namespace) -> int:
    tpath = ns.telemetry_path
    if tpath is None:
        env_path = os.environ.get("FRACTALPUS_BLOOD_TELEMETRY_PATH", "").strip()
        if env_path:
            tpath = env_path
        else:
            tpath = _default_repo_root() / ".ops" / "telemetry" / "blood_calls.jsonl"

    result = evaluate_circuit_breaker(
        telemetry_path=tpath,
        python_baseline_retries=ns.python_baseline_retries,
        threshold_multiplier=ns.threshold_multiplier,
        ci_broken_hours=ns.ci_broken_hours,
        soundness_incidents=ns.soundness_incidents,
        blood_retry_rate=ns.blood_retry_rate,
    )
    if ns.as_json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    else:
        state = "TRIPPED" if result["tripped"] else "OK"
        sys.stdout.write(
            f"{state} retry_ratio={result['retry_ratio']:.4f} "
            f"blood_calls_count={result['blood_calls_count']}\n"
        )
    return 2 if result["tripped"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    ns = parser.parse_args(argv)
    if ns.subcommand == "dispatch":
        return _main_dispatch(ns)
    if ns.subcommand == "verify":
        return _main_verify(ns)
    if ns.subcommand == "record-blood-call":
        return _main_record(ns)
    if ns.subcommand == "circuit-breaker":
        return _main_circuit_breaker(ns)
    parser.error(f"Unknown subcommand: {ns.subcommand}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
