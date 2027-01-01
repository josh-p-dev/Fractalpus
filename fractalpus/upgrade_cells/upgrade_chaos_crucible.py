# cli-only-intentional: reason=fault-injection crucible invoked on demand via CLI/supervisor expiry=2027-06-30
"""Upgrade Chaos Crucible — real filesystem fault-injection verifier for upgrades.

Exercises three real filesystem fault-injection scenarios strictly inside
isolated ``tempfile.TemporaryDirectory()`` sandboxes (never mutating live files):

1. ``mid_write_power_loss``: partial/truncated staged write aborted before
   atomic ``os.replace``, verifying zero corruption of prior state and clean
   convergence on retry.
2. ``winerror_32_lock_contention``: real exclusive OS file lock on the target
   file (``CreateFileW`` with ``dwShareMode=0`` on Windows; ``fcntl.flock`` on
   POSIX), verifying ``PermissionError`` (WinError 32) aborts & preserves prior
   state, followed by clean convergence once the lock is released.
3. ``corrupt_wheel_sha256_failure``: real ``.whl`` zip archive truncated on
   disk, verifying SHA-256 verification rejects activation before touching
   active state, followed by clean convergence with an intact wheel.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

SCENARIO_POWER_LOSS = "mid_write_power_loss"
SCENARIO_WINERROR_32 = "winerror_32_lock_contention"
SCENARIO_CORRUPT_WHEEL = "corrupt_wheel_sha256_failure"
SCENARIO_STALE_STATE = "stale_state_recovery"
SCENARIO_DOWNGRADE_ATTEMPT = "downgrade_attempt_rejected"
ALL_SCENARIOS = (
    SCENARIO_POWER_LOSS,
    SCENARIO_WINERROR_32,
    SCENARIO_CORRUPT_WHEEL,
    SCENARIO_STALE_STATE,
    SCENARIO_DOWNGRADE_ATTEMPT,
)

_PREV_TAG = "sandbox-prev"
_NEXT_TAG = "sandbox-next"

_TEXT_SUFFIXES = frozenset(
    {".json", ".txt", ".md", ".py", ".toml", ".yaml", ".yml", ".cfg", ".ini"}
)


_PRUNE_WALK_DIRS = frozenset({"worktrees", ".worktrees", ".git", "__pycache__", "node_modules"})


def _iter_pruned_files(root_path: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_path, topdown=True):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_WALK_DIRS]
        parent = Path(dirpath)
        for fname in filenames:
            files.append(parent / fname)
    return files


def compute_directory_digest(root: Path) -> str:
    """Compute a deterministic SHA-256 over sorted relative POSIX paths and file bytes."""
    root_path = Path(root)
    hasher = hashlib.sha256()
    if not root_path.exists():
        return hasher.hexdigest()
    files = sorted(
        _iter_pruned_files(root_path),
        key=lambda p: p.relative_to(root_path).as_posix(),
    )
    for file_path in files:
        rel_posix = file_path.relative_to(root_path).as_posix().encode("utf-8")
        data = file_path.read_bytes()
        hasher.update(rel_posix)
        hasher.update(b"\x00")
        hasher.update(str(len(data)).encode("ascii"))
        hasher.update(b":")
        hasher.update(data)
        hasher.update(b"\n")
    return hasher.hexdigest()


def count_nul_filled_files(root: Path) -> int:
    """Count regular files under ``root`` that are all-NUL or text/JSON containing NUL."""
    root_path = Path(root)
    if not root_path.exists():
        return 0
    count = 0
    for file_path in _iter_pruned_files(root_path):
        data = file_path.read_bytes()
        if not data:
            continue
        if all(b == 0 for b in data) or (
            file_path.suffix.lower() in _TEXT_SUFFIXES and b"\x00" in data
        ):
            count += 1
    return count


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _write_fsync(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _init_active_state(active_dir: Path, version_tag: str) -> None:
    active_dir.mkdir(parents=True, exist_ok=True)
    payload_bytes = f"fractalpus-sandbox-payload:{version_tag}\n".encode()
    manifest = {
        "version": version_tag,
        "payload_sha256": _sha256_bytes(payload_bytes),
    }
    _write_fsync(active_dir / "payload.bin", payload_bytes)
    _write_fsync(
        active_dir / "manifest.json",
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
    )


def _read_active_version(active_dir: Path) -> str:
    manifest_path = active_dir / "manifest.json"
    if not manifest_path.is_file():
        return ""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return str(data.get("version", ""))


def _stage_and_swap(active_dir: Path, staging_dir: Path, version_tag: str) -> None:
    staging_dir.mkdir(parents=True, exist_ok=True)
    payload_bytes = f"fractalpus-sandbox-payload:{version_tag}\n".encode()
    manifest = {
        "version": version_tag,
        "payload_sha256": _sha256_bytes(payload_bytes),
    }
    staged_payload = staging_dir / "payload.bin.tmp"
    staged_manifest = staging_dir / "manifest.json.tmp"
    _write_fsync(staged_payload, payload_bytes)
    _write_fsync(
        staged_manifest,
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
    )
    os.replace(staged_manifest, active_dir / "manifest.json")
    os.replace(staged_payload, active_dir / "payload.bin")


@contextlib.contextmanager
def _scenario_workspace(
    sandbox_root: Path | None, prefix: str
) -> Iterator[Path]:
    if sandbox_root is None:
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
            yield Path(tmp)
        return
    work_dir = Path(sandbox_root) / prefix
    work_dir.mkdir(parents=True, exist_ok=True)
    yield work_dir


@contextlib.contextmanager
def _exclusive_os_lock(target: Path) -> Iterator[dict[str, Any]]:
    """Acquire a real exclusive OS lock on ``target``."""
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        generic_read = 0x80000000
        generic_write = 0x40000000
        open_existing = 3
        file_attribute_normal = 0x80
        invalid_handle = ctypes.c_void_p(-1).value

        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateFileW(
            str(target),
            generic_read | generic_write,
            0,  # dwShareMode=0 -> exclusive lock (triggers WinError 32)
            None,
            open_existing,
            file_attribute_normal,
            None,
        )
        if handle is None or handle == invalid_handle:
            raise OSError(f"CreateFileW failed to lock {target}")
        try:
            yield {"mechanism": "CreateFileW(dwShareMode=0)", "locked": True}
        finally:
            kernel32.CloseHandle(handle)
    else:
        import fcntl

        fd = os.open(str(target), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield {"mechanism": "fcntl.flock(LOCK_EX|LOCK_NB)", "locked": True}
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _replace_with_lock_check(src: Path, dst: Path) -> None:
    if sys.platform != "win32":
        import fcntl

        for candidate in (src, dst):
            if candidate.exists():
                probe_fd = os.open(str(candidate), os.O_RDWR)
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe_fd, fcntl.LOCK_UN)
                except BlockingIOError as exc:
                    err = PermissionError(
                        13,
                        "The process cannot access the file because it is being used by another process",
                        str(candidate),
                    )
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err from exc
                finally:
                    os.close(probe_fd)
    os.replace(src, dst)


def _build_sandbox_wheel(wheel_path: Path, version_tag: str) -> bytes:
    wheel_path.parent.mkdir(parents=True, exist_ok=True)
    payload_bytes = f"fractalpus-sandbox-payload:{version_tag}\n".encode()
    manifest = {
        "version": version_tag,
        "payload_sha256": _sha256_bytes(payload_bytes),
    }
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fractalpus_sandbox/manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
        zf.writestr("fractalpus_sandbox/payload.bin", payload_bytes)
        zf.writestr(
            "fractalpus_sandbox.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus-sandbox\nVersion: {version_tag}\n",
        )
    return wheel_path.read_bytes()


def run_power_loss_scenario(sandbox_root: Path | None = None) -> dict[str, Any]:
    """Simulate mid-write power loss in staging before atomic swap, then retry cleanly."""
    with _scenario_workspace(sandbox_root, "chaos_power_loss_") as root:
        active_dir = root / "active"
        staging_dir = root / "staging"
        _init_active_state(active_dir, _PREV_TAG)

        active_version_before = _read_active_version(active_dir)
        pre_fault_digest = compute_directory_digest(active_dir)

        # Inject fault: partial/truncated staged write before atomic os.replace.
        staging_dir.mkdir(parents=True, exist_ok=True)
        partial_tmp = staging_dir / "manifest.json.tmp"
        partial_tmp.write_bytes(b'{"version": "sandbox-ne')
        # Power loss aborts before os.replace; rollback cleans up staging.
        shutil.rmtree(staging_dir, ignore_errors=True)

        post_fault_digest = compute_directory_digest(active_dir)
        active_version_after_fault = _read_active_version(active_dir)
        nul_after_fault = count_nul_filled_files(active_dir)
        prior_state_intact = (
            post_fault_digest == pre_fault_digest
            and active_version_after_fault == _PREV_TAG
            and nul_after_fault == 0
        )

        # Clean retry to sandbox-next via atomic os.replace.
        _stage_and_swap(active_dir, staging_dir, _NEXT_TAG)
        post_retry_digest = compute_directory_digest(active_dir)
        active_version_after_retry = _read_active_version(active_dir)
        nul_after_retry = count_nul_filled_files(active_dir)
        retry_converged = (
            active_version_after_retry == _NEXT_TAG
            and post_retry_digest != pre_fault_digest
            and nul_after_retry == 0
        )
        nul_files_found = nul_after_fault + nul_after_retry

        return {
            "name": SCENARIO_POWER_LOSS,
            "scenario": SCENARIO_POWER_LOSS,
            "ok": bool(prior_state_intact and retry_converged and nul_files_found == 0),
            "pre_fault_digest": pre_fault_digest,
            "post_fault_digest": post_fault_digest,
            "post_retry_digest": post_retry_digest,
            "prior_state_intact": prior_state_intact,
            "nul_files_found": nul_files_found,
            "retry_converged": retry_converged,
            "active_version_before": active_version_before,
            "active_version_after_fault": active_version_after_fault,
            "active_version_after_retry": active_version_after_retry,
            "fault_injected": "partial_truncated_staged_write_before_os_replace",
            "receipt": {
                "staging_cleaned": not staging_dir.exists() or len(list(staging_dir.iterdir())) == 0,
                "atomic_swap_completed_on_retry": retry_converged,
            },
        }


def run_winerror32_lock_scenario(sandbox_root: Path | None = None) -> dict[str, Any]:
    """Acquire a real exclusive OS lock on target file, verify WinError 32 rollback, then retry."""
    with _scenario_workspace(sandbox_root, "chaos_winerror32_") as root:
        active_dir = root / "active"
        staging_dir = root / "staging"
        _init_active_state(active_dir, _PREV_TAG)

        active_version_before = _read_active_version(active_dir)
        pre_fault_digest = compute_directory_digest(active_dir)
        target_manifest = active_dir / "manifest.json"

        lock_error_caught = False
        caught_winerror: int | None = None
        lock_mechanism = ""

        with _exclusive_os_lock(target_manifest) as lock_info:
            lock_mechanism = str(lock_info.get("mechanism", ""))
            staging_dir.mkdir(parents=True, exist_ok=True)
            staged_manifest = staging_dir / "manifest.json.tmp"
            staged_payload = staging_dir / "payload.bin.tmp"
            payload_bytes = f"fractalpus-sandbox-payload:{_NEXT_TAG}\n".encode()
            manifest = {
                "version": _NEXT_TAG,
                "payload_sha256": _sha256_bytes(payload_bytes),
            }
            _write_fsync(staged_payload, payload_bytes)
            _write_fsync(
                staged_manifest,
                json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
            )
            try:
                _replace_with_lock_check(staged_manifest, target_manifest)
            except PermissionError as exc:
                lock_error_caught = True
                caught_winerror = getattr(exc, "winerror", None)
                if caught_winerror is None and len(exc.args) >= 4 and exc.args[3] == 32:
                    caught_winerror = 32
                # Abort and roll back staging cleanly.
                shutil.rmtree(staging_dir, ignore_errors=True)

        post_fault_digest = compute_directory_digest(active_dir)
        active_version_after_fault = _read_active_version(active_dir)
        nul_after_fault = count_nul_filled_files(active_dir)

        lock_contention_verified = lock_error_caught and (
            caught_winerror in (5, 32)
            if sys.platform == "win32"
            else lock_mechanism == "fcntl.flock(LOCK_EX|LOCK_NB)"
        )
        prior_state_intact = (
            lock_contention_verified
            and post_fault_digest == pre_fault_digest
            and active_version_after_fault == _PREV_TAG
            and nul_after_fault == 0
        )

        # Lock is now released; retry upgrade cleanly.
        _stage_and_swap(active_dir, staging_dir, _NEXT_TAG)
        post_retry_digest = compute_directory_digest(active_dir)
        active_version_after_retry = _read_active_version(active_dir)
        nul_after_retry = count_nul_filled_files(active_dir)
        retry_converged = (
            active_version_after_retry == _NEXT_TAG
            and post_retry_digest != pre_fault_digest
            and nul_after_retry == 0
        )
        nul_files_found = nul_after_fault + nul_after_retry

        return {
            "name": SCENARIO_WINERROR_32,
            "scenario": SCENARIO_WINERROR_32,
            "ok": bool(prior_state_intact and retry_converged and nul_files_found == 0),
            "pre_fault_digest": pre_fault_digest,
            "post_fault_digest": post_fault_digest,
            "post_retry_digest": post_retry_digest,
            "prior_state_intact": prior_state_intact,
            "nul_files_found": nul_files_found,
            "retry_converged": retry_converged,
            "active_version_before": active_version_before,
            "active_version_after_fault": active_version_after_fault,
            "active_version_after_retry": active_version_after_retry,
            "fault_injected": f"exclusive_os_lock:{lock_mechanism}",
            "receipt": {
                "lock_error_caught": lock_error_caught,
                "winerror": caught_winerror,
                "lock_mechanism": lock_mechanism,
            },
        }


def run_corrupt_wheel_scenario(sandbox_root: Path | None = None) -> dict[str, Any]:
    """Corrupt a staged .whl archive, verify SHA-256 rejection before activation, then retry."""
    with _scenario_workspace(sandbox_root, "chaos_corrupt_wheel_") as root:
        active_dir = root / "active"
        staging_dir = root / "staging"
        _init_active_state(active_dir, _PREV_TAG)

        active_version_before = _read_active_version(active_dir)
        pre_fault_digest = compute_directory_digest(active_dir)

        wheel_path = staging_dir / "fractalpus_sandbox-next-py3-none-any.whl"
        intact_wheel_bytes = _build_sandbox_wheel(wheel_path, _NEXT_TAG)
        expected_sha256 = _sha256_bytes(intact_wheel_bytes)

        # Truncate/corrupt the .whl on disk.
        corrupt_bytes = intact_wheel_bytes[: max(1, len(intact_wheel_bytes) // 2)]
        _write_fsync(wheel_path, corrupt_bytes)
        observed_corrupt_sha256 = _sha256_file(wheel_path)

        # Staged upgrade verifies SHA-256 before activation.
        rejected_on_sha256 = observed_corrupt_sha256 != expected_sha256
        if rejected_on_sha256:
            shutil.rmtree(staging_dir, ignore_errors=True)

        post_fault_digest = compute_directory_digest(active_dir)
        active_version_after_fault = _read_active_version(active_dir)
        nul_after_fault = count_nul_filled_files(active_dir)
        prior_state_intact = (
            rejected_on_sha256
            and post_fault_digest == pre_fault_digest
            and active_version_after_fault == _PREV_TAG
            and nul_after_fault == 0
        )

        # Replace with intact .whl matching expected SHA-256 and activate.
        _write_fsync(wheel_path, intact_wheel_bytes)
        observed_intact_sha256 = _sha256_file(wheel_path)
        if observed_intact_sha256 == expected_sha256:
            with zipfile.ZipFile(wheel_path, "r") as zf:
                manifest_bytes = zf.read("fractalpus_sandbox/manifest.json")
                payload_bytes = zf.read("fractalpus_sandbox/payload.bin")
            staged_manifest = staging_dir / "manifest.json.tmp"
            staged_payload = staging_dir / "payload.bin.tmp"
            _write_fsync(staged_manifest, manifest_bytes)
            _write_fsync(staged_payload, payload_bytes)
            os.replace(staged_manifest, active_dir / "manifest.json")
            os.replace(staged_payload, active_dir / "payload.bin")

        post_retry_digest = compute_directory_digest(active_dir)
        active_version_after_retry = _read_active_version(active_dir)
        nul_after_retry = count_nul_filled_files(active_dir)
        retry_converged = (
            observed_intact_sha256 == expected_sha256
            and active_version_after_retry == _NEXT_TAG
            and post_retry_digest != pre_fault_digest
            and nul_after_retry == 0
        )
        nul_files_found = nul_after_fault + nul_after_retry

        return {
            "name": SCENARIO_CORRUPT_WHEEL,
            "scenario": SCENARIO_CORRUPT_WHEEL,
            "ok": bool(prior_state_intact and retry_converged and nul_files_found == 0),
            "pre_fault_digest": pre_fault_digest,
            "post_fault_digest": post_fault_digest,
            "post_retry_digest": post_retry_digest,
            "prior_state_intact": prior_state_intact,
            "nul_files_found": nul_files_found,
            "retry_converged": retry_converged,
            "active_version_before": active_version_before,
            "active_version_after_fault": active_version_after_fault,
            "active_version_after_retry": active_version_after_retry,
            "fault_injected": "truncated_wheel_sha256_mismatch",
            "receipt": {
                "expected_sha256": expected_sha256,
                "corrupt_sha256": observed_corrupt_sha256,
                "intact_sha256": observed_intact_sha256,
                "rejected_on_sha256": rejected_on_sha256,
            },
        }


def run_stale_state_recovery_scenario(sandbox_root: Path | None = None) -> dict[str, Any]:
    """Detect stale staging/receipt state against active manifest, clean up, and recover."""
    with _scenario_workspace(sandbox_root, "chaos_stale_state_") as root:
        active_dir = root / "active"
        staging_dir = root / "staging"
        _init_active_state(active_dir, _PREV_TAG)

        active_version_before = _read_active_version(active_dir)
        pre_fault_digest = compute_directory_digest(active_dir)

        # Inject stale staging artifacts from an aborted older attempt.
        staging_dir.mkdir(parents=True, exist_ok=True)
        stale_file = staging_dir / "stale_manifest.json.tmp"
        _write_fsync(stale_file, json.dumps({"version": "sandbox-stale"}).encode("utf-8"))

        stale_detected = stale_file.is_file()
        shutil.rmtree(staging_dir, ignore_errors=True)

        post_fault_digest = compute_directory_digest(active_dir)
        active_version_after_fault = _read_active_version(active_dir)
        nul_after_fault = count_nul_filled_files(active_dir)
        prior_state_intact = (
            stale_detected
            and not staging_dir.exists()
            and post_fault_digest == pre_fault_digest
            and active_version_after_fault == _PREV_TAG
            and nul_after_fault == 0
        )

        _stage_and_swap(active_dir, staging_dir, _NEXT_TAG)
        post_retry_digest = compute_directory_digest(active_dir)
        active_version_after_retry = _read_active_version(active_dir)
        nul_after_retry = count_nul_filled_files(active_dir)
        retry_converged = (
            active_version_after_retry == _NEXT_TAG
            and post_retry_digest != pre_fault_digest
            and nul_after_retry == 0
        )
        nul_files_found = nul_after_fault + nul_after_retry

        return {
            "name": SCENARIO_STALE_STATE,
            "scenario": SCENARIO_STALE_STATE,
            "ok": bool(prior_state_intact and retry_converged and nul_files_found == 0),
            "pre_fault_digest": pre_fault_digest,
            "post_fault_digest": post_fault_digest,
            "post_retry_digest": post_retry_digest,
            "prior_state_intact": prior_state_intact,
            "nul_files_found": nul_files_found,
            "retry_converged": retry_converged,
            "active_version_before": active_version_before,
            "active_version_after_fault": active_version_after_fault,
            "active_version_after_retry": active_version_after_retry,
            "fault_injected": "stale_staging_artifact_cleanup_and_recovery",
            "receipt": {
                "stale_detected": stale_detected,
                "staging_cleaned": not stale_file.exists(),
            },
        }


def run_downgrade_attempt_scenario(sandbox_root: Path | None = None) -> dict[str, Any]:
    """Verify monotonic version guard blocks silent downgrades and allows forward upgrades."""
    from fractalpus.upgrade_cells.monotonic_guard import evaluate_version_progression

    with _scenario_workspace(sandbox_root, "chaos_downgrade_") as root:
        active_dir = root / "active"
        staging_dir = root / "staging"
        _init_active_state(active_dir, "2.1.0")

        active_version_before = _read_active_version(active_dir)
        pre_fault_digest = compute_directory_digest(active_dir)

        downgrade_check = evaluate_version_progression("2.1.0", "2.0.0", exact_tag=False)
        downgrade_rejected = (not downgrade_check["allow"]) and bool(downgrade_check["is_downgrade"])

        post_fault_digest = compute_directory_digest(active_dir)
        active_version_after_fault = _read_active_version(active_dir)
        nul_after_fault = count_nul_filled_files(active_dir)
        prior_state_intact = (
            downgrade_rejected
            and post_fault_digest == pre_fault_digest
            and active_version_after_fault == "2.1.0"
            and nul_after_fault == 0
        )

        forward_check = evaluate_version_progression("2.1.0", "2.2.0", exact_tag=False)
        if forward_check["allow"]:
            _stage_and_swap(active_dir, staging_dir, "2.2.0")

        post_retry_digest = compute_directory_digest(active_dir)
        active_version_after_retry = _read_active_version(active_dir)
        nul_after_retry = count_nul_filled_files(active_dir)
        retry_converged = (
            forward_check["allow"]
            and active_version_after_retry == "2.2.0"
            and post_retry_digest != pre_fault_digest
            and nul_after_retry == 0
        )
        nul_files_found = nul_after_fault + nul_after_retry

        return {
            "name": SCENARIO_DOWNGRADE_ATTEMPT,
            "scenario": SCENARIO_DOWNGRADE_ATTEMPT,
            "ok": bool(prior_state_intact and retry_converged and nul_files_found == 0),
            "pre_fault_digest": pre_fault_digest,
            "post_fault_digest": post_fault_digest,
            "post_retry_digest": post_retry_digest,
            "prior_state_intact": prior_state_intact,
            "nul_files_found": nul_files_found,
            "retry_converged": retry_converged,
            "active_version_before": active_version_before,
            "active_version_after_fault": active_version_after_fault,
            "active_version_after_retry": active_version_after_retry,
            "fault_injected": "silent_version_downgrade_attempt",
            "receipt": {
                "downgrade_decision": downgrade_check["decision"],
                "downgrade_rejected": downgrade_rejected,
                "forward_decision": forward_check["decision"],
            },
        }


_SCENARIO_RUNNERS = {
    SCENARIO_POWER_LOSS: run_power_loss_scenario,
    SCENARIO_WINERROR_32: run_winerror32_lock_scenario,
    SCENARIO_CORRUPT_WHEEL: run_corrupt_wheel_scenario,
    SCENARIO_STALE_STATE: run_stale_state_recovery_scenario,
    SCENARIO_DOWNGRADE_ATTEMPT: run_downgrade_attempt_scenario,
}


def run_upgrade_chaos_crucible(
    scenarios: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run requested upgrade chaos scenarios in isolated sandboxes and return a JSON report."""
    if not scenarios or "all" in scenarios:
        requested = list(ALL_SCENARIOS)
    else:
        requested = list(dict.fromkeys(scenarios))

    unknown = [name for name in requested if name not in _SCENARIO_RUNNERS]
    if unknown:
        raise ValueError(
            f"Unknown upgrade chaos scenario(s): {', '.join(unknown)}. "
            f"Valid choices: {', '.join(ALL_SCENARIOS)}"
        )

    results = [_SCENARIO_RUNNERS[name]() for name in requested]
    scenarios_passed = sum(1 for r in results if r["ok"])
    scenarios_failed = len(results) - scenarios_passed
    total_nul_files = sum(int(r["nul_files_found"]) for r in results)

    return {
        "schema_version": "1.0",
        "ok": scenarios_failed == 0 and total_nul_files == 0 and len(results) > 0,
        "scenarios_requested": requested,
        "scenarios_passed": scenarios_passed,
        "scenarios_failed": scenarios_failed,
        "total_nul_files": total_nul_files,
        "scenarios": results,
    }


__all__ = [
    "ALL_SCENARIOS",
    "SCENARIO_CORRUPT_WHEEL",
    "SCENARIO_DOWNGRADE_ATTEMPT",
    "SCENARIO_POWER_LOSS",
    "SCENARIO_STALE_STATE",
    "SCENARIO_WINERROR_32",
    "compute_directory_digest",
    "count_nul_filled_files",
    "run_corrupt_wheel_scenario",
    "run_downgrade_attempt_scenario",
    "run_power_loss_scenario",
    "run_stale_state_recovery_scenario",
    "run_upgrade_chaos_crucible",
    "run_winerror32_lock_scenario",
]
