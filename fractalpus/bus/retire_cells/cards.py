"""Shift-card lookup, archiving, worktree pool cleanup, and hint pruning."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import pathlib
from typing import Any

from fractalpus.bus.retire_cells.common import _log_degraded_hook, _read_json_dict_safe

def _read_shift_card_active_or_legacy(
    shifts_dir: pathlib.Path | str | None,
    cid: str,
) -> dict[str, Any]:
    """Read a shift card from shifts/active/<cid>.json, falling back to legacy shifts/<cid>.json."""
    if not shifts_dir:
        return {}
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return {}
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return {}
    from fractalpus.bus.self_cleaning_lease import active_shift_card_path

    try:
        active_path = active_shift_card_path(sdir, clean_cid)
    except ValueError:
        return {}
    if active_path.is_file():
        return _read_json_dict_safe(active_path)
    legacy_path = sdir / f"{clean_cid}.json"
    if legacy_path.is_file():
        return _read_json_dict_safe(legacy_path)
    return {}


def _merge_active_shift_cards_map(
    shifts_dir: pathlib.Path | str | None,
    base_cards_map: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Overlay valid shift cards from shifts/active/ on top of legacy base_cards_map."""
    merged: dict[str, dict[str, Any]] = {}
    if isinstance(base_cards_map, Mapping):
        for k, v in base_cards_map.items():
            if isinstance(v, dict):
                merged[str(k)] = v
    if not shifts_dir:
        return merged
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return merged
    from fractalpus.bus.self_cleaning_lease import list_active_shift_cards

    for card in list_active_shift_cards(sdir):
        card_cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
        if card_cid:
            merged[card_cid] = card
    return merged


def _archive_retired_card_files(
    shifts_dir: pathlib.Path | str | None,
    cids: Sequence[str],
    *,
    ops_dir: pathlib.Path | str | None = None,
    cascade: bool = True,
    retired_fields: Mapping[str, Any] | None = None,
) -> list[str]:
    """Archive retired shift cards (active/ or legacy root -> archive/) and release active leases."""
    if not shifts_dir or not cids:
        return []
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return []
    from fractalpus.bus.self_cleaning_lease import LeaseManager, transition_shift_card_to_archive

    eff_ops_dir = pathlib.Path(ops_dir) if ops_dir is not None else (sdir.parent if sdir.name == "shifts" else sdir)
    eff_retired_fields: dict[str, Any] = {"retired": True, "active": False}
    if retired_fields:
        eff_retired_fields.update(retired_fields)
    lease_mgr = LeaseManager(eff_ops_dir, shifts_dir=sdir)
    moved: list[str] = []
    moved_set: set[str] = set()
    seen_cids: set[str] = set()
    for raw_cid in cids:
        cid = str(raw_cid or "").strip()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)
        try:
            if lease_mgr.get_lease(cid) is not None:
                receipt = lease_mgr.release_lease(
                    cid,
                    cascade=cascade,
                    retired_fields=eff_retired_fields,
                )
                for archived in receipt.get("archived_cards", []):
                    if archived not in moved_set:
                        moved_set.add(archived)
                        moved.append(archived)
                for err in receipt.get("errors") or ():
                    if isinstance(err, Mapping):
                        detail = f"{err.get('stage')}:{err.get('cid')}: {err.get('error')}"
                    else:
                        detail = str(err)
                    _log_degraded_hook(
                        "self_cleaning_lease_release",
                        RuntimeError(detail),
                        ops_dir=eff_ops_dir,
                    )
                continue
            dst = transition_shift_card_to_archive(
                sdir,
                cid,
                retired_fields=eff_retired_fields,
            )
            if dst is not None:
                dst_str = str(dst)
                if dst_str not in moved_set:
                    moved_set.add(dst_str)
                    moved.append(dst_str)
        except (OSError, ValueError) as exc:
            _log_degraded_hook("self_cleaning_lease_archive", exc, ops_dir=eff_ops_dir)
            continue
    return moved


def _cleanup_retired_worktree_pool(
    *,
    repo_root: pathlib.Path,
    retired_cids: list[str] | tuple[str, ...],
    slots: list[str] | tuple[str, ...] = (),
    cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ops_dir: pathlib.Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Lazily clean up worktree pool lanes for retired conversations."""
    try:
        from fractalpus.bus.worktree_pool import cleanup_retired_lanes
    except ImportError:
        return None
    return cleanup_retired_lanes(
        repo_root,
        retired_cids=retired_cids,
        slots=slots,
        cards=cards,
        ops_dir=ops_dir,
        dry_run=dry_run,
    )


def _prune_retired_card_hints(conversation_ids: list[str] | tuple[str, ...]) -> int | None:
    """Lazily prune card hints cache entries for retired conversation IDs."""
    try:
        from fractalpus.infra.card_hints import prune_card_hints
    except ImportError:
        return None
    return prune_card_hints(conversation_ids)
