"""Status tree, watchdog, and conversation retirement helpers for org_bus."""
from __future__ import annotations

from ._shared import (
    Any,
    _atomic_write_json,
    _is_shift_ended_title,
    _safe_dict,
    _safe_list,
    config_loader,
    datetime,
    get_org_bus,
    json,
    normalize_bus_level,
    org_bus_supervisor,
    os,
    pathlib,
    pcp_engine,
    re,
    sys,
    time,
    timezone,
)
from graveyard_graph import _parse_iso_utc
from org_bus_supervisor import _is_finite_num


def _status_cs_timeout_s() -> float:
    raw = os.environ.get("FRACTALPUS_CS_STATUS_TIMEOUT_S", "2.0").strip()
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 2.0


def get_conv_state(cid: str, *, timeout: float | None = None) -> str:
    ob = get_org_bus()
    eff_timeout = ob._status_cs_timeout_s() if timeout is None else max(0.1, float(timeout))
    try:
        d = ob.call_cs("GetConversation", {"conversationId": cid}, timeout=eff_timeout)
        c = d.get("conversation", d)
        if isinstance(c, dict) and (c.get("annotations") or {}).get("archived"):
            return "ARCHIVED"
        return str(c.get("state", {}).get("runState", "UNKNOWN")).replace("RUN_STATE_", "")
    except TypeError:
        # Backward compatibility for test monkeypatches that define call_cs(method, payload) without timeout kwarg.
        try:
            d = ob.call_cs("GetConversation", {"conversationId": cid})
            c = d.get("conversation", d)
            if isinstance(c, dict) and (c.get("annotations") or {}).get("archived"):
                return "ARCHIVED"
            return str(c.get("state", {}).get("runState", "UNKNOWN")).replace("RUN_STATE_", "")
        except Exception as exc:
            return f"ERR({type(exc).__name__})"
    except Exception as exc:
        return f"ERR({type(exc).__name__})"


def _check_matching_done_sentinel(dp: pathlib.Path, *, expected_cid: str, expected_slot: str) -> tuple[bool, str]:
    """Verify DONE.json belongs to THIS exact conversation_id & slot and passes strict schema (Astra P0 #2!)."""
    if not dp.is_file():
        return False, "missing"
    ob = get_org_bus()
    errs = ob.validate_json_packet(
        dp,
        "done",
        expected_cid=expected_cid,
        expected_slot=expected_slot,
        tolerate_non_strict_sentinel=True,
    )
    if not errs:
        return True, "DONE"
    if any(e.startswith("conversation_id_mismatch:") for e in errs):
        return False, "STALE_DONE"
    return False, f"INVALID_DONE({', '.join(errs[:3])})"


def _is_retired_card(card: dict[str, Any]) -> bool:
    """Return True if a shift card or manifest entry represents a retired/archived conversation."""
    if not isinstance(card, dict):
        return False
    status = str(card.get("status") or "").strip().lower()
    return (
        status == "retired"
        or bool(card.get("retired"))
        or bool(card.get("retired_utc"))
        or bool(card.get("archived"))
        or _is_shift_ended_title(card.get("title"))
    )


def _is_stale_age_card(
    card: dict[str, Any],
    *,
    max_age_hours: float | None,
    now_dt: datetime | None = None,
) -> bool:
    """Return True if a card has a parseable timestamp strictly older than `max_age_hours`."""
    if max_age_hours is None or max_age_hours <= 0 or not isinstance(card, dict):
        return False
    ob = get_org_bus()
    ref_dt = now_dt or datetime.now(timezone.utc)
    for key in ("updated_utc", "launch_utc", "created_utc"):
        raw = card.get(key)
        if not ob._is_nonempty_str(raw):
            continue
        parsed = _parse_iso_utc(str(raw))
        if parsed is not None:
            return (ref_dt - parsed).total_seconds() > (float(max_age_hours) * 3600.0)
    return False


def _extract_issue_label(entry: dict[str, Any], card: dict[str, Any]) -> str:
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        for key in ("ticket_issue", "gh_issue", "issue", "epic_issue", "gh_epic"):
            val = str(src.get(key) or "").strip().lstrip("#")
            if val:
                return val
    return ""


def _resolve_entry_model(entry: dict[str, Any], card: dict[str, Any]) -> str:
    """Resolve the best available model identifier from a manifest entry or shift card."""
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        for key in ("effective_model_arg", "requested_model", "model"):
            val = str(src.get(key) or "").strip()
            if val:
                return val
    return ""


def _compute_watchdog_zone(steps: int | None, cfg: dict[str, Any] | None = None) -> str:
    """Classify a step count against configured shift budgets (`GREEN`/`YELLOW`/`RED`/`UNKNOWN`)."""
    if steps is None:
        return "UNKNOWN"
    try:
        budgets = config_loader.resolve_shift_budgets(cfg=cfg)
        yellow = float(budgets.get("yellow_steps", 160))
        red = float(budgets.get("red_steps", 280))
    except Exception:
        yellow = 160.0
        red = 280.0
    if steps >= red:
        return "RED"
    if steps >= yellow:
        return "YELLOW"
    return "GREEN"


def _resolve_live_steps(
    cid: str,
    *,
    card: dict[str, Any] | None = None,
    entry: dict[str, Any] | None = None,
) -> int | None:
    """Return observed step count from entry/card or PCP telemetry, or None if unavailable."""
    for src in (entry, card):
        if isinstance(src, dict) and _is_finite_num(src.get("steps")):
            return int(src["steps"])
    if not cid:
        return None
    try:
        ob = get_org_bus()
        try:
            telem = ob.load_pcp_telemetry(cid, search_dirs=None, emit_telemetry=False)
        except TypeError:
            telem = ob.load_pcp_telemetry(cid, search_dirs=None)
        if isinstance(telem, dict) and _is_finite_num(telem.get("steps")):
            return int(telem["steps"])
    except Exception:
        return None
    return None


def _render_status_tree_ascii(tree: dict[str, Any]) -> str:
    """Render a compact 1-line-per-node ASCII status tree iteratively."""
    roots = _safe_list(_safe_dict(tree).get("roots"))
    if not roots:
        return "(no active shifts)"
    lines: list[str] = []
    stack: list[tuple[dict[str, Any], str, bool, bool]] = []
    for i in range(len(roots) - 1, -1, -1):
        if isinstance(roots[i], dict):
            stack.append((roots[i], "", i == len(roots) - 1, True))
    seen: set[int] = set()
    while stack:
        node, prefix, is_last, is_root = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        slot = str(node.get("slot") or node.get("conversation_id") or "<unnamed>")
        lvl = str(node.get("level") or "?")
        role = str(node.get("role") or "?")
        zone = str(node.get("watchdog_zone") or "UNKNOWN")
        steps = node.get("steps")
        steps_str = str(int(steps)) if _is_finite_num(steps) else "-"
        issue_raw = str(node.get("issue") or "").strip().lstrip("#")
        issue_str = f"#{issue_raw}" if issue_raw else "#-"
        connector = "" if is_root else ("`-- " if is_last else "|-- ")
        lines.append(f"{prefix}{connector}{slot} | {lvl}/{role} | {zone} {steps_str} | {issue_str}")
        child_prefix = "" if is_root else (prefix + ("    " if is_last else "|   "))
        kids = [k for k in _safe_list(node.get("children")) if isinstance(k, dict)]
        for i in range(len(kids) - 1, -1, -1):
            stack.append((kids[i], child_prefix, i == len(kids) - 1, False))
    return "\n".join(lines)


def _render_status_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "(no active shifts)"
    cols = ("slot", "level", "role", "model", "steps", "zone", "state")
    table_rows = [
        (
            str(r.get("slot") or "-"),
            str(r.get("level") or "-"),
            str(r.get("role") or "-"),
            str(r.get("model") or "-"),
            str(int(r["steps"])) if _is_finite_num(r.get("steps")) else "-",
            str(r.get("watchdog_zone") or "-"),
            str(r.get("status") or r.get("run_state") or "-"),
        )
        for r in rows
    ]
    widths = [
        max(len(col), *(len(row[i]) for row in table_rows))
        for i, col in enumerate(cols)
    ]
    header = "  ".join(col.ljust(widths[i]) for i, col in enumerate(cols))
    sep = "  ".join("-" * w for w in widths)
    lines = [header, sep]
    for row in table_rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(cols))))
    return "\n".join(lines)


def _normalize_manifest_paths(raw_manifest: Any) -> list[str]:
    """Normalize a CLI manifest value (None, str, list, or tuple) into non-empty path strings."""
    if not raw_manifest:
        return []
    if isinstance(raw_manifest, (list, tuple)):
        return [str(p).strip() for p in raw_manifest if str(p or "").strip()]
    text = str(raw_manifest).strip()
    return [text] if text else []


def _active_child_conversations(parent_cid: str, shifts_dir: pathlib.Path | None) -> list[str]:
    ob = get_org_bus()
    return org_bus_supervisor._active_child_conversations(
        parent_cid,
        shifts_dir,
        check_done_fn=ob._check_matching_done_sentinel,
    )


def _check_matching_done_sentinel_with_inbox(
    dp: pathlib.Path,
    *,
    expected_cid: str,
    expected_slot: str,
) -> tuple[bool, str]:
    ob = get_org_bus()
    done, reason = ob._check_matching_done_sentinel(
        dp,
        expected_cid=expected_cid,
        expected_slot=expected_slot,
    )
    if not done:
        try:
            queued = ob.check_durable_inbox_wake(expected_cid)
            if queued:
                print(
                    f"[watch] durable_inbox wake queued for {expected_slot or expected_cid} "
                    f"({expected_cid}): {len(queued)} message(s)",
                    flush=True,
                )
        except Exception:
            pass
    return done, reason


_RECIPIENT_NOT_FOUND_RE = re.compile(r'recipient\s+"[^"]+"\s+not\s+found', re.IGNORECASE)


def _detect_delivery_failure(cid: str, done_path: pathlib.Path | None = None) -> str | None:
    """Detect transcript delivery failure (`recipient "..." not found`) or missing DONE.json."""
    if cid:
        brain_root = pathlib.Path.home() / ".gemini" / "antigravity" / "brain" / cid
        transcript = brain_root / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            try:
                size = transcript.stat().st_size
                with open(transcript, "rb") as fh:
                    if size > 65536:
                        fh.seek(size - 65536)
                    tail = fh.read().decode("utf-8", errors="ignore")
                if _RECIPIENT_NOT_FOUND_RE.search(tail):
                    return "recipient_not_found"
            except OSError:
                pass
    if done_path is not None and not done_path.is_file():
        return "missing_done_json"
    return None


def _has_recent_child_activity(cid: str, grace_seconds: float) -> bool:
    """Return True if the child's brain task artifacts or transcript were updated within grace_seconds."""
    if not cid or grace_seconds < 0:
        return False
    now = time.time()
    brain_sys = pathlib.Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated"
    try:
        tasks_dir = brain_sys / "tasks"
        if tasks_dir.is_dir():
            for entry in tasks_dir.iterdir():
                if entry.is_file() and (now - entry.stat().st_mtime) <= grace_seconds:
                    return True
        transcript = brain_sys / "logs" / "transcript.jsonl"
        if transcript.is_file() and (now - transcript.stat().st_mtime) <= grace_seconds:
            return True
    except OSError:
        return False
    return False


def _stamp_retired_shift_cards(
    cid: str,
    *,
    archived: bool,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
) -> list[str]:
    ob = get_org_bus()
    _bus_writer = getattr(ob, "_bus_atomic_write_json", None)
    _writer = _bus_writer if _bus_writer is not None else _atomic_write_json
    return org_bus_supervisor._stamp_retired_shift_cards(
        cid,
        archived=archived,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        now_utc=now_utc,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
        atomic_write_json_fn=_writer,
    )


def prune_shift_cards(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    now_utc: str = "",
) -> dict[str, Any]:
    ob = get_org_bus()
    return org_bus_supervisor.prune_shift_cards(
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        dry_run=dry_run,
        now_utc=now_utc,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
        is_retired_card_fn=ob._is_retired_card,
        atomic_write_json_fn=ob._atomic_write_json,
    )


def retire_conversation_tree(
    root_cid: str,
    *,
    archive: bool = True,
    recursive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    now_utc: str = "",
    cascade_active: bool = False,
    exclude_cids: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    ob = get_org_bus()
    clean_root = str(root_cid or "").strip()
    excluded_set: set[str] = {
        str(c).strip() for c in (exclude_cids or ()) if str(c).strip()
    }
    skipped_active_children: list[str] = []
    skipped_rebound_children: list[str] = []
    skipped_excluded_children: list[str] = []

    if recursive and not cascade_active and clean_root:
        # Discover child cards linked to root_cid and protect excluded, rebound,
        # and live RUNNING (incomplete) children from accidental cascade retirement.
        all_cards: dict[str, list[dict[str, Any]]] = {}
        try:
            loaded_manifest: dict[str, Any] = dict(manifest) if isinstance(manifest, dict) else {}
            if not loaded_manifest and str(manifest_path or "").strip():
                mp = pathlib.Path(str(manifest_path)).resolve()
                if mp.is_file():
                    loaded_manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
                    if not isinstance(loaded_manifest, dict):
                        loaded_manifest = {}
            sdirs = org_bus_supervisor._resolve_all_shifts_dirs_for_manifest(
                loaded_manifest,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
            )
            seen_files: set[str] = set()
            for sdir in sdirs:
                if sdir is None or not sdir.is_dir():
                    continue
                try:
                    cpaths = sorted(sdir.glob("*.json")) + sorted(sdir.glob("*/pcp_card.json"))
                except OSError:
                    cpaths = []
                for cp in cpaths:
                    if not cp.is_file():
                        continue
                    key = str(cp.resolve()) if cp.exists() else str(cp)
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    try:
                        cdata = json.loads(cp.read_text(encoding="utf-8-sig"))
                    except Exception:
                        continue
                    if not isinstance(cdata, dict):
                        continue
                    c_cid = str(cdata.get("conversation_id") or cdata.get("cid") or "").strip()
                    if c_cid:
                        all_cards.setdefault(c_cid, []).append(cdata)
        except Exception:
            all_cards = {}

        # Also collect raw descendant candidates discovered by supervisor BFS
        # (including any children referenced in manifest/registries).
        try:
            bfs_desc = org_bus_supervisor.discover_descendant_cids(
                clean_root,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                manifest_path=manifest_path,
                manifest=manifest,
                resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
            )
        except Exception:
            bfs_desc = []

        # Combine direct child cards and BFS descendants.
        candidate_children: list[str] = []
        seen_cand: set[str] = set()
        for c_cid, clist in all_cards.items():
            if c_cid == clean_root or c_cid in seen_cand:
                continue
            linked_to_root = any(
                str(c.get("parent_conversation_id") or c.get("parent_cid") or "").strip() == clean_root
                or str(c.get("previous_parent_cid") or c.get("rebound_from") or "").strip() == clean_root
                for c in clist
            )
            if linked_to_root:
                seen_cand.add(c_cid)
                candidate_children.append(c_cid)
        for d_cid in bfs_desc:
            if d_cid and d_cid != clean_root and d_cid not in seen_cand:
                seen_cand.add(d_cid)
                candidate_children.append(d_cid)

        subtree_nodes: set[str] = {clean_root, *bfs_desc}

        for child_cid in candidate_children:
            if child_cid in excluded_set:
                skipped_excluded_children.append(child_cid)
                continue

            child_cards = all_cards.get(child_cid, [])
            # Check if child's shift card now points to a parent outside root_cid's
            # subtree (rebound/adopted by a newer shift!).
            current_parents = {
                str(c.get("parent_conversation_id") or c.get("parent_cid") or "").strip()
                for c in child_cards
                if str(c.get("parent_conversation_id") or c.get("parent_cid") or "").strip()
            }
            adopted_by = {
                str(c.get("adopted_by") or "").strip()
                for c in child_cards
                if str(c.get("adopted_by") or "").strip()
            }
            if any(p not in subtree_nodes for p in current_parents) or any(
                a not in subtree_nodes for a in adopted_by
            ):
                skipped_rebound_children.append(child_cid)
                excluded_set.add(child_cid)
                continue

            # Check if child is live RUNNING and has NOT written a valid DONE.json.
            has_done = any(
                ob._is_card_completed(c, expected_cid=child_cid)
                for c in child_cards
            )
            if not has_done:
                live_state = ob.get_conv_state(child_cid)
                if live_state == "RUNNING":
                    skipped_active_children.append(child_cid)
                    excluded_set.add(child_cid)
                    continue

    sup_kwargs: dict[str, Any] = {
        "archive": archive,
        "recursive": recursive,
        "prefix": prefix,
        "shifts_dir": shifts_dir,
        "repo_root": repo_root,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "now_utc": now_utc,
        "call_cs_fn": ob.call_cs,
        "resolve_shifts_dir_fn": ob._resolve_shifts_dir_for_manifest,
        "atomic_write_json_fn": ob._atomic_write_json,
    }
    if excluded_set:
        sup_kwargs["exclude_cids"] = sorted(excluded_set)

    try:
        res = org_bus_supervisor.retire_conversation_tree(root_cid, **sup_kwargs)
    except TypeError:
        sup_kwargs.pop("exclude_cids", None)
        res = org_bus_supervisor.retire_conversation_tree(root_cid, **sup_kwargs)

    if isinstance(res, dict):
        if skipped_active_children:
            res["skipped_active_children"] = sorted(set(skipped_active_children))
        if skipped_rebound_children:
            res["skipped_rebound_children"] = sorted(set(skipped_rebound_children))
        if skipped_excluded_children:
            res["skipped_excluded_children"] = sorted(set(skipped_excluded_children))
    return res


def _is_card_completed(card: dict[str, Any], *, expected_cid: str = "") -> bool:
    """Return True if a shift card's DONE sentinel is valid DONE/completed or title starts with [SHIFT-ENDED]."""
    title = str(card.get("title") or "").strip()
    if title.startswith("[SHIFT-ENDED]"):
        return True
    sentinel_raw = str(card.get("done_sentinel") or "").strip()
    if not sentinel_raw:
        return False
    sentinel_path = pathlib.Path(sentinel_raw)
    card_cid = expected_cid or str(card.get("conversation_id") or card.get("cid") or "").strip()
    card_slot = str(card.get("slot") or "").strip()
    ob = get_org_bus()
    ok, _status = ob._check_matching_done_sentinel(
        sentinel_path,
        expected_cid=card_cid,
        expected_slot=card_slot,
    )
    return ok


def _best_effort_reap_orphans(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
) -> dict[str, Any] | None:
    if dry_run:
        return None
    try:
        from fractalpus.bus.reap_orphans import sweep_orphans

        return sweep_orphans(
            shifts_dir=shifts_dir,
            repo_root=repo_root,
            dry_run=False,
            org_bus_mod=get_org_bus(),
        )
    except Exception as exc:
        print(f"[reap-orphans] fail-soft warning: {exc}", file=sys.stderr)
        return None


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
) -> pathlib.Path | None:
    ob = get_org_bus()
    return org_bus_supervisor._resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_primary_repo_root_fn=ob._resolve_primary_repo_root,
        resolve_shifts_dir_fn=pcp_engine.resolve_shifts_dir,
    )


def _notify_child_rebind(
    cid: str,
    old_parent_cid: str,
    new_parent_cid: str,
    slot: str,
    manifest_path: pathlib.Path | None,
) -> dict[str, Any]:
    ob = get_org_bus()
    return org_bus_supervisor._notify_child_rebind(
        cid,
        old_parent_cid,
        new_parent_cid,
        slot,
        manifest_path,
        send_msg_fn=ob.send_conversation_message,
    )


def _is_l0_record(entry: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    return org_bus_supervisor._is_l0_record(
        entry,
        card,
        normalize_bus_level_fn=normalize_bus_level,
    )


def _enrich_rebind_receipts(
    result: dict[str, Any],
    receipts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(result, dict) or not receipts:
        return result
    for key in ("rebound", "notify_errors"):
        items = result.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conversation_id") or "").strip()
            receipt = receipts.get(cid)
            if not isinstance(receipt, dict):
                continue
            for field in ("transport", "http_status", "fallback_used"):
                if field in receipt:
                    item[field] = receipt[field]
            for opt_field in ("queued", "inbox_path"):
                if opt_field in receipt:
                    item[opt_field] = receipt[opt_field]
    return result
