"""Manifest launch helpers: repo root indexing, reservation commits, parent CID & schema validation."""
from __future__ import annotations

import difflib
import json
import os
import pathlib
import re
from typing import Any

from ._shared import (
    TERMINAL_SHIFT_STATUSES,
    _MINIMAL_MANIFEST_EXAMPLE,
    _MINIMAL_MANIFEST_HINT,
    _atomic_write_json,
    _manifest_file_lock,
    _safe_list,
    config_loader,
    get_org_bus,
    pcp_engine,
)


def _resolve_primary_repo_root(ws_root: pathlib.Path | None) -> pathlib.Path | None:
    """If `ws_root` is a linked git worktree, return the primary repository root via `--git-common-dir`."""
    ob = get_org_bus()
    if ws_root is None:
        return None
    try:
        resolved_ws = ws_root.resolve()
    except OSError:
        return None
    rc, out, _ = ob._run_cmd_capture(["git", "-C", str(resolved_ws), "rev-parse", "--git-common-dir"])
    if rc != 0 or not out.strip():
        return None
    common_dir = pathlib.Path(out.strip())
    if not common_dir.is_absolute():
        common_dir = (resolved_ws / common_dir)
    try:
        common_dir = common_dir.resolve()
    except OSError:
        return None
    primary_root = common_dir.parent if common_dir.name == ".git" else common_dir
    if not primary_root.exists():
        return None
    if ob._norm_dedup_path_key(primary_root) == ob._norm_dedup_path_key(resolved_ws):
        return None
    return primary_root


def _index_shift_card_to_central_dir(
    card: dict[str, Any],
    written_cards: list[pathlib.Path],
    *,
    ws_root: pathlib.Path | None,
    explicit_shifts_dir: str = "",
    no_central_index: bool = False,
) -> list[pathlib.Path]:
    """When launching against a git worktree, ALSO index `<cid>.json` into the primary repo's central shifts dir unless `--no-central-index` is set."""
    ob = get_org_bus()
    cid = str(card.get("conversation_id") or "").strip()
    if not cid or no_central_index:
        return written_cards
    primary_root = _resolve_primary_repo_root(ws_root if ws_root is not None else pathlib.Path.cwd())
    if primary_root is None:
        return written_cards
    try:
        primary_cfg = config_loader.load_config(primary_root)
        primary_paths = config_loader.resolve_paths(primary_root, cfg=primary_cfg)
        raw_sdir = str(primary_paths.get("shifts_dir") or "").strip()
        raw_ops = str(primary_paths.get("ops_runtime_dir") or "").strip()
        if raw_sdir:
            central_sdir = pathlib.Path(raw_sdir).resolve()
        elif raw_ops:
            central_sdir = (pathlib.Path(raw_ops) / "shifts").resolve()
        else:
            central_sdir = pcp_engine.resolve_shifts_dir(primary_root, org_cfg=primary_cfg).resolve()
    except Exception:
        central_sdir = pcp_engine.resolve_shifts_dir(primary_root).resolve()

    central_card = central_sdir / f"{cid}.json"
    existing_keys = {ob._norm_dedup_path_key(p) for p in written_cards}
    if ob._norm_dedup_path_key(central_card) in existing_keys:
        return written_cards
    _atomic_write_json(central_card, card)
    return list(written_cards) + [central_card]


def _commit_reservation_record_locked(
    reg_path: pathlib.Path,
    *,
    proj_id: str,
    slot: str,
    reservation_token: str,
    rec: dict[str, Any],
) -> None:
    """Replace ONLY the live `reserving` entry matching `reservation_token` in-place under lock.

    Raises `RuntimeError` (without modifying the file) if the matching reservation token
    is no longer present in `conversations` — never appends or overwrites a newer owner.
    """
    ob = get_org_bus()
    tok = str(reservation_token or "").strip()
    cid_val = str(rec.get("conversation_id") or "").strip()
    clean_rec = ob._strip_reservation_metadata(rec)
    if not tok:
        raise RuntimeError(
            f"Lost reservation ownership for slot {slot!r} (empty reservation_token)"
            + (f" (conversation_id={cid_val!r})" if cid_val else "")
            + "; refusing to commit stale launch record."
        )
    with _manifest_file_lock(reg_path):
        if not reg_path.is_file():
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + f"; manifest file not found: {reg_path}"
            )
        loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + "; manifest root is not a JSON object."
            )
        reg = loaded
        if not reg.get("project_id") and proj_id:
            reg["project_id"] = proj_id
        convs = _safe_list(reg.get("conversations"))
        updated_convs: list[Any] = []
        replaced = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() == "reserving"
                and str(c.get("reservation_token") or "").strip() == tok
            ):
                if not replaced:
                    updated_convs.append(clean_rec)
                    replaced = True
                continue
            updated_convs.append(c)
        if not replaced:
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + "; refusing to append or overwrite newer manifest record."
            )
        reg["conversations"] = updated_convs
        _atomic_write_json(reg_path, reg)


def _scan_manifest_entries(
    pruned_convs: list[dict[str, Any]],
    *,
    target_slot: str,
    force_relaunch: bool,
) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[int]]:
    """Partition pruned manifest entries into skipped slots, active conflicts, and target indices."""
    ob = get_org_bus()
    skipped_slots: list[tuple[str, str]] = []
    active_existing: list[dict[str, Any]] = []
    target_indices: list[int] = []
    for idx, entry in enumerate(pruned_convs):
        if not isinstance(entry, dict):
            continue
        slot_name = str(entry.get("slot") or "").strip()
        status_l = str(entry.get("status") or "").strip().lower()
        is_target = (not target_slot) or (slot_name == target_slot)
        if is_target:
            if status_l == "reserving":
                raise ValueError(
                    f"Slot {slot_name!r} already has an active pending reservation."
                )
            if status_l == "failed_post_create" and not force_relaunch:
                raise ValueError(
                    f"Slot {slot_name!r} has an unreconciled post-create failure "
                    f"(conversation_id={entry.get('conversation_id')!r}); reconcile/retire it "
                    "or pass --force-relaunch before retrying."
                )
            if entry.get("conversation_id") and not force_relaunch:
                skipped_slots.append((slot_name, str(entry["conversation_id"])))
                if status_l not in TERMINAL_SHIFT_STATUSES:
                    active_existing.append(ob._expand_entry_ownership_for_conflict(entry))
                continue
            target_indices.append(idx)
        else:
            if status_l == "reserving":
                active_existing.append(ob._expand_entry_ownership_for_conflict(entry))
            elif bool(entry.get("conversation_id")) and status_l not in TERMINAL_SHIFT_STATUSES:
                active_existing.append(ob._expand_entry_ownership_for_conflict(entry))
    return skipped_slots, active_existing, target_indices


def _resolve_env_parent_cid() -> str:
    """Resolve parent conversation ID from standard Antigravity/Fractalpus env vars."""
    return str(
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("FRACTALPUS_CONVERSATION_ID")
        or ""
    ).strip()


def _collect_live_parent_cids(shifts_dir: pathlib.Path | None) -> set[str]:
    """Collect active (non-retired) conversation IDs from shifts_dir/*.json."""
    ob = get_org_bus()
    cids: set[str] = set()
    if shifts_dir is None or not shifts_dir.is_dir():
        return cids
    for p in shifts_dir.glob("*.json"):
        data = ob._read_json_dict_quiet(p)
        if not data:
            continue
        if data.get("retired") is True or data.get("active") is False:
            continue
        cid = str(data.get("conversation_id") or "").strip()
        if cid:
            cids.add(cid)
    return cids


def _validate_explicit_parent_cid(
    explicit_parent: str,
    *,
    shifts_dir: pathlib.Path | None,
    allow_unverified: bool = False,
) -> tuple[bool, str]:
    """Validate an explicitly supplied --parent-cid against live shifts/ and ConversationService.

    Returns (ok, error_message). Fails closed when not found unless allow_unverified=True.
    """
    ob = get_org_bus()
    parent = str(explicit_parent or "").strip()
    if not parent or parent.lower() == "human" or allow_unverified:
        return True, ""
    live_cids = _collect_live_parent_cids(shifts_dir)
    if parent in live_cids:
        return True, ""
    if not live_cids or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        parent,
    ):
        return True, ""
    try:
        st = ob.get_conv_state(parent, timeout=5.0)
        if ob._is_live_conv_state(st):
            return True, ""
    except Exception:
        pass
    sorted_cids = sorted(live_cids)
    closest = ""
    for cand in sorted_cids:
        if cand.startswith(parent[:8]) and len(parent) >= 4:
            closest = cand
            break
    if not closest and sorted_cids:
        matches = difflib.get_close_matches(parent, sorted_cids, n=1, cutoff=0.4)
        if matches:
            closest = matches[0]
    if closest:
        return False, f"Invalid --parent-cid {parent}; did you mean {closest}?"
    return False, f"Invalid --parent-cid {parent}; no matching live conversation found in shifts/ or ConversationService."


def _is_parent_brain_scratch_path(path: pathlib.Path | str) -> bool:
    """Return True if *path* points inside a conversation's brain/<cid>/scratch directory."""
    norm = str(path).replace("\\", "/").lower()
    return bool(re.search(r"(?:^|/)brain/[^/]+/scratch(?:/|$)", norm))


def _resolve_default_output_dir(
    slot: str,
    *,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
) -> pathlib.Path:
    """Resolve a child-writable default output_dir under .ops/shifts/<slot>/ or configured ops_runtime_dir/runs/<slot>/."""
    base = repo_root or pathlib.Path.cwd()
    try:
        import config_loader as _cfg_loader  # type: ignore

        paths_cfg = _cfg_loader.resolve_paths(base)
        ops_rt = str(paths_cfg.get("ops_runtime_dir") or "").strip() if isinstance(paths_cfg, dict) else ""
        if ops_rt:
            rt_path = pathlib.Path(ops_rt)
            if not rt_path.is_absolute():
                rt_path = (base / rt_path).resolve()
            return (rt_path / "runs" / slot).resolve()
    except Exception:
        pass
    if shifts_dir:
        return (pathlib.Path(shifts_dir).resolve() / slot).resolve()
    return (base / ".ops" / "shifts" / slot).resolve()


def _validate_and_resolve_output_dir(
    raw_output_dir: str,
    *,
    slot: str,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    raw_done_sentinel: str = "",
) -> tuple[pathlib.Path, str]:
    """Validate that output_dir/done_sentinel are not inside parent-sandboxed brain/<cid>/scratch/."""
    raw_out = str(raw_output_dir or "").strip()
    if raw_out:
        if _is_parent_brain_scratch_path(raw_out):
            raise ValueError(
                f"output_dir {raw_out!r} points inside parent-sandboxed brain/<cid>/scratch/; "
                f"use a repo-local path such as .ops/shifts/{slot}/ instead."
            )
        out_dir = pathlib.Path(raw_out).resolve()
    else:
        out_dir = _resolve_default_output_dir(slot, repo_root=repo_root, shifts_dir=shifts_dir)

    raw_ds = str(raw_done_sentinel or "").strip()
    if raw_ds:
        if _is_parent_brain_scratch_path(raw_ds):
            raise ValueError(
                f"done_sentinel {raw_ds!r} points inside parent-sandboxed brain/<cid>/scratch/; "
                "use a repo-local path instead."
            )
        done_sentinel = str(pathlib.Path(raw_ds).resolve())
    else:
        done_sentinel = str(out_dir / "DONE.json")
    return out_dir, done_sentinel


_LAUNCH_MANIFEST_ALLOWED_KEYS = frozenset({
    "conversations",
    "project_id",
    "parent_conversation_id",
    "parent_cid",
    "repo_root",
    "cwd",
    "shifts_dir",
    "epic_issue",
    "parent_issue",
    "run_id",
    "schema_version",
    "rebind_utc",
    "previous_parent_conversation_id",
    "metadata",
    "notes",
    "no_gh_issue",
    "default_model",
    "tags",
    "auto_role_layer",
})


def _validate_launch_manifest_schema(manifest: Any) -> dict[str, Any] | None:
    """Return a structured error dict if `manifest` fails top-level schema validation, else None."""
    if not isinstance(manifest, dict):
        return {
            "error": "Invalid manifest schema: top-level JSON value must be an object.",
            "example": _MINIMAL_MANIFEST_EXAMPLE,
            "hint": _MINIMAL_MANIFEST_HINT,
        }
    unknown_keys = sorted(set(manifest.keys()) - _LAUNCH_MANIFEST_ALLOWED_KEYS)
    if unknown_keys:
        err: dict[str, Any] = {
            "error": "Invalid manifest schema: unknown top-level key(s).",
            "unknown_keys": unknown_keys,
            "allowed_keys": sorted(_LAUNCH_MANIFEST_ALLOWED_KEYS),
            "example": _MINIMAL_MANIFEST_EXAMPLE,
        }
        if "slots" in unknown_keys:
            err["hint"] = f"Did you mean 'conversations' instead of 'slots'? {_MINIMAL_MANIFEST_HINT}"
        else:
            err["hint"] = _MINIMAL_MANIFEST_HINT
        return err
    convs = manifest.get("conversations")
    if not isinstance(convs, list) or len(convs) == 0:
        return {
            "error": "Invalid manifest schema: 'conversations' must be a non-empty list.",
            "example": _MINIMAL_MANIFEST_EXAMPLE,
            "hint": _MINIMAL_MANIFEST_HINT,
        }
    return None


def _format_capability_hints_header(
    repo_root: pathlib.Path | None,
    *,
    task_context: str = "",
) -> str:
    """Return a compact situational capability-hints header block, or '' on failure/empty."""
    try:
        from fractalpus.capability_discovery import build_action_time_capability_index
    except Exception:
        return ""
    root = repo_root or pathlib.Path.cwd()
    try:
        try:
            idx = build_action_time_capability_index(root, task_context=task_context)
        except TypeError:
            idx = build_action_time_capability_index(root)
    except Exception:
        return ""
    if not isinstance(idx, dict):
        return ""
    hints = [str(h).strip() for h in (idx.get("decision_hints") or []) if str(h).strip()]
    if not hints:
        return ""
    lines = ["## Situational Capability Hints"]
    for h in hints[:6]:
        lines.append(f"- {h}")
    return "\n".join(lines)


def _disk_root_dedup_key(path: pathlib.Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = pathlib.Path(os.path.abspath(os.fspath(path)))
    if os.name == "nt":
        drive = os.path.splitdrive(os.fspath(resolved))[0].upper()
        if drive:
            return drive
        return os.path.normcase(os.fspath(resolved))
    probe = resolved
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return f"dev:{os.stat(probe).st_dev}"
    except OSError:
        return os.path.normcase(os.fspath(resolved))
