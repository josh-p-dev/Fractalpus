"""Fail-closed live-release activation gate for Fractalpus (MG15).

Verifies after upgrades or on demand that:
1. A valid local git release tag exists.
2. Shadow plugin directories are evicted (cleanly tolerating degraded lock queues).
3. Every discovered local Python interpreter imports ``fractalpus`` from
   ``site-packages``/``dist-packages`` at a version >= the latest release tag.
4. Live ``plugin.json`` version >= the latest release tag.
5. ``~/.local/bin/fractalpus-native(.exe)`` exists, matches any recorded SHA-256,
   and responds cleanly to ``version --json``.
6. No stale ``fractalpus mcp serve`` processes predating ``activated_utc`` remain
   running (auto-recycling only exact numeric stale PIDs when enabled).

Zero hardcoded usernames or machine-local paths. Uses
``windows_silent_subprocess_kwargs()`` on every Windows subprocess invocation.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import time
from typing import Any

from fractalpus.local_self_upgrade import _is_exact_mcp_serve_cmdline
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells import (
    compute_file_sha256,
    default_user_local_bin_native_path,
    evict_shadow_plugin_dirs_resilient,
    probe_all_local_pythons,
    read_activation_receipt,
    read_plugin_json_version,
)

_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_NUMERIC_IDENT_RE = re.compile(r"^[0-9]+$")
_CIM_DATE_RE = re.compile(r"^/Date\((-?\d+)(?:[+-]\d{4})?\)/$")
_SELF_QUERY_RE = re.compile(
    r"\b(?:Get-CimInstance|Get-WmiObject|Win32_Process)\b",
    re.IGNORECASE,
)

_WINDOWS_PROCESS_QUERY = (
    "$ErrorActionPreference='SilentlyContinue'; "
    "$procs = @(Get-CimInstance Win32_Process | Where-Object { "
    "$_.CommandLine -and $_.CommandLine -match '(?i)\\bfractalpus\\b.*\\bmcp\\b.*\\bserve\\b' "
    "-and $_.CommandLine -notmatch '(?i)(Get-CimInstance|Get-WmiObject|Win32_Process)' "
    "} | ForEach-Object { "
    "[PSCustomObject]@{ "
    "ProcessId = [int]$_.ProcessId; "
    "CreationDate = if ($_.CreationDate) { $_.CreationDate.ToUniversalTime().ToString('o') } else { '' }; "
    "CommandLine = [string]$_.CommandLine "
    "} }); "
    "ConvertTo-Json -InputObject $procs -Compress"
)


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_semver(value: str) -> tuple[int, int, int, tuple[str, ...]]:
    """Parse a SemVer 2.0.0 string (optional leading ``v``/``V`` and ``+build``)."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid semver value: {value!r}")
    text = value.strip()
    match = _SEMVER_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"Invalid semver string: {value!r}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    prerelease_raw = match.group(4)
    prerelease = tuple(prerelease_raw.split(".")) if prerelease_raw else ()
    return major, minor, patch, prerelease


def compare_semver(a: str, b: str) -> int:
    """Compare two SemVer 2.0.0 strings, returning ``-1``, ``0``, or ``1``.

    Ignores an optional leading ``v``/``V`` and ``+build`` metadata. Follows
    SemVer 2.0.0 prerelease precedence: release > prerelease, numeric < non-numeric,
    numeric compared as integers, and non-numeric compared ASCII lexically.
    Raises ``ValueError`` if either argument is not a valid semver string.
    """
    maj_a, min_a, pat_a, pre_a = _parse_semver(a)
    maj_b, min_b, pat_b, pre_b = _parse_semver(b)

    core_a = (maj_a, min_a, pat_a)
    core_b = (maj_b, min_b, pat_b)
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1

    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        num_a = bool(_NUMERIC_IDENT_RE.fullmatch(id_a))
        num_b = bool(_NUMERIC_IDENT_RE.fullmatch(id_b))
        if num_a and num_b:
            ia, ib = int(id_a), int(id_b)
            if ia != ib:
                return -1 if ia < ib else 1
        elif num_a:
            return -1
        elif num_b:
            return 1
        else:
            return -1 if id_a < id_b else 1

    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def latest_local_git_release_tag(
    repo_root: Path,
    *,
    git_runner: Callable[..., Any] | None = None,
) -> str:
    """Return the highest local SemVer git tag in ``repo_root``, or ``''`` if none."""
    root = Path(repo_root)
    try:
        if git_runner is not None:
            proc = git_runner(root, "tag", "--list")
        else:
            proc = subprocess.run(
                ["git", "tag", "--list"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=15.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
    except Exception:
        return ""

    if getattr(proc, "returncode", 1) != 0:
        return ""

    raw_stdout = getattr(proc, "stdout", "") or ""
    if isinstance(raw_stdout, (bytes, bytearray)):
        stdout = raw_stdout.decode("utf-8", errors="replace")
    else:
        stdout = str(raw_stdout)

    best_tag = ""
    for line in stdout.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        try:
            _parse_semver(candidate)
        except ValueError:
            continue
        if not best_tag:
            best_tag = candidate
            continue
        cmp = compare_semver(candidate, best_tag)
        if cmp > 0 or (
            cmp == 0
            and candidate.startswith(("v", "V"))
            and not best_tag.startswith(("v", "V"))
        ):
            best_tag = candidate
    return best_tag


def verify_native_binary_live(
    binary_path: Path,
    *,
    expected_sha256: str | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Verify a native binary exists, matches optional SHA-256, and prints version JSON."""
    path = Path(binary_path)
    expected_norm = str(expected_sha256 or "").strip()

    result: dict[str, Any] = {
        "ok": False,
        "binary_path": str(path),
        "exists": False,
        "sha256": "",
        "expected_sha256": expected_norm,
        "sha256_match": None if not expected_norm else False,
        "returncode": None,
        "version_info": None,
        "version": "",
        "error": "",
    }

    if not path.is_file():
        result["error"] = f"Native binary missing or not a regular file: {path}"
        return result

    result["exists"] = True
    actual_sha = compute_file_sha256(path)
    result["sha256"] = actual_sha

    if expected_norm:
        matched = bool(actual_sha) and actual_sha.lower() == expected_norm.lower()
        result["sha256_match"] = matched
        if not matched:
            result["error"] = (
                f"SHA-256 mismatch for {path}: expected {expected_norm}, "
                f"got {actual_sha or '<empty>'}"
            )
            return result
    else:
        result["sha256_match"] = True

    cmd = [str(path), "version", "--json"]
    try:
        if runner is not None:
            proc = runner(cmd, timeout=timeout)
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
    except subprocess.TimeoutExpired:
        result["error"] = f"Native binary version check timed out after {timeout}s"
        return result
    except Exception as exc:
        result["error"] = f"Failed to execute native binary: {type(exc).__name__}: {exc}"
        return result

    try:
        returncode = int(getattr(proc, "returncode"))
    except Exception:
        result["error"] = "Native binary runner returned invalid returncode"
        return result
    result["returncode"] = returncode

    raw_stdout = getattr(proc, "stdout", "") or ""
    raw_stderr = getattr(proc, "stderr", "") or ""
    stdout = (
        raw_stdout.decode("utf-8", errors="replace")
        if isinstance(raw_stdout, (bytes, bytearray))
        else str(raw_stdout)
    )
    stderr = (
        raw_stderr.decode("utf-8", errors="replace")
        if isinstance(raw_stderr, (bytes, bytearray))
        else str(raw_stderr)
    )

    if returncode != 0:
        detail = (stderr or stdout).strip()[:300]
        result["error"] = (
            f"Native binary exited with rc={returncode}: {detail}"
            if detail
            else f"Native binary exited with rc={returncode}"
        )
        return result

    try:
        parsed = json.loads(stdout.strip())
    except (json.JSONDecodeError, ValueError) as exc:
        result["error"] = f"Native binary returned invalid JSON: {exc}"
        return result

    if not isinstance(parsed, dict) or not parsed:
        result["error"] = "Native binary version output was empty or not a JSON object"
        return result

    result["version_info"] = parsed
    if parsed.get("ok") is False:
        detail = str(parsed.get("error") or "version check returned ok=false").strip()
        result["error"] = f"Native binary reported failure: {detail}"
        return result

    raw_ver = parsed.get("version") or parsed.get("semver") or parsed.get("binary_version")
    if not isinstance(raw_ver, str) or not raw_ver.strip():
        result["error"] = "Native binary version JSON missing non-empty version string"
        return result

    result["version"] = raw_ver.strip()
    result["ok"] = True
    return result


def _parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into timezone-aware UTC (naive assumed UTC)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_process_start_utc(value: Any) -> datetime | None:
    """Parse ISO-8601, Windows CIM ``/Date(ms)/``, or POSIX ``ps lstart`` into UTC."""
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    cim_match = _CIM_DATE_RE.fullmatch(text)
    if cim_match is not None:
        try:
            ms = int(cim_match.group(1))
            return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    iso_dt = _parse_iso_utc(text)
    if iso_dt is not None:
        return iso_dt

    try:
        local_dt = datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
        return local_dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _default_list_mcp_processes() -> list[dict[str, Any]]:
    """List candidate ``fractalpus mcp serve`` processes for the current platform."""
    if os.name == "nt":
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINDOWS_PROCESS_QUERY,
            ],
            capture_output=True,
            text=True,
            timeout=20.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RuntimeError(
                f"PowerShell process query failed (rc={proc.returncode}): {detail}"
            )
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            return [data]
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        raise ValueError("Unexpected JSON payload from PowerShell process query")

    proc = subprocess.run(
        ["ps", "-eo", "pid,lstart,args"],
        capture_output=True,
        text=True,
        timeout=15.0,
        shell=False,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"ps process query failed (rc={proc.returncode}): {detail}")

    entries: list[dict[str, Any]] = []
    lines = (proc.stdout or "").splitlines()
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 6)
        if len(parts) < 7:
            continue
        pid_str = parts[0]
        lstart_str = " ".join(parts[1:6])
        cmd_str = parts[6]
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        entries.append(
            {
                "pid": pid,
                "started_utc": lstart_str,
                "command_line": cmd_str,
            }
        )
    return entries


def _default_kill_pid(pid: int) -> bool:
    """Terminate a single numeric PID cleanly without blanket process-name kills."""
    target_pid = int(pid)
    if target_pid <= 0 or target_pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["taskkill", "/F", "/PID", str(target_pid)],
                capture_output=True,
                text=True,
                timeout=15.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    try:
        os.kill(target_pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _extract_process_fields(proc: dict[str, Any]) -> tuple[int | None, str, Any]:
    raw_pid = proc.get("pid")
    if raw_pid is None:
        raw_pid = proc.get("ProcessId")
    pid: int | None
    if isinstance(raw_pid, bool) or raw_pid is None:
        pid = None
    else:
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            pid = None

    raw_cmd = proc.get("command_line")
    if raw_cmd is None:
        raw_cmd = proc.get("CommandLine")
    if raw_cmd is None:
        raw_cmd = proc.get("cmdline")
    if raw_cmd is None:
        raw_cmd = proc.get("args")
    if isinstance(raw_cmd, (list, tuple)):
        parts = [str(part) for part in raw_cmd]
        cmdline = subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)
    else:
        cmdline = str(raw_cmd or "")

    raw_started = proc.get("started_utc")
    if raw_started is None:
        raw_started = proc.get("CreationDate")
    if raw_started is None:
        raw_started = proc.get("created_utc")
    if raw_started is None:
        raw_started = proc.get("start_time")
    if raw_started is None:
        raw_started = proc.get("lstart")

    return pid, cmdline, raw_started


def _is_mcp_serve_cmdline(cmdline: str) -> bool:
    return (
        bool(cmdline)
        and _is_exact_mcp_serve_cmdline(cmdline)
        and not _SELF_QUERY_RE.search(cmdline)
    )


def find_and_recycle_stale_mcp_pids(
    activated_utc: str,
    *,
    auto_recycle: bool = True,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    verify_retries: int = 3,
    verify_delay_s: float = 0.05,
) -> dict[str, Any]:
    """Find (and optionally recycle) ``fractalpus mcp serve`` PIDs predating ``activated_utc``."""
    raw_ts = str(activated_utc or "").strip()
    activated_dt = _parse_iso_utc(raw_ts)
    if activated_dt is None:
        return {
            "ok": False,
            "activated_utc": raw_ts,
            "auto_recycle": bool(auto_recycle),
            "stale_pids": [],
            "stale_processes": [],
            "unverified_start_pids": [],
            "recycled_pids": [],
            "failed_pids": [],
            "remaining_stale_pids": [],
            "error": f"Invalid activated_utc timestamp: {activated_utc!r}",
        }

    normalized_utc = _utc_iso(activated_dt)
    lister = process_lister if process_lister is not None else _default_list_mcp_processes
    try:
        processes = lister()
    except Exception as exc:
        return {
            "ok": False,
            "activated_utc": normalized_utc,
            "auto_recycle": bool(auto_recycle),
            "stale_pids": [],
            "stale_processes": [],
            "unverified_start_pids": [],
            "recycled_pids": [],
            "failed_pids": [],
            "remaining_stale_pids": [],
            "error": f"Failed to list processes: {type(exc).__name__}: {exc}",
        }

    if not isinstance(processes, list):
        return {
            "ok": False,
            "activated_utc": normalized_utc,
            "auto_recycle": bool(auto_recycle),
            "stale_pids": [],
            "stale_processes": [],
            "unverified_start_pids": [],
            "recycled_pids": [],
            "failed_pids": [],
            "remaining_stale_pids": [],
            "error": "process_lister must return a list of dicts",
        }

    self_pid = os.getpid()
    seen_pids: set[int] = set()
    stale_processes: list[dict[str, Any]] = []
    unverified_start_pids: list[int] = []

    for entry in processes:
        if not isinstance(entry, dict):
            continue
        pid, cmdline, raw_started = _extract_process_fields(entry)
        if pid is None or pid <= 0 or pid == self_pid or pid in seen_pids:
            continue
        if not _is_mcp_serve_cmdline(cmdline):
            continue
        started_dt = _parse_process_start_utc(raw_started)
        if started_dt is None:
            seen_pids.add(pid)
            unverified_start_pids.append(pid)
            stale_processes.append(
                {
                    "pid": pid,
                    "started_utc": "",
                    "reason": "unparseable_start_time",
                    "command_line": cmdline,
                }
            )
            continue
        if started_dt < activated_dt:
            seen_pids.add(pid)
            stale_processes.append(
                {
                    "pid": pid,
                    "started_utc": _utc_iso(started_dt),
                    "command_line": cmdline,
                }
            )

    stale_processes.sort(key=lambda item: item["pid"])
    stale_pids = [item["pid"] for item in stale_processes]
    unverified_start_pids.sort()

    recycled_pids: list[int] = []
    failed_pids: list[int] = []
    remaining_stale_pids: list[int] = []
    verify_error = ""

    if auto_recycle:
        killer = process_killer if process_killer is not None else _default_kill_pid
        killed_candidates: list[int] = []
        for pid in stale_pids:
            if pid <= 0 or pid == self_pid:
                continue
            try:
                killed = bool(killer(pid))
            except Exception:
                killed = False
            if killed:
                killed_candidates.append(pid)
            else:
                failed_pids.append(pid)
                remaining_stale_pids.append(pid)

        if killed_candidates:
            retries = max(1, int(verify_retries))
            delay_s = max(0.0, float(verify_delay_s))
            still_alive: set[int] = set(killed_candidates)
            for attempt in range(retries):
                try:
                    current = lister()
                except Exception as exc:
                    verify_error = (
                        f"Failed to re-query processes after recycle: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    break
                if not isinstance(current, list):
                    verify_error = (
                        "process_lister must return a list of dicts during "
                        "post-kill verification"
                    )
                    break
                alive_mcp_pids: set[int] = set()
                for entry in current:
                    if not isinstance(entry, dict):
                        continue
                    ep_pid, ep_cmd, _ = _extract_process_fields(entry)
                    if ep_pid is None or ep_pid <= 0 or ep_pid == self_pid:
                        continue
                    if not _is_mcp_serve_cmdline(ep_cmd):
                        continue
                    alive_mcp_pids.add(ep_pid)
                still_alive &= alive_mcp_pids
                if not still_alive:
                    break
                if attempt + 1 < retries and delay_s > 0:
                    time.sleep(delay_s)

            recycled_pids = [pid for pid in killed_candidates if pid not in still_alive]
            for pid in sorted(still_alive):
                failed_pids.append(pid)
                remaining_stale_pids.append(pid)
            failed_pids.sort()
            remaining_stale_pids.sort()
    else:
        remaining_stale_pids = list(stale_pids)

    ok = not remaining_stale_pids
    if verify_error and remaining_stale_pids:
        error = f"{verify_error}; unconfirmed stale MCP PID(s): {remaining_stale_pids}"
    elif failed_pids:
        error = f"Failed to recycle stale MCP PID(s): {failed_pids}"
    elif remaining_stale_pids:
        error = f"Stale MCP PID(s) remain running: {remaining_stale_pids}"
    else:
        error = ""

    return {
        "ok": ok,
        "activated_utc": normalized_utc,
        "auto_recycle": bool(auto_recycle),
        "stale_pids": stale_pids,
        "stale_processes": stale_processes,
        "unverified_start_pids": unverified_start_pids,
        "recycled_pids": recycled_pids,
        "failed_pids": failed_pids,
        "remaining_stale_pids": remaining_stale_pids,
        "error": error,
    }


def verify_live_release(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    auto_recycle_stale_mcp: bool = True,
    evict_shadows: bool = True,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    native_runner: Callable[..., Any] | None = None,
    git_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the fail-closed MG15 live-release activation gate."""
    resolved_home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    resolved_repo = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    resolved_plugins = (
        Path(plugins_dir).expanduser()
        if plugins_dir is not None
        else (resolved_home / ".gemini" / "config" / "plugins")
    )

    checks: dict[str, Any] = {}
    errors: list[str] = []

    # (a) Latest local git release tag must exist.
    latest_tag = latest_local_git_release_tag(resolved_repo, git_runner=git_runner)
    if latest_tag:
        checks["latest_release_tag"] = {"ok": True, "tag": latest_tag, "error": ""}
    else:
        msg = f"No valid local SemVer git release tag found in {resolved_repo}"
        checks["latest_release_tag"] = {"ok": False, "tag": "", "error": msg}
        errors.append(msg)

    # (b) Resilient shadow plugin eviction (clean degraded=True does NOT fail gate).
    if evict_shadows:
        try:
            shadow_result = evict_shadow_plugin_dirs_resilient(resolved_plugins)
            checks["shadow_eviction"] = shadow_result
            if not shadow_result.get("ok", True):
                msg = f"Shadow eviction failed in {resolved_plugins}"
                errors.append(msg)
        except Exception as exc:
            msg = f"Shadow eviction raised unexpected error: {type(exc).__name__}: {exc}"
            checks["shadow_eviction"] = {
                "ok": False,
                "degraded": False,
                "evicted": [],
                "deferred": [],
                "error": msg,
            }
            errors.append(msg)
    else:
        checks["shadow_eviction"] = {
            "ok": True,
            "skipped": True,
            "degraded": False,
            "evicted": [],
            "deferred": [],
        }

    # (c) Read activation receipt (repo first, then plugin).
    receipt = read_activation_receipt(repo_root=resolved_repo, plugins_dir=resolved_plugins)
    receipt_found = isinstance(receipt, dict)
    activated_utc = (
        str(receipt.get("activated_utc") or "").strip() if receipt_found else ""
    )
    receipt_sha = (
        str(receipt.get("native_binary_sha256") or "").strip() if receipt_found else ""
    )
    receipt_ok = bool(receipt_found and activated_utc)
    receipt_error = ""
    if not receipt_found:
        receipt_error = "Activation receipt missing"
    elif not activated_utc:
        receipt_error = "Activation receipt missing activated_utc"
    checks["activation_receipt"] = {
        "ok": receipt_ok,
        "found": receipt_found,
        "activated_utc": activated_utc,
        "activated_version": (
            str(receipt.get("activated_version") or "").strip() if receipt_found else ""
        ),
        "activated_commit_sha": (
            str(receipt.get("activated_commit_sha") or "").strip() if receipt_found else ""
        ),
        "native_binary_sha256": receipt_sha,
        "generation_state": (
            str(receipt.get("generation_state") or "").strip() if receipt_found else ""
        ),
        "serving_pid": (
            receipt.get("serving_pid") if receipt_found else None
        ),
        "loaded_generation": (
            receipt.get("loaded_generation") if receipt_found else None
        ),
        "target_generation": (
            receipt.get("target_generation") if receipt_found else None
        ),
        "prior_generation_digest": (
            str(receipt.get("prior_generation_digest") or "").strip()
            if receipt_found
            else ""
        ),
        "tier1_canary_ok": (
            receipt.get("tier1_canary_ok") if receipt_found else None
        ),
        "error": receipt_error,
    }
    if receipt_error:
        errors.append(receipt_error)

    # (d) Probe ALL local Python interpreters out-of-CWD.
    python_results = probe_all_local_pythons(repo_root=resolved_repo, prober=python_prober)
    python_failures: list[str] = []
    if not python_results:
        python_failures.append("No local Python interpreters discovered")
    else:
        for interp, info in python_results.items():
            if not isinstance(info, dict):
                python_failures.append(f"{interp}: invalid probe result")
                continue
            if not info.get("ok"):
                detail = str(info.get("error") or "probe failed").strip()
                python_failures.append(f"{interp}: {detail}")
                continue
            if not info.get("is_site_packages"):
                loc = str(info.get("package_location") or "<missing>").strip()
                python_failures.append(f"{interp}: package not in site-packages ({loc})")
                continue
            ver = str(info.get("version") or "").strip()
            try:
                _parse_semver(ver)
            except ValueError:
                python_failures.append(f"{interp}: invalid installed version {ver!r}")
                continue
            if latest_tag and compare_semver(ver, latest_tag) < 0:
                python_failures.append(
                    f"{interp}: stale version {ver} < latest release {latest_tag}"
                )

    checks["python_site_packages"] = {
        "ok": not python_failures,
        "count": len(python_results),
        "interpreters": python_results,
        "failures": python_failures,
    }
    errors.extend(python_failures)

    # (e) Live plugin.json version check.
    plugin_dir = resolved_plugins / "fractalpus"
    plugin_ver = read_plugin_json_version(plugin_dir)
    plugin_error = ""
    if not plugin_ver:
        plugin_error = f"plugin.json version missing or unreadable in {plugin_dir}"
    else:
        try:
            _parse_semver(plugin_ver)
        except ValueError:
            plugin_error = f"plugin.json has invalid version {plugin_ver!r}"
        else:
            if latest_tag and compare_semver(plugin_ver, latest_tag) < 0:
                plugin_error = (
                    f"plugin.json version {plugin_ver} < latest release {latest_tag}"
                )

    checks["plugin_json"] = {
        "ok": not plugin_error,
        "plugin_dir": str(plugin_dir),
        "version": plugin_ver,
        "error": plugin_error,
    }
    if plugin_error:
        errors.append(plugin_error)

    # (f) Live native binary verification in ~/.local/bin.
    native_path = default_user_local_bin_native_path(home_dir=resolved_home)
    native_result = verify_native_binary_live(
        native_path,
        expected_sha256=receipt_sha or None,
        runner=native_runner,
    )
    checks["native_binary"] = native_result
    if not native_result.get("ok"):
        errors.append(str(native_result.get("error") or f"Native binary check failed: {native_path}"))

    # (g) Stale MCP PID check & optional targeted recycling.
    if activated_utc:
        mcp_result = find_and_recycle_stale_mcp_pids(
            activated_utc,
            auto_recycle=auto_recycle_stale_mcp,
            process_lister=process_lister,
            process_killer=process_killer,
        )
        checks["mcp_processes"] = mcp_result
        if not mcp_result.get("ok") or mcp_result.get("remaining_stale_pids"):
            errors.append(
                str(mcp_result.get("error") or "Stale MCP server process check failed")
            )
    else:
        mcp_error = (
            "Cannot verify MCP server freshness without activation receipt activated_utc"
        )
        checks["mcp_processes"] = {
            "ok": False,
            "skipped": True,
            "reason": "no_activation_receipt",
            "stale_pids": [],
            "recycled_pids": [],
            "remaining_stale_pids": [],
            "error": mcp_error,
        }
        errors.append(mcp_error)

    return {
        "ok": not errors,
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "home_dir": str(resolved_home),
        "latest_release_tag": latest_tag,
        "activated_utc": activated_utc,
        "receipt_found": receipt_found,
        "checks": checks,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_activation_gate",
        description="Verify that the live Fractalpus release matches local git tags.",
    )
    parser.add_argument(
        "--repo",
        "--repo-root",
        dest="repo_root",
        default=None,
        help="Path to the Fractalpus git repository root.",
    )
    parser.add_argument(
        "--plugins-dir",
        dest="plugins_dir",
        default=None,
        help="Path to the plugins directory containing fractalpus/.",
    )
    parser.add_argument(
        "--home-dir",
        dest="home_dir",
        default=None,
        help="Override home directory for ~/.local/bin native binary lookup.",
    )
    parser.add_argument(
        "--no-recycle-mcp",
        dest="no_recycle_mcp",
        action="store_true",
        default=False,
        help="Report stale MCP server PIDs without recycling them.",
    )
    parser.add_argument(
        "--no-evict-shadows",
        dest="no_evict_shadows",
        action="store_true",
        default=False,
        help="Skip resilient shadow plugin directory eviction.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Print structured JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the MG15 live-release activation gate."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    result = verify_live_release(
        repo_root=args.repo_root,
        plugins_dir=args.plugins_dir,
        home_dir=args.home_dir,
        auto_recycle_stale_mcp=not args.no_recycle_mcp,
        evict_shadows=not args.no_evict_shadows,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(
            f"Live Release Activation Gate: {status} "
            f"(latest_tag={result['latest_release_tag'] or '<none>'}, "
            f"receipt_found={result['receipt_found']})"
        )
        for error in result["errors"]:
            print(f"  ERROR: {error}")
    return 0 if result["ok"] else 1


__all__ = [
    "compare_semver",
    "find_and_recycle_stale_mcp_pids",
    "latest_local_git_release_tag",
    "main",
    "verify_live_release",
    "verify_native_binary_live",
]


if __name__ == "__main__":
    raise SystemExit(main())
