"""Doctor cell: PowerShell startup latency / $PROFILE overhead check.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
Strictly read-only: never mutates or writes to the user's ``$PROFILE``.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ._common import _make_check, windows_silent_subprocess_kwargs

_CHECK_ID = "env.powershell_profile"
_DELTA_WARN_MS = 500.0
_NOPROFILE_TIMEOUT_FLOOR_S = 5.0
_DEFAULT_TIMEOUT_MULTIPLIER = 2.5
_DEFAULT_TIMEOUT_FLOOR_S = 4.0
_FAST_TIMEOUT_S = 5.0
_SINGLE_TIMEOUT_S = 5.0

_REMEDIATION_SNIPPET = (
    "Wrap slow interactive prompts/modules in $PROFILE with an interactive-only guard, e.g.:\n"
    "if ($Host.Name -eq 'ConsoleHost' -and -not $env:NONINTERACTIVE) { ... }"
)


def _probe_profile_metadata(
    powershell_exe: str,
    timeout_s: float,
) -> dict[str, Any]:
    """Read-only inspection of ``$PROFILE`` path, existence, and byte size."""
    info: dict[str, Any] = {
        "profile_path": None,
        "profile_exists": False,
        "profile_size_bytes": None,
    }
    try:
        proc = subprocess.run(
            [powershell_exe, "-NoProfile", "-NonInteractive", "-Command", "$PROFILE"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
        path_str = (proc.stdout or "").strip()
        if path_str:
            info["profile_path"] = path_str
            p = Path(path_str)
            if p.is_file():
                info["profile_exists"] = True
                info["profile_size_bytes"] = p.stat().st_size
    except (OSError, subprocess.SubprocessError) as exc:
        info["profile_probe_error"] = str(exc)
    return info


def _measure_powershell_ms(
    cmd: list[str],
    timeout_s: float,
) -> tuple[float | None, bool, str | None]:
    """Run ``cmd`` silently and return ``(elapsed_ms, timed_out, error)``."""
    t0 = time.perf_counter()
    try:
        subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
        return round((time.perf_counter() - t0) * 1000.0, 3), False, None
    except subprocess.TimeoutExpired:
        return round((time.perf_counter() - t0) * 1000.0, 3), True, "timeout"
    except OSError as exc:
        return None, False, str(exc)


def _check_env_powershell_profile(
    repo_root: Path,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    """Compare non-interactive ``-NoProfile`` vs default PowerShell startup latency."""
    del repo_root  # read-only host environment check

    if sys.platform != "win32":
        return _make_check(
            _CHECK_ID,
            severity="OK",
            status="ok",
            fixable=False,
            symptom="Not applicable on non-Windows host",
            evidence={"platform": sys.platform, "applicable": False},
        )

    powershell_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell_exe:
        return _make_check(
            _CHECK_ID,
            severity="OK",
            status="ok",
            fixable=False,
            symptom="powershell.exe not found on PATH",
            evidence={"platform": sys.platform, "applicable": True, "available": False},
        )

    is_single = bool(ctx.get("single_check"))
    is_fast = bool(ctx.get("fast_default_run")) and not is_single
    probe_timeout = _FAST_TIMEOUT_S if is_fast else _SINGLE_TIMEOUT_S
    noprofile_timeout = max(probe_timeout, _NOPROFILE_TIMEOUT_FLOOR_S)

    noprofile_ms, noprofile_timed_out, noprofile_err = _measure_powershell_ms(
        [powershell_exe, "-NoProfile", "-NonInteractive", "-Command", "1"],
        noprofile_timeout,
    )
    if noprofile_ms is not None and not noprofile_timed_out:
        default_timeout = round(
            max(
                (noprofile_ms / 1000.0) * _DEFAULT_TIMEOUT_MULTIPLIER,
                _DEFAULT_TIMEOUT_FLOOR_S,
                probe_timeout,
            ),
            3,
        )
    else:
        default_timeout = round(max(probe_timeout, _DEFAULT_TIMEOUT_FLOOR_S), 3)

    default_ms, default_timed_out, default_err = _measure_powershell_ms(
        [powershell_exe, "-Command", "1"],
        default_timeout,
    )

    delta_ms: float | None = None
    if noprofile_ms is not None and default_ms is not None:
        delta_ms = round(default_ms - noprofile_ms, 3)

    profile_meta = _probe_profile_metadata(powershell_exe, noprofile_timeout)

    evidence: dict[str, Any] = {
        "platform": sys.platform,
        "applicable": True,
        "available": True,
        "probe_timeout_s": default_timeout,
        "noprofile_timeout_s": noprofile_timeout,
        "default_timeout_s": default_timeout,
        "delta_warn_ms": _DELTA_WARN_MS,
        "noprofile_ms": noprofile_ms,
        "default_ms": default_ms,
        "delta_ms": delta_ms,
        "timed_out": bool(default_timed_out or noprofile_timed_out),
        "default_timed_out": default_timed_out,
        "noprofile_timed_out": noprofile_timed_out,
        **profile_meta,
    }
    if noprofile_err and not noprofile_timed_out:
        evidence["noprofile_error"] = noprofile_err
    if default_err and not default_timed_out:
        evidence["default_error"] = default_err

    slow_delta = delta_ms is not None and delta_ms >= _DELTA_WARN_MS

    if default_timed_out or slow_delta:
        if default_timed_out:
            symptom = (
                f"Default PowerShell startup timed out after {default_timeout:.1f}s "
                f"(baseline-relative budget vs {noprofile_ms:.0f}ms with -NoProfile)."
                if noprofile_ms is not None
                else f"Default PowerShell startup timed out after {default_timeout:.1f}s."
            )
        else:
            symptom = (
                f"Default PowerShell startup is slow: {default_ms:.0f}ms vs "
                f"{noprofile_ms:.0f}ms with -NoProfile (delta {delta_ms:.0f}ms)."
                if (default_ms is not None and noprofile_ms is not None and delta_ms is not None)
                else f"Default PowerShell startup is slow ({default_ms:.0f}ms)."
            )
        return _make_check(
            _CHECK_ID,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=symptom,
            root_cause=(
                "PowerShell $PROFILE initialization adds noticeable latency to "
                "non-interactive invocations."
            ),
            evidence=evidence,
            remediation=_REMEDIATION_SNIPPET,
        )

    symptom = (
        f"PowerShell startup healthy: {default_ms:.0f}ms default vs "
        f"{noprofile_ms:.0f}ms -NoProfile (delta {delta_ms:.0f}ms)."
        if (default_ms is not None and noprofile_ms is not None and delta_ms is not None)
        else "PowerShell startup check completed without latency warning."
    )
    return _make_check(
        _CHECK_ID,
        severity="OK",
        status="ok",
        fixable=False,
        symptom=symptom,
        evidence=evidence,
    )


CELL_CHECKS = {_CHECK_ID: _check_env_powershell_profile}
