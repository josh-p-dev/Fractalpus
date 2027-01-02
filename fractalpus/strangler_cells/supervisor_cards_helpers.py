"""Cohesive helper cells extracted from ``fractalpus.supervisor.cards``.

BH-14C (#9539, Epic #9534) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.supervisor.cards``.
- Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``datetime.UTC``).
- Zero ``INVENTED_CAP``.
- Strictly ``< 800 LOC``.
"""
from __future__ import annotations

import os
import pathlib
from collections.abc import Callable
from typing import Any


def _common() -> Any:
    """Lazy-load ``fractalpus.supervisor.common`` to prevent ``__init__`` import cycles."""
    from fractalpus.supervisor import common

    return common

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

_SHIFT_CARD_LOOKUP_SUBDIRS: tuple[str, ...] = (
    "active",
    "",
    "archive",
    "archived",
    "retired",
)


def _norm_dedup_path_key(path: pathlib.Path) -> str:
    canonical_fn = _common()._bus_io_canonical_path_key
    if canonical_fn is not None:
        return canonical_fn(path)
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    resolve_primary_repo_root_fn: Callable[[pathlib.Path], pathlib.Path | None] | None = None,
    resolve_shifts_dir_fn: Callable[[pathlib.Path | None], pathlib.Path | None] | None = None,
) -> pathlib.Path | None:
    common = _common()
    manifest_d = common._safe_dict(manifest)
    raw_shifts_dir = str(shifts_dir or manifest_d.get("shifts_dir") or "").strip()
    repo_root_hint = str(repo_root or manifest_d.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        return common._resolve_path_against(raw_shifts_dir, ws_hint)
    primary_root = (
        resolve_primary_repo_root_fn(ws_hint if ws_hint is not None else pathlib.Path.cwd())
        if resolve_primary_repo_root_fn is not None
        else None
    )
    effective_hint = primary_root if primary_root is not None else ws_hint
    try:
        config_loader = common._import_config_loader()
        paths_cfg = config_loader.resolve_paths(effective_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return common._resolve_path_against(sdir_cfg, effective_hint)
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (common._resolve_path_against(raw_ops, effective_hint) / "shifts").resolve()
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
    common = _common()
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    candidates: list[pathlib.Path] = []
    repo_root_hint = str(repo_root or common._safe_dict(manifest).get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    raw_shifts_dir = str(shifts_dir or common._safe_dict(manifest).get("shifts_dir") or "").strip()
    resolved_explicit = common._resolve_path_against(raw_shifts_dir, ws_hint) if raw_shifts_dir else None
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
    is_nonempty = _common()._is_nonempty_str
    raw_candidates: list[tuple[pathlib.Path, bool]] = []
    if is_nonempty(entry.get("pcp_card_path")):
        raw_candidates.append((pathlib.Path(str(entry["pcp_card_path"])), True))
    if is_nonempty(entry.get("output_dir")):
        raw_candidates.append((pathlib.Path(str(entry["output_dir"])) / "pcp_card.json", False))
    indices = entry.get("pcp_card_indices")
    if isinstance(indices, list):
        for idx_path in indices:
            if is_nonempty(idx_path):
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
    is_nonempty = _common()._is_nonempty_str
    entry["conversation_id"] = cid
    parent_val = _card_parent_cid(card)
    if parent_val and not is_nonempty(entry.get("parent_conversation_id")):
        entry["parent_conversation_id"] = parent_val
    if (
        card_path is not None
        and not _is_ephemeral_staging_path(card_path)
        and not is_nonempty(entry.get("pcp_card_path"))
    ):
        entry["pcp_card_path"] = str(card_path)
    return entry


def _is_l0_record(
    entry: dict[str, Any],
    card: dict[str, Any] | None = None,
    *,
    normalize_bus_level_fn: Callable[..., str] | None = None,
) -> bool:
    norm_fn = normalize_bus_level_fn or _common()._normalize_bus_level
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
    common = _common()
    read_quiet = common._read_json_dict_quiet
    is_nonempty = common._is_nonempty_str
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    manifest: dict[str, Any] = {}
    if str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = read_quiet(mp)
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
        if is_nonempty(rec.get("pcp_card_path")):
            _enqueue(str(rec["pcp_card_path"]))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if is_nonempty(idx_path):
                    _enqueue(str(idx_path))
        if is_nonempty(rec.get("output_dir")):
            _enqueue(pathlib.Path(str(rec["output_dir"])) / "pcp_card.json")
        if is_nonempty(rec.get("done_sentinel")):
            _enqueue(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if is_nonempty(rec.get("deliverable_path")):
            _enqueue(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")

    for sdir in all_shifts_dirs:
        if sdir is not None and sdir.is_dir():
            for cand in _direct_shift_card_candidates(sdir, clean_cid):
                _enqueue(cand)

    for entry in common._safe_list(manifest.get("conversations")):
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
        card = read_quiet(cp)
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
    common = _common()
    meta = common._safe_dict(manifest)
    root = str(repo_root or meta.get("repo_root") or "").strip()
    shifts = str(shifts_dir or meta.get("shifts_dir") or "").strip()
    if (not root or not shifts) and str(manifest_path or "").strip():
        mp = pathlib.Path(manifest_path).resolve()
        if mp.is_file():
            disk = common._read_json_dict_quiet(mp) or {}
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
    return root, common._resolve_path_against(shifts, base) if shifts else None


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
    read_quiet = _common()._read_json_dict_quiet
    index: dict[str, list[str]] = {}
    for sdir in all_shifts_dirs:
        if sdir is None or (not sdir.is_dir() and not (sdir.parent / "runs").is_dir()):
            continue
        for cp in _discover_active_card_paths(sdir):
            card = read_quiet(cp)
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
    read_quiet = _common()._read_json_dict_quiet
    for sdir in all_shifts_dirs:
        if sdir is None or not sdir.is_dir():
            continue
        for cand in _direct_shift_card_candidates(sdir, clean_cid):
            card = read_quiet(cand)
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
    return status in _common().TERMINAL_SHIFT_STATUSES or bool(retired_fn(card))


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
    read_quiet = _common()._read_json_dict_quiet
    for sdir in all_shifts_dirs:
        if sdir is None or not sdir.is_dir():
            continue
        for cand in _direct_shift_card_candidates(sdir, clean_cid):
            card = read_quiet(cand)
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
    common = _common()
    read_quiet = common._read_json_dict_quiet
    is_nonempty = common._is_nonempty_str
    is_retired = retired_fn or common.is_retired_entry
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
        if is_nonempty(entry.get("pcp_card_path")):
            shared_paths.append(pathlib.Path(str(entry["pcp_card_path"])))
        if is_nonempty(entry.get("output_dir")):
            shared_paths.append(pathlib.Path(str(entry["output_dir"])) / "pcp_card.json")
        for sp in shared_paths:
            if not sp.is_file():
                continue
            scard = read_quiet(sp)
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


def _linked_card_has_parent(
    card: dict[str, Any], cid: str, parent: str, index_path: pathlib.Path,
) -> bool:
    """Discover interrupted rebinds even if the index already has the new parent."""
    read_quiet = _common()._read_json_dict_quiet
    pending = [card]
    seen = {_norm_dedup_path_key(index_path)}
    while pending:
        for path, _ in _collect_deduped_card_paths(pending.pop(), cid, None):
            key = _norm_dedup_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            linked = read_quiet(path)
            if linked is None or _card_cid(linked) not in ("", cid):
                continue
            if _card_parent_cid(linked) == parent:
                return True
            pending.append(linked)
    return False
