"""Bus command cell: worktree-pool (multi-drive disk-aware ephemeral worktree & cache pool)."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus import register_bus_command

_logger = logging.getLogger(__name__)
from fractalpus.bus.speculative_worktree_prewarmer import (
    PREWARM_REGISTRY_FILENAME,
    claim_prewarmed_slot,
    evict_stale_prewarmed_slots,
)
from fractalpus.bus_io import file_lock
from fractalpus.infra.card_hints import (
    CARD_HINTS_PATH_ENV,
    lookup_card_hint,
    prune_card_hints,
    register_card_hint,
    resolve_card_hints_path,
)
from fractalpus.infra.volume_pool import (
    DEFAULT_SPILLOVER_HEADROOM_GB,
    POOL_ROOT_OVERRIDE_ENV,
    SCHEMA_VERSION,
    SPILLOVER_HEADROOM_ENV,
    VolumeInfo,
    _checked_path,
    build_pool_paths,
    discover_local_volumes,
    select_best_volume,
)
from fractalpus.scale_ops.worktree_shard_manager import (
    build_worktree_remove_plan,
    compute_shard_bucket,
)
from fractalpus.storage_io import atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.worktree_ops import classify_worktree_s0, parse_porcelain_s0

__all__ = [
    "CARD_HINTS_PATH_ENV",
    "DEFAULT_SPILLOVER_HEADROOM_GB",
    "POOL_ROOT_OVERRIDE_ENV",
    "REGISTRY_FILENAME",
    "SCHEMA_VERSION",
    "SPILLOVER_HEADROOM_ENV",
    "VolumeInfo",
    "bind_pool_conversation",
    "bind_shift_card_worktree",
    "build_shared_cargo_env",
    "cleanup_retired_lanes",
    "discover_local_volumes",
    "find_reparse_points",
    "format_pool_brief_section",
    "inspect_pool_hygiene",
    "is_reparse_point",
    "lookup_card_hint",
    "provision_ephemeral_worktree",
    "prune_card_hints",
    "recycle_worktree_to_pool",
    "register_card_hint",
    "register_pool_worktree",
    "register_worktree_pool_command",
    "resolve_card_hints_path",
    "resolve_shared_cargo_target_dir",
    "resolve_temp_spill_dir",
    "resolve_worktree_pool_plan",
    "unlink_reparse_points",
]

REGISTRY_FILENAME = "worktree_pool_registry.json"
_CAPABILITY_ID = "worktree_pool"
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def is_reparse_point(path: str | os.PathLike[str]) -> bool:
    """Return True if *path* is a Windows NTFS ReparsePoint junction or a symlink."""
    try:
        if os.path.islink(path):
            return True
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def find_reparse_points(root: str | os.PathLike[str]) -> list[Path]:
    """Walk *root* without following links and collect all ReparsePoint/symlink children."""
    root_path = Path(root)
    if not os.path.lexists(root_path):
        return []
    found: list[Path] = []
    if is_reparse_point(root_path):
        found.append(root_path)
        return found
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        base = Path(dirpath)
        keep_dirs: list[str] = []
        for name in dirnames:
            child = base / name
            if is_reparse_point(child):
                found.append(child)
            else:
                keep_dirs.append(name)
        dirnames[:] = keep_dirs
        for name in filenames:
            child = base / name
            if is_reparse_point(child):
                found.append(child)
    return found


def unlink_reparse_points(
    root: str | os.PathLike[str],
    *,
    dry_run: bool = False,
) -> list[str]:
    """Safely unlink ReparsePoint junctions/symlinks inside *root* without recursing into targets."""
    root_path = Path(root)
    if not os.path.lexists(root_path) or is_reparse_point(root_path):
        return []
    unlinked: list[str] = []
    for rp in find_reparse_points(root_path):
        if dry_run:
            unlinked.append(str(rp))
            continue
        try:
            # On Windows, NTFS directory junctions are removed via os.rmdir()
            # (which removes ONLY the junction, never its target contents).
            # File symlinks and POSIX symlinks are removed via os.unlink().
            if os.name == "nt":
                try:
                    os.rmdir(rp)
                except OSError:
                    os.unlink(rp)
            else:
                try:
                    os.unlink(rp)
                except OSError:
                    os.rmdir(rp)
            unlinked.append(str(rp))
        except OSError:
            continue
    return unlinked


def bind_shift_card_worktree(
    card_path: str | Path,
    *,
    worktree_path: str | Path,
    branch: str = "",
    conversation_id: str = "",
) -> dict[str, Any]:
    """Persist ``worktree_path`` and ``branch`` onto a shift card JSON atomically."""
    path = Path(_checked_path(card_path)).expanduser().resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Malformed shift card JSON: {path}")
    data["worktree_path"] = str(worktree_path)
    if branch:
        data["branch"] = str(branch)
    elif "branch" not in data:
        data["branch"] = ""
    if conversation_id:
        data["conversation_id"] = str(conversation_id)
    data["worktree_bound_utc"] = _utc_now_iso()
    atomic_write_json(path, data)
    return data


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_ops_dir(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None and str(ops_dir).strip():
        return Path(_checked_path(ops_dir)).expanduser().resolve()
    return Path(_checked_path(repo_root)).expanduser().resolve() / ".ops"


def _registry_path(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    return _resolve_ops_dir(repo_root, ops_dir) / REGISTRY_FILENAME


def _read_registry(path: Path) -> dict[str, Any]:
    # An unreadable registry is not an empty registry. Preserve all ownership on error.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("entries"), list)
        or not all(isinstance(item, dict) for item in data["entries"])
    ):
        raise ValueError(f"Malformed pool registry: {path}")
    return data


def _run_command(
    cmd: Sequence[str],
    *,
    run_cmd: Callable[..., Any] | None = None,
) -> tuple[int, str, str]:
    """Execute a command and normalize the result to ``(returncode, stdout, stderr)``."""
    cmd_list = [str(part) for part in cmd]
    if run_cmd is not None:
        res = run_cmd(cmd_list)
        if isinstance(res, tuple) and len(res) == 3:
            rc, out, err = res
            return int(rc), str(out or ""), str(err or "")
        if hasattr(res, "returncode"):
            return (
                int(res.returncode),
                str(getattr(res, "stdout", "") or ""),
                str(getattr(res, "stderr", "") or ""),
            )
        raise TypeError(f"Unsupported run_cmd return value: {type(res)!r}")

    proc = subprocess.run(
        cmd_list,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")


def _emit_capability_telemetry(
    repo_root: str | Path,
    *,
    execution_id: str,
    provenance: dict[str, Any],
) -> None:
    """Lazy, fail-open telemetry emitter for capability ledger events."""
    try:
        from fractalpus.capability_discovery import record_capability_event

        invoked_evt = record_capability_event(
            repo_root,
            stage="invoked",
            capability_id=_CAPABILITY_ID,
            execution_id=execution_id,
            provenance=provenance,
        )
        parent_id = invoked_evt.get("event_id") if isinstance(invoked_evt, Mapping) else None
        record_capability_event(
            repo_root,
            stage="effective",
            capability_id=_CAPABILITY_ID,
            execution_id=execution_id,
            parent_event_id=parent_id,
            provenance=provenance,
        )
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("worktree_pool capability telemetry emission failed: %s", exc)
        return


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, ValueError, TypeError) as exc:
        _logger.debug("worktree_pool decision effect emitter unavailable: %s", exc)
        return None
    organ_id = "fractalpus.bus.worktree_pool"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("worktree_pool decision effect emission failed: %s", exc)
        return None


def resolve_shared_cargo_target_dir(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    pool_plan: Mapping[str, Any] | None = None,
) -> Path:
    """Resolve the shared Cargo target directory across sibling git worktrees."""
    effective_env = os.environ if env is None else env
    explicit = str(effective_env.get("CARGO_TARGET_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()

    if pool_plan is not None:
        planned = str(pool_plan.get("shared_cargo_target_dir") or "").strip()
        if planned:
            return Path(planned).expanduser().resolve()

    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    try:
        rc, out, _err = _run_command(
            ["git", "-C", str(resolved_root), "rev-parse", "--git-common-dir"]
        )
    except OSError:
        return resolved_root / ".ops" / "cargo_target"

    common_raw = str(out or "").strip()
    if rc == 0 and common_raw:
        common_dir = Path(common_raw)
        if not common_dir.is_absolute():
            common_dir = (resolved_root / common_dir).resolve()
        else:
            common_dir = common_dir.resolve()
        canonical_root = common_dir.parent if common_dir.name == ".git" else common_dir
        return canonical_root / ".ops" / "cargo_target"

    return resolved_root / ".ops" / "cargo_target"


def resolve_temp_spill_dir(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    pool_plan: Mapping[str, Any] | None = None,
) -> Path:
    """Resolve a high-headroom temp spill directory for worktree/pytest scratch files."""
    effective_env = os.environ if env is None else env
    for key in ("FRACTALPUS_TEMP_DIR", "FRACTALPUS_CACHE_SPILL_DIR"):
        explicit = str(effective_env.get(key) or "").strip()
        if explicit:
            return Path(explicit).expanduser().resolve()
    if pool_plan is not None:
        base = str(pool_plan.get("selected_writable_base") or "").strip()
        if base:
            return Path(base).expanduser().resolve() / "tmp"
    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    return resolved_root / ".ops" / "tmp"


def build_shared_cargo_env(
    repo_root: str | Path,
    *,
    base_env: Mapping[str, str] | None = None,
    pool_plan: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Return an environment mapping with ``CARGO_TARGET_DIR`` set if not already overridden."""
    result = dict(os.environ if base_env is None else base_env)
    if str(result.get("CARGO_TARGET_DIR") or "").strip():
        return result
    result["CARGO_TARGET_DIR"] = str(
        resolve_shared_cargo_target_dir(repo_root, env=result, pool_plan=pool_plan)
    )
    return result


def format_pool_brief_section(plan: Mapping[str, Any]) -> str:
    """Format a compact Markdown brief section describing a resolved worktree pool plan."""
    slot = str(plan.get("slot") or "default")
    worker_id = str(plan.get("worker_id") or slot)
    selected_volume = str(plan.get("selected_volume") or "")
    free_gb = plan.get("selected_free_gb")
    spilled_over = bool(plan.get("spilled_over"))
    reason = str(plan.get("reason") or "")
    worktree_path = str(plan.get("worktree_path") or "")
    cargo_dir = str(plan.get("shared_cargo_target_dir") or "")
    blood_cache_dir = str(plan.get("blood_cache_dir") or "")
    blood_db_path = str(plan.get("blood_db_path") or "")

    free_label = f" ({free_gb} GB free)" if free_gb is not None else ""
    spill_label = "yes" if spilled_over else "no"
    lines = [
        "### Worktree & Cache Pool",
        f"- **Slot / Worker:** `{slot}` / `{worker_id}`",
        f"- **Selected Volume:** `{selected_volume}`{free_label} (spillover={spill_label}, reason=`{reason}`)",
        f"- **Worktree Path:** `{worktree_path}`",
        f"- **Shared Cargo Target:** `{cargo_dir}`",
        f"- **Blood Cache / DB:** `{blood_cache_dir}` / `{blood_db_path}`",
    ]
    return "\n".join(lines)


def _validate_headroom_gb(headroom_gb: float | None) -> float | None:
    if headroom_gb is None:
        return None
    if isinstance(headroom_gb, bool) or not isinstance(headroom_gb, (int, float)):
        raise TypeError("headroom_gb must be a finite non-negative number")
    value = float(headroom_gb)
    if not math.isfinite(value) or value < 0.0:
        raise ValueError("headroom_gb must be a finite non-negative number")
    return value


def inspect_pool_hygiene(
    repo_root: str | Path,
    *,
    ops_dir: str | Path | None = None,
    headroom_gb: float | None = None,
    volumes: Sequence[VolumeInfo] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only worktree pool hygiene telemetry driven by real disk headroom."""
    validated_headroom = _validate_headroom_gb(headroom_gb)
    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    reg_path = _registry_path(resolved_root, ops_dir)
    registry_error: str | None = None
    entries: list[dict[str, Any]] = []
    try:
        registry = _read_registry(reg_path)
        entries = list(registry.get("entries") or [])
    except (OSError, ValueError, TypeError) as exc:
        registry_error = str(exc)

    seen_cids: dict[str, int] = {}
    seen_wts: dict[str, int] = {}
    missing_worktrees: list[str] = []
    malformed_entries = 0
    for entry in entries:
        cid = entry.get("conversation_id")
        wt_raw = entry.get("worktree_path")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(wt_raw, str) or not wt_raw.strip():
            malformed_entries += 1
            continue
        seen_cids[cid] = seen_cids.get(cid, 0) + 1
        seen_wts[wt_raw] = seen_wts.get(wt_raw, 0) + 1
        if not Path(wt_raw).exists():
            missing_worktrees.append(wt_raw)

    duplicate_cids = sorted(cid for cid, count in seen_cids.items() if count > 1)
    duplicate_worktrees = sorted(wt for wt, count in seen_wts.items() if count > 1)

    selection: dict[str, Any] = {}
    try:
        selection = select_best_volume(
            str(resolved_root),
            headroom_gb=validated_headroom,
            volumes=volumes,
            env=env,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        selection = {"error": str(exc)}

    ok = (
        registry_error is None
        and malformed_entries == 0
        and not duplicate_cids
        and not duplicate_worktrees
        and "error" not in selection
    )
    return {
        "schema_version": "1.0",
        "ok": ok,
        "repo_root": str(resolved_root),
        "registry_path": str(reg_path),
        "registry_error": registry_error,
        "entry_count": len(entries),
        "malformed_entries": malformed_entries,
        "duplicate_cids": duplicate_cids,
        "duplicate_worktrees": duplicate_worktrees,
        "missing_worktrees": missing_worktrees,
        "selected_volume": selection.get("selected_volume"),
        "selected_free_gb": selection.get("selected_free_gb"),
        "spilled_over": bool(selection.get("spilled_over")),
        "selection_error": selection.get("error"),
    }


def resolve_worktree_pool_plan(
    repo_root: str | Path,
    *,
    slot: str = "default",
    worker_id: str = "",
    default_pool_root: str | Path | None = None,
    headroom_gb: float | None = None,
    volumes: Sequence[VolumeInfo] | None = None,
    env: Mapping[str, str] | None = None,
    record_telemetry: bool = True,
    execution_id: str = "",
) -> dict[str, Any]:
    """Select the best volume and compute portable worktree/cache paths for a lane."""
    resolved_root = str(Path(_checked_path(repo_root)).expanduser().resolve())
    headroom_gb = _validate_headroom_gb(headroom_gb)
    effective_slot = str(slot or "default")
    effective_worker_id = str(worker_id or effective_slot or "default")
    effective_exec_id = str(execution_id or f"wtp-plan-{uuid.uuid4().hex[:12]}")

    selection = select_best_volume(
        resolved_root,
        default_pool_root=default_pool_root,
        headroom_gb=headroom_gb,
        volumes=volumes,
        env=env,
    )
    pool_paths = build_pool_paths(
        resolved_root,
        selected_base=selection["selected_writable_base"],
        worker_id=effective_worker_id,
        env=env,
    )

    plan: dict[str, Any] = {}
    plan.update(selection)
    plan.update(pool_paths)
    plan["repo_root"] = resolved_root
    plan["slot"] = effective_slot
    plan["worker_id"] = effective_worker_id
    plan["execution_id"] = effective_exec_id
    plan["shard_id"], plan["shard_digest"] = compute_shard_bucket(effective_worker_id, 16)
    plan["brief_section"] = format_pool_brief_section(plan)

    if record_telemetry:
        _emit_capability_telemetry(
            resolved_root,
            execution_id=effective_exec_id,
            provenance={
                "action": "plan",
                "slot": effective_slot,
                "worker_id": effective_worker_id,
                "selected_volume": selection.get("selected_volume"),
                "spilled_over": bool(selection.get("spilled_over")),
                "reason": selection.get("reason"),
            },
        )

    return plan


def _pool_paths(repo: Path, base: str, worker_id: str) -> dict[str, Any]:
    """Rebuild paths from the provisioned base, never from a card or ambient cache."""
    if not worker_id or not Path(base).is_absolute():
        raise ValueError("Missing worker identity or absolute pool base")
    paths = build_pool_paths(repo, selected_base=base, worker_id=worker_id, env={})
    for key in (
        "worktree_root",
        "worktree_path",
        "shared_cargo_target_dir",
        "blood_cache_dir",
        "blood_db_path",
    ):
        path = Path(paths[key])
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"Redirected pool path: {path}")
    wt = Path(paths["worktree_path"])
    if wt.parent != Path(paths["worktree_root"]) or repo == wt or repo.is_relative_to(wt):
        raise ValueError(f"Unsafe worktree path: {wt}")
    return paths


def _directory_id(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def register_pool_worktree(
    repo_root: str | Path,
    *,
    slot: str,
    conversation_id: str = "",
    worktree_path: str | Path,
    branch: str = "",
    volume: str = "",
    cargo_target_dir: str = "",
    blood_cache_dir: str = "",
    blood_db_path: str = "",
    blood_used: bool = False,
    pool_base: str = "",
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically register an ephemeral pool worktree in ``<ops_dir>/worktree_pool_registry.json``."""
    reg_path = _registry_path(repo_root, ops_dir)
    if not conversation_id.strip():
        raise ValueError("A pool registration requires a conversation ID")
    wt = Path(_checked_path(worktree_path)).expanduser()
    if not wt.is_absolute() or wt.resolve(strict=True) != wt:
        raise ValueError(f"Untrusted worktree path: {wt}")
    entry: dict[str, Any] = {
        "slot": str(slot),
        "conversation_id": str(conversation_id),
        "worktree_path": str(wt),
        "directory_id": _directory_id(wt),
        "worker_id": conversation_id,
        "pool_base": pool_base,
        "branch": str(branch),
        "volume": str(volume),
        "cargo_target_dir": str(cargo_target_dir),
        "blood_cache_dir": str(blood_cache_dir),
        "blood_db_path": str(blood_db_path),
        "blood_used": bool(blood_used),
        "updated_utc": _utc_now_iso(),
    }

    with file_lock(reg_path, stale_s=-1):
        registry = _read_registry(reg_path)
        for existing in registry["entries"]:
            if (
                Path(existing.get("worktree_path", "")) == wt
                or existing.get("conversation_id") == conversation_id
            ):
                raise ValueError(f"Pool registration already exists for {conversation_id} or {wt}")
        registry["entries"].append(entry)
        atomic_write_json(reg_path, registry)
    return entry


def bind_pool_conversation(
    repo_root: str | Path,
    launch_id: str,
    conversation_id: str,
    *,
    ops_dir: str | Path | None = None,
    shift_card_path: str | Path | None = None,
) -> None:
    """Replace a provisional launch owner exactly once, retaining its worker paths."""
    reg_path = _registry_path(repo_root, ops_dir)
    with file_lock(reg_path, stale_s=-1):
        registry = _read_registry(reg_path)
        entries = registry["entries"]
        matches = [e for e in entries if e.get("conversation_id") == e.get("worker_id") == launch_id]
        if (
            not launch_id
            or not conversation_id.strip()
            or len(matches) != 1
            or any(e.get("conversation_id") == conversation_id for e in entries)
        ):
            raise ValueError("Missing or conflicting worktree owner")
        matches[0].update(conversation_id=conversation_id, updated_utc=_utc_now_iso())
        atomic_write_json(reg_path, registry)
        bound_entry = dict(matches[0])
    if shift_card_path is not None and str(shift_card_path).strip():
        bind_shift_card_worktree(
            shift_card_path,
            worktree_path=str(bound_entry.get("worktree_path") or ""),
            branch=str(bound_entry.get("branch") or ""),
            conversation_id=conversation_id,
        )


def provision_ephemeral_worktree(
    repo_root: str | Path,
    *,
    slot: str,
    branch: str,
    base_ref: str = "HEAD",
    conversation_id: str = "",
    volumes: Sequence[VolumeInfo] | None = None,
    headroom_gb: float | None = None,
    env: Mapping[str, str] | None = None,
    ops_dir: str | Path | None = None,
    plan: Mapping[str, Any] | None = None,
    run_cmd: Callable[..., Any] | None = None,
    shift_card_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve a pool plan, create the ephemeral git worktree, and register it."""
    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    if not conversation_id.strip():
        raise ValueError("Provisioning requires a conversation or provisional launch ID")
    plan = (
        dict(plan)
        if plan is not None
        else resolve_worktree_pool_plan(
            resolved_root,
            slot=slot,
            worker_id=conversation_id,
            headroom_gb=headroom_gb,
            volumes=volumes,
            env=env,
            record_telemetry=True,
        )
    )

    base = str(plan["selected_writable_base"])
    expected = _pool_paths(resolved_root, base, conversation_id)
    if (
        plan.get("worker_id") != conversation_id
        or plan.get("repo_root") != str(resolved_root)
        or any(plan.get(key) != value for key, value in expected.items())
    ):
        raise ValueError("Worktree or cache destinations do not match this worker's pool")
    claimed: dict[str, Any] | None = None
    if run_cmd is None:
        try:
            claimed = claim_prewarmed_slot(
                resolved_root,
                branch=branch,
                target_slot=slot,
                base_ref=base_ref,
                ops_dir=ops_dir,
            )
        except (OSError, ValueError, RuntimeError, TypeError):
            claimed = None

    if claimed is not None:
        wt_path = Path(claimed["worktree_path"])
        entry = register_pool_worktree(
            resolved_root,
            slot=slot,
            conversation_id=conversation_id,
            pool_base=base,
            worktree_path=wt_path,
            branch=branch,
            volume=str(plan.get("selected_volume") or ""),
            cargo_target_dir=str(plan.get("shared_cargo_target_dir") or ""),
            blood_cache_dir=str(plan.get("blood_cache_dir") or ""),
            blood_db_path=str(plan.get("blood_db_path") or ""),
            blood_used=False,
            ops_dir=ops_dir,
        )
        shift_card_bound = False
        if shift_card_path is not None and str(shift_card_path).strip():
            bind_shift_card_worktree(
                shift_card_path,
                worktree_path=wt_path,
                branch=branch,
                conversation_id=conversation_id,
            )
            shift_card_bound = True
        return {
            "ok": True,
            "plan": plan,
            "entry": entry,
            "worktree_path": str(wt_path),
            "branch": str(branch),
            "prewarmed": True,
            "shift_card_bound": shift_card_bound,
            "cargo_env": build_shared_cargo_env(resolved_root, base_env=env, pool_plan=plan),
            "shared_cargo_target_dir": str(
                resolve_shared_cargo_target_dir(resolved_root, env=env, pool_plan=plan)
            ),
        }

    wt_path = Path(expected["worktree_path"])
    for target in (wt_path, Path(expected["blood_db_path"])):
        if os.path.lexists(target):
            raise FileExistsError(target)
    for directory in (
        wt_path.parent,
        Path(expected["shared_cargo_target_dir"]),
        Path(expected["blood_db_path"]).parent,
    ):
        directory.mkdir(parents=True, exist_ok=True)
        if directory.resolve(strict=True) != directory:
            raise ValueError(f"Redirected pool directory: {directory}")
        with tempfile.NamedTemporaryFile(dir=directory):
            pass

    rc, out, err = _run_command(
        [
            "git",
            "-C",
            str(resolved_root),
            "worktree",
            "add",
            "-b",
            str(branch),
            str(wt_path),
            str(base_ref),
        ],
        run_cmd=run_cmd,
    )
    if rc != 0:
        detail = (err or out).strip()
        raise RuntimeError(f"git worktree add failed (rc={rc}): {detail}")

    entry = register_pool_worktree(
        resolved_root,
        slot=slot,
        conversation_id=conversation_id,
        pool_base=base,
        worktree_path=wt_path,
        branch=branch,
        volume=str(plan.get("selected_volume") or ""),
        cargo_target_dir=str(plan.get("shared_cargo_target_dir") or ""),
        blood_cache_dir=str(plan.get("blood_cache_dir") or ""),
        blood_db_path=str(plan.get("blood_db_path") or ""),
        blood_used=False,
        ops_dir=ops_dir,
    )

    shift_card_bound = False
    if shift_card_path is not None and str(shift_card_path).strip():
        bind_shift_card_worktree(
            shift_card_path,
            worktree_path=wt_path,
            branch=branch,
            conversation_id=conversation_id,
        )
        shift_card_bound = True

    return {
        "ok": True,
        "plan": plan,
        "entry": entry,
        "worktree_path": str(wt_path),
        "branch": str(branch),
        "shift_card_bound": shift_card_bound,
        "cargo_env": build_shared_cargo_env(resolved_root, base_env=env, pool_plan=plan),
        "shared_cargo_target_dir": str(
            resolve_shared_cargo_target_dir(resolved_root, env=env, pool_plan=plan)
        ),
    }


def _owned_paths(repo: Path, entry: Mapping[str, Any]) -> tuple[Path, Path]:
    paths = _pool_paths(repo, entry.get("pool_base", ""), entry.get("worker_id", ""))
    for key in ("worktree_path", "blood_cache_dir", "blood_db_path"):
        if entry.get(key) != paths[key]:
            raise ValueError(f"Registered {key} does not match worker")
    wt = Path(paths["worktree_path"])
    if wt.resolve(strict=True) != wt or _directory_id(wt) != entry.get("directory_id"):
        raise ValueError("Worktree directory changed since registration")
    return wt, Path(paths["blood_db_path"])


def _norm_worktree_key(path: str | Path) -> str:
    try:
        norm = str(Path(path).resolve())
    except OSError:
        norm = str(path)
    norm = norm.replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def recycle_worktree_to_pool(
    repo_root: str | Path,
    worktree_path: str | Path,
    *,
    base_ref: str = "origin/main",
    ops_dir: str | Path | None = None,
    slot_id: str = "",
    retired_cid: str = "",
    active_cids: Sequence[str] = (),
    active_worktrees: Sequence[str | Path] = (),
    heal_locks: bool = True,
    dry_run: bool = False,
    run_cmd: Callable[..., Any] | None = None,
    _skip_registry_check: bool = False,
) -> dict[str, Any]:
    """Recycle a clean retired linked worktree directly into the speculative warm pool.

    Hard invariants:
    - NEVER recycles a dirty worktree or an active-leased worktree.
    - Resets cleanly to ``origin/main`` (or ``main`` ref) detached HEAD.
    - Only heals stale git locks via ``heal_stale_worktree_locks`` (dead PID or expired mtime).
    """
    t0 = time.perf_counter()
    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    wt = Path(_checked_path(worktree_path)).expanduser()
    resolved_ops = _resolve_ops_dir(resolved_root, ops_dir)
    prewarm_reg_path = resolved_ops / PREWARM_REGISTRY_FILENAME

    def _result(ok: bool, recycled: bool, reason: str = "", **extra: Any) -> dict[str, Any]:
        return {
            "ok": ok,
            "recycled": recycled,
            "reason": reason,
            "worktree_path": str(wt),
            "pool_path": str(prewarm_reg_path),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            **extra,
        }

    if is_reparse_point(wt) or not wt.is_dir():
        return _result(False, False, "missing_or_redirected_worktree")
    wt = wt.resolve()
    if wt == resolved_root or not (wt / ".git").exists():
        return _result(False, False, "unsafe_worktree_path")

    wt_key = _norm_worktree_key(wt)
    active_wt_keys = {_norm_worktree_key(p) for p in active_worktrees if str(p).strip()}
    if wt_key in active_wt_keys:
        return _result(True, False, "active_leased")

    active_cid_set = {str(c).strip() for c in active_cids if str(c).strip()}
    clean_retired_cid = str(retired_cid or "").strip()
    if clean_retired_cid and clean_retired_cid in active_cid_set:
        return _result(True, False, "active_leased", owner_cid=clean_retired_cid)

    if not _skip_registry_check:
        reg_path = _registry_path(resolved_root, ops_dir)
        if reg_path.is_file():
            try:
                registry = _read_registry(reg_path)
            except (OSError, ValueError) as exc:
                return _result(False, False, "registry_unreadable", error=str(exc))
            for entry in registry.get("entries") or ():
                entry_wt = str(entry.get("worktree_path") or "").strip()
                if not entry_wt or _norm_worktree_key(entry_wt) != wt_key:
                    continue
                owner_cid = str(entry.get("conversation_id") or "").strip()
                if owner_cid and (owner_cid != clean_retired_cid or owner_cid in active_cid_set):
                    return _result(True, False, "active_leased", owner_cid=owner_cid)

    locks_healed = 0
    if heal_locks and not dry_run:
        try:
            from fractalpus.bus_cells.worktree_lock_healer import (
                heal_stale_worktree_locks,
            )

            heal_receipt = heal_stale_worktree_locks(wt, dry_run=False)
            locks_healed = len(heal_receipt.get("healed_locks") or ())
        except (ImportError, OSError, ValueError, RuntimeError):
            locks_healed = 0

    rc, out, err = _run_command(
        ["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"],
        run_cmd=run_cmd,
    )
    if rc != 0:
        return _result(False, False, "status_check_failed", stderr=(err or out).strip())
    if out.strip():
        return _result(True, False, "dirty_worktree")

    candidates: list[str] = []
    for ref in (str(base_ref or "origin/main").strip(), "origin/main", "main", "HEAD"):
        if ref and ref not in candidates:
            candidates.append(ref)
    resolved_ref = ""
    last_err = ""
    for ref in candidates:
        rc, out, err = _run_command(
            ["git", "-C", str(wt), "checkout", "--detach", ref],
            run_cmd=run_cmd,
        )
        if rc == 0:
            resolved_ref = ref
            break
        last_err = (err or out).strip()
    if not resolved_ref:
        return _result(
            False,
            False,
            "checkout_detach_failed",
            base_ref=str(base_ref or "origin/main"),
            stderr=last_err,
        )

    sid = str(slot_id or "").strip() or f"recycled-{uuid.uuid4().hex[:12]}"
    if dry_run:
        return _result(
            True,
            False,
            "dry_run",
            would_recycle=True,
            slot_id=sid,
            base_ref=resolved_ref,
            locks_healed=locks_healed,
        )

    now_iso = _utc_now_iso()
    prewarm_reg_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(prewarm_reg_path, stale_s=-1):
        try:
            raw_pool = json.loads(prewarm_reg_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw_pool = {"schema_version": SCHEMA_VERSION, "slots": []}
        if not isinstance(raw_pool, dict) or not isinstance(raw_pool.get("slots"), list):
            raise TypeError(f"Malformed prewarm pool registry: {prewarm_reg_path}")

        slots: list[dict[str, Any]] = raw_pool["slots"]
        existing = next(
            (
                item
                for item in slots
                if isinstance(item, dict)
                and item.get("worktree_path")
                and _norm_worktree_key(item["worktree_path"]) == wt_key
            ),
            None,
        )
        if existing is not None:
            sid = str(existing.get("slot_id") or sid)
            existing.update(
                slot_id=sid,
                worktree_path=str(wt),
                base_ref=resolved_ref,
                created_utc=now_iso,
                recycled_utc=now_iso,
                status="available",
                recycled=True,
            )
        else:
            slots.append(
                {
                    "slot_id": sid,
                    "worktree_path": str(wt),
                    "base_ref": resolved_ref,
                    "created_utc": now_iso,
                    "recycled_utc": now_iso,
                    "status": "available",
                    "recycled": True,
                }
            )
        atomic_write_json(prewarm_reg_path, raw_pool)

    return _result(
        True,
        True,
        "recycled",
        slot_id=sid,
        base_ref=resolved_ref,
        locks_healed=locks_healed,
        recycled_utc=now_iso,
    )


def cleanup_retired_lanes(
    repo_root: str | Path,
    *,
    retired_cids: Sequence[str] = (),
    slots: Sequence[str] = (),
    cards: Sequence[Mapping[str, Any]] = (),
    ops_dir: str | Path | None = None,
    dry_run: bool = False,
    recycle_to_pool: bool = False,
    base_ref: str = "origin/main",
    run_cmd: Callable[..., Any] | None = None,
    record_telemetry: bool = True,
) -> dict[str, Any]:
    """Only explicit retiring IDs authorize cleanup. Slots and cards are descriptive."""
    resolved_root = Path(_checked_path(repo_root)).expanduser().resolve()
    reg_path = _registry_path(resolved_root, ops_dir)
    cid_set = {cid.strip() for cid in retired_cids if cid and cid.strip()}
    removed_worktrees: list[str] = []
    recycled_worktrees: list[dict[str, Any]] = []
    skipped_worktrees: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    blood_cache_pruned = False
    blood_prune_reason = "blood_unused"

    if cid_set and reg_path.is_file():
        with file_lock(reg_path, stale_s=-1):
            registry = _read_registry(reg_path)
            entries = registry["entries"]
            for entry in list(entries):
                cid = entry.get("conversation_id")
                if not cid or cid not in cid_set:
                    continue
                raw = str(entry.get("worktree_path", ""))
                try:
                    if any(
                        other is not entry and (
                            other.get("conversation_id") == cid
                            or Path(other.get("worktree_path", "")) == Path(raw)
                            or other.get("blood_db_path") == entry.get("blood_db_path")
                        )
                        for other in entries
                    ):
                        raise ValueError("Ambiguous worktree owner")
                    wt, db = _owned_paths(resolved_root, entry)
                    rc, out, err = _run_command(
                        ["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"],
                        run_cmd=run_cmd,
                    )
                    porcelain = parse_porcelain_s0(out, repo_root=resolved_root) if rc == 0 else None
                    safety = classify_worktree_s0(
                        path=str(wt),
                        is_dirty=bool(porcelain["dirty"]) if porcelain is not None else True,
                        is_active_pool=False,
                        has_ambiguity=(rc != 0),
                        age_hours=999999.0,
                        stale_hours=0.0,
                        repo_root=resolved_root,
                    )
                    if rc or not safety["safe_to_prune"]:
                        reason = (
                            "status_check_failed"
                            if rc
                            else ("dirty_worktree" if porcelain and porcelain["dirty"] else "protected_worktree")
                        )
                        skipped_worktrees.append(
                            {
                                "path": raw,
                                "reason": reason,
                                "reasons": safety["reasons"],
                                "stderr": err,
                            }
                        )
                        continue
                    if dry_run:
                        removed_worktrees.append(raw)
                        continue

                    # Status may have taken time. Recheck the pinned directory before removal/recycling.
                    _owned_paths(resolved_root, entry)
                    if recycle_to_pool:
                        recycle_res = recycle_worktree_to_pool(
                            resolved_root,
                            wt,
                            base_ref=base_ref,
                            ops_dir=ops_dir,
                            retired_cid=cid,
                            dry_run=dry_run,
                            run_cmd=run_cmd,
                            _skip_registry_check=True,
                        )
                        if recycle_res.get("recycled"):
                            recycled_worktrees.append(recycle_res)
                            entries.remove(entry)
                            continue
                        if not recycle_res.get("ok"):
                            errors.append({"action": "recycle_worktree", "path": raw, **recycle_res})
                        skipped_worktrees.append(
                            {
                                "path": raw,
                                "reason": str(recycle_res.get("reason") or "recycle_failed"),
                            }
                        )
                        continue
                    # Unlink any Windows NTFS ReparsePoint junctions / symlinks inside the
                    # worktree BEFORE calling `git worktree remove` so targets are never wiped.
                    unlink_reparse_points(wt)
                    remove_plan = build_worktree_remove_plan(resolved_root, worktree_path=wt)
                    rc, out, err = _run_command(
                        remove_plan.args,
                        run_cmd=run_cmd,
                    )
                except (OSError, RuntimeError, ValueError, TypeError) as exc:
                    skipped_worktrees.append(
                        {"path": raw, "reason": "unsafe_or_missing_path", "error": str(exc)}
                    )
                    continue
                if rc:
                    errors.append(
                        {
                            "action": "worktree_remove",
                            "path": raw,
                            "returncode": rc,
                            "stderr": (err or out).strip(),
                        }
                    )
                    skipped_worktrees.append({"path": raw, "reason": "worktree_remove_failed"})
                    continue

                removed_worktrees.append(raw)
                entries.remove(entry)
                # Git removes its own registration. Never prune other worktrees or caches.
                try:
                    if db.is_file():
                        if db.resolve(strict=True) != db or db.is_symlink():
                            raise ValueError("Redirected worker database")
                        db.unlink()
                        blood_cache_pruned = True
                        blood_prune_reason = "worker_db_removed"
                except (OSError, RuntimeError, ValueError) as exc:
                    errors.append({"action": "unlink_blood_db", "path": str(db), "error": str(exc)})

            if (removed_worktrees or recycled_worktrees) and not dry_run:
                atomic_write_json(reg_path, registry)

    if not dry_run and (_resolve_ops_dir(resolved_root, ops_dir) / PREWARM_REGISTRY_FILENAME).is_file():
        try:
            evict_stale_prewarmed_slots(
                resolved_root,
                ops_dir=ops_dir,
                dry_run=False,
                run_cmd=run_cmd,
            )
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            errors.append({"action": "evict_stale_prewarmed_slots", "error": str(exc)})

    pruned = bool(removed_worktrees) and not dry_run
    if record_telemetry and (removed_worktrees or blood_cache_pruned):
        _emit_capability_telemetry(
            resolved_root,
            execution_id=f"wtp-cleanup-{uuid.uuid4().hex[:12]}",
            provenance={
                "action": "cleanup",
                "dry_run": bool(dry_run),
                "removed_count": len(removed_worktrees),
                "skipped_count": len(skipped_worktrees),
                "pruned": pruned,
                "blood_cache_pruned": blood_cache_pruned,
                "blood_prune_reason": blood_prune_reason,
            },
        )

    return {
        "ok": len(errors) == 0,
        "dry_run": bool(dry_run),
        "removed_worktrees": removed_worktrees,
        "recycled_worktrees": recycled_worktrees,
        "skipped_worktrees": skipped_worktrees,
        "pruned": pruned,
        "blood_cache_pruned": blood_cache_pruned,
        "blood_prune_reason": blood_prune_reason,
        "errors": errors,
    }


def _cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(_checked_path(args.repo_root)).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    plan = resolve_worktree_pool_plan(
        repo_root,
        slot=args.slot or "default",
        worker_id=args.worker_id or "",
        default_pool_root=args.default_pool_root or None,
        headroom_gb=args.headroom_gb,
        record_telemetry=not bool(args.no_telemetry),
    )
    if not bool(args.no_telemetry):
        _emit_bus_decision_effect(
            action="cmd_plan",
            consumer_id="fractalpus.bus.worktree_pool.plan_caller",
            activation_mechanism="fractalpus/bus/worktree_pool.py:_cmd_plan",
            before=f"slot={plan['slot']}",
            after=f"volume={plan.get('selected_volume')},spilled_over={bool(plan.get('spilled_over'))}",
            receipt_id=f"wtp_plan:{plan['execution_id']}",
            effective=True,
            ops_dir=repo_root / ".ops",
            detail={
                "slot": plan["slot"],
                "worker_id": plan["worker_id"],
                "selected_volume": plan.get("selected_volume"),
                "spilled_over": bool(plan.get("spilled_over")),
            },
        )
    if args.json:
        print(json.dumps(plan, indent=2), flush=True)
    else:
        print(plan["brief_section"], flush=True)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(_checked_path(args.repo_root)).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    reg_path = _registry_path(repo_root, args.ops_dir or None)
    registry = _read_registry(reg_path)
    payload = {
        "repo_root": str(repo_root),
        "registry_path": str(reg_path),
        "schema_version": registry["schema_version"],
        "entry_count": len(registry["entries"]),
        "entries": registry["entries"],
    }
    _emit_bus_decision_effect(
        action="cmd_status",
        consumer_id="fractalpus.bus.worktree_pool.status_caller",
        activation_mechanism="fractalpus/bus/worktree_pool.py:_cmd_status",
        before="status_query",
        after=f"entry_count={payload['entry_count']}",
        receipt_id=f"wtp_status:{payload['entry_count']}",
        effective=bool(payload["entry_count"] > 0),
        ops_dir=_resolve_ops_dir(repo_root, args.ops_dir or None),
        detail={"entry_count": payload["entry_count"]},
    )
    if args.json:
        print(json.dumps(payload, indent=2), flush=True)
    else:
        print(
            f"worktree-pool status: {payload['entry_count']} registered entries ({reg_path})",
            flush=True,
        )
        for entry in payload["entries"]:
            print(
                f"  - slot={entry.get('slot')} cid={entry.get('conversation_id')} path={entry.get('worktree_path')}",
                flush=True,
            )
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    repo_root = Path(_checked_path(args.repo_root)).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    result = cleanup_retired_lanes(
        repo_root,
        retired_cids=args.cid or (),
        slots=args.slot or (),
        ops_dir=args.ops_dir or None,
        dry_run=bool(args.dry_run),
        record_telemetry=not bool(args.no_telemetry),
    )
    if not bool(args.no_telemetry):
        _emit_bus_decision_effect(
            action="cmd_cleanup",
            consumer_id="fractalpus.bus.worktree_pool.cleanup_caller",
            activation_mechanism="fractalpus/bus/worktree_pool.py:_cmd_cleanup",
            before=f"dry_run={bool(args.dry_run)},cids={len(args.cid or ())}",
            after=(
                f"ok={result['ok']},removed={len(result['removed_worktrees'])},"
                f"pruned={result['pruned']},blood_cache_pruned={result['blood_cache_pruned']}"
            ),
            receipt_id=f"wtp_cleanup:{len(result['removed_worktrees'])}:{int(bool(result['pruned']))}",
            effective=bool(result["pruned"] or result["blood_cache_pruned"]),
            ops_dir=_resolve_ops_dir(repo_root, args.ops_dir or None),
            detail={
                "dry_run": bool(args.dry_run),
                "removed_count": len(result["removed_worktrees"]),
                "skipped_count": len(result["skipped_worktrees"]),
                "pruned": bool(result["pruned"]),
                "blood_cache_pruned": bool(result["blood_cache_pruned"]),
                "error_count": len(result["errors"]),
            },
        )
    if args.json:
        print(json.dumps(result, indent=2), flush=True)
    else:
        print(
            f"worktree-pool cleanup: ok={result['ok']} removed={len(result['removed_worktrees'])} "
            f"skipped={len(result['skipped_worktrees'])} pruned={result['pruned']} "
            f"blood_cache_pruned={result['blood_cache_pruned']}",
            flush=True,
        )
    return 0 if result["ok"] else 1


def _dispatch_worktree_pool(args: argparse.Namespace) -> int:
    emit = not bool(getattr(args, "no_telemetry", False))
    eff_ops_dir: Path | None = None
    if emit:
        try:
            repo_root_raw = getattr(args, "repo_root", "") or ""
            eff_ops_dir = (
                (Path(_checked_path(repo_root_raw)).expanduser().resolve() / ".ops")
                if repo_root_raw
                else (Path.cwd().resolve() / ".ops")
            )
        except Exception:
            eff_ops_dir = None

    handler = getattr(args, "pool_func", None)
    pool_action = getattr(args, "pool_action", "unknown")
    if callable(handler):
        rc = int(handler(args))
        if emit:
            _emit_bus_decision_effect(
                action="dispatch",
                consumer_id="fractalpus.bus.worktree_pool.dispatcher",
                activation_mechanism="fractalpus/bus/worktree_pool.py:_dispatch_worktree_pool",
                before=f"pool_action={pool_action}",
                after=f"rc={rc}",
                receipt_id=f"wtp_dispatch:{pool_action}:{rc}",
                effective=(rc == 0),
                ops_dir=eff_ops_dir,
                detail={"pool_action": str(getattr(args, "pool_action", "")), "rc": rc},
            )
        return rc
    if emit:
        _emit_bus_decision_effect(
            action="dispatch",
            consumer_id="fractalpus.bus.worktree_pool.dispatcher",
            activation_mechanism="fractalpus/bus/worktree_pool.py:_dispatch_worktree_pool",
            before=f"pool_action={pool_action}",
            after="rc=2,missing_handler",
            receipt_id=f"wtp_dispatch:{pool_action}:2",
            effective=False,
            ops_dir=eff_ops_dir,
            detail={"pool_action": str(getattr(args, "pool_action", "")), "rc": 2},
        )
    return 2


@register_bus_command(
    ("worktree-pool",),
    help="Multi-drive disk-aware ephemeral worktree & build-cache pool",
)
def register_worktree_pool_command(subparsers, org_bus_mod=None):
    """Register the ``worktree-pool`` bus subcommand and its subactions."""
    _ = org_bus_mod
    parser = subparsers.add_parser(
        "worktree-pool",
        allow_abbrev=False,
        help="Multi-drive disk-aware ephemeral worktree & build-cache pool",
    )
    actions = parser.add_subparsers(dest="pool_action", required=True)

    p_plan = actions.add_parser("plan", allow_abbrev=False)
    p_plan.add_argument("--repo-root", default="")
    p_plan.add_argument("--slot", default="default")
    p_plan.add_argument("--worker-id", default="")
    p_plan.add_argument("--headroom-gb", type=float, default=None)
    p_plan.add_argument("--default-pool-root", default="")
    p_plan.add_argument("--json", action="store_true")
    p_plan.add_argument("--no-telemetry", action="store_true")
    p_plan.set_defaults(pool_func=_cmd_plan)

    p_status = actions.add_parser("status", allow_abbrev=False)
    p_status.add_argument("--repo-root", default="")
    p_status.add_argument("--ops-dir", default="")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(pool_func=_cmd_status)

    p_cleanup = actions.add_parser("cleanup", allow_abbrev=False)
    p_cleanup.add_argument("--repo-root", default="")
    p_cleanup.add_argument("--ops-dir", default="")
    p_cleanup.add_argument("--cid", action="append", default=[], help="Registered conversation to retire")
    p_cleanup.add_argument("--slot", action="append", default=[], help="Descriptive only, never selects a target")
    p_cleanup.add_argument("--dry-run", action="store_true")
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.add_argument("--no-telemetry", action="store_true")
    p_cleanup.set_defaults(pool_func=_cmd_cleanup)

    parser.set_defaults(func=_dispatch_worktree_pool)
