"""3-OS installer & upgrade fault-injection SLO chaos suite.

Pure Python 3.11+ stdlib ONLY (zero third-party runtime packages).
Runs four deterministic fault-injection scenarios against real temporary
filesystem slots, archives, permissions, and PATH shims:

1. ``truncated_archive``: truncated ``.tar.gz`` and ``.zip`` extraction fails
   closed and leaves the N-1 active slot intact.
2. ``mid_swap_crash_rollback``: simulated mid-swap crash triggers N-1 rollback
   within ``rollback_slo_ms`` (default 200 ms) with verified tree hash parity.
3. ``readonly_target_dir``: write-protected / read-only target fails closed
   without corrupting the active slot (cross-OS Windows/macOS/Linux safe).
4. ``stale_shim_shadowing``: detects a stale CLI shim shadowing a current shim
   on a simulated ``PATH``, quarantines it fail-closed, and verifies the
   remaining CLI executes cleanly.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_ROLLBACK_SLO_MS: float = 200.0
DEFAULT_INSTALL_SLO_BUDGET_MS: float = 60000.0
SCENARIO_NAMES: tuple[str, ...] = (
    "truncated_archive",
    "mid_swap_crash_rollback",
    "readonly_target_dir",
    "stale_shim_shadowing",
)

RollbackHook = Callable[[Path, Path], None]


def _sha256_tree(root: Path) -> dict[str, str]:
    """Return a deterministic ``{posix_relpath: sha256_hex}`` map for ``root``."""
    if not root.exists():
        return {}
    digests: dict[str, str] = {}
    for entry in sorted(root.rglob("*")):
        if entry.is_file():
            rel = entry.relative_to(root).as_posix()
            h = hashlib.sha256()
            h.update(entry.read_bytes())
            digests[rel] = h.hexdigest()
    return digests


def _seed_active_slot(slot_dir: Path, version: str = "slot-prev") -> dict[str, str]:
    """Populate a realistic installer slot directory and return its tree hash map."""
    slot_dir.mkdir(parents=True, exist_ok=True)
    (slot_dir / "version.txt").write_text(f"{version}\n", encoding="utf-8")
    (slot_dir / "cli_entry.py").write_text(
        f'print("fractalpus-slot {version}")\n',
        encoding="utf-8",
    )
    (slot_dir / "payload.bin").write_bytes(
        hashlib.sha256(f"payload:{version}".encode()).digest() * 4
    )
    return _sha256_tree(slot_dir)


def _copy_slot(src: Path, dst: Path) -> None:
    """Copy a slot directory cleanly to ``dst``."""
    if dst.exists():
        _restore_writable_tree(dst)
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def _restore_writable_tree(root: Path) -> None:
    """Restore owner read/write/execute bits recursively for safe cleanup."""
    if not root.exists():
        return
    try:
        os.chmod(root, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        try:
            os.chmod(dp, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass
        for dname in dirnames:
            try:
                os.chmod(dp / dname, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            except OSError:
                pass
        for fname in filenames:
            try:
                os.chmod(dp / fname, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass


def _make_valid_tar_gz(dest: Path, version: str) -> bytes:
    """Create a valid ``.tar.gz`` release archive and return its raw bytes."""
    with tempfile.TemporaryDirectory() as stage_tmp:
        stage = Path(stage_tmp) / "pkg"
        _seed_active_slot(stage, version=version)
        with tarfile.open(dest, "w:gz") as tf:
            for item in sorted(stage.rglob("*")):
                arcname = item.relative_to(stage).as_posix()
                tf.add(item, arcname=arcname)
    return dest.read_bytes()


def _make_valid_zip(dest: Path, version: str) -> bytes:
    """Create a valid ``.zip`` release archive and return its raw bytes."""
    with tempfile.TemporaryDirectory() as stage_tmp:
        stage = Path(stage_tmp) / "pkg"
        _seed_active_slot(stage, version=version)
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(stage.rglob("*")):
                if item.is_file():
                    arcname = item.relative_to(stage).as_posix()
                    zf.write(item, arcname=arcname)
    return dest.read_bytes()


def _default_rollback(active_dir: Path, backup_dir: Path) -> None:
    """Fail-closed N-1 rollback via atomic same-parent directory swap."""
    if not backup_dir.exists():
        raise FileNotFoundError(f"N-1 backup missing: {backup_dir}")
    quarantine = active_dir.parent / f".corrupt-{time.monotonic_ns()}"
    if active_dir.exists():
        os.replace(active_dir, quarantine)
    os.replace(backup_dir, active_dir)
    if quarantine.exists():
        _restore_writable_tree(quarantine)
        shutil.rmtree(quarantine, ignore_errors=True)


def _scenario_truncated_archive(work_root: Path) -> dict[str, Any]:
    """Scenario 1: truncated ``.tar.gz`` and ``.zip`` fail closed cleanly."""
    t0 = time.perf_counter()
    case_dir = work_root / "s1_truncated_archive"
    active_dir = case_dir / "active"
    staging_dir = case_dir / "staging"
    archives_dir = case_dir / "archives"
    archives_dir.mkdir(parents=True, exist_ok=True)
    baseline = _seed_active_slot(active_dir, version="slot-prev")

    tar_path = archives_dir / "release.tar.gz"
    zip_path = archives_dir / "release.zip"
    tar_bytes = _make_valid_tar_gz(tar_path, version="slot-next")
    zip_bytes = _make_valid_zip(zip_path, version="slot-next")

    # Truncate both archives mid-stream to simulate interrupted downloads.
    tar_path.write_bytes(tar_bytes[: max(16, len(tar_bytes) // 3)])
    zip_path.write_bytes(zip_bytes[: max(16, len(zip_bytes) // 3)])

    tar_rejected = False
    tar_error = ""
    tar_stage = staging_dir / "tar_extract"
    tar_stage.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tar_stage, filter="data")
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        tar_rejected = True
        tar_error = f"{type(exc).__name__}: {exc}"
        shutil.rmtree(tar_stage, ignore_errors=True)

    zip_rejected = False
    zip_error = ""
    zip_stage = staging_dir / "zip_extract"
    zip_stage.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise zipfile.BadZipFile(f"corrupt member: {bad_member}")
            zf.extractall(zip_stage)
    except (zipfile.BadZipFile, EOFError, OSError, zlib.error) as exc:
        zip_rejected = True
        zip_error = f"{type(exc).__name__}: {exc}"
        shutil.rmtree(zip_stage, ignore_errors=True)

    post_hashes = _sha256_tree(active_dir)
    active_intact = post_hashes == baseline
    passed = tar_rejected and zip_rejected and active_intact

    reasons: list[str] = []
    if not tar_rejected:
        reasons.append("truncated .tar.gz was not rejected")
    if not zip_rejected:
        reasons.append("truncated .zip was not rejected")
    if not active_intact:
        reasons.append("active N-1 slot changed after truncated archive fault")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "name": "truncated_archive",
        "passed": passed,
        "detail": (
            "Both truncated .tar.gz and .zip rejected; N-1 active slot intact."
            if passed
            else "; ".join(reasons)
        ),
        "reason": "" if passed else "; ".join(reasons),
        "elapsed_ms": round(elapsed_ms, 3),
        "metrics": {
            "tar_gz_rejected": tar_rejected,
            "tar_gz_error": tar_error,
            "zip_rejected": zip_rejected,
            "zip_error": zip_error,
            "active_slot_intact": active_intact,
        },
    }


def _scenario_mid_swap_crash_rollback(
    work_root: Path,
    *,
    rollback_slo_ms: float,
    rollback_hook: RollbackHook | None = None,
) -> tuple[dict[str, Any], float]:
    """Scenario 2: injected crash mid-swap triggers N-1 rollback within SLO."""
    t0 = time.perf_counter()
    case_dir = work_root / "s2_mid_swap_crash"
    active_dir = case_dir / "active"
    backup_dir = case_dir / "backup_n_minus_1"
    baseline = _seed_active_slot(active_dir, version="slot-prev")
    _copy_slot(active_dir, backup_dir)

    crash_triggered = False
    rollback_error = ""
    rb_start = 0.0
    rollback_ms = 0.0
    hook = rollback_hook if rollback_hook is not None else _default_rollback

    try:
        # Simulate partial destructive overwrite mid-swap before crash.
        (active_dir / "version.txt").write_text("slot-next-partial-corrupt\n", encoding="utf-8")
        (active_dir / "partial_tmp.bin").write_bytes(b"\x00" * 32)
        raise RuntimeError("simulated mid-swap power loss / crash")
    except RuntimeError:
        crash_triggered = True
        rb_start = time.perf_counter()
        try:
            hook(active_dir, backup_dir)
        except Exception as exc:  # noqa: BLE001
            rollback_error = f"{type(exc).__name__}: {exc}"
        finally:
            rollback_ms = (time.perf_counter() - rb_start) * 1000.0

    post_hashes = _sha256_tree(active_dir)
    active_intact = post_hashes == baseline
    within_slo = rollback_ms < rollback_slo_ms
    passed = crash_triggered and not rollback_error and active_intact and within_slo

    reasons: list[str] = []
    if not crash_triggered:
        reasons.append("mid-swap crash was not triggered")
    if rollback_error:
        reasons.append(f"rollback raised error: {rollback_error}")
    if not active_intact:
        reasons.append("active slot hash mismatch after rollback (N-1 corrupted)")
    if not within_slo:
        reasons.append(
            f"rollback_ms {rollback_ms:.3f}ms exceeded rollback_slo_ms {rollback_slo_ms:.3f}ms"
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return (
        {
            "name": "mid_swap_crash_rollback",
            "passed": passed,
            "detail": (
                f"Rollback restored N-1 slot intact in {rollback_ms:.3f}ms "
                f"(SLO < {rollback_slo_ms:.3f}ms)."
                if passed
                else "; ".join(reasons)
            ),
            "reason": "" if passed else "; ".join(reasons),
            "elapsed_ms": round(elapsed_ms, 3),
            "metrics": {
                "crash_triggered": crash_triggered,
                "rollback_ms": round(rollback_ms, 3),
                "rollback_slo_ms": float(rollback_slo_ms),
                "within_slo": within_slo,
                "active_slot_intact": active_intact,
            },
        },
        rollback_ms,
    )


def _scenario_readonly_target_dir(work_root: Path) -> dict[str, Any]:
    """Scenario 3: write-protected / read-only target fails closed cleanly."""
    t0 = time.perf_counter()
    case_dir = work_root / "s3_readonly_target"
    active_dir = case_dir / "active"
    target_dir = case_dir / "readonly_bin"
    target_dir.mkdir(parents=True, exist_ok=True)
    baseline = _seed_active_slot(active_dir, version="slot-prev")

    protected_file = target_dir / "installed_marker.txt"
    protected_file.write_text("locked-v1\n", encoding="utf-8")

    write_refused = False
    refusal_error = ""
    try:
        # Apply OS read-only bits on both the file and directory.
        if os.name == "nt":
            os.chmod(protected_file, stat.S_IREAD)
            os.chmod(target_dir, stat.S_IREAD | stat.S_IEXEC)
        else:
            os.chmod(protected_file, 0o444)
            os.chmod(target_dir, 0o555)

        # Attempt real filesystem writes against the protected target.
        probe_file = target_dir / "should_fail.tmp"
        try:
            probe_file.write_text("overwrite\n", encoding="utf-8")
            # On Windows NTFS (or POSIX root), owner token can still create new
            # files in a 0o555 directory; verify OS enforcement on the read-only
            # file itself so we never rely on mocks.
            probe_file.unlink(missing_ok=True)
            protected_file.write_text("overwrite\n", encoding="utf-8")
        except (PermissionError, OSError) as exc:
            write_refused = True
            refusal_error = f"{type(exc).__name__}: {exc}"
    finally:
        # Always restore writable bits before returning so teardown succeeds on 3 OSes.
        _restore_writable_tree(target_dir)

    post_hashes = _sha256_tree(active_dir)
    active_intact = post_hashes == baseline
    marker_intact = protected_file.read_text(encoding="utf-8") == "locked-v1\n"
    passed = write_refused and active_intact and marker_intact

    reasons: list[str] = []
    if not write_refused:
        reasons.append("write to read-only target was unexpectedly permitted")
    if not active_intact:
        reasons.append("active slot was corrupted after read-only target failure")
    if not marker_intact:
        reasons.append("protected target marker was mutated")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "name": "readonly_target_dir",
        "passed": passed,
        "detail": (
            f"Read-only target refused write ({refusal_error}); N-1 active slot intact."
            if passed
            else "; ".join(reasons)
        ),
        "reason": "" if passed else "; ".join(reasons),
        "elapsed_ms": round(elapsed_ms, 3),
        "metrics": {
            "write_refused": write_refused,
            "refusal_error": refusal_error,
            "marker_intact": marker_intact,
            "active_slot_intact": active_intact,
        },
    }


def _write_shim(bin_dir: Path, payload_script: Path) -> Path:
    """Write a cross-OS CLI shim pair pointing to ``payload_script``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        shim = bin_dir / "fractalpus.cmd"
        shim.write_text(
            f'@echo off\r\n"{sys.executable}" "{payload_script}" %*\r\n',
            encoding="utf-8",
        )
        return shim
    shim = bin_dir / "fractalpus"
    shim.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{payload_script}" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(shim, 0o755)
    return shim


def _scenario_stale_shim_shadowing(work_root: Path) -> dict[str, Any]:
    """Scenario 4: detect shadowed stale shim on PATH and remediate fail-closed."""
    t0 = time.perf_counter()
    case_dir = work_root / "s4_stale_shim"
    stale_bin = case_dir / "stale_bin"
    fresh_bin = case_dir / "fresh_bin"
    quarantine_dir = case_dir / "quarantine"
    scripts_dir = case_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    stale_py = scripts_dir / "stale_cli.py"
    stale_py.write_text('print("fractalpus slot-stale")\n', encoding="utf-8")
    fresh_py = scripts_dir / "fresh_cli.py"
    fresh_py.write_text('print("fractalpus slot-current")\n', encoding="utf-8")

    stale_shim = _write_shim(stale_bin, stale_py)
    fresh_shim = _write_shim(fresh_bin, fresh_py)
    simulated_path = os.pathsep.join([str(stale_bin), str(fresh_bin)])

    first_hit = shutil.which("fractalpus", path=simulated_path)
    shadow_detected = bool(
        first_hit and Path(first_hit).resolve() == stale_shim.resolve()
    )

    remediated = False
    after_hit: str | None = None
    cli_output = ""
    cli_healthy = False

    if shadow_detected:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        os.replace(stale_shim, quarantine_dir / stale_shim.name)
        after_hit = shutil.which("fractalpus", path=simulated_path)
        remediated = bool(
            after_hit and Path(after_hit).resolve() == fresh_shim.resolve()
        )
        if remediated and after_hit is not None:
            proc = subprocess.run(
                [after_hit],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            cli_output = proc.stdout.strip()
            cli_healthy = proc.returncode == 0 and "slot-current" in cli_output

    passed = shadow_detected and remediated and cli_healthy
    reasons: list[str] = []
    if not shadow_detected:
        reasons.append(f"stale shim shadowing was not detected (first_hit={first_hit!r})")
    if not remediated:
        reasons.append(f"remediation did not resolve to fresh shim (after_hit={after_hit!r})")
    if not cli_healthy:
        reasons.append(f"resolved CLI shim unhealthy (output={cli_output!r})")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "name": "stale_shim_shadowing",
        "passed": passed,
        "detail": (
            f"Detected and quarantined stale shim; active CLI resolved to {cli_output!r}."
            if passed
            else "; ".join(reasons)
        ),
        "reason": "" if passed else "; ".join(reasons),
        "elapsed_ms": round(elapsed_ms, 3),
        "metrics": {
            "shadow_detected": shadow_detected,
            "remediated": remediated,
            "cli_healthy": cli_healthy,
            "cli_output": cli_output,
        },
    }


def run_installer_slo_chaos_suite(
    tmp_root: str | Path,
    *,
    rollback_slo_ms: float = DEFAULT_ROLLBACK_SLO_MS,
    install_slo_budget_ms: float = DEFAULT_INSTALL_SLO_BUDGET_MS,
    rollback_hook: RollbackHook | None = None,
) -> dict[str, Any]:
    """Run all 4 installer fault-injection SLO chaos scenarios under ``tmp_root``.

    Args:
        tmp_root: Isolated directory root where temporary slots, archives, and
            shims are created and exercised.
        rollback_slo_ms: Maximum permitted N-1 rollback duration in ms (default 200.0).
        install_slo_budget_ms: Maximum total suite elapsed budget in ms (default 60000.0).
        rollback_hook: Optional callable ``(active_dir, backup_dir) -> None``
            used by adversarial tests to inject broken or slow rollback behavior.

    Returns:
        Structured receipt dictionary with ``all_passed``, ``scenarios``,
        ``rollback_ms``, ``install_slo_ms``, ``rollback_slo_ms``,
        ``install_slo_budget_ms``, and ``failure_reasons``.
    """
    suite_start = time.perf_counter()
    work_root = Path(tmp_root) / "installer_slo_chaos"
    work_root.mkdir(parents=True, exist_ok=True)

    s1 = _scenario_truncated_archive(work_root)
    s2, rollback_ms = _scenario_mid_swap_crash_rollback(
        work_root,
        rollback_slo_ms=float(rollback_slo_ms),
        rollback_hook=rollback_hook,
    )
    s3 = _scenario_readonly_target_dir(work_root)
    s4 = _scenario_stale_shim_shadowing(work_root)

    scenarios = [s1, s2, s3, s4]
    total_elapsed_ms = (time.perf_counter() - suite_start) * 1000.0

    failure_reasons: list[str] = [
        f"{s['name']}: {s['reason']}" for s in scenarios if not s["passed"] and s.get("reason")
    ]
    if total_elapsed_ms >= float(install_slo_budget_ms):
        failure_reasons.append(
            f"install_slo_ms {total_elapsed_ms:.3f}ms exceeded budget "
            f"{float(install_slo_budget_ms):.3f}ms"
        )

    all_passed = (
        all(bool(s["passed"]) for s in scenarios)
        and rollback_ms < float(rollback_slo_ms)
        and total_elapsed_ms < float(install_slo_budget_ms)
    )

    return {
        "schema_version": "1.0",
        "platform": sys.platform,
        "all_passed": all_passed,
        "scenarios": scenarios,
        "scenarios_passed": sum(1 for s in scenarios if s["passed"]),
        "scenarios_total": len(scenarios),
        "rollback_ms": round(rollback_ms, 3),
        "install_slo_ms": round(total_elapsed_ms, 3),
        "rollback_slo_ms": float(rollback_slo_ms),
        "install_slo_budget_ms": float(install_slo_budget_ms),
        "failure_reasons": failure_reasons,
    }


__all__ = [
    "DEFAULT_INSTALL_SLO_BUDGET_MS",
    "DEFAULT_ROLLBACK_SLO_MS",
    "SCENARIO_NAMES",
    "run_installer_slo_chaos_suite",
]
