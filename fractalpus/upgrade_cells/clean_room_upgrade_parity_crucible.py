# cli-only-intentional: reason=clean-room upgrade parity crucible invoked via onboarding-crucible CLI expiry=2027-06-30
"""Clean-room consumer upgrade & shadow-free doctor parity crucible (ZU-3 #7884).

Verifies three real filesystem/CLI invariants inside isolated temporary directories:
1. ``.ops/fractalpus.lock.json`` version sync parity with installed ``fractalpus.__version__``
   (both drift/mismatch detection and convergence sync).
2. Shadow-free CLI resolution: detects disguised ``~/.local/bin/fractalpus`` /
   ``~/.local/bin/fractalpus.exe`` native shadow binaries in an isolated temp home
   and verifies the shadow-free pass.
3. Clean ``doctor`` exit ``0`` parity probe against the clean-room consumer workspace.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fractalpus
from fractalpus.release_train.cross_os_cleanroom_release import (
    build_public_reliability_scorecard,
    verify_cleanroom_venv_wheel_install,
    verify_upgrade_with_rollback,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CRUCIBLE_SCHEMA_VERSION = "1.0"
LOCKFILE_RELPATH = Path(".ops") / "fractalpus.lock.json"
SHADOW_BIN_NAMES: tuple[str, ...] = ("fractalpus", "fractalpus.exe")
_DRIFT_SENTINEL_VERSION = "0.0.0-drift"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _subprocess_env(plugin_root: Path, *, home_dir: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "").strip()
    root_str = str(plugin_root)
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if root_str not in parts:
            env["PYTHONPATH"] = os.pathsep.join([root_str, existing_pp])
    else:
        env["PYTHONPATH"] = root_str
    env["PLUGIN_ROOT"] = root_str
    env.setdefault("PYTHONUTF8", "1")
    if home_dir is not None:
        env["HOME"] = str(home_dir)
        env["USERPROFILE"] = str(home_dir)
    return env


def check_lockfile_version_sync(workspace: Path, expected_version: str) -> dict[str, Any]:
    """Check ``.ops/fractalpus.lock.json`` version parity against *expected_version*."""
    lock_path = Path(workspace) / LOCKFILE_RELPATH
    if not lock_path.is_file():
        return {
            "ok": False,
            "exists": False,
            "drifted": True,
            "expected_version": expected_version,
            "actual_version": None,
            "lockfile_path": str(lock_path),
        }
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "exists": True,
            "drifted": True,
            "expected_version": expected_version,
            "actual_version": None,
            "error": f"{type(exc).__name__}: {exc}",
            "lockfile_path": str(lock_path),
        }
    actual = None
    if isinstance(payload, dict):
        raw_v = payload.get("version") or payload.get("fractalpus_version")
        if isinstance(raw_v, str):
            actual = raw_v.strip()
    matched = bool(actual == expected_version)
    return {
        "ok": matched,
        "exists": True,
        "drifted": not matched,
        "expected_version": expected_version,
        "actual_version": actual,
        "lockfile_path": str(lock_path),
    }


def sync_lockfile_version(workspace: Path, version: str) -> Path:
    """Write ``.ops/fractalpus.lock.json`` atomically with *version*."""
    lock_path = Path(workspace) / LOCKFILE_RELPATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": CRUCIBLE_SCHEMA_VERSION,
        "version": version,
        "updated_utc": _utc_now_iso(),
    }
    tmp_path = lock_path.with_name(f".{lock_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, lock_path)
    return lock_path


def check_shadow_free_cli(home_dir: Path) -> dict[str, Any]:
    """Verify no disguised ``~/.local/bin/fractalpus`` shadow binary exists under *home_dir*."""
    bin_dir = Path(home_dir) / ".local" / "bin"
    checked_paths: list[str] = []
    shadows_found: list[str] = []
    for name in SHADOW_BIN_NAMES:
        candidate = bin_dir / name
        checked_paths.append(str(candidate))
        if candidate.exists() or candidate.is_symlink():
            shadows_found.append(str(candidate))
    return {
        "ok": len(shadows_found) == 0,
        "bin_dir": str(bin_dir),
        "checked_paths": checked_paths,
        "shadows_found": shadows_found,
    }


def run_doctor_parity_probe(
    workspace: Path,
    *,
    home_dir: Path | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run ``python -m fractalpus doctor`` in *workspace* and return a structured receipt."""
    t0 = time.perf_counter()
    plugin_root = _resolve_plugin_root()
    env = _subprocess_env(plugin_root, home_dir=home_dir)
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "doctor"],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    rc = int(proc.returncode)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    exit_zero = rc == 0
    return {
        "ok": exit_zero,
        "returncode": rc,
        "checks": {
            "exit_zero": exit_zero,
            "stdout_nonempty": bool(stdout.strip()),
        },
        "duration_ms": duration_ms,
        "stdout_preview": stdout.strip()[:300],
        "stderr_preview": stderr.strip()[:300] if not exit_zero else "",
    }


def run_clean_room_upgrade_parity_crucible(
    keep_temp: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute the clean-room consumer upgrade & shadow-free doctor parity crucible."""
    t0 = time.perf_counter()
    installed_version = str(getattr(fractalpus, "__version__", "")).strip()
    temp_roots: list[Path] = []
    try:
        crucible_root = Path(tempfile.mkdtemp(prefix="fractalpus-zu3-upgrade-parity-"))
        temp_roots.append(crucible_root)

        consumer_ws = Path(repo_root) if repo_root is not None else (crucible_root / "consumer-ws")
        if repo_root is None:
            consumer_ws.mkdir(parents=True, exist_ok=True)
            (consumer_ws / "README.md").write_text("# Clean-room consumer workspace\n", encoding="utf-8")

        # 1. Lockfile version sync: drift detection -> convergence sync -> parity pass.
        lock_ws = crucible_root / "lockfile-ws"
        lock_ws.mkdir(parents=True, exist_ok=True)
        sync_lockfile_version(lock_ws, _DRIFT_SENTINEL_VERSION)
        drift_check = check_lockfile_version_sync(lock_ws, installed_version)
        sync_lockfile_version(lock_ws, installed_version)
        synced_check = check_lockfile_version_sync(lock_ws, installed_version)
        lockfile_ok = bool(
            installed_version
            and drift_check["ok"] is False
            and drift_check["drifted"] is True
            and synced_check["ok"] is True
            and synced_check["drifted"] is False
        )

        # 2. Shadow-free CLI resolution in an isolated temp HOME/.local/bin.
        fake_home = crucible_root / "home"
        fake_bin = fake_home / ".local" / "bin"
        fake_bin.mkdir(parents=True, exist_ok=True)
        shadow_files = [fake_bin / name for name in SHADOW_BIN_NAMES]
        for sfile in shadow_files:
            sfile.write_text("#!/bin/sh\necho shadow\n", encoding="utf-8")
        shadow_detected = check_shadow_free_cli(fake_home)
        for sfile in shadow_files:
            sfile.unlink(missing_ok=True)
        shadow_clean = check_shadow_free_cli(fake_home)
        shadow_ok = bool(
            shadow_detected["ok"] is False
            and len(shadow_detected["shadows_found"]) == len(SHADOW_BIN_NAMES)
            and shadow_clean["ok"] is True
            and len(shadow_clean["shadows_found"]) == 0
        )

        # 3. Real doctor exit 0 parity probe against the clean-room consumer workspace.
        doctor_receipt = run_doctor_parity_probe(consumer_ws, home_dir=fake_home)
        doctor_ok = bool(doctor_receipt["ok"] is True and doctor_receipt["returncode"] == 0)

        all_ok = bool(lockfile_ok and shadow_ok and doctor_ok)
        checks = {
            "lockfile_sync": {
                "ok": lockfile_ok,
                "drift_detected": bool(drift_check["drifted"]),
                "synced_after_convergence": bool(synced_check["ok"]),
                "expected_version": installed_version,
                "drift_version": drift_check["actual_version"],
                "synced_version": synced_check["actual_version"],
            },
            "shadow_free_cli": {
                "ok": shadow_ok,
                "shadow_detected_ok": shadow_detected["ok"] is False,
                "detected_count": len(shadow_detected["shadows_found"]),
                "shadow_free_pass": shadow_clean["ok"] is True,
                "remaining_shadows": list(shadow_clean["shadows_found"]),
            },
            "doctor_parity": doctor_receipt,
        }
    finally:
        if not keep_temp:
            for root in temp_roots:
                shutil.rmtree(root, ignore_errors=True)

    cleaned_up = bool(not keep_temp and all(not p.exists() for p in temp_roots))
    return {
        "schema_version": CRUCIBLE_SCHEMA_VERSION,
        "ok": all_ok,
        "installed_version": installed_version,
        "checks": checks,
        "temp_roots": [str(p) for p in temp_roots],
        "cleaned_up": cleaned_up,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def verify_clean_room_wheel_parity(
    wheel_path: Path | str,
    *,
    package_name: str | None = None,
    required_assets: tuple[str, ...] = (),
    required_skills: tuple[str, ...] = (),
    required_pcp_templates: tuple[str, ...] = (),
    required_smartscripts: tuple[str, ...] = (),
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Delegate clean-room venv wheel install parity check to cross_os_cleanroom_release."""
    return verify_cleanroom_venv_wheel_install(
        wheel_path,
        package_name=package_name,
        required_assets=required_assets,
        required_skills=required_skills,
        required_pcp_templates=required_pcp_templates,
        required_smartscripts=required_smartscripts,
        timeout_seconds=timeout_seconds,
    )


def verify_upgrade_rollback_parity(
    wheel_n_minus_1: Path | str,
    wheel_candidate: Path | str,
    *,
    package_name: str | None = None,
    required_assets: tuple[str, ...] = (),
    required_skills: tuple[str, ...] = (),
    required_pcp_templates: tuple[str, ...] = (),
    required_smartscripts: tuple[str, ...] = (),
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Delegate upgrade-with-rollback safety check to cross_os_cleanroom_release."""
    return verify_upgrade_with_rollback(
        wheel_n_minus_1,
        wheel_candidate,
        package_name=package_name,
        required_assets=required_assets,
        required_skills=required_skills,
        required_pcp_templates=required_pcp_templates,
        required_smartscripts=required_smartscripts,
        timeout_seconds=timeout_seconds,
    )


def build_parity_scorecard(
    *,
    package_name: str,
    package_version: str,
    cleanroom_venv: dict[str, Any],
    os_profiles: dict[str, Any] | None = None,
    upgrade_rollback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Delegate Bucket-A public reliability scorecard build to cross_os_cleanroom_release."""
    return build_public_reliability_scorecard(
        package_name=package_name,
        package_version=package_version,
        cleanroom_venv=cleanroom_venv,
        os_profiles=os_profiles,
        upgrade_rollback=upgrade_rollback,
    )


__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "LOCKFILE_RELPATH",
    "SHADOW_BIN_NAMES",
    "build_parity_scorecard",
    "check_lockfile_version_sync",
    "check_shadow_free_cli",
    "run_clean_room_upgrade_parity_crucible",
    "run_doctor_parity_probe",
    "sync_lockfile_version",
    "verify_clean_room_wheel_parity",
    "verify_upgrade_rollback_parity",
]
