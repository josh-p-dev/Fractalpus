"""PowerShell ``-NoProfile`` helpers and opt-in non-destructive profile fast-guard."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GUARD_START_MARKER = "# >>> fractalpus profile-guard >>>"
GUARD_END_MARKER = "# <<< fractalpus profile-guard <<<"
GUARD_VERSION = "1"
GUARD_BODY = (
    "if (([Environment]::GetCommandLineArgs() -contains '-NonInteractive') "
    "-or ($env:FRACTALPUS_NONINTERACTIVE -eq '1') "
    "-or (-not [Environment]::UserInteractive) "
    "-or [Console]::IsInputRedirected) { return }"
)

_UTF8_BOM = b"\xef\xbb\xbf"
_BACKUP_DIR_NAME = ".fractalpus-profile-backups"
_LATEST_META_NAME = "latest.json"

_SLOW_PATTERN_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("conda", re.compile(r"\bconda\b", re.IGNORECASE)),
    ("oh-my-posh", re.compile(r"oh-my-posh", re.IGNORECASE)),
    ("starship", re.compile(r"\bstarship\b", re.IGNORECASE)),
    ("nvm", re.compile(r"\bnvm\b", re.IGNORECASE)),
    ("pyenv", re.compile(r"\bpyenv\b", re.IGNORECASE)),
    ("rbenv", re.compile(r"\brbenv\b", re.IGNORECASE)),
    ("sdkman", re.compile(r"\bsdkman\b", re.IGNORECASE)),
    ("choco", re.compile(r"\bchoco\b|chocolatey", re.IGNORECASE)),
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _detect_slow_patterns(text: str) -> list[str]:
    return [name for name, pattern in _SLOW_PATTERN_SPECS if pattern.search(text)]


def _decode_profile_bytes(raw: bytes) -> tuple[str, bool, str]:
    has_bom = raw.startswith(_UTF8_BOM)
    payload = raw[len(_UTF8_BOM) :] if has_bom else raw
    try:
        text = payload.decode("utf-8")
        encoding = "utf-8-sig" if has_bom else "utf-8"
    except UnicodeDecodeError:
        text = payload.decode("utf-8", errors="replace")
        encoding = "utf-8-sig" if has_bom else "utf-8"
    return text, has_bom, encoding


def _encode_profile_text(text: str, *, has_bom: bool) -> bytes:
    encoded = text.encode("utf-8")
    return (_UTF8_BOM + encoded) if has_bom else encoded


def _guard_block(newline: str) -> str:
    return f"{GUARD_START_MARKER}{newline}{GUARD_BODY}{newline}{GUARD_END_MARKER}{newline}"


def _has_guard_markers(text: str) -> tuple[bool, list[str]]:
    markers: list[str] = []
    if GUARD_START_MARKER in text:
        markers.append(GUARD_START_MARKER)
    if GUARD_END_MARKER in text:
        markers.append(GUARD_END_MARKER)
    guarded = (
        GUARD_START_MARKER in text
        and GUARD_END_MARKER in text
        and text.find(GUARD_START_MARKER) < text.find(GUARD_END_MARKER)
    )
    return guarded, markers


def _resolve_default_profile_path() -> Path:
    home = Path.home()
    candidates = (
        home / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1",
        home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _resolve_backup_dir(profile_path: Path, backup_dir: str | Path | None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)
    return profile_path.parent / _BACKUP_DIR_NAME


def _read_latest_backup_meta(bdir: Path, profile_path: Path) -> dict[str, Any] | None:
    meta_path = bdir / _LATEST_META_NAME
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    backup_file_str = data.get("backup_path")
    if not isinstance(backup_file_str, str) or not backup_file_str:
        return None
    backup_file = Path(backup_file_str)
    if not backup_file.is_file():
        return None
    recorded_profile = data.get("profile_path")
    if isinstance(recorded_profile, str):
        try:
            if Path(recorded_profile).resolve() != profile_path.resolve():
                return None
        except OSError:
            pass
    return data


def _strip_guard_block(text: str) -> str:
    pattern = re.compile(
        rf"^{re.escape(GUARD_START_MARKER)}\r?\n.*?^{re.escape(GUARD_END_MARKER)}(?:\r?\n)?",
        re.MULTILINE | re.DOTALL,
    )
    return pattern.sub("", text, count=1)


def check_profile(
    profile_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Inspect a PowerShell profile without modifying it."""
    path = Path(profile_path) if profile_path is not None else _resolve_default_profile_path()
    bdir = _resolve_backup_dir(path, backup_dir)
    meta = _read_latest_backup_meta(bdir, path)
    backup_exists = meta is not None
    backup_path = str(meta["backup_path"]) if meta is not None else None
    backup_sha256 = str(meta.get("original_sha256")) if meta is not None and meta.get("original_sha256") else None

    if not path.exists():
        return {
            "profile_path": str(path),
            "exists": False,
            "guarded": False,
            "guard_version": None,
            "markers": [],
            "sha256": None,
            "line_count": 0,
            "encoding": None,
            "has_bom": False,
            "newline": "\n",
            "has_slow_patterns": [],
            "backup_exists": backup_exists,
            "backup_path": backup_path,
            "backup_sha256": backup_sha256,
        }

    raw = path.read_bytes()
    text, has_bom, encoding = _decode_profile_bytes(raw)
    newline = _detect_newline(text)
    guarded, markers = _has_guard_markers(text)
    line_count = len(text.splitlines())

    return {
        "profile_path": str(path),
        "exists": True,
        "guarded": guarded,
        "guard_version": GUARD_VERSION if guarded else None,
        "markers": markers,
        "sha256": _sha256_bytes(raw),
        "line_count": line_count,
        "encoding": encoding,
        "has_bom": has_bom,
        "newline": newline,
        "has_slow_patterns": _detect_slow_patterns(text),
        "backup_exists": backup_exists,
        "backup_path": backup_path,
        "backup_sha256": backup_sha256,
    }


def apply_profile_guard(
    profile_path: str | Path,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Insert the non-interactive fast-return guard at the top of ``profile_path``.

    Creates a checksummed backup before the first modification and is strictly
    idempotent on subsequent runs.
    """
    path = Path(profile_path)
    if not path.exists():
        raise FileNotFoundError(f"PowerShell profile not found: {path}")

    bdir = _resolve_backup_dir(path, backup_dir)
    raw = path.read_bytes()
    original_sha256 = _sha256_bytes(raw)
    text, has_bom, _encoding = _decode_profile_bytes(raw)
    newline = _detect_newline(text)
    guarded, _markers = _has_guard_markers(text)

    existing_meta = _read_latest_backup_meta(bdir, path)
    if guarded:
        return {
            "profile_path": str(path),
            "changed": False,
            "already_guarded": True,
            "guarded": True,
            "backup_path": str(existing_meta["backup_path"]) if existing_meta else None,
            "original_sha256": (
                str(existing_meta.get("original_sha256"))
                if existing_meta and existing_meta.get("original_sha256")
                else original_sha256
            ),
            "new_sha256": original_sha256,
            "has_bom": has_bom,
            "newline": newline,
        }

    bdir.mkdir(parents=True, exist_ok=True)
    if existing_meta is not None:
        backup_path = Path(str(existing_meta["backup_path"]))
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        short_sha = original_sha256[:12]
        backup_path = bdir / f"{path.name}.{ts}.{short_sha}.bak"
        backup_path.write_bytes(raw)
        meta = {
            "profile_path": str(path.resolve()),
            "backup_path": str(backup_path),
            "original_sha256": original_sha256,
            "has_bom": has_bom,
            "newline": newline,
            "created_at": ts,
            "guard_version": GUARD_VERSION,
        }
        (bdir / _LATEST_META_NAME).write_text(json.dumps(meta, indent=2), encoding="utf-8")

    new_text = _guard_block(newline) + text
    new_raw = _encode_profile_text(new_text, has_bom=has_bom)
    path.write_bytes(new_raw)
    new_sha256 = _sha256_bytes(new_raw)

    return {
        "profile_path": str(path),
        "changed": True,
        "already_guarded": False,
        "guarded": True,
        "backup_path": str(backup_path),
        "original_sha256": original_sha256,
        "new_sha256": new_sha256,
        "has_bom": has_bom,
        "newline": newline,
    }


def revert_profile_guard(
    profile_path: str | Path,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Restore the original PowerShell profile from backup or strip the guard block."""
    path = Path(profile_path)
    if not path.exists():
        raise FileNotFoundError(f"PowerShell profile not found: {path}")

    bdir = _resolve_backup_dir(path, backup_dir)
    meta = _read_latest_backup_meta(bdir, path)
    if meta is not None:
        backup_path = Path(str(meta["backup_path"]))
        backup_bytes = backup_path.read_bytes()
        backup_sha256 = _sha256_bytes(backup_bytes)
        expected_sha = meta.get("original_sha256")
        sha256_verified = (expected_sha == backup_sha256) if expected_sha else True
        path.write_bytes(backup_bytes)
        restored_sha256 = _sha256_bytes(path.read_bytes())
        text, _has_bom, _encoding = _decode_profile_bytes(backup_bytes)
        guarded, _markers = _has_guard_markers(text)
        return {
            "profile_path": str(path),
            "reverted": True,
            "restored_from_backup": True,
            "sha256": restored_sha256,
            "backup_sha256": backup_sha256,
            "sha256_verified": sha256_verified and (restored_sha256 == backup_sha256),
            "guarded": guarded,
        }

    raw = path.read_bytes()
    text, has_bom, _encoding = _decode_profile_bytes(raw)
    guarded, _markers = _has_guard_markers(text)
    if not guarded:
        return {
            "profile_path": str(path),
            "reverted": False,
            "restored_from_backup": False,
            "sha256": _sha256_bytes(raw),
            "backup_sha256": None,
            "sha256_verified": False,
            "guarded": False,
        }

    stripped_text = _strip_guard_block(text)
    new_raw = _encode_profile_text(stripped_text, has_bom=has_bom)
    path.write_bytes(new_raw)
    new_sha256 = _sha256_bytes(new_raw)
    still_guarded, _markers = _has_guard_markers(stripped_text)
    return {
        "profile_path": str(path),
        "reverted": True,
        "restored_from_backup": False,
        "sha256": new_sha256,
        "backup_sha256": None,
        "sha256_verified": False,
        "guarded": still_guarded,
    }


def _default_powershell_executable() -> str:
    return "powershell.exe" if sys.platform == "win32" else "pwsh"


def build_powershell_argv(
    command: str | Sequence[str],
    executable: str | None = None,
    non_interactive: bool = True,
    execution_policy: str = "Bypass",
) -> list[str]:
    """Build a PowerShell argv ensuring ``-NoProfile`` and non-interactive flags."""
    exe = executable or _default_powershell_executable()
    if isinstance(command, str):
        tail: list[str] = ["-Command", command]
    else:
        tail = list(command)

    lower_tail = {arg.lower() for arg in tail}
    prefix: list[str] = [exe]
    if "-noprofile" not in lower_tail:
        prefix.append("-NoProfile")
    if non_interactive and "-noninteractive" not in lower_tail:
        prefix.append("-NonInteractive")
    if execution_policy and "-executionpolicy" not in lower_tail:
        prefix.extend(["-ExecutionPolicy", execution_policy])

    return prefix + tail


def build_powershell_env(
    base_env: Mapping[str, str] | None = None,
    non_interactive: bool = True,
) -> dict[str, str]:
    """Return an environment dict with ``FRACTALPUS_NONINTERACTIVE=1`` when requested."""
    env = dict(os.environ if base_env is None else base_env)
    if non_interactive:
        env["FRACTALPUS_NONINTERACTIVE"] = "1"
    return env


def benchmark_noprofile_vs_profile(
    profile_path: str | Path | None = None,
    executable: str | None = None,
    runs: int = 1,
) -> dict[str, Any]:
    """Measure startup latency for ``-NoProfile`` vs dot-sourcing ``profile_path``."""
    exe = executable or _default_powershell_executable()
    path = Path(profile_path) if profile_path is not None else _resolve_default_profile_path()
    num_runs = max(1, int(runs))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    env = build_powershell_env(non_interactive=True)

    noprofile_argv = build_powershell_argv("Write-Output 'OK'", executable=exe, non_interactive=True)
    escaped_profile = str(path).replace("'", "''")
    profile_cmd = f". '{escaped_profile}'; Write-Output 'OK'" if path.exists() else "Write-Output 'OK'"
    profile_argv = build_powershell_argv(profile_cmd, executable=exe, non_interactive=True)

    noprofile_times: list[float] = []
    profile_times: list[float] = []
    for _ in range(num_runs):
        t0 = time.perf_counter()
        subprocess.run(
            noprofile_argv,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            creationflags=creationflags,
        )
        noprofile_times.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        subprocess.run(
            profile_argv,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            creationflags=creationflags,
        )
        profile_times.append((time.perf_counter() - t1) * 1000.0)

    noprofile_ms = round(sum(noprofile_times) / len(noprofile_times), 2)
    profile_ms = round(sum(profile_times) / len(profile_times), 2)
    speedup_ms = round(profile_ms - noprofile_ms, 2)
    speedup_ratio = round(profile_ms / noprofile_ms, 3) if noprofile_ms > 0 else 1.0

    return {
        "runs": num_runs,
        "noprofile_ms": noprofile_ms,
        "profile_ms": profile_ms,
        "speedup_ms": speedup_ms,
        "speedup_ratio": speedup_ratio,
        "executable": exe,
        "profile_path": str(path),
    }


__all__ = [
    "GUARD_BODY",
    "GUARD_END_MARKER",
    "GUARD_START_MARKER",
    "GUARD_VERSION",
    "apply_profile_guard",
    "benchmark_noprofile_vs_profile",
    "build_powershell_argv",
    "build_powershell_env",
    "check_profile",
    "revert_profile_guard",
]
