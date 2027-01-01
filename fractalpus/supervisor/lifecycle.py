"""Supervisor cell: lifecycle."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Iterable
import argparse
import collections
import datetime
import fnmatch
import inspect
import json
import os
import pathlib
import tempfile
import time

from fractalpus.bus_parallel import parallel_retire_tree
from fractalpus.supervisor.common import (
    _STEPS_REASON_RE,
    _atomic_write_json,
    _atomic_write_text,
    _card_file_lock,
    _default_parse_git_worktree_porcelain,
    _default_run_cmd_capture,
    _emit_supervisor_decision_effect,
    _extract_normalized_levels,
    _format_level_display,
    _import_config_loader,
    _is_nonempty_str,
    _is_not_found_error,
    _normalize_bus_level,
    _read_json_dict_quiet,
    _resolve_path_against,
    _safe_dict,
    _safe_list,
    _sanitize_scope_segment,
    _strip_shift_ended_prefix,
    _update_card_locked,
    _utc_now_iso,
)
from fractalpus.supervisor.telemetry import (
    _aggregate_child_telemetry,
    _extract_telemetry_overrides,
    _merge_telemetry,
    load_pcp_telemetry,
)
from fractalpus.supervisor.liveness import (
    _default_check_done_minimal,
    check_child_liveness,
)
from fractalpus.supervisor.cards import (
    _discover_card_paths_for_cid,
    _norm_dedup_path_key,
    _resolve_all_shifts_dirs_for_manifest,
    _resolve_retirement_paths,
    _resolve_shifts_dir_for_manifest,
    _stamp_retired_shift_cards,
)
from fractalpus.supervisor.watch import (
    _normalize_registry_payload,
)
from fractalpus.supervisor.shift_graph_auditor import (
    ShiftGraphAuditReport,
    ShiftNode,
    audit_shift_graph,
)


def audit_shift_graph_for_lifecycle(
    nodes: Iterable[ShiftNode | Mapping[str, Any]],
) -> ShiftGraphAuditReport:
    """Delegate cross-tier L0-L3 shift graph auditing from supervisor lifecycle."""
    return audit_shift_graph(nodes)

def _parse_iso_epoch(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _is_pid_alive_safe(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def collect_board_and_autopilot_health(
    ops_dir: pathlib.Path | None,
    *,
    now_epoch: float | None = None,
    stale_after_sec: float = 3600.0,
) -> dict[str, Any]:
    """Fail-open pure-stdlib reader for board audit cache and autopilot daemon health."""
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    board_audit: dict[str, Any] = {
        "present": False,
        "stale": True,
        "age_seconds": None,
        "generated_at": "",
        "stale_in_progress": 0,
        "starved_mega_epics": 0,
        "total_findings": 0,
        "mega_epic_unlinked_epic": 0,
        "schema": "",
    }
    autopilot: dict[str, Any] = {
        "present": False,
        "running": False,
        "alive": False,
        "status": "stopped",
        "pid": None,
        "last_tick_utc": "",
        "tick_count": 0,
        "active_subsystems": [],
    }
    if ops_dir is None:
        return {"board_audit": board_audit, "autopilot": autopilot}

    base = pathlib.Path(ops_dir)
    cache_path = base / "board_audit_cache.json"
    if cache_path.is_file():
        cache_data = _read_json_dict_quiet(cache_path)
        if isinstance(cache_data, dict):
            board_audit["present"] = True
            generated_at = str(cache_data.get("generated_at") or "").strip()
            board_audit["generated_at"] = generated_at
            board_audit["schema"] = str(cache_data.get("schema") or "").strip()
            gen_epoch: float | None = None
            raw_epoch = cache_data.get("generated_at_epoch")
            if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
                gen_epoch = float(raw_epoch)
            if gen_epoch is None:
                gen_epoch = _parse_iso_epoch(generated_at)
            if gen_epoch is None:
                try:
                    gen_epoch = cache_path.stat().st_mtime
                except OSError:
                    gen_epoch = None
            if gen_epoch is not None:
                age_sec = max(0.0, now_ts - gen_epoch)
                board_audit["age_seconds"] = round(age_sec, 1)
                board_audit["stale"] = age_sec > float(stale_after_sec)
            counts = cache_data.get("counts") if isinstance(cache_data.get("counts"), dict) else {}
            summary = cache_data.get("summary") if isinstance(cache_data.get("summary"), dict) else {}
            for key in (
                "stale_in_progress",
                "starved_mega_epics",
                "total_findings",
                "mega_epic_unlinked_epic",
            ):
                raw_val = cache_data.get(key)
                if raw_val is None:
                    raw_val = counts.get(key)
                if raw_val is None:
                    raw_val = summary.get(key)
                try:
                    board_audit[key] = int(raw_val or 0)
                except (TypeError, ValueError):
                    board_audit[key] = 0

    status_path = base / "autopilot_status.json"
    pid_path = base / "autopilot.pid"
    status_data = _read_json_dict_quiet(status_path) if status_path.is_file() else None
    pid_val: int | None = None
    if isinstance(status_data, dict):
        autopilot["present"] = True
        raw_pid = status_data.get("pid")
        try:
            if raw_pid is not None and str(raw_pid).strip():
                pid_val = int(raw_pid)
        except (TypeError, ValueError):
            pid_val = None
        autopilot["last_tick_utc"] = str(
            status_data.get("last_tick_utc") or status_data.get("updated_utc") or ""
        ).strip()
        try:
            autopilot["tick_count"] = int(status_data.get("tick_count") or 0)
        except (TypeError, ValueError):
            autopilot["tick_count"] = 0
        raw_sub = status_data.get("active_subsystems") or status_data.get("subsystems")
        if isinstance(raw_sub, list):
            autopilot["active_subsystems"] = [str(s).strip() for s in raw_sub if str(s).strip()]
        elif isinstance(raw_sub, dict):
            autopilot["active_subsystems"] = [str(k).strip() for k, v in raw_sub.items() if v and str(k).strip()]
        raw_status = str(status_data.get("status") or "").strip().lower()
        if raw_status:
            autopilot["status"] = raw_status

    if pid_val is None and pid_path.is_file():
        autopilot["present"] = True
        try:
            text_pid = pid_path.read_text(encoding="utf-8-sig").strip()
            if text_pid:
                pid_val = int(text_pid)
        except (OSError, ValueError):
            pid_val = None

    autopilot["pid"] = pid_val
    alive = _is_pid_alive_safe(pid_val) if pid_val is not None else False
    autopilot["alive"] = alive
    if alive:
        autopilot["running"] = True
        if autopilot["status"] in ("", "stopped", "unknown"):
            autopilot["status"] = "running"
    elif isinstance(status_data, dict):
        if autopilot["status"] == "running":
            autopilot["status"] = "stale_pid" if pid_val is not None else "stopped"
        autopilot["running"] = False

    return {"board_audit": board_audit, "autopilot": autopilot}


def collect_live_shift_snapshot(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    gh_repo: str = "",
    manifest_path: pathlib.Path | None = None,
    run_cmd: Callable[..., tuple[int, str, str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    parse_worktree_fn: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    runner = run_cmd or _default_run_cmd_capture
    done_checker = check_done_fn or _default_check_done_minimal
    wt_parser = parse_worktree_fn or _default_parse_git_worktree_porcelain

    resolved_root = pathlib.Path(repo_root).resolve()
    rc_head, out_head, _ = runner(["git", "-C", str(resolved_root), "rev-parse", "--short", "HEAD"])
    git_head = out_head.strip() if rc_head == 0 else "unknown"
    rc_stat, out_stat, _ = runner(["git", "-C", str(resolved_root), "status", "-sb"])
    git_status = out_stat.strip() if rc_stat == 0 else ""
    rc_wt, out_wt, _ = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    worktrees = wt_parser(out_wt) if rc_wt == 0 else []

    pr_cmd = ["gh", "pr", "list", "--state", "open", "--json", "number,title,headRefName,url"]
    if gh_repo:
        pr_cmd.extend(["--repo", gh_repo])
    rc_pr, out_pr, _ = runner(pr_cmd)
    open_prs: list[dict[str, Any]] = []
    if rc_pr == 0 and out_pr.strip():
        try:
            parsed = json.loads(out_pr)
            if isinstance(parsed, list):
                open_prs = parsed
        except ValueError:
            open_prs = []

    issue_cmd = ["gh", "issue", "list", "--state", "open", "--limit", "50", "--json", "number,title,labels"]
    if gh_repo:
        issue_cmd.extend(["--repo", gh_repo])
    rc_iss, out_iss, _ = runner(issue_cmd)
    open_issues: list[dict[str, Any]] = []
    if rc_iss == 0 and out_iss.strip():
        try:
            parsed = json.loads(out_iss)
            if isinstance(parsed, list):
                open_issues = parsed
        except ValueError:
            open_issues = []

    children: list[dict[str, Any]] = []
    if manifest_path is not None and manifest_path.is_file():
        try:
            mdata: Any = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except Exception:
            mdata = None
        if isinstance(mdata, list) or (
            isinstance(mdata, dict)
            and (
                isinstance(mdata.get("conversations"), list)
                or isinstance(mdata.get("entries"), list)
                or isinstance(mdata.get("slots"), dict)
            )
        ):
            for entry in _normalize_registry_payload(mdata)[0]:
                if not isinstance(entry, dict):
                    continue
                cid = str(entry.get("conversation_id") or "").strip()
                slot = str(entry.get("slot") or "").strip()
                raw_dp = str(entry.get("done_sentinel") or "").strip()
                if not raw_dp and entry.get("output_dir"):
                    raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
                done_ok = False
                done_state = "missing"
                if raw_dp:
                    done_ok, done_state = done_checker(
                        pathlib.Path(raw_dp),
                        expected_cid=cid,
                        expected_slot=slot,
                    )
                children.append({
                    "slot": slot,
                    "conversation_id": cid,
                    "done_sentinel": raw_dp,
                    "done_ok": done_ok,
                    "done_state": done_state,
                })

    elapsed_ms = max(round((time.perf_counter() - t0) * 1000.0, 3), 0.001)
    effective = bool(git_head != "unknown" or worktrees or children or open_prs or open_issues)
    after = (
        f"head:{git_head},wt:{len(worktrees)},prs:{len(open_prs)},"
        f"issues:{len(open_issues)},children:{len(children)}"
    )
    measured_benefit = {
        "git_head_resolved": int(git_head != "unknown"),
        "worktrees_scanned": len(worktrees),
        "open_prs_scanned": len(open_prs),
        "open_issues_scanned": len(open_issues),
        "children_scanned": len(children),
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.supervisor.lifecycle"
        record_organ_activation(
            organ_id,
            phase="supervisor:collect_live_shift_snapshot",
            invoked=True,
            effective=effective,
            latency_ms=elapsed_ms,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "supervisor.shift_snapshot_consumer",
                "activation_mechanism": (
                    "fractalpus.supervisor.lifecycle:collect_live_shift_snapshot"
                ),
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": effective,
                    "before": f"repo:{resolved_root.name}",
                    "after": after,
                    "receipt_id": f"snapshot:{git_head}",
                },
            },
            detail={
                "action": "collect_live_shift_snapshot",
                "elapsed_ms": elapsed_ms,
                "measured_benefit": measured_benefit,
            },
            ops_dir=None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir,
        )
    except Exception:
        pass
    health = collect_board_and_autopilot_health(ops_dir)
    board_audit = health["board_audit"]
    autopilot_health = health["autopilot"]

    return {
        "collected_utc": _utc_now_iso(),
        "repo_root": str(resolved_root),
        "ops_dir": str(ops_dir.resolve()) if ops_dir is not None else "",
        "git_head": git_head,
        "git_status": git_status,
        "worktrees": worktrees,
        "open_prs": open_prs,
        "open_issues": open_issues,
        "children": children,
        "board_audit": board_audit,
        "autopilot_health": autopilot_health,
    }


def render_shift_handoff_md(handoff: dict[str, Any]) -> str:
    """Render a validated SHIFT_HANDOFF dict into readable Markdown."""
    lines: list[str] = [
        f"# Shift Handoff — {handoff.get('shift_id', '')}",
        "",
        f"- **Schema Version:** `{handoff.get('schema_version', '')}`",
        f"- **Role / Level:** `{handoff.get('role_level', '')}`",
        f"- **Conversation ID:** `{handoff.get('conversation_id', '')}`",
        f"- **Parent Conversation ID:** `{handoff.get('parent_conversation_id', '')}`",
        f"- **Handoff UTC:** `{handoff.get('handoff_utc', '')}`",
        f"- **Trigger Level:** `{handoff.get('trigger_level', '')}`",
        "",
        "## Trigger Reasons",
    ]
    for r in handoff.get("trigger_reasons") or []:
        lines.append(f"- {r}")
    lines.extend([
        "",
        "## Original Intent (Verbatim)",
        str(handoff.get("original_intent_verbatim") or ""),
        "",
        "## Verified Receipts",
    ])
    receipts = handoff.get("verified_receipts") or []
    if receipts:
        for r in receipts:
            lines.append(f"- {r}")
    else:
        lines.append("- (none recorded)")
    lines.extend([
        "",
        "## Active State",
        "```json",
        json.dumps(handoff.get("active_state") or {}, indent=2),
        "```",
        "",
        "## Live Board & Autopilot Health",
    ])
    ba = handoff.get("board_audit")
    if not isinstance(ba, dict):
        ba = ((handoff.get("active_state") or {}).get("board_audit")) if isinstance(handoff.get("active_state"), dict) else {}
    ba = ba if isinstance(ba, dict) else {}
    ap = handoff.get("autopilot_health")
    if not isinstance(ap, dict):
        ap = ((handoff.get("active_state") or {}).get("autopilot_health")) if isinstance(handoff.get("active_state"), dict) else {}
    ap = ap if isinstance(ap, dict) else {}
    ba_freshness = "missing" if not ba.get("present") else ("stale" if ba.get("stale") else "fresh")
    ba_age = ba.get("age_seconds")
    ba_age_str = f"{ba_age}s" if ba_age is not None else "n/a"
    ap_subs = ", ".join(str(s) for s in (ap.get("active_subsystems") or [])) or "none"
    lines.extend([
        (
            f"- **Board Audit:** `{ba_freshness}` (age `{ba_age_str}`) — "
            f"total_findings=`{ba.get('total_findings', 0)}`, "
            f"stale_in_progress=`{ba.get('stale_in_progress', 0)}`, "
            f"starved_mega_epics=`{ba.get('starved_mega_epics', 0)}`"
        ),
        (
            f"- **Autopilot:** status=`{ap.get('status', 'unknown')}`, "
            f"running=`{bool(ap.get('running', False))}`, "
            f"pid=`{ap.get('pid')}`, "
            f"subsystems=`{ap_subs}`"
        ),
        "- Use lights-out `fractalpus autopilot` (`heartbeat`, `release_train`, `ci_triage`); do NOT propagate manual multi-CoS merge-babysitter farms across shifts.",
        "",
        "## Rejected Paths",
    ])
    rejected = handoff.get("rejected_paths") or []
    if rejected:
        for r in rejected:
            lines.append(f"- {r}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## Unresolved Tensions"])
    tensions = handoff.get("unresolved_tensions") or []
    if tensions:
        for t in tensions:
            lines.append(f"- {t}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## First Three Moves"])
    for idx, move in enumerate(handoff.get("first_three_moves") or [], start=1):
        lines.append(f"{idx}. {move}")
    lines.append("")
    return "\n".join(lines)


def update_current_md(
    current_path: pathlib.Path,
    *,
    summary_lines: list[str],
    max_chars: int = 4096,
) -> dict[str, Any]:
    """Atomically write `.ops/CURRENT.md`, respecting `max_chars`."""
    budget = max(64, int(max_chars))
    marker = "...(truncated to fit max_chars)\n"
    text = "\n".join(summary_lines).rstrip("\n") + "\n"
    truncated = False
    if len(text) > budget:
        truncated = True
        keep = max(0, budget - len(marker))
        clipped = text[:keep]
        nl_idx = clipped.rfind("\n")
        if nl_idx > 0:
            clipped = clipped[: nl_idx + 1]
        text = clipped + marker
        if len(text) > budget:
            text = text[:budget]
    _atomic_write_text(current_path, text)
    return {"path": str(current_path), "chars": len(text), "truncated": truncated}


def _resolve_auto_pin_levels(
    *,
    cwd: str | pathlib.Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve normalized bus levels eligible for auto-pinning from topology.auto_pin_levels."""
    loaded: Mapping[str, Any] | None = cfg if isinstance(cfg, Mapping) else None
    if loaded is None:
        try:
            cl = _import_config_loader()
            if cl is not None and hasattr(cl, "load_config"):
                cand = cl.load_config(cwd)
                if isinstance(cand, Mapping):
                    loaded = cand
        except Exception:
            loaded = None
    topo = loaded.get("topology") if isinstance(loaded, Mapping) else None
    raw_levels = topo.get("auto_pin_levels") if isinstance(topo, Mapping) else None
    if isinstance(raw_levels, (list, tuple, set, frozenset)):
        return tuple(
            dict.fromkeys(
                lvl
                for entry in raw_levels
                if (lvl := _normalize_bus_level(str(entry or ""), default=""))
            )
        )
    return ("l0",)


def _should_auto_pin_level(
    level: str,
    *,
    is_sniper: bool = False,
    ephemeral: bool = False,
    cwd: str | pathlib.Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> bool:
    """Auto-pin only active non-sniper, non-ephemeral levels in topology.auto_pin_levels (default: L0)."""
    if is_sniper or ephemeral:
        return False
    norm_level = _normalize_bus_level(level, default="")
    if not norm_level:
        return False
    return norm_level in _resolve_auto_pin_levels(cwd=cwd, cfg=cfg)


def _apply_conversation_pin(
    cid: str,
    *,
    pinned: bool,
    archived: bool = False,
    title: str = "",
    tags: list[str] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply pinned/archived annotations to a conversation via ConversationService."""
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to update conversation pin state.")
    ann: dict[str, Any] = {"pinned": bool(pinned), "archived": bool(archived)}
    if title:
        ann["title"] = title
    if tags is not None:
        ann["tags"] = list(tags)
    return call_cs_fn("UpdateConversation", {"conversationId": cid, "annotations": ann})


def _retire_conversation_quiet(
    cid: str,
    *,
    archive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    should_abort_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to retire conversations.")
    try:
        d = _safe_dict(call_cs_fn("GetConversation", {"conversationId": cid}))
    except Exception as exc:
        if _is_not_found_error(exc):
            return {
                "retired": "",
                "pruned_not_found": cid,
                "not_found": True,
                "archived": False,
                "error": str(exc),
            }
        raise
    if should_abort_fn is not None and should_abort_fn():
        return {"retired": "", "skipped_protected": cid, "archived": False}
    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
    annotations = _safe_dict(c.get("annotations"))
    state = _safe_dict(c.get("state"))
    metadata = _safe_dict(c.get("metadata"))
    old_title = str(annotations.get("title") or state.get("summary") or cid)
    new_title = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
    old_tags = list(_safe_list(annotations.get("tags")) or _safe_list(metadata.get("tags")))
    if "shift-ended" not in old_tags:
        old_tags.append("shift-ended")
    effective_archived = bool(archive) or bool(annotations.get("archived"))
    call_cs_fn(
        "UpdateConversation",
        {
            "conversationId": cid,
            "annotations": {
                "title": new_title,
                "pinned": False,
                "archived": effective_archived,
                "tags": old_tags,
            },
        },
    )
    return {"retired": cid, "new_title": new_title, "archived": effective_archived}


def unretire_conversation_quiet(
    cid: str,
    *,
    level: str = "",
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Restore a mistakenly retired conversation and its matching shift cards."""
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to unretire conversations.")
    clean_cid = str(cid or "").strip()
    ts = now_utc or _utc_now_iso()
    write_json = atomic_write_json_fn or _atomic_write_json

    d = _safe_dict(call_cs_fn("GetConversation", {"conversationId": clean_cid}))
    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
    annotations = _safe_dict(c.get("annotations"))
    state = _safe_dict(c.get("state"))
    metadata = _safe_dict(c.get("metadata"))

    raw_title = str(annotations.get("title") or "")
    new_title = _strip_shift_ended_prefix(raw_title, prefix=prefix)
    if not new_title:
        new_title = _strip_shift_ended_prefix(str(state.get("summary") or ""), prefix=prefix)
    if not new_title:
        new_title = clean_cid

    raw_tags = list(_safe_list(annotations.get("tags")) or _safe_list(metadata.get("tags")))
    new_tags = [t for t in raw_tags if str(t or "").strip().lower() != "shift-ended"]

    card_pairs = _discover_card_paths_for_cid(
        clean_cid,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
    )

    effective_level = str(level or "").strip()
    if not effective_level:
        for _, card in card_pairs:
            levels = sorted(_extract_normalized_levels([card]))
            if levels:
                effective_level = levels[0]
                break

    pinned = _should_auto_pin_level(effective_level, cwd=repo_root or None)
    call_cs_fn(
        "UpdateConversation",
        {
            "conversationId": clean_cid,
            "annotations": {
                "title": new_title,
                "pinned": pinned,
                "archived": False,
                "tags": new_tags,
            },
        },
    )

    updated_paths: list[str] = []

    def _unretire_card(latest: dict[str, Any]) -> bool:
        latest.pop("retired", None)
        latest.pop("retired_utc", None)
        latest.pop("archived", None)
        if "title" in latest and isinstance(latest.get("title"), str):
            latest["title"] = _strip_shift_ended_prefix(latest["title"], prefix=prefix)
        if isinstance(latest.get("tags"), list):
            latest["tags"] = [
                t for t in latest["tags"]
                if str(t or "").strip().lower() != "shift-ended"
            ]
        ann = latest.get("annotations")
        if isinstance(ann, dict):
            ann_copy = dict(ann)
            if "title" in ann_copy and isinstance(ann_copy.get("title"), str):
                ann_copy["title"] = _strip_shift_ended_prefix(ann_copy["title"], prefix=prefix)
            if isinstance(ann_copy.get("tags"), list):
                ann_copy["tags"] = [
                    t for t in ann_copy["tags"]
                    if str(t or "").strip().lower() != "shift-ended"
                ]
            ann_copy["archived"] = False
            latest["annotations"] = ann_copy
        latest["active"] = True
        if str(latest.get("status") or "").strip().lower() == "retired":
            latest["status"] = "active"
        latest["updated_utc"] = ts
        return True

    for cp, _card in card_pairs:
        if _update_card_locked(
            cp,
            expected_cid=clean_cid,
            mutate_fn=_unretire_card,
            write_json_fn=write_json,
        ):
            updated_paths.append(str(cp))

    return {
        "unretired": clean_cid,
        "new_title": new_title,
        "pinned": pinned,
        "archived": False,
        "tags": new_tags,
        "cards_updated": updated_paths,
    }


_DESCENDANT_FILE_PATTERNS: tuple[str, ...] = (
    "l2*.json",
    "l3*.json",
    "*registry*.json",
    "*manifest*.json",
)


_DESCENDANT_EXCLUDE_NAMES: frozenset[str] = frozenset({
    "pcp_card.json",
    "done.json",
})


def _is_descendant_registry_file(path: pathlib.Path) -> bool:
    name = path.name.lower()
    if name in _DESCENDANT_EXCLUDE_NAMES or name.startswith("manifest_telemetry_"):
        return False
    return any(fnmatch.fnmatchcase(name, pat) for pat in _DESCENDANT_FILE_PATTERNS)


def _extract_child_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        convs = data.get("conversations")
        if isinstance(convs, list):
            return [item for item in convs if isinstance(item, dict)]
        out: list[dict[str, Any]] = []
        for val in data.values():
            if isinstance(val, dict) and str(val.get("conversation_id") or "").strip():
                out.append(val)
        return out
    return []


def _read_json_any_quiet(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None


def discover_descendant_cids(
    root_cid: str,
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    skipped_out: list[str] | None = None,
    exclude_cids: Iterable[str] | None = None,
) -> list[str]:
    """Cycle-safe BFS discovery of descendant conversation IDs for `root_cid`.

    Merges all reachable metadata (shift cards, `pcp_card.json`, manifests, and registries)
    per CID BEFORE BFS traversal so discovery order cannot defeat cascade protection, and
    prefers current card ownership (`parent_conversation_id` / `parent_cid`) over stale
    manifest/registry parent edges.
    """
    clean_root = str(root_cid or "").strip()
    if not clean_root:
        return []
    excluded_set = {str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()}

    loaded_manifest: dict[str, Any] = dict(manifest) if isinstance(manifest, dict) else {}
    if not loaded_manifest and str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = _read_json_dict_quiet(mp)
            if isinstance(loaded, dict):
                loaded_manifest = loaded

    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        loaded_manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )

    # Phase 1: Pre-collect and merge all reachable card and manifest/registry metadata per CID.
    card_records_by_cid: dict[str, list[dict[str, Any]]] = {}
    manifest_records_by_cid: dict[str, list[dict[str, Any]]] = {}
    implicit_manifest_parents: dict[str, list[str]] = {}
    seen_card_files: set[str] = set()
    seen_reg_files: set[str] = set()
    record_worklist: collections.deque[tuple[str, dict[str, Any]]] = collections.deque()

    def _enqueue_record_for_scan(owner_cid: str, rec: dict[str, Any]) -> None:
        if isinstance(rec, dict):
            record_worklist.append((owner_cid, rec))

    def _load_card_file(cp: pathlib.Path) -> None:
        if not cp.is_file():
            return
        key = _norm_dedup_path_key(cp)
        if key in seen_card_files:
            return
        seen_card_files.add(key)
        card = _read_json_dict_quiet(cp)
        if card is None:
            return
        c_cid = str(card.get("conversation_id") or "").strip()
        if c_cid:
            card_records_by_cid.setdefault(c_cid, []).append(card)
        _enqueue_record_for_scan(c_cid, card)

    def _load_registry_file(reg_file: pathlib.Path, owner_cid: str) -> None:
        if not reg_file.is_file():
            return
        key = _norm_dedup_path_key(reg_file)
        if key in seen_reg_files:
            return
        seen_reg_files.add(key)
        raw_data = _read_json_any_quiet(reg_file)
        if raw_data is None:
            return
        for entry in _extract_child_entries(raw_data):
            e_cid = str(entry.get("conversation_id") or "").strip()
            if not e_cid:
                continue
            manifest_records_by_cid.setdefault(e_cid, []).append(entry)
            e_parent = str(entry.get("parent_conversation_id") or entry.get("parent_cid") or "").strip()
            if not e_parent and owner_cid:
                implicit_manifest_parents.setdefault(e_cid, []).append(owner_cid)
            _enqueue_record_for_scan(e_cid, entry)

    for sdir in all_shifts_dirs:
        if sdir is not None and sdir.is_dir():
            try:
                card_paths = sorted(sdir.glob("*.json")) + sorted(sdir.glob("*/pcp_card.json"))
            except OSError:
                card_paths = []
            for cp in card_paths:
                _load_card_file(cp)

    for entry in _extract_child_entries(loaded_manifest):
        e_cid = str(entry.get("conversation_id") or "").strip()
        if not e_cid:
            continue
        manifest_records_by_cid.setdefault(e_cid, []).append(entry)
        _enqueue_record_for_scan(e_cid, entry)

    while record_worklist:
        owner_cid, rec = record_worklist.popleft()
        if _is_nonempty_str(rec.get("pcp_card_path")):
            _load_card_file(pathlib.Path(str(rec["pcp_card_path"])))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if _is_nonempty_str(idx_path):
                    _load_card_file(pathlib.Path(str(idx_path)))
        if _is_nonempty_str(rec.get("output_dir")):
            out_p = pathlib.Path(str(rec["output_dir"]))
            _load_card_file(out_p / "pcp_card.json")
            if out_p.is_dir():
                try:
                    for child_p in sorted(out_p.iterdir()):
                        if child_p.is_file() and _is_descendant_registry_file(child_p):
                            _load_registry_file(child_p, owner_cid)
                except OSError:
                    pass
        if _is_nonempty_str(rec.get("done_sentinel")):
            _load_card_file(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if _is_nonempty_str(rec.get("deliverable_path")):
            _load_card_file(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")
        for reg_key in ("child_manifest", "manifest_path"):
            raw_reg = str(rec.get(reg_key) or "").strip()
            if raw_reg:
                _load_registry_file(pathlib.Path(raw_reg), owner_cid)

    def _merged_levels(cid: str) -> set[str]:
        return _extract_normalized_levels(
            card_records_by_cid.get(cid, []) + manifest_records_by_cid.get(cid, [])
        )

    # Build parent -> children map with current card ownership overriding stale manifests.
    all_cids: list[str] = list(dict.fromkeys(
        list(card_records_by_cid.keys())
        + list(manifest_records_by_cid.keys())
        + list(implicit_manifest_parents.keys())
    ))
    children_by_parent: dict[str, list[str]] = {}
    for c_cid in all_cids:
        card_parents: list[str] = []
        for card in card_records_by_cid.get(c_cid, []):
            p_cid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
            if p_cid and p_cid not in card_parents:
                card_parents.append(p_cid)
        if card_parents:
            effective_parents = card_parents
        else:
            effective_parents = []
            for entry in manifest_records_by_cid.get(c_cid, []):
                e_parent = str(entry.get("parent_conversation_id") or entry.get("parent_cid") or "").strip()
                if e_parent and e_parent not in effective_parents:
                    effective_parents.append(e_parent)
            for imp_parent in implicit_manifest_parents.get(c_cid, []):
                if imp_parent and imp_parent not in effective_parents:
                    effective_parents.append(imp_parent)
        for p_cid in effective_parents:
            bucket = children_by_parent.setdefault(p_cid, [])
            if c_cid not in bucket:
                bucket.append(c_cid)

    # Phase 2: Cycle-safe BFS traversal using merged levels and explicit exclusions.
    root_levels = _merged_levels(clean_root)
    skipped_set: set[str] = set()
    visited: set[str] = {clean_root}
    queue: collections.deque[str] = collections.deque([clean_root])
    descendants: list[str] = []

    while queue:
        cur_cid = queue.popleft()
        for child_cid in children_by_parent.get(cur_cid, []):
            if child_cid in visited:
                continue
            if child_cid in excluded_set:
                visited.add(child_cid)
                skipped_set.add(child_cid)
                continue
            child_levels = _merged_levels(child_cid)
            if "l0" in child_levels or (root_levels and bool(child_levels & root_levels)):
                visited.add(child_cid)
                skipped_set.add(child_cid)
                continue
            visited.add(child_cid)
            descendants.append(child_cid)
            queue.append(child_cid)

    if skipped_out is not None:
        skipped_out.extend(sorted(skipped_set))
    return descendants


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
    exclude_cids: Iterable[str] | None = None,
    abort_root_on_descendant_error: bool = False,
    force: bool = False,
    drain_custodian_cid: str = "",
    drain_if_busy: bool = False,
    retired_by: str = "",
    retire_reason: str = "",
    check_child_liveness_fn: Callable[..., dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Retire `root_cid` (unpin + archive by default) and optionally its descendant subtree."""
    ts = now_utc or _utc_now_iso()
    effective_repo_root, resolved_explicit_sdir = _resolve_retirement_paths(
        manifest_path, repo_root=repo_root, shifts_dir=shifts_dir, manifest=manifest
    )
    repo_root_hint: pathlib.Path | None = (
        pathlib.Path(effective_repo_root) if effective_repo_root else None
    )
    effective_shifts_dir = (
        str(resolved_explicit_sdir) if resolved_explicit_sdir is not None else ""
    )
    excluded_set = {str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()}
    if str(root_cid or "").strip() in excluded_set:
        excluded_res: dict[str, Any] = {
            "retired": "",
            "new_title": "",
            "archived": False,
            "cards_updated": [],
            "retired_utc": ts,
            "skipped_shift_successors": [str(root_cid).strip()],
        }
        if str(retired_by or "").strip():
            excluded_res["retired_by"] = retired_by
        if str(retire_reason or "").strip():
            excluded_res["retire_reason"] = retire_reason
        _emit_supervisor_decision_effect(
            module_name="lifecycle",
            action="retire_conversation_tree",
            consumer_id="supervisor.retire_tree_consumer",
            activation_mechanism="fractalpus.supervisor.lifecycle:retire_conversation_tree",
            effective=False,
            before=f"root:{root_cid}",
            after="skipped:excluded",
            receipt_id=f"retire:{root_cid}",
        )
        return excluded_res

    if not force and (bool(str(drain_custodian_cid or "").strip()) or drain_if_busy):
        liveness_fn = check_child_liveness_fn or check_child_liveness
        sdir_arg: pathlib.Path | None = resolved_explicit_sdir
        liveness = liveness_fn(root_cid, sdir_arg)
        if isinstance(liveness, dict) and liveness.get("busy"):
            cards_updated = _stamp_retired_shift_cards(
                root_cid,
                archived=False,
                shifts_dir=effective_shifts_dir,
                repo_root=effective_repo_root,
                manifest_path=manifest_path,
                now_utc=ts,
                retired_by=retired_by,
                retire_reason=retire_reason,
                status="draining",
                drain_custodian_cid=drain_custodian_cid,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
            _emit_supervisor_decision_effect(
                module_name="lifecycle",
                action="retire_conversation_tree",
                consumer_id="supervisor.retire_tree_consumer",
                activation_mechanism="fractalpus.supervisor.lifecycle:retire_conversation_tree",
                effective=bool(cards_updated),
                before=f"root:{root_cid},busy:True",
                after=f"status:draining,cards:{len(cards_updated)}",
                receipt_id=f"retire:{root_cid}:draining",
            )
            return {
                "retired": "",
                "draining": root_cid,
                "status": "draining",
                "drain_custodian_cid": drain_custodian_cid,
                "liveness": liveness,
                "archived": False,
                "cards_updated": cards_updated,
                "retired_by": retired_by,
                "retire_reason": retire_reason,
                "retired_utc": ts,
            }

    skipped_sorted: list[str] = []
    descendants_retired: list[dict[str, Any]] = []
    descendants_skipped_404: list[str] = []
    descendant_errors: list[dict[str, Any]] = []

    if recursive:
        skipped_shift_successors: list[str] = []
        desc_cids = discover_descendant_cids(
            root_cid,
            shifts_dir=effective_shifts_dir,
            repo_root=effective_repo_root,
            manifest_path=manifest_path,
            manifest=manifest,
            resolve_shifts_dir_fn=resolve_shifts_dir_fn,
            skipped_out=skipped_shift_successors,
            exclude_cids=excluded_set,
        )
        skipped_sorted = sorted(set(skipped_shift_successors))
        target_desc_cids = [cid for cid in desc_cids if cid not in excluded_set]

        resolved_sdir: pathlib.Path | None = None
        if resolved_explicit_sdir is not None:
            if resolved_explicit_sdir.is_dir():
                resolved_sdir = resolved_explicit_sdir
        elif resolve_shifts_dir_fn is not None:
            try:
                resolved_sdir = resolve_shifts_dir_fn(
                    manifest,
                    shifts_dir=effective_shifts_dir,
                    repo_root=effective_repo_root,
                )
            except TypeError:
                try:
                    resolved_sdir = resolve_shifts_dir_fn(
                        ws_root=repo_root_hint,
                        explicit_shifts_dir=effective_shifts_dir or None,
                    )
                except Exception:
                    resolved_sdir = None
            except Exception:
                resolved_sdir = None

        def _is_descendant_adopted_now(desc_cid: str) -> bool:
            if resolved_sdir is None or not resolved_sdir.is_dir():
                return False
            try:
                card_paths = sorted(resolved_sdir.glob("*.json"))
            except OSError:
                return False
            for card_path in card_paths:
                try:
                    if "_card_file_lock" in globals():
                        with _card_file_lock(card_path):
                            card_data = _read_json_dict_quiet(card_path)
                    else:
                        card_data = _read_json_dict_quiet(card_path)
                except Exception:
                    continue
                if not isinstance(card_data, dict):
                    continue
                card_cid = str(card_data.get("conversation_id") or card_data.get("cid") or "").strip()
                if card_cid != desc_cid:
                    continue
                if card_data.get("adopted") is True or card_data.get("surviving") is True:
                    return True
                prev_parents = {
                    str(card_data.get(k) or "").strip()
                    for k in ("adopted_by", "rebound_from", "previous_parent_cid")
                    if str(card_data.get(k) or "").strip()
                }
                if root_cid in prev_parents:
                    cur_parents = {
                        str(card_data.get(k) or "").strip()
                        for k in ("parent_conversation_id", "parent_cid", "adopted_by")
                        if str(card_data.get(k) or "").strip()
                    }
                    if any(p != root_cid for p in cur_parents):
                        return True
            return False

        def _retire_one_desc(desc_cid: str) -> tuple[str, Any]:
            try:
                if _is_descendant_adopted_now(desc_cid):
                    return ("skipped_protected", {"retired": "", "skipped_protected": desc_cid, "archived": False})
                try:
                    d_rec = _retire_conversation_quiet(
                        desc_cid,
                        archive=archive,
                        prefix=prefix,
                        call_cs_fn=call_cs_fn,
                        should_abort_fn=lambda: _is_descendant_adopted_now(desc_cid),
                    )
                except TypeError as exc:
                    if "should_abort_fn" not in str(exc):
                        raise
                    d_rec = _retire_conversation_quiet(
                        desc_cid,
                        archive=archive,
                        prefix=prefix,
                        call_cs_fn=call_cs_fn,
                    )
                if d_rec.get("skipped_protected"):
                    return ("skipped_protected", d_rec)
                return ("ok", d_rec)
            except Exception as exc:
                if _is_not_found_error(exc):
                    return ("not_found", None)
                return ("error", str(exc))

        try:
            _retire_sig = inspect.signature(parallel_retire_tree)
            _accepts_retries = "retries" in _retire_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _retire_sig.parameters.values()
            )
        except (TypeError, ValueError):
            _accepts_retries = False
        _retire_kwargs: dict[str, Any] = {"retries": 1} if _accepts_retries else {}
        try:
            _retire_results = parallel_retire_tree(target_desc_cids, _retire_one_desc, **_retire_kwargs)
        except TypeError as _retire_exc:
            if "retries" not in str(_retire_exc):
                raise
            _retire_results = parallel_retire_tree(target_desc_cids, _retire_one_desc)
        for res in _retire_results:
            desc_cid = res.item
            if not res.ok or res.value is None:
                descendant_errors.append({"conversation_id": desc_cid, "error": res.error or "unknown error"})
                continue
            status_tag, payload = res.value
            if status_tag == "skipped_protected":
                continue
            if status_tag == "not_found":
                descendants_skipped_404.append(desc_cid)
                _stamp_retired_shift_cards(
                    desc_cid,
                    archived=bool(archive),
                    shifts_dir=effective_shifts_dir or (str(resolved_sdir) if resolved_sdir else ""),
                    repo_root=effective_repo_root,
                    manifest_path=manifest_path,
                    now_utc=ts,
                    retired_by=retired_by,
                    retire_reason=retire_reason,
                    resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                    atomic_write_json_fn=atomic_write_json_fn,
                )
                continue
            if status_tag == "error":
                descendant_errors.append({"conversation_id": desc_cid, "error": str(payload)})
                continue
            d_rec = payload
            d_cards = _stamp_retired_shift_cards(
                desc_cid,
                archived=bool(d_rec["archived"]),
                shifts_dir=effective_shifts_dir or (str(resolved_sdir) if resolved_sdir else ""),
                repo_root=effective_repo_root,
                manifest_path=manifest_path,
                now_utc=ts,
                retired_by=retired_by,
                retire_reason=retire_reason,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
            descendants_retired.append({**d_rec, "cards_updated": d_cards})

    if abort_root_on_descendant_error and descendant_errors:
        result: dict[str, Any] = {
            "retired": "",
            "root_aborted": True,
            "cards_updated": [],
            "retired_utc": ts,
            "descendant_errors": descendant_errors,
        }
        if skipped_sorted:
            result["skipped_shift_successors"] = skipped_sorted
        if descendants_retired:
            result["descendants_retired"] = descendants_retired
        if descendants_skipped_404:
            result["descendants_skipped_404"] = descendants_skipped_404
        _emit_supervisor_decision_effect(
            module_name="lifecycle",
            action="retire_conversation_tree",
            consumer_id="supervisor.retire_tree_consumer",
            activation_mechanism="fractalpus.supervisor.lifecycle:retire_conversation_tree",
            effective=False,
            before=f"root:{root_cid}",
            after=f"root_aborted:True,desc_errors:{len(descendant_errors)}",
            receipt_id=f"retire:{root_cid}:aborted",
            crash_count=1 if descendant_errors else 0,
        )
        return result

    # Retire root last (bottom-up) so descendants are cleaned up before their parent.
    root_rec = _retire_conversation_quiet(
        root_cid,
        archive=archive,
        prefix=prefix,
        call_cs_fn=call_cs_fn,
    )
    cards_updated: list[str] | None = None
    if not manifest_path:
        cand_sdir: pathlib.Path | None = resolved_explicit_sdir
        if cand_sdir is None and effective_repo_root:
            _default_sdir = pathlib.Path(effective_repo_root) / ".ops" / "shifts"
            if _default_sdir.is_dir():
                cand_sdir = _default_sdir
        if cand_sdir is not None and cand_sdir.is_dir():
            clean_root_cid = str(root_cid or "").strip()
            direct_candidates = [
                cand_sdir / "active" / f"{clean_root_cid}.json",
                cand_sdir / f"{clean_root_cid}.json",
            ]
            direct_hits = [p for p in direct_candidates if p.is_file()]
            if direct_hits:
                write_json = atomic_write_json_fn or _atomic_write_json

                def _stamp_direct(latest: dict[str, Any]) -> bool:
                    latest["retired"] = True
                    latest["active"] = False
                    latest["archived"] = bool(root_rec["archived"])
                    latest["retired_utc"] = ts
                    latest["status"] = "retired"
                    if str(retired_by or "").strip():
                        latest["retired_by"] = retired_by
                    if str(retire_reason or "").strip():
                        latest["retire_reason"] = retire_reason
                    return True

                stamped: list[str] = []
                for cp in direct_hits:
                    if _update_card_locked(
                        cp,
                        expected_cid=clean_root_cid,
                        mutate_fn=_stamp_direct,
                        write_json_fn=write_json,
                    ):
                        stamped.append(str(cp))
                if stamped:
                    cards_updated = stamped
    if cards_updated is None:
        cards_updated = _stamp_retired_shift_cards(
            root_cid,
            archived=bool(root_rec["archived"]),
            shifts_dir=effective_shifts_dir,
            repo_root=effective_repo_root,
            manifest_path=manifest_path,
            now_utc=ts,
            retired_by=retired_by,
            retire_reason=retire_reason,
            resolve_shifts_dir_fn=resolve_shifts_dir_fn,
            atomic_write_json_fn=atomic_write_json_fn,
        )
    result: dict[str, Any] = {
        "retired": root_cid,
        "new_title": str(root_rec.get("new_title") or ""),
        "archived": bool(root_rec.get("archived", False)),
        "cards_updated": cards_updated,
        "retired_utc": ts,
    }
    if str(retired_by or "").strip():
        result["retired_by"] = retired_by
    if str(retire_reason or "").strip():
        result["retire_reason"] = retire_reason
    if skipped_sorted:
        result["skipped_shift_successors"] = skipped_sorted
    if descendants_retired:
        result["descendants_retired"] = descendants_retired
    if descendants_skipped_404:
        result["descendants_skipped_404"] = descendants_skipped_404
    if descendant_errors:
        result["descendant_errors"] = descendant_errors
    _emit_supervisor_decision_effect(
        module_name="lifecycle",
        action="retire_conversation_tree",
        consumer_id="supervisor.retire_tree_consumer",
        activation_mechanism="fractalpus.supervisor.lifecycle:retire_conversation_tree",
        effective=bool(not descendant_errors),
        before=f"root:{root_cid},recursive:{bool(recursive)}",
        after=f"retired:{root_cid},desc:{len(descendants_retired)},cards:{len(cards_updated)},errors:{len(descendant_errors)}",
        receipt_id=f"retire:{root_cid}",
        crash_count=1 if descendant_errors else 0,
    )
    return result


VALID_ROTATE_TRIGGERS: frozenset[str] = frozenset({"yellow", "red", "phase_boundary"})


_VALID_ACK_STATUSES: frozenset[str] = frozenset({"ok", "ack", "acknowledged", "accepted", "ready"})


_REJECTED_ACK_STATUSES: frozenset[str] = frozenset({"rejected", "denied", "error", "failed", "nack"})


def _is_ack_dict_valid(
    d: dict[str, Any],
    from_cid: str,
    new_cid: str,
    handoff_data: dict[str, Any] | None = None,
) -> bool:
    if d.get("acknowledged") is False:
        return False
    status = str(d.get("status") or "").strip().lower()
    if status in _REJECTED_ACK_STATUSES:
        return False
    ack_ok = d.get("acknowledged") is True or status in _VALID_ACK_STATUSES
    if not ack_ok:
        return False
    ack_succ = str(
        d.get("successor_cid")
        or d.get("new_cid")
        or d.get("new_conversation_id")
        or d.get("conversation_id")
        or ""
    ).strip()
    ack_from = str(
        d.get("from_cid") or d.get("old_cid") or d.get("previous_cid") or ""
    ).strip()
    if ack_succ != new_cid or ack_from != from_cid:
        return False
    if isinstance(handoff_data, dict):
        for key in ("generation", "handoff_id", "shift_id", "handoff_utc"):
            expected = str(handoff_data.get(key) or "").strip()
            if expected and str(d.get(key) or "").strip() != expected:
                return False
    return True


def _is_successor_ack_valid(
    from_cid: str,
    new_cid: str,
    hdir: pathlib.Path,
    handoff_data: dict[str, Any] | None,
    ack_fn: Callable[[str, str, pathlib.Path], bool | dict[str, Any]] | None,
) -> bool:
    if ack_fn is not None:
        try:
            ack_res = ack_fn(from_cid, new_cid, hdir)
        except Exception:
            return False
        if ack_res is True:
            return True
        if isinstance(ack_res, dict):
            return _is_ack_dict_valid(ack_res, from_cid, new_cid, handoff_data)
        return False
    ack_file = hdir / "SHIFT_HANDOFF_ACK.json"
    if ack_file.is_file():
        ack_data = _read_json_dict_quiet(ack_file)
        if isinstance(ack_data, dict) and _is_ack_dict_valid(ack_data, from_cid, new_cid, handoff_data):
            return True
    if isinstance(handoff_data, dict):
        for ack_key in ("successor_ack", "handoff_ack"):
            sub = handoff_data.get(ack_key)
            if isinstance(sub, dict) and _is_ack_dict_valid(sub, from_cid, new_cid, handoff_data):
                return True
        if handoff_data.get("acknowledged") is True:
            if _is_ack_dict_valid(handoff_data, from_cid, new_cid, handoff_data):
                return True
    return False


def rotate_conversation(
    from_cid: str,
    handoff_dir: str | pathlib.Path,
    trigger: str,
    *,
    new_cid: str = "",
    exclude_cids: Iterable[str] | None = None,
    archive: bool = True,
    recursive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    registry_json: str = "",
    dry_run: bool = False,
    now_utc: str = "",
    launch_fn: Callable[[], str] | None = None,
    ack_fn: Callable[[str, str, pathlib.Path], bool | dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Atomically rotate from `from_cid` with handoff artifacts and bottom-up retirement."""
    ts = now_utc or _utc_now_iso()
    cleaned_from = str(from_cid or "").strip()
    if not cleaned_from:
        raise ValueError("from_cid must be a non-empty string.")
    cleaned_trigger = str(trigger or "").strip()
    if cleaned_trigger not in VALID_ROTATE_TRIGGERS:
        raise ValueError(
            f"Invalid trigger {trigger!r}: expected one of {sorted(VALID_ROTATE_TRIGGERS)}."
        )
    hdir = pathlib.Path(handoff_dir)
    if not hdir.exists() or not hdir.is_dir():
        raise ValueError(f"handoff_dir does not exist or is not a directory: {hdir}")

    handoff_json_path = hdir / "SHIFT_HANDOFF.json"
    handoff_md_path = hdir / "SHIFT_HANDOFF.md"
    handoff_json_found = handoff_json_path.is_file()
    handoff_data = _read_json_dict_quiet(handoff_json_path) if handoff_json_found else None
    handoff_json_valid = isinstance(handoff_data, dict) and len(handoff_data) > 0
    handoff_md_found = handoff_md_path.is_file()
    md_text = ""
    if handoff_md_found:
        try:
            md_text = handoff_md_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            md_text = ""
    handoff_md_valid = bool(md_text.strip())

    cleaned_new = str(new_cid or "").strip()
    if isinstance(handoff_data, dict) and not cleaned_new:
        for key in ("new_conversation_id", "new_cid", "successor_cid"):
            cand = str(handoff_data.get(key) or "").strip()
            if cand:
                cleaned_new = cand
                break
    if cleaned_new and cleaned_new == cleaned_from:
        raise ValueError("new_cid must be distinct from from_cid (self-successorship is not allowed).")

    explicit_excludes = {
        str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()
    }
    protected_cids: set[str] = set(explicit_excludes)
    if cleaned_new:
        protected_cids.add(cleaned_new)

    def _collect_records(obj: Any, out: list[dict[str, Any]]) -> None:
        if isinstance(obj, dict):
            cid_val = str(obj.get("conversation_id") or obj.get("cid") or "").strip()
            if cid_val:
                out.append(obj)
            for list_key in ("entries", "children", "lanes", "conversations", "cards", "records"):
                sub = obj.get(list_key)
                if isinstance(sub, list):
                    for item in sub:
                        _collect_records(item, out)
                elif isinstance(sub, dict):
                    for item in sub.values():
                        _collect_records(item, out)
        elif isinstance(obj, list):
            for item in obj:
                _collect_records(item, out)

    candidate_records: list[dict[str, Any]] = []

    if registry_json:
        reg_path = pathlib.Path(registry_json)
        if reg_path.is_file():
            reg_data = _read_json_dict_quiet(reg_path)
            if reg_data is not None:
                _collect_records(reg_data, candidate_records)

    if isinstance(manifest, dict):
        _collect_records(manifest, candidate_records)
    elif manifest_path:
        man_path = pathlib.Path(manifest_path)
        if man_path.is_file():
            man_data = _read_json_dict_quiet(man_path)
            if man_data is not None:
                _collect_records(man_data, candidate_records)

    resolved_sdir: pathlib.Path | None = None
    if shifts_dir:
        sdir_path = pathlib.Path(shifts_dir)
        if sdir_path.is_dir():
            resolved_sdir = sdir_path
    elif resolve_shifts_dir_fn is not None:
        try:
            resolved_sdir = resolve_shifts_dir_fn(manifest, shifts_dir=shifts_dir, repo_root=repo_root)
        except TypeError:
            try:
                ws = pathlib.Path(repo_root) if repo_root else None
                resolved_sdir = resolve_shifts_dir_fn(ws_root=ws, explicit_shifts_dir=shifts_dir or None)
            except Exception:
                resolved_sdir = None
        except Exception:
            resolved_sdir = None

    if resolved_sdir is not None and resolved_sdir.is_dir():
        try:
            for card_path in sorted(resolved_sdir.glob("*.json")):
                card_data = _read_json_dict_quiet(card_path)
                if isinstance(card_data, dict):
                    _collect_records(card_data, candidate_records)
        except OSError:
            pass

    for rec in candidate_records:
        rec_cid = str(rec.get("conversation_id") or rec.get("cid") or "").strip()
        if not rec_cid:
            continue
        if rec.get("adopted") is True or rec.get("surviving") is True:
            protected_cids.add(rec_cid)
            continue
        prev_parents = {
            str(rec.get(k) or "").strip()
            for k in ("adopted_by", "rebound_from", "previous_parent_cid")
            if str(rec.get(k) or "").strip()
        }
        if cleaned_from in prev_parents:
            cur_parents = {
                str(rec.get(k) or "").strip()
                for k in ("parent_conversation_id", "parent_cid", "adopted_by")
                if str(rec.get(k) or "").strip()
            }
            if any(p != cleaned_from for p in cur_parents):
                protected_cids.add(rec_cid)

    if cleaned_from not in explicit_excludes:
        protected_cids.discard(cleaned_from)

    if dry_run:
        successor_ack_valid = (
            _is_successor_ack_valid(cleaned_from, cleaned_new, hdir, handoff_data, ack_fn)
            if cleaned_new
            else False
        )
        _emit_supervisor_decision_effect(
            module_name="lifecycle",
            action="rotate_conversation",
            consumer_id="supervisor.rotation_consumer",
            activation_mechanism="fractalpus.supervisor.lifecycle:rotate_conversation",
            effective=False,
            provenance="dry_run",
            before=f"from:{cleaned_from},trigger:{cleaned_trigger},dry_run:True",
            after=f"to:{cleaned_new or 'pending'},ack:{successor_ack_valid}",
            receipt_id=f"rotate:{cleaned_from}:dry",
        )
        return {
            "ok": True,
            "action": "rotate",
            "dry_run": True,
            "from_cid": cleaned_from,
            "new_cid": cleaned_new,
            "trigger": cleaned_trigger,
            "handoff_dir": str(hdir),
            "handoff_json_found": handoff_json_found,
            "handoff_json_valid": handoff_json_valid,
            "handoff_md_found": handoff_md_found,
            "handoff_md_valid": handoff_md_valid,
            "successor_ack_valid": successor_ack_valid,
            "protected_cids": sorted(protected_cids),
            "planned_archive": bool(archive),
            "planned_recursive": bool(recursive),
            "timestamp_utc": ts,
        }

    if not handoff_json_found or not handoff_json_valid:
        raise ValueError(f"Missing or invalid SHIFT_HANDOFF.json in {hdir}")
    if not handoff_md_found or not handoff_md_valid:
        raise ValueError(f"Missing or empty SHIFT_HANDOFF.md in {hdir}")

    if not cleaned_new and launch_fn is not None:
        cleaned_new = str(launch_fn() or "").strip()
        if cleaned_new:
            if cleaned_new == cleaned_from:
                raise ValueError("new_cid must be distinct from from_cid (self-successorship is not allowed).")
            protected_cids.add(cleaned_new)

    if not cleaned_new:
        raise ValueError("Missing successor conversation_id (new_cid) for rotation.")

    successor_ack_valid = _is_successor_ack_valid(
        cleaned_from, cleaned_new, hdir, handoff_data, ack_fn
    )
    if not successor_ack_valid:
        raise ValueError(
            f"Missing or mismatched successor ACK for {cleaned_new!r} (from {cleaned_from!r})."
        )

    retire_result = retire_conversation_tree(
        cleaned_from,
        archive=archive,
        recursive=recursive,
        prefix=prefix,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        manifest=manifest,
        now_utc=ts,
        exclude_cids=protected_cids,
        abort_root_on_descendant_error=True,
        call_cs_fn=call_cs_fn,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
        atomic_write_json_fn=atomic_write_json_fn,
    )
    descendant_errors = list(retire_result.get("descendant_errors") or [])
    ok = len(descendant_errors) == 0
    result: dict[str, Any] = {
        "ok": ok,
        "action": "rotate",
        "dry_run": False,
        "from_cid": cleaned_from,
        "new_cid": cleaned_new,
        "trigger": cleaned_trigger,
        "handoff_dir": str(hdir),
        "handoff_json_found": handoff_json_found,
        "handoff_json_valid": handoff_json_valid,
        "handoff_md_found": handoff_md_found,
        "handoff_md_valid": handoff_md_valid,
        "successor_ack_valid": successor_ack_valid,
        "protected_cids": sorted(protected_cids),
        "retire_result": retire_result,
        "timestamp_utc": ts,
    }
    if descendant_errors:
        result["error"] = "descendant_retire_failed"
        result["descendant_errors"] = descendant_errors
    _emit_supervisor_decision_effect(
        module_name="lifecycle",
        action="rotate_conversation",
        consumer_id="supervisor.rotation_consumer",
        activation_mechanism="fractalpus.supervisor.lifecycle:rotate_conversation",
        effective=bool(ok),
        before=f"from:{cleaned_from},trigger:{cleaned_trigger}",
        after=f"to:{cleaned_new},ok:{ok},desc_errors:{len(descendant_errors)}",
        receipt_id=f"rotate:{cleaned_from}:{cleaned_new}",
        crash_count=1 if descendant_errors else 0,
    )
    return result


def _default_validate_handoff_minimal(path: pathlib.Path, _kind: str) -> list[str]:
    data = _read_json_dict_quiet(path)
    if data is None:
        return [f"invalid_json:{path}"]
    required = ("schema_version", "shift_id", "role_level", "conversation_id", "handoff_utc", "trigger_level")
    return [f"missing_field:{k}" for k in required if not str(data.get(k) or "").strip()]


def resolve_lifecycle_ops_dir(
    repo_root: Path,
    ops_dir: str | Path | None = None,
    *,
    paths: Mapping[str, Any] | None = None,
) -> Path:
    """Anchor both the CLI override and configured runtime directory to the target repo."""
    override = str(ops_dir or "").strip()
    if override:
        return _resolve_path_against(override, repo_root)
    if paths is None:
        paths = _import_config_loader().resolve_paths(repo_root)
    configured = str(paths.get("ops_runtime_dir") or "").strip()
    return _resolve_path_against(configured or ".ops", repo_root)


def _run_lifecycle_action(
    *,
    action: str,
    shift_id: str,
    role_level: str,
    conversation_id: str,
    parent_cid: str,
    trigger_level: str,
    trigger_reasons: list[str],
    intent: str,
    next_moves: list[str],
    manifest: str,
    repo_root_arg: str,
    ops_dir_arg: str,
    current_md_arg: str,
    handoff_out_arg: str,
    no_retire: bool,
    dry_run: bool,
    archive: bool = True,
    recursive: bool = True,
    new_conversation_id: str = "",
    shifts_dir_arg: str = "",
    artifact_dir: str = "",
    telemetry_overrides: dict[str, Any] | None = None,
    snapshot_fn: Callable[..., dict[str, Any]] | None = None,
    validate_packet_fn: Callable[[pathlib.Path, str], list[str]] | None = None,
    retire_fn: Callable[..., dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    load_config_fn: Callable[[pathlib.Path], dict[str, Any]] | None = None,
    resolve_paths_fn: Callable[..., dict[str, Any]] | None = None,
    resolve_shift_budgets_fn: Callable[..., dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> int:
    safe_id = _sanitize_scope_segment(shift_id, label="shift_id")
    explicit_old_cid = str(conversation_id or "").strip()
    clean_new_cid = str(new_conversation_id or "").strip()
    if action == "rotate-shift" and explicit_old_cid and clean_new_cid and explicit_old_cid == clean_new_cid:
        raise ValueError(
            f"rotate-shift requires distinct conversation_id and new_conversation_id (got {explicit_old_cid!r})."
        )
    repo_root = pathlib.Path(repo_root_arg).resolve() if repo_root_arg else pathlib.Path.cwd().resolve()

    if load_config_fn is None or resolve_paths_fn is None or resolve_shift_budgets_fn is None:
        config_loader = _import_config_loader()
        load_config_fn = load_config_fn or config_loader.load_config
        resolve_paths_fn = resolve_paths_fn or config_loader.resolve_paths
        resolve_shift_budgets_fn = resolve_shift_budgets_fn or config_loader.resolve_shift_budgets

    cfg = load_config_fn(repo_root)
    paths = resolve_paths_fn(repo_root, cfg=cfg)
    ops_dir = resolve_lifecycle_ops_dir(repo_root, ops_dir_arg, paths=paths)
    canonical_board = repo_root / ".ops" / "CURRENT.md"
    raw_cur = str(paths.get("current_state_path") or "").strip()
    configured_board = repo_root / raw_cur if raw_cur else canonical_board
    current_md_path = pathlib.Path(current_md_arg) if str(current_md_arg or "").strip() else configured_board

    if str(handoff_out_arg or "").strip():
        ho_p = pathlib.Path(handoff_out_arg)
        if ho_p.suffix.lower() == ".json":
            handoff_json_path = ho_p
            handoff_md_path = ho_p.with_suffix(".md")
        else:
            handoff_json_path = ho_p / "SHIFT_HANDOFF.json"
            handoff_md_path = ho_p / "SHIFT_HANDOFF.md"
    else:
        handoff_json_path = ops_dir / "shifts" / safe_id / "SHIFT_HANDOFF.json"
        handoff_md_path = handoff_json_path.with_suffix(".md")

    gh_repo = str((cfg.get("github") or {}).get("repo") or cfg.get("github_repo") or "").strip()
    if action == "rotate-shift":
        boards = {configured_board.resolve(), current_md_path.resolve(), canonical_board.resolve()}
        if any(path.resolve() in boards for path in (handoff_json_path, handoff_md_path)):
            raise ValueError("rotate-shift handoff would overwrite the current board")

    manifest_path = pathlib.Path(manifest).resolve() if str(manifest or "").strip() else None
    snap_fn = snapshot_fn or collect_live_shift_snapshot
    snapshot = snap_fn(
        repo_root=repo_root,
        ops_dir=ops_dir,
        gh_repo=gh_repo,
        manifest_path=manifest_path,
    )

    now_utc = snapshot["collected_utc"]
    effective_cid = str(conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or f"{safe_id}-local").strip()
    clean_reasons = [str(r).strip() for r in trigger_reasons if str(r).strip()]
    if not clean_reasons:
        clean_reasons = [f"{action}:{safe_id}"]
    clean_moves = [str(m).strip() for m in next_moves if str(m).strip()]
    board_audit = snapshot.get("board_audit") if isinstance(snapshot.get("board_audit"), dict) else {}
    autopilot_health = (
        snapshot.get("autopilot_health") if isinstance(snapshot.get("autopilot_health"), dict) else {}
    )
    if action == "rotate-shift":
        default_moves = [
            f"Review git HEAD `{snapshot['git_head']}` and live status before editing.",
            "Verify lights-out `fractalpus autopilot` (`heartbeat`, `release_train`, `ci_triage`) and board drift check; do NOT propagate manual multi-CoS merge-babysitter farms.",
            "Launch next wave or shift from this validated SHIFT_HANDOFF.json.",
        ]
    else:
        default_moves = [
            f"Review git HEAD `{snapshot['git_head']}` and live status before editing.",
            "Inspect open PRs/issues and remaining unresolved tensions.",
            "Launch next wave or shift from this validated SHIFT_HANDOFF.json.",
        ]
    for dm in default_moves:
        if len(clean_moves) >= 3:
            break
        clean_moves.append(dm)

    done_children = [c for c in snapshot["children"] if c.get("done_ok") and c.get("conversation_id")]
    pending_children = [c for c in snapshot["children"] if not c.get("done_ok")]
    tensions = [
        f"child {c.get('slot') or c.get('conversation_id')} not DONE (state={c.get('done_state')})"
        for c in pending_children
    ]
    if board_audit:
        if not board_audit.get("present") or board_audit.get("stale"):
            tensions.append(
                f"board_audit cache stale/missing (present={bool(board_audit.get('present'))}, age_seconds={board_audit.get('age_seconds')})"
            )
        if int(board_audit.get("stale_in_progress") or 0) > 0:
            tensions.append(f"board_audit stale_in_progress={int(board_audit.get('stale_in_progress') or 0)}")
        if int(board_audit.get("starved_mega_epics") or 0) > 0:
            tensions.append(f"board_audit starved_mega_epics={int(board_audit.get('starved_mega_epics') or 0)}")
    if autopilot_health and str(autopilot_health.get("status") or "") != "running":
        tensions.append(f"autopilot not running (status={autopilot_health.get('status') or 'unknown'})")
    receipts = [
        f"git_head={snapshot['git_head']}",
        f"worktrees={len(snapshot['worktrees'])}",
        f"open_prs={len(snapshot['open_prs'])}",
        f"open_issues={len(snapshot['open_issues'])}",
        f"children_done={len(done_children)}/{len(snapshot['children'])}",
        f"board_audit_findings={int(board_audit.get('total_findings') or 0)}",
        f"board_stale_in_progress={int(board_audit.get('stale_in_progress') or 0)}",
        f"board_starved_mega_epics={int(board_audit.get('starved_mega_epics') or 0)}",
        f"autopilot_status={autopilot_health.get('status') or 'unknown'}",
        f"autopilot_pid={autopilot_health.get('pid')}",
    ]

    handoff: dict[str, Any] = {
        "schema_version": "1.0",
        "shift_id": safe_id,
        "role_level": role_level,
        "conversation_id": effective_cid,
        "parent_conversation_id": str(parent_cid or "").strip(),
        "handoff_utc": now_utc,
        "trigger_level": trigger_level,
        "trigger_reasons": clean_reasons,
        "original_intent_verbatim": str(intent or f"{action} {safe_id}").strip(),
        "verified_receipts": receipts,
        "board_audit": board_audit,
        "autopilot_health": autopilot_health,
        "active_state": {
            "git_head": snapshot["git_head"],
            "git_status": snapshot["git_status"],
            "worktrees_count": len(snapshot["worktrees"]),
            "open_prs": [pr.get("number") for pr in snapshot["open_prs"] if isinstance(pr, dict)],
            "open_issues_count": len(snapshot["open_issues"]),
            "children_done": [c.get("slot") for c in done_children],
            "children_pending": [c.get("slot") for c in pending_children],
            "board_audit": board_audit,
            "autopilot_health": autopilot_health,
        },
        "rejected_paths": [],
        "unresolved_tensions": tensions,
        "first_three_moves": clean_moves,
    }

    tel_out: dict[str, Any] = {}
    children_tel_reported = 0
    if action == "close-wave":
        agg_tel, children_tel_reported = _aggregate_child_telemetry(
            snapshot["children"],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, agg_tel, telemetry_overrides)
        if children_tel_reported > 0:
            handoff["active_state"]["telemetry_children_reported"] = children_tel_reported
    else:
        pcp_tel = load_pcp_telemetry(
            effective_cid,
            search_dirs=[handoff_json_path.parent],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, pcp_tel)
        if "steps" not in tel_out and "steps" not in (telemetry_overrides or {}):
            for reason in clean_reasons:
                m = _STEPS_REASON_RE.search(reason)
                if m:
                    tel_out["steps"] = int(m.group(1))
                    break
        _merge_telemetry(tel_out, {}, telemetry_overrides)

    for k, v in tel_out.items():
        if v is not None:
            handoff[k] = v

    val_fn = validate_packet_fn or _default_validate_handoff_minimal
    if dry_run:
        with tempfile.TemporaryDirectory() as td:
            tmp_hf = pathlib.Path(td) / "SHIFT_HANDOFF.json"
            _atomic_write_json(tmp_hf, handoff)
            handoff_errors = val_fn(tmp_hf, "handoff")
    else:
        _atomic_write_json(handoff_json_path, handoff)
        _atomic_write_text(handoff_md_path, render_shift_handoff_md(handoff))
        handoff_errors = val_fn(handoff_json_path, "handoff")

    pinned_new: dict[str, Any] | None = None
    pin_error: dict[str, Any] | None = None
    severed_new_parent: dict[str, Any] | None = None
    exclude_for_retire: set[str] = {clean_new_cid} if (action == "rotate-shift" and clean_new_cid) else set()

    # Sever L0 successor's parent edge BEFORE retiring old_cid so it can never be caught in cascade.
    if action == "rotate-shift" and clean_new_cid and not dry_run:
        if _normalize_bus_level(role_level, default="") == "l0":
            desired_parent = "human"
            if explicit_old_cid:
                old_cards = _discover_card_paths_for_cid(
                    explicit_old_cid,
                    shifts_dir=shifts_dir_arg,
                    repo_root=str(repo_root),
                    manifest_path=str(manifest_path) if manifest_path else "",
                    resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                )
                for _, old_card in old_cards:
                    old_parent = str(
                        old_card.get("parent_conversation_id")
                        or old_card.get("parent_cid")
                        or ""
                    ).strip()
                    if old_parent and old_parent != explicit_old_cid and old_parent != clean_new_cid:
                        desired_parent = old_parent
                        break
            new_cards = _discover_card_paths_for_cid(
                clean_new_cid,
                shifts_dir=shifts_dir_arg,
                repo_root=str(repo_root),
                manifest_path=str(manifest_path) if manifest_path else "",
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
            )
            write_json = atomic_write_json_fn or _atomic_write_json
            updated_new_paths: list[str] = []

            def _sever_new_card(latest: dict[str, Any]) -> bool:
                cur_parent = str(latest.get("parent_conversation_id") or "").strip()
                cur_parent_cid = str(latest.get("parent_cid") or "").strip()
                old_ref_parent = bool(explicit_old_cid) and cur_parent == explicit_old_cid
                old_ref_parent_cid = bool(explicit_old_cid) and cur_parent_cid == explicit_old_cid
                effective_parent = cur_parent or cur_parent_cid
                if effective_parent and effective_parent != explicit_old_cid and not old_ref_parent_cid:
                    return False
                has_parent_cid_key = "parent_cid" in latest
                changed = False
                if (not cur_parent) or old_ref_parent or old_ref_parent_cid:
                    if latest.get("parent_conversation_id") != desired_parent:
                        latest["parent_conversation_id"] = desired_parent
                        changed = True
                if has_parent_cid_key and latest.get("parent_cid") != desired_parent:
                    latest["parent_cid"] = desired_parent
                    changed = True
                if not changed:
                    return False
                latest["updated_utc"] = now_utc
                return True

            for cp, _new_card in new_cards:
                if _update_card_locked(
                    cp,
                    expected_cid=clean_new_cid,
                    mutate_fn=_sever_new_card,
                    write_json_fn=write_json,
                ):
                    updated_new_paths.append(str(cp))
            if updated_new_paths:
                severed_new_parent = {
                    "conversation_id": clean_new_cid,
                    "parent_conversation_id": desired_parent,
                    "cards_updated": updated_new_paths,
                }

    retired: list[dict[str, Any]] = []
    retired_cids: set[str] = set()
    would_retire: list[str] = []
    retire_errors: list[dict[str, Any]] = []

    def _retire_one(target_cid: str) -> dict[str, Any]:
        if retire_fn is not None:
            try:
                sig = inspect.signature(retire_fn)
                accepts_recursive = "recursive" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                accepts_exclude = "exclude_cids" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_recursive = False
                accepts_exclude = False
            kwargs: dict[str, Any] = {"archive": archive}
            if accepts_recursive:
                kwargs["recursive"] = recursive
            if accepts_exclude and exclude_for_retire:
                kwargs["exclude_cids"] = exclude_for_retire
            return retire_fn(target_cid, **kwargs)
        if recursive:
            return retire_conversation_tree(
                target_cid,
                archive=archive,
                recursive=True,
                shifts_dir=shifts_dir_arg,
                repo_root=str(repo_root),
                manifest_path=str(manifest_path) if manifest_path else "",
                now_utc=now_utc,
                exclude_cids=exclude_for_retire or None,
                call_cs_fn=call_cs_fn,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
        return _retire_conversation_quiet(target_cid, archive=archive, call_cs_fn=call_cs_fn)

    for c in done_children:
        cid = str(c["conversation_id"])
        if cid in exclude_for_retire:
            continue
        if dry_run or no_retire:
            would_retire.append(cid)
            continue
        try:
            retired.append(_retire_one(cid))
            retired_cids.add(cid)
        except Exception as exc:
            retire_errors.append({"conversation_id": cid, "error": str(exc)})

    if (
        action == "rotate-shift"
        and explicit_old_cid
        and not explicit_old_cid.endswith("-local")
        and explicit_old_cid not in retired_cids
    ):
        if dry_run or no_retire:
            if explicit_old_cid not in would_retire:
                would_retire.append(explicit_old_cid)
        else:
            try:
                retired.append(_retire_one(explicit_old_cid))
                retired_cids.add(explicit_old_cid)
            except Exception as exc:
                retire_errors.append({"conversation_id": explicit_old_cid, "error": str(exc)})

    if action == "rotate-shift" and clean_new_cid and not dry_run:
        should_pin = _should_auto_pin_level(role_level, cfg=cfg)
        if call_cs_fn is not None:
            try:
                _apply_conversation_pin(
                    clean_new_cid,
                    pinned=should_pin,
                    archived=False,
                    call_cs_fn=call_cs_fn,
                )
                pinned_new = {"conversation_id": clean_new_cid, "pinned": should_pin}
            except Exception as exc:
                pin_error = {"conversation_id": clean_new_cid, "error": str(exc)}

    current_md_info: dict[str, Any] = {"path": str(current_md_path), "updated": False}
    # Rotation publishes SHIFT_HANDOFF.* only. The project owns the live wave board.
    if action == "close-wave" and not dry_run:
        max_chars = int(resolve_shift_budgets_fn(repo_root, cfg=cfg).get("max_current_chars", 4096))
        summary_lines = [
            "# Live Ops Board (`.ops/CURRENT.md`)",
            "",
            f"- **Last Action:** `{action}` (`{safe_id}`)",
            f"- **Updated UTC:** `{now_utc}`",
            f"- **Main HEAD:** `{snapshot['git_head']}`",
            f"- **Worktrees:** `{len(snapshot['worktrees'])}`",
            f"- **Open PRs:** `{len(snapshot['open_prs'])}` | **Open Issues:** `{len(snapshot['open_issues'])}`",
            f"- **Children DONE:** `{len(done_children)}/{len(snapshot['children'])}` | **Retired:** `{len(retired)}`",
            f"- **Handoff JSON:** `{handoff_json_path}`",
            f"- **Handoff MD:** `{handoff_md_path}`",
            "",
            "## First Three Moves",
            *[f"{i}. {m}" for i, m in enumerate(clean_moves[:3], start=1)],
        ]
        meta = update_current_md(current_md_path, summary_lines=summary_lines, max_chars=max_chars)
        current_md_info = {**meta, "updated": True}

    receipt = {
        "action": action,
        "shift_id": safe_id,
        "dry_run": bool(dry_run),
        "no_retire": bool(no_retire),
        "handoff_valid": len(handoff_errors) == 0,
        "handoff_errors": handoff_errors,
        "handoff_json": str(handoff_json_path),
        "handoff_md": str(handoff_md_path),
        "current_md": current_md_info,
        "retired": retired,
        "would_retire": would_retire,
        "retire_errors": retire_errors,
        "telemetry": tel_out,
        "snapshot": snapshot,
    }
    if pinned_new is not None:
        receipt["pinned_new"] = pinned_new
    if pin_error is not None:
        receipt["pin_error"] = pin_error
    if severed_new_parent is not None:
        receipt["severed_new_parent"] = severed_new_parent
    if action == "close-wave":
        receipt["worktree_gc_dry_run"] = _run_closeout_worktree_gc_dry_run(repo_root)
    print(json.dumps(receipt, indent=2), flush=True)
    return 0 if (receipt["handoff_valid"] and not retire_errors) else 1


def _run_closeout_worktree_gc_dry_run(repo_root: str | pathlib.Path | None) -> dict[str, Any]:
    """Run a non-destructive `worktree_ops.gc_worktrees(..., dry_run=True)` closeout hook."""
    if os.environ.get("FRACTALPUS_DISABLE_AUTO_WT_GC", "").strip() == "1":
        return {"skipped": True, "reason": "FRACTALPUS_DISABLE_AUTO_WT_GC=1", "dry_run": True}
    try:
        from fractalpus.worktree_ops import gc_worktrees

        raw = gc_worktrees(repo_root=repo_root, dry_run=True, apply=False)
        if not isinstance(raw, Mapping):
            return {
                "ok": False,
                "dry_run": True,
                "error": f"unexpected_return_type:{type(raw).__name__}",
            }
        out: dict[str, Any] = {
            "ok": bool(raw.get("ok", True)),
            "dry_run": True,
            "would_remove_count": int(
                raw.get("candidate_count", len(raw.get("candidates", []) or []))
            ),
            "kept_count": int(
                raw.get("skipped_count", len(raw.get("skipped", []) or []))
            ),
        }
        for key in ("scanned_count", "removed_count", "kill_switch_active", "summary", "exit_code"):
            if key in raw:
                out[key] = raw[key]
        return out
    except Exception as exc:
        return {"ok": False, "dry_run": True, "error": f"{type(exc).__name__}: {exc}"}


def cmd_close_wave(args: argparse.Namespace, **deps: Any) -> int:
    return _run_lifecycle_action(
        action="close-wave",
        shift_id=args.wave,
        role_level="L0",
        conversation_id="",
        parent_cid="",
        trigger_level="phase_boundary",
        trigger_reasons=[f"close-wave:{args.wave}"],
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(getattr(args, "archive", True)),
        recursive=bool(getattr(args, "recursive", True)),
        shifts_dir_arg=str(getattr(args, "shifts_dir", "") or ""),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
        **deps,
    )


def cmd_rotate_shift(
    args: argparse.Namespace,
    *,
    normalize_bus_level_fn: Callable[[str | None], str] | None = None,
    format_level_display_fn: Callable[[str], str] | None = None,
    **deps: Any,
) -> int:
    norm_fn = normalize_bus_level_fn or _normalize_bus_level
    fmt_fn = format_level_display_fn or _format_level_display
    norm_role_level = norm_fn(args.role_level)
    return _run_lifecycle_action(
        action="rotate-shift",
        shift_id=args.shift_id,
        role_level=fmt_fn(norm_role_level),
        conversation_id=args.conversation_id,
        parent_cid=args.parent_cid,
        trigger_level=args.trigger_level,
        trigger_reasons=args.trigger_reason,
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(getattr(args, "archive", True)),
        recursive=bool(getattr(args, "recursive", False)),
        new_conversation_id=str(getattr(args, "new_conversation_id", "") or ""),
        shifts_dir_arg=str(getattr(args, "shifts_dir", "") or ""),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
        **deps,
    )
