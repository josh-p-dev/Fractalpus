"""Supervisor cell: cards."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from collections.abc import Callable
from typing import Any

from fractalpus.storage_io import atomic_write_bytes
from fractalpus.supervisor.common import (
    TERMINAL_SHIFT_STATUSES,
    _atomic_write_json,
    _bus_io_canonical_path_key,
    _card_file_lock,
    _emit_supervisor_decision_effect,
    _import_config_loader,
    _is_nonempty_str,
    _normalize_bus_level,
    _read_json_dict_quiet,
    _resolve_path_against,
    _safe_dict,
    _safe_list,
    _utc_now_iso,
    format_supervisor_summary,
    is_retired_entry,
)
from fractalpus.supervisor.liveness import (
    _default_check_done_minimal,
)

_DEAD_CONV_STATES = frozenset({
    "",
    "MISSING",
    "NOT_FOUND",
    "ARCHIVED",
    "DELETED",
    "ERROR",
    "CLOSED",
    "STOPPED",
    "TERMINATED",
    "UNKNOWN",
})


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    resolve_primary_repo_root_fn: Callable[[pathlib.Path], pathlib.Path | None] | None = None,
    resolve_shifts_dir_fn: Callable[[pathlib.Path | None], pathlib.Path | None] | None = None,
) -> pathlib.Path | None:
    manifest_d = _safe_dict(manifest)
    raw_shifts_dir = str(shifts_dir or manifest_d.get("shifts_dir") or "").strip()
    repo_root_hint = str(repo_root or manifest_d.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        return _resolve_path_against(raw_shifts_dir, ws_hint)
    primary_root = (
        resolve_primary_repo_root_fn(ws_hint if ws_hint is not None else pathlib.Path.cwd())
        if resolve_primary_repo_root_fn is not None
        else None
    )
    effective_hint = primary_root if primary_root is not None else ws_hint
    try:
        config_loader = _import_config_loader()
        paths_cfg = config_loader.resolve_paths(effective_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return _resolve_path_against(sdir_cfg, effective_hint)
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (_resolve_path_against(raw_ops, effective_hint) / "shifts").resolve()
    except Exception:  # noqa: BLE001, S110
        pass
    if resolve_shifts_dir_fn is not None:
        return resolve_shifts_dir_fn(effective_hint)
    try:
        import pcp_engine  # type: ignore

        return pcp_engine.resolve_shifts_dir(effective_hint)
    except Exception:  # noqa: BLE001
        return None


def _resolve_all_shifts_dirs_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
) -> list[pathlib.Path]:
    """Return deduplicated shift directories: explicit `shifts_dir`, configured `shifts_dir`, plus `<repo_root>/.ops/shifts`."""
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    candidates: list[pathlib.Path] = []
    repo_root_hint = str(repo_root or _safe_dict(manifest).get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    raw_shifts_dir = str(shifts_dir or _safe_dict(manifest).get("shifts_dir") or "").strip()
    resolved_explicit = _resolve_path_against(raw_shifts_dir, ws_hint) if raw_shifts_dir else None
    effective_shifts_dir = str(resolved_explicit) if resolved_explicit is not None else ""
    if resolved_explicit is not None:
        candidates.append(resolved_explicit)
    primary: pathlib.Path | None = None
    try:
        primary = rshifts(manifest, shifts_dir=effective_shifts_dir, repo_root=repo_root_hint)
    except TypeError:
        try:
            primary = rshifts(ws_root=ws_hint, explicit_shifts_dir=effective_shifts_dir or None)
        except Exception:  # noqa: BLE001
            primary = None
    except Exception:  # noqa: BLE001
        primary = None
    if primary is not None:
        candidates.append(primary)
    if repo_root_hint:
        ws_shifts = pathlib.Path(repo_root_hint) / ".ops" / "shifts"
        try:
            candidates.append(ws_shifts.resolve())
        except OSError:
            candidates.append(ws_shifts)
    deduped: list[pathlib.Path] = []
    seen_keys: set[str] = set()
    for cand in candidates:
        key = _norm_dedup_path_key(cand)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(cand)
    return deduped


def _norm_dedup_path_key(path: pathlib.Path) -> str:
    if _bus_io_canonical_path_key is not None:
        return _bus_io_canonical_path_key(path)
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


_SHIFT_CARD_LOOKUP_SUBDIRS: tuple[str, ...] = (
    "active",
    "",
    "archive",
    "archived",
    "retired",
)


def _direct_shift_card_candidates(sdir: pathlib.Path, cid: str) -> list[pathlib.Path]:
    """Return ordered O(1) direct candidate shift card paths for `cid` inside `sdir`."""
    filename = f"{cid}.json"
    return [
        sdir / sub / filename if sub else sdir / filename
        for sub in _SHIFT_CARD_LOOKUP_SUBDIRS
    ]


def _collect_deduped_card_paths(
    entry: dict[str, Any],
    cid: str,
    shifts_dir: pathlib.Path | None,
) -> list[tuple[pathlib.Path, bool]]:
    """Return deduplicated (resolved_path, explicit) candidate shift card paths for an entry."""
    raw_candidates: list[tuple[pathlib.Path, bool]] = []
    if _is_nonempty_str(entry.get("pcp_card_path")):
        raw_candidates.append((pathlib.Path(str(entry["pcp_card_path"])), True))
    if _is_nonempty_str(entry.get("output_dir")):
        raw_candidates.append((pathlib.Path(str(entry["output_dir"])) / "pcp_card.json", False))
    indices = entry.get("pcp_card_indices")
    if isinstance(indices, list):
        for idx_path in indices:
            if _is_nonempty_str(idx_path):
                raw_candidates.append((pathlib.Path(str(idx_path)), True))
    if shifts_dir is not None and cid:
        for cand in _direct_shift_card_candidates(shifts_dir, cid):
            raw_candidates.append((cand, False))

    deduped: list[tuple[pathlib.Path, bool]] = []
    seen_idx: dict[str, int] = {}
    for cand, explicit in raw_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        key = _norm_dedup_path_key(resolved)
        if key in seen_idx:
            if explicit and not deduped[seen_idx[key]][1]:
                deduped[seen_idx[key]] = (resolved, True)
            continue
        seen_idx[key] = len(deduped)
        deduped.append((resolved, explicit))
    return deduped


def _format_rebind_notice(
    *,
    slot: str,
    old_parent_cid: str,
    new_parent_cid: str,
    manifest_path: pathlib.Path | None,
) -> str:
    old_part = f"`{old_parent_cid}`" if old_parent_cid else "(unset)"
    slot_part = f" for slot `{slot}`" if slot else ""
    manifest_part = f"manifest: `{manifest_path}`" if manifest_path is not None else "auto-discovered"
    return (
        f"[L0 REBIND — DO NOT REPLY]\n"
        f"Your parent conversation{slot_part} has rotated from {old_part} to `{new_parent_cid}` "
        f"({manifest_part}).\n"
        f"Update your reply target to `{new_parent_cid}` for all future `send_message` handoffs and closeout reports. "
        f"Do NOT reply to this notice."
    )


def _notify_child_rebind(
    cid: str,
    old_parent_cid: str,
    new_parent_cid: str,
    slot: str,
    manifest_path: pathlib.Path | None,
    *,
    send_msg_fn: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if send_msg_fn is None:
        raise RuntimeError("send_msg_fn is required to notify child conversations.")
    text = _format_rebind_notice(
        slot=slot,
        old_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        manifest_path=manifest_path,
    )
    return send_msg_fn(cid, text)


def _card_cid(rec: dict[str, Any] | None) -> str:
    """Return normalized conversation ID from `conversation_id` or legacy `cid`."""
    if not isinstance(rec, dict):
        return ""
    return str(rec.get("conversation_id") or rec.get("cid") or "").strip()


def _card_parent_cid(rec: dict[str, Any] | None) -> str:
    """Return normalized parent conversation ID from `parent_conversation_id` or legacy `parent_cid`."""
    if not isinstance(rec, dict):
        return ""
    return str(rec.get("parent_conversation_id") or rec.get("parent_cid") or "").strip()


def _is_ephemeral_staging_path(raw_path: pathlib.Path | str) -> bool:
    """Return True when a path points inside an ephemeral `fractalpus_rebind_stage_*` temp dir."""
    try:
        parts = pathlib.Path(raw_path).parts
    except Exception:  # noqa: BLE001
        return False
    return any(part.startswith("fractalpus_rebind_stage_") for part in parts)


def _build_manifest_entry_from_card(card: dict[str, Any], cid: str, card_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Extract a clean manifest conversation entry from a shift card."""
    keep_keys = (
        "slot",
        "title",
        "conversation_id",
        "parent_conversation_id",
        "output_dir",
        "done_sentinel",
        "deliverable_path",
        "pcp_level",
        "pcp_role",
        "level",
        "role",
        "composable_role",
        "pcp_card_path",
        "pcp_card_indices",
        "requested_model",
        "effective_model_arg",
        "model",
        "status",
        "tags",
        "gh_epic",
        "gh_issue",
        "owned_globs",
        "archived",
        "retired_utc",
    )
    entry: dict[str, Any] = {}
    for k in keep_keys:
        if k in card and card[k] is not None:
            entry[k] = card[k]
    entry["conversation_id"] = cid
    parent_val = _card_parent_cid(card)
    if parent_val and not _is_nonempty_str(entry.get("parent_conversation_id")):
        entry["parent_conversation_id"] = parent_val
    if (
        card_path is not None
        and not _is_ephemeral_staging_path(card_path)
        and not _is_nonempty_str(entry.get("pcp_card_path"))
    ):
        entry["pcp_card_path"] = str(card_path)
    return entry


def _is_l0_record(
    entry: dict[str, Any],
    card: dict[str, Any] | None = None,
    *,
    normalize_bus_level_fn: Callable[..., str] | None = None,
) -> bool:
    norm_fn = normalize_bus_level_fn or _normalize_bus_level
    for src in (entry, card or {}):
        if not isinstance(src, dict):
            continue
        for k in ("pcp_level", "level"):
            raw = str(src.get(k) or "").strip()
            if not raw:
                continue
            try:
                if norm_fn(raw, default="") == "l0":
                    return True
            except ValueError:
                pass
    return False


def _is_live_conv_state(state: str) -> bool:
    s = str(state or "").strip().upper()
    return not (s in _DEAD_CONV_STATES or s.startswith(("ERR", "RUN_STATE_ERROR")))


def _discover_card_paths_for_cid(
    cid: str,
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
) -> list[tuple[pathlib.Path, dict[str, Any]]]:
    """Discover existing shift card `(path, dict)` pairs matching `cid`."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    manifest: dict[str, Any] = {}
    if str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = _read_json_dict_quiet(mp)
            if isinstance(loaded, dict):
                manifest = loaded

    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )

    queue: list[pathlib.Path] = []
    seen_keys: set[str] = set()

    def _enqueue(raw_path: pathlib.Path | str) -> None:
        if isinstance(raw_path, str):
            if not raw_path.strip():
                return
            p = pathlib.Path(raw_path)
        else:
            p = raw_path
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        key = os.path.normcase(str(resolved))
        if key not in seen_keys:
            seen_keys.add(key)
            queue.append(resolved)

    def _enqueue_derived_from_record(rec: dict[str, Any]) -> None:
        if _is_nonempty_str(rec.get("pcp_card_path")):
            _enqueue(str(rec["pcp_card_path"]))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if _is_nonempty_str(idx_path):
                    _enqueue(str(idx_path))
        if _is_nonempty_str(rec.get("output_dir")):
            _enqueue(pathlib.Path(str(rec["output_dir"])) / "pcp_card.json")
        if _is_nonempty_str(rec.get("done_sentinel")):
            _enqueue(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if _is_nonempty_str(rec.get("deliverable_path")):
            _enqueue(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")

    for sdir in all_shifts_dirs:
        if sdir is not None and sdir.is_dir():
            for cand in _direct_shift_card_candidates(sdir, clean_cid):
                _enqueue(cand)

    for entry in _safe_list(manifest.get("conversations")):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("conversation_id") or entry.get("cid") or "").strip() != clean_cid:
            continue
        for sdir in (all_shifts_dirs or [None]):
            for cand, _ in _collect_deduped_card_paths(entry, clean_cid, sdir):
                _enqueue(cand)
        _enqueue_derived_from_record(entry)

    found: list[tuple[pathlib.Path, dict[str, Any]]] = []
    idx = 0
    while idx < len(queue):
        cp = queue[idx]
        idx += 1
        if not cp.is_file():
            continue
        card = _read_json_dict_quiet(cp)
        if card is None:
            continue
        card_cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
        if card_cid and card_cid != clean_cid:
            continue
        _enqueue_derived_from_record(card)
        found.append((cp, card))

    return found


def _resolve_retirement_paths(
    manifest_path: str,
    *,
    repo_root: str,
    shifts_dir: str,
    manifest: dict[str, Any] | None = None,
) -> tuple[str, pathlib.Path | None]:
    """Anchor relative shifts and the canonical index to the nearest manifest owner."""
    meta = _safe_dict(manifest)
    root = str(repo_root or meta.get("repo_root") or "").strip()
    shifts = str(shifts_dir or meta.get("shifts_dir") or "").strip()
    if (not root or not shifts) and str(manifest_path or "").strip():
        mp = pathlib.Path(manifest_path).resolve()
        if mp.is_file():
            disk = _read_json_dict_quiet(mp) or {}
            root = root or str(disk.get("repo_root") or "").strip()
            shifts = shifts or str(disk.get("shifts_dir") or "").strip()
        if not root:
            # Stop at the first boundary even when it has no card for this CID.
            for parent in mp.parents:
                ops = parent / ".ops"
                if (parent / ".git").exists() or (ops / "fractalpus.json").is_file() or (ops / "shifts").is_dir():
                    root = str(parent)
                    break
    base = pathlib.Path(root) if root else None
    return root, _resolve_path_against(shifts, base) if shifts else None


def _stamp_retired_shift_cards(
    cid: str,
    *,
    archived: bool,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
    retired_by: str = "",
    retire_reason: str = "",
    status: str = "retired",
    drain_custodian_cid: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> list[str]:
    """Locate and atomically stamp all shift cards associated with `cid` as retired or draining."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        _emit_supervisor_decision_effect(
            module_name="cards",
            action="stamp_retired_shift_cards",
            consumer_id="supervisor.card_stamp_consumer",
            activation_mechanism="fractalpus.supervisor.cards:_stamp_retired_shift_cards",
            effective=False,
            before="empty_cid",
            after="updated:0",
            receipt_id="stamp:empty",
        )
        return []
    ts = now_utc or _utc_now_iso()
    write_json = atomic_write_json_fn or _atomic_write_json
    raw_repo, resolved_sdir_path = _resolve_retirement_paths(
        manifest_path, repo_root=repo_root, shifts_dir=shifts_dir
    )
    effective_sdir = str(resolved_sdir_path) if resolved_sdir_path is not None else ""

    card_pairs = _discover_card_paths_for_cid(
        clean_cid,
        shifts_dir=effective_sdir,
        repo_root=raw_repo,
        manifest_path=manifest_path,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
    )

    # Always guarantee canonical `active/<cid>.json`, `<cid>.json`, and archive/retired
    # candidates under `<shifts_dir>` and `<repo_root>/.ops/shifts` are stamped whenever
    # they exist on disk (prevents status vs bus status split-brain).
    seen_keys = {_norm_dedup_path_key(cp) for cp, _ in card_pairs}
    direct_candidates: list[pathlib.Path] = []
    if resolved_sdir_path is not None:
        direct_candidates.extend(_direct_shift_card_candidates(resolved_sdir_path, clean_cid))
    if raw_repo:
        direct_candidates.extend(
            _direct_shift_card_candidates(pathlib.Path(raw_repo) / ".ops" / "shifts", clean_cid)
        )
    for cand in direct_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        key = _norm_dedup_path_key(resolved)
        if key in seen_keys or not resolved.is_file():
            continue
        card = _read_json_dict_quiet(resolved)
        if card is None:
            continue
        card_cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
        if card_cid and card_cid != clean_cid:
            continue
        seen_keys.add(key)
        card_pairs.append((resolved, card))

    # A stale index link can point into a sibling or parent worktree. Only the
    # configured shifts directory may live outside the manifest's repository.
    if raw_repo and resolved_sdir_path is not None and manifest_path:
        owner = pathlib.Path(raw_repo).resolve()
        card_pairs = [
            (path, card) for path, card in card_pairs
            if path.is_relative_to(owner) or path.is_relative_to(resolved_sdir_path)
        ]

    updated_paths: list[str] = []
    for cp, card in card_pairs:
        with _card_file_lock(cp):
            latest_card = _read_json_dict_quiet(cp)
            base_card = latest_card if isinstance(latest_card, dict) else card
            updated_card = dict(base_card)
            if status == "draining":
                updated_card["status"] = "draining"
                updated_card["retired"] = False
                updated_card["active"] = True
                updated_card["draining_utc"] = ts
                if drain_custodian_cid:
                    updated_card["drain_custodian_cid"] = drain_custodian_cid
            else:
                updated_card["status"] = "retired"
                updated_card["retired"] = True
                updated_card["active"] = False
                updated_card["retired_utc"] = ts
                updated_card["archived"] = bool(archived) or bool(base_card.get("archived"))
            if retired_by:
                updated_card["retired_by"] = retired_by
            if retire_reason:
                updated_card["retire_reason"] = retire_reason
            updated_card["updated_utc"] = ts
            write_json(cp, updated_card)
        updated_paths.append(str(cp))
    _emit_supervisor_decision_effect(
        module_name="cards",
        action="stamp_retired_shift_cards",
        consumer_id="supervisor.card_stamp_consumer",
        activation_mechanism="fractalpus.supervisor.cards:_stamp_retired_shift_cards",
        effective=bool(updated_paths),
        before=f"cid:{clean_cid},status:{status}",
        after=f"updated:{len(updated_paths)},archived:{bool(archived)}",
        receipt_id=f"stamp:{clean_cid}:{status}",
    )
    return updated_paths


def prune_shift_cards(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    now_utc: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    is_retired_card_fn: Callable[[dict[str, Any]], bool] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Backfill `retired: true` and `active: false` on already-archived or `[SHIFT-ENDED]` shift cards."""
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    retired_fn = is_retired_card_fn or is_retired_entry
    write_json = atomic_write_json_fn or _atomic_write_json
    resolved_shifts_dir = rshifts({}, shifts_dir=shifts_dir, repo_root=repo_root)
    ts = now_utc or _utc_now_iso()
    pruned: list[str] = []
    scanned = 0
    if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
        try:
            card_files = sorted(resolved_shifts_dir.glob("*.json"))
        except OSError:
            card_files = []
        for cp in card_files:
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            scanned += 1
            should_retire = retired_fn(card)
            if not should_retire:
                continue
            already_stamped = (
                card.get("retired") is True
                and card.get("active") is False
                and str(card.get("status") or "").strip().lower() == "retired"
            )
            if already_stamped:
                continue
            if not dry_run:
                updated = dict(card)
                updated["retired"] = True
                updated["active"] = False
                updated["status"] = "retired"
                if not _is_nonempty_str(updated.get("retired_utc")):
                    updated["retired_utc"] = ts
                updated["updated_utc"] = ts
                write_json(cp, updated)
            pruned.append(str(cp))
    _emit_supervisor_decision_effect(
        module_name="cards",
        action="prune_shift_cards",
        consumer_id="supervisor.card_prune_consumer",
        activation_mechanism="fractalpus.supervisor.cards:prune_shift_cards",
        effective=False if dry_run else bool(len(pruned) > 0),
        provenance="dry_run" if dry_run else "live_execution",
        before=f"scanned:{scanned},dry_run:{bool(dry_run)}",
        after=f"pruned:{len(pruned)},dry_run:{bool(dry_run)}",
        receipt_id=f"prune:{resolved_shifts_dir.name if resolved_shifts_dir is not None else 'none'}",
    )
    return {
        "shifts_dir": str(resolved_shifts_dir) if resolved_shifts_dir is not None else "",
        "dry_run": bool(dry_run),
        "scanned": scanned,
        "pruned_count": len(pruned),
        "pruned": pruned,
    }


def cmd_prune_cards(args: argparse.Namespace, **deps: Any) -> int:
    report = prune_shift_cards(
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        **deps,
    )
    if bool(getattr(args, "summary", False)):
        print(format_supervisor_summary(report, command="prune-cards"), flush=True)
    else:
        print(json.dumps(report, indent=2), flush=True)
    return 0


def _extract_predecessor_cids(card: dict[str, Any]) -> set[str]:
    """Extract predecessor conversation IDs declared on a rotated shift card."""
    preds: set[str] = set()
    for key in ("predecessor_cid", "previous_shift_cid", "previous_cid", "rotated_from_cid"):
        val = str(card.get(key) or "").strip()
        if val:
            preds.add(val)
    for list_key in ("predecessor_cids", "previous_cids"):
        prev_list = card.get(list_key)
        if isinstance(prev_list, list):
            for item in prev_list:
                val = str(item or "").strip()
                if val:
                    preds.add(val)
    return preds


def _is_excluded_card_sidecar(cp: pathlib.Path) -> bool:
    """Return True for manifest or staleness sidecar files that are not shift cards."""
    name = cp.name.lower()
    return name == "manifest.json" or name.endswith(
        ("_manifest.json", ".staleness", ".staleness.json")
    )


def _discover_active_card_paths(sdir: pathlib.Path) -> list[pathlib.Path]:
    """Discover shift/PCP card JSON paths across active/, root, nested pcp_card.json, and sibling runs/."""
    discovered: list[pathlib.Path] = []
    seen_keys: set[str] = set()

    def _add(p: pathlib.Path) -> None:
        if not p.is_file() or _is_excluded_card_sidecar(p):
            return
        key = _norm_dedup_path_key(p)
        if key not in seen_keys:
            seen_keys.add(key)
            discovered.append(p)

    active_dir = sdir / "active"
    if active_dir.is_dir():
        try:
            for cp in sorted(active_dir.glob("*.json")):
                _add(cp)
        except OSError:
            pass

    if sdir.is_dir():
        try:
            for cp in sorted(sdir.glob("*.json")):
                _add(cp)
        except OSError:
            pass
        try:
            for cp in sorted(sdir.glob("*/pcp_card.json")):
                _add(cp)
        except OSError:
            pass

    runs_dir = sdir.parent / "runs"
    if runs_dir.is_dir():
        try:
            for cp in sorted(runs_dir.glob("*/pcp_card.json")):
                _add(cp)
        except OSError:
            pass

    return discovered


def _discover_active_manifest_paths(sdir: pathlib.Path) -> list[pathlib.Path]:
    """Discover active manifest JSON files under shifts/active/ or shifts/."""
    manifests: list[pathlib.Path] = []
    seen_keys: set[str] = set()
    for base in (sdir / "active", sdir):
        if not base.is_dir():
            continue
        for pattern in ("manifest.json", "*_manifest.json"):
            try:
                for mp in sorted(base.glob(pattern)):
                    if not mp.is_file():
                        continue
                    key = _norm_dedup_path_key(mp)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        manifests.append(mp)
            except OSError:
                continue
    return manifests


def _build_predecessor_to_successor_index(
    all_shifts_dirs: list[pathlib.Path],
) -> dict[str, list[str]]:
    """Build a reverse map `predecessor_cid -> [successor_cid, ...]` from shift cards."""
    index: dict[str, list[str]] = {}
    for sdir in all_shifts_dirs:
        if sdir is None or (not sdir.is_dir() and not (sdir.parent / "runs").is_dir()):
            continue
        for cp in _discover_active_card_paths(sdir):
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            card_cid = _card_cid(card)
            if not card_cid and cp.name.lower() != "pcp_card.json":
                card_cid = cp.stem.strip()
            if not card_cid:
                continue
            for pred_cid in sorted(_extract_predecessor_cids(card)):
                if pred_cid == card_cid:
                    continue
                bucket = index.setdefault(pred_cid, [])
                if card_cid not in bucket:
                    bucket.append(card_cid)
    return index


def _read_shift_index_card(cid: str, all_shifts_dirs: list[pathlib.Path]) -> dict[str, Any] | None:
    """Return the first readable O(1) shift card for `cid` (`active/` before root/archive), if any."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return None
    for sdir in all_shifts_dirs:
        if sdir is None or not sdir.is_dir():
            continue
        for cand in _direct_shift_card_candidates(sdir, clean_cid):
            card = _read_json_dict_quiet(cand)
            if card is not None:
                return card
    return None


def _is_card_inactive(
    card: dict[str, Any] | None,
    retired_fn: Callable[[dict[str, Any]], bool],
) -> bool:
    if not isinstance(card, dict):
        return True
    status = str(card.get("status") or "").strip().lower()
    return status in TERMINAL_SHIFT_STATUSES or bool(retired_fn(card))


def _card_recency_key(card: dict[str, Any] | None) -> str:
    if not isinstance(card, dict):
        return ""
    for k in ("updated_utc", "rebind_utc", "created_utc", "started_utc"):
        val = str(card.get(k) or "").strip()
        if val:
            return val
    return ""


def _lookup_successor_cid(
    cid: str,
    all_shifts_dirs: list[pathlib.Path],
) -> str:
    """Return immediate `successor_cid` from O(1) shift card paths (`active/` before root/archive) if present."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return ""
    for sdir in all_shifts_dirs:
        if sdir is None or not sdir.is_dir():
            continue
        for cand in _direct_shift_card_candidates(sdir, clean_cid):
            card = _read_json_dict_quiet(cand)
            if card is None:
                continue
            for key in ("successor_cid", "new_cid", "new_conversation_id"):
                succ = str(card.get(key) or "").strip()
                if succ and succ != clean_cid:
                    return succ
    return ""


def _is_successor_of_cid(
    candidate_cid: str,
    origin_cid: str,
    candidate_card: dict[str, Any],
    all_shifts_dirs: list[pathlib.Path],
    *,
    max_hops: int = 16,
) -> bool:
    """Return True when `candidate_cid` is a verified shift-rotation successor of `origin_cid`."""
    if not candidate_cid or not origin_cid or candidate_cid == origin_cid:
        return False
    # 1. Direct predecessor link on candidate card.
    if origin_cid in _extract_predecessor_cids(candidate_card):
        return True
    # 2. Forward chain via `<shifts_dir>/<cur>.json` `successor_cid`.
    cur = origin_cid
    visited: set[str] = {origin_cid}
    for _ in range(max_hops):
        nxt = _lookup_successor_cid(cur, all_shifts_dirs)
        if not nxt or nxt in visited:
            break
        if nxt == candidate_cid:
            return True
        visited.add(nxt)
        cur = nxt
    # 3. Backward chain via predecessor fields on intermediate `<shifts_dir>/<prev>.json`.
    queue: list[str] = sorted(_extract_predecessor_cids(candidate_card))
    seen_back: set[str] = {candidate_cid}
    hops = 0
    while queue and hops < max_hops:
        prev = queue.pop(0)
        if prev in seen_back:
            continue
        seen_back.add(prev)
        hops += 1
        if prev == origin_cid:
            return True
        pcard = _read_shift_index_card(prev, all_shifts_dirs)
        if pcard is not None:
            for older in _extract_predecessor_cids(pcard):
                if older not in seen_back:
                    queue.append(older)
    return False


def _resolve_rotated_successor_cid(
    entry: dict[str, Any],
    origin_cid: str,
    all_shifts_dirs: list[pathlib.Path],
    *,
    max_hops: int = 16,
    predecessor_index: dict[str, list[str]] | None = None,
    retired_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[str, set[str]]:
    """Follow verified shift-rotation chains from `origin_cid` to the latest successor CID.

    Returns `(effective_cid, superseded_predecessor_cids)`.
    """
    is_retired = retired_fn or is_retired_entry
    effective_cid = origin_cid
    superseded: set[str] = set()
    visited: set[str] = {origin_cid}
    rev_index = (
        predecessor_index
        if predecessor_index is not None
        else _build_predecessor_to_successor_index(all_shifts_dirs)
    )

    def _select_best_rev_candidate(candidates: list[str], seen: set[str]) -> str:
        if len(candidates) == 1:
            return candidates[0]

        def _branch_score(cand: str) -> tuple[int, str, str]:
            # Follow each candidate branch to its tip to prefer active successors over retired ones.
            cur = cand
            branch_seen = set(seen) | {cand}
            for _ in range(max_hops):
                nxt_s = _lookup_successor_cid(cur, all_shifts_dirs)
                if nxt_s and nxt_s not in branch_seen:
                    branch_seen.add(nxt_s)
                    cur = nxt_s
                    continue
                next_revs = [c for c in rev_index.get(cur, []) if c not in branch_seen]
                if len(next_revs) == 1:
                    branch_seen.add(next_revs[0])
                    cur = next_revs[0]
                    continue
                break
            tip_card = _read_shift_index_card(cur, all_shifts_dirs)
            active_flag = 1 if not _is_card_inactive(tip_card, is_retired) else 0
            return (active_flag, _card_recency_key(tip_card), cur)

        return max(candidates, key=_branch_score)

    # Check inline successor_cid on manifest entry first.
    for key in ("successor_cid", "new_cid", "new_conversation_id"):
        inline_succ = str(entry.get(key) or "").strip()
        if inline_succ and inline_succ not in visited:
            superseded.add(effective_cid)
            effective_cid = inline_succ
            visited.add(effective_cid)
            break

    for _ in range(max_hops):
        advanced = False
        # Step A: follow `<shifts_dir>/<effective_cid>.json` successor_cid pointer.
        nxt = _lookup_successor_cid(effective_cid, all_shifts_dirs)
        if nxt and nxt not in visited:
            superseded.add(effective_cid)
            effective_cid = nxt
            visited.add(effective_cid)
            advanced = True
            continue
        # Step B: inspect shared output_dir / pcp_card_path card for in-place Shift 2 overwrite.
        shared_paths: list[pathlib.Path] = []
        if _is_nonempty_str(entry.get("pcp_card_path")):
            shared_paths.append(pathlib.Path(str(entry["pcp_card_path"])))
        if _is_nonempty_str(entry.get("output_dir")):
            shared_paths.append(pathlib.Path(str(entry["output_dir"])) / "pcp_card.json")
        for sp in shared_paths:
            if not sp.is_file():
                continue
            scard = _read_json_dict_quiet(sp)
            if scard is None:
                continue
            scid = _card_cid(scard)
            if (
                scid
                and scid != effective_cid
                and scid not in visited
                and _is_successor_of_cid(scid, effective_cid, scard, all_shifts_dirs)
            ):
                superseded.add(effective_cid)
                effective_cid = scid
                visited.add(effective_cid)
                advanced = True
                break
        if advanced:
            continue
        # Step C: follow reverse `predecessor_cid` links on successor cards in `all_shifts_dirs`.
        rev_candidates = [c for c in rev_index.get(effective_cid, []) if c not in visited]
        if rev_candidates:
            nxt_rev = _select_best_rev_candidate(rev_candidates, visited)
            superseded.add(effective_cid)
            effective_cid = nxt_rev
            visited.add(effective_cid)
            advanced = True
            continue
        if not advanced:
            break

    return effective_cid, superseded


_STALE_PREDECESSOR_KEYS: tuple[str, ...] = (
    "retired",
    "retired_utc",
    "archived",
    "successor_cid",
    "new_cid",
    "new_conversation_id",
    "retired_by",
    "retire_reason",
)

_LIVE_SUCCESSOR_REFRESH_KEYS: tuple[str, ...] = (
    "title",
    "output_dir",
    "done_sentinel",
    "deliverable_path",
    "pcp_level",
    "pcp_role",
    "level",
    "role",
    "composable_role",
    "requested_model",
    "effective_model_arg",
    "model",
    "tags",
    "gh_epic",
    "gh_issue",
    "owned_globs",
    "project_id",
)


def _refresh_rotated_entry_from_live_cards(
    target: dict[str, Any],
    *,
    cid: str,
    rotated_from_cid: str,
    card_records: list[tuple[pathlib.Path, dict[str, Any]]],
    superseded_cids: set[str],
    durable_shifts_dirs: list[pathlib.Path] | None = None,
) -> None:
    """Clear stale predecessor retirement metadata and rebuild live fields from successor cards."""
    orig_card_dirs: list[pathlib.Path] = list(durable_shifts_dirs or [])
    orig_pcp_path = str(target.get("pcp_card_path") or "").strip()
    if orig_pcp_path and not _is_ephemeral_staging_path(orig_pcp_path):
        orig_card_dirs.append(pathlib.Path(orig_pcp_path).parent)
    orig_indices = target.get("pcp_card_indices")
    if isinstance(orig_indices, list):
        for idx_p in orig_indices:
            if _is_nonempty_str(idx_p) and not _is_ephemeral_staging_path(str(idx_p)):
                orig_card_dirs.append(pathlib.Path(str(idx_p)).parent)

    for stale_key in _STALE_PREDECESSOR_KEYS:
        target.pop(stale_key, None)
    target["conversation_id"] = cid
    target["previous_shift_cid"] = rotated_from_cid

    # Strip stale predecessor [SHIFT-ENDED] annotations/title before copying live card metadata.
    if isinstance(target.get("annotations"), dict):
        ann_title = str(target["annotations"].get("title") or "").strip()
        if "[SHIFT-ENDED]" in ann_title.upper():
            target.pop("annotations", None)
    cur_title = str(target.get("title") or "").strip()
    if "[SHIFT-ENDED]" in cur_title.upper():
        target.pop("title", None)

    live_status = ""
    for _, c_rec in card_records:
        cand_status = str(c_rec.get("status") or "").strip()
        if cand_status and cand_status.lower() not in TERMINAL_SHIFT_STATUSES:
            live_status = cand_status
            break
    target["status"] = live_status or "active"
    target["active"] = True

    if not _is_nonempty_str(target.get("slot")):
        for _, c_rec in card_records:
            if _is_nonempty_str(c_rec.get("slot")):
                target["slot"] = c_rec["slot"]
                break

    for k in _LIVE_SUCCESSOR_REFRESH_KEYS:
        for _, c_rec in card_records:
            if k in c_rec and c_rec[k] is not None:
                target[k] = c_rec[k]
                break

    # Rebuild pcp_card_path and filtered pcp_card_indices from live durable successor cards only.
    def _is_superseded_card_path(raw_p: str) -> bool:
        p = pathlib.Path(raw_p)
        if p.stem in superseded_cids:
            return True
        if p.is_file():
            c_data = _read_json_dict_quiet(p)
            if isinstance(c_data, dict):
                c_cid = _card_cid(c_data)
                if c_cid and c_cid in superseded_cids:
                    return True
        return False

    def _to_durable_card_path(raw_p: str) -> str:
        clean_p = str(raw_p or "").strip()
        if not clean_p:
            return ""
        if not _is_ephemeral_staging_path(clean_p):
            return clean_p
        # Translate staged `<staging_dir>/<cid>.json` back to a verified durable directory if known.
        fname = pathlib.Path(clean_p).name
        for ddir in orig_card_dirs:
            if _is_ephemeral_staging_path(ddir):
                continue
            cand = ddir / fname
            if cand.is_file():
                try:
                    return str(cand.resolve())
                except OSError:
                    return str(cand)
        return ""

    live_paths: list[str] = []
    seen_path_keys: set[str] = set()

    def _add_live_path(raw_p: str) -> None:
        durable_p = _to_durable_card_path(raw_p)
        if not durable_p or _is_superseded_card_path(durable_p):
            return
        key = _norm_dedup_path_key(pathlib.Path(durable_p))
        if key not in seen_path_keys:
            seen_path_keys.add(key)
            live_paths.append(durable_p)

    preferred_card_path = ""
    for cp, c_rec in card_records:
        c_path = _to_durable_card_path(str(c_rec.get("pcp_card_path") or "").strip())
        if c_path and not _is_superseded_card_path(c_path) and not preferred_card_path:
            preferred_card_path = c_path
        _add_live_path(str(cp))
        if c_path:
            _add_live_path(c_path)
        c_indices = c_rec.get("pcp_card_indices")
        if isinstance(c_indices, list):
            for idx_p in c_indices:
                if _is_nonempty_str(idx_p):
                    _add_live_path(str(idx_p))

    if preferred_card_path:
        target["pcp_card_path"] = preferred_card_path
    elif live_paths:
        target["pcp_card_path"] = live_paths[0]
    else:
        target.pop("pcp_card_path", None)

    if live_paths:
        target["pcp_card_indices"] = live_paths
    else:
        target.pop("pcp_card_indices", None)


def _linked_card_has_parent(
    card: dict[str, Any], cid: str, parent: str, index_path: pathlib.Path,
) -> bool:
    """Discover interrupted rebinds even if the index already has the new parent."""
    pending = [card]
    seen = {_norm_dedup_path_key(index_path)}
    while pending:
        for path, _ in _collect_deduped_card_paths(pending.pop(), cid, None):
            key = _norm_dedup_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            linked = _read_json_dict_quiet(path)
            if linked is None or _card_cid(linked) not in ("", cid):
                continue
            if _card_parent_cid(linked) == parent:
                return True
            pending.append(linked)
    return False


def rebind_children(
    *,
    manifest_path: str | pathlib.Path = "",
    new_parent_cid: str = "",
    from_parent_cid: str = "",
    out_manifest_path: str | pathlib.Path = "",
    dry_run: bool = False,
    no_notify: bool = False,
    only_live: bool = False,
    exclude_cids: list[str] | set[str] | None = None,
    shifts_dir: str = "",
    repo_root: str = "",
    slot: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    is_retired_card_fn: Callable[[dict[str, Any]], bool] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    get_conv_state_fn: Callable[[str], str] | None = None,
    send_msg_fn: Callable[[str, str], dict[str, Any]] | None = None,
    normalize_bus_level_fn: Callable[..., str] | None = None,
    resolve_project_id_fn: Callable[..., str] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
    staged_card_paths: dict[pathlib.Path, pathlib.Path] | None = None,
) -> tuple[dict[str, Any], int]:
    """Atomically rebind active child conversations and shift cards to a new parent CID."""
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    retired_fn = is_retired_card_fn or is_retired_entry
    done_fn = check_done_fn or _default_check_done_minimal
    state_fn = get_conv_state_fn or (lambda _cid: "UNKNOWN")
    write_json = atomic_write_json_fn or _atomic_write_json

    clean_new_parent = str(new_parent_cid or "").strip()
    if not clean_new_parent:
        _emit_supervisor_decision_effect(
            module_name="cards",
            action="rebind_children",
            consumer_id="supervisor.rebind_consumer",
            activation_mechanism="fractalpus.supervisor.cards:rebind_children",
            effective=False,
            before="empty_new_parent",
            after="rc:2",
            receipt_id="rebind:invalid_parent",
        )
        return {"action": "rebind", "error": "--parent-cid (or --to-parent) must be a non-empty string."}, 2

    clean_from_parent = str(from_parent_cid or "").strip()
    raw_manifest = str(manifest_path or "").strip()
    if not raw_manifest and not clean_from_parent:
        _emit_supervisor_decision_effect(
            module_name="cards",
            action="rebind_children",
            consumer_id="supervisor.rebind_consumer",
            activation_mechanism="fractalpus.supervisor.cards:rebind_children",
            effective=False,
            before="missing_manifest_and_from_parent",
            after="rc:2",
            receipt_id="rebind:missing_source",
        )
        return {"action": "rebind", "error": "Provide --manifest and/or --from-parent."}, 2

    mp: pathlib.Path | None = None
    manifest: dict[str, Any] = {"conversations": []}
    discovered_count = 0
    if raw_manifest:
        mp = pathlib.Path(raw_manifest).resolve()
        if not mp.is_file():
            _emit_supervisor_decision_effect(
                module_name="cards",
                action="rebind_children",
                consumer_id="supervisor.rebind_consumer",
                activation_mechanism="fractalpus.supervisor.cards:rebind_children",
                effective=False,
                before=f"manifest:{mp.name}",
                after="error:manifest_not_found,rc:2",
                receipt_id=f"rebind:{clean_new_parent}",
            )
            return {"action": "rebind", "error": f"Manifest not found: {mp}"}, 2
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            _emit_supervisor_decision_effect(
                module_name="cards",
                action="rebind_children",
                consumer_id="supervisor.rebind_consumer",
                activation_mechanism="fractalpus.supervisor.cards:rebind_children",
                effective=False,
                before=f"manifest:{mp.name}",
                after="error:manifest_read_failed,rc:2",
                receipt_id=f"rebind:{clean_new_parent}",
                crash_count=1,
            )
            return {"action": "rebind", "error": f"Failed to read manifest {mp}: {exc}"}, 2
        if not isinstance(manifest, dict) or not isinstance(manifest.get("conversations"), list):
            _emit_supervisor_decision_effect(
                module_name="cards",
                action="rebind_children",
                consumer_id="supervisor.rebind_consumer",
                activation_mechanism="fractalpus.supervisor.cards:rebind_children",
                effective=False,
                before=f"manifest:{mp.name}",
                after="error:invalid_manifest_shape,rc:2",
                receipt_id=f"rebind:{clean_new_parent}",
            )
            return {"action": "rebind", "error": f"Manifest must be a JSON object with a 'conversations' list: {mp}"}, 2

    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )
    durable_shifts_dirs: list[pathlib.Path] = [
        d for d in all_shifts_dirs if d is not None and not _is_ephemeral_staging_path(d)
    ]
    manifest_sdir_raw = str(manifest.get("shifts_dir") or "").strip()
    manifest_repo_raw = str(repo_root or manifest.get("repo_root") or "").strip()
    manifest_repo_hint = pathlib.Path(manifest_repo_raw) if manifest_repo_raw else None
    if manifest_sdir_raw:
        cand_ms = _resolve_path_against(manifest_sdir_raw, manifest_repo_hint)
        if not _is_ephemeral_staging_path(cand_ms):
            durable_shifts_dirs.append(cand_ms)
    if manifest_repo_hint is not None:
        durable_shifts_dirs.append(_resolve_path_against(".ops/shifts", manifest_repo_hint))

    old_manifest_parent = _card_parent_cid(manifest)
    slot_filter = str(slot or "").strip()

    if mp is not None:
        all_entries = [e for e in manifest["conversations"] if isinstance(e, dict)]
        if clean_from_parent:
            all_entries = [
                e for e in all_entries
                if (_card_parent_cid(e) or old_manifest_parent) == clean_from_parent
            ]
        if slot_filter:
            targets = [e for e in all_entries if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                _emit_supervisor_decision_effect(
                    module_name="cards",
                    action="rebind_children",
                    consumer_id="supervisor.rebind_consumer",
                    activation_mechanism="fractalpus.supervisor.cards:rebind_children",
                    effective=False,
                    before=f"slot:{slot_filter}",
                    after="error:slot_not_found,rc:2",
                    receipt_id=f"rebind:{clean_new_parent}",
                )
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found in manifest {mp}"}, 2
        else:
            targets = all_entries
        discovered_count = len(targets)
    else:
        targets = []
        targets_by_cid: dict[str, dict[str, Any]] = {}
        for sdir in all_shifts_dirs:
            if sdir is None:
                continue
            if not sdir.is_dir() and not (sdir.parent / "runs").is_dir():
                continue
            for cp in _discover_active_card_paths(sdir):
                card = _read_json_dict_quiet(cp)
                if card is None:
                    continue
                card_cid = _card_cid(card)
                if not card_cid and cp.name.lower() != "pcp_card.json":
                    card_cid = cp.stem.strip()
                if not card_cid:
                    continue
                parent = _card_parent_cid(card)
                if parent != clean_from_parent and not (
                    parent == clean_new_parent
                    and _linked_card_has_parent(card, card_cid, clean_from_parent, cp)
                ):
                    continue
                index_path = staged_card_paths.get(cp, cp) if staged_card_paths else cp
                if card_cid in targets_by_cid:
                    existing_target = targets_by_cid[card_cid]
                    idx_list = list(existing_target.get("pcp_card_indices") or [])
                    if str(index_path) not in idx_list:
                        idx_list.append(str(index_path))
                        existing_target["pcp_card_indices"] = idx_list
                    continue
                target = _build_manifest_entry_from_card(card, card_cid, index_path)
                target["parent_conversation_id"] = clean_from_parent
                targets_by_cid[card_cid] = target
                targets.append(target)

            for mpath in _discover_active_manifest_paths(sdir):
                mdata = _read_json_dict_quiet(mpath)
                if not isinstance(mdata, dict):
                    continue
                convs = mdata.get("conversations")
                if not isinstance(convs, list):
                    continue
                m_parent = _card_parent_cid(mdata)
                for m_entry in convs:
                    if not isinstance(m_entry, dict):
                        continue
                    e_cid = _card_cid(m_entry)
                    if not e_cid or e_cid in targets_by_cid:
                        continue
                    e_parent = _card_parent_cid(m_entry) or m_parent
                    if e_parent != clean_from_parent:
                        continue
                    target = dict(m_entry)
                    target["parent_conversation_id"] = clean_from_parent
                    targets_by_cid[e_cid] = target
                    targets.append(target)
        if slot_filter:
            targets = [e for e in targets if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                _emit_supervisor_decision_effect(
                    module_name="cards",
                    action="rebind_children",
                    consumer_id="supervisor.rebind_consumer",
                    activation_mechanism="fractalpus.supervisor.cards:rebind_children",
                    effective=False,
                    before=f"slot:{slot_filter},from:{clean_from_parent}",
                    after="error:slot_not_found,rc:2",
                    receipt_id=f"rebind:{clean_new_parent}",
                )
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found under parent {clean_from_parent!r}"}, 2
        discovered_count = len(targets)

    if clean_from_parent:
        old_parent_summary = clean_from_parent
    elif slot_filter and len(targets) == 1:
        old_parent_summary = _card_parent_cid(targets[0]) or old_manifest_parent
    else:
        old_parent_summary = old_manifest_parent

    raw_out_manifest = str(out_manifest_path or "").strip()
    out_mp: pathlib.Path | None = pathlib.Path(raw_out_manifest).resolve() if raw_out_manifest else None
    out_manifest_written = False

    now_utc = _utc_now_iso()
    rebound: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    surviving_entries: list[dict[str, Any]] = []
    would_notify: list[str] = []
    notify_errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    manifest_dirty = False
    had_card_write_error = False
    pending_notifications: list[tuple[dict[str, Any], str, str, str]] = []
    excluded_set = {str(x).strip() for x in (exclude_cids or []) if str(x).strip()}
    predecessor_index = _build_predecessor_to_successor_index(all_shifts_dirs)
    manifest_drop_ids: set[int] = set()
    missing_successor_entries: list[dict[str, Any]] = []

    # Phase 1: Resolve all target entries and group by resolved CID so live/direct entries
    # take precedence over rotated/stale duplicates and duplicate identities are consolidated.
    grouped_candidates: dict[str, list[tuple[int, dict[str, Any], str, str, set[str]]]] = {}
    group_order: list[str] = []
    for target_idx, entry in enumerate(targets):
        e_slot = str(entry.get("slot") or "").strip()
        raw_cid = _card_cid(entry)
        if not raw_cid:
            skipped.append({"slot": e_slot, "conversation_id": "", "reason": "unlaunched"})
            continue
        cid, superseded_cids = _resolve_rotated_successor_cid(
            entry,
            raw_cid,
            all_shifts_dirs,
            predecessor_index=predecessor_index,
            retired_fn=retired_fn,
        )
        rotated_from_cid = raw_cid if cid != raw_cid else ""
        if cid not in grouped_candidates:
            grouped_candidates[cid] = []
            group_order.append(cid)
        grouped_candidates[cid].append((target_idx, entry, raw_cid, rotated_from_cid, superseded_cids))

    def _candidate_priority(item: tuple[int, dict[str, Any], str, str, set[str]]) -> tuple[int, int, int]:
        t_idx, cand_entry, _raw, rot_from, _sup = item
        cand_inactive = 1 if _is_card_inactive(cand_entry, retired_fn) else 0
        return (0 if not rot_from else 1, cand_inactive, t_idx)

    for cid in group_order:
        candidates = sorted(grouped_candidates[cid], key=_candidate_priority)
        chosen_outcome: dict[str, Any] | None = None
        first_skip_rec: dict[str, Any] | None = None
        first_skip_warnings: list[str] = []

        for _t_idx, entry, raw_cid, rotated_from_cid, superseded_cids in candidates:
            e_slot = str(entry.get("slot") or "").strip()
            entry_warnings: list[str] = []

            if cid == clean_new_parent:
                if first_skip_rec is None:
                    first_skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": "self_loop"}
                continue

            if cid in excluded_set:
                if first_skip_rec is None:
                    first_skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": "excluded"}
                continue

            if _is_l0_record(entry, normalize_bus_level_fn=normalize_bus_level_fn):
                if first_skip_rec is None:
                    first_skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": "l0_peer"}
                continue

            if not rotated_from_cid and _is_card_inactive(entry, retired_fn):
                if first_skip_rec is None:
                    first_skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": "inactive_status"}
                continue

            raw_dp = str(entry.get("done_sentinel") or "").strip()
            if not raw_dp and entry.get("output_dir"):
                raw_dp = str(pathlib.Path(str(entry["output_dir"])) / "DONE.json")
            if raw_dp:
                dp = pathlib.Path(raw_dp)
                if dp.is_file():
                    done_ok, _ = done_fn(dp, expected_cid=cid, expected_slot=e_slot)
                    if done_ok:
                        if first_skip_rec is None:
                            first_skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": "done_sentinel"}
                        continue

            expected_old_parent = (
                clean_from_parent
                or _card_parent_cid(entry)
                or old_manifest_parent
            )
            if rotated_from_cid and not expected_old_parent:
                predecessor = _read_shift_index_card(rotated_from_cid, all_shifts_dirs)
                if _card_cid(predecessor) == rotated_from_cid:
                    expected_old_parent = _card_parent_cid(predecessor)

            card_candidates: list[tuple[pathlib.Path, bool]] = []
            seen_card_keys: set[str] = set()

            def _enqueue_card_candidate(
                raw_p: pathlib.Path,
                explicit: bool,
                _seen: set[str] = seen_card_keys,
                _cands: list[tuple[pathlib.Path, bool]] = card_candidates,
            ) -> None:
                try:
                    resolved_p = raw_p.resolve()
                except OSError:
                    resolved_p = raw_p
                if staged_card_paths:
                    resolved_p = staged_card_paths.get(resolved_p, resolved_p)
                key = _norm_dedup_path_key(resolved_p)
                if key not in _seen:
                    _seen.add(key)
                    _cands.append((resolved_p, explicit))

            for sdir in (all_shifts_dirs or [None]):
                for cand, explicit in _collect_deduped_card_paths(entry, cid, sdir):
                    _enqueue_card_candidate(cand, explicit)

            card_records: list[tuple[pathlib.Path, dict[str, Any]]] = []
            card_skip_reason = ""
            card_skip_extra: dict[str, Any] = {}
            cand_idx = 0
            while cand_idx < len(card_candidates):
                cp, explicit = card_candidates[cand_idx]
                cand_idx += 1
                if not cp.is_file():
                    if explicit and cp.stem not in superseded_cids:
                        entry_warnings.append(f"Missing shift card for {e_slot or cid}: {cp}")
                    continue
                card = _read_json_dict_quiet(cp)
                if card is None:
                    entry_warnings.append(f"Unreadable or non-object shift card for {e_slot or cid}: {cp}")
                    continue
                card_cid = _card_cid(card)
                if rotated_from_cid and not card_cid:
                    # A shared output path alone does not identify its current owner.
                    continue
                if card_cid and card_cid != cid:
                    if card_cid in superseded_cids:
                        # Superseded Shift 1 index card after following successor chain to live Shift 2.
                        continue
                    entry_warnings.append(
                        f"Skipping shift card with mismatched conversation_id ({card_cid!r} != {cid!r}): {cp}"
                    )
                    continue
                # Follow additional live card paths referenced by this successor card.
                if _is_nonempty_str(card.get("pcp_card_path")):
                    _enqueue_card_candidate(pathlib.Path(str(card["pcp_card_path"])), False)
                if _is_nonempty_str(card.get("output_dir")):
                    _enqueue_card_candidate(pathlib.Path(str(card["output_dir"])) / "pcp_card.json", False)
                c_indices = card.get("pcp_card_indices")
                if isinstance(c_indices, list):
                    for idx_p in c_indices:
                        if _is_nonempty_str(idx_p):
                            _enqueue_card_candidate(pathlib.Path(str(idx_p)), False)

                if _is_l0_record({}, card, normalize_bus_level_fn=normalize_bus_level_fn):
                    card_skip_reason = "l0_peer"
                    break
                if _is_card_inactive(card, retired_fn):
                    card_skip_reason = "card_retired"
                    break
                card_parent = _card_parent_cid(card)
                if (
                    card_parent
                    and expected_old_parent
                    and card_parent != expected_old_parent
                    and card_parent != clean_new_parent
                ):
                    card_skip_reason = "already_adopted"
                    card_skip_extra = {"current_parent_cid": card_parent}
                    break
                card_dp = str(card.get("done_sentinel") or "").strip()
                if not card_dp and _is_nonempty_str(card.get("output_dir")):
                    card_dp = str(pathlib.Path(str(card["output_dir"])) / "DONE.json")
                if card_dp and card_dp != raw_dp:
                    cdp = pathlib.Path(card_dp)
                    if cdp.is_file():
                        c_done_ok, _ = done_fn(cdp, expected_cid=cid, expected_slot=e_slot)
                        if c_done_ok:
                            card_skip_reason = "done_sentinel"
                            break
                card_records.append((cp, card))

            if not card_skip_reason and rotated_from_cid and not card_records:
                card_skip_reason = "missing_successor"
                missing_successor_entries.append(entry)
                entry_warnings.append(
                    f"Skipping rotated successor {cid!r} for {e_slot or raw_cid}: no verified live shift card found."
                )
            if not card_skip_reason and rotated_from_cid and not expected_old_parent:
                card_skip_reason = "unknown_predecessor_parent"

            if card_skip_reason:
                if first_skip_rec is None:
                    skip_rec = {"slot": e_slot, "conversation_id": cid, "reason": card_skip_reason}
                    skip_rec.update(card_skip_extra)
                    first_skip_rec = skip_rec
                    first_skip_warnings = list(entry_warnings)
                continue

            if only_live:
                live_state = state_fn(cid)
                if not _is_live_conv_state(live_state):
                    if first_skip_rec is None:
                        first_skip_rec = {
                            "slot": e_slot,
                            "conversation_id": cid,
                            "reason": "not_live",
                            "state": live_state,
                        }
                        first_skip_warnings = list(entry_warnings)
                    continue

            chosen_outcome = {
                "entry": entry,
                "e_slot": e_slot,
                "raw_cid": raw_cid,
                "rotated_from_cid": rotated_from_cid,
                "superseded_cids": superseded_cids,
                "card_records": card_records,
                "expected_old_parent": expected_old_parent,
                "entry_warnings": entry_warnings,
            }
            break

        if chosen_outcome is None:
            warnings.extend(first_skip_warnings)
            if first_skip_rec is not None:
                skipped.append(first_skip_rec)
            continue

        entry = chosen_outcome["entry"]
        e_slot = chosen_outcome["e_slot"]
        rotated_from_cid = chosen_outcome["rotated_from_cid"]
        superseded_cids = chosen_outcome["superseded_cids"]
        card_records = chosen_outcome["card_records"]
        warnings.extend(chosen_outcome["entry_warnings"])

        # Collect duplicate sibling entries in this resolved-CID group for consolidation.
        duplicate_siblings = [
            cand_entry for _, cand_entry, _, _, _ in candidates if cand_entry is not entry
        ]
        for dup_entry in duplicate_siblings:
            dup_slot = str(dup_entry.get("slot") or "").strip()
            skipped.append({"slot": dup_slot, "conversation_id": cid, "reason": "duplicate_resolved_cid"})

        if not e_slot:
            for _, c_rec in card_records:
                cand_slot = str(c_rec.get("slot") or "").strip()
                if cand_slot:
                    e_slot = cand_slot
                    break

        # Preserve linked card metadata on surviving entries for --out-manifest.
        surv_entry = dict(entry)
        if rotated_from_cid:
            _refresh_rotated_entry_from_live_cards(
                surv_entry,
                cid=cid,
                rotated_from_cid=rotated_from_cid,
                card_records=card_records,
                superseded_cids=superseded_cids,
                durable_shifts_dirs=durable_shifts_dirs,
            )
        for _, c_rec in card_records:
            for k in ("pcp_card_path", "pcp_card_indices", "output_dir", "done_sentinel", "deliverable_path", "requested_model", "effective_model_arg", "pcp_level", "pcp_role"):
                if k not in surv_entry and k in c_rec and c_rec[k] is not None:
                    val = c_rec[k]
                    if k == "pcp_card_path" and _is_ephemeral_staging_path(str(val)):
                        continue
                    if k == "pcp_card_indices" and isinstance(val, list):
                        val = [p for p in val if not _is_ephemeral_staging_path(str(p))]
                        if not val:
                            continue
                    surv_entry[k] = val

        entry_old_parent = _card_parent_cid(entry)
        entry_effective_old = chosen_outcome["expected_old_parent"]
        entry_needs_update = (
            (
                entry_old_parent != clean_new_parent
                or bool(rotated_from_cid)
                or bool(duplicate_siblings)
            )
            if mp is not None
            else False
        )
        cards_to_update = [
            (cp, card)
            for cp, card in card_records
            if _card_parent_cid(card) != clean_new_parent
            or (
                "parent_cid" in card
                and str(card.get("parent_cid") or "").strip() != clean_new_parent
            )
        ]

        if not entry_needs_update and not cards_to_update:
            surv_entry["parent_conversation_id"] = clean_new_parent
            unchanged.append({"slot": e_slot, "conversation_id": cid, "reason": "already_bound"})
            surviving_entries.append(surv_entry)
            continue

        only_pruning_duplicates = (
            entry_old_parent == clean_new_parent
            and not rotated_from_cid
            and not cards_to_update
            and bool(duplicate_siblings)
        )
        if only_pruning_duplicates:
            if not dry_run and mp is not None:
                manifest_dirty = True
                for dup_entry in duplicate_siblings:
                    manifest_drop_ids.add(id(dup_entry))
            surv_entry["parent_conversation_id"] = clean_new_parent
            unchanged.append({"slot": e_slot, "conversation_id": cid, "reason": "already_bound"})
            surviving_entries.append(surv_entry)
            continue

        if dry_run:
            rec = {
                "slot": e_slot,
                "conversation_id": cid,
                "cards_updated": [str(cp) for cp, _ in cards_to_update],
                "notified": False,
            }
            if rotated_from_cid:
                rec["previous_shift_cid"] = rotated_from_cid
            rebound.append(rec)
            surv_entry["parent_conversation_id"] = clean_new_parent
            surviving_entries.append(surv_entry)
            if not no_notify:
                would_notify.append(cid)
            continue

        # Persist shift card updates FIRST; commit manifest mutation and notification only
        # when all card writes for this entry succeed so partial failures stay retryable.
        written: list[tuple[pathlib.Path, bytes, dict[str, Any]]] = []
        for cp, card in cards_to_update:
            updated_card = dict(card)
            card_old_parent = _card_parent_cid(updated_card)
            if card_old_parent and card_old_parent != clean_new_parent:
                updated_card["previous_parent_conversation_id"] = card_old_parent
            updated_card["parent_conversation_id"] = clean_new_parent
            updated_card["parent_cid"] = clean_new_parent
            updated_card["rebind_utc"] = now_utc
            updated_card["updated_utc"] = now_utc
            try:
                original = cp.read_bytes()
                if json.loads(original.decode("utf-8-sig")) != card:
                    raise OSError("shift card changed during rebind")
                write_json(cp, updated_card)
                written.append((cp, original, updated_card))
            except Exception as exc:  # noqa: BLE001
                had_card_write_error = True
                warnings.append(f"Failed to update shift card {cp} for {e_slot or cid}: {exc}")
                for path, before, after in reversed(written):
                    try:
                        with _card_file_lock(path):
                            if _read_json_dict_quiet(path) != after:
                                raise OSError("shift card changed after rebind")
                            atomic_write_bytes(path, before)
                    except Exception as rollback_exc:  # noqa: BLE001
                        warnings.append(f"Failed to restore shift card {path}: {rollback_exc}")
                break

        if len(written) != len(cards_to_update):
            continue

        if entry_needs_update:
            if rotated_from_cid:
                _refresh_rotated_entry_from_live_cards(
                    entry,
                    cid=cid,
                    rotated_from_cid=rotated_from_cid,
                    card_records=card_records,
                    superseded_cids=superseded_cids,
                    durable_shifts_dirs=durable_shifts_dirs,
                )
            if entry_old_parent and entry_old_parent != clean_new_parent:
                entry["previous_parent_conversation_id"] = entry_old_parent
            elif entry_effective_old and entry_effective_old != clean_new_parent:
                entry["previous_parent_conversation_id"] = entry_effective_old
            entry["parent_conversation_id"] = clean_new_parent
            if "parent_cid" in entry:
                entry["parent_cid"] = clean_new_parent
            entry["rebind_utc"] = now_utc
            if mp is not None:
                manifest_dirty = True
                for dup_entry in duplicate_siblings:
                    manifest_drop_ids.add(id(dup_entry))

        surv_entry["parent_conversation_id"] = clean_new_parent
        if "parent_cid" in surv_entry:
            surv_entry["parent_cid"] = clean_new_parent
        surv_entry["rebind_utc"] = now_utc
        if entry_effective_old and entry_effective_old != clean_new_parent:
            surv_entry["previous_parent_conversation_id"] = entry_effective_old
        surviving_entries.append(surv_entry)

        rec = {
            "slot": e_slot,
            "conversation_id": cid,
            "cards_updated": [str(path) for path, _, _ in written],
            "notified": False,
        }
        if rotated_from_cid:
            rec["previous_shift_cid"] = rotated_from_cid
        rebound.append(rec)
        if not no_notify:
            pending_notifications.append((rec, cid, entry_effective_old, e_slot))

    if not dry_run:
        if mp is not None:
            if manifest_drop_ids:
                manifest["conversations"] = [
                    e for e in manifest["conversations"] if id(e) not in manifest_drop_ids
                ]
                manifest_dirty = True
            should_update_top = (
                not had_card_write_error
                and not slot_filter
                and old_manifest_parent != clean_new_parent
                and (not clean_from_parent or old_manifest_parent == clean_from_parent)
            )
            if should_update_top:
                if old_manifest_parent:
                    for skipped_entry in missing_successor_entries:
                        if not _card_parent_cid(skipped_entry):
                            skipped_entry["parent_conversation_id"] = old_manifest_parent
                    manifest["previous_parent_conversation_id"] = old_manifest_parent
                manifest["parent_conversation_id"] = clean_new_parent
                if "parent_cid" in manifest:
                    manifest["parent_cid"] = clean_new_parent
                manifest["rebind_utc"] = now_utc
                manifest_dirty = True
            if manifest_dirty:
                write_json(mp, manifest)

        # A failed target must not replace its retry manifest with an empty export.
        if out_mp is not None and (not had_card_write_error or (surviving_entries and out_mp != mp)):
            proj_id = str(manifest.get("project_id") or "").strip()
            if not proj_id:
                for se in surviving_entries:
                    cand_pid = str(se.get("project_id") or "").strip()
                    if cand_pid:
                        proj_id = cand_pid
                        break
            if not proj_id and resolve_project_id_fn is not None:
                try:
                    cwd_hint = pathlib.Path(repo_root) if str(repo_root or "").strip() else None
                    proj_id = resolve_project_id_fn(manifest=manifest, cwd=cwd_hint)
                except Exception:  # noqa: BLE001
                    proj_id = ""
            out_obj = {
                "project_id": proj_id,
                "parent_conversation_id": clean_new_parent,
                "rebind_utc": now_utc,
                "conversations": surviving_entries,
            }
            write_json(out_mp, out_obj)
            out_manifest_written = True

        notify_manifest = mp if mp is not None else out_mp
        for rec, cid, eff_old, e_slot in pending_notifications:
            try:
                _notify_child_rebind(
                    cid,
                    eff_old,
                    clean_new_parent,
                    e_slot,
                    notify_manifest,
                    send_msg_fn=send_msg_fn,
                )
                rec["notified"] = True
            except Exception as exc:  # noqa: BLE001
                notify_errors.append({
                    "slot": e_slot,
                    "conversation_id": cid,
                    "error": str(exc),
                })

    result = {
        "action": "rebind",
        "manifest": str(mp) if mp is not None else "",
        "old_parent_cid": old_parent_summary,
        "new_parent_cid": clean_new_parent,
        "out_manifest": str(out_mp) if out_mp is not None else "",
        "out_manifest_written": out_manifest_written,
        "discovered_count": discovered_count,
        "dry_run": bool(dry_run),
        "no_notify": bool(no_notify),
        "rebound": rebound,
        "skipped": skipped,
        "unchanged": unchanged,
        "would_notify": would_notify,
        "notify_errors": notify_errors,
        "warnings": warnings,
    }
    exit_code = 1 if (notify_errors or had_card_write_error) else 0
    _emit_supervisor_decision_effect(
        module_name="cards",
        action="rebind_children",
        consumer_id="supervisor.rebind_consumer",
        activation_mechanism="fractalpus.supervisor.cards:rebind_children",
        effective=False if dry_run else bool(exit_code == 0),
        provenance="dry_run" if dry_run else "live_execution",
        before=f"from:{old_parent_summary or 'unknown'},discovered:{discovered_count}",
        after=f"to:{clean_new_parent},rebound:{len(rebound)},unchanged:{len(unchanged)},skipped:{len(skipped)},rc:{exit_code}",
        receipt_id=f"rebind:{clean_new_parent}",
        crash_count=1 if (notify_errors or had_card_write_error) else 0,
    )
    return result, exit_code


def cmd_rebind(args: argparse.Namespace, **deps: Any) -> int:
    to_parent = (
        str(getattr(args, "to_parent", "") or "").strip()
        or str(getattr(args, "parent_cid", "") or "").strip()
    )
    result, rc = rebind_children(
        manifest_path=str(getattr(args, "manifest", "") or ""),
        new_parent_cid=to_parent,
        from_parent_cid=str(getattr(args, "from_parent", "") or ""),
        out_manifest_path=str(getattr(args, "out_manifest", "") or ""),
        dry_run=bool(args.dry_run),
        no_notify=bool(args.no_notify),
        only_live=bool(getattr(args, "only_live", False)),
        exclude_cids=list(getattr(args, "exclude", None) or []),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
        **deps,
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    if bool(getattr(args, "summary", False)):
        print(format_supervisor_summary(result, command="rebind"), file=stream, flush=True)
    else:
        print(json.dumps(result, indent=2), file=stream, flush=True)
    return rc
