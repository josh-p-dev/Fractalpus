"""Fail-closed subprocess hook sandbox enforcer.

Pure Python 3.10+ standard library implementation providing:
- Pre-spawn command validation (empty command, shell injection, forbidden paths,
  symlink escape, and allowed-root containment).
- Case-insensitive secret environment variable scrubbing with exact allowlist bypass.
- Sandboxed execution via ``subprocess.Popen(..., shell=False)`` with timeout
  enforcement and best-effort cross-platform peak RSS measurement.
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

ERR_HOOK_EMPTY_COMMAND: Final[str] = "HOOK_EMPTY_COMMAND"
ERR_HOOK_SHELL_INJECTION: Final[str] = "HOOK_SHELL_INJECTION"
ERR_HOOK_FORBIDDEN_PATH: Final[str] = "HOOK_FORBIDDEN_PATH"
ERR_HOOK_SYMLINK_ESCAPE: Final[str] = "HOOK_SYMLINK_ESCAPE"
ERR_HOOK_PATH_OUTSIDE_ROOT: Final[str] = "HOOK_PATH_OUTSIDE_ROOT"
ERR_HOOK_TIMEOUT: Final[str] = "HOOK_TIMEOUT"
ERR_HOOK_MEMORY_EXCEEDED: Final[str] = "HOOK_MEMORY_EXCEEDED"
ERR_HOOK_SPAWN_FAILED: Final[str] = "HOOK_SPAWN_FAILED"

DEFAULT_FORBIDDEN_PATH_PATTERNS: Final[tuple[str, ...]] = (
    ".ssh",
    ".aws",
    ".env",
    ".gnupg",
    ".kube",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secrets",
)

DEFAULT_SECRET_ENV_PATTERNS: Final[tuple[str, ...]] = (
    "*_KEY",
    "*_TOKEN",
    "*_SECRET",
    "*_PASSWORD",
    "*_CREDENTIAL",
    "*_CREDENTIALS",
    "*_AUTH",
    "AWS_*",
    "GITHUB_TOKEN",
    "OPENAI_*",
    "ANTHROPIC_*",
    "OPENROUTER_*",
    "GEMINI_*",
)

_RAW_SHELL_METACHARS: Final[tuple[str, ...]] = (
    "&&",
    "||",
    ";",
    "|",
    "`",
    "$(",
    ">",
    "<",
    "\n",
    "\r",
    "\x00",
)

_ARG_SHELL_TOKENS: Final[tuple[str, ...]] = (
    "&&",
    "||",
    ";",
    "|",
    "`",
    "$(",
    ">",
    "<",
    "\n",
    "\r",
)

_POSIX_SHELLS: Final[frozenset[str]] = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_CMD_SHELLS: Final[frozenset[str]] = frozenset({"cmd", "cmd.exe"})
_POWERSHELL_SHELLS: Final[frozenset[str]] = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_POWERSHELL_EXEC_FLAGS: Final[frozenset[str]] = frozenset({"-command", "-c", "-encodedcommand"})
_TOKEN_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\s\"'(),;:={}\[\]]+")
_DRIVE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")


class HookSandboxError(ValueError):
    """Raised when hook sandbox policy configuration is invalid."""

    def __init__(self, error_code: str, detail: str) -> None:
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"{error_code}: {detail}")


@dataclass(frozen=True, slots=True)
class HookSandboxPolicy:
    """Configuration policy for validating and running a sandboxed hook."""

    allowed_roots: tuple[str, ...] = ()
    forbidden_path_patterns: tuple[str, ...] = DEFAULT_FORBIDDEN_PATH_PATTERNS
    secret_env_patterns: tuple[str, ...] = DEFAULT_SECRET_ENV_PATTERNS
    env_allowlist: tuple[str, ...] = ()
    timeout_seconds: float = 30.0
    memory_limit_bytes: int | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise HookSandboxError(
                ERR_HOOK_SPAWN_FAILED,
                f"timeout_seconds must be a finite positive number, got {self.timeout_seconds!r}",
            )
        if self.memory_limit_bytes is not None and (
            isinstance(self.memory_limit_bytes, bool)
            or not isinstance(self.memory_limit_bytes, int)
            or self.memory_limit_bytes <= 0
        ):
            raise HookSandboxError(
                ERR_HOOK_SPAWN_FAILED,
                f"memory_limit_bytes must be None or a positive int, got {self.memory_limit_bytes!r}",
            )


@dataclass(frozen=True, slots=True)
class HookValidationResult:
    """Outcome of pre-spawn hook command validation."""

    allowed: bool
    error_code: str | None
    reason: str
    command: tuple[str, ...]
    cwd: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "error_code": self.error_code,
            "reason": self.reason,
            "command": list(self.command),
            "cwd": self.cwd,
        }


@dataclass(frozen=True, slots=True)
class HookSandboxReceipt:
    """Receipt returned after validating and optionally executing a hook."""

    allowed: bool
    ok: bool
    error_code: str | None
    reason: str
    command: tuple[str, ...]
    cwd: str | None
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    memory_exceeded: bool
    peak_rss_bytes: int | None
    scrubbed_env_keys: tuple[str, ...]
    duration_ms: float
    started_utc: str
    finished_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "ok": self.ok,
            "error_code": self.error_code,
            "reason": self.reason,
            "command": list(self.command),
            "cwd": self.cwd,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "memory_exceeded": self.memory_exceeded,
            "peak_rss_bytes": self.peak_rss_bytes,
            "scrubbed_env_keys": list(self.scrubbed_env_keys),
            "duration_ms": self.duration_ms,
            "started_utc": self.started_utc,
            "finished_utc": self.finished_utc,
        }


def _should_scrub_key(
    key: str,
    lower_patterns: tuple[str, ...],
    allowlist_lower: frozenset[str],
) -> bool:
    key_lower = key.lower()
    if key_lower in allowlist_lower:
        return False
    return any(fnmatch.fnmatchcase(key_lower, pat) for pat in lower_patterns)


def identify_scrubbed_env_keys(
    env: Mapping[str, str] | None,
    policy: HookSandboxPolicy,
) -> tuple[str, ...]:
    """Return sorted environment variable names that would be scrubbed by policy."""
    if not env:
        return ()
    lower_patterns = tuple(p.lower() for p in policy.secret_env_patterns)
    allowlist_lower = frozenset(k.lower() for k in policy.env_allowlist)
    return tuple(sorted(k for k in env if _should_scrub_key(k, lower_patterns, allowlist_lower)))


def scrub_sandbox_env(
    env: Mapping[str, str] | None,
    policy: HookSandboxPolicy,
) -> dict[str, str]:
    """Return a copy of ``env`` with secret keys removed per ``policy``."""
    if not env:
        return {}
    lower_patterns = tuple(p.lower() for p in policy.secret_env_patterns)
    allowlist_lower = frozenset(k.lower() for k in policy.env_allowlist)
    return {
        k: v
        for k, v in env.items()
        if not _should_scrub_key(k, lower_patterns, allowlist_lower)
    }


def _exe_basename_lower(executable: str) -> str:
    return os.path.basename(executable.replace("\\", "/")).lower()


def _is_python_executable(executable: str) -> bool:
    return _exe_basename_lower(executable).startswith("python")


def _is_shell_wrapper(parts: tuple[str, ...]) -> str | None:
    exe = _exe_basename_lower(parts[0])
    stem = exe.removesuffix(".exe")
    lower_args = [arg.lower() for arg in parts[1:]]

    if stem in _POSIX_SHELLS and any(
        arg == "-c" or (arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:])
        for arg in lower_args
    ):
        return f"shell wrapper invocation '{exe}' with -c is forbidden"

    if exe in _CMD_SHELLS and "/c" in lower_args:
        return f"shell wrapper invocation '{exe}' with /c is forbidden"

    if exe in _POWERSHELL_SHELLS and any(arg in _POWERSHELL_EXEC_FLAGS for arg in lower_args):
        return f"shell wrapper invocation '{exe}' with command execution flag is forbidden"

    return None


def _matches_forbidden_candidate(candidate: str, patterns: tuple[str, ...]) -> str | None:
    norm = candidate.replace("\\", "/").lower()
    if not norm:
        return None
    segments = [seg for seg in norm.split("/") if seg]
    basename = segments[-1] if segments else norm

    for raw_pattern in patterns:
        pat = raw_pattern.replace("\\", "/").strip().lower()
        if not pat:
            continue
        if any(ch in pat for ch in "*?["):
            if (
                fnmatch.fnmatchcase(norm, pat)
                or fnmatch.fnmatchcase(basename, pat)
                or any(fnmatch.fnmatchcase(seg, pat) for seg in segments)
            ):
                return raw_pattern
            continue
        if "/" in pat:
            if pat in norm:
                return raw_pattern
            continue
        if pat in segments or basename == pat or basename.startswith(f"{pat}."):
            return raw_pattern
    return None


def _find_forbidden_path(value: str, patterns: tuple[str, ...]) -> str | None:
    if not patterns:
        return None
    direct = _matches_forbidden_candidate(value, patterns)
    if direct is not None:
        return direct
    for token in _TOKEN_SPLIT_RE.split(value):
        if token and token != value:
            hit = _matches_forbidden_candidate(token, patterns)
            if hit is not None:
                return hit
    return None


def _looks_path_like(arg: str, base_dir: Path) -> bool:
    if not arg or arg.startswith("-"):
        return False
    if "/" in arg or "\\" in arg:
        return True
    if arg.startswith((".", "~")):
        return True
    if os.path.isabs(arg) or _DRIVE_PREFIX_RE.match(arg):
        return True
    try:
        candidate = base_dir / arg
        return os.path.lexists(candidate)
    except OSError:
        return False


def _extract_path_candidates(arg: str, base_dir: Path) -> list[str]:
    if arg.startswith("-") and "=" in arg:
        _, value = arg.split("=", 1)
        if _looks_path_like(value, base_dir):
            return [value]
        return []
    if _looks_path_like(arg, base_dir):
        return [arg]
    return []


def _resolve_allowed_roots(allowed_roots: tuple[str, ...]) -> tuple[Path, ...]:
    resolved: list[Path] = []
    for root in allowed_roots:
        if not root:
            continue
        resolved.append(Path(root).expanduser().resolve(strict=False))
    return tuple(resolved)


def _is_within_any(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _check_path_containment(
    raw_path: str,
    *,
    base_dir: Path,
    allowed_roots: tuple[Path, ...],
    label: str,
) -> tuple[str | None, str]:
    expanded = Path(raw_path).expanduser()
    candidate = expanded if expanded.is_absolute() else base_dir / expanded

    # Check symlink escape on the target itself.
    try:
        is_target_link = os.path.islink(candidate)
    except OSError:
        is_target_link = False

    resolved = candidate.resolve(strict=False)

    if is_target_link:
        if allowed_roots:
            if not _is_within_any(resolved, allowed_roots):
                return (
                    ERR_HOOK_SYMLINK_ESCAPE,
                    f"{label} symlink '{raw_path}' escapes allowed_roots",
                )
        else:
            parent_resolved = candidate.parent.resolve(strict=False)
            if not resolved.is_relative_to(parent_resolved):
                return (
                    ERR_HOOK_SYMLINK_ESCAPE,
                    f"{label} symlink '{raw_path}' escapes its parent directory",
                )

    # Check intermediate parent symlinks strictly inside/below allowed_roots
    # (or inside base_dir when allowed_roots is empty).
    current = candidate.parent
    checked: set[Path] = set()
    while current not in checked and current != current.parent:
        checked.add(current)
        if allowed_roots:
            current_norm = Path(os.path.normpath(str(current)))
            if any(current_norm == root for root in allowed_roots):
                break
            in_scope = any(
                current_norm.is_relative_to(root) for root in allowed_roots
            )
            if not in_scope:
                break
        else:
            if current == base_dir:
                break
        try:
            is_parent_link = os.path.islink(current)
        except OSError:
            is_parent_link = False
        if is_parent_link:
            parent_target = current.resolve(strict=False)
            if allowed_roots:
                if not _is_within_any(parent_target, allowed_roots):
                    return (
                        ERR_HOOK_SYMLINK_ESCAPE,
                        f"{label} traverses symlink '{current}' escaping allowed_roots",
                    )
            else:
                if not parent_target.is_relative_to(current.parent.resolve(strict=False)):
                    return (
                        ERR_HOOK_SYMLINK_ESCAPE,
                        f"{label} traverses symlink '{current}' escaping its parent directory",
                    )
        current = current.parent

    if allowed_roots and not _is_within_any(resolved, allowed_roots):
        return (
            ERR_HOOK_PATH_OUTSIDE_ROOT,
            f"{label} '{raw_path}' resolves outside allowed_roots",
        )

    return None, ""


def _deny(
    error_code: str,
    reason: str,
    command: tuple[str, ...] = (),
    cwd: str | None = None,
) -> HookValidationResult:
    return HookValidationResult(
        allowed=False,
        error_code=error_code,
        reason=reason,
        command=command,
        cwd=cwd,
    )


def validate_hook_command(
    command: Sequence[str] | str,
    policy: HookSandboxPolicy,
    *,
    cwd: Path | str | None = None,
) -> HookValidationResult:
    """Validate a hook command and optional cwd against ``policy`` before spawning."""
    cwd_str = str(cwd) if cwd is not None else None

    if isinstance(command, str):
        if not command.strip():
            return _deny(ERR_HOOK_EMPTY_COMMAND, "command string is empty", (), cwd_str)
        for token in _RAW_SHELL_METACHARS:
            if token in command:
                return _deny(
                    ERR_HOOK_SHELL_INJECTION,
                    f"command string contains forbidden shell metacharacter {token!r}",
                    (),
                    cwd_str,
                )
        try:
            parsed = shlex.split(command, posix=(os.name != "nt"))
        except ValueError as exc:
            return _deny(
                ERR_HOOK_SHELL_INJECTION,
                f"command string failed shell-safe tokenization: {exc}",
                (),
                cwd_str,
            )
        if not parsed or not parsed[0].strip():
            return _deny(ERR_HOOK_EMPTY_COMMAND, "parsed command is empty", (), cwd_str)
        parts = tuple(parsed)
    else:
        if not command:
            return _deny(ERR_HOOK_EMPTY_COMMAND, "command sequence is empty", (), cwd_str)
        for item in command:
            if not isinstance(item, str):
                return _deny(
                    ERR_HOOK_SPAWN_FAILED,
                    f"command arguments must be strings, got {type(item).__name__}",
                    (),
                    cwd_str,
                )
        parts = tuple(command)
        if not parts[0].strip():
            return _deny(ERR_HOOK_EMPTY_COMMAND, "command executable is empty", parts, cwd_str)

    # Reject NUL bytes in every argument unconditionally.
    for idx, arg in enumerate(parts):
        if "\x00" in arg:
            return _deny(
                ERR_HOOK_SHELL_INJECTION,
                f"argument {idx} contains NUL byte",
                parts,
                cwd_str,
            )

    # Reject standalone shell-wrapper invocations.
    wrapper_reason = _is_shell_wrapper(parts)
    if wrapper_reason is not None:
        return _deny(ERR_HOOK_SHELL_INJECTION, wrapper_reason, parts, cwd_str)

    is_python = _is_python_executable(parts[0])

    # Reject shell injection tokens in args, allowing ';' only in the code string
    # immediately following '-c' when command[0] basename starts with 'python'.
    for idx, arg in enumerate(parts):
        is_python_dash_c_code = is_python and idx >= 2 and parts[idx - 1] == "-c"
        for token in _ARG_SHELL_TOKENS:
            if token == ";" and is_python_dash_c_code:
                continue
            if token in arg:
                return _deny(
                    ERR_HOOK_SHELL_INJECTION,
                    f"argument {idx} contains forbidden shell token {token!r}",
                    parts,
                    cwd_str,
                )

    # Forbidden path checks on cwd and every argument.
    if cwd_str is not None:
        hit = _find_forbidden_path(cwd_str, policy.forbidden_path_patterns)
        if hit is not None:
            return _deny(
                ERR_HOOK_FORBIDDEN_PATH,
                f"cwd matches forbidden path pattern {hit!r}",
                parts,
                cwd_str,
            )

    for idx, arg in enumerate(parts):
        hit = _find_forbidden_path(arg, policy.forbidden_path_patterns)
        if hit is not None:
            return _deny(
                ERR_HOOK_FORBIDDEN_PATH,
                f"argument {idx} matches forbidden path pattern {hit!r}",
                parts,
                cwd_str,
            )

    # Symlink escape and allowed_roots containment checks.
    allowed_roots = _resolve_allowed_roots(policy.allowed_roots)
    base_dir = Path.cwd().resolve(strict=False)
    resolved_cwd_str: str | None = None

    if cwd_str is not None:
        err_code, err_reason = _check_path_containment(
            cwd_str,
            base_dir=base_dir,
            allowed_roots=allowed_roots,
            label="cwd",
        )
        if err_code is not None:
            return _deny(err_code, err_reason, parts, cwd_str)
        cwd_path = Path(cwd_str).expanduser()
        base_dir = (cwd_path if cwd_path.is_absolute() else base_dir / cwd_path).resolve(
            strict=False
        )
        resolved_cwd_str = str(base_dir)

    for idx in range(1, len(parts)):
        arg = parts[idx]
        if is_python and idx >= 2 and parts[idx - 1] == "-c":
            continue
        for candidate in _extract_path_candidates(arg, base_dir):
            err_code, err_reason = _check_path_containment(
                candidate,
                base_dir=base_dir,
                allowed_roots=allowed_roots,
                label=f"argument {idx}",
            )
            if err_code is not None:
                return _deny(err_code, err_reason, parts, resolved_cwd_str or cwd_str)

    return HookValidationResult(
        allowed=True,
        error_code=None,
        reason="ok",
        command=parts,
        cwd=resolved_cwd_str,
    )


def _measure_windows_peak_rss(proc: subprocess.Popen[str]) -> int | None:
    try:
        import ctypes
        from ctypes import wintypes

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        handle = getattr(proc, "_handle", None)
        if handle is None:
            return None

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        get_mem_info = getattr(kernel32, "K32GetProcessMemoryInfo", None)
        if get_mem_info is None:
            psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
            get_mem_info = psapi.GetProcessMemoryInfo

        ok = get_mem_info(
            wintypes.HANDLE(int(handle)),
            ctypes.byref(counters),
            counters.cb,
        )
        if not ok:
            return None
        return int(counters.PeakWorkingSetSize)
    except Exception:  # noqa: BLE001
        return None


def _measure_posix_peak_rss() -> int | None:
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        rss = int(usage.ru_maxrss)
        if sys.platform == "darwin":
            return rss
        return rss * 1024
    except Exception:  # noqa: BLE001
        return None


def _measure_peak_rss_bytes(proc: subprocess.Popen[str]) -> int | None:
    if os.name == "nt":
        return _measure_windows_peak_rss(proc)
    if os.name == "posix":
        return _measure_posix_peak_rss()
    return None


def run_sandboxed_hook(
    command: Sequence[str] | str,
    policy: HookSandboxPolicy,
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | None = None,
) -> HookSandboxReceipt:
    """Validate and execute a hook command under ``policy`` with ``shell=False``."""
    started_utc = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()

    source_env: Mapping[str, str] = os.environ if env is None else env
    scrubbed_env_keys = identify_scrubbed_env_keys(source_env, policy)
    clean_env = scrub_sandbox_env(source_env, policy)

    validation = validate_hook_command(command, policy, cwd=cwd)
    if not validation.allowed:
        finished_utc = datetime.now(timezone.utc).isoformat()
        duration_ms = (time.monotonic() - t0) * 1000.0
        return HookSandboxReceipt(
            allowed=False,
            ok=False,
            error_code=validation.error_code,
            reason=validation.reason,
            command=validation.command,
            cwd=validation.cwd,
            returncode=None,
            stdout="",
            stderr="",
            timed_out=False,
            memory_exceeded=False,
            peak_rss_bytes=None,
            scrubbed_env_keys=scrubbed_env_keys,
            duration_ms=duration_ms,
            started_utc=started_utc,
            finished_utc=finished_utc,
        )

    stdin_mode = subprocess.PIPE if input_data is not None else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            list(validation.command),
            shell=False,
            stdin=stdin_mode,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=validation.cwd,
            env=clean_env,
        )
    except (OSError, ValueError) as exc:
        finished_utc = datetime.now(timezone.utc).isoformat()
        duration_ms = (time.monotonic() - t0) * 1000.0
        return HookSandboxReceipt(
            allowed=True,
            ok=False,
            error_code=ERR_HOOK_SPAWN_FAILED,
            reason=f"failed to spawn hook: {exc}",
            command=validation.command,
            cwd=validation.cwd,
            returncode=None,
            stdout="",
            stderr="",
            timed_out=False,
            memory_exceeded=False,
            peak_rss_bytes=None,
            scrubbed_env_keys=scrubbed_env_keys,
            duration_ms=duration_ms,
            started_utc=started_utc,
            finished_utc=finished_utc,
        )

    timed_out = False
    stdout = ""
    stderr = ""
    peak_rss_bytes: int | None = None

    try:
        stdout, stderr = proc.communicate(
            input=input_data,
            timeout=policy.timeout_seconds,
        )
        peak_rss_bytes = _measure_peak_rss_bytes(proc)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass
        try:
            out_after, err_after = proc.communicate()
            stdout = out_after or ""
            stderr = err_after or ""
        except Exception:  # noqa: BLE001
            stdout = ""
            stderr = ""
        peak_rss_bytes = _measure_peak_rss_bytes(proc)

    finished_utc = datetime.now(timezone.utc).isoformat()
    duration_ms = (time.monotonic() - t0) * 1000.0

    if timed_out:
        return HookSandboxReceipt(
            allowed=True,
            ok=False,
            error_code=ERR_HOOK_TIMEOUT,
            reason=f"hook exceeded timeout of {policy.timeout_seconds}s",
            command=validation.command,
            cwd=validation.cwd,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            memory_exceeded=False,
            peak_rss_bytes=peak_rss_bytes,
            scrubbed_env_keys=scrubbed_env_keys,
            duration_ms=duration_ms,
            started_utc=started_utc,
            finished_utc=finished_utc,
        )

    memory_exceeded = (
        policy.memory_limit_bytes is not None
        and peak_rss_bytes is not None
        and peak_rss_bytes > policy.memory_limit_bytes
    )
    if memory_exceeded:
        return HookSandboxReceipt(
            allowed=True,
            ok=False,
            error_code=ERR_HOOK_MEMORY_EXCEEDED,
            reason=(
                f"peak RSS {peak_rss_bytes} bytes exceeded "
                f"memory_limit_bytes {policy.memory_limit_bytes}"
            ),
            command=validation.command,
            cwd=validation.cwd,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            memory_exceeded=True,
            peak_rss_bytes=peak_rss_bytes,
            scrubbed_env_keys=scrubbed_env_keys,
            duration_ms=duration_ms,
            started_utc=started_utc,
            finished_utc=finished_utc,
        )

    ok = proc.returncode == 0
    return HookSandboxReceipt(
        allowed=True,
        ok=ok,
        error_code=None,
        reason="ok" if ok else f"exit code {proc.returncode}",
        command=validation.command,
        cwd=validation.cwd,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        memory_exceeded=False,
        peak_rss_bytes=peak_rss_bytes,
        scrubbed_env_keys=scrubbed_env_keys,
        duration_ms=duration_ms,
        started_utc=started_utc,
        finished_utc=finished_utc,
    )


def verify_sandbox_isolation_pqc(
    policy: HookSandboxPolicy,
    *,
    valid_command: Sequence[str] | str,
    escape_probes: Sequence[Any],
    cwd: Path | str | None = None,
    probe_env: Mapping[str, str] | None = None,
    execute_valid_hook: bool = True,
    now: datetime | None = None,
) -> Any:
    """Run fail-closed CNSA 2.0 SHA-384 sandbox isolation verification."""
    from fractalpus.security.hook_sandbox_pqc_verifier import (
        assert_hook_sandbox_isolation,
    )

    return assert_hook_sandbox_isolation(
        policy,
        valid_command=valid_command,
        escape_probes=escape_probes,
        cwd=cwd,
        probe_env=probe_env,
        execute_valid_hook=execute_valid_hook,
        now=now,
    )


__all__ = [
    "DEFAULT_FORBIDDEN_PATH_PATTERNS",
    "DEFAULT_SECRET_ENV_PATTERNS",
    "ERR_HOOK_EMPTY_COMMAND",
    "ERR_HOOK_FORBIDDEN_PATH",
    "ERR_HOOK_MEMORY_EXCEEDED",
    "ERR_HOOK_PATH_OUTSIDE_ROOT",
    "ERR_HOOK_SHELL_INJECTION",
    "ERR_HOOK_SPAWN_FAILED",
    "ERR_HOOK_SYMLINK_ESCAPE",
    "ERR_HOOK_TIMEOUT",
    "HookSandboxError",
    "HookSandboxPolicy",
    "HookSandboxReceipt",
    "HookValidationResult",
    "identify_scrubbed_env_keys",
    "run_sandboxed_hook",
    "scrub_sandbox_env",
    "validate_hook_command",
    "verify_sandbox_isolation_pqc",
]
