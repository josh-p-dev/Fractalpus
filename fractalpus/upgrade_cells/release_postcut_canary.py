# cli-only-intentional: reason=release post-cut canary invoked via release-precut-gate postcut CLI expiry=2027-06-30
"""End-to-End Release Post-Cut Canary (AR-1 #8052).

Pure ``fractalpus.*`` and stdlib module verifying post-release host health:
1. Clean temp-dir wheel/module import outside the repository root without
   mutating the caller's ``cwd`` or ``os.environ``.
2. Fastpath upgrade latency budget evaluation (zero invented hard caps).
3. Recursive scan for ``0`` double ``*.lock.lock`` files across ``scan_roots``.
4. Recursive scan for ``0`` disguised native shadow binaries (reusing
   ``enrolled_fleet_canary`` and ``clean_room_upgrade_parity_crucible`` helpers).
5. Atomic JSON canary receipt writing via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.clean_room_upgrade_parity_crucible import (
    SHADOW_BIN_NAMES,
)
from fractalpus.upgrade_cells.enrolled_fleet_canary import (
    _DISGUISED_SHADOW_RE,
    _is_shadow_binary_name,
)

POSTCUT_CANARY_SCHEMA_VERSION = "release_postcut_canary.v1"
DEFAULT_IMPORT_MODULE = "fractalpus"
DEFAULT_TIMEOUT_SECONDS = 60.0

__all__ = [
    "DEFAULT_IMPORT_MODULE",
    "DEFAULT_TIMEOUT_SECONDS",
    "POSTCUT_CANARY_SCHEMA_VERSION",
    "SHADOW_BIN_NAMES",
    "check_clean_wheel_import",
    "check_latency_budget",
    "format_postcut_canary_report",
    "run_release_postcut_canary",
    "scan_double_lock_files",
    "scan_shadow_binaries",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_within_dir(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def check_clean_wheel_import(
    *,
    repo_root: Path | str = ".",
    wheel_path: Path | str | None = None,
    import_module: str = DEFAULT_IMPORT_MODULE,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Import ``import_module`` in a fresh temp directory outside ``repo_root``.

    Never mutates caller ``cwd`` or ``os.environ``.
    """
    resolved_repo = Path(repo_root).resolve()
    resolved_wheel = Path(wheel_path).resolve() if wheel_path is not None else None
    module_name = str(import_module).strip() or DEFAULT_IMPORT_MODULE

    if resolved_wheel is not None and not resolved_wheel.is_file():
        return {
            "ok": False,
            "module": module_name,
            "wheel_path": str(resolved_wheel),
            "returncode": -1,
            "duration_ms": 0.0,
            "stdout_preview": "",
            "stderr_preview": f"Wheel archive not found: {resolved_wheel}",
            "cwd_outside_repo": False,
            "temp_dir_cleaned": True,
        }

    temp_dir = Path(tempfile.mkdtemp(prefix="fractalpus-postcut-canary-"))
    cwd_outside_repo = not _is_within_dir(temp_dir, resolved_repo)
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    if resolved_wheel is not None:
        env["PYTHONPATH"] = str(resolved_wheel)
    else:
        existing_pp = env.get("PYTHONPATH", "").strip()
        if existing_pp:
            filtered = [
                part
                for part in existing_pp.split(os.pathsep)
                if part and not _is_within_dir(Path(part), resolved_repo)
            ]
            if filtered:
                env["PYTHONPATH"] = os.pathsep.join(filtered)
            else:
                env.pop("PYTHONPATH", None)

    probe_code = (
        f"import importlib; mod = importlib.import_module({module_name!r}); "
        f"print(getattr(mod, '__file__', '') or 'namespace')"
    )
    t0 = time.perf_counter()
    result: dict[str, Any]
    try:
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            cwd=str(temp_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout_seconds),
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rc = int(proc.returncode)
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        result = {
            "ok": rc == 0 and cwd_outside_repo,
            "module": module_name,
            "wheel_path": str(resolved_wheel) if resolved_wheel is not None else None,
            "returncode": rc,
            "duration_ms": duration_ms,
            "stdout_preview": stdout[:300],
            "stderr_preview": stderr[:300] if rc != 0 else "",
            "cwd_outside_repo": cwd_outside_repo,
            "temp_dir_cleaned": False,
        }
    except subprocess.TimeoutExpired:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        result = {
            "ok": False,
            "module": module_name,
            "wheel_path": str(resolved_wheel) if resolved_wheel is not None else None,
            "returncode": -1,
            "duration_ms": duration_ms,
            "stdout_preview": "",
            "stderr_preview": f"Clean import probe timed out after {timeout_seconds}s",
            "cwd_outside_repo": cwd_outside_repo,
            "temp_dir_cleaned": False,
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    result["temp_dir_cleaned"] = not temp_dir.exists()
    return result


def check_latency_budget(
    *,
    upgrade_latency_ms: float | None = None,
    latency_budget_ms: float | None = None,
) -> dict[str, Any]:
    """Evaluate fastpath upgrade latency against an optional caller-supplied budget.

    Never applies an invented hard cap: when either value is omitted, reports
    ``status="skipped"`` truthfully.
    """
    measured = float(upgrade_latency_ms) if upgrade_latency_ms is not None else None
    budget = float(latency_budget_ms) if latency_budget_ms is not None else None

    if measured is None or budget is None:
        return {
            "ok": True,
            "status": "skipped",
            "latency_ms": measured,
            "budget_ms": budget,
            "reason": "latency_ms and/or budget_ms not supplied",
        }

    if measured < 0 or budget < 0:
        return {
            "ok": False,
            "status": "failed",
            "latency_ms": measured,
            "budget_ms": budget,
            "reason": "latency_ms and budget_ms must be non-negative",
        }

    within_budget = measured <= budget
    return {
        "ok": within_budget,
        "status": "passed" if within_budget else "failed",
        "latency_ms": measured,
        "budget_ms": budget,
        "reason": None if within_budget else f"{measured}ms exceeds budget {budget}ms",
    }


def scan_double_lock_files(scan_roots: Iterable[Path | str]) -> dict[str, Any]:
    """Recursively scan ``scan_roots`` (skipping ``.git``) for ``*.lock.lock`` files."""
    offenders: list[str] = []
    scanned_roots: list[str] = []
    for raw_root in scan_roots:
        root = Path(raw_root)
        scanned_roots.append(str(root))
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            base = Path(dirpath)
            for name in filenames:
                if name.lower().endswith(".lock.lock"):
                    offenders.append(str(base / name))

    offenders = sorted(set(offenders))
    return {
        "ok": len(offenders) == 0,
        "count": len(offenders),
        "paths": offenders,
        "scanned_roots": scanned_roots,
    }


def scan_shadow_binaries(scan_roots: Iterable[Path | str]) -> dict[str, Any]:
    """Recursively scan ``scan_roots`` (skipping ``.git``) for disguised shadow binaries."""
    offenders: list[str] = []
    scanned_roots: list[str] = []
    for raw_root in scan_roots:
        root = Path(raw_root)
        scanned_roots.append(str(root))
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            base = Path(dirpath)
            for name in filenames:
                if _is_shadow_binary_name(name) or bool(_DISGUISED_SHADOW_RE.match(name)):
                    offenders.append(str(base / name))

    offenders = sorted(set(offenders))
    return {
        "ok": len(offenders) == 0,
        "count": len(offenders),
        "paths": offenders,
        "scanned_roots": scanned_roots,
    }


def run_release_postcut_canary(
    repo_root: Path | str = ".",
    *,
    wheel_path: Path | str | None = None,
    import_module: str = DEFAULT_IMPORT_MODULE,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    upgrade_latency_ms: float | None = None,
    latency_budget_ms: float | None = None,
    scan_roots: Iterable[Path | str] | None = None,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run all end-to-end release post-cut canary checks and optionally write a receipt."""
    resolved_repo = Path(repo_root).resolve()
    roots = list(scan_roots) if scan_roots else [resolved_repo]

    import_check = check_clean_wheel_import(
        repo_root=resolved_repo,
        wheel_path=wheel_path,
        import_module=import_module,
        timeout_seconds=timeout_seconds,
    )
    latency_check = check_latency_budget(
        upgrade_latency_ms=upgrade_latency_ms,
        latency_budget_ms=latency_budget_ms,
    )
    double_lock_check = scan_double_lock_files(roots)
    shadow_check = scan_shadow_binaries(roots)

    checks = {
        "clean_wheel_import": import_check,
        "latency_budget": latency_check,
        "double_lock_files": double_lock_check,
        "shadow_binaries": shadow_check,
    }
    passed = all(bool(item.get("ok")) for item in checks.values())
    receipt_str = str(Path(receipt_path)) if receipt_path is not None else None

    report: dict[str, Any] = {
        "schema_version": POSTCUT_CANARY_SCHEMA_VERSION,
        "checked_utc": _utc_now_iso(),
        "passed": passed,
        "honesty_level": "live_verified" if passed else "failed",
        "repo_root": str(resolved_repo),
        "checks": checks,
        "receipt_path": receipt_str,
    }

    if receipt_path is not None:
        atomic_write_json(receipt_path, report)

    return report


def format_postcut_canary_report(report: dict[str, Any]) -> str:
    """Format a human-readable summary for ``run_release_postcut_canary``."""
    status = "PASS" if report.get("passed") else "FAIL"
    lines = [
        f"Release Post-Cut Canary: {status} ({report.get('schema_version', '')})",
        f"  checked_utc: {report.get('checked_utc', '')}",
        f"  honesty_level: {report.get('honesty_level', '')}",
    ]
    checks = report.get("checks", {})
    if isinstance(checks, dict):
        for name, detail in checks.items():
            if not isinstance(detail, dict):
                continue
            ok_label = "PASS" if detail.get("ok") else "FAIL"
            extra = ""
            if "count" in detail:
                extra = f" (count={detail['count']})"
            elif "status" in detail:
                extra = f" (status={detail['status']}, latency_ms={detail.get('latency_ms')}, budget_ms={detail.get('budget_ms')})"
            elif "duration_ms" in detail:
                extra = f" (module={detail.get('module')}, duration_ms={detail.get('duration_ms')})"
            lines.append(f"  - {name}: {ok_label}{extra}")
    if report.get("receipt_path"):
        lines.append(f"  receipt: {report['receipt_path']}")
    return "\n".join(lines)
