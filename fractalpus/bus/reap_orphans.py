"""Cellular registration for the reap-orphans subcommand."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
from typing import Any, NamedTuple
from urllib.parse import unquote, urlparse

from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
_PROTECTED_LEVELS = frozenset({"L0", "L1"})
# Indeterminate RPC state ("UNKNOWN") is NEVER proof of death — fail-safe!
_NON_RUNNING_CONFIRMED_STATES = frozenset({"IDLE", "ERROR", "ARCHIVED"})
_DEFAULT_SHIFT_ROTATION_GRACE_SECONDS = 900.0
_DEFAULT_STALE_ZOMBIE_MINUTES = 120.0
_DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES = 60.0
_PROTECTED_COS_ROLES = frozenset({"chief_of_staff", "cos"})
_WORKSPACE_ORPHAN_TITLE_MARKERS = (
    "## Level Contract",
    "[Sniper]",
    "[SHIFT-ENDED]",
)
_TIMESTAMP_FIELDS = (
    "retired_utc",
    "archived_utc",
    "completed_utc",
    "updated_utc",
    "launch_utc",
    "created_utc",
    "timestamp",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _done_sentinel_exists(card: dict[str, Any]) -> bool:
    """Return True only when card['done_sentinel'] points to an existing file on disk."""
    raw = str(card.get("done_sentinel") or "").strip()
    if not raw:
        return False
    try:
        return pathlib.Path(raw).is_file()
    except OSError:
        return False


def _atomic_write_json_file(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _normalize_ws_path(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        text = unquote(parsed.path or "")
        if len(text) >= 3 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    try:
        norm = str(pathlib.Path(text).resolve())
    except Exception:
        norm = text
    norm = norm.replace("\\", "/").rstrip("/")
    if os.name == "nt":
        norm = norm.lower()
    return norm


def _conv_matches_workspace(conv: dict[str, Any], target_ws_norm: str, target_project_name: str) -> bool:
    """Return True iff conversation metadata explicitly belongs to target_ws_norm."""
    if not target_ws_norm:
        return False
    candidates: list[str] = []
    for key in ("workspaceRoot", "workspace_root", "workspace", "workspaceUri", "workspace_uri", "cwd", "repoRoot", "repo_root"):
        val = conv.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val)
    for list_key in ("workspaces", "workspaceUris", "workspace_uris", "workspaceRoots"):
        vals = conv.get(list_key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item)
                elif isinstance(item, dict):
                    for sub_k in ("uri", "path", "root", "workspaceRoot", "workspaceUri"):
                        sv = item.get(sub_k)
                        if isinstance(sv, str) and sv.strip():
                            candidates.append(sv)
    for container_key in ("metadata", "annotations", "state"):
        sub = conv.get(container_key)
        if not isinstance(sub, dict):
            continue
        for key in ("workspaceRoot", "workspace_root", "workspace", "workspaceUri", "workspace_uri", "cwd", "repo_root"):
            val = sub.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val)
        for list_key in ("workspaces", "workspaceUris"):
            vals = sub.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item)

    if candidates:
        for cand in candidates:
            norm_cand = _normalize_ws_path(cand)
            if norm_cand and norm_cand == target_ws_norm:
                return True
        return False

    # Fallback ONLY when no workspace path is present and projectId matches workspace folder name.
    if target_project_name:
        for container in (conv, conv.get("metadata"), conv.get("annotations")):
            if not isinstance(container, dict):
                continue
            pid = str(container.get("projectId") or container.get("project_id") or "").strip()
            if pid and pid.lower() == target_project_name.lower():
                return True
    return False


class _LiveState(NamedTuple):
    run_state: str = "UNKNOWN"
    pinned: bool = False
    activity: float = 0.0


def _conversation_state(conv: dict[str, Any]) -> _LiveState:
    annotations = conv.get("annotations") or {}
    state = conv.get("state") or {}
    if not isinstance(annotations, dict) or not isinstance(state, dict):
        return _LiveState()
    sources = (state, conv, conv.get("metadata") or {})
    states = [
        str(src[key]).strip().upper().removeprefix("RUN_STATE_")
        for src in sources if isinstance(src, dict)
        for key in ("runState", "run_state") if src.get(key)
    ]
    run_state = "RUNNING" if "RUNNING" in states else (states[0] if states else "UNKNOWN")
    if run_state != "RUNNING" and (annotations.get("archived") or conv.get("archived")):
        run_state = "ARCHIVED"
    activity = max(
        _parse_iso_ts(src.get(field)) or 0.0
        for src in sources if isinstance(src, dict)
        for field in ("lastActivityTime", "lastModifiedTime", "updateTime", "updatedAt", "updated_utc")
    )
    return _LiveState(run_state, bool(annotations.get("pinned") or conv.get("pinned")), activity)


def _fetch_live_states(org_bus: Any, cids: list[str]) -> dict[str, _LiveState]:
    """Read pins and run state from the same RPC. State-only buses are a legacy fallback."""
    unique_cids = list(dict.fromkeys(c for c in cids if c))
    if not unique_cids:
        return {}

    get_state = getattr(org_bus, "get_conv_state", None)
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(get_state) and not callable(call_cs):
        return {}

    def _query_one(cid: str) -> _LiveState:
        try:
            if callable(call_cs):
                timeout = getattr(org_bus, "_status_cs_timeout_s", None)
                kwargs = {"timeout": timeout()} if callable(timeout) else {}
                d = call_cs("GetConversation", {"conversationId": cid}, **kwargs)
                return _conversation_state(d.get("conversation", d))
            return _conversation_state({"runState": get_state(cid)})
        except Exception:
            return _LiveState()

    states: dict[str, _LiveState] = {}
    parallel_fetch = getattr(org_bus, "parallel_fetch_status", None)
    if callable(parallel_fetch) and len(unique_cids) > 1:
        try:
            results = parallel_fetch(unique_cids, _query_one)
            for r in results:
                cid_item = getattr(r, "item", None)
                if not cid_item:
                    continue
                if getattr(r, "ok", False) and isinstance(getattr(r, "value", None), _LiveState):
                    states[str(cid_item)] = r.value
                else:
                    states[str(cid_item)] = _LiveState()
            if states:
                return states
        except Exception:
            pass

    for cid in unique_cids:
        states[cid] = _query_one(cid)
    return states


def _stamp_card_archived_on_disk(
    cid: str,
    *,
    dirs: list[pathlib.Path],
    org_bus: Any,
    shifts_dir: str = "",
    repo_root: str = "",
    now_iso: str = "",
) -> list[str]:
    """Stamp retired=True, archived=True, status='retired', archived_utc onto matching shift card(s)."""
    ts = now_iso or _utc_now_iso()
    stamped: list[str] = []
    seen_paths: set[str] = set()

    # First try org_bus._stamp_retired_shift_cards if available.
    ob_stamper = getattr(org_bus, "_stamp_retired_shift_cards", None)
    if callable(ob_stamper):
        try:
            updated = ob_stamper(
                cid,
                archived=True,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                now_utc=ts,
            )
            if isinstance(updated, list):
                for p_str in updated:
                    p = pathlib.Path(p_str)
                    key = str(p.resolve()) if p.exists() else str(p)
                    if key not in seen_paths:
                        seen_paths.add(key)
                        stamped.append(str(p))
        except Exception:
            pass

    # Also ensure matching card files in shifts dirs have archived_utc & retired/archived stamped.
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            card_paths = sorted(d.glob("*.json")) + sorted(d.glob("*/pcp_card.json"))
        except OSError:
            continue
        for p in card_paths:
            if not p.is_file() or _is_manifest_filename(p.name):
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if _card_cid(data) != cid:
                continue
            needs_write = (
                not bool(data.get("retired"))
                or not bool(data.get("archived"))
                or data.get("active") is not False
                or str(data.get("status") or "").strip().lower() != "retired"
                or not str(data.get("archived_utc") or "").strip()
            )
            if needs_write:
                data["retired"] = True
                data["archived"] = True
                data["active"] = False
                data["status"] = "retired"
                data.setdefault("retired_utc", ts)
                data["archived_utc"] = ts
                data["updated_utc"] = ts
                try:
                    _atomic_write_json_file(p, data)
                except Exception:
                    continue
            key = str(p.resolve()) if p.exists() else str(p)
            if key not in seen_paths:
                seen_paths.add(key)
                stamped.append(str(p))
    return stamped


def _is_manifest_filename(name: str) -> bool:
    lower = pathlib.Path(name).name.lower()
    return lower == "manifest.json" or lower.endswith("_manifest.json")


def _parse_card_timestamp(card: dict[str, Any]) -> float | None:
    for field in _TIMESTAMP_FIELDS:
        raw = card.get(field)
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _card_age_hours(card: dict[str, Any], path: pathlib.Path, now_ts: float) -> float | None:
    ts = _parse_card_timestamp(card)
    if ts is None:
        try:
            ts = path.stat().st_mtime
        except OSError:
            return None
    return (now_ts - ts) / 3600.0


def _resolve_shifts_dirs_list(
    org_bus: Any,
    *,
    shifts_dir: str = "",
    repo_root: str = "",
) -> list[pathlib.Path]:
    resolver = getattr(org_bus, "_resolve_shifts_dirs", None)
    if callable(resolver):
        try:
            resolved = resolver(shifts_dir=shifts_dir, repo_root=repo_root)
            return [pathlib.Path(d) for d in (resolved or [])]
        except Exception:
            return []
    if shifts_dir:
        return [pathlib.Path(shifts_dir)]
    if repo_root:
        return [pathlib.Path(repo_root) / ".ops" / "shifts"]
    return []


def _load_cards(org_bus: Any, *, shifts_dir: str = "", repo_root: str = "") -> list[dict[str, Any]]:
    loader = getattr(org_bus, "_load_shift_cards", None)
    if callable(loader):
        try:
            cards = loader(shifts_dir=shifts_dir, repo_root=repo_root)
            if isinstance(cards, list):
                return [c for c in cards if isinstance(c, dict)]
        except TypeError:
            try:
                cards = loader(repo_root=repo_root)
                if isinstance(cards, list):
                    return [c for c in cards if isinstance(c, dict)]
            except Exception:
                pass
        except Exception:
            pass

    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)

    cards: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            if _is_manifest_filename(p.name):
                continue
            key = str(p.resolve()) if p.exists() else str(p)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cards.append(data)
            except Exception:
                continue
    return cards


def _card_cid(card: dict[str, Any]) -> str:
    return str(card.get("conversation_id") or card.get("cid") or "").strip()


def card_worktree(card: Mapping[str, Any]) -> str:
    """Resolve the PCP workspace first, then older card spellings."""
    for key in ("workspace_root", "worktree", "worktree_path", "cwd"):
        if value := str(card.get(key) or "").strip():
            return value
    return ""


def card_issue(card: Mapping[str, Any]) -> int | None:
    """PCP writes ticket_issue as a string, sometimes prefixed by #."""
    for key in ("ticket_issue", "issue", "issue_number", "github_issue"):
        value = str(card.get(key) or "").strip().removeprefix("#")
        if value.isdecimal() and int(value) > 0:
            return int(value)
    return None


def _card_parent_cid(card: dict[str, Any]) -> str:
    return str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()


def _card_level(card: dict[str, Any]) -> str:
    return str(card.get("level") or "").strip().upper()


def _card_title(card: dict[str, Any]) -> str:
    return str(card.get("title") or "").strip()


def _is_terminal_card(card: dict[str, Any]) -> bool:
    if bool(card.get("retired")) or bool(card.get("archived")):
        return True
    if card.get("active") is False:
        return True
    status = str(card.get("status") or "").strip().lower()
    if status in _TERMINAL_STATUSES:
        return True
    if _card_title(card).startswith("[SHIFT-ENDED]"):
        return True
    return False


def _is_protected_live_card(card: dict[str, Any]) -> bool:
    if card.get("protected") is True:
        return True
    return not _is_terminal_card(card)


def _is_protected_coordinator_or_cos(card: dict[str, Any]) -> bool:
    """Return True if a card is a chief_of_staff (@cos-*) or pinned L0/L1 coordinator."""
    role = str(card.get("role") or "").strip().lower()
    if role in _PROTECTED_COS_ROLES:
        return True
    for field in ("slot", "handle", "name", "title"):
        val = str(card.get(field) or "").strip().lower()
        if not val:
            continue
        if (
            val.startswith("@cos")
            or val.startswith("cos-")
            or "@cos-" in val
            or "chief_of_staff" in val
        ):
            return True
    level = _card_level(card)
    if level in _PROTECTED_LEVELS and (
        card.get("pinned") is True or card.get("protected") is True
    ):
        return True
    return False


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_parent_in_rotation_grace(
    parent_card: dict[str, Any] | None,
    *,
    now_ts: float,
    grace_seconds: float = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS,
) -> bool:
    """Return True if a parent card is in an active shift-rotation grace window.

    Protects children from cascade-reaping whenever the parent has a
    ``successor_cid`` (or ``successor_conversation_id``) OR was retired less
    than ``grace_seconds`` (default 900s / 15 min) ago.
    """
    if not isinstance(parent_card, dict):
        return False
    successor = str(
        parent_card.get("successor_cid")
        or parent_card.get("successor_conversation_id")
        or ""
    ).strip()
    if successor:
        return True
    for field in ("retired_utc", "retired_at", "archived_utc"):
        ts = _parse_iso_ts(parent_card.get(field))
        if ts is not None:
            if (now_ts - ts) < max(0.0, float(grace_seconds)):
                return True
            return False
    return False


def _worktree_has_recent_unpushed_work(
    card: Mapping[str, Any],
    *,
    now_ts: float,
    recent_minutes: float = _DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES,
) -> bool:
    """Protect recent work and any bound checkout that cannot be inspected."""
    raw_wt = card_worktree(card)
    if not raw_wt:
        return False
    wt_path = pathlib.Path(raw_wt)
    cutoff_sec = max(0.0, float(recent_minutes)) * 60.0

    # Avoid changing the index mtime used as a heartbeat during our own probe.
    try:
        if not wt_path.is_dir() or not (wt_path / ".git").exists():
            return True
        status_proc = subprocess.run(
            ["git", "-C", str(wt_path), "--no-optional-locks", "status", "--porcelain"],
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if status_proc.returncode != 0:
            return True
        if status_proc.stdout.strip():
            newest_mtime: float | None = None
            for line in status_proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                rel = line[3:].strip()
                if " -> " in rel:
                    rel = rel.split(" -> ", 1)[1].strip()
                rel = rel.strip('"')
                fpath = wt_path / rel
                try:
                    st = fpath.stat()
                    if newest_mtime is None or st.st_mtime > newest_mtime:
                        newest_mtime = st.st_mtime
                except OSError:
                    return True
            if newest_mtime is None or (now_ts - newest_mtime) < cutoff_sec:
                return True
        # Check only HEAD (not unrelated branches or pushed commits).
        log_proc = subprocess.run(
            ["git", "-C", str(wt_path), "log", "HEAD", "--not", "--remotes", "--format=%ct", "-n", "1"],
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if log_proc.returncode != 0:
            return True
        if log_proc.stdout.strip():
            commit_ts = int(log_proc.stdout.strip())
            if (now_ts - commit_ts) < cutoff_sec:
                return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return True

    return False


def _prune_retired_shift_cards(
    dirs: list[pathlib.Path],
    *,
    max_age_hours: float,
    dry_run: bool,
) -> dict[str, Any]:
    now_ts = time.time()
    seen_paths: set[str] = set()
    skipped_manifests: list[str] = []
    would_prune_cards: list[dict[str, Any]] = []
    pruned_cards: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            if not p.is_file():
                continue
            key = str(p.resolve()) if p.exists() else str(p)
            if key in seen_paths:
                continue
            seen_paths.add(key)

            if _is_manifest_filename(p.name):
                skipped_manifests.append(str(p))
                continue
            if p.name.lower() in {"done.json", "deliverable.md"}:
                continue

            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue

            if isinstance(data.get("conversations"), list) and not data.get("conversation_id"):
                skipped_manifests.append(str(p))
                continue

            if _is_protected_live_card(data) or not _is_terminal_card(data):
                continue

            age_h = _card_age_hours(data, p, now_ts)
            if max_age_hours > 0 and (age_h is None or age_h < max_age_hours):
                continue

            dest = d / "archived" / p.name
            record = {
                "file": str(p),
                "destination": str(dest),
                "conversation_id": _card_cid(data),
                "level": _card_level(data),
                "status": str(data.get("status") or ""),
                "age_hours": round(age_h, 2) if age_h is not None else 0.0,
            }
            if dry_run:
                would_prune_cards.append(record)
                continue

            if dest.exists():
                errors.append({"file": str(p), "error": f"destination already exists: {dest}"})
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dest))
                pruned_cards.append(record)
            except Exception as exc:
                errors.append({"file": str(p), "error": str(exc)})

    return {
        "skipped_manifests": skipped_manifests,
        "would_prune_cards": would_prune_cards,
        "pruned_cards": pruned_cards,
        "errors": errors,
    }


def _card_effective_ts(card: dict[str, Any], path: pathlib.Path | None) -> float | None:
    ts = _parse_card_timestamp(card)
    if ts is not None:
        return ts
    if path is not None:
        try:
            return path.stat().st_mtime
        except OSError:
            return None
    return None


def _mtime_ns(path: pathlib.Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _index_card_paths(dirs: list[pathlib.Path]) -> dict[str, pathlib.Path]:
    mapping: dict[str, pathlib.Path] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            paths = sorted(d.glob("*.json")) + sorted(d.glob("*/pcp_card.json"))
        except OSError:
            continue
        for p in paths:
            if not p.is_file() or _is_manifest_filename(p.name):
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            cid = _card_cid(data)
            if cid and cid not in mapping:
                mapping[cid] = p
    return mapping


def _list_conversations(org_bus: Any) -> dict[str, dict[str, Any]]:
    """Reuse list annotations for card protection and workspace discovery."""
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(call_cs):
        return {}
    try:
        resp = call_cs("ListConversations", {})
    except Exception:
        return {}
    if not isinstance(resp, dict):
        return {}
    raw_convs = resp.get("conversations") or resp.get("items") or []
    if not isinstance(raw_convs, list):
        return {}
    by_cid = {}
    for conv in raw_convs:
        if not isinstance(conv, dict):
            continue
        cid = str(conv.get("conversationId") or conv.get("conversation_id") or conv.get("id") or "").strip()
        if cid:
            by_cid[cid] = conv
    return by_cid


def _discover_workspace_orphans(
    conversations: dict[str, dict[str, Any]],
    *,
    repo_root: str,
    known_cids: set[str],
    skipped_running: list[str],
) -> list[dict[str, Any]]:
    """Workspace-scoped sweep for unarchived, unpinned orphans missing shift cards."""
    target_ws_norm = _normalize_ws_path(repo_root)
    if not target_ws_norm:
        return []
    target_project_name = pathlib.Path(repo_root).name
    orphans: list[dict[str, Any]] = []
    for cid, conv in conversations.items():
        if cid in known_cids:
            continue
        annotations = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        live = _conversation_state(conv)
        if live.pinned:
            continue
        if not _conv_matches_workspace(conv, target_ws_norm, target_project_name):
            continue

        state_obj = conv.get("state") if isinstance(conv.get("state"), dict) else {}
        title = str(
            annotations.get("title")
            or state_obj.get("summary")
            or conv.get("title")
            or conv.get("summary")
            or ""
        ).strip()
        if not any(marker in title for marker in _WORKSPACE_ORPHAN_TITLE_MARKERS):
            continue

        run_state = live.run_state
        if run_state == "RUNNING":
            if cid not in skipped_running:
                skipped_running.append(cid)
            continue
        if run_state not in {"IDLE", "ERROR"}:
            continue

        orphans.append(
            {
                "conversation_id": cid,
                "slot": "",
                "level": "",
                "parent_conversation_id": "",
                "title": title[:120],
                "run_state": run_state,
                "category": "workspace_orphan",
                "reason": "workspace_orphan_no_card",
            }
        )
    return orphans


def sweep_orphans(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    max_age_hours: float = 24.0,
    stale_zombie_minutes: float = _DEFAULT_STALE_ZOMBIE_MINUTES,
    shift_rotation_grace_seconds: float = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS,
    dirty_worktree_grace_minutes: float = _DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES,
    prune_retired_cards: bool = False,
    include_workspace_sweep: bool = True,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Unpin and archive orphaned, superseded, zombie, and workspace-orphan conversations."""
    org_bus = resolve_org_bus(org_bus_mod)
    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
    cards = _load_cards(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
    card_paths_by_cid = _index_card_paths(dirs)
    card_mtimes = {cid: _mtime_ns(path) for cid, path in card_paths_by_cid.items()}
    # Workers can finish another turn during Git inspection and already be IDLE
    # again by the time we query CS. Detect appended or newly created transcripts.
    transcripts = {
        _card_cid(card): pathlib.Path(card["transcript_path"])
        for card in cards if not card.get("archived") and card.get("transcript_path")
    }
    transcript_mtimes = {cid: _mtime_ns(path) for cid, path in transcripts.items()}
    now_ts = time.time()
    now_iso = _utc_now_iso()

    known_cids: set[str] = set()
    cards_by_cid: dict[str, dict[str, Any]] = {}
    non_archived_cids: list[str] = []
    retired_cids: set[str] = set()
    for card in cards:
        cid = _card_cid(card)
        if not cid:
            continue
        known_cids.add(cid)
        cards_by_cid[cid] = card
        if _is_terminal_card(card):
            retired_cids.add(cid)
        if not bool(card.get("archived")):
            non_archived_cids.append(cid)

    # List summaries can carry pins even when GetConversation omits annotations.
    conversations = _list_conversations(org_bus) if non_archived_cids or include_workspace_sweep else {}
    summaries = {cid: _conversation_state(conv) for cid, conv in conversations.items()}
    parents = {_card_parent_cid(c) for c in cards if not c.get("archived")}
    snapshots = _fetch_live_states(org_bus, non_archived_cids + list(parents & known_cids))
    live_states = {cid: state.run_state for cid, state in snapshots.items()}
    pinned = {cid for cid, state in summaries.items() if state.pinned}
    pinned.update(cid for cid, state in snapshots.items() if state.pinned)
    pinned.update(_card_cid(c) for c in cards if c.get("pinned") or c.get("protected"))
    for cid, summary in summaries.items():
        if summary.run_state == "RUNNING":
            live_states[cid] = "RUNNING"
    # A stale local retirement record cannot override a protected or resumed parent.
    retired_cids = {
        cid for cid in retired_cids
        if cid not in pinned and live_states.get(cid) in _NON_RUNNING_CONFIRMED_STATES
    }
    skipped_dirty_worktree: list[str] = []

    def protect_worktree(card: dict[str, Any]) -> bool:
        if not _worktree_has_recent_unpushed_work(
            card, now_ts=now_ts, recent_minutes=dirty_worktree_grace_minutes,
        ):
            return False
        cid = _card_cid(card)
        if cid not in skipped_dirty_worktree:
            skipped_dirty_worktree.append(cid)
        return True

    # Determine active/latest L0 shift so dead superseded L0/L1 shifts can be cleaned up.
    l0_entries: list[tuple[float, str, dict[str, Any]]] = []
    for card in cards:
        cid = _card_cid(card)
        if not cid or bool(card.get("archived")):
            continue
        if _card_level(card) == "L0":
            ts = _card_effective_ts(card, card_paths_by_cid.get(cid)) or 0.0
            l0_entries.append((ts, cid, card))
    l0_entries.sort(key=lambda item: item[0], reverse=True)

    running_l0_cids: set[str] = {
        cid for _, cid, _ in l0_entries if live_states.get(cid) == "RUNNING"
    }
    latest_active_l0_cid: str = ""
    latest_active_l0_ts: float = 0.0
    if running_l0_cids:
        for ts, cid, _ in l0_entries:
            if cid in running_l0_cids:
                latest_active_l0_cid = cid
                latest_active_l0_ts = ts
                break
    elif l0_entries:
        for ts, cid, card in l0_entries:
            if not _is_terminal_card(card):
                latest_active_l0_cid = cid
                latest_active_l0_ts = ts
                break

    superseded_l0_cids: set[str] = set()
    newly_superseded_cids: set[str] = set()
    if latest_active_l0_cid and len(l0_entries) > 1:
        for ts, cid, card in l0_entries:
            if cid == latest_active_l0_cid or cid in running_l0_cids:
                continue
            # Apply coordinator protection BEFORE marking superseded or retired.
            if cid in pinned or _is_protected_coordinator_or_cos(card):
                continue
            l_state = live_states.get(cid, "")
            if l_state in _NON_RUNNING_CONFIRMED_STATES and (
                cid not in running_l0_cids and (bool(running_l0_cids) or ts < latest_active_l0_ts)
            ):
                if protect_worktree(card):
                    continue
                superseded_l0_cids.add(cid)
                if cid not in retired_cids:
                    newly_superseded_cids.add(cid)
                retired_cids.add(cid)

    # Pre-pass: deterministically compute superseded L1 shifts BEFORE evaluating
    # L2/L3 children so outcomes never depend on card iteration order and newly
    # superseded parents start their rotation grace at selection time (now_ts).
    superseded_l1_cids: set[str] = set()
    grace_sec = max(0.0, float(shift_rotation_grace_seconds))
    for card in cards:
        cid = _card_cid(card)
        if not cid or bool(card.get("archived")):
            continue
        if _card_level(card) != "L1":
            continue
        live_state = live_states.get(cid, "")
        if live_state not in _NON_RUNNING_CONFIRMED_STATES or not latest_active_l0_cid:
            continue
        if cid in pinned or _is_protected_coordinator_or_cos(card):
            continue
        parent_cid = _card_parent_cid(card)
        parent_card = cards_by_cid.get(parent_cid) if parent_cid else None
        parent_newly_superseded = bool(parent_cid and parent_cid in newly_superseded_cids)
        parent_in_grace = (
            (parent_newly_superseded and grace_sec > 0.0)
            or _is_parent_in_rotation_grace(
                parent_card,
                now_ts=now_ts,
                grace_seconds=shift_rotation_grace_seconds,
            )
        )
        if parent_in_grace:
            continue
        # A newer sibling shift says nothing about this child's own parent.
        if parent_cid in retired_cids and not protect_worktree(card):
            superseded_l1_cids.add(cid)
            if cid not in retired_cids:
                newly_superseded_cids.add(cid)
            retired_cids.add(cid)

    candidates: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    skipped_protected = 0
    skipped_running: list[str] = []
    skipped_unknown: list[str] = []
    skipped_rotation_grace: list[str] = []

    for card in cards:
        cid = _card_cid(card)
        if not cid or cid in seen_candidates:
            continue
        if bool(card.get("archived")):
            continue

        live_state = live_states.get(cid, "")
        # HARD INVARIANT: NEVER reap any conversation whose live run_state is RUNNING!
        if live_state == "RUNNING":
            if cid not in skipped_running:
                skipped_running.append(cid)
            continue

        # HARD INVARIANT: Require positively confirmed non-running live run_state
        # before any candidate selection (blocks missing state, UNKNOWN, and ERR).
        if live_state not in _NON_RUNNING_CONFIRMED_STATES:
            if cid not in skipped_unknown:
                skipped_unknown.append(cid)
            continue
        if cid in pinned:
            skipped_protected += 1
            continue

        level = _card_level(card)
        parent_cid = _card_parent_cid(card)
        parent_card = cards_by_cid.get(parent_cid) if parent_cid else None
        parent_newly_superseded = bool(parent_cid and parent_cid in newly_superseded_cids)
        parent_in_rotation_grace = (
            (parent_newly_superseded and grace_sec > 0.0)
            or _is_parent_in_rotation_grace(
                parent_card,
                now_ts=now_ts,
                grace_seconds=shift_rotation_grace_seconds,
            )
        )

        if level in _PROTECTED_LEVELS:
            if level == "L0":
                if cid in superseded_l0_cids and not _is_protected_coordinator_or_cos(card):
                    seen_candidates.add(cid)
                    candidates.append(
                        {
                            "conversation_id": cid,
                            "slot": str(card.get("slot") or ""),
                            "level": level,
                            "parent_conversation_id": parent_cid,
                            "run_state": live_state,
                            "category": "superseded_shift",
                            "reason": "superseded_l0_shift",
                        }
                    )
                    continue
                skipped_protected += 1
                continue
            if level == "L1":
                if _is_protected_coordinator_or_cos(card):
                    skipped_protected += 1
                    continue
                if cid in superseded_l1_cids:
                    seen_candidates.add(cid)
                    candidates.append(
                        {
                            "conversation_id": cid,
                            "slot": str(card.get("slot") or ""),
                            "level": level,
                            "parent_conversation_id": parent_cid,
                            "run_state": live_state,
                            "category": "superseded_shift",
                            "reason": "superseded_l1_shift",
                        }
                    )
                    continue
                if parent_in_rotation_grace and parent_cid and parent_cid in retired_cids:
                    if cid not in skipped_rotation_grace:
                        skipped_rotation_grace.append(cid)
                skipped_protected += 1
                continue
            skipped_protected += 1
            continue

        has_done = _done_sentinel_exists(card)
        self_terminal = (
            bool(card.get("retired"))
            or has_done
            or _card_title(card).startswith("[SHIFT-ENDED]")
        )
        parent_retired = bool(parent_cid and parent_cid in retired_cids)
        if parent_retired and not self_terminal:
            if _is_protected_coordinator_or_cos(card):
                skipped_protected += 1
                continue
            if parent_in_rotation_grace:
                if cid not in skipped_rotation_grace:
                    skipped_rotation_grace.append(cid)
                continue

        if parent_retired or self_terminal:
            if protect_worktree(card):
                continue
            seen_candidates.add(cid)
            candidates.append(
                {
                    "conversation_id": cid,
                    "slot": str(card.get("slot") or ""),
                    "level": level,
                    "parent_conversation_id": parent_cid,
                    "category": "orphan",
                    "reason": "parent_retired" if parent_retired else "terminal_card",
                }
            )
            continue

        # Detect post-reboot zombie snipers / L2 / L3 cards without DONE.json
        # whose live run_state is CONFIRMED IDLE and older than grace window.
        # NEVER reap chief_of_staff (@cos-*), pinned L0/L1 coordinators, or
        # lanes with dirty/unpushed worktree edits < 60 min old.
        if live_state == "IDLE":
            if _is_protected_coordinator_or_cos(card):
                skipped_protected += 1
                continue
            card_ts = _card_effective_ts(card, card_paths_by_cid.get(cid))
            if card_ts is not None:
                card_ts = max(card_ts, snapshots[cid].activity, summaries.get(cid, _LiveState()).activity)
            age_minutes = ((now_ts - card_ts) / 60.0) if card_ts is not None else None
            if age_minutes is not None and age_minutes >= max(0.0, float(stale_zombie_minutes)):
                if protect_worktree(card):
                    continue
                seen_candidates.add(cid)
                candidates.append(
                    {
                        "conversation_id": cid,
                        "slot": str(card.get("slot") or ""),
                        "level": level,
                        "parent_conversation_id": parent_cid,
                        "run_state": live_state,
                        "age_minutes": round(age_minutes, 2),
                        "category": "zombie",
                        "reason": "zombie_stale_idle",
                    }
                )

    if include_workspace_sweep:
        ws_orphans = _discover_workspace_orphans(
            conversations,
            repo_root=repo_root,
            known_cids=known_cids,
            skipped_running=skipped_running,
        )
        for wo in ws_orphans:
            w_cid = wo["conversation_id"]
            if w_cid not in seen_candidates:
                seen_candidates.add(w_cid)
                candidates.append(wo)

    skipped_manifests: list[str] = []
    would_prune_cards: list[dict[str, Any]] = []
    pruned_cards: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if dry_run:
        if prune_retired_cards:
            prune_res = _prune_retired_shift_cards(dirs, max_age_hours=max_age_hours, dry_run=True)
            skipped_manifests = prune_res["skipped_manifests"]
            would_prune_cards = prune_res["would_prune_cards"]
            pruned_cards = prune_res["pruned_cards"]
            errors.extend(prune_res["errors"])
        return {
            "ok": True,
            "dry_run": True,
            "scanned": len(cards),
            "orphans_found": len(candidates),
            "reaped": [],
            "reaped_superseded_shifts": [],
            "reaped_zombies": [],
            "reaped_workspace_orphans": [],
            "would_reap": candidates,
            "skipped_protected": skipped_protected,
            "skipped_running": skipped_running,
            "skipped_unknown": skipped_unknown,
            "skipped_rotation_grace": skipped_rotation_grace,
            "skipped_dirty_worktree": skipped_dirty_worktree,
            "cards_stamped": [],
            "skipped_manifests": skipped_manifests,
            "would_prune_cards": would_prune_cards,
            "pruned_cards": pruned_cards,
            "errors": errors,
        }

    reaped: list[dict[str, Any]] = []
    reaped_superseded_shifts: list[dict[str, Any]] = []
    reaped_zombies: list[dict[str, Any]] = []
    reaped_workspace_orphans: list[dict[str, Any]] = []
    cards_stamped: list[str] = []
    apply_pin = getattr(org_bus, "_apply_conversation_pin", None)

    def still_inactive(cid: str) -> bool:
        nonlocal skipped_protected
        fresh = _fetch_live_states(org_bus, [cid]).get(cid, _LiveState())
        before = snapshots.get(cid) or summaries.get(cid, _LiveState())
        if fresh.run_state == "RUNNING":
            skipped_running.append(cid)
            return False
        if fresh.run_state not in _NON_RUNNING_CONFIRMED_STATES:
            skipped_unknown.append(cid)
            return False
        path = card_paths_by_cid.get(cid)
        if (
            fresh.pinned
            or fresh.activity > before.activity
            or (path and (card_mtimes[cid] is None or _mtime_ns(path) != card_mtimes[cid]))
            or (cid in transcripts and _mtime_ns(transcripts[cid]) != transcript_mtimes[cid])
        ):
            skipped_protected += 1
            return False
        return True

    for cand in candidates:
        cid = cand["conversation_id"]
        if not callable(apply_pin):
            errors.append({"conversation_id": cid, "error": "_apply_conversation_pin unavailable"})
            continue
        # Git inspection and other retirements can take time. Revalidate both
        # ends of a cascade, checking the target last, immediately before write.
        if cand["reason"] in {"parent_retired", "superseded_l1_shift"}:
            if not still_inactive(cand["parent_conversation_id"]):
                continue
        if not still_inactive(cid):
            continue
        try:
            apply_pin(cid, pinned=False, archived=True)
            reaped.append(cand)
            cat = cand.get("category", "orphan")
            if cat == "superseded_shift":
                reaped_superseded_shifts.append(cand)
            elif cat == "zombie":
                reaped_zombies.append(cand)
            elif cat == "workspace_orphan":
                reaped_workspace_orphans.append(cand)

            if cat != "workspace_orphan":
                stamped = _stamp_card_archived_on_disk(
                    cid,
                    dirs=dirs,
                    org_bus=org_bus,
                    shifts_dir=shifts_dir,
                    repo_root=repo_root,
                    now_iso=now_iso,
                )
                for sp in stamped:
                    if sp not in cards_stamped:
                        cards_stamped.append(sp)
                # Our own retirement stamp isn't a resumed parent's heartbeat.
                if stamped and cid in card_paths_by_cid:
                    card_mtimes[cid] = _mtime_ns(card_paths_by_cid[cid])
        except Exception as exc:
            errors.append({"conversation_id": cid, "error": str(exc)})

    if prune_retired_cards:
        prune_res = _prune_retired_shift_cards(dirs, max_age_hours=max_age_hours, dry_run=False)
        skipped_manifests = prune_res["skipped_manifests"]
        would_prune_cards = prune_res["would_prune_cards"]
        pruned_cards = prune_res["pruned_cards"]
        errors.extend(prune_res["errors"])

    return {
        "ok": True,
        "dry_run": False,
        "scanned": len(cards),
        "orphans_found": len(candidates),
        "reaped": reaped,
        "reaped_superseded_shifts": reaped_superseded_shifts,
        "reaped_zombies": reaped_zombies,
        "reaped_workspace_orphans": reaped_workspace_orphans,
        "would_reap": [],
        "skipped_protected": skipped_protected,
        "skipped_running": skipped_running,
        "skipped_unknown": skipped_unknown,
        "skipped_rotation_grace": skipped_rotation_grace,
        "skipped_dirty_worktree": skipped_dirty_worktree,
        "cards_stamped": cards_stamped,
        "skipped_manifests": skipped_manifests,
        "would_prune_cards": would_prune_cards,
        "pruned_cards": pruned_cards,
        "errors": errors,
    }


def _cmd_reap_orphans(args: Any) -> int:
    result = sweep_orphans(
        shifts_dir=getattr(args, "shifts_dir", ""),
        repo_root=getattr(args, "repo_root", ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        max_age_hours=float(getattr(args, "max_age_hours", 24.0)),
        stale_zombie_minutes=float(
            getattr(args, "stale_zombie_minutes", _DEFAULT_STALE_ZOMBIE_MINUTES)
        ),
        shift_rotation_grace_seconds=float(
            getattr(args, "shift_rotation_grace_seconds", _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS)
        ),
        prune_retired_cards=bool(getattr(args, "prune_retired_cards", False)),
        include_workspace_sweep=bool(getattr(args, "include_workspace_sweep", True)),
    )
    print(json.dumps(result, indent=2))
    return 0


@register_bus_command(
    ("reap-orphans",),
    help="Unpin and archive orphaned L2/L3/sniper/trial chats",
)
def register_reap_orphans_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p = subparsers.add_parser(
        "reap-orphans",
        allow_abbrev=False,
        help="Unpin and archive orphaned L2/L3/sniper/trial chats",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--shifts-dir", default="")
    p.add_argument("--repo-root", default="")
    p.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="Consider terminal/stale non-L0/L1 cards older than this many hours",
    )
    p.add_argument(
        "--stale-zombie-minutes",
        type=float,
        default=_DEFAULT_STALE_ZOMBIE_MINUTES,
        help="Grace window in minutes before confirmed IDLE non-L0/L1 cards without DONE.json or recent worktree edits are reaped as zombies (default: 120)",
    )
    p.add_argument(
        "--shift-rotation-grace-seconds",
        type=float,
        default=_DEFAULT_SHIFT_ROTATION_GRACE_SECONDS,
        help="Grace window in seconds after parent shift rotation before cascade-reaping children (default: 900)",
    )
    p.add_argument(
        "--no-workspace-sweep",
        dest="include_workspace_sweep",
        action="store_false",
        default=True,
        help="Disable workspace-scoped ListConversations sweep for unarchived orphans missing shift cards",
    )
    p.add_argument(
        "--prune-retired-cards",
        action="store_true",
        help="Archive stale retired/terminal shift-card JSON files older than --max-age-hours into <shifts_dir>/archived/ (skips manifests and live cards)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="No-op compat flag; stdout is always JSON",
    )
    p.set_defaults(func=_cmd_reap_orphans)
