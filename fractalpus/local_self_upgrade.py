"""Canary-shielded ``<3-min`` local self-upgrade from a verified local ``main`` checkout.

Zero hardcoded usernames or machine-local paths. Passes ``CREATE_NO_WINDOW`` on every
Windows subprocess call. Reuses ``fractalpus.plugin_recovery`` for atomic copy-slot
rotation/rollback and ``fractalpus.hook_isolation_canary`` for 5/5 isolated hook checks,
plus an in-module native-enabled deny-parity canary.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from fractalpus.fs_atomic import atomic_replace_with_retry  # noqa: F401
from fractalpus.hook_isolation_canary import (
    audit_hooks_pure_stdlib,  # noqa: F401
    run_hook_isolation_canary,  # noqa: F401
)
from fractalpus.plugin_recovery import (
    RUNTIME_STATE_DIRS,  # noqa: F401
    activate_staged_plugin,
    backup_path,
    evict_shadow_plugin_dirs,
    is_link,
    plugin_state_dir,
    quarantine_and_restore,
    staging_path,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    exe_basename_lower as _exe_basename_lower,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    extract_version_from_proc as _extract_version_from_proc,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    extract_wheel_verification_digests as _extract_wheel_verification_digests_impl,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    format_stripped_path_canary_failures as _format_stripped_path_canary_failures,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    format_stripped_path_failure_note as _format_stripped_path_failure_note,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    is_exact_mcp_serve_cmdline as _is_exact_mcp_serve_cmdline_impl,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    is_malformed_entry_name as _is_malformed_entry_name,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    is_proven_older_version as _is_proven_older_version,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    parse_iso_timestamp_seconds as _parse_iso_timestamp_seconds,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    parse_semver_tuple as _parse_semver_tuple,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    split_cmdline_tokens as _split_cmdline_tokens,  # noqa: F401
)
from fractalpus.subprocess_utils import (
    build_powershell_command,  # noqa: F401
    windows_silent_subprocess_kwargs,  # noqa: F401
)

_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_SCHEMA_VERSION = "1.0"
_WHEEL_INSTALL_META_FILENAME = ".fractalpus_wheel_meta.json"
_RECEIPT_REL_PATH = Path(".ops") / "rsi" / "host_upgrade_receipts.jsonl"
_WHEEL_CACHE_REL_PATH = Path(".ops") / "cache" / "wheels"
_BUS_INBOX_REL_PATH = Path(".ops") / "bus_inbox"
DEFAULT_UPGRADE_BUDGET_SECONDS: float = 180.0
_INSTALL_MARKER_FILE = ".fractalpus-managed"
_DEFAULT_SHARED_DB_NAME = "fractalpus-native.db"

_PLUGIN_COPY_WHITELIST_DIRS: frozenset[str] = frozenset(
    {
        "fractalpus",
        "hooks",
        "scripts",
        "pcp",
        "skills",
        "mcp_server",
        "assets",
        "rules",
        "schemas",
        "templates",
        "examples",
        ".claude-plugin",
        ".codex-plugin",
    }
)
_PLUGIN_COPY_WHITELIST_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "plugin.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "hooks.json",
        "mcp_config.json",
        "README.md",
        "LICENSE",
        "CHANGELOG.md",
        "AGENTS.md",
        "llms.txt",
    }
)
_PLUGIN_COPY_CORE_DOCS: tuple[str, ...] = (
    "docs/AGENT-SETUP.md",
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/GHOST-HANDS.md",
)
_PLUGIN_COPY_EXCLUDES: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".github",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "dist",
        "build",
        "target",
        "tests",
        "benchmarks",
    }
)
PLUGIN_COPY_EXCLUDED_DIRS: frozenset[str] = _PLUGIN_COPY_EXCLUDES | frozenset(
    {
        "worktrees",
        ".worktrees",
        "crates",
        "fractalpus-native",
        ".fractalpus-plugin-state",
    }
)
_PLUGIN_COPY_EXCLUDE_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo", ".pyd"})


_VERSION_IN_PYPROJECT_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMVER_PARSE_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_BARE_LEADING_PYTHON_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE)
_FRACTALPUS_EXE_RE = re.compile(r"^fractalpus(?:\.(?:exe|cmd|bat))?$", re.IGNORECASE)
_PYTHON_VALUE_FLAGS: frozenset[str] = frozenset({"-X", "-W", "-Q"})
_PYTHON_BOOL_FLAGS_RE = re.compile(r"^-[bBdEhiIOqRsSuvVx]+$")
_NATIVE_FALLBACK_STDERR_TOKENS: tuple[str, ...] = (
    "native hook rejected",
    "native hook execution failed",
    "native hook non-zero exit",
    "native hook invalid json",
    "native hook invalid response",
    "native hook path error",
    "native hook hash error",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_GLOBAL_UPGRADE_LOCK_ENV = "FRACTALPUS_GLOBAL_UPGRADE_LOCK_PATH"
_GLOBAL_UPGRADE_LOCK_FILENAME = ".upgrade_in_progress.lock"
_GLOBAL_UPGRADE_LOCK_REENTRANT_GUARD = threading.RLock()
_GLOBAL_UPGRADE_LOCK_STATE: dict[str, dict[str, Any]] = {}


class UserGlobalUpgradeLockError(RuntimeError):
    """Raised when the user-global upgrade lock cannot be acquired."""


class UpgradeStageTimeoutError(TimeoutError):
    """Raised when an upgrade stage exceeds its bounded wall-clock timeout."""

    def __init__(self, stage: str, timeout_s: float) -> None:
        self.stage = stage
        self.timeout_s = float(timeout_s)
        super().__init__(f"Upgrade stage '{stage}' timed out after {self.timeout_s:.3f}s")


DEFAULT_STAGE_TIMEOUTS_S: dict[str, float] = {
    "stage": 120.0,
    "canary": 120.0,
    "swap": 60.0,
    "wheel_install": 180.0,
    "native_sync": 180.0,
}


def _emit_progress(progress_cb: Callable[[str], None] | None, message: str) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(message)
    except Exception:  # noqa: BLE001, S110
        pass


def _run_stage_with_timeout(
    stage_name: str,
    fn: Callable[[], Any],
    *,
    timeout_s: float,
    stage_timings_ms: dict[str, float] | None = None,
    timing_key: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> Any:
    """Execute ``fn`` on a daemon thread with a bounded wall-clock timeout."""
    started = time.perf_counter()
    _emit_progress(progress_cb, f"[local-upgrade] stage={stage_name} start")
    outcome: dict[str, Any] = {}
    error_box: list[BaseException] = []

    def _runner() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    eff_timeout = float(timeout_s)
    if eff_timeout <= 0.0:
        try:
            value = fn()
        except BaseException:
            elapsed_ms = max(0.0, round((time.perf_counter() - started) * 1000.0, 2))
            if stage_timings_ms is not None and timing_key:
                stage_timings_ms[timing_key] = elapsed_ms
            _emit_progress(
                progress_cb,
                f"[local-upgrade] stage={stage_name} failed elapsed_ms={elapsed_ms:.1f}",
            )
            raise
        elapsed_ms = max(0.0, round((time.perf_counter() - started) * 1000.0, 2))
        if stage_timings_ms is not None and timing_key:
            stage_timings_ms[timing_key] = elapsed_ms
        _emit_progress(
            progress_cb,
            f"[local-upgrade] stage={stage_name} ok elapsed_ms={elapsed_ms:.1f}",
        )
        return value

    worker = threading.Thread(
        target=_runner,
        name=f"fractalpus-upgrade-{stage_name}",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=eff_timeout)
    elapsed_ms = max(0.0, round((time.perf_counter() - started) * 1000.0, 2))
    if stage_timings_ms is not None and timing_key:
        stage_timings_ms[timing_key] = elapsed_ms
    if worker.is_alive():
        _emit_progress(
            progress_cb,
            f"[local-upgrade] stage={stage_name} TIMEOUT after {eff_timeout:.3f}s elapsed_ms={elapsed_ms:.1f}",
        )
        raise UpgradeStageTimeoutError(stage_name, eff_timeout)
    if error_box:
        _emit_progress(
            progress_cb,
            f"[local-upgrade] stage={stage_name} failed elapsed_ms={elapsed_ms:.1f}",
        )
        raise error_box[0]
    _emit_progress(
        progress_cb,
        f"[local-upgrade] stage={stage_name} ok elapsed_ms={elapsed_ms:.1f}",
    )
    return outcome.get("value")


_NUL_CANARY_TEXT_SUFFIXES: frozenset[str] = frozenset({".py", ".json", ".toml", ".md", ".blood"})


_WHEEL_CANONICAL_VERIFY_MEMBERS: tuple[str, ...] = (
    "fractalpus/__init__.py",
    "fractalpus/local_self_upgrade.py",
    "fractalpus/upgrade_cells/local_main_sync.py",
    "fractalpus/commands/upgrade_cmd.py",
)

_POST_INSTALL_VERIFY_SNIPPET = (
    "import hashlib, importlib.metadata, importlib.util, json, os, site, sys, sysconfig\n"
    "check_files = json.loads(sys.argv[1]) if len(sys.argv) > 1 else []\n"
    "import fractalpus\n"
    "ver = str(getattr(fractalpus, '__version__', '') or '').strip()\n"
    "if not ver:\n"
    "    try:\n"
    "        ver = str(importlib.metadata.version('fractalpus') or '').strip()\n"
    "    except Exception:\n"
    "        ver = ''\n"
    "origin = getattr(fractalpus, '__file__', None)\n"
    "if not origin:\n"
    "    spec = importlib.util.find_spec('fractalpus')\n"
    "    origin = getattr(spec, 'origin', None) if spec is not None else None\n"
    "pkg_loc = os.path.realpath(str(origin)) if origin else ''\n"
    "pkg_dir = os.path.dirname(pkg_loc) if pkg_loc else ''\n"
    "roots = []\n"
    "try:\n"
    "    roots.extend(site.getsitepackages())\n"
    "except Exception:\n"
    "    pass\n"
    "try:\n"
    "    user_site = site.getusersitepackages()\n"
    "    if user_site:\n"
    "        roots.append(user_site)\n"
    "except Exception:\n"
    "    pass\n"
    "for key in ('purelib', 'platlib'):\n"
    "    try:\n"
    "        p = sysconfig.get_path(key)\n"
    "        if p:\n"
    "            roots.append(p)\n"
    "    except Exception:\n"
    "        pass\n"
    "norm_loc = os.path.normcase(pkg_loc)\n"
    "is_site = ('site-packages' in norm_loc or 'dist-packages' in norm_loc)\n"
    "if not is_site and pkg_loc:\n"
    "    for r in roots:\n"
    "        nr = os.path.normcase(os.path.realpath(r))\n"
    "        if nr and (norm_loc == nr or norm_loc.startswith(nr + os.sep)):\n"
    "            is_site = True\n"
    "            break\n"
    "digests = {}\n"
    "for rel in check_files:\n"
    "    fpath = os.path.join(pkg_dir, *rel.split('/')) if pkg_dir else ''\n"
    "    if fpath and os.path.isfile(fpath):\n"
    "        h = hashlib.sha256()\n"
    "        with open(fpath, 'rb') as fh:\n"
    "            for chunk in iter(lambda: fh.read(65536), b''):\n"
    "                h.update(chunk)\n"
    "        digests[rel] = h.hexdigest().lower()\n"
    "    else:\n"
    "        digests[rel] = None\n"
    "print(json.dumps({'version': ver, 'package_location': pkg_loc, 'package_dir': pkg_dir, 'is_site_packages': is_site, 'digests': digests}))\n"
)


# Cross-OS hook Python shim helpers moved to fractalpus/upgrade_cells/cross_os_shim_cell.py.


# Single-flight mutex and reentrant plugin lock moved to fractalpus/upgrade_cells/cross_os_shim_cell.py.


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {
        "retired",
        "archived",
        "completed",
        "done",
        "closed",
        "failed",
        "rotated",
        "superseded",
        "cancelled",
        "canceled",
        "stopped",
        "dead",
        "stale",
        "expired",
        "handed_off",
    }
)
_INACTIVE_SHIFT_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "retired_utc",
    "archived_utc",
    "completed_utc",
    "closed_utc",
    "ended_utc",
    "superseded_by",
)
_LIVE_SHIFT_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "heartbeat_utc",
    "last_heartbeat_utc",
    "updated_utc",
    "launch_utc",
    "created_utc",
)
DEFAULT_SHIFT_LOCK_STALE_SECONDS: float = 6 * 3600.0


def run_local_self_upgrade(
    repo_root: Path | str,
    *,
    plugins_dir: Path | str | None = None,
    skip_native: bool = False,
    rebuild_native: bool = False,
    dry_run: bool = False,
    require_main: bool = True,
    extra_interpreters: Sequence[str | Path] | None = None,
    probe_where: bool = True,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
    blood_bin: str | Path | None = None,
    stage_dirs: Sequence[Path | str] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    skip_wheel: bool = False,
    receipt_path: Path | str | None = None,
    stage_mutator: Callable[[Path], None] | None = None,
    post_swap_verifier: Callable[[Path], bool] | None = None,
    shifts_dirs: Sequence[Path | str] | None = None,
    exclude_cids: Sequence[str] = (),
    force: bool = False,
    defer_if_active: bool = False,
    stage_timeouts: dict[str, float] | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute the full canary-shielded local self-upgrade transaction."""
    t0 = time.perf_counter()
    eff_stage_timeouts: dict[str, float] = dict(DEFAULT_STAGE_TIMEOUTS_S)
    if stage_timeouts:
        for k, v in stage_timeouts.items():
            if k in eff_stage_timeouts and v is not None:
                eff_stage_timeouts[k] = float(v)

    def _ms_since(start: float) -> float:
        return max(0.0, round((time.perf_counter() - start) * 1000.0, 2))

    stage_timings_ms: dict[str, float] = {
        "verify_main_ms": 0.0,
        "python_discovery_ms": 0.0,
        "stage_and_canary_ms": 0.0,
        "wheel_install_ms": 0.0,
        "native_sync_ms": 0.0,
        "mcp_recycle_ms": 0.0,
        "total_ms": 0.0,
    }
    root = Path(repo_root).expanduser().resolve()
    target_plugins_dir = Path(plugins_dir).expanduser().resolve() if plugins_dir is not None else _default_plugins_dir()
    live_plugin = target_plugins_dir / "fractalpus"
    final_receipt_path = Path(receipt_path).expanduser().resolve() if receipt_path is not None else (root / _RECEIPT_REL_PATH)

    verify_start = time.perf_counter()
    meta = verify_local_main(root, require_main=require_main and is_fractalpus_source_checkout(root))
    stage_timings_ms["verify_main_ms"] = _ms_since(verify_start)
    merge_sha = meta["merge_commit_sha"]
    short_sha = meta["short_sha"]
    version = meta["version"]
    is_source_checkout = bool(meta.get("is_source_checkout", True))

    if not is_source_checkout:
        lockfile_sync: dict[str, Any] = {"ok": True, "updated": False, "reason": "dry_run"}
        if not dry_run:
            try:
                from fractalpus.upgrade_cells.local_main_sync import sync_ops_lockfile

                lockfile_sync = sync_ops_lockfile(
                    root,
                    installed_version=version,
                    commit_sha="",
                )
            except Exception as sync_exc:  # noqa: BLE001
                lockfile_sync = {"ok": False, "updated": False, "error": f"{type(sync_exc).__name__}: {sync_exc}"}
        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "skipped": True,
            "reason": "downstream_consumer_repo",
            "skipped_reason": "downstream_consumer_repo",
            "is_source_checkout": False,
            "merge_commit_sha": merge_sha,
            "version": version,
            "dirty_checkout": False,
            "consumer_dirty": bool(meta.get("consumer_dirty", False)),
            "live_swap_utc": _utc_now_iso(),
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "interpreters_verified": [],
            "interpreters_skipped": [],
            "native_rebuilt": False,
            "native_sha256": None,
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "rolled_back": False,
            "mcp_recycled_pids": [],
            "lockfile_sync": lockfile_sync,
            "error": None,
        }

    if defer_if_active and not force:
        shift_state = check_active_shifts_for_upgrade(
            root,
            shifts_dirs=shifts_dirs,
            exclude_cids=exclude_cids,
        )
        active_count = int(shift_state.get("active_shifts") or 0)
        if active_count > 0:
            active_ids = list(shift_state.get("active_shift_ids") or ())
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "deferred": True,
                "status": "deferred_active_shifts",
                "reason": "active_shifts_running",
                "skipped_reason": "active_shifts_running",
                "active_shifts": active_count,
                "active_shift_ids": active_ids,
                "merge_commit_sha": merge_sha,
                "version": version,
                "dirty_checkout": bool(meta.get("dirty")),
                "live_swap_utc": _utc_now_iso(),
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "interpreters_verified": [],
                "interpreters_skipped": [],
                "native_rebuilt": False,
                "native_sha256": None,
                "canary_5of5_ok": False,
                "native_deny_parity_ok": False,
                "rolled_back": False,
                "mcp_recycled_pids": [],
                "error": None,
            }

    py_disc_start = time.perf_counter()
    python_discovery_skipped: str | None = None
    if skip_wheel:
        python_discovery_skipped = "skip_wheel"
        raw_candidates: list[str] = [os.path.realpath(sys.executable)]
        if extra_interpreters:
            for item in extra_interpreters:
                text = str(item).strip()
                if text:
                    raw_candidates.append(os.path.realpath(text))
        seen_py: set[str] = set()
        interpreters: list[str] = []
        for cand in raw_candidates:
            key = os.path.normcase(cand)
            if key not in seen_py:
                seen_py.add(key)
                interpreters.append(cand)
    else:
        interpreters = discover_local_python_interpreters(
            repo_root=root,
            extra_interpreters=extra_interpreters,
            probe_where=probe_where,
        )
    stage_timings_ms["python_discovery_ms"] = _ms_since(py_disc_start)
    if not interpreters:
        raise RuntimeError("No runnable Python >= 3.10 interpreters discovered.")

    receipt: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "ok": False,
        "merge_commit_sha": merge_sha,
        "version": version,
        "dirty_checkout": bool(meta.get("dirty")),
        "live_swap_utc": _utc_now_iso(),
        "elapsed_s": 0.0,
        "stage_timings_ms": stage_timings_ms,
        "interpreters_verified": [],
        "interpreters_skipped": [],
        "native_rebuilt": False,
        "native_sha256": None,
        "canary_5of5_ok": False,
        "native_deny_parity_ok": False,
        "rolled_back": False,
        "mcp_recycled_pids": [],
        "error": None,
    }
    if python_discovery_skipped is not None:
        receipt["python_discovery_skipped"] = python_discovery_skipped

    if dry_run:
        receipt.update(
            {
                "ok": True,
                "dry_run": True,
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "interpreters_verified": [{"interpreter": p, "ok": True, "dry_run": True} for p in interpreters],
                "plugins_dir": str(target_plugins_dir),
                "live_plugin": str(live_plugin),
            }
        )
        return receipt

    # Auto-reap any stale dead-PID self-upgrade lock before entering single-flight mutex.
    try:
        sf_lock_path = plugin_state_dir(target_plugins_dir) / "fractalpus.self_upgrade.lock"
        reap_stale_upgrade_lock(sf_lock_path)
    except OSError:
        pass

    with user_global_upgrade_lock(), _self_upgrade_single_flight_lock(
        live_plugin,
        metadata={"version": version, "merge_commit_sha": merge_sha},
    ) as (sf_acquired, sf_holder):
        if not sf_acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced_in_flight",
                "coalesced": True,
                "holder_pid": sf_holder.get("pid") if isinstance(sf_holder, dict) else None,
                "holder": dict(sf_holder) if isinstance(sf_holder, dict) else None,
                "version": version,
                "merge_commit_sha": merge_sha,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        wheel_info: dict[str, Any] | None = None
        native_info: dict[str, Any] | None = None
        active_native_bin = native_bin
        active_native_sha = native_sha256
        staged = staging_path(live_plugin, f"{short_sha}.{os.urandom(4).hex()}")
        staged_created = False
        swapped_copy_slot = False
        had_live_before = False
        mcp_recycled = False
        backup_slot = backup_path(live_plugin)

        def _run_mcp_recycle_once() -> None:
            nonlocal mcp_recycled
            if mcp_recycled:
                return
            mcp_start = time.perf_counter()
            recycle_info = recycle_stale_mcp_processes(
                version,
                process_lister=process_lister,
                process_killer=process_killer,
            )
            stage_timings_ms["mcp_recycle_ms"] = _ms_since(mcp_start)
            mcp_recycled = True
            receipt["mcp_recycled_pids"] = list(recycle_info["recycled_pids"])
            if recycle_info["errors"]:
                receipt["mcp_recycle_errors"] = list(recycle_info["errors"])
            if os.name == "nt" and recycle_info["recycled_pids"] and process_killer is None:
                time.sleep(0.25)

        def _rollback_swapped_plugin() -> None:
            if not swapped_copy_slot or is_link(live_plugin):
                return
            try:
                if not had_live_before:
                    if live_plugin.exists():
                        shutil.rmtree(live_plugin)
                    if not live_plugin.exists():
                        receipt["rolled_back"] = True
                    else:
                        receipt["rollback_error"] = f"fresh install removal incomplete: {live_plugin}"
                elif backup_slot.exists() and not is_link(backup_slot):
                    try:
                        quarantine_and_restore(live_plugin, backup_slot)
                    except OSError as q_exc:
                        if not (_is_dir_lock_error(q_exc) and live_plugin.is_dir() and not is_link(live_plugin)):
                            raise
                        _sync_tree_in_place(backup_slot, live_plugin)
                    receipt["rolled_back"] = True
            except OSError as rb_exc:
                receipt["rollback_error"] = f"{type(rb_exc).__name__}: {rb_exc}"

        try:
            # 1. Acquire plugin_lock FIRST, evict any shadow plugin dirs out of plugins_dir,
            # stage & run preflight canaries, recycle stale MCP PIDs before swap,
            # and activate plugin atomically (with Windows WinError 32 in-place fallback) before mutating wheels or native binaries.
            target_plugins_dir.mkdir(parents=True, exist_ok=True)
            evicted_shadows = evict_shadow_plugin_dirs(target_plugins_dir)
            if evicted_shadows:
                receipt["evicted_shadow_plugins"] = evicted_shadows
            with _reentrant_plugin_lock(live_plugin):
                recovered_staging = recover_interrupted_staging_generations(live_plugin)
                if recovered_staging:
                    receipt["recovered_interrupted_staging"] = recovered_staging
                if is_link(live_plugin):
                    # Do not destructively rename a linked dev slot; verify live target directly.
                    verify_info = _run_stage_with_timeout(
                        "canary",
                        lambda: _verify_plugin_slot(
                            live_plugin,
                            interpreters,
                            native_bin=active_native_bin,
                            native_sha256=active_native_sha,
                            nul_scan_timeout_s=eff_stage_timeouts["canary"],
                        ),
                        timeout_s=eff_stage_timeouts["canary"],
                        stage_timings_ms=stage_timings_ms,
                        timing_key="stage_and_canary_ms",
                        progress_cb=progress_cb,
                    )
                    receipt["canary_5of5_ok"] = bool(verify_info["canary_5of5_ok"])
                    receipt["native_deny_parity_ok"] = bool(verify_info["native_deny_parity_ok"])
                    receipt["stripped_path_canary_ok"] = bool(verify_info.get("stripped_path_canary_ok", True))
                    receipt["stripped_path_failure_kind"] = str(
                        verify_info.get("stripped_path_failure_kind")
                        or ("ok" if receipt["stripped_path_canary_ok"] else "genuine_breakage")
                    )
                    receipt["slot_mode"] = "linked"
                    if not verify_info["ok"]:
                        stripped_failures = _format_stripped_path_canary_failures(verify_info)
                        stripped_suffix = (
                            f", stripped_path_failures={stripped_failures}" if stripped_failures else ""
                        )
                        stripped_note = _format_stripped_path_failure_note(verify_info)
                        raise RuntimeError(
                            f"Linked plugin canary failed: violations={verify_info['violations']}, "
                            f"canary_5of5_ok={verify_info['canary_5of5_ok']}, "
                            f"native_deny_parity_ok={verify_info['native_deny_parity_ok']}, "
                            f"stripped_path_canary_ok={verify_info.get('stripped_path_canary_ok', True)}"
                            f"{stripped_note}"
                            f"{stripped_suffix}"
                        )
                else:
                    had_live_before = live_plugin.exists()
                    staged.mkdir(parents=True, exist_ok=False)
                    staged_created = True

                    def _do_stage() -> None:
                        _copy_plugin_tree(
                            root,
                            staged,
                            commit_sha=merge_sha,
                            version=version,
                            python_exe=interpreters[0],
                            create_dir=False,
                        )
                        if stage_mutator is not None:
                            stage_mutator(staged)

                    _run_stage_with_timeout(
                        "stage",
                        _do_stage,
                        timeout_s=eff_stage_timeouts["stage"],
                        progress_cb=progress_cb,
                    )

                    preflight = _run_stage_with_timeout(
                        "canary",
                        lambda: _verify_plugin_slot(
                            staged,
                            interpreters,
                            native_bin=active_native_bin,
                            native_sha256=active_native_sha,
                            nul_scan_timeout_s=eff_stage_timeouts["canary"],
                        ),
                        timeout_s=eff_stage_timeouts["canary"],
                        stage_timings_ms=stage_timings_ms,
                        timing_key="stage_and_canary_ms",
                        progress_cb=progress_cb,
                    )
                    receipt["canary_5of5_ok"] = bool(preflight["canary_5of5_ok"])
                    receipt["native_deny_parity_ok"] = bool(preflight["native_deny_parity_ok"])
                    receipt["stripped_path_canary_ok"] = bool(preflight.get("stripped_path_canary_ok", True))
                    receipt["stripped_path_failure_kind"] = str(
                        preflight.get("stripped_path_failure_kind")
                        or ("ok" if receipt["stripped_path_canary_ok"] else "genuine_breakage")
                    )
                    receipt["slot_mode"] = "copy"

                    if not preflight["ok"]:
                        receipt["rolled_back"] = True
                        stripped_failures = _format_stripped_path_canary_failures(preflight)
                        stripped_suffix = (
                            f", stripped_path_failures={stripped_failures}" if stripped_failures else ""
                        )
                        stripped_note = _format_stripped_path_failure_note(preflight)
                        raise RuntimeError(
                            f"Staged plugin canary failed: violations={preflight['violations']}, "
                            f"canary_5of5_ok={preflight['canary_5of5_ok']}, "
                            f"native_deny_parity_ok={preflight['native_deny_parity_ok']}, "
                            f"stripped_path_canary_ok={preflight.get('stripped_path_canary_ok', True)}"
                            f"{stripped_note}"
                            f"{stripped_suffix}"
                        )

                    # Remove any canary-generated runtime state (e.g. staged/.ops/intel_cache/intel_cache.sqlite)
                    # so it is never carried into the live plugin swap or collides with locked live SQLite files.
                    _rmtree_safe(staged / ".ops")

                    # Recycle stale fractalpus mcp serve PIDs BEFORE renaming live_plugin so open cwd handles release.
                    _run_mcp_recycle_once()

                    def _verify_for_swap(candidate_path: Path) -> bool:
                        res = _verify_plugin_slot(
                            candidate_path,
                            interpreters,
                            native_bin=active_native_bin,
                            native_sha256=active_native_sha,
                            nul_scan_timeout_s=eff_stage_timeouts["swap"],
                        )
                        if not res["ok"]:
                            return False
                        # Only invoke post_swap_verifier after `staged` has been activated onto `live`.
                        if (
                            post_swap_verifier is not None
                            and not staged.exists()
                            and candidate_path.resolve() == live_plugin.resolve()
                        ):
                            return bool(post_swap_verifier(candidate_path))
                        return True

                    def _call_activate() -> str | None:
                        import inspect

                        try:
                            params = inspect.signature(activate_staged_plugin).parameters
                        except (TypeError, ValueError):
                            params = {}
                        if "verify_live_before_swap" in params:
                            return activate_staged_plugin(
                                staged,
                                live_plugin,
                                _verify_for_swap,
                                verify_live_before_swap=False,
                            )
                        return activate_staged_plugin(staged, live_plugin, _verify_for_swap)

                    try:
                        swap_strategy = _run_stage_with_timeout(
                            "swap",
                            _call_activate,
                            timeout_s=eff_stage_timeouts["swap"],
                            progress_cb=progress_cb,
                        )
                        receipt["swap_strategy"] = swap_strategy or "atomic_rename"
                        if swap_strategy in ("robocopy_mirror", "incremental_sync"):
                            receipt["swap_in_place_fallback"] = True
                    except OSError as swap_exc:
                        if (
                            _is_dir_lock_error(swap_exc)
                            and live_plugin.is_dir()
                            and staged.is_dir()
                            and not is_link(live_plugin)
                        ):
                            try:
                                gen_info = _stage_immutable_generation(
                                    staged,
                                    live_plugin,
                                    version=version,
                                    short_sha=short_sha,
                                )
                                receipt["swap_strategy"] = "deferred_immutable_generation"
                                receipt["deferred_due_to_lock"] = True
                                receipt["staged_generation_id"] = gen_info["generation_id"]
                                receipt["staged_generation_path"] = gen_info["generation_path"]
                                receipt["generation_pointer_path"] = gen_info["pointer_path"]
                                receipt["reload_required"] = True
                                staged_created = False
                            except BaseException:
                                receipt["rolled_back"] = True
                                raise
                        else:
                            receipt["rolled_back"] = True
                            raise
                    except BaseException:
                        receipt["rolled_back"] = True
                        raise

                    swapped_copy_slot = True
                    receipt["prev_known_good"] = str(backup_slot) if backup_slot.exists() else None

                # 2. Reuse SHA-matched wheel or build once & install across all discovered interpreters in parallel.
                if not skip_wheel:
                    try:
                        def _do_wheel_install() -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
                            cached_wheel = _read_cached_wheel_info(
                                root,
                                merge_commit_sha=merge_sha,
                                version=version,
                                dirty=bool(meta.get("dirty")),
                            )
                            if cached_wheel is not None:
                                w_info = cached_wheel
                                w_inst = install_wheel_across_interpreters(
                                    w_info["wheel_path"],
                                    interpreters,
                                    expected_version=version,
                                    expected_commit_sha=merge_sha,
                                )
                                return (w_info, w_inst, True)
                            with tempfile.TemporaryDirectory(prefix="fractalpus-local-whl-") as wheel_dir:
                                w_info = build_wheel_once(root, wheel_dir, python_exe=interpreters[0])
                                if not meta.get("dirty"):
                                    _cache_built_wheel(root, w_info)
                                w_inst = install_wheel_across_interpreters(
                                    w_info["wheel_path"],
                                    interpreters,
                                    expected_version=version,
                                    expected_commit_sha=merge_sha,
                                )
                                return (w_info, w_inst, False)

                        wheel_info, install_results, wheel_reused = _run_stage_with_timeout(
                            "wheel_install",
                            _do_wheel_install,
                            timeout_s=eff_stage_timeouts["wheel_install"],
                            stage_timings_ms=stage_timings_ms,
                            timing_key="wheel_install_ms",
                            progress_cb=progress_cb,
                        )
                        receipt["wheel_reused"] = wheel_reused
                        required_canonical: set[str] = {
                            os.path.normcase(os.path.realpath(sys.executable))
                        }
                        for req_item in (*(extra_interpreters or ()), *_read_configured_interpreters(root)):
                            req_text = str(req_item).strip()
                            if req_text:
                                required_canonical.add(os.path.normcase(os.path.realpath(req_text)))

                        verified_rows: list[dict[str, Any]] = []
                        skipped_rows: list[dict[str, Any]] = []
                        failed_installs: list[dict[str, Any]] = []
                        succeeded_canons: set[str] = set()
                        interp_canons: set[str] = {
                            os.path.normcase(os.path.realpath(p)) for p in interpreters
                        }
                        sys_canon = os.path.normcase(os.path.realpath(sys.executable))

                        for row in install_results:
                            interp_raw = str(row.get("interpreter") or "")
                            interp_canon = os.path.normcase(os.path.realpath(interp_raw)) if interp_raw else ""
                            if row.get("ok"):
                                verified_rows.append(row)
                                if interp_canon:
                                    succeeded_canons.add(interp_canon)
                            elif (
                                (
                                    bool(row.get("pep668_externally_managed"))
                                    or _is_pep668_pip_error(row.get("error"))
                                )
                                and interp_canon not in required_canonical
                            ):
                                skipped_rows.append(
                                    {
                                        "interpreter": interp_raw,
                                        "reason": "externally_managed_pep668",
                                        "error": row.get("error"),
                                    }
                                )
                            else:
                                verified_rows.append(row)
                                failed_installs.append(row)

                        receipt["interpreters_verified"] = verified_rows
                        receipt["interpreters_skipped"] = skipped_rows

                        if failed_installs:
                            raise RuntimeError(
                                f"Wheel install/verify failed on {len(failed_installs)} interpreter(s): "
                                f"{failed_installs[0].get('interpreter')}: {failed_installs[0].get('error')}"
                            )
                        if not succeeded_canons:
                            raise RuntimeError(
                                "Wheel install/verify succeeded on 0 interpreters (all skipped or failed)."
                            )
                        if sys_canon in interp_canons and sys_canon not in succeeded_canons:
                            raise RuntimeError(
                                f"Wheel install/verify did not succeed on active interpreter: {sys.executable}"
                            )
                    except Exception:
                        _rollback_swapped_plugin()
                        raise
                else:
                    receipt["interpreters_verified"] = [
                        {"interpreter": p, "ok": True, "skipped_wheel": True} for p in interpreters
                    ]

                # 3. Optional native Blood rebuild + atomic staging (after plugin & wheel verified).
                if not skip_native:
                    try:
                        def _do_native_sync() -> dict[str, Any]:
                            n_info = build_and_stage_native_blood(
                                root,
                                stage_dirs=stage_dirs,
                                blood_bin=blood_bin,
                                force_rebuild=rebuild_native,
                            )
                            if not n_info.get("ok"):
                                raise RuntimeError(str(n_info.get("error") or "native Blood build failed"))
                            return n_info

                        native_info = _run_stage_with_timeout(
                            "native_sync",
                            _do_native_sync,
                            timeout_s=eff_stage_timeouts["native_sync"],
                            stage_timings_ms=stage_timings_ms,
                            timing_key="native_sync_ms",
                            progress_cb=progress_cb,
                        )
                        receipt["native_rebuilt"] = bool(native_info.get("rebuilt"))
                        receipt["native_sha256"] = native_info.get("sha256")
                        if active_native_bin is None and native_info.get("binary_path"):
                            active_native_bin = native_info["binary_path"]
                            active_native_sha = native_info.get("sha256")
                            post_native = run_native_deny_parity_canary(
                                live_plugin,
                                python_exe=interpreters[0],
                                native_bin=active_native_bin,
                                native_sha256=active_native_sha,
                            )
                            receipt["native_deny_parity_ok"] = bool(post_native.get("ok"))
                            if not post_native.get("ok"):
                                raise RuntimeError(
                                    f"Post-native deny-parity canary failed: {post_native}"
                                )
                    except Exception:
                        _rollback_swapped_plugin()
                        raise

                if active_native_bin is not None:
                    receipt["native_path_sync"] = ensure_native_binary_on_path(active_native_bin)

                # 4. Recycle stale/lagging fractalpus mcp serve processes if not already recycled pre-swap (e.g. linked slot).
                _run_mcp_recycle_once()
                receipt["live_swap_utc"] = _utc_now_iso()
                if wheel_info is not None:
                    receipt["wheel_name"] = wheel_info["wheel_name"]
                    receipt["wheel_sha256"] = wheel_info["wheel_sha256"]
                elapsed_now = round(time.perf_counter() - t0, 3)
                receipt["elapsed_s"] = elapsed_now
                receipt["budget_seconds"] = DEFAULT_UPGRADE_BUDGET_SECONDS
                receipt["within_budget_180s"] = elapsed_now < DEFAULT_UPGRADE_BUDGET_SECONDS

                # 5. Fenced UNDER _reentrant_plugin_lock: update activation receipt, lockfile sync,
                #    monotonic CAS upgrade epoch (upgrader role only), and emit replan event.
                prev_sha = _read_last_receipt_sha(root)
                try:
                    from fractalpus.upgrade_cells.activation_receipt import (
                        build_activation_receipt,
                        write_activation_receipts,
                    )

                    py_map: dict[str, dict[str, Any]] = {}
                    for row in receipt.get("interpreters_verified") or []:
                        if isinstance(row, dict) and row.get("interpreter"):
                            py_map[str(row["interpreter"])] = {
                                "interpreter": str(row["interpreter"]),
                                "ok": bool(row.get("ok")),
                                "version": str(row.get("version") or version),
                                "is_site_packages": bool(row.get("is_site_packages", not row.get("skipped_wheel"))),
                                "error": str(row.get("error") or ""),
                            }
                    act_receipt = build_activation_receipt(
                        activated_version=version,
                        activated_commit_sha=merge_sha,
                        python_site_packages=py_map,
                        plugin_json_version=version,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        recycled_mcp_pids=list(receipt.get("mcp_recycled_pids") or []),
                        activated_utc=str(receipt["live_swap_utc"]),
                        source="local_main",
                    )
                    receipt["activation_receipt_written"] = write_activation_receipts(
                        act_receipt,
                        repo_root=root,
                        plugins_dir=target_plugins_dir if receipt.get("slot_mode") == "copy" else None,
                    )
                    from fractalpus.upgrade_cells.local_main_sync import (
                        sync_ops_lockfile,
                    )

                    receipt["lockfile_sync"] = sync_ops_lockfile(
                        root,
                        installed_version=version,
                        commit_sha=merge_sha,
                    )
                except Exception as act_exc:  # noqa: BLE001
                    receipt["activation_receipt_error"] = f"{type(act_exc).__name__}: {act_exc}"

                observed_epoch: int | None = None
                skipped_unchanged = False
                try:
                    from fractalpus.mcp_server.live_state import (
                        read_upgrade_epoch,
                        stamp_mcp_server_live_epoch,
                        stamp_upgrade_epoch,
                    )

                    current_epoch_data = read_upgrade_epoch(root)
                    expected_epoch = 0
                    if isinstance(current_epoch_data, dict):
                        raw_ep = current_epoch_data.get("upgrade_epoch")
                        if isinstance(raw_ep, int) and not isinstance(raw_ep, bool) and raw_ep >= 0:
                            expected_epoch = raw_ep

                    epoch_info = stamp_upgrade_epoch(
                        root,
                        version=version,
                        commit_sha=merge_sha,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        wheel_sha256=str(receipt.get("wheel_sha256") or ""),
                        expected_epoch=expected_epoch,
                        skip_if_unchanged=True,
                        pending_generation=True,
                        source="local_self_upgrade",
                    )
                    observed_epoch = int(epoch_info["upgrade_epoch"])
                    skipped_unchanged = bool(epoch_info.get("skipped_unchanged"))
                    receipt["observed_upgrade_epoch"] = observed_epoch
                    receipt["observed_upgrade_epoch_sha256"] = epoch_info["upgrade_epoch_sha256"]
                    receipt["epoch_bump_skipped_unchanged"] = skipped_unchanged
                    stamp_mcp_server_live_epoch(
                        root,
                        observed_upgrade_epoch=observed_epoch,
                        observed_upgrade_epoch_sha256=epoch_info["upgrade_epoch_sha256"],
                        commit_sha=merge_sha,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        wheel_sha256=str(receipt.get("wheel_sha256") or ""),
                        version=version,
                        mark_reload_required=True,
                        caller_role="upgrader",
                    )
                    receipt["reload_required"] = True
                except Exception as ep_exc:
                    receipt["upgrade_epoch_error"] = f"{type(ep_exc).__name__}: {ep_exc}"
                    receipt["ok"] = False
                    raise RuntimeError(
                        f"Upgrade epoch publication failed: {type(ep_exc).__name__}: {ep_exc}"
                    ) from ep_exc

                # Only mark ok=True AFTER fenced monotonic CAS epoch publication succeeds.
                receipt["ok"] = True

                if not skipped_unchanged:
                    try:
                        evt = emit_self_upgrade_activated_event(
                            root,
                            version=version,
                            merge_commit_sha=merge_sha,
                            previous_commit_sha=prev_sha,
                            native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                            observed_upgrade_epoch=observed_epoch,
                            elapsed_s=elapsed_now,
                            within_budget=bool(receipt["within_budget_180s"]),
                        )
                        receipt["replan_event_id"] = evt["event_id"]
                        receipt["replan_event_path"] = evt["event_path"]
                    except Exception as evt_exc:  # noqa: BLE001
                        receipt["replan_event_error"] = f"{type(evt_exc).__name__}: {evt_exc}"
        except UpgradeStageTimeoutError as exc:
            receipt["ok"] = False
            receipt["timed_out_stage"] = exc.stage
            receipt["timeout_seconds"] = exc.timeout_s
            receipt["error"] = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001
            receipt["ok"] = False
            receipt["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if staged_created and (staged.exists() or is_link(staged)):
                _rmtree_safe(staged)
            receipt["elapsed_s"] = round(time.perf_counter() - t0, 3)
            stage_timings_ms["total_ms"] = _ms_since(t0)
            _append_receipt(final_receipt_path, receipt)

        return receipt


class SlotStoreProtocol(Protocol):
    """Duck-typed slot-store interface for Strangler-Fig delegation (CJ-2 #8400)."""

    def stage_release(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...

    def activate_release(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...

    def rollback(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...


class RollbackJournalProtocol(Protocol):
    """Duck-typed rollback journal interface for Strangler-Fig delegation (CJ-2 #8400)."""

    def record(self, event: str, payload: dict[str, Any]) -> Any: ...


def _load_default_slot_store(state_dir: Path) -> SlotStoreProtocol:
    """Lazily import ``fractalpus.upgrade_cells.slot_store.SlotStore``."""
    from fractalpus.upgrade_cells.slot_store import SlotStore

    return SlotStore(state_dir)


def _load_default_rollback_journal(state_dir: Path) -> RollbackJournalProtocol:
    """Lazily import ``fractalpus.upgrade_cells.rollback_journal.RollbackJournal``."""
    from fractalpus.upgrade_cells.rollback_journal import RollbackJournal

    return RollbackJournal(state_dir)


def _resolve_slot_lock_and_state(
    *,
    lock_path: Path | None,
    state_dir: Path | None,
) -> tuple[Path, Path]:
    base_state = (
        Path(state_dir)
        if state_dir is not None
        else plugin_state_dir(_default_plugins_dir())
    )
    eff_lock = (
        Path(lock_path)
        if lock_path is not None
        else base_state / "fractalpus.self_upgrade.lock"
    )
    return eff_lock, base_state


def activate_release_slot(
    release_id: str,
    *,
    lock_path: Path | None = None,
    state_dir: Path | None = None,
    source_path: Path | None = None,
    metadata: dict[str, Any] | None = None,
    canary_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    slot_store: SlotStoreProtocol | None = None,
    rollback_journal: RollbackJournalProtocol | None = None,
    stale_after_sec: float = 1800.0,
) -> dict[str, Any]:
    """Stage, activate, and canary-verify a release slot under the single-flight mutex.

    Delegates slot operations to ``SlotStore`` and ``RollbackJournal`` via lazy import
    or injected test doubles. When another live thread or process already holds the
    single-flight mutex, returns ``{"ok": True, "status": "coalesced", "coalesced": True, ...}``.
    """
    t0 = time.perf_counter()
    eff_lock, eff_state = _resolve_slot_lock_and_state(
        lock_path=lock_path,
        state_dir=state_dir,
    )
    with single_flight_upgrade_mutex(
        eff_lock,
        metadata={"release_id": release_id, "op": "activate_release_slot"},
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        if not acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced",
                "coalesced": True,
                "release_id": release_id,
                "holder_pid": holder.get("pid") if isinstance(holder, dict) else None,
                "holder": dict(holder) if isinstance(holder, dict) else None,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        store = slot_store if slot_store is not None else _load_default_slot_store(eff_state)
        journal = (
            rollback_journal
            if rollback_journal is not None
            else _load_default_rollback_journal(eff_state)
        )
        meta = dict(metadata) if metadata is not None else {}

        stage_res = store.stage_release(
            release_id=release_id,
            source_path=source_path,
            metadata=meta,
        )
        journal.record(
            "stage_release",
            {"release_id": release_id, "stage": stage_res, "ts_utc": _utc_now_iso()},
        )

        activate_res = store.activate_release(
            release_id=release_id,
            metadata=meta,
        )
        journal.record(
            "activate_release",
            {"release_id": release_id, "activation": activate_res, "ts_utc": _utc_now_iso()},
        )

        canary_ok = True
        canary_error: str | None = None
        if canary_fn is not None:
            try:
                canary_ok = bool(canary_fn(release_id, activate_res))
            except Exception as exc:  # noqa: BLE001
                canary_ok = False
                canary_error = f"{type(exc).__name__}: {exc}"

        if not canary_ok:
            rollback_res = store.rollback(
                to_release_id=None,
                reason=canary_error or "canary_failed",
            )
            journal.record(
                "rollback",
                {
                    "release_id": release_id,
                    "reason": canary_error or "canary_failed",
                    "rollback": rollback_res,
                    "ts_utc": _utc_now_iso(),
                },
            )
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": False,
                "status": "rolled_back",
                "coalesced": False,
                "rolled_back": True,
                "canary_ok": False,
                "canary_error": canary_error,
                "release_id": release_id,
                "stage": stage_res,
                "activation": activate_res,
                "rollback": rollback_res,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "status": "activated",
            "coalesced": False,
            "rolled_back": False,
            "canary_ok": True,
            "release_id": release_id,
            "stage": stage_res,
            "activation": activate_res,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }


def rollback_release_slot(
    *,
    to_release_id: str | None = None,
    reason: str = "manual_rollback",
    lock_path: Path | None = None,
    state_dir: Path | None = None,
    slot_store: SlotStoreProtocol | None = None,
    rollback_journal: RollbackJournalProtocol | None = None,
    stale_after_sec: float = 1800.0,
) -> dict[str, Any]:
    """Roll back the active release slot under the single-flight upgrade mutex."""
    t0 = time.perf_counter()
    eff_lock, eff_state = _resolve_slot_lock_and_state(
        lock_path=lock_path,
        state_dir=state_dir,
    )
    with single_flight_upgrade_mutex(
        eff_lock,
        metadata={"to_release_id": to_release_id, "op": "rollback_release_slot"},
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        if not acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced",
                "coalesced": True,
                "to_release_id": to_release_id,
                "holder_pid": holder.get("pid") if isinstance(holder, dict) else None,
                "holder": dict(holder) if isinstance(holder, dict) else None,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        store = slot_store if slot_store is not None else _load_default_slot_store(eff_state)
        journal = (
            rollback_journal
            if rollback_journal is not None
            else _load_default_rollback_journal(eff_state)
        )
        rollback_res = store.rollback(
            to_release_id=to_release_id,
            reason=reason,
        )
        journal.record(
            "rollback",
            {
                "to_release_id": to_release_id,
                "reason": reason,
                "rollback": rollback_res,
                "ts_utc": _utc_now_iso(),
            },
        )
        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "status": "rolled_back",
            "coalesced": False,
            "rolled_back": True,
            "to_release_id": to_release_id,
            "reason": reason,
            "rollback": rollback_res,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }


def run_local_self_upgrade_cli(args: argparse.Namespace) -> int:
    """CLI handler invoked when ``fractalpus upgrade --local-main`` is passed."""
    raw_repo = getattr(args, "repo_root", None) or getattr(args, "repo", None)
    repo_root = Path(raw_repo).expanduser().resolve() if raw_repo else Path.cwd().resolve()
    plugins_dir = getattr(args, "plugins_dir", None)
    skip_wheel = bool(getattr(args, "skip_wheel", False))
    skip_native = bool(getattr(args, "skip_native", False))
    rebuild_native = bool(getattr(args, "rebuild_native", False))
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    defer_if_active = bool(getattr(args, "defer_if_active", False))
    as_json = bool(getattr(args, "json", False))

    progress_cb: Callable[[str], None] | None = (
        None if as_json else (lambda line: print(line, flush=True))
    )
    try:
        receipt = run_local_self_upgrade(
            repo_root,
            plugins_dir=plugins_dir,
            skip_wheel=skip_wheel,
            skip_native=skip_native,
            rebuild_native=rebuild_native,
            dry_run=dry_run,
            force=force,
            defer_if_active=defer_if_active,
            progress_cb=progress_cb,
        )
    except Exception as exc:  # noqa: BLE001
        err_payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        if as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"[local-upgrade] FAILED: {err_payload['error']}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2))
    else:
        status = "OK" if receipt.get("ok") else "FAILED"
        print(
            f"[local-upgrade] {status} version={receipt.get('version')} "
            f"sha={str(receipt.get('merge_commit_sha') or '')[:8]} "
            f"elapsed={receipt.get('elapsed_s')}s "
            f"canary5={receipt.get('canary_5of5_ok')} "
            f"native_parity={receipt.get('native_deny_parity_ok')} "
            f"rolled_back={receipt.get('rolled_back')}"
        )
        if receipt.get("error"):
            print(f"  error: {receipt['error']}", file=sys.stderr)
    return 0 if receipt.get("ok") else 1


def _load_upgrade_cell(module_name: str) -> Any:
    """Load a sibling cell module without prematurely triggering ``upgrade_cells.__init__``."""
    full_name = f"fractalpus.upgrade_cells.{module_name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    cell_path = Path(__file__).resolve().parent / "upgrade_cells" / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(full_name, cell_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load upgrade cell {full_name} from {cell_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


# Strangler-Fig cellular re-exports (BH-18B #9588) loaded BEFORE upgrade_cells/__init__.py
# runs so sibling cells (activation_receipt, local_main_sync) find all symbols regardless
# of import order.
if "fractalpus.upgrade_cells" in sys.modules:
    from fractalpus.upgrade_cells import (
        local_upgrade_apply as _apply_cell,
    )
    from fractalpus.upgrade_cells import (
        local_upgrade_plan as _plan_cell,
    )
    from fractalpus.upgrade_cells import (
        local_upgrade_verify as _verify_cell,
    )
else:
    _plan_cell = _load_upgrade_cell("local_upgrade_plan")
    _apply_cell = _load_upgrade_cell("local_upgrade_apply")
    _verify_cell = _load_upgrade_cell("local_upgrade_verify")

_available_ram_mb = _plan_cell._available_ram_mb
_cache_built_wheel = _plan_cell._cache_built_wheel
_compute_parallel_worker_count = _plan_cell._compute_parallel_worker_count
_default_native_stage_dirs = _plan_cell._default_native_stage_dirs
_default_plugins_dir = _plan_cell._default_plugins_dir
_default_shared_blood_db = _plan_cell._default_shared_blood_db
_discover_standard_host_pythons = _plan_cell._discover_standard_host_pythons
_has_pep668_marker_near_python = _plan_cell._has_pep668_marker_near_python
_has_pyvenv_cfg = _plan_cell._has_pyvenv_cfg
_has_uv_python_cache_parts = _plan_cell._has_uv_python_cache_parts
_is_exact_mcp_serve_cmdline = _plan_cell._is_exact_mcp_serve_cmdline
_is_externally_managed_base_python = _plan_cell._is_externally_managed_base_python
_is_global_lock_stale = _plan_cell._is_global_lock_stale
_is_local_tree_newer_than_wheel = _plan_cell._is_local_tree_newer_than_wheel
_is_pep668_pip_error = _plan_cell._is_pep668_pip_error
_is_pid_alive = _plan_cell._is_pid_alive
_is_pid_alive_safe = _plan_cell._is_pid_alive_safe
_is_windows_apps_stub = _plan_cell._is_windows_apps_stub
_native_binary_name = _plan_cell._native_binary_name
_native_source_changed_since_last_receipt = _plan_cell._native_source_changed_since_last_receipt
_probe_python_interpreter = _plan_cell._probe_python_interpreter
_read_cached_wheel_info = _plan_cell._read_cached_wheel_info
_read_configured_interpreters = _plan_cell._read_configured_interpreters
_read_lock_payload = _plan_cell._read_lock_payload
_read_repo_version = _plan_cell._read_repo_version
_resolve_installed_fractalpus_version = _plan_cell._resolve_installed_fractalpus_version
_run_git = _plan_cell._run_git
_sha256_file = _plan_cell._sha256_file
_shift_card_is_live = _plan_cell._shift_card_is_live
_tree_has_nul_text_files = _plan_cell._tree_has_nul_text_files
check_active_shifts_for_upgrade = _plan_cell.check_active_shifts_for_upgrade
discover_host_python_interpreters = _plan_cell.discover_host_python_interpreters
discover_local_blood_compiler = _plan_cell.discover_local_blood_compiler
discover_local_python_interpreters = _plan_cell.discover_local_python_interpreters
is_fractalpus_source_checkout = _plan_cell.is_fractalpus_source_checkout
resolve_user_global_upgrade_lock_path = _plan_cell.resolve_user_global_upgrade_lock_path
reap_stale_upgrade_lock = _plan_cell.reap_stale_upgrade_lock
user_global_upgrade_lock = _plan_cell.user_global_upgrade_lock

_activate_staged_in_place_fallback = _apply_cell._activate_staged_in_place_fallback
_copy_plugin_tree = _apply_cell._copy_plugin_tree
_default_kill_pid = _apply_cell._default_kill_pid
_default_list_mcp_processes = _apply_cell._default_list_mcp_processes
_default_wheel_install_timeout = _apply_cell._default_wheel_install_timeout
_extract_wheel_verification_digests = _apply_cell._extract_wheel_verification_digests
_ignore_top_level_runtime_dirs = _apply_cell._ignore_top_level_runtime_dirs
_install_single_wheel_and_verify = _apply_cell._install_single_wheel_and_verify
_is_dir_lock_error = _apply_cell._is_dir_lock_error
_is_timeout_install_row = _apply_cell._is_timeout_install_row
_probe_installed_wheel_meta = _apply_cell._probe_installed_wheel_meta
_rmtree_safe = _apply_cell._rmtree_safe
_snapshot_dir_to_backup = _apply_cell._snapshot_dir_to_backup
_stage_binary_and_manifest_atomic = _apply_cell._stage_binary_and_manifest_atomic
_stage_immutable_generation = _apply_cell._stage_immutable_generation
_sync_tree_in_place = _apply_cell._sync_tree_in_place
_upsert_sha256sums_file = _apply_cell._upsert_sha256sums_file
_verify_plugin_slot = _apply_cell._verify_plugin_slot
_write_sha256sums_for_binary = _apply_cell._write_sha256sums_for_binary
build_and_stage_native_blood = _apply_cell.build_and_stage_native_blood
build_wheel_once = _apply_cell.build_wheel_once
ensure_native_binary_on_path = _apply_cell.ensure_native_binary_on_path
install_wheel_across_interpreters = _apply_cell.install_wheel_across_interpreters
recover_interrupted_staging_generations = _apply_cell.recover_interrupted_staging_generations
recycle_stale_mcp_processes = _apply_cell.recycle_stale_mcp_processes
sync_native_binaries_and_sums_atomic = _apply_cell.sync_native_binaries_and_sums_atomic

_append_receipt = _verify_cell._append_receipt
_collect_new_capabilities = _verify_cell._collect_new_capabilities
_probe_dispatcher_case = _verify_cell._probe_dispatcher_case
_read_last_receipt_sha = _verify_cell._read_last_receipt_sha
_read_tail_lines = _verify_cell._read_tail_lines
emit_self_upgrade_activated_event = _verify_cell.emit_self_upgrade_activated_event
run_native_deny_parity_canary = _verify_cell.run_native_deny_parity_canary
verify_local_main = _verify_cell.verify_local_main

# Imported after module definitions so upgrade_cells/__init__.py (which imports
# discover_local_python_interpreters / run_local_self_upgrade_cli) never hits a
# circular import regardless of import order.
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    acquire_single_flight_upgrade_mutex,  # noqa: F401
    single_flight_upgrade_mutex,
    stamp_installed_hooks_json_python,  # noqa: F401
    write_bomless_utf8_lockfile,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    atomic_copy_file as _atomic_copy_file,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    atomic_write_bytes as _atomic_write_bytes,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    copy_file_durable as _copy_file_durable,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    process_birth_time as _process_birth_time,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    quote_hook_python_exe as _quote_hook_python_exe,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    reentrant_plugin_lock as _reentrant_plugin_lock,
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    rewrite_hook_command_python as _rewrite_hook_command_python,  # noqa: F401
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    self_upgrade_single_flight_lock as _self_upgrade_single_flight_lock,
)
