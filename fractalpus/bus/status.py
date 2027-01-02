"""Bus command cell: status, metrics."""
from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import pathlib
import sys
import time
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus

_logger = logging.getLogger(__name__)


def _emit_bus_decision_effect(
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
    except (ImportError, OSError, ValueError, TypeError) as exc:
        _logger.debug("status decision effect emitter unavailable: %s", exc)
        return None
    organ_id = "fractalpus.bus.status"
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
        _logger.debug("status decision effect emission failed: %s", exc)
        return None


def _is_staleness_sidecar(path: pathlib.Path) -> bool:
    """Return True for *.staleness and *.staleness.json sidecar files."""
    name = path.name.lower()
    return name.endswith((".staleness", ".staleness.json"))


def _resolve_git_common_repo_root(start: pathlib.Path | None = None) -> pathlib.Path | None:
    """Resolve the primary repo root (handling git worktrees via ``.git`` commondir)."""
    cur = (start or pathlib.Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate
        if dot_git.is_file():
            try:
                raw = dot_git.read_text(encoding="utf-8-sig").strip()
            except OSError:
                return candidate
            if raw.lower().startswith("gitdir:"):
                gitdir_raw = raw.split(":", 1)[1].strip()
                gitdir_path = pathlib.Path(gitdir_raw)
                if not gitdir_path.is_absolute():
                    gitdir_path = (candidate / gitdir_path).resolve()
                commondir_file = gitdir_path / "commondir"
                if commondir_file.is_file():
                    try:
                        cdir_raw = commondir_file.read_text(encoding="utf-8-sig").strip()
                        cdir = pathlib.Path(cdir_raw)
                        if not cdir.is_absolute():
                            cdir = (gitdir_path / cdir).resolve()
                        if cdir.name == ".git":
                            return cdir.parent
                        return cdir
                    except OSError:
                        return candidate
                if gitdir_path.parent.name == "worktrees" and gitdir_path.parent.parent.name == ".git":
                    return gitdir_path.parent.parent.parent
            return candidate
    return None


def _resolve_effective_shifts_dir(
    manifest: dict[str, Any],
    *,
    shifts_dir_arg: str,
    repo_root_arg: str,
    ob: Any,
) -> pathlib.Path | None:
    """Resolve shifts_dir consistently across no-flags, --shifts-dir, and --repo-root."""
    raw_shifts = str(shifts_dir_arg or "").strip()
    if raw_shifts:
        return pathlib.Path(raw_shifts)

    raw_repo = str(repo_root_arg or "").strip()
    if raw_repo:
        repo_path = pathlib.Path(raw_repo)
        direct_shifts = repo_path / ".ops" / "shifts"
        if direct_shifts.is_dir():
            return direct_shifts
        common_root = _resolve_git_common_repo_root(repo_path)
        if common_root is not None:
            common_shifts = common_root / ".ops" / "shifts"
            if common_shifts.is_dir():
                return common_shifts
        return ob._resolve_shifts_dir_for_manifest(manifest, shifts_dir="", repo_root=raw_repo)

    cwd = pathlib.Path.cwd()
    cwd_shifts = cwd / ".ops" / "shifts"
    if cwd_shifts.is_dir():
        return cwd_shifts
    common_root = _resolve_git_common_repo_root(cwd)
    if common_root is not None:
        common_shifts = common_root / ".ops" / "shifts"
        if common_shifts.is_dir():
            return common_shifts
    return ob._resolve_shifts_dir_for_manifest(manifest, shifts_dir="", repo_root="")


def _read_json_dict_bom_safe_checked(path: pathlib.Path) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object from *path*, tolerating a leading UTF-8 BOM.

    Returns ``(data, had_error)``.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None, True
    if not isinstance(data, dict):
        return None, True
    return data, False


def _read_json_dict_bom_safe(path: pathlib.Path) -> dict[str, Any] | None:
    """Read a JSON object from *path*, tolerating a leading UTF-8 BOM."""
    data, _ = _read_json_dict_bom_safe_checked(path)
    return data


def _safe_dict_local(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_list_local(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _is_nonempty_str_local(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_card_timestamp(src: dict[str, Any]) -> bool:
    """Return True if *src* carries at least one non-empty timestamp string."""
    return any(
        _is_nonempty_str_local(src.get(k))
        for k in ("updated_utc", "launch_utc", "created_utc", "completed_utc")
    )


def _load_status_cfg_once() -> dict[str, Any]:
    """Load config once per status call; return {} on failure to prevent per-slot retries."""
    try:
        from scripts import config_loader

        loaded = config_loader.load_config()
        return loaded if isinstance(loaded, dict) else {}
    except (ImportError, OSError, json.JSONDecodeError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("status config load failed; using defaults: %s", exc)
        return {}


def _compute_zone_with_cfg(watchdog_zone_fn: Any, steps: int | None, cfg: dict[str, Any]) -> str:
    """Invoke watchdog_zone_fn with pre-resolved cfg, falling back to 1-arg for test stubs."""
    if steps is None:
        return "UNKNOWN"
    try:
        return watchdog_zone_fn(steps, cfg=cfg)
    except TypeError:
        return watchdog_zone_fn(steps)


def _is_stale_age_card_local(
    card: dict[str, Any],
    *,
    max_age_hours: float | None = None,
    now_dt: datetime | None = None,
) -> bool:
    if max_age_hours is None or max_age_hours <= 0:
        return False
    raw_ts = (
        card.get("updated_utc")
        or card.get("launch_utc")
        or card.get("created_utc")
        or card.get("completed_utc")
    )
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return False
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ref = now_dt or datetime.now(timezone.utc)
    return (ref - parsed).total_seconds() > max_age_hours * 3600.0


def _resolve_ob_attr(ob: Any, name: str, fallback: Any = None) -> Any:
    """Return an explicitly defined/patched attribute on ``ob`` without triggering lazy ``__getattr__``."""
    ob_dict = getattr(ob, "__dict__", None)
    if isinstance(ob_dict, dict) and name in ob_dict:
        return ob_dict[name]
    if fallback is not None:
        return fallback
    return getattr(ob, name)


def _norm_file_key(path_str: str) -> str:
    return os.path.normcase(os.path.abspath(path_str))


def _is_staleness_name(name: str) -> bool:
    return name.lower().endswith((".staleness", ".staleness.json"))


def _collect_archived_shift_keys(
    search_dirs: list[pathlib.Path],
    *,
    include_retired: bool = True,
) -> tuple[set[str], set[str], set[str], dict[str, dict[str, Any]], int]:
    """Collect archived/retired shift keys, cards, and parse error count.

    When ``include_retired`` is False, derives archived CIDs from filenames via
    ``os.scandir`` without opening/parsing archived JSON files.
    """
    archived_cids: set[str] = set()
    archived_slots: set[str] = set()
    archived_slot_only: set[str] = set()
    archived_cards: dict[str, dict[str, Any]] = {}
    parse_errors = 0
    seen_files: set[str] = set()
    for sdir in search_dirs:
        for bucket in ("archive", "retired"):
            bdir = os.path.join(str(sdir), bucket)
            if not os.path.isdir(bdir):
                continue
            stack: list[str] = [bdir]
            while stack:
                cur_dir = stack.pop()
                try:
                    with os.scandir(cur_dir) as it:
                        entries = list(it)
                except OSError:
                    continue
                subdirs: list[str] = []
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    name = entry.name
                    if not name.endswith(".json") or _is_staleness_name(name):
                        continue
                    key = _norm_file_key(entry.path)
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    if not include_retired:
                        if name != "pcp_card.json":
                            stem = name[:-5].strip()
                            if stem:
                                archived_cids.add(stem)
                        continue
                    cp = pathlib.Path(entry.path)
                    card, had_err = _read_json_dict_bom_safe_checked(cp)
                    if had_err or card is None:
                        parse_errors += 1
                        continue
                    raw_cid = str(card.get("conversation_id") or "").strip()
                    raw_slot = str(card.get("slot") or "").strip()
                    if not raw_cid and name != "pcp_card.json":
                        raw_cid = cp.stem.strip()
                    if raw_cid:
                        archived_cids.add(raw_cid)
                        enriched = dict(card)
                        enriched.setdefault("conversation_id", raw_cid)
                        enriched["retired"] = True
                        if not enriched.get("status"):
                            enriched["status"] = "RETIRED"
                        archived_cards[raw_cid] = enriched
                    if raw_slot:
                        archived_slots.add(raw_slot)
                        if not raw_cid:
                            archived_slot_only.add(raw_slot)
                if subdirs:
                    stack.extend(sorted(subdirs, reverse=True))
    return archived_cids, archived_slots, archived_slot_only, archived_cards, parse_errors


def _load_shift_cards_with_errors(
    shifts_dir: pathlib.Path | str | None,
    *,
    repo_root: pathlib.Path | str | None = None,
    include_retired: bool = True,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Read shift cards across shifts_dir, active/, retired/, archive/, and runs/.

    Returns ``(cards_by_cid, parse_errors)``.
    """
    cards_by_cid: dict[str, dict[str, Any]] = {}
    search_dirs: list[pathlib.Path] = []
    seen_dirs: set[str] = set()
    shifts_path = (
        pathlib.Path(shifts_dir)
        if shifts_dir is not None and not isinstance(shifts_dir, pathlib.Path)
        else shifts_dir
    )
    candidates: list[pathlib.Path | None] = [shifts_path]
    if repo_root is not None and str(repo_root).strip():
        candidates.append(pathlib.Path(repo_root) / ".ops" / "shifts")
    if shifts_path is None and (repo_root is None or not str(repo_root).strip()):
        cwd = pathlib.Path.cwd()
        candidates.append(cwd / ".ops" / "shifts")
        common_root = _resolve_git_common_repo_root(cwd)
        if common_root is not None:
            candidates.append(common_root / ".ops" / "shifts")
    for cand in candidates:
        if cand is None:
            continue
        dir_key = _norm_file_key(str(cand))
        if dir_key not in seen_dirs and cand.is_dir():
            seen_dirs.add(dir_key)
            search_dirs.append(cand)

    (
        archived_cids,
        archived_slots,
        archived_slot_only,
        archived_cards,
        parse_errors,
    ) = _collect_archived_shift_keys(search_dirs, include_retired=include_retired)

    primary_paths: list[pathlib.Path] = []
    pcp_paths: list[pathlib.Path] = []
    for sdir in search_dirs:
        sdir_str = str(sdir)
        try:
            with os.scandir(sdir_str) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if name.endswith(".json") and not _is_staleness_name(name):
                                primary_paths.append(pathlib.Path(entry.path))
                        elif entry.is_dir(follow_symlinks=False):
                            lower_name = name.lower()
                            if lower_name == "active":
                                try:
                                    with os.scandir(entry.path) as act_it:
                                        for act_entry in act_it:
                                            aname = act_entry.name
                                            if (
                                                aname.endswith(".json")
                                                and not _is_staleness_name(aname)
                                                and act_entry.is_file(follow_symlinks=False)
                                            ):
                                                primary_paths.append(pathlib.Path(act_entry.path))
                                except OSError:
                                    pass
                            elif lower_name not in ("archive", "retired"):
                                cand_pcp = os.path.join(entry.path, "pcp_card.json")
                                if os.path.isfile(cand_pcp):
                                    pcp_paths.append(pathlib.Path(cand_pcp))
                    except OSError:
                        continue
        except OSError:
            pass
        runs_dir = os.path.join(str(sdir.parent), "runs")
        if os.path.isdir(runs_dir):
            try:
                with os.scandir(runs_dir) as r_it:
                    for r_entry in r_it:
                        try:
                            if r_entry.is_dir(follow_symlinks=False):
                                cand_pcp = os.path.join(r_entry.path, "pcp_card.json")
                                if os.path.isfile(cand_pcp):
                                    pcp_paths.append(pathlib.Path(cand_pcp))
                        except OSError:
                            continue
            except OSError:
                pass

    primary_paths.sort(key=lambda p: p.name)
    pcp_paths.sort(key=lambda p: str(p))

    seen_files: set[str] = set()
    for cp in primary_paths:
        key = _norm_file_key(str(cp))
        if key in seen_files:
            continue
        seen_files.add(key)
        card, had_err = _read_json_dict_bom_safe_checked(cp)
        if had_err or card is None:
            parse_errors += 1
            continue
        raw_cid = str(card.get("conversation_id") or "").strip()
        raw_slot = str(card.get("slot") or "").strip()
        if not raw_cid and not raw_slot:
            continue
        if not raw_cid and cp.name != "pcp_card.json":
            raw_cid = cp.stem.strip()
        if raw_cid:
            cards_by_cid[raw_cid] = card

    for cp in pcp_paths:
        key = _norm_file_key(str(cp))
        if key in seen_files:
            continue
        seen_files.add(key)
        card, had_err = _read_json_dict_bom_safe_checked(cp)
        if had_err or card is None:
            parse_errors += 1
            continue
        raw_cid = str(card.get("conversation_id") or "").strip()
        raw_slot = str(card.get("slot") or "").strip()
        if not raw_cid and not raw_slot:
            continue
        if raw_cid and raw_cid in archived_cids:
            continue
        if not raw_cid and raw_slot and raw_slot in archived_slots:
            continue
        if raw_slot and raw_slot in archived_slot_only and raw_cid not in cards_by_cid:
            continue
        if raw_cid and raw_cid not in cards_by_cid:
            cards_by_cid[raw_cid] = card

    if include_retired:
        for arch_cid, arch_card in archived_cards.items():
            if arch_cid not in cards_by_cid:
                cards_by_cid[arch_cid] = arch_card

    return cards_by_cid, parse_errors


def _load_shift_cards_map(
    shifts_dir: pathlib.Path | str | None,
    *,
    repo_root: pathlib.Path | str | None = None,
    include_retired: bool = True,
) -> dict[str, dict[str, Any]]:
    """Read all valid JSON shift cards across shifts_dir, active/, retired/, and <ops_dir>/runs/."""
    cards_by_cid, _ = _load_shift_cards_with_errors(
        shifts_dir,
        repo_root=repo_root,
        include_retired=include_retired,
    )
    return cards_by_cid


def _build_status_tree(
    manifest: dict[str, Any],
    *,
    shifts_dir: pathlib.Path | None = None,
    include_retired: bool = False,
    max_age_hours: float | None = None,
) -> dict[str, Any]:
    """Build a hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3) iteratively from manifest + shift cards."""
    ob = resolve_org_bus()
    cards_by_cid = _load_shift_cards_map(shifts_dir, include_retired=include_retired)
    safe_dict_fn = _resolve_ob_attr(ob, "_safe_dict", _safe_dict_local)
    safe_list_fn = _resolve_ob_attr(ob, "_safe_list", _safe_list_local)
    is_retired_fn = _resolve_ob_attr(ob, "_is_retired_card", _is_card_retired_local)
    is_stale_fn = _resolve_ob_attr(ob, "_is_stale_age_card", _is_stale_age_card_local)
    is_nonempty_str_fn = _resolve_ob_attr(ob, "_is_nonempty_str", _is_nonempty_str_local)
    manifest_d = safe_dict_fn(manifest)
    now_dt = datetime.now(timezone.utc)
    status_cfg: dict[str, Any] | None = None
    watchdog_zone_fn = _resolve_ob_attr(ob, "_compute_watchdog_zone")

    def _zone_for_steps(steps_val: int | None) -> str:
        nonlocal status_cfg
        if steps_val is None:
            return "UNKNOWN"
        if status_cfg is None:
            status_cfg = _load_status_cfg_once()
        return _compute_zone_with_cfg(watchdog_zone_fn, steps_val, status_cfg)

    manifest_parent = str(
        manifest_d.get("parent_conversation_id") or manifest_d.get("parent_cid") or ""
    ).strip()

    nodes: dict[str, dict[str, Any]] = {}
    extra_nodes: list[dict[str, Any]] = []

    def _fetch_node_rpc(item: tuple[str, dict[str, Any] | None, dict[str, Any] | None, bool]) -> tuple[str | None, int | None]:
        req_cid, req_card, req_entry, need_state = item
        fetched_state: str | None = None
        if need_state and req_cid:
            fetched_state = ob.get_conv_state(req_cid)
        fetched_steps = ob._resolve_live_steps(req_cid, card=req_card, entry=req_entry)
        return fetched_state, fetched_steps

    # Pre-collect unique node CIDs requiring live RPC state / step resolution and fetch concurrently.
    rpc_requests: dict[str, tuple[str, dict[str, Any] | None, dict[str, Any] | None, bool]] = {}
    manifest_entries = [e for e in safe_list_fn(manifest_d.get("conversations")) if isinstance(e, dict)]
    for e in manifest_entries:
        e_cid = str(e.get("conversation_id") or "").strip()
        if not e_cid or e_cid in rpc_requests:
            continue
        card = safe_dict_fn(cards_by_cid.get(e_cid))
        is_retired = is_retired_fn(e) or is_retired_fn(card)
        if is_retired and not include_retired:
            continue
        if not include_retired and max_age_hours is not None and max_age_hours > 0:
            has_entry_ts = any(is_nonempty_str_fn(e.get(k)) for k in ("updated_utc", "launch_utc", "created_utc"))
            age_src = e if has_entry_ts else card
            if is_stale_fn(age_src, max_age_hours=max_age_hours, now_dt=now_dt):
                continue
        need_state = not bool(e.get("status")) and not bool(card.get("status"))
        rpc_requests[e_cid] = (e_cid, card, e, need_state)

    for card_cid, card in cards_by_cid.items():
        if not card_cid or card_cid in rpc_requests or not isinstance(card, dict):
            continue
        is_retired = is_retired_fn(card)
        if is_retired and not include_retired:
            continue
        if not include_retired and is_stale_fn(card, max_age_hours=max_age_hours, now_dt=now_dt):
            continue
        need_state = not bool(card.get("status"))
        rpc_requests[card_cid] = (card_cid, card, None, need_state)

    prefetched_rpc: dict[str, tuple[str | None, int | None]] = {}
    if rpc_requests:
        req_items = list(rpc_requests.values())
        if ob.parallel_fetch_status is not None and len(req_items) > 1:
            dynamic_workers = max(1, min(len(req_items), max(1, (os.cpu_count() or 1) * 2)))
            rpc_results = ob.parallel_fetch_status(
                req_items,
                _fetch_node_rpc,
                max_workers=dynamic_workers,
                timeout_s=10.0,
            )
            for res in rpc_results:
                r_cid = res.item[0]
                if res.ok and isinstance(res.value, tuple):
                    prefetched_rpc[r_cid] = res.value
                else:
                    err_label = "ERR(TimeoutError)" if res.timed_out else "ERR(RpcError)"
                    prefetched_rpc[r_cid] = (err_label, None)
        else:
            for req in req_items:
                r_cid = req[0]
                try:
                    prefetched_rpc[r_cid] = _fetch_node_rpc(req)
                except Exception as exc:  # noqa: BLE001
                    prefetched_rpc[r_cid] = (f"ERR({type(exc).__name__})", None)

    def _node_from_entry(e: dict[str, Any]) -> dict[str, Any] | None:
        cid = str(e.get("conversation_id") or "").strip()
        card = ob._safe_dict(cards_by_cid.get(cid)) if cid else {}
        is_retired = ob._is_retired_card(e) or ob._is_retired_card(card)
        if is_retired and not include_retired:
            return None
        if not include_retired and max_age_hours is not None and max_age_hours > 0:
            # Prefer entry timestamp when present, otherwise fall back to card timestamp.
            has_entry_ts = any(ob._is_nonempty_str(e.get(k)) for k in ("updated_utc", "launch_utc", "created_utc"))
            age_src = e if has_entry_ts else card
            if ob._is_stale_age_card(age_src, max_age_hours=max_age_hours, now_dt=now_dt):
                return None
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        tags = list(ob._safe_list(e.get("tags")))
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = ob._infer_level_and_role(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = ob._format_level_display(ob.normalize_bus_level(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, _ = (
            ob._check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        pf_state, pf_steps = prefetched_rpc.get(cid, (None, None)) if cid else (None, None)
        if done_ok:
            status = "DONE"
        elif e.get("status"):
            status = str(e["status"])
        elif card.get("status"):
            status = str(card["status"])
        elif cid:
            status = pf_state if pf_state is not None else ob.get_conv_state(cid)
        else:
            status = "UNLAUNCHED"
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = pf_steps if cid in prefetched_rpc else ob._resolve_live_steps(cid, card=card, entry=e)
        watchdog_zone = _zone_for_steps(steps)
        model = ob._resolve_entry_model(e, card)
        issue = ob._extract_issue_label(e, card)
        return {
            "conversation_id": cid,
            "slot": slot,
            "level": lvl_disp,
            "role": role,
            "model": model,
            "issue": issue,
            "status": status,
            "parent_conversation_id": parent_cid,
            "parent_cid": parent_cid,
            "steps": steps,
            "watchdog_zone": watchdog_zone,
            "retired": is_retired,
            "depth": 0,
            "children": [],
        }

    for e in manifest_entries:
        node = _node_from_entry(e)
        if node is None:
            continue
        cid = node["conversation_id"]
        if cid and cid not in nodes:
            nodes[cid] = node
        else:
            # Keep duplicate CIDs and anonymous entries instead of silently dropping them.
            extra_nodes.append(node)

    # Pull in descendant shift cards from shifts_dir (supports discovering L2/L3 cards under manifest L1/L2s).
    added = True
    while added:
        added = False
        for card_cid, card in cards_by_cid.items():
            if card_cid in nodes or not isinstance(card, dict):
                continue
            is_retired = ob._is_retired_card(card)
            if is_retired and not include_retired:
                continue
            if not include_retired and ob._is_stale_age_card(card, max_age_hours=max_age_hours, now_dt=now_dt):
                continue
            parent_cid = str(card.get("parent_conversation_id") or "").strip()
            if parent_cid and parent_cid in nodes:
                slot = str(card.get("slot") or "").strip()
                title = str(card.get("title") or "")
                inf_lvl, inf_role = ob._infer_level_and_role(slot=slot, title=title)
                raw_lvl = str(card.get("level") or inf_lvl).strip()
                try:
                    lvl_disp = ob._format_level_display(ob.normalize_bus_level(raw_lvl))
                except ValueError:
                    lvl_disp = raw_lvl
                role = str(card.get("composable_role") or card.get("role") or inf_role).strip()
                dp = pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
                done_ok, _ = (
                    ob._check_matching_done_sentinel(dp, expected_cid=card_cid, expected_slot=slot)
                    if dp
                    else (False, "missing")
                )
                pf_state, pf_steps = prefetched_rpc.get(card_cid, (None, None))
                fallback_state = str(card.get("status") or (pf_state if pf_state is not None else ob.get_conv_state(card_cid)))
                status = "DONE" if done_ok else fallback_state
                eff_parent = parent_cid if parent_cid != card_cid else ""
                steps = pf_steps if card_cid in prefetched_rpc else ob._resolve_live_steps(card_cid, card=card, entry=None)
                watchdog_zone = _zone_for_steps(steps)
                model = ob._resolve_entry_model({}, card)
                nodes[card_cid] = {
                    "conversation_id": card_cid,
                    "slot": slot,
                    "level": lvl_disp,
                    "role": role,
                    "model": model,
                    "issue": ob._extract_issue_label({}, card),
                    "status": status,
                    "parent_conversation_id": eff_parent,
                    "parent_cid": eff_parent,
                    "steps": steps,
                    "watchdog_zone": watchdog_zone,
                    "retired": is_retired,
                    "depth": 0,
                    "children": [],
                }
                added = True

    all_nodes = list(nodes.values()) + extra_nodes
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for node in all_nodes:
        parent_cid = node["parent_conversation_id"]
        if parent_cid and parent_cid in nodes and parent_cid != node["conversation_id"]:
            children_map.setdefault(parent_cid, []).append(node)
        else:
            roots.append(node)

    def _sort_key(n: dict[str, Any]) -> tuple[str, str]:
        return (n["slot"], n["conversation_id"])

    roots.sort(key=_sort_key)
    max_depth = 0
    total_nodes = 0
    visited_obj_ids: set[int] = set()
    expanded_parent_cids: set[str] = set()

    def _assign_iterative(start_node: dict[str, Any], start_depth: int) -> None:
        nonlocal max_depth, total_nodes
        stack: list[tuple[dict[str, Any], int]] = [(start_node, start_depth)]
        queued_obj_ids: set[int] = {id(start_node)}
        while stack:
            node, depth = stack.pop()
            nid = id(node)
            if nid in visited_obj_ids:
                continue
            visited_obj_ids.add(nid)
            node["depth"] = depth
            max_depth = max(max_depth, depth)
            total_nodes += 1
            cid = node["conversation_id"]
            if cid and cid not in expanded_parent_cids:
                expanded_parent_cids.add(cid)
                kids = [
                    k for k in sorted(children_map.get(cid, []), key=_sort_key)
                    if id(k) not in visited_obj_ids and id(k) not in queued_obj_ids
                ]
            else:
                kids = []
            node["children"] = kids
            for kid in reversed(kids):
                queued_obj_ids.add(id(kid))
                stack.append((kid, depth + 1))

    for root in roots:
        _assign_iterative(root, 0)

    # Guard against pure parent cycles with no root: break any unvisited nodes into roots.
    for node in sorted(all_nodes, key=_sort_key):
        if id(node) not in visited_obj_ids:
            roots.append(node)
            _assign_iterative(node, 0)

    return {
        "roots": roots,
        "max_depth": max_depth,
        "total_nodes": total_nodes,
    }


def _load_and_merge_manifests(manifest_paths: list[str]) -> dict[str, Any]:
    """Load one or more manifest JSON files and merge conversations cleanly."""
    ob = resolve_org_bus()
    merged_convs: list[dict[str, Any]] = []
    seen_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    parents_seen: list[str] = []
    merged_meta: dict[str, Any] = {}

    for raw_path in manifest_paths:
        loaded = json.loads(pathlib.Path(raw_path).resolve().read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            continue
        for key in ("shifts_dir", "repo_root"):
            val = str(loaded.get(key) or "").strip()
            if val and key not in merged_meta:
                merged_meta[key] = val
        m_parent = str(
            loaded.get("parent_conversation_id") or loaded.get("parent_cid") or ""
        ).strip()
        parents_seen.append(m_parent)
        for item in ob._safe_list(loaded.get("conversations")):
            if not isinstance(item, dict):
                continue
            entry = copy.deepcopy(item)
            cid = str(entry.get("conversation_id") or "").strip()
            if m_parent and cid != m_parent and not str(
                entry.get("parent_conversation_id") or entry.get("parent_cid") or ""
            ).strip():
                entry["parent_conversation_id"] = m_parent
                entry["parent_cid"] = m_parent
            slot = str(entry.get("slot") or "").strip()
            dedup_key = ("cid", cid) if cid else ("slot", slot)
            existing = seen_by_key.get(dedup_key)
            if existing is not None:
                for field, value in entry.items():
                    if value in (None, "", [], {}):
                        continue
                    cur = existing.get(field)
                    if cur in (None, "", [], {}):
                        existing[field] = value
                continue
            seen_by_key[dedup_key] = entry
            merged_convs.append(entry)

    unique_parents = list(dict.fromkeys(parents_seen))
    merged: dict[str, Any] = dict(merged_meta)
    if len(unique_parents) == 1 and unique_parents[0]:
        merged["parent_conversation_id"] = unique_parents[0]
    merged["conversations"] = merged_convs
    return merged


def cmd_status(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    t0 = time.monotonic()
    manifest_paths = ob._normalize_manifest_paths(getattr(args, "manifest", None))
    is_summary = bool(getattr(args, "summary", False))
    only_active = bool(getattr(args, "only_active", False))
    include_retired = (
        False
        if only_active
        else bool(
            getattr(args, "include_retired", False)
            or getattr(args, "all", False)
            or is_summary
        )
    )
    max_age_arg = getattr(args, "max_age_hours", 24.0)
    max_age_hours: float | None = None
    if not include_retired:
        if max_age_arg is None:
            max_age_hours = 24.0
        else:
            try:
                parsed_max_age = float(max_age_arg)
            except (TypeError, ValueError):
                print(
                    f"ERROR: invalid --max-age-hours {max_age_arg!r}; must be a finite number >= 0",
                    file=sys.stderr,
                )
                return 2
            if not math.isfinite(parsed_max_age) or parsed_max_age < 0.0:
                print(
                    f"ERROR: invalid --max-age-hours {max_age_arg!r}; must be a finite number >= 0",
                    file=sys.stderr,
                )
                return 2
            max_age_hours = parsed_max_age
    if manifest_paths:
        try:
            manifest = _load_and_merge_manifests(manifest_paths)
        except (OSError, ValueError, TypeError) as exc:
            print(f"ERROR: failed to load manifest(s): {exc}", file=sys.stderr)
            return 2
    else:
        manifest = {"conversations": []}
    repo_root_arg = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = _resolve_effective_shifts_dir(
        manifest,
        shifts_dir_arg=str(getattr(args, "shifts_dir", "") or ""),
        repo_root_arg=repo_root_arg,
        ob=ob,
    )
    ops_hint: pathlib.Path | None = (
        (pathlib.Path(repo_root_arg) / ".ops")
        if repo_root_arg
        else (shifts_dir.parent if shifts_dir is not None and str(shifts_dir).strip() else None)
    )
    cards_by_cid, parse_errors = _load_shift_cards_with_errors(
        shifts_dir, repo_root=repo_root_arg or None, include_retired=include_retired
    )
    safe_dict_fn = _resolve_ob_attr(ob, "_safe_dict", _safe_dict_local)
    safe_list_fn = _resolve_ob_attr(ob, "_safe_list", _safe_list_local)
    is_retired_fn = _resolve_ob_attr(ob, "_is_retired_card", _is_card_retired_local)
    is_stale_fn = _resolve_ob_attr(ob, "_is_stale_age_card", _is_stale_age_card_local)
    now_dt = datetime.now(timezone.utc)
    if not manifest_paths:
        entries = [
            card for card in sorted(
                cards_by_cid.values(),
                key=lambda c: (str(c.get("slot") or ""), str(c.get("conversation_id") or "")),
            )
            if include_retired or (
                not is_retired_fn(card)
                and not is_stale_fn(card, max_age_hours=max_age_hours, now_dt=now_dt)
            )
        ]
        manifest["conversations"] = entries
    if bool(getattr(args, "tree", False)):
        tree = _build_status_tree(
            manifest,
            shifts_dir=shifts_dir,
            include_retired=include_retired,
            max_age_hours=max_age_hours,
        )
        if bool(getattr(args, "json", False)) and not bool(getattr(args, "ascii", False)):
            tree_payload = dict(tree)
            tree_payload["control_plane"] = {
                "budget_ledger": ob.get_budget_ledger_summary(),
                "circuit_breakers": ob.get_cs_circuit_summary(),
            }
            print(json.dumps(tree_payload, indent=2), flush=True)
        else:
            rendered_tree = ob._render_status_tree_ascii(tree)
            if not str(rendered_tree or "").strip():
                rendered_tree = "(no shift lanes found)"
            print(rendered_tree, flush=True)
        total_nodes = tree.get("total_nodes", 0)
        _emit_bus_decision_effect(
            action="cmd_status",
            effective=True,
            consumer_id="org_bus.status_cli_consumer",
            activation_mechanism="fractalpus.bus.status:cmd_status",
            before="status_requested",
            after=f"rendered:tree:{total_nodes}",
            receipt_id=f"status:tree:{total_nodes}",
            ops_dir=ops_hint,
            detail={"mode": "tree", "total_nodes": total_nodes},
        )
        return 0
    manifest_parent = str(
        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
    ).strip()
    try:
        raw_budget_s = float(os.environ.get("FRACTALPUS_STATUS_TIMEOUT_S", "1.5"))
        status_budget_s = max(0.2, raw_budget_s) if (math.isfinite(raw_budget_s) and raw_budget_s > 0.0) else 1.5
    except (TypeError, ValueError):
        status_budget_s = 1.5
    status_deadline = time.monotonic() + status_budget_s
    rpc_dead = False
    rows = []
    infer_level_role_fn = _resolve_ob_attr(ob, "_infer_level_and_role")
    format_level_fn = _resolve_ob_attr(ob, "_format_level_display")
    normalize_level_fn = _resolve_ob_attr(ob, "normalize_bus_level")
    check_done_fn = _resolve_ob_attr(ob, "_check_matching_done_sentinel")
    resolve_steps_fn = _resolve_ob_attr(ob, "_resolve_live_steps")
    resolve_model_fn = _resolve_ob_attr(ob, "_resolve_entry_model")
    watchdog_zone_fn = _resolve_ob_attr(ob, "_compute_watchdog_zone")
    get_conv_state_fn = _resolve_ob_attr(ob, "get_conv_state")
    status_cs_timeout_fn = _resolve_ob_attr(ob, "_status_cs_timeout_s")
    status_cfg: dict[str, Any] | None = None
    filter_stale_unknown = (not include_retired) and (max_age_hours is not None) and (max_age_hours > 0.0)
    for e in safe_list_fn(manifest.get("conversations")):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("conversation_id") or "").strip()
        card = safe_dict_fn(cards_by_cid.get(cid)) if cid else {}
        is_retired = is_retired_fn(e) or is_retired_fn(card)
        if is_retired and not include_retired:
            continue
        age_src = e if _has_card_timestamp(e) else card
        if filter_stale_unknown and is_stale_fn(age_src, max_age_hours=max_age_hours, now_dt=now_dt):
            continue
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        if not cid and not slot:
            continue
        if slot.lower().endswith((".staleness", ".staleness.json")):
            continue
        tags = list(safe_list_fn(e.get("tags")))
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = infer_level_role_fn(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = format_level_fn(normalize_level_fn(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, done_state = (
            check_done_fn(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        if done_ok:
            status = "DONE"
            run_state = "DONE"
        elif e.get("status"):
            status = str(e["status"])
            run_state = status
        elif card.get("status"):
            status = str(card["status"])
            run_state = status
        elif cid:
            remaining_s = status_deadline - time.monotonic()
            if rpc_dead or remaining_s <= 0.05:
                run_state = "UNKNOWN"
            else:
                try:
                    run_state = get_conv_state_fn(cid, timeout=min(status_cs_timeout_fn(), remaining_s))
                except TypeError:
                    run_state = get_conv_state_fn(cid)
                if run_state.startswith("ERR("):
                    rpc_dead = True
            status = run_state
        else:
            run_state = "UNLAUNCHED"
            status = "UNLAUNCHED"
        if (
            filter_stale_unknown
            and (run_state == "UNKNOWN" or run_state.startswith("ERR("))
            and not _has_card_timestamp(age_src)
        ):
            continue
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = resolve_steps_fn(cid, card=card, entry=e)
        if steps is None:
            watchdog_zone = "UNKNOWN"
        else:
            if status_cfg is None:
                status_cfg = _load_status_cfg_once()
            watchdog_zone = _compute_zone_with_cfg(watchdog_zone_fn, steps, status_cfg)
        rows.append({
            "slot": slot,
            "conversation_id": cid,
            "run_state": run_state,
            "has_done": done_ok,
            "done_state": done_state,
            "model": resolve_model_fn(e, card),
            "parent_cid": parent_cid,
            "level": lvl_disp,
            "role": role,
            "steps": steps,
            "watchdog_zone": watchdog_zone,
            "status": status,
            "retired": is_retired,
        })
    if bool(getattr(args, "summary", False)):
        summary = _summarize_status_rows(
            rows,
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
            ob=ob,
            parse_errors=parse_errors,
        )
        print(json.dumps(summary, separators=(",", ":")), flush=True)
        _emit_bus_decision_effect(
            action="cmd_status",
            effective=True,
            consumer_id="org_bus.status_cli_consumer",
            activation_mechanism="fractalpus.bus.status:cmd_status",
            before="status_requested",
            after=f"rendered:summary:{summary['total']}",
            receipt_id=f"status:summary:{summary['total']}",
            ops_dir=ops_hint,
            detail={"mode": "summary", "total": summary["total"]},
        )
        return 0
    if str(getattr(args, "format", "json") or "json") == "table":
        rendered_table = ob._render_status_table(rows)
        if not str(rendered_table or "").strip():
            rendered_table = "(no shift lanes found)"
        print(rendered_table, flush=True)
        _emit_bus_decision_effect(
            action="cmd_status",
            effective=True,
            consumer_id="org_bus.status_cli_consumer",
            activation_mechanism="fractalpus.bus.status:cmd_status",
            before="status_requested",
            after=f"rendered:table:{len(rows)}",
            receipt_id=f"status:table:{len(rows)}",
            ops_dir=ops_hint,
            detail={"mode": "table", "rows": len(rows)},
        )
        return 0
    if parse_errors > 0:
        print(f"WARNING: bus status encountered {parse_errors} parse error(s) reading shift cards", file=sys.stderr)
    print(json.dumps(rows, indent=2), flush=True)
    _emit_bus_decision_effect(
        action="cmd_status",
        effective=True,
        consumer_id="org_bus.status_cli_consumer",
        activation_mechanism="fractalpus.bus.status:cmd_status",
        before="status_requested",
        after=f"rendered:json:{len(rows)}",
        receipt_id=f"status:json:{len(rows)}",
        ops_dir=ops_hint,
        detail={"mode": "json", "rows": len(rows)},
    )
    return 0


def _summarize_status_rows(
    rows: list[dict[str, Any]],
    *,
    elapsed_ms: float,
    ob: Any,
    parse_errors: int = 0,
) -> dict[str, Any]:
    """Build the unified --summary payload directly from cmd_status rows."""
    active_n = done_n = failed_n = retired_n = unresolved_n = 0
    by_level: dict[str, int] = {}
    for r in rows:
        lvl = str(r.get("level") or "unknown")
        by_level[lvl] = by_level.get(lvl, 0) + 1
        st_u = str(r.get("status") or r.get("run_state") or "").strip().upper()
        if r.get("retired") or st_u in ("RETIRED", "ARCHIVED"):
            retired_n += 1
            continue
        if r.get("has_done") or st_u in ("DONE", "COMPLETED"):
            done_n += 1
        elif st_u.startswith("ERR") or st_u in ("FAILED", "ERROR", "CRASHED", "BLOCKED", "TIMED_OUT"):
            failed_n += 1
        elif st_u in ("UNKNOWN", "UNLAUNCHED", "MISSING", ""):
            unresolved_n += 1
        else:
            active_n += 1
    safe_elapsed_ms = elapsed_ms if (math.isfinite(elapsed_ms) and elapsed_ms >= 0.0) else 0.0
    return {
        "total": len(rows),
        "active": active_n,
        "done": done_n,
        "failed": failed_n,
        "retired": retired_n,
        "unresolved": unresolved_n,
        "parse_errors": max(0, int(parse_errors)),
        "by_level": by_level,
        "elapsed_ms": safe_elapsed_ms,
        "control_plane": {
            "budget_ledger": ob.get_budget_ledger_summary(),
            "circuit_breakers": ob.get_cs_circuit_summary(),
        },
    }


def _normalize_summary_level(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return "unknown"
    upper = text.upper()
    if upper in ("L0", "L1", "L2", "L3"):
        return upper
    return text.lower()


def _is_card_retired_local(card: dict[str, Any]) -> bool:
    status_l = str(card.get("status") or card.get("run_state") or "").strip().lower()
    title_u = str(card.get("title") or "").upper()
    return (
        status_l in ("retired", "archived")
        or bool(card.get("retired"))
        or bool(card.get("retired_utc"))
        or bool(card.get("archived"))
        or "[SHIFT-ENDED]" in title_u
    )


def _card_has_matching_done_local(card: dict[str, Any]) -> bool:
    raw_dp = card.get("done_sentinel")
    if not raw_dp:
        return False
    dp = pathlib.Path(str(raw_dp))
    if not dp.is_file():
        return False
    payload, had_err = _read_json_dict_bom_safe_checked(dp)
    if had_err or payload is None:
        return False
    expected_cid = str(card.get("conversation_id") or "").strip()
    actual_cid = str(payload.get("conversation_id") or "").strip()
    return not (expected_cid and actual_cid and expected_cid != actual_cid)


def _plural_lanes(count: int, noun: str = "lane") -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _derive_swarm_next_action(
    *,
    active: int,
    completed: int,
    blocked: int,
    retired: int,
    unresolved: int,
    parse_errors: int,
) -> str:
    if blocked > 0:
        return f"Unblock or inspect {_plural_lanes(blocked, 'blocked/stalled lane')}."
    if parse_errors > 0:
        return f"Repair {_plural_lanes(parse_errors, 'unreadable shift card file')}."
    if unresolved > 0:
        return f"Check {_plural_lanes(unresolved, 'unresolved lane')} with missing status."
    if active > 0:
        return f"Monitor {_plural_lanes(active, 'active lane')} until completion receipts arrive."
    if completed > 0:
        return "Review completed lane receipts and retire finished shifts."
    if retired > 0:
        return "All tracked lanes are retired; ready to launch the next mission."
    return "No shift lanes recorded yet; launch a mission to populate fleet health."


def build_swarm_summary(
    *,
    repo_root: pathlib.Path | str | None = None,
    shifts_dir: pathlib.Path | str | None = None,
    rows: list[dict[str, Any]] | None = None,
    parse_errors: int = 0,
) -> dict[str, Any]:
    """Aggregate local shift cards or status rows into a plain-English fleet health summary.

    Reads local files only (BOM-safe UTF-8) and performs zero live RPC calls.
    """
    eff_parse_errors = max(0, int(parse_errors))
    if rows is None:
        eff_shifts_dir = (
            pathlib.Path(shifts_dir)
            if shifts_dir is not None and str(shifts_dir).strip()
            else None
        )
        cards_by_cid, loaded_errors = _load_shift_cards_with_errors(
            eff_shifts_dir,
            repo_root=repo_root,
        )
        eff_parse_errors += max(0, int(loaded_errors))
        source_rows = [
            {
                "conversation_id": str(card.get("conversation_id") or cid).strip(),
                "level": card.get("pcp_level") or card.get("level") or "",
                "status": card.get("status") or card.get("run_state") or "",
                "retired": _is_card_retired_local(card),
                "has_done": _card_has_matching_done_local(card),
            }
            for cid, card in sorted(
                cards_by_cid.items(),
                key=lambda item: (str(item[1].get("slot") or ""), str(item[0])),
            )
            if isinstance(card, dict)
        ]
    else:
        source_rows = [r for r in rows if isinstance(r, dict)]

    active_n = completed_n = blocked_n = retired_n = unresolved_n = 0
    by_level: dict[str, int] = {}
    for row in source_rows:
        st_u = str(row.get("status") or row.get("run_state") or "").strip().upper()
        if row.get("retired") or st_u in ("RETIRED", "ARCHIVED"):
            retired_n += 1
            continue
        if row.get("has_done") or st_u in ("DONE", "COMPLETED", "FINISHED", "SUCCEEDED"):
            completed_n += 1
        elif st_u.startswith("ERR") or st_u in (
            "FAILED",
            "ERROR",
            "CRASHED",
            "BLOCKED",
            "STALLED",
            "TIMED_OUT",
        ):
            blocked_n += 1
        elif st_u in ("UNKNOWN", "UNLAUNCHED", "MISSING", ""):
            unresolved_n += 1
        else:
            active_n += 1
            lvl = _normalize_summary_level(row.get("level"))
            by_level[lvl] = by_level.get(lvl, 0) + 1

    next_action = _derive_swarm_next_action(
        active=active_n,
        completed=completed_n,
        blocked=blocked_n,
        retired=retired_n,
        unresolved=unresolved_n,
        parse_errors=eff_parse_errors,
    )
    return {
        "total": len(source_rows),
        "active": active_n,
        "completed": completed_n,
        "blocked": blocked_n,
        "retired": retired_n,
        "unresolved": unresolved_n,
        "parse_errors": eff_parse_errors,
        "by_level": dict(sorted(by_level.items())),
        "next_action": next_action,
        "observed_utc": datetime.now(timezone.utc).isoformat(),
    }


def cmd_prune_cards(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    rc = ob.org_bus_supervisor.cmd_prune_cards(
        args,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
        is_retired_card_fn=ob._is_retired_card,
        atomic_write_json_fn=ob._atomic_write_json,
    )
    repo_root_arg = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir_arg = str(getattr(args, "shifts_dir", "") or "").strip()
    ops_hint: pathlib.Path | None = (
        (pathlib.Path(repo_root_arg) / ".ops")
        if repo_root_arg
        else (pathlib.Path(shifts_dir_arg).parent if shifts_dir_arg else None)
    )
    dry_run = bool(getattr(args, "dry_run", False))
    _emit_bus_decision_effect(
        action="cmd_prune_cards",
        effective=(rc == 0) and not dry_run,
        consumer_id="org_bus.prune_cards_cli_consumer",
        activation_mechanism="fractalpus.bus.status:cmd_prune_cards",
        before="prune_requested",
        after=f"prune_rc:{rc}",
        receipt_id=f"prune_cards:{rc}",
        ops_dir=ops_hint,
        detail={"dry_run": dry_run, "rc": rc},
    )
    return rc


def cmd_metrics(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    scope_key = str(getattr(args, "scope_key", "org_bus") or "org_bus").strip() or "org_bus"
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    payload = {
        "budget_ledger": ob.get_budget_ledger_summary(ops_dir_arg, scope_key=scope_key),
        "circuit_breakers": ob.get_cs_circuit_summary(),
    }
    print(json.dumps(payload, indent=2), flush=True)
    _emit_bus_decision_effect(
        action="cmd_metrics",
        effective=True,
        consumer_id="org_bus.metrics_cli_consumer",
        activation_mechanism="fractalpus.bus.status:cmd_metrics",
        before="metrics_requested",
        after=f"metrics_emitted:{scope_key}",
        receipt_id=f"metrics:{scope_key}",
        ops_dir=ops_dir_arg,
        detail={"scope_key": scope_key},
    )
    return 0


def cmd_blind_excerpt(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    text = str(getattr(args, "text", "") or "")
    file_arg = str(getattr(args, "file", "") or "").strip()
    if file_arg:
        text = pathlib.Path(file_arg).read_text(encoding="utf-8-sig", errors="replace")
    entry = ob.export_blind_excerpt_packet(
        text,
        queue_path=args.queue_path,
        review_id=getattr(args, "review_id", None) or None,
        ttl_seconds=int(getattr(args, "ttl_seconds", 3600)),
        max_chars=int(getattr(args, "max_chars", 2000)),
    )
    print(json.dumps(entry, indent=2), flush=True)
    ok = entry.get("available", True) is not False
    ops_hint = pathlib.Path(args.queue_path).parent if getattr(args, "queue_path", None) else None
    _emit_bus_decision_effect(
        action="cmd_blind_excerpt",
        effective=ok,
        consumer_id="org_bus.blind_excerpt_cli_consumer",
        activation_mechanism="fractalpus.bus.status:cmd_blind_excerpt",
        before="excerpt_requested",
        after="excerpt_exported" if ok else "excerpt_unavailable",
        receipt_id=f"blind_excerpt:{entry.get('review_id') or 'auto'}",
        ops_dir=ops_hint,
        detail={"available": ok},
    )
    return 0 if ok else 1


def register_status_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_status = subparsers.add_parser("status", allow_abbrev=False)
    p_status.add_argument("--manifest", "--registry-json", dest="manifest", action=org_bus._ManifestCompatAction, default="", help="Optional manifest/registry JSON path (repeatable; omit to scan shifts_dir)")
    p_status.add_argument("--all-active", action="store_true", help="Include all active shift cards (including standalone launch-sniper chats)")
    p_status.add_argument("--tree", action="store_true", help="Render hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3); compact ASCII by default, JSON with --json")
    p_status.add_argument("--ascii", action="store_true", help="Force compact 1-line-per-node ASCII tree output when used with --tree")
    p_status.add_argument("--json", action="store_true", help="Emit full JSON tree when used with --tree (default flat status is always JSON)")
    p_status.add_argument("--summary", action="store_true", help="Emit compact JSON summary counts (<2KB) with by_level and elapsed_ms")
    p_status.add_argument("--format", choices=("json", "table"), default="json", help="Output format for flat status (json default, or compact aligned table)")
    p_status.add_argument("--shifts-dir", default="", help="Override shifts index directory for --tree / bare status lookup")
    p_status.add_argument("--repo-root", default="", help="Workspace root hint for --tree / bare status shift card lookup")
    p_status.add_argument("--max-age-hours", type=float, default=24.0, help="Skip cards older than this many hours in active-only --tree mode (0 disables age filtering)")
    p_status.add_argument("--include-retired", action="store_true", help="Include retired/archived shift cards in output")
    p_status.add_argument("--only-active", "--active-only", dest="only_active", action="store_true", help="Hide retired/archived entries in both JSON and table status modes")
    p_status.add_argument("--all", action="store_true", help="Show full history (retired, [SHIFT-ENDED], and stale-age cards)")
    p_status.set_defaults(func=cmd_status)

    p_metrics = subparsers.add_parser("metrics", allow_abbrev=False, help="Emit JSON control-plane metrics for BudgetLedger and CircuitRegistry")
    p_metrics.add_argument("--scope-key", default="org_bus", help="BudgetLedger scope_key to snapshot")
    p_metrics.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_metrics.set_defaults(func=cmd_metrics)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("status", "metrics"),
    register=register_status_commands,
    help="Inspect bus status and control-plane metrics",
)
