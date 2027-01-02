"""Extracted pure helpers for ``fractalpus.autopilot.immortality``.

Pure-stdlib Python 3.10+ module containing parsing, coercion, formatting,
atomic persistence, git subprocess, failure classification, and Windows broker
spawn helpers. Zero circular imports.
"""

from __future__ import annotations

import errno
import json
import math
import os
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

WIN32_ERROR_ACCESS_DENIED: int = 5


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_positive_int_pid(value: Any) -> int | None:
    """Return exact positive integer PID, rejecting bool, non-int, and <= 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def _extract_winerror(exc: BaseException) -> int | None:
    raw = getattr(exc, "winerror", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _is_breakaway_access_denied(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if _extract_winerror(exc) == WIN32_ERROR_ACCESS_DENIED:
        return True
    return getattr(exc, "errno", None) == errno.EACCES


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists():
        return None, "missing"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "not_a_json_object"
    return data, None


def _to_non_negative_int(value: Any, default: int = 0) -> int:
    """Return non-negative exact integer, rejecting bools, floats, negatives, and invalid values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value >= 0 else default


def _parse_iso_to_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _collect_pids_from_value(value: Any, target: list[int], seen: set[int]) -> None:
    pid = _parse_positive_int_pid(value)
    if pid is not None:
        if pid not in seen:
            seen.add(pid)
            target.append(pid)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            item_pid = _parse_positive_int_pid(item)
            if item_pid is not None and item_pid not in seen:
                seen.add(item_pid)
                target.append(item_pid)


def _collect_pids_from_mapping(
    mapping: Mapping[str, Any], target: list[int], seen: set[int]
) -> None:
    for key in ("pid", "child_pid", "worker_pid"):
        if key in mapping:
            _collect_pids_from_value(mapping[key], target, seen)
    if "pids" in mapping:
        _collect_pids_from_value(mapping["pids"], target, seen)


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Atomically write JSON payload to path using temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, default=str) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def append_jsonl(path: str | Path, record: Mapping[str, Any]) -> Path:
    """Append a single JSON record as a line to a JSONL file with flush + fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), default=str) + "\n"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return target


def _spawn_via_cim_broker(cmd: list[str], cwd: str | None) -> int | None:
    cmd_line = subprocess.list2cmdline(cmd)
    args_expr = f"CommandLine = {_ps_single_quote(cmd_line)}"
    if cwd:
        args_expr += f"; CurrentDirectory = {_ps_single_quote(cwd)}"
    ps_script = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{ {args_expr} }}; "
        "if ($null -eq $r -or $r.ReturnValue -ne 0) { exit 1 }; "
        "Write-Output $r.ProcessId"
    )
    proc = subprocess.run(
        build_powershell_command(ps_script),
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
        **windows_silent_subprocess_kwargs(platform="win32"),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"cim_rc_{proc.returncode}")
    for line in proc.stdout.splitlines():
        text = line.strip()
        if text.isdigit():
            return _parse_positive_int_pid(int(text))
    return None


def _spawn_via_schtasks_broker(cmd: list[str], cwd: str | None) -> int | None:
    task_name = f"FractalpusAutopilot_{uuid.uuid4().hex[:12]}"
    task_cmd = subprocess.list2cmdline(cmd)
    if cwd:
        task_cmd = f'cmd.exe /c "cd /d {cwd} && {task_cmd}"'
    created = False
    try:
        create_res = subprocess.run(
            ["schtasks", "/Create", "/TN", task_name, "/SC", "ONCE", "/ST", "00:00", "/TR", task_cmd, "/F"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **windows_silent_subprocess_kwargs(platform="win32"),
        )
        if create_res.returncode != 0:
            raise RuntimeError(
                create_res.stderr.strip() or create_res.stdout.strip() or f"schtasks_create_rc_{create_res.returncode}"
            )
        created = True
        run_res = subprocess.run(
            ["schtasks", "/Run", "/TN", task_name],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **windows_silent_subprocess_kwargs(platform="win32"),
        )
        if run_res.returncode != 0:
            raise RuntimeError(
                run_res.stderr.strip() or run_res.stdout.strip() or f"schtasks_run_rc_{run_res.returncode}"
            )
        for line in run_res.stdout.splitlines():
            for token in line.replace(":", " ").split():
                if token.isdigit():
                    return _parse_positive_int_pid(int(token))
        return None
    finally:
        if created:
            subprocess.run(
                ["schtasks", "/Delete", "/TN", task_name, "/F"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
                **windows_silent_subprocess_kwargs(platform="win32"),
            )


def _try_terminate(terminate_fn: Callable[[int], Any], pid: Any) -> None:
    pid_int = _parse_positive_int_pid(pid)
    if pid_int is None:
        return
    try:
        terminate_fn(pid_int)
    except OSError:
        return


def classify_daemon_failure(health: Any) -> str:
    """Map a DaemonHealthReport into a normalized failure classification string."""
    if health.healthy:
        return "none"
    mapping = {
        "missing_state": "daemon_never_started",
        "corrupt_state": "state_file_corrupt",
        "missing_pid": "missing_pid",
        "dead_pid": "process_dead",
        "stale_heartbeat": "heartbeat_stale",
        "stopped": "clean_stop",
    }
    return mapping.get(health.status, health.status or "unknown_failure")


def _run_git_stdout(
    args: Sequence[str],
    cwd: Path,
    git_runner: Callable[..., Any] | None = None,
) -> str | None:
    cmd = list(args)
    try:
        if git_runner is not None:
            proc = git_runner(
                cmd, cwd=str(cwd), capture_output=True, text=True, timeout=5.0, check=False
            )
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    stdout = getattr(proc, "stdout", "")
    text = str(stdout).strip() if stdout is not None else ""
    return text or None
