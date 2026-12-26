"""Bus command cell: worktree-pool (multi-drive disk-aware ephemeral worktree & cache pool)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any
import uuid

from fractalpus.bus import register_bus_command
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
    build_pool_paths,
    discover_local_volumes,
    select_best_volume,
)

__all__ = [
    "CARD_HINTS_PATH_ENV",
    "DEFAULT_SPILLOVER_HEADROOM_GB",
    "POOL_ROOT_OVERRIDE_ENV",
    "REGISTRY_FILENAME",
    "SCHEMA_VERSION",
    "SPILLOVER_HEADROOM_ENV",
    "VolumeInfo",
    "cleanup_retired_lanes",
    "discover_local_volumes",
    "format_pool_brief_section",
    "lookup_card_hint",
    "provision_ephemeral_worktree",
    "prune_card_hints",
    "register_card_hint",
    "register_pool_worktree",
    "register_worktree_pool_command",
    "resolve_card_hints_path",
    "resolve_worktree_pool_plan",
]

REGISTRY_FILENAME = "worktree_pool_registry.json"
_CAPABILITY_ID = "worktree_pool"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_ops_dir(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None and str(ops_dir).strip():
        return Path(ops_dir).expanduser().resolve()
    return Path(repo_root).expanduser().resolve() / ".ops"


def _registry_path(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    return _resolve_ops_dir(repo_root, ops_dir) / REGISTRY_FILENAME


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).expanduser().resolve())))


def _is_path_strictly_under(target: Path, parent: Path) -> bool:
    try:
        target_res = target.expanduser().resolve()
        parent_res = parent.expanduser().resolve()
    except OSError:
        return False
    if _norm_path(target_res) == _norm_path(parent_res):
        return False
    try:
        target_res.relative_to(parent_res)
        return True
    except ValueError:
        return False


def _read_registry(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    if not isinstance(data, dict):
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    entries = data.get("entries")
    if not isinstance(entries, list):
        entries = []
    return {
        "schema_version": str(data.get("schema_version") or SCHEMA_VERSION),
        "entries": [dict(item) for item in entries if isinstance(item, Mapping)],
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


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
    except Exception:
        return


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
    resolved_root = str(Path(repo_root).expanduser().resolve())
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
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically register an ephemeral pool worktree in ``<ops_dir>/worktree_pool_registry.json``."""
    reg_path = _registry_path(repo_root, ops_dir)
    registry = _read_registry(reg_path)
    entries: list[dict[str, Any]] = registry["entries"]

    wt_str = str(Path(worktree_path).expanduser().resolve())
    wt_norm = _norm_path(wt_str)
    entry: dict[str, Any] = {
        "slot": str(slot),
        "conversation_id": str(conversation_id),
        "worktree_path": wt_str,
        "branch": str(branch),
        "volume": str(volume),
        "cargo_target_dir": str(cargo_target_dir),
        "blood_cache_dir": str(blood_cache_dir),
        "blood_db_path": str(blood_db_path),
        "blood_used": bool(blood_used),
        "updated_utc": _utc_now_iso(),
    }

    updated = False
    for idx, existing in enumerate(entries):
        existing_wt = str(existing.get("worktree_path") or "").strip()
        if existing_wt and _norm_path(existing_wt) == wt_norm:
            entries[idx] = entry
            updated = True
            break
    if not updated:
        entries.append(entry)

    registry["schema_version"] = SCHEMA_VERSION
    registry["entries"] = entries
    _atomic_write_json(reg_path, registry)
    return entry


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
    run_cmd: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Resolve a pool plan, create the ephemeral git worktree, and register it."""
    resolved_root = Path(repo_root).expanduser().resolve()
    plan = resolve_worktree_pool_plan(
        resolved_root,
        slot=slot,
        worker_id=conversation_id or slot,
        headroom_gb=headroom_gb,
        volumes=volumes,
        env=env,
        record_telemetry=True,
    )

    wt_path = Path(str(plan["worktree_path"]))
    wt_path.parent.mkdir(parents=True, exist_ok=True)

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
        worktree_path=wt_path,
        branch=branch,
        volume=str(plan.get("selected_volume") or ""),
        cargo_target_dir=str(plan.get("shared_cargo_target_dir") or ""),
        blood_cache_dir=str(plan.get("blood_cache_dir") or ""),
        blood_db_path=str(plan.get("blood_db_path") or ""),
        blood_used=False,
        ops_dir=ops_dir,
    )

    return {
        "ok": True,
        "plan": plan,
        "entry": entry,
        "worktree_path": str(wt_path),
        "branch": str(branch),
    }


def _collect_cleanup_targets(
    entries: Sequence[Mapping[str, Any]],
    *,
    retired_cids: set[str],
    slots: set[str],
    cards: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition registry entries (plus card-supplied targets) into matched vs remaining."""
    card_cids: set[str] = set()
    card_slots: set[str] = set()
    card_wt_norms: set[str] = set()

    for card in cards:
        if not isinstance(card, Mapping):
            continue
        cid = str(card.get("conversation_id") or "").strip()
        if cid:
            card_cids.add(cid)
        card_slot = str(card.get("slot") or "").strip()
        if card_slot:
            card_slots.add(card_slot)
        wt_raw = str(card.get("worktree_path") or "").strip()
        if wt_raw:
            card_wt_norms.add(_norm_path(wt_raw))

    target_cids = retired_cids | card_cids
    target_slots = slots | card_slots

    matched: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    seen_norms: set[str] = set()

    for raw_entry in entries:
        entry = dict(raw_entry)
        cid = str(entry.get("conversation_id") or "").strip()
        entry_slot = str(entry.get("slot") or "").strip()
        wt_raw = str(entry.get("worktree_path") or "").strip()
        wt_norm = _norm_path(wt_raw) if wt_raw else ""

        is_match = bool(
            (cid and cid in target_cids)
            or (entry_slot and entry_slot in target_slots)
            or (wt_norm and wt_norm in card_wt_norms)
        )
        if is_match:
            matched.append(entry)
            if wt_norm:
                seen_norms.add(wt_norm)
        else:
            remaining.append(entry)

    # Include any card-supplied worktrees not yet tracked in the registry.
    for card in cards:
        if not isinstance(card, Mapping):
            continue
        wt_raw = str(card.get("worktree_path") or "").strip()
        if not wt_raw:
            continue
        wt_norm = _norm_path(wt_raw)
        if wt_norm in seen_norms:
            continue
        seen_norms.add(wt_norm)
        matched.append(dict(card))

    return matched, remaining


def cleanup_retired_lanes(
    repo_root: str | Path,
    *,
    retired_cids: Sequence[str] = (),
    slots: Sequence[str] = (),
    cards: Sequence[Mapping[str, Any]] = (),
    ops_dir: str | Path | None = None,
    dry_run: bool = False,
    run_cmd: Callable[..., Any] | None = None,
    record_telemetry: bool = True,
) -> dict[str, Any]:
    """Safely remove clean retired ephemeral worktrees and prune isolated Blood caches."""
    resolved_root = Path(repo_root).expanduser().resolve()
    main_norm = _norm_path(resolved_root)
    reg_path = _registry_path(resolved_root, ops_dir)
    registry = _read_registry(reg_path)

    cid_set = {str(cid).strip() for cid in retired_cids if str(cid).strip()}
    slot_set = {str(s).strip() for s in slots if str(s).strip()}

    matched, remaining = _collect_cleanup_targets(
        registry["entries"],
        retired_cids=cid_set,
        slots=slot_set,
        cards=cards,
    )

    removed_worktrees: list[str] = []
    skipped_worktrees: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    pruned = False
    blood_cache_pruned = False
    blood_prune_reason = "blood_unused"
    should_prune_blood = False
    kept_after_failure: list[dict[str, Any]] = []

    for entry in matched:
        wt_raw = str(entry.get("worktree_path") or "").strip()
        blood_used = bool(entry.get("blood_used"))
        blood_cache_dir_raw = str(entry.get("blood_cache_dir") or "").strip()
        blood_db_raw = str(entry.get("blood_db_path") or "").strip()

        # Check and safely remove isolated worker Blood DB (only under <blood_cache_dir>/workers/).
        worker_db_existed = False
        if blood_db_raw and blood_cache_dir_raw:
            blood_db_path = Path(blood_db_raw)
            workers_root = Path(blood_cache_dir_raw) / "workers"
            if blood_db_path.exists() and _is_path_strictly_under(blood_db_path, workers_root):
                worker_db_existed = True
                if not dry_run:
                    try:
                        if blood_db_path.is_file() or blood_db_path.is_symlink():
                            blood_db_path.unlink()
                    except OSError as exc:
                        errors.append(
                            {
                                "action": "unlink_blood_db",
                                "path": str(blood_db_path),
                                "error": str(exc),
                            }
                        )
        if blood_used or worker_db_existed:
            should_prune_blood = True

        if not wt_raw:
            continue

        wt_path = Path(wt_raw).expanduser().resolve()
        wt_norm = _norm_path(wt_path)

        # Hard safety rail: never remove the main repository root.
        if wt_norm == main_norm:
            skipped_worktrees.append({"path": str(wt_path), "reason": "main_repo_root"})
            kept_after_failure.append(entry)
            continue

        if not wt_path.exists():
            skipped_worktrees.append({"path": str(wt_path), "reason": "missing_path"})
            continue

        # Refuse to remove dirty worktrees.
        s_rc, s_out, s_err = _run_command(
            ["git", "-C", str(wt_path), "status", "--porcelain"],
            run_cmd=run_cmd,
        )
        if s_rc != 0:
            skipped_worktrees.append(
                {
                    "path": str(wt_path),
                    "reason": "status_check_failed",
                    "stderr": (s_err or s_out).strip(),
                }
            )
            kept_after_failure.append(entry)
            continue
        if s_out.strip():
            skipped_worktrees.append({"path": str(wt_path), "reason": "dirty_worktree"})
            kept_after_failure.append(entry)
            continue

        if dry_run:
            removed_worktrees.append(str(wt_path))
            continue

        # Strictly `git worktree remove` without `--force` (never shutil.rmtree / rm -rf).
        r_rc, r_out, r_err = _run_command(
            ["git", "-C", str(resolved_root), "worktree", "remove", str(wt_path)],
            run_cmd=run_cmd,
        )
        if r_rc == 0:
            removed_worktrees.append(str(wt_path))
        else:
            errors.append(
                {
                    "action": "worktree_remove",
                    "path": str(wt_path),
                    "returncode": r_rc,
                    "stderr": (r_err or r_out).strip(),
                }
            )
            skipped_worktrees.append({"path": str(wt_path), "reason": "worktree_remove_failed"})
            kept_after_failure.append(entry)

    if not dry_run:
        p_rc, p_out, p_err = _run_command(
            ["git", "-C", str(resolved_root), "worktree", "prune"],
            run_cmd=run_cmd,
        )
        pruned = p_rc == 0
        if p_rc != 0:
            errors.append(
                {
                    "action": "worktree_prune",
                    "returncode": p_rc,
                    "stderr": (p_err or p_out).strip(),
                }
            )

    if should_prune_blood:
        if dry_run:
            blood_prune_reason = "dry_run"
        else:
            try:
                b_rc, b_out, b_err = _run_command(
                    ["blood", "cache", "prune"],
                    run_cmd=run_cmd,
                )
                if b_rc == 0:
                    blood_cache_pruned = True
                    blood_prune_reason = "pruned"
                else:
                    blood_prune_reason = f"blood_prune_failed_rc_{b_rc}"
                    errors.append(
                        {
                            "action": "blood_cache_prune",
                            "returncode": b_rc,
                            "stderr": (b_err or b_out).strip(),
                        }
                    )
            except FileNotFoundError:
                # Fail-open if `blood` CLI is not installed.
                blood_prune_reason = "blood_cli_missing"
            except OSError as exc:
                blood_prune_reason = "blood_cli_error"
                errors.append({"action": "blood_cache_prune", "error": str(exc)})

    if not dry_run and reg_path.is_file():
        updated_entries = remaining + kept_after_failure
        registry["schema_version"] = SCHEMA_VERSION
        registry["entries"] = updated_entries
        _atomic_write_json(reg_path, registry)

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
        "skipped_worktrees": skipped_worktrees,
        "pruned": pruned,
        "blood_cache_pruned": blood_cache_pruned,
        "blood_prune_reason": blood_prune_reason,
        "errors": errors,
    }


def _cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    plan = resolve_worktree_pool_plan(
        repo_root,
        slot=args.slot or "default",
        worker_id=args.worker_id or "",
        default_pool_root=args.default_pool_root or None,
        headroom_gb=args.headroom_gb,
        record_telemetry=not bool(args.no_telemetry),
    )
    if args.json:
        print(json.dumps(plan, indent=2), flush=True)
    else:
        print(plan["brief_section"], flush=True)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    reg_path = _registry_path(repo_root, args.ops_dir or None)
    registry = _read_registry(reg_path)
    payload = {
        "repo_root": str(repo_root),
        "registry_path": str(reg_path),
        "schema_version": registry["schema_version"],
        "entry_count": len(registry["entries"]),
        "entries": registry["entries"],
    }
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
    repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
    result = cleanup_retired_lanes(
        repo_root,
        retired_cids=args.cid or (),
        slots=args.slot or (),
        ops_dir=args.ops_dir or None,
        dry_run=bool(args.dry_run),
        record_telemetry=not bool(args.no_telemetry),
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
    handler = getattr(args, "pool_func", None)
    if callable(handler):
        return int(handler(args))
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
    p_cleanup.add_argument("--cid", action="append", default=[])
    p_cleanup.add_argument("--slot", action="append", default=[])
    p_cleanup.add_argument("--dry-run", action="store_true")
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.add_argument("--no-telemetry", action="store_true")
    p_cleanup.set_defaults(pool_func=_cmd_cleanup)

    parser.set_defaults(func=_dispatch_worktree_pool)
