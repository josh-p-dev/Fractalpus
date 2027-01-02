"""Manifest launch helpers: repo root indexing, reservation commits, parent CID & schema validation."""
from __future__ import annotations

import difflib
import json
import os
import pathlib
import re
import sys
from typing import Any

from .conversation_create_cell import PreDispatchSnapshot, _snapshot_path_key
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
    record_degraded_organ,
)

try:
    from fractalpus.architect.ast_conflict_cones import analyze_conflict_cones as _analyze_conflict_cones
except Exception as _exc:
    record_degraded_organ("ast_conflict_cones", _exc, context="manifest_launch_cell.import", emit_stderr=False)
    _analyze_conflict_cones = None  # type: ignore[assignment]

try:
    from fractalpus.economics.auction_scheduler import (
        ConflictCone as _AuctionConflictCone,
        ContinuousAuctionScheduler as _ContinuousAuctionScheduler,
        TaskBid as _AuctionTaskBid,
        score_to_dict as _auction_score_to_dict,
    )
except Exception as _exc:
    record_degraded_organ("auction_scheduler", _exc, context="manifest_launch_cell.import", emit_stderr=False)
    _AuctionConflictCone = None  # type: ignore[assignment]
    _ContinuousAuctionScheduler = None  # type: ignore[assignment]
    _AuctionTaskBid = None  # type: ignore[assignment]
    _auction_score_to_dict = None  # type: ignore[assignment]

try:
    from fractalpus.voi_planner.allocator import (
        ScoutTarget as _VoIScoutTarget,
        VoIScoutAllocator as _VoIScoutAllocator,
        scan_repo_targets as _scan_repo_targets,
    )
except Exception as _exc:
    record_degraded_organ("voi_planner", _exc, context="manifest_launch_cell.import", emit_stderr=False)
    _VoIScoutTarget = None  # type: ignore[assignment]
    _VoIScoutAllocator = None  # type: ignore[assignment]
    _scan_repo_targets = None  # type: ignore[assignment]

_RESEARCH_SCOUT_ROLES = frozenset({"researcher", "scout", "investigator", "architect"})
_RESEARCH_SCOUT_TAGS = frozenset({"research", "scout", "research-plan", "recon", "investigator"})


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.manifest_launch_cell"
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
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _resolve_primary_repo_root(
    ws_root: pathlib.Path | None,
    *,
    snapshot: PreDispatchSnapshot | None = None,
) -> pathlib.Path | None:
    """If `ws_root` is a linked git worktree, return the primary repository root via `--git-common-dir`."""
    ob = get_org_bus()
    if ws_root is None:
        return None
    cache_key = _snapshot_path_key(ws_root)
    if snapshot is not None and cache_key in snapshot.primary_repo_roots:
        snapshot.record_hit()
        return snapshot.primary_repo_roots[cache_key]
    if snapshot is not None:
        snapshot.record_miss()
    try:
        resolved_ws = ws_root.resolve()
    except OSError:
        if snapshot is not None:
            snapshot.primary_repo_roots[cache_key] = None
        return None
    rc, out, _ = ob._run_cmd_capture(["git", "-C", str(resolved_ws), "rev-parse", "--git-common-dir"])
    if rc != 0 or not out.strip():
        if snapshot is not None:
            snapshot.primary_repo_roots[cache_key] = None
        return None
    common_dir = pathlib.Path(out.strip())
    if not common_dir.is_absolute():
        common_dir = (resolved_ws / common_dir)
    try:
        common_dir = common_dir.resolve()
    except OSError:
        if snapshot is not None:
            snapshot.primary_repo_roots[cache_key] = None
        return None
    primary_root = common_dir.parent if common_dir.name == ".git" else common_dir
    if not primary_root.exists():
        if snapshot is not None:
            snapshot.primary_repo_roots[cache_key] = None
        return None
    if ob._norm_dedup_path_key(primary_root) == ob._norm_dedup_path_key(resolved_ws):
        if snapshot is not None:
            snapshot.primary_repo_roots[cache_key] = None
        return None
    if snapshot is not None:
        snapshot.primary_repo_roots[cache_key] = primary_root
    return primary_root


def _index_shift_card_to_central_dir(
    card: dict[str, Any],
    written_cards: list[pathlib.Path],
    *,
    ws_root: pathlib.Path | None,
    explicit_shifts_dir: str = "",
    no_central_index: bool = False,
    snapshot: PreDispatchSnapshot | None = None,
) -> list[pathlib.Path]:
    """When launching against a git worktree, ALSO index `<cid>.json` into the primary repo's central shifts dir unless `--no-central-index` is set."""
    ob = get_org_bus()
    cid = str(card.get("conversation_id") or "").strip()
    if not cid or no_central_index:
        return written_cards
    primary_root = _resolve_primary_repo_root(
        ws_root if ws_root is not None else pathlib.Path.cwd(),
        snapshot=snapshot,
    )
    if primary_root is None:
        return written_cards
    try:
        primary_cfg = (
            snapshot.load_config(primary_root)
            if snapshot is not None
            else config_loader.load_config(primary_root)
        )
        paths_key = _snapshot_path_key(primary_root)
        if snapshot is not None and paths_key in snapshot.resolved_paths:
            snapshot.record_hit()
            primary_paths = snapshot.resolved_paths[paths_key]
        else:
            if snapshot is not None:
                snapshot.record_miss()
            primary_paths = config_loader.resolve_paths(primary_root, cfg=primary_cfg)
            if snapshot is not None:
                snapshot.resolved_paths[paths_key] = primary_paths
        raw_sdir = str(primary_paths.get("shifts_dir") or "").strip()
        raw_ops = str(primary_paths.get("ops_runtime_dir") or "").strip()
        if raw_sdir:
            central_sdir = pathlib.Path(raw_sdir).resolve()
        elif raw_ops:
            central_sdir = (pathlib.Path(raw_ops) / "shifts").resolve()
        else:
            central_sdir = pcp_engine.resolve_shifts_dir(primary_root, org_cfg=primary_cfg).resolve()
    except Exception as exc:
        record_degraded_organ("central_shift_index", exc, context="_index_shift_card_to_central_dir", emit_stderr=False)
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
        _emit_cell_decision_effect(
            action="commit_reservation_record_locked",
            consumer_id="org_bus.manifest_commit_consumer",
            activation_mechanism="scripts/org_bus.py:_commit_reservation_record_locked",
            before=f"reserving:{slot}",
            after=f"committed:{cid_val or slot}",
            receipt_id=tok,
            effective=True,
        )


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


def _collect_live_parent_cids(
    shifts_dir: pathlib.Path | None,
    *,
    snapshot: PreDispatchSnapshot | None = None,
) -> set[str]:
    """Collect active (non-retired) conversation IDs from shifts_dir/*.json."""
    ob = get_org_bus()
    if shifts_dir is None:
        return set()
    cache_key = _snapshot_path_key(shifts_dir)
    if snapshot is not None and cache_key in snapshot.live_parent_cids:
        snapshot.record_hit()
        return set(snapshot.live_parent_cids[cache_key])
    if snapshot is not None:
        snapshot.record_miss()
    cids: set[str] = set()
    if not shifts_dir.is_dir():
        if snapshot is not None:
            snapshot.live_parent_cids[cache_key] = set()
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
    if snapshot is not None:
        snapshot.live_parent_cids[cache_key] = set(cids)
    return cids


def _validate_explicit_parent_cid(
    explicit_parent: str,
    *,
    shifts_dir: pathlib.Path | None,
    allow_unverified: bool = False,
    snapshot: PreDispatchSnapshot | None = None,
) -> tuple[bool, str]:
    """Validate an explicitly supplied --parent-cid against live shifts/ and ConversationService.

    Returns (ok, error_message). Fails closed when not found unless allow_unverified=True.
    """
    ob = get_org_bus()
    parent = str(explicit_parent or "").strip()
    if not parent or parent.lower() == "human" or allow_unverified:
        return True, ""
    live_cids = _collect_live_parent_cids(shifts_dir, snapshot=snapshot)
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
    except Exception as exc:
        record_degraded_organ("parent_cid_check", exc, context=f"_validate_explicit_parent_cid:{parent}", emit_stderr=False)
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
    snapshot: PreDispatchSnapshot | None = None,
) -> pathlib.Path:
    """Resolve a child-writable default output_dir under .ops/shifts/<slot>/ or configured ops_runtime_dir/runs/<slot>/."""
    base = repo_root or pathlib.Path.cwd()
    try:
        paths_key = _snapshot_path_key(base)
        if snapshot is not None and paths_key in snapshot.resolved_paths:
            snapshot.record_hit()
            paths_cfg = snapshot.resolved_paths[paths_key]
        else:
            if snapshot is not None:
                snapshot.record_miss()
            import config_loader as _cfg_loader  # type: ignore

            cfg = snapshot.load_config(base) if snapshot is not None else None
            paths_cfg = _cfg_loader.resolve_paths(base, cfg=cfg) if cfg is not None else _cfg_loader.resolve_paths(base)
            if snapshot is not None and isinstance(paths_cfg, dict):
                snapshot.resolved_paths[paths_key] = paths_cfg
        ops_rt = str(paths_cfg.get("ops_runtime_dir") or "").strip() if isinstance(paths_cfg, dict) else ""
        if ops_rt:
            rt_path = pathlib.Path(ops_rt)
            if not rt_path.is_absolute():
                rt_path = (base / rt_path).resolve()
            return (rt_path / "runs" / slot).resolve()
    except Exception as exc:
        record_degraded_organ("config_loader", exc, context="_resolve_default_output_dir", emit_stderr=False)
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
    "epic",
    "issue",
    "ticket_issue",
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
    "work_id",
    "plan_contract_path",
    "read_only",
    "red_handoff",
    "touches_architecture",
})


def _normalize_manifest_issue_aliases(manifest: dict[str, Any]) -> dict[str, Any]:
    """Normalize shorthand `epic`/`issue` aliases to canonical `epic_issue`/`ticket_issue`."""
    if not isinstance(manifest, dict):
        return manifest
    if manifest.get("epic") and not manifest.get("epic_issue"):
        manifest["epic_issue"] = str(manifest["epic"])
    if manifest.get("issue") and not manifest.get("ticket_issue"):
        manifest["ticket_issue"] = str(manifest["issue"])
    convs = manifest.get("conversations")
    if isinstance(convs, list):
        for entry in convs:
            if not isinstance(entry, dict):
                continue
            if entry.get("epic") and not entry.get("epic_issue"):
                entry["epic_issue"] = str(entry["epic"])
            if entry.get("issue") and not entry.get("ticket_issue"):
                entry["ticket_issue"] = str(entry["issue"])
    return manifest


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
    for opt_str_key in ("work_id", "plan_contract_path"):
        val = manifest.get(opt_str_key)
        if val is not None and not isinstance(val, str):
            return {
                "error": f"Invalid manifest schema: '{opt_str_key}' must be a string when provided.",
                "field": opt_str_key,
                "example": _MINIMAL_MANIFEST_EXAMPLE,
                "hint": _MINIMAL_MANIFEST_HINT,
            }
    for opt_bool_key in ("read_only", "red_handoff", "touches_architecture"):
        val = manifest.get(opt_bool_key)
        if val is not None and not isinstance(val, bool):
            return {
                "error": f"Invalid manifest schema: '{opt_bool_key}' must be a boolean when provided.",
                "field": opt_bool_key,
                "example": _MINIMAL_MANIFEST_EXAMPLE,
                "hint": _MINIMAL_MANIFEST_HINT,
            }
    raw_tags = manifest.get("tags")
    if raw_tags is not None and (
        not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags)
    ):
        return {
            "error": "Invalid manifest schema: 'tags' must be a list of strings when provided.",
            "field": "tags",
            "example": _MINIMAL_MANIFEST_EXAMPLE,
            "hint": _MINIMAL_MANIFEST_HINT,
        }
    return None


def _format_capability_hints_header(
    repo_root: pathlib.Path | None,
    *,
    task_context: str = "",
    snapshot: PreDispatchSnapshot | None = None,
) -> str:
    """Return a compact situational capability-hints header block, or '' on failure/empty."""
    root = repo_root or pathlib.Path.cwd()
    cache_key = (_snapshot_path_key(root), str(task_context or ""))
    if snapshot is not None and cache_key in snapshot.capability_indices:
        snapshot.record_hit()
        idx = snapshot.capability_indices[cache_key]
    else:
        if snapshot is not None:
            snapshot.record_miss()
        try:
            from fractalpus.capability_discovery import build_action_time_capability_index
        except Exception as exc:
            record_degraded_organ("capability_discovery", exc, context="import", emit_stderr=False)
            if snapshot is not None:
                snapshot.capability_indices[cache_key] = None
            return ""
        try:
            try:
                raw_idx = build_action_time_capability_index(root, task_context=task_context)
            except TypeError:
                raw_idx = build_action_time_capability_index(root)
        except Exception as exc:
            record_degraded_organ("capability_discovery", exc, context="_format_capability_hints_header", emit_stderr=False)
            if snapshot is not None:
                snapshot.capability_indices[cache_key] = None
            return ""
        idx = raw_idx if isinstance(raw_idx, dict) else None
        if snapshot is not None:
            snapshot.capability_indices[cache_key] = idx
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


def _plan_manifest_launch_order_with_auction(
    prepared_lanes: list[dict[str, Any]],
    *,
    repo_root: pathlib.Path | None = None,
    ops_dir: pathlib.Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Order target manifest lanes using AST conflict-cone analysis + ContinuousAuctionScheduler.

    Never drops lanes; only prioritizes launch ordering and attaches ``auction_score``
    and ``conflict_cone_warnings`` metadata to each lane's ``entry`` and ``dispatch_policy``.
    """
    if not prepared_lanes:
        return [], []
    if _ContinuousAuctionScheduler is None or _AuctionTaskBid is None or _AuctionConflictCone is None:
        return list(prepared_lanes), []

    all_warnings: list[dict[str, Any]] = []
    lane_symbols: dict[str, tuple[str, ...]] = {}
    lane_warnings: dict[str, list[dict[str, Any]]] = {}

    # Bounded AST conflict-cone analysis (< 150ms): scope to common parent dir when all globs share one.
    lanes_with_globs = [
        {"slot": str(lane["entry"].get("slot") or f"lane_{i}"), "owned_globs": list(lane["entry"].get("owned_globs") or [])}
        for i, lane in enumerate(prepared_lanes)
        if lane["entry"].get("owned_globs")
    ]
    if (
        len(lanes_with_globs) >= 2
        and _analyze_conflict_cones is not None
        and repo_root is not None
        and pathlib.Path(repo_root).is_dir()
    ):
        try:
            root_path = pathlib.Path(repo_root).resolve()
            all_globs = [
                str(g).replace("\\", "/").lstrip("./")
                for item in lanes_with_globs
                for g in item["owned_globs"]
                if str(g).strip()
            ]
            # Find deepest common static directory prefix across all lane globs
            split_dirs = [
                g.split("/")[:-1] if ("/" in g and not any(c in g.split("/")[0] for c in "*?[")) else []
                for g in all_globs
            ]
            common_parts: list[str] = []
            if split_dirs and all(split_dirs):
                for segs in zip(*split_dirs):
                    if len(set(segs)) == 1 and not any(c in segs[0] for c in "*?["):
                        common_parts.append(segs[0])
                    else:
                        break
            # Prefer scanning from repo root when small (<=250 files) so package-qualified
            # imports (`from pkg.mod import sym`) resolve accurately; narrow to common prefix
            # on large monorepos to stay within <150ms budget.
            seen_files = 0
            root_budget_ok = True
            for _dp, _dn, fns in os.walk(root_path):
                _dn[:] = [d for d in _dn if d not in (".git", ".ops", "node_modules", "__pycache__", ".venv", "target", "dist", "build")]
                seen_files += len(fns)
                if seen_files > 250:
                    root_budget_ok = False
                    break

            if root_budget_ok:
                scan_root = root_path
                scoped_lanes = lanes_with_globs
                file_budget_ok = True
            elif common_parts and root_path.joinpath(*common_parts).is_dir():
                scan_root = root_path.joinpath(*common_parts)
                prefix = "/".join(common_parts) + "/"
                scoped_lanes = [
                    {
                        "slot": item["slot"],
                        "owned_globs": [
                            g[len(prefix) :] if g.replace("\\", "/").lstrip("./").startswith(prefix) else g
                            for g in item["owned_globs"]
                        ],
                    }
                    for item in lanes_with_globs
                ]
                file_budget_ok = True
            else:
                scan_root = root_path
                scoped_lanes = lanes_with_globs
                file_budget_ok = False

            if file_budget_ok:
                report = _analyze_conflict_cones(
                    scan_root,
                    scoped_lanes,
                    exclude_tests=True,
                    max_depth=2,
                )
                for cone in report.get("cones") or ():
                    if not isinstance(cone, dict):
                        continue
                    lname = str(cone.get("lane") or "")
                    syms = tuple(
                        f"{s.get('file', '')}:{s.get('symbol', '')}"
                        for s in (cone.get("exported_symbols") or ())[:32]
                        if isinstance(s, dict) and s.get("symbol")
                    )
                    if lname and syms:
                        lane_symbols[lname] = syms
                    edges = cone.get("cross_lane_symbol_edges") or []
                    risk_score = float(cone.get("risk_score") or 0.0)
                    if edges or risk_score > 0.0:
                        warn = {
                            "lane": lname,
                            "risk_score": risk_score,
                            "risk_band": str(cone.get("risk_band") or "low"),
                            "cross_lane_edges": len(edges),
                            "recommendation": str(cone.get("recommended_split_or_facade") or ""),
                        }
                        lane_warnings.setdefault(lname, []).append(warn)
                        all_warnings.append(warn)
                if all_warnings:
                    print(
                        f"[conflict-cone] WARNING: {len(all_warnings)} lane(s) have cross-lane symbol conflict cones "
                        f"(max_risk={report.get('max_risk_score', 0.0)})",
                        file=sys.stderr,
                        flush=True,
                    )
        except Exception as exc:
            record_degraded_organ(
                "ast_conflict_cones",
                exc,
                context="_plan_manifest_launch_order_with_auction",
                ops_dir=ops_dir,
            )

    try:
        scheduler = _ContinuousAuctionScheduler(use_jev_refinement=False)
        lane_by_id: dict[str, dict[str, Any]] = {}
        ordered_ids: list[str] = []
        for idx, lane in enumerate(prepared_lanes):
            entry = lane["entry"]
            slot = str(entry.get("slot") or f"lane_{idx}")
            tid = slot if slot not in lane_by_id else f"{slot}__{idx}"
            lane_by_id[tid] = lane
            ordered_ids.append(tid)
            globs = tuple(str(g) for g in (entry.get("owned_globs") or ()) if str(g).strip())
            syms = lane_symbols.get(slot, ())
            raw_val = entry.get("expected_value")
            exp_val = float(raw_val) if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) else (2.0 if entry.get("sniper") else 1.0)
            raw_cost = entry.get("estimated_cost_usd")
            est_cost = float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) else 0.05
            raw_prio = entry.get("priority")
            prio = float(raw_prio) if isinstance(raw_prio, (int, float)) and not isinstance(raw_prio, bool) else 1.0
            deps = tuple(str(d) for d in (entry.get("dependencies") or ()) if str(d).strip())
            bid = _AuctionTaskBid(
                task_id=tid,
                expected_value=exp_val,
                estimated_cost_usd=est_cost,
                conflict_cone=_AuctionConflictCone(owned_globs=globs, ast_symbols=syms),
                priority=prio,
                dependencies=deps,
            )
            scheduler.submit_bid(bid)

        ranked_scores = scheduler.rank_bids(include_pending_contention=True)
        ranked_lanes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for sc in ranked_scores:
            lane = lane_by_id.get(sc.task_id)
            if lane is None or sc.task_id in seen_ids:
                continue
            seen_ids.add(sc.task_id)
            entry = lane["entry"]
            slot = str(entry.get("slot") or sc.task_id)
            score_dict = _auction_score_to_dict(sc) if _auction_score_to_dict is not None else {"task_id": sc.task_id}
            warns = list(lane_warnings.get(slot, ()))
            entry["auction_score"] = score_dict
            if warns:
                entry["conflict_cone_warnings"] = warns
            dp = entry.get("dispatch_policy")
            if not isinstance(dp, dict):
                dp = {}
                entry["dispatch_policy"] = dp
            dp["auction_score"] = score_dict
            if warns:
                dp["conflict_cone_warnings"] = warns
            ranked_lanes.append(lane)

        # Guarantee zero dropped lanes even if any ID was skipped
        for tid in ordered_ids:
            if tid not in seen_ids:
                ranked_lanes.append(lane_by_id[tid])
        _emit_cell_decision_effect(
            action="plan_manifest_launch_order_with_auction",
            consumer_id="org_bus.auction_planner_consumer",
            activation_mechanism="scripts/org_bus.py:_plan_manifest_launch_order_with_auction",
            before=f"unordered:{len(prepared_lanes)}",
            after=f"auction_ranked:{len(ranked_lanes)}",
            receipt_id=f"auction:{len(ranked_lanes)}",
            effective=True,
            ops_dir=ops_dir,
        )
        return ranked_lanes, all_warnings
    except Exception as exc:
        record_degraded_organ(
            "auction_scheduler",
            exc,
            context="_plan_manifest_launch_order_with_auction",
            ops_dir=ops_dir,
        )
        return list(prepared_lanes), all_warnings


def _is_research_scout_lane(lane: dict[str, Any]) -> bool:
    """Detect whether a prepared manifest lane is a research/scout lane for VoI allocation."""
    entry = lane.get("entry") if isinstance(lane.get("entry"), dict) else {}
    role = str(lane.get("pcp_role") or entry.get("role") or "").strip().lower()
    if role in _RESEARCH_SCOUT_ROLES:
        return True
    tags = {str(t).strip().lower() for t in (lane.get("tags") or entry.get("tags") or ()) if str(t).strip()}
    if tags & _RESEARCH_SCOUT_TAGS:
        return True
    if entry.get("voi_targets"):
        return True
    return False


_PRUNABLE_SCOUT_ROLES = frozenset({"researcher", "scout", "investigator"})


def _is_prunable_voi_scout_lane(lane: dict[str, Any]) -> bool:
    """Only explicit non-L0 scout/researcher/investigator lanes may be dropped by VoI admission."""
    entry = lane.get("entry") if isinstance(lane.get("entry"), dict) else {}
    lvl = str(lane.get("norm_bus_lvl") or lane.get("pcp_level") or entry.get("level") or "").strip().lower()
    if lvl in ("0", "l0", "level0", "level-0", "level_0"):
        return False
    role = str(lane.get("pcp_role") or entry.get("role") or "").strip().lower()
    return role in _PRUNABLE_SCOUT_ROLES


def _voi_skip_reason(val: Any, decision: Any) -> str:
    """Return a deterministic reason code explaining why a scout target was skipped."""
    net_voi = float(getattr(val, "net_voi", 0.0) or 0.0)
    if net_voi < 0.0:
        return "negative_net_voi"
    if net_voi == 0.0:
        return "zero_net_voi"
    stop_reason = str(getattr(decision, "stop_reason", "") or "").strip()
    if stop_reason:
        return stop_reason
    return "marginal_voi_below_cost"


def _apply_voi_scout_allocation(
    prepared_lanes: list[dict[str, Any]],
    *,
    repo_root: pathlib.Path | None = None,
    ops_dir: pathlib.Path | None = None,
    allow_overlap: bool = False,
) -> dict[str, Any] | None:
    """Rank and admit ONLY VoI-selected research/scout lanes, dropping skipped scouts cleanly.

    Cures T6 VoI causal inversion: never concatenates ``decision.selected + decision.skipped``
    back into the launched list. Skipped scouts are logged with reason codes and returned in
    ``skipped_scouts``. Zero-overlap assertions remain strictly fail-closed.
    """
    if not prepared_lanes or _VoIScoutAllocator is None or _VoIScoutTarget is None:
        return None
    scout_positions = [i for i, lane in enumerate(prepared_lanes) if _is_prunable_voi_scout_lane(lane)]
    if not scout_positions:
        return None

    result: dict[str, Any] | None = None
    try:
        targets: list[Any] = []
        pos_by_target_id: dict[str, int] = {}
        lane_by_target_id: dict[str, dict[str, Any]] = {}
        for pos in scout_positions:
            lane = prepared_lanes[pos]
            entry = lane["entry"]
            slot = str(entry.get("slot") or f"scout_{pos}")
            tid = slot if slot not in pos_by_target_id else f"{slot}__{pos}"
            pos_by_target_id[tid] = pos
            lane_by_target_id[tid] = lane

            raw_voi_targets = entry.get("voi_targets")
            owned_globs = [str(g) for g in (entry.get("owned_globs") or ()) if str(g).strip()]
            scanned: list[Any] = []
            if isinstance(raw_voi_targets, list) and raw_voi_targets:
                paths_to_scan = [str(p) for p in raw_voi_targets if str(p).strip()]
                if _scan_repo_targets is not None and repo_root is not None and pathlib.Path(repo_root).is_dir():
                    scanned = _scan_repo_targets(repo_root, paths=paths_to_scan)
            elif owned_globs and _scan_repo_targets is not None and repo_root is not None and pathlib.Path(repo_root).is_dir():
                concrete = [g for g in owned_globs if "*" not in g and "?" not in g]
                if concrete:
                    scanned = _scan_repo_targets(repo_root, paths=concrete)

            if scanned:
                avg_risk = sum(t.posterior_risk_prob for t in scanned) / len(scanned)
                total_impact = sum(t.impact_weight for t in scanned)
                total_tokens = sum(t.estimated_tokens for t in scanned)
                total_secs = sum(t.estimated_seconds for t in scanned)
                targets.append(
                    _VoIScoutTarget(
                        target_id=tid,
                        path_or_topic=str(entry.get("title") or slot),
                        prior_risk_prob=avg_risk,
                        impact_weight=total_impact,
                        estimated_tokens=max(100, total_tokens),
                        estimated_seconds=max(0.5, total_secs),
                        tags=tuple(str(t) for t in (lane.get("tags") or ())),
                    )
                )
            else:
                targets.append(
                    _VoIScoutTarget(
                        target_id=tid,
                        path_or_topic=str(entry.get("title") or slot),
                        prior_risk_prob=float(entry.get("prior_risk_prob") or 0.5),
                        impact_weight=float(entry.get("impact_weight") or 1.0),
                        estimated_tokens=int(entry.get("estimated_tokens") or 1000),
                        estimated_seconds=float(entry.get("estimated_seconds") or 5.0),
                        tags=tuple(str(t) for t in (lane.get("tags") or ())),
                    )
                )

        allocator = _VoIScoutAllocator(targets, use_jev=False)
        decision = allocator.select_next_batch()
        selected_vals = list(decision.selected)
        skipped_vals = list(decision.skipped)
        val_by_tid = {v.target_id: v for v in selected_vals}
        for v in skipped_vals:
            val_by_tid[v.target_id] = v

        # Admit ONLY decision.selected scout lanes in VoI-per-cost order; never re-add skipped.
        selected_scout_lanes = [
            lane_by_target_id[v.target_id]
            for v in selected_vals
            if v.target_id in lane_by_target_id
        ]
        scout_pos_set = set(scout_positions)
        selected_iter = iter(selected_scout_lanes)
        admitted_lanes: list[dict[str, Any]] = []
        for idx, lane in enumerate(prepared_lanes):
            if idx not in scout_pos_set:
                admitted_lanes.append(lane)
                continue
            next_selected = next(selected_iter, None)
            if next_selected is not None:
                admitted_lanes.append(next_selected)
        # Keep any tail selected lanes (defensive guard if ids ever exceeded positions)
        admitted_lanes.extend(selected_iter)
        prepared_lanes[:] = admitted_lanes

        for rank_idx, v in enumerate(selected_vals, start=1):
            lane_match = lane_by_target_id.get(v.target_id)
            if lane_match is None:
                continue
            entry = lane_match["entry"]
            voi_rec = {
                "rank": rank_idx,
                "selected": True,
                "skipped": False,
                "calibration_mode": decision.calibration_mode,
                "valuation": v.to_dict(),
            }
            entry["voi_allocation"] = voi_rec
            dp = entry.get("dispatch_policy")
            if not isinstance(dp, dict):
                dp = {}
                entry["dispatch_policy"] = dp
            dp["voi_allocation"] = voi_rec

        skipped_scouts: list[dict[str, Any]] = []
        for v in skipped_vals:
            reason_code = _voi_skip_reason(v, decision)
            lane_match = lane_by_target_id.get(v.target_id)
            slot_name = str(lane_match["entry"].get("slot") or v.target_id) if lane_match else v.target_id
            if lane_match is not None:
                entry = lane_match["entry"]
                voi_rec = {
                    "rank": None,
                    "selected": False,
                    "skipped": True,
                    "skip_reason": reason_code,
                    "calibration_mode": decision.calibration_mode,
                    "valuation": v.to_dict(),
                }
                entry["voi_allocation"] = voi_rec
                dp = entry.get("dispatch_policy")
                if not isinstance(dp, dict):
                    dp = {}
                    entry["dispatch_policy"] = dp
                dp["voi_allocation"] = voi_rec
            skipped_rec = {
                "slot": slot_name,
                "target_id": v.target_id,
                "status": "skipped_voi",
                "reason": reason_code,
                "net_voi": round(float(v.net_voi), 6),
                "voi_per_cost": round(float(v.voi_per_cost), 6),
                "estimated_tokens": int(v.estimated_tokens),
                "reservation_token": str(lane_match.get("reservation_token") or "") if lane_match else "",
            }
            skipped_scouts.append(skipped_rec)
            print(
                f"[voi-admission] skipped scout {slot_name} (reason={reason_code}, net_voi={skipped_rec['net_voi']})",
                file=sys.stderr,
                flush=True,
            )

        # Transitively defer any surviving lane depending on a skipped/deferred prerequisite.
        blocked_slots = {str(r["slot"]) for r in skipped_scouts if r.get("slot")}
        while blocked_slots:
            newly_blocked: list[dict[str, Any]] = []
            next_admitted: list[dict[str, Any]] = []
            for lane in prepared_lanes:
                ent = lane.get("entry") if isinstance(lane.get("entry"), dict) else {}
                raw_deps = ent.get("depends_on") or ent.get("dependencies") or ()
                deps = [str(d).strip() for d in raw_deps if str(d).strip()] if isinstance(raw_deps, (list, tuple, set)) else []
                hit_dep = next((d for d in deps if d in blocked_slots), None)
                if hit_dep is not None:
                    dep_slot = str(ent.get("slot") or "")
                    dep_reason = f"prerequisite_scout_skipped:{hit_dep}"
                    def_rec = {
                        "slot": dep_slot,
                        "target_id": dep_slot,
                        "status": "deferred_voi_dependency",
                        "reason": dep_reason,
                        "net_voi": None,
                        "voi_per_cost": None,
                        "estimated_tokens": int(ent.get("estimated_tokens") or 0),
                        "reservation_token": str(lane.get("reservation_token") or ""),
                    }
                    skipped_scouts.append(def_rec)
                    newly_blocked.append(def_rec)
                    print(
                        f"[voi-admission] deferred dependent {dep_slot} (reason={dep_reason})",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    next_admitted.append(lane)
            if not newly_blocked:
                break
            prepared_lanes[:] = next_admitted
            blocked_slots.update(str(r["slot"]) for r in newly_blocked if r.get("slot"))

        result = {
            "scout_lane_count": len(scout_positions),
            "selected_count": len(selected_vals),
            "skipped_count": len(skipped_vals),
            "should_stop": bool(decision.should_stop),
            "stop_reason": decision.stop_reason,
            "calibration_mode": decision.calibration_mode,
            "selected_targets": [v.target_id for v in selected_vals],
            "skipped_targets": [v.target_id for v in skipped_vals],
            "skipped_scouts": skipped_scouts,
            "total_expected_voi": round(float(decision.total_expected_voi), 6),
            "total_cost": round(float(decision.total_cost), 6),
            "valuations": {tid: val_by_tid[tid].to_dict() for tid in val_by_tid},
        }
    except Exception as exc:
        record_degraded_organ(
            "voi_scout_allocator",
            exc,
            context="_apply_voi_scout_allocation",
            ops_dir=ops_dir,
        )
        result = None

    # Fail-closed zero-overlap check ALWAYS runs outside the fail-open VoI handler.
    if len(prepared_lanes) >= 2:
        ob = get_org_bus()
        assert_fn = getattr(ob, "assert_no_owned_glob_overlaps", None)
        if callable(assert_fn):
            assert_fn(
                [lane["entry"] for lane in prepared_lanes if isinstance(lane.get("entry"), dict)],
                allow_overlap=allow_overlap,
            )

    if result is not None:
        _emit_cell_decision_effect(
            action="apply_voi_scout_allocation",
            consumer_id="org_bus.voi_allocator_consumer",
            activation_mechanism="scripts/org_bus.py:_apply_voi_scout_allocation",
            before=f"scout_candidates:{result['scout_lane_count']}",
            after=f"admitted:{result['selected_count']}:skipped:{result['skipped_count']}",
            receipt_id=f"voi:{result['selected_count']}:{result['skipped_count']}",
            effective=True,
            ops_dir=ops_dir,
        )

    return result
