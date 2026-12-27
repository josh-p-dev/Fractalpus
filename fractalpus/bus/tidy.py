"""Cellular registration for the `fractalpus bus tidy` sidebar hygiene subcommand."""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any

from fractalpus import config_loader
from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus.reap_orphans import (
    _card_cid,
    _card_level,
    _card_title,
    _load_cards,
    _normalize_ws_path,
    _resolve_shifts_dirs_list,
    _stamp_card_archived_on_disk,
    _utc_now_iso,
)
from fractalpus.supervisor.common import _normalize_bus_level
from fractalpus.supervisor import lifecycle as _supervisor_lifecycle

_DONE_TERMINAL_STATUSES = frozenset({"completed", "done", "success"})
_CARD_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
_BUS_TAG_MARKERS = frozenset({
    "fractalpus",
    "org-bus",
    "bus",
    "l0",
    "l1",
    "l2",
    "l3",
    "sniper",
    "shift-ended",
})
_LEVEL_TAG_RE = re.compile(r"^(?:level:)?(l[0-3])$", re.IGNORECASE)
_LEVEL_TITLE_RE = re.compile(r"\[(?:SHIFT-ENDED\]\s*\[)?(L[0-3])\b", re.IGNORECASE)


def _emit_bus_decision_effect(
    *,
    organ_id: str,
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
    except Exception:
        return None


def _matches_project(
    conv: dict[str, Any], target_ws: str, project_id: str, *, has_card: bool
) -> bool:
    """A local card can fill missing metadata, but never override a conflict."""
    matched = has_card
    for source in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")):
        if not isinstance(source, dict):
            continue
        for key in ("projectId", "project_id"):
            value = str(source.get(key) or "").strip()
            if value:
                if value != project_id:
                    return False
                matched = True
        paths = [source.get(k) for k in (
            "workspaceRoot", "workspace_root", "workspace", "workspaceUri", "workspace_uri",
            "repoRoot", "repo_root", "cwd",
        )]
        for key in ("workspaces", "workspaceUris", "workspace_uris", "workspaceRoots", "workspace_roots"):
            if isinstance(source.get(key), list):
                paths.extend(source[key])
        for path in paths:
            values = [path.get(k) for k in (
                "root", "path", "uri", "workspaceRoot", "workspace_root", "workspaceUri", "workspace_uri",
            )] if isinstance(path, dict) else [path]
            for value in values:
                if isinstance(value, str) and value.strip():
                    if _normalize_ws_path(value) != target_ws:
                        return False
                    matched = True
    return matched


def _extract_conv_id(conv: dict[str, Any]) -> str:
    return str(
        conv.get("conversationId")
        or conv.get("conversation_id")
        or conv.get("id")
        or ""
    ).strip()


def _extract_conv_fields(conv: dict[str, Any]) -> dict[str, Any]:
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    title = str(
        ann.get("title")
        or state.get("summary")
        or conv.get("title")
        or conv.get("summary")
        or ""
    ).strip()
    raw_tags = ann.get("tags") if isinstance(ann.get("tags"), list) else meta.get("tags")
    tags = [str(t) for t in raw_tags if isinstance(t, str) and t.strip()] if isinstance(raw_tags, list) else []
    pinned = bool(ann.get("pinned")) if "pinned" in ann else bool(conv.get("pinned"))
    archived = bool(ann.get("archived")) if "archived" in ann else bool(conv.get("archived"))
    # A stale IDLE summary must not override a RUNNING signal.
    states = [
        str(source[key]).strip().upper().removeprefix("RUN_STATE_")
        for source in (state, conv, meta)
        for key in ("runState", "run_state")
        if source.get(key)
    ]
    run_state = "RUNNING" if "RUNNING" in states else (states[0] if states else "UNKNOWN")
    return {
        "title": title,
        "tags": tags,
        "pinned": pinned,
        "archived": archived,
        "run_state": run_state,
    }


def _is_bus_conversation(fields: dict[str, Any], card: dict[str, Any] | None) -> bool:
    if card is not None:
        return True
    tags_lower = {t.strip().lower() for t in fields.get("tags") or []}
    if tags_lower & _BUS_TAG_MARKERS:
        return True
    return any(_LEVEL_TAG_RE.match(t) for t in tags_lower)


def _infer_bus_level(fields: dict[str, Any], card: dict[str, Any] | None) -> str:
    if card is not None:
        lvl = _normalize_bus_level(_card_level(card), default="")
        if lvl:
            return lvl
    for tag in fields.get("tags") or []:
        m = _LEVEL_TAG_RE.match(tag.strip())
        if m:
            lvl = _normalize_bus_level(m.group(1), default="")
            if lvl:
                return lvl
    title = str(fields.get("title") or "")
    m = _LEVEL_TITLE_RE.search(title)
    if m:
        lvl = _normalize_bus_level(m.group(1), default="")
        if lvl:
            return lvl
    return ""


def _has_verified_done_json(card: dict[str, Any]) -> bool:
    candidates: list[pathlib.Path] = []
    raw_sentinel = str(card.get("done_sentinel") or "").strip()
    if raw_sentinel:
        candidates.append(pathlib.Path(raw_sentinel))
    raw_out = str(card.get("output_dir") or "").strip()
    if raw_out:
        p = pathlib.Path(raw_out) / "DONE.json"
        if p not in candidates:
            candidates.append(p)
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            status = str(data.get("status") or "").strip().lower()
            if status in _DONE_TERMINAL_STATUSES:
                return True
    return False


def _is_completed_bus_conversation(card: dict[str, Any] | None, fields: dict[str, Any]) -> bool:
    if card is not None:
        if _has_verified_done_json(card):
            return True
        if bool(card.get("retired")) or card.get("active") is False:
            return True
        status = str(card.get("status") or "").strip().lower()
        if status in _CARD_TERMINAL_STATUSES:
            return True
        if _card_title(card).startswith("[SHIFT-ENDED]"):
            return True
    if str(fields.get("title") or "").startswith("[SHIFT-ENDED]"):
        return True
    if any(t.strip().lower() == "shift-ended" for t in (fields.get("tags") or [])):
        return True
    return False


def tidy_bus_sidebar(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    dry_run: bool = False,
    unpin_non_l0: bool = True,
    archive_done: bool = True,
    include_running_unpin: bool = False,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Unpin non-L0 bus chats and archive completed bus chats strictly within this project."""
    org_bus = resolve_org_bus(org_bus_mod)
    effective_repo_path = pathlib.Path(repo_root).resolve() if str(repo_root or "").strip() else pathlib.Path.cwd().resolve()
    effective_repo = str(effective_repo_path)
    target_ws_norm = _normalize_ws_path(effective_repo)
    cfg = config_loader.load_config(effective_repo_path)
    project_id = str(cfg.get("antigravity_project_id") or cfg.get("project_id") or "").strip() or effective_repo_path.name
    auto_pin_levels = _supervisor_lifecycle._resolve_auto_pin_levels(cfg=cfg)
    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=effective_repo)
    cards = _load_cards(org_bus, shifts_dir=shifts_dir, repo_root=effective_repo)
    cards_by_cid: dict[str, dict[str, Any]] = {}
    for card in cards:
        cid = _card_cid(card)
        if cid and cid not in cards_by_cid:
            cards_by_cid[cid] = card

    call_cs = getattr(org_bus, "call_cs", None)
    convs_by_cid: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []

    if callable(call_cs):
        try:
            resp = call_cs("ListConversations", {})
            raw_convs = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
            if isinstance(raw_convs, list):
                for conv in raw_convs:
                    if not isinstance(conv, dict):
                        continue
                    cid = _extract_conv_id(conv)
                    if cid and cid not in convs_by_cid:
                        convs_by_cid[cid] = conv
        except Exception as exc:
            errors.append({"conversation_id": "", "error": f"ListConversations failed: {exc}"})

        for cid in cards_by_cid:
            if cid in convs_by_cid:
                continue
            try:
                resp = call_cs("GetConversation", {"conversationId": cid})
                conv = resp.get("conversation", resp) if isinstance(resp, dict) else {}
                if isinstance(conv, dict) and conv:
                    convs_by_cid[cid] = conv
            except Exception as exc:
                errors.append({"conversation_id": cid, "error": f"GetConversation failed: {exc}"})

    would_unpin: list[dict[str, Any]] = []
    would_archive: list[dict[str, Any]] = []
    unpinned: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    skipped_running: list[str] = []
    skipped_protected: list[str] = []
    skipped_other_project: list[str] = []
    cards_stamped: list[str] = []
    now_iso = _utc_now_iso()

    for cid, conv in convs_by_cid.items():
        card = cards_by_cid.get(cid)
        fields = _extract_conv_fields(conv)

        if not _matches_project(conv, target_ws_norm, project_id, has_card=card is not None):
            skipped_other_project.append(cid)
            continue

        # Never touch non-bus human chats in this workspace.
        if not _is_bus_conversation(fields, card):
            continue

        if fields["archived"]:
            continue

        level = _infer_bus_level(fields, card)
        run_state = fields["run_state"]
        if run_state == "RUNNING" and not (include_running_unpin and unpin_non_l0):
            skipped_running.append(cid)
            if unpin_non_l0 and fields["pinned"] and level in auto_pin_levels:
                skipped_protected.append(cid)
            continue

        # 1. Archive completed bus conversations (NEVER archive RUNNING).
        if archive_done and run_state != "RUNNING" and _is_completed_bus_conversation(card, fields):
            record = {
                "conversation_id": cid,
                "level": level.upper() if level else "",
                "title": fields["title"][:120],
                "run_state": run_state,
                "reason": "completed_bus_conversation",
            }
            if dry_run:
                would_archive.append(record)
                continue

            if not callable(call_cs):
                errors.append({"conversation_id": cid, "error": "call_cs unavailable"})
                continue
            try:
                ann: dict[str, Any] = {"pinned": False, "archived": True}
                if fields["title"]:
                    ann["title"] = fields["title"]
                if fields["tags"]:
                    ann["tags"] = list(fields["tags"])
                call_cs("UpdateConversation", {"conversationId": cid, "annotations": ann})
                archived.append(record)
                if card is not None:
                    stamped = _stamp_card_archived_on_disk(
                        cid,
                        dirs=dirs,
                        org_bus=org_bus,
                        shifts_dir=shifts_dir,
                        repo_root=effective_repo,
                        now_iso=now_iso,
                    )
                    for sp in stamped:
                        if sp not in cards_stamped:
                            cards_stamped.append(sp)
            except Exception as exc:
                errors.append({"conversation_id": cid, "error": str(exc)})
            continue

        # 2. Unpin active pinned bus conversations whose level is NOT in topology.auto_pin_levels.
        if unpin_non_l0 and fields["pinned"]:
            if level and level in auto_pin_levels:
                if cid not in skipped_protected:
                    skipped_protected.append(cid)
                continue

            record = {
                "conversation_id": cid,
                "level": level.upper() if level else "",
                "title": fields["title"][:120],
                "run_state": run_state,
                "reason": "non_auto_pin_level",
            }
            if dry_run:
                would_unpin.append(record)
                continue

            if not callable(call_cs):
                errors.append({"conversation_id": cid, "error": "call_cs unavailable"})
                continue
            try:
                ann = {"pinned": False, "archived": False}
                if fields["title"]:
                    ann["title"] = fields["title"]
                if fields["tags"]:
                    ann["tags"] = list(fields["tags"])
                call_cs("UpdateConversation", {"conversationId": cid, "annotations": ann})
                unpinned.append(record)
            except Exception as exc:
                errors.append({"conversation_id": cid, "error": str(exc)})

    changed = bool(not dry_run and not errors and (unpinned or archived or cards_stamped))
    _emit_bus_decision_effect(
        organ_id="fractalpus.bus.tidy",
        action="tidy_bus_sidebar",
        consumer_id="antigravity_sidebar",
        activation_mechanism="direct_call",
        before=f"convs={len(convs_by_cid)},cards={len(cards_by_cid)},dry_run={bool(dry_run)}",
        after=(
            f"unpinned={len(unpinned)},archived={len(archived)},"
            f"cards_stamped={len(cards_stamped)},errors={len(errors)}"
        ),
        receipt_id=f"tidy_sidebar:{project_id}:{now_iso}",
        effective=changed,
        ops_dir=effective_repo_path / ".ops",
        detail={
            "dry_run": bool(dry_run),
            "unpinned_count": len(unpinned),
            "archived_count": len(archived),
            "would_unpin_count": len(would_unpin),
            "would_archive_count": len(would_archive),
            "cards_stamped_count": len(cards_stamped),
            "error_count": len(errors),
        },
    )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "repo_root": effective_repo,
        "auto_pin_levels": list(auto_pin_levels),
        "unpin_non_l0": bool(unpin_non_l0),
        "archive_done": bool(archive_done),
        "unpinned": unpinned,
        "archived": archived,
        "would_unpin": would_unpin,
        "would_archive": would_archive,
        "skipped_running": skipped_running,
        "skipped_protected": skipped_protected,
        "skipped_other_project": skipped_other_project,
        "skipped": [{"conversation_id": cid, "reason": "foreign_project"} for cid in skipped_other_project],
        "cards_stamped": cards_stamped,
        "errors": errors,
    }


def _cmd_tidy(args: Any) -> int:
    flag_unpin = bool(getattr(args, "unpin_non_l0", False))
    flag_archive = bool(getattr(args, "archive_done", False))
    if not flag_unpin and not flag_archive:
        flag_unpin = True
        flag_archive = True
    raw_repo_root = str(getattr(args, "repo_root", "") or "")
    result = tidy_bus_sidebar(
        repo_root=raw_repo_root,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        unpin_non_l0=flag_unpin,
        include_running_unpin=bool(getattr(args, "include_running_unpin", False)),
        archive_done=flag_archive,
    )
    print(json.dumps(result, indent=2))
    repo_root_resolved = result.get("repo_root") or raw_repo_root
    ops_dir = (pathlib.Path(repo_root_resolved) / ".ops") if repo_root_resolved else None
    changed = bool(
        not result.get("dry_run")
        and not result.get("errors")
        and (result.get("unpinned") or result.get("archived") or result.get("cards_stamped"))
    )
    _emit_bus_decision_effect(
        organ_id="fractalpus.bus.tidy",
        action="cmd_tidy",
        consumer_id="cli:fractalpus_bus_tidy",
        activation_mechanism="cli_subcommand",
        before=f"dry_run={bool(result.get('dry_run'))},unpin_non_l0={flag_unpin},archive_done={flag_archive}",
        after=(
            f"ok={bool(result.get('ok'))},unpinned={len(result.get('unpinned') or [])},"
            f"archived={len(result.get('archived') or [])},errors={len(result.get('errors') or [])}"
        ),
        receipt_id=f"cmd_tidy:{len(result.get('unpinned') or [])}:{len(result.get('archived') or [])}",
        effective=changed,
        ops_dir=ops_dir,
        detail={
            "rc": 0,
            "ok": bool(result.get("ok")),
            "dry_run": bool(result.get("dry_run")),
            "unpinned_count": len(result.get("unpinned") or []),
            "archived_count": len(result.get("archived") or []),
            "error_count": len(result.get("errors") or []),
        },
    )
    return 0


@register_bus_command(
    "tidy",
    help="Unpin non-L0 bus chats and archive completed bus chats in this project.",
)
def register_tidy_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p = subparsers.add_parser(
        "tidy",
        allow_abbrev=False,
        help="Unpin non-L0 bus chats and archive completed bus chats in this project.",
    )
    p.add_argument("--dry-run", action="store_true", help="Report planned tidy actions without mutating conversations")
    p.add_argument(
        "--unpin-non-l0",
        action="store_true",
        help="Unpin active pinned bus conversations whose level is not in topology.auto_pin_levels",
    )
    p.add_argument(
        "--include-running-unpin",
        action="store_true",
        help="Allow eligible RUNNING bus conversations to be unpinned, never archived",
    )
    p.add_argument(
        "--archive-done",
        action="store_true",
        help="Archive verified completed bus conversations in this project (never archives RUNNING)",
    )
    p.add_argument("--repo-root", default="", help="Repository root for workspace-scoped tidy")
    p.add_argument("--shifts-dir", default="", help="Optional explicit shifts directory")
    p.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p.set_defaults(func=_cmd_tidy)
