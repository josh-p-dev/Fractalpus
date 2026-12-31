"""Cellular registration for the `fractalpus bus tidy` sidebar hygiene subcommand."""
from __future__ import annotations

import json
import os
import pathlib
import re
import time
from typing import Any

from fractalpus import config_loader
from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus.reap_orphans import (
    _card_cid,
    _card_level,
    _card_title,
    _load_cards,
    _normalize_ws_path,
    _parse_epoch_value,
    _resolve_shifts_dirs_list,
    _stamp_card_archived_on_disk,
    _utc_now_iso,
)
from fractalpus.supervisor import lifecycle as _supervisor_lifecycle
from fractalpus.supervisor.common import _normalize_bus_level

_DONE_TERMINAL_STATUSES = frozenset({"completed", "done", "success"})
_CARD_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
_FINISHED_TITLE_PREFIXES = ("[shift-ended]", "[done]", "[completed]", "[closed]", "[merged]")
_WORKER_SNIPER_MARKERS = frozenset({"sniper", "worker", "l2", "l3", "level:l2", "level:l3"})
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
_SUBORDINATE_BUS_TAG_MARKERS = frozenset({
    "l2",
    "l3",
    "sniper",
    "shift-ended",
    "level:l2",
    "level:l3",
})
_RETIRED_SHIFT_SUBDIRS = ("retired", "archive", "archived")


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


def _extract_parent_conv_id(conv: dict[str, Any]) -> str:
    for source in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")):
        if not isinstance(source, dict):
            continue
        for key in ("parentConversationId", "parent_conversation_id", "parentCid", "parent_cid"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _iter_card_json_files(directory: pathlib.Path) -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    if not directory.is_dir():
        return files
    seen: set[pathlib.Path] = set()
    for pattern in ("*.json", "*/pcp_card.json"):
        try:
            for path in sorted(directory.glob(pattern)):
                if not path.is_file() or path.name.lower().endswith("manifest.json"):
                    continue
                if path not in seen:
                    seen.add(path)
                    files.append(path)
        except OSError:
            continue
    return files


def _is_retired_card(card: dict[str, Any]) -> bool:
    if bool(card.get("retired")) or bool(card.get("archived")) or card.get("active") is False:
        return True
    status = str(card.get("status") or "").strip().lower()
    if status in _CARD_TERMINAL_STATUSES:
        return True
    if _card_title(card).startswith("[SHIFT-ENDED]"):
        return True
    return _has_verified_done_json(card)


def _load_active_and_retired_cards(
    dirs: list[pathlib.Path], *, repo_root: str = ""
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    _ = repo_root
    active_by_cid: dict[str, dict[str, Any]] = {}
    retired_by_cid: dict[str, dict[str, Any]] = {}
    for sdir in dirs:
        for subdir in _RETIRED_SHIFT_SUBDIRS:
            for path in _iter_card_json_files(sdir / subdir):
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                cid = _card_cid(data)
                if cid and cid not in retired_by_cid:
                    retired_by_cid[cid] = data
        for candidate_dir in (sdir / "active", sdir):
            for path in _iter_card_json_files(candidate_dir):
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                cid = _card_cid(data)
                if not cid:
                    continue
                if _is_retired_card(data):
                    if cid not in retired_by_cid:
                        retired_by_cid[cid] = data
                else:
                    if cid not in active_by_cid:
                        active_by_cid[cid] = data
    return active_by_cid, retired_by_cid


def _load_bus_ledger_cids(dirs: list[pathlib.Path], *, repo_root: str = "") -> set[str]:
    cids: set[str] = set()
    ops_dirs: list[pathlib.Path] = []
    if str(repo_root or "").strip():
        ops_dirs.append(pathlib.Path(repo_root).resolve() / ".ops")
    for sdir in dirs:
        if sdir.parent.name == ".ops" and sdir.parent not in ops_dirs:
            ops_dirs.append(sdir.parent)

    def _collect_entry_cids(entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        for key in ("conversation_id", "cid"):
            val = str(entry.get(key) or "").strip()
            if val:
                cids.add(val)
        prev = entry.get("previous_cids")
        if isinstance(prev, list):
            for val in prev:
                sval = str(val or "").strip()
                if sval:
                    cids.add(sval)

    for ops_dir in ops_dirs:
        dir_path = ops_dir / "bus_directory.json"
        try:
            if dir_path.is_file():
                data = json.loads(dir_path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    entries = data.get("entries")
                    if isinstance(entries, list):
                        for item in entries:
                            _collect_entry_cids(item)
                    elif isinstance(entries, dict):
                        for item in entries.values():
                            _collect_entry_cids(item)
                    roles = data.get("roles")
                    if isinstance(roles, dict):
                        for item in roles.values():
                            if isinstance(item, list):
                                for sub in item:
                                    _collect_entry_cids(sub)
                            else:
                                _collect_entry_cids(item)
        except (OSError, ValueError):
            pass

        ledger_path = ops_dir / "bus_ledger.jsonl"
        try:
            if ledger_path.is_file():
                with ledger_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
                    for line in fh:
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(rec, dict):
                            for key in ("conversation_id", "cid"):
                                val = str(rec.get(key) or "").strip()
                                if val:
                                    cids.add(val)
        except OSError:
            pass
    return cids


def _load_active_role_cids(dirs: list[pathlib.Path], *, repo_root: str = "") -> set[str]:
    """Load conversation IDs currently bound to an active ``@role`` entry in ``bus_directory.json``.

    Fail-safe: returns an empty set if files are missing, unreadable, or corrupt.
    """
    cids: set[str] = set()
    ops_dirs: list[pathlib.Path] = []
    if str(repo_root or "").strip():
        ops_dirs.append(pathlib.Path(repo_root).resolve() / ".ops")
    for sdir in dirs:
        if sdir.parent.name == ".ops" and sdir.parent not in ops_dirs:
            ops_dirs.append(sdir.parent)

    _inactive_statuses = {"archived", "retired", "closed", "done", "ended", "inactive", "dead"}

    def _is_entry_active(entry: dict[str, Any]) -> bool:
        if entry.get("archived") is True or entry.get("active") is False:
            return False
        status = str(entry.get("status") or "").strip().lower()
        return status not in _inactive_statuses

    def _collect_role_binding(item: Any, *, default_role: str = "") -> None:
        if isinstance(item, str):
            val = item.strip()
            if val and default_role:
                cids.add(val)
            return
        if not isinstance(item, dict):
            return
        if not _is_entry_active(item):
            return
        role = str(default_role or item.get("role") or item.get("handle") or item.get("slot") or "").strip()
        if not role:
            return
        for key in ("conversation_id", "cid"):
            val = str(item.get(key) or "").strip()
            if val:
                cids.add(val)

    for ops_dir in ops_dirs:
        dir_path = ops_dir / "bus_directory.json"
        try:
            if not dir_path.is_file():
                continue
            data = json.loads(dir_path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            roles = data.get("roles")
            if isinstance(roles, dict):
                for role_key, item in roles.items():
                    if isinstance(item, list):
                        for sub in item:
                            _collect_role_binding(sub, default_role=str(role_key or "").strip())
                    else:
                        _collect_role_binding(item, default_role=str(role_key or "").strip())
            entries = data.get("entries")
            if isinstance(entries, dict):
                for entry_key, item in entries.items():
                    default_role = str(entry_key or "").strip() if str(entry_key or "").startswith("@") else ""
                    _collect_role_binding(item, default_role=default_role)
            elif isinstance(entries, list):
                for item in entries:
                    _collect_role_binding(item)
        except (OSError, ValueError):
            continue
    return cids


def _has_subordinate_bus_tag(fields: dict[str, Any]) -> bool:
    tags = fields.get("tags") or []
    for raw_tag in tags:
        if not isinstance(raw_tag, str):
            continue
        t = raw_tag.strip().lower()
        if not t:
            continue
        if t in _SUBORDINATE_BUS_TAG_MARKERS:
            return True
        m = _LEVEL_TAG_RE.match(t)
        if m and m.group(1).lower() in ("l2", "l3"):
            return True
    return False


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
    title = str(fields.get("title") or "").strip()
    title_lower = title.lower()
    if title_lower.startswith("[shift-ended]"):
        return True
    tags_lower = {t.strip().lower() for t in (fields.get("tags") or []) if isinstance(t, str)}
    if "shift-ended" in tags_lower:
        return True
    return any(title_lower.startswith(pref) for pref in _FINISHED_TITLE_PREFIXES) and bool(
        card is not None
        or (tags_lower & _WORKER_SNIPER_MARKERS)
        or "sniper" in title_lower
        or "worker" in title_lower
    )


def _resolve_brain_root(brain_dir: str | pathlib.Path | None = None) -> pathlib.Path:
    if brain_dir is not None and str(brain_dir).strip():
        return pathlib.Path(brain_dir).expanduser()
    env_dir = str(
        os.environ.get("FRACTALPUS_BRAIN_DIR")
        or os.environ.get("ANTIGRAVITY_BRAIN_DIR")
        or ""
    ).strip()
    if env_dir:
        return pathlib.Path(env_dir).expanduser()
    return pathlib.Path.home() / ".gemini" / "antigravity" / "brain"


def _inspect_brain_for_untitled_orphan(cid: str, brain_root: pathlib.Path) -> str | None:
    """Return a skip reason if local brain dir has transcript lines or any user files, else None."""
    cid_dir = brain_root / cid
    try:
        if not cid_dir.exists():
            return None
        if not cid_dir.is_dir():
            return "brain_not_dir"
    except OSError:
        return "brain_unreadable"

    # 1. Check transcript.jsonl (both canonical .system_generated/logs/ and root)
    for tpath in (
        cid_dir / ".system_generated" / "logs" / "transcript.jsonl",
        cid_dir / "transcript.jsonl",
    ):
        try:
            if tpath.is_file():
                with tpath.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.strip():
                            return "transcript_non_empty"
        except OSError:
            return "transcript_unreadable"

    # 2. Walk outside .system_generated/ — any single regular file blocks reaping;
    # empty auto-created scratch/ or .user_uploaded/ directories do NOT block reaping.
    try:
        for root, dirs, files in os.walk(cid_dir, followlinks=False):
            rel = pathlib.Path(root).relative_to(cid_dir)
            if rel.parts and rel.parts[0] == ".system_generated":
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not (rel == pathlib.Path(".") and d == ".system_generated")]
            if files:
                return "user_files_present"
    except OSError:
        return "brain_walk_error"

    return None


def _is_delete_unsupported_error(exc: BaseException) -> bool:
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(exc, "code", None)
    if code in (404, 405, 501):
        return True
    msg = str(exc or "").lower()
    return any(tok in msg for tok in ("http 404", "http 405", "http 501", "not_found", "unimplemented"))


def _classify_untitled_orphan(
    conv: dict[str, Any],
    *,
    current_cid: str,
    now_ts: float,
    min_age_seconds: float,
    brain_root: pathlib.Path,
) -> tuple[bool, str]:
    """Fail-closed classifier for empty untitled timeout-zombie conversations."""
    cid = _extract_conv_id(conv)
    if not cid:
        return False, "missing_cid"
    if current_cid and cid == current_cid:
        return False, "self_conversation"

    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}

    title = str(ann.get("title") or conv.get("title") or "").strip()
    summary = str(state.get("summary") or conv.get("summary") or "").strip()
    if title or summary:
        return False, "has_title_or_summary"

    if bool(ann.get("pinned") or conv.get("pinned")):
        return False, "pinned"
    if bool(ann.get("starred") or conv.get("starred")):
        return False, "starred"
    if bool(ann.get("archived") or conv.get("archived")):
        return False, "already_archived"

    raw_run_state = str(state.get("runState") or "").strip()
    if raw_run_state != "RUN_STATE_IDLE":
        return False, f"run_state:{raw_run_state or 'missing'}"

    update_time = state.get("updateTime")
    if update_time is not None and str(update_time).strip() != "":
        return False, "has_update_time"

    create_raw = meta.get("createTime")
    create_ts = _parse_epoch_value(create_raw)
    if create_ts is None:
        return False, "missing_or_unparseable_create_time"
    if (now_ts - create_ts) < max(0.0, float(min_age_seconds)):
        return False, "too_young"

    brain_skip = _inspect_brain_for_untitled_orphan(cid, brain_root)
    if brain_skip is not None:
        return False, brain_skip

    return True, "empty_untitled_orphan"


def reap_empty_untitled_orphans(
    *,
    repo_root: str = "",
    project_id: str = "",
    dry_run: bool = False,
    min_age_seconds: float = 120.0,
    current_conversation_id: str = "",
    brain_dir: str | pathlib.Path | None = None,
    now_ts: float | None = None,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Fail-closed reaper for empty untitled timeout-zombie conversations."""
    org_bus = resolve_org_bus(org_bus_mod)
    effective_repo_path = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    effective_repo = str(effective_repo_path)
    target_ws_norm = _normalize_ws_path(effective_repo)
    eff_project_id = str(project_id or "").strip()
    if not eff_project_id:
        cfg = config_loader.load_config(effective_repo_path)
        eff_project_id = (
            str(cfg.get("antigravity_project_id") or cfg.get("project_id") or "").strip()
            or effective_repo_path.name
        )
    project_id = eff_project_id
    eff_current_cid = str(
        current_conversation_id
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("FRACTALPUS_CONVERSATION_ID")
        or ""
    ).strip()
    eff_now = float(now_ts) if now_ts is not None else time.time()
    brain_root = _resolve_brain_root(brain_dir)

    call_cs = getattr(org_bus, "call_cs", None)
    candidates: list[dict[str, Any]] = []
    reaped: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    if not callable(call_cs):
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "candidates": candidates,
            "reaped": reaped,
            "skipped": skipped,
            "errors": [{"conversation_id": "", "error": "call_cs unavailable"}],
        }

    list_payload: dict[str, Any] = {"includeArchived": False}
    if project_id:
        list_payload["projectId"] = project_id

    raw_convs: list[Any] = []
    try:
        resp = call_cs("ListConversations", list_payload)
        raw_convs = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
    except Exception as exc:  # noqa: BLE001 - fail-open RPC boundary
        errors.append({"conversation_id": "", "error": f"ListConversations failed: {exc}"})
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "candidates": candidates,
            "reaped": reaped,
            "skipped": skipped,
            "errors": errors,
        }

    for conv in raw_convs:
        if not isinstance(conv, dict):
            continue
        cid = _extract_conv_id(conv)
        if not cid:
            continue

        # Respect project boundary if any project/workspace metadata is present on the conv.
        has_scope_meta = any(
            isinstance(src, dict)
            and any(
                src.get(k)
                for k in (
                    "projectId", "project_id",
                    "workspaceRoot", "workspace_root", "workspace", "workspaceUri", "workspace_uri",
                    "repoRoot", "repo_root", "cwd",
                    "workspaces", "workspaceUris", "workspace_uris", "workspaceRoots", "workspace_roots",
                )
            )
            for src in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state"))
        )
        if has_scope_meta and not _matches_project(conv, target_ws_norm, project_id, has_card=False):
            skipped.append({"conversation_id": cid, "reason": "foreign_project"})
            continue

        is_orphan, reason = _classify_untitled_orphan(
            conv,
            current_cid=eff_current_cid,
            now_ts=eff_now,
            min_age_seconds=min_age_seconds,
            brain_root=brain_root,
        )
        if not is_orphan:
            skipped.append({"conversation_id": cid, "reason": reason})
            continue

        meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
        rec = {
            "conversation_id": cid,
            "create_time": str(meta.get("createTime") or ""),
            "reason": reason,
        }
        candidates.append(rec)
        if dry_run:
            continue

        try:
            call_cs("DeleteConversation", {"conversationId": cid})
            reaped.append({**rec, "action": "deleted"})
        except Exception as del_exc:
            if _is_delete_unsupported_error(del_exc):
                try:
                    call_cs(
                        "UpdateConversation",
                        {"conversationId": cid, "annotations": {"pinned": False, "archived": True}},
                    )
                    reaped.append({**rec, "action": "archived_fallback"})
                except Exception as arch_exc:
                    errors.append({"conversation_id": cid, "error": str(arch_exc)})
            else:
                errors.append({"conversation_id": cid, "error": str(del_exc)})

    return {
        "ok": not errors,
        "dry_run": bool(dry_run),
        "project_id": project_id,
        "min_age_seconds": float(min_age_seconds),
        "candidates": candidates,
        "reaped": reaped,
        "skipped": skipped,
        "errors": errors,
    }


def _load_merged_pr_numbers(repo_root: str) -> set[int]:
    """Load merged PR numbers from the local merge train log (zero network calls)."""
    merged: set[int] = set()
    if not str(repo_root or "").strip():
        return merged
    log_path = pathlib.Path(repo_root) / ".ops" / "autopilot" / "merge_train_v2.jsonl"
    if not log_path.is_file():
        return merged
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            raw_prs = rec.get("merged_prs")
            if not isinstance(raw_prs, list):
                continue
            for item in raw_prs:
                if isinstance(item, int) and not isinstance(item, bool):
                    merged.add(item)
                elif isinstance(item, str) and item.strip().lstrip("#").isdecimal():
                    merged.add(int(item.strip().lstrip("#")))
                elif isinstance(item, dict):
                    num = item.get("number") or item.get("pr") or item.get("pr_number")
                    if isinstance(num, int) and not isinstance(num, bool):
                        merged.add(num)
    except OSError:
        pass
    return merged


def _extract_linked_pr_number(conv: dict[str, Any], fields: dict[str, Any], card: dict[str, Any] | None) -> int | None:
    """Extract a linked PR number from card, conversation annotations/metadata, or title."""
    sources: list[dict[str, Any]] = []
    if isinstance(card, dict):
        sources.append(card)
    for src in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")):
        if isinstance(src, dict):
            sources.append(src)
    for src in sources:
        for key in ("pr_number", "pr", "linked_pr"):
            val = src.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
            if isinstance(val, str):
                cleaned = val.strip().lstrip("#")
                if cleaned.isdecimal() and int(cleaned) > 0:
                    return int(cleaned)
    title = str(fields.get("title") or "")
    m = re.search(r"\bPR\s*#?(\d+)\b", title, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def _classify_retired_bus_orphan(
    conv: dict[str, Any],
    fields: dict[str, Any],
    *,
    cid: str,
    current_cid: str,
    target_ws_norm: str,
    project_id: str,
    protected_levels: frozenset[str] | set[str] | tuple[str, ...] | list[str],
    active_cards_by_cid: dict[str, dict[str, Any]],
    retired_cards_by_cid: dict[str, dict[str, Any]],
    archived_conv_cids: set[str],
    ledger_cids: set[str],
    merged_prs: set[int] | None = None,
) -> tuple[bool, str]:
    """Fail-closed classifier for retired/orphaned subordinate bus conversations."""
    if not cid:
        return False, "missing_cid"
    if current_cid and cid == current_cid:
        return False, "self_conversation"

    active_card = active_cards_by_cid.get(cid)
    retired_card = retired_cards_by_cid.get(cid)
    has_card = (active_card is not None) or (retired_card is not None)

    if not _matches_project(conv, target_ws_norm, project_id, has_card=has_card):
        return False, "foreign_project"
    if fields.get("archived"):
        return False, "already_archived"
    if fields.get("pinned"):
        return False, "pinned"
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    if bool(ann.get("starred") or conv.get("starred")):
        return False, "starred"
    run_state = str(fields.get("run_state") or "UNKNOWN").strip().upper()
    if run_state != "IDLE":
        return False, f"run_state:{run_state or 'UNKNOWN'}"

    card = retired_card or active_card
    parent_cid = ""
    if card is not None:
        for key in ("parent_conversation_id", "parent_cid", "parent"):
            val = str(card.get(key) or "").strip()
            if val:
                parent_cid = val
                break
    if not parent_cid:
        parent_cid = _extract_parent_conv_id(conv)

    parent_retired_card = retired_cards_by_cid.get(parent_cid) if parent_cid else None
    parent_level = (
        _normalize_bus_level(_card_level(parent_retired_card), default="")
        if parent_retired_card
        else ""
    )
    # Only L0 -> L0 shift rotations preserve descendants under the retired parent.
    # Never trace past a retired/archived L1 or L2 parent to keep IDLE children alive.
    parent_rotated = bool(
        parent_retired_card
        and parent_level == "l0"
        and (parent_retired_card.get("successor_cid") or parent_retired_card.get("successor_conversation_id"))
    )
    parent_is_archived_or_retired = (
        bool(parent_cid)
        and not parent_rotated
        and (parent_cid in retired_cards_by_cid or parent_cid in archived_conv_cids)
    )

    level = _infer_bus_level(fields, card)
    protected = {str(x).strip().lower() for x in (protected_levels or ()) if str(x).strip()}
    is_protected_level = bool(level and level.lower() in protected)

    # Smart tidy check: linked PR already merged
    pr_merged_flag = bool(card and (card.get("pr_merged") is True or str(card.get("pr_state") or "").strip().upper() == "MERGED"))
    linked_pr = _extract_linked_pr_number(conv, fields, card)
    if not is_protected_level and (pr_merged_flag or (linked_pr is not None and merged_prs and linked_pr in merged_prs)):
        return True, "linked_pr_merged"

    if active_card is not None and retired_card is None:
        if parent_is_archived_or_retired and not is_protected_level:
            return True, "orphaned_bus_child_parent_retired"
        return False, "active_shift"

    if retired_card is not None:
        return True, "retired_shift_card"
    if parent_is_archived_or_retired and _is_bus_conversation(fields, None) and not is_protected_level:
        return True, "orphaned_bus_child_parent_retired"
    if cid in ledger_cids and not is_protected_level:
        return True, "bus_ledger_orphan"
    if _has_subordinate_bus_tag(fields) and not is_protected_level:
        return True, "bus_tagged_orphan_no_active_card"
    if active_card is None and retired_card is None and _is_bus_conversation(fields, None) and not is_protected_level:
        return True, "shift_card_vanished"

    return False, "not_bus_provenance"


def reap_retired_bus_orphans(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    project_id: str = "",
    dry_run: bool = False,
    current_conversation_id: str = "",
    exclude_cids: set[str] | list[str] | None = None,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Fail-closed sweeper that archives retired or orphaned subordinate bus chats."""
    org_bus = resolve_org_bus(org_bus_mod)
    effective_repo_path = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    effective_repo = str(effective_repo_path)
    target_ws_norm = _normalize_ws_path(effective_repo)
    cfg = config_loader.load_config(effective_repo_path)
    eff_project_id = str(project_id or "").strip()
    if not eff_project_id:
        eff_project_id = (
            str(cfg.get("antigravity_project_id") or cfg.get("project_id") or "").strip()
            or effective_repo_path.name
        )
    project_id = eff_project_id
    auto_pin_levels = _supervisor_lifecycle._resolve_auto_pin_levels(cfg=cfg)
    eff_current_cid = str(
        current_conversation_id
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("FRACTALPUS_CONVERSATION_ID")
        or ""
    ).strip()
    excluded = {str(x).strip() for x in (exclude_cids or ()) if str(x).strip()}

    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=effective_repo)
    active_cards_by_cid, retired_cards_by_cid = _load_active_and_retired_cards(dirs, repo_root=effective_repo)
    ledger_cids = _load_bus_ledger_cids(dirs, repo_root=effective_repo)
    merged_prs = _load_merged_pr_numbers(effective_repo)

    call_cs = getattr(org_bus, "call_cs", None)
    candidates: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    cards_stamped: list[str] = []
    errors: list[dict[str, str]] = []

    if not callable(call_cs):
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "project_id": project_id,
            "candidates": candidates,
            "archived": archived,
            "skipped": skipped,
            "cards_stamped": cards_stamped,
            "errors": [{"conversation_id": "", "error": "call_cs unavailable"}],
        }

    list_payload: dict[str, Any] = {"includeArchived": True}
    if project_id:
        list_payload["projectId"] = project_id

    try:
        resp = call_cs("ListConversations", list_payload)
        raw_convs = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
    except Exception as exc:  # noqa: BLE001 - fail-open RPC boundary
        errors.append({"conversation_id": "", "error": f"ListConversations failed: {exc}"})
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "project_id": project_id,
            "candidates": candidates,
            "archived": archived,
            "skipped": skipped,
            "cards_stamped": cards_stamped,
            "errors": errors,
        }

    convs_with_fields: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    archived_conv_cids: set[str] = set()
    for conv in raw_convs:
        if not isinstance(conv, dict):
            continue
        cid = _extract_conv_id(conv)
        if not cid:
            continue
        fields = _extract_conv_fields(conv)
        if fields["archived"]:
            archived_conv_cids.add(cid)
            continue
        convs_with_fields.append((cid, conv, fields))

    now_iso = _utc_now_iso()
    for cid, conv, fields in convs_with_fields:
        if cid in excluded:
            continue
        approved, reason = _classify_retired_bus_orphan(
            conv,
            fields,
            cid=cid,
            current_cid=eff_current_cid,
            target_ws_norm=target_ws_norm,
            project_id=project_id,
            protected_levels=auto_pin_levels,
            active_cards_by_cid=active_cards_by_cid,
            retired_cards_by_cid=retired_cards_by_cid,
            archived_conv_cids=archived_conv_cids,
            ledger_cids=ledger_cids,
            merged_prs=merged_prs,
        )
        if not approved:
            skipped.append({"conversation_id": cid, "reason": reason})
            continue

        card = retired_cards_by_cid.get(cid) or active_cards_by_cid.get(cid)
        level = _infer_bus_level(fields, card)
        rec = {
            "conversation_id": cid,
            "level": level.upper() if level else "",
            "title": fields["title"][:120],
            "run_state": fields["run_state"],
            "reason": reason,
        }
        candidates.append(rec)
        if dry_run:
            continue

        try:
            ann: dict[str, Any] = {"pinned": False, "archived": True}
            if fields["title"]:
                ann["title"] = fields["title"]
            if fields["tags"]:
                ann["tags"] = list(fields["tags"])
            call_cs("UpdateConversation", {"conversationId": cid, "annotations": ann})
            archived.append(rec)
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
        except Exception as exc:  # noqa: BLE001 - per-conversation isolation
            errors.append({"conversation_id": cid, "error": str(exc)})

    return {
        "ok": not errors,
        "dry_run": bool(dry_run),
        "project_id": project_id,
        "candidates": candidates,
        "archived": archived,
        "skipped": skipped,
        "cards_stamped": cards_stamped,
        "errors": errors,
    }


def tidy_bus_sidebar(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    dry_run: bool = False,
    unpin_non_l0: bool = True,
    archive_done: bool = True,
    include_running_unpin: bool = False,
    reap_untitled: bool = True,
    min_untitled_age_seconds: float = 120.0,
    reap_retired_orphans: bool = True,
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
    active_role_cids = _load_active_role_cids(dirs, repo_root=effective_repo) if archive_done else set()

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

        # 1. Archive completed bus conversations (NEVER archive RUNNING or active @role bindings).
        if archive_done and run_state != "RUNNING" and _is_completed_bus_conversation(card, fields):
            if cid in active_role_cids:
                if cid not in skipped_protected:
                    skipped_protected.append(cid)
                continue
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

    retired_orphans_archived: list[dict[str, Any]] = []
    retired_orphans_candidates: list[dict[str, Any]] = []
    retired_orphans_skipped: list[dict[str, str]] = []
    if reap_retired_orphans and archive_done:
        handled_cids = {r["conversation_id"] for r in archived} | {r["conversation_id"] for r in would_archive}
        retired_res = reap_retired_bus_orphans(
            repo_root=effective_repo,
            shifts_dir=shifts_dir,
            project_id=project_id,
            dry_run=dry_run,
            exclude_cids=handled_cids,
            org_bus_mod=org_bus,
        )
        retired_orphans_archived = list(retired_res.get("archived") or [])
        retired_orphans_candidates = list(retired_res.get("candidates") or [])
        retired_orphans_skipped = list(retired_res.get("skipped") or [])
        if dry_run:
            would_archive.extend(retired_orphans_candidates)
        else:
            archived.extend(retired_orphans_archived)
        for sp in retired_res.get("cards_stamped") or []:
            if sp not in cards_stamped:
                cards_stamped.append(sp)
        for rerr in retired_res.get("errors") or []:
            if isinstance(rerr, dict):
                errors.append(rerr)

    untitled_reaped: list[dict[str, Any]] = []
    untitled_candidates: list[dict[str, Any]] = []
    untitled_skipped: list[dict[str, str]] = []
    if reap_untitled:
        untitled_res = reap_empty_untitled_orphans(
            repo_root=effective_repo,
            dry_run=dry_run,
            min_age_seconds=min_untitled_age_seconds,
            org_bus_mod=org_bus,
        )
        untitled_reaped = list(untitled_res.get("reaped") or [])
        untitled_candidates = list(untitled_res.get("candidates") or [])
        untitled_skipped = list(untitled_res.get("skipped") or [])
        for uerr in untitled_res.get("errors") or []:
            if isinstance(uerr, dict):
                errors.append(uerr)

    changed = bool(
        not dry_run
        and not errors
        and (unpinned or archived or cards_stamped or untitled_reaped or retired_orphans_archived)
    )
    _emit_bus_decision_effect(
        organ_id="fractalpus.bus.tidy",
        action="tidy_bus_sidebar",
        consumer_id="antigravity_sidebar",
        activation_mechanism="direct_call",
        before=f"convs={len(convs_by_cid)},cards={len(cards_by_cid)},dry_run={bool(dry_run)}",
        after=(
            f"unpinned={len(unpinned)},archived={len(archived)},"
            f"retired_orphans_archived={len(retired_orphans_archived)},"
            f"untitled_reaped={len(untitled_reaped)},"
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
            "retired_orphans_archived_count": len(retired_orphans_archived),
            "retired_orphans_candidates_count": len(retired_orphans_candidates),
            "untitled_orphans_reaped_count": len(untitled_reaped),
            "untitled_orphans_candidates_count": len(untitled_candidates),
            "cards_stamped_count": len(cards_stamped),
            "error_count": len(errors),
        },
    )

    return {
        "ok": not errors,
        "dry_run": bool(dry_run),
        "repo_root": effective_repo,
        "auto_pin_levels": list(auto_pin_levels),
        "unpin_non_l0": bool(unpin_non_l0),
        "archive_done": bool(archive_done),
        "reap_untitled": bool(reap_untitled),
        "reap_retired_orphans": bool(reap_retired_orphans),
        "unpinned": unpinned,
        "archived": archived,
        "would_unpin": would_unpin,
        "would_archive": would_archive,
        "retired_orphans_archived": retired_orphans_archived,
        "retired_orphans_candidates": retired_orphans_candidates,
        "retired_orphans_skipped": retired_orphans_skipped,
        "untitled_orphans_reaped": untitled_reaped,
        "untitled_orphans_candidates": untitled_candidates,
        "untitled_orphans_skipped": untitled_skipped,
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
        reap_untitled=not bool(getattr(args, "no_reap_untitled", False)),
        reap_retired_orphans=not bool(getattr(args, "no_reap_retired_orphans", False)),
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
            "rc": 0 if result.get("ok") else 1,
            "ok": bool(result.get("ok")),
            "dry_run": bool(result.get("dry_run")),
            "unpinned_count": len(result.get("unpinned") or []),
            "archived_count": len(result.get("archived") or []),
            "error_count": len(result.get("errors") or []),
        },
    )
    return 0 if result.get("ok") else 1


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
    p.add_argument(
        "--no-reap-untitled",
        action="store_true",
        help="Skip reaping empty untitled timeout-zombie conversations",
    )
    p.add_argument(
        "--no-reap-retired-orphans",
        action="store_true",
        help="Skip archiving retired or orphaned subordinate bus conversations",
    )
    p.add_argument("--repo-root", default="", help="Repository root for workspace-scoped tidy")
    p.add_argument("--shifts-dir", default="", help="Optional explicit shifts directory")
    p.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p.set_defaults(func=_cmd_tidy)


def _load_protected_role_cids(shifts_dir: pathlib.Path, *, repo_root: str = "") -> set[str]:
    """Load CIDs bound to active ``@role`` entries from ``bus_directory.json`` and ``directory.json``."""
    cids = _load_active_role_cids([shifts_dir], repo_root=repo_root)
    ops_dirs: list[pathlib.Path] = []
    if str(repo_root or "").strip():
        ops_dirs.append(pathlib.Path(repo_root).resolve() / ".ops")
    if shifts_dir.parent not in ops_dirs:
        ops_dirs.append(shifts_dir.parent)

    inactive_statuses = {"archived", "retired", "closed", "done", "ended", "inactive", "dead"}

    def _is_active(entry: dict[str, Any]) -> bool:
        if entry.get("archived") is True or entry.get("active") is False:
            return False
        return str(entry.get("status") or "").strip().lower() not in inactive_statuses

    def _collect(item: Any, *, default_role: str = "") -> None:
        if isinstance(item, str):
            val = item.strip()
            if val and default_role:
                cids.add(val)
            return
        if not isinstance(item, dict) or not _is_active(item):
            return
        role = str(default_role or item.get("role") or item.get("handle") or item.get("slot") or "").strip()
        if not role:
            return
        for key in ("conversation_id", "cid"):
            val = str(item.get(key) or "").strip()
            if val:
                cids.add(val)

    for ops_dir in ops_dirs:
        for fname in ("directory.json", "bus_directory.json"):
            dpath = ops_dir / fname
            if not dpath.is_file():
                continue
            try:
                data = json.loads(dpath.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            roles = data.get("roles")
            if isinstance(roles, dict):
                for rk, item in roles.items():
                    if isinstance(item, list):
                        for sub in item:
                            _collect(sub, default_role=str(rk or "").strip())
                    else:
                        _collect(item, default_role=str(rk or "").strip())
            entries = data.get("entries")
            if isinstance(entries, dict):
                for ek, item in entries.items():
                    default_role = str(ek or "").strip() if str(ek or "").startswith("@") else ""
                    _collect(item, default_role=default_role)
            elif isinstance(entries, list):
                for item in entries:
                    _collect(item)
    return cids


def _move_to_archive_unique(src: pathlib.Path, archive_dir: pathlib.Path, *, dry_run: bool) -> pathlib.Path:
    dest = archive_dir / src.name
    if dest.exists():
        stem = src.stem
        suffix = src.suffix
        idx = 1
        while True:
            cand = archive_dir / f"{stem}_{idx}{suffix}"
            if not cand.exists():
                dest = cand
                break
            idx += 1
    if not dry_run:
        archive_dir.mkdir(parents=True, exist_ok=True)
        src.replace(dest)
    return dest


def _is_hygiene_skip_filename(name: str) -> bool:
    lower = name.lower()
    return (
        lower in {"manifest.json", "index.json", "bus_directory.json", "directory.json"}
        or lower.endswith(("_manifest.json", ".staleness.json"))
    )


def _find_staleness_sidecars(directory: pathlib.Path, stem: str, cid: str = "") -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    prefixes = [stem]
    if cid and cid != stem:
        prefixes.append(cid)
    for pref in prefixes:
        for ext in (".staleness", ".staleness.json"):
            cand = directory / f"{pref}{ext}"
            if cand.is_file() and cand not in seen:
                seen.add(cand)
                found.append(cand)
    return found


def run_shift_hygiene(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    dry_run: bool = False,
    live_cids: set[str] | list[str] | tuple[str, ...] | None = None,
    preserve_cids: set[str] | list[str] | tuple[str, ...] | None = None,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Prune stale/orphaned files from ``shifts/active/`` and compact retired/unknown ``shifts/*.json`` into ``shifts/archive/``.

    Strictly preserves every live conversation and every CID bound in the live ``@role`` bus directory.
    """
    effective_repo_path = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    resolved_shifts_dir = (
        pathlib.Path(shifts_dir).resolve()
        if str(shifts_dir or "").strip()
        else (effective_repo_path / ".ops" / "shifts")
    )
    active_dir = resolved_shifts_dir / "active"
    archive_dir = resolved_shifts_dir / "archive"

    live_cids_known = live_cids is not None
    resolved_live_cids: set[str] = (
        {str(c).strip() for c in live_cids if str(c).strip()}
        if live_cids is not None
        else set()
    )
    if not live_cids_known:
        try:
            ob = resolve_org_bus(org_bus_mod)
            call_cs = getattr(ob, "call_cs", None)
            if callable(call_cs):
                resp = call_cs("ListConversations", {"includeArchived": False})
                raw_convs = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
                for conv in raw_convs:
                    if not isinstance(conv, dict):
                        continue
                    cid = _extract_conv_id(conv)
                    fields = _extract_conv_fields(conv)
                    if cid and not fields.get("archived"):
                        resolved_live_cids.add(cid)
                live_cids_known = True
        except Exception:  # noqa: BLE001
            live_cids_known = False

    active_role_cids = _load_protected_role_cids(resolved_shifts_dir, repo_root=str(effective_repo_path))
    extra_preserve = {str(c).strip() for c in (preserve_cids or []) if str(c).strip()}
    protected_cids = resolved_live_cids | active_role_cids | extra_preserve

    pruned_active: list[dict[str, Any]] = []
    archived_root: list[dict[str, Any]] = []
    pruned_sidecars: list[dict[str, Any]] = []
    preserved: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    moved_sidecars: set[pathlib.Path] = set()
    remaining_active_stems: set[str] = set()

    # Step (c): prune stale inactive/orphaned zombie files from shifts/active/
    if active_dir.is_dir():
        for path in sorted(active_dir.glob("*.json")):
            if not path.is_file() or _is_hygiene_skip_filename(path.name):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                # Fail closed: preserve sidecars for unreadable/malformed active cards.
                remaining_active_stems.add(path.stem)
                errors.append({"file": str(path), "error": str(exc)})
                continue
            if not isinstance(data, dict):
                remaining_active_stems.add(path.stem)
                continue
            cid = _card_cid(data) or path.stem
            if cid in protected_cids:
                remaining_active_stems.add(path.stem)
                reason = "live_role_binding" if cid in active_role_cids else "live_conversation"
                preserved.append({"file": str(path), "cid": cid, "reason": reason})
                continue

            prune_reason = ""
            if _is_retired_card(data):
                prune_reason = "inactive_or_retired_in_active"
            elif live_cids_known and cid not in resolved_live_cids:
                prune_reason = "orphaned_not_live"
            elif not _card_cid(data):
                prune_reason = "missing_cid"

            if not prune_reason:
                remaining_active_stems.add(path.stem)
                preserved.append({"file": str(path), "cid": cid, "reason": "active_card"})
                continue

            try:
                dest = _move_to_archive_unique(path, archive_dir, dry_run=dry_run)
                sidecar_dests: list[str] = []
                for sc in _find_staleness_sidecars(active_dir, path.stem, cid=cid):
                    sc_dest = _move_to_archive_unique(sc, archive_dir, dry_run=dry_run)
                    moved_sidecars.add(sc)
                    sidecar_dests.append(str(sc_dest))
                    pruned_sidecars.append(
                        {
                            "file": str(sc),
                            "dest": str(sc_dest),
                            "moved": not dry_run,
                            "reason": f"sidecar_for:{prune_reason}",
                        }
                    )
                pruned_active.append(
                    {
                        "file": str(path),
                        "cid": cid,
                        "reason": prune_reason,
                        "dest": str(dest),
                        "moved": not dry_run,
                        "sidecars": sidecar_dests,
                    }
                )
            except OSError as exc:
                errors.append({"file": str(path), "error": str(exc)})

        # Prune orphaned *.staleness / *.staleness.json sidecars in shifts/active/
        for pattern in ("*.staleness", "*.staleness.json"):
            for sc in sorted(active_dir.glob(pattern)):
                if not sc.is_file() or sc in moved_sidecars:
                    continue
                base_stem = sc.name
                if base_stem.endswith(".staleness.json"):
                    base_stem = base_stem[: -len(".staleness.json")]
                elif base_stem.endswith(".staleness"):
                    base_stem = base_stem[: -len(".staleness")]
                if base_stem in remaining_active_stems or base_stem in protected_cids:
                    continue
                try:
                    sc_dest = _move_to_archive_unique(sc, archive_dir, dry_run=dry_run)
                    moved_sidecars.add(sc)
                    pruned_sidecars.append(
                        {
                            "file": str(sc),
                            "dest": str(sc_dest),
                            "moved": not dry_run,
                            "reason": "orphaned_staleness_sidecar",
                        }
                    )
                except OSError as exc:
                    errors.append({"file": str(sc), "error": str(exc)})

    # Step (d): compact/archive old retired and level=unknown historical records from root shifts/*.json
    if resolved_shifts_dir.is_dir():
        for path in sorted(resolved_shifts_dir.glob("*.json")):
            if not path.is_file() or _is_hygiene_skip_filename(path.name):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                # Fail closed: preserve sidecars for unreadable/malformed active cards.
                remaining_active_stems.add(path.stem)
                errors.append({"file": str(path), "error": str(exc)})
                continue
            if not isinstance(data, dict):
                remaining_active_stems.add(path.stem)
                continue
            cid = _card_cid(data) or path.stem
            if cid in protected_cids:
                reason = "live_role_binding" if cid in active_role_cids else "live_conversation"
                preserved.append({"file": str(path), "cid": cid, "reason": reason})
                continue

            raw_level = str(data.get("level") or data.get("role_level") or "").strip().lower()
            archive_reason = ""
            if _is_retired_card(data):
                archive_reason = "retired_historical_record"
            elif raw_level in {"", "unknown"} and live_cids_known and cid not in resolved_live_cids:
                archive_reason = "level_unknown_historical_record"
            elif live_cids_known and cid not in resolved_live_cids:
                archive_reason = "orphaned_root_record"

            if not archive_reason:
                preserved.append({"file": str(path), "cid": cid, "reason": "active_root_record"})
                continue

            try:
                dest = _move_to_archive_unique(path, archive_dir, dry_run=dry_run)
                sidecar_dests = []
                for sc in _find_staleness_sidecars(resolved_shifts_dir, path.stem, cid=cid):
                    sc_dest = _move_to_archive_unique(sc, archive_dir, dry_run=dry_run)
                    sidecar_dests.append(str(sc_dest))
                    pruned_sidecars.append(
                        {
                            "file": str(sc),
                            "dest": str(sc_dest),
                            "moved": not dry_run,
                            "reason": f"sidecar_for:{archive_reason}",
                        }
                    )
                archived_root.append(
                    {
                        "file": str(path),
                        "cid": cid,
                        "reason": archive_reason,
                        "dest": str(dest),
                        "moved": not dry_run,
                        "sidecars": sidecar_dests,
                    }
                )
            except OSError as exc:
                errors.append({"file": str(path), "error": str(exc)})

    return {
        "ok": not errors,
        "action": "shift_hygiene",
        "dry_run": bool(dry_run),
        "shifts_dir": str(resolved_shifts_dir),
        "archive_dir": str(archive_dir),
        "protected_role_cids": sorted(active_role_cids),
        "live_cids_count": len(resolved_live_cids),
        "pruned_active": pruned_active,
        "archived_root": archived_root,
        "pruned_sidecars": pruned_sidecars,
        "preserved": preserved,
        "pruned_active_count": len(pruned_active),
        "archived_root_count": len(archived_root),
        "pruned_sidecars_count": len(pruned_sidecars),
        "preserved_count": len(preserved),
        "errors": errors,
    }
