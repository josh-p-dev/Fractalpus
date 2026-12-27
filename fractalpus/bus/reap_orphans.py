"""Cellular registration for the reap-orphans subcommand."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import pathlib
import shutil
import stat
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urlparse

from fractalpus.bus import register_bus_command, resolve_org_bus

_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
# Mirror bus_cells._shared.VALID_DONE_STATUSES without loading the CLI/config stack.
_DONE_STATUSES = frozenset({
    "completed", "partial", "completed_partial", "blocked", "blocked_partial",
    "failed", "cancelled", "done", "handoff_requested",
})
_PROTECTED_LEVELS = frozenset({"L0", "L1"})
_NON_RUNNING_CONFIRMED_STATES = frozenset({"IDLE", "ERROR", "ARCHIVED"})
_ROTATION_GRACE_SECONDS = 900.0
_IDLE_COORD_SNIPER_GRACE_SECONDS = 7200.0
_COORD_SNIPER_LEVELS = frozenset({"L0", "L1", "L2"})
_COORD_SNIPER_ROLE_MARKERS = ("coord", "lead", "orchestrator", "sniper")
_ROTATION_TS_FIELDS = (
    "parent_rotated_epoch",
    "parent_rotated_at",
    "parent_rotated_utc",
    "parent_rebound_epoch",
    "parent_rebound_at_utc",
    "rotated_epoch",
    "rotated_at",
    "rotated_utc",
    "rebound_epoch",
    "rebound_at_utc",
)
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
_ACTIVITY_TS_FIELDS = (
    "last_activity_epoch",
    "last_activity_utc",
    "last_activity_at",
    "lastActivityTime",
    "updateTime",
    "lastModifiedTime",
    "updated_utc",
    "timestamp",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _done_sentinel_exists(card: dict[str, Any]) -> bool:
    """Reject incomplete writes and receipts for a previous occupant of the slot."""
    raw = str(card.get("done_sentinel") or "").strip()
    if not raw:
        return False
    try:
        path = pathlib.Path(raw)
        if not path.is_file() or _is_symlink_or_reparse(path):
            return False
        done = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(done, dict) or not done:
        return False
    if str(done.get("status") or "").strip().lower() not in _DONE_STATUSES:
        return False
    if _card_cid(done) != _card_cid(card):
        return False
    return (done.get("slot") or "") == (card.get("slot") or "")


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


def _normalize_run_state(raw: Any) -> str:
    """Normalize a ConversationService run state (uppercase, strip RUN_STATE_, whitespace)."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    return text.upper().removeprefix("RUN_STATE_").strip()


def _parse_epoch_value(raw: Any) -> float | None:
    """Parse an ISO-8601 UTC timestamp string or numeric epoch value to float seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
        if not math.isfinite(val) or val <= 0.0:
            return None
        return val
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        num = None
    if num is not None:
        if math.isfinite(num) and num > 0.0:
            return num
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        ts = dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return None
    return ts if math.isfinite(ts) and ts > 0.0 else None


def _is_symlink_or_reparse(path: pathlib.Path) -> bool:
    """Return True if path is a symlink/reparse point or cannot be safely lstat'd."""
    try:
        if os.path.islink(path):
            return True
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return True
    return False


def _record_rebound_epoch(mapping: dict[str, float], key: Any, ts: float) -> None:
    clean = str(key or "").strip()
    if not clean:
        return
    prev = mapping.get(clean)
    if prev is None or ts > prev:
        mapping[clean] = ts


def _load_bus_directory_rebound_epochs(
    dirs: list[pathlib.Path],
    *,
    repo_root: str = "",
    strict: bool = False,
) -> dict[str, float]:
    """Load authoritative rebound_at_utc epochs from non-symlinked bus_directory.json files."""
    candidates: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen:
            seen.add(key)
            candidates.append(p)

    for d in dirs:
        if d.name == "shifts":
            _add(d.parent / "bus_directory.json")
        else:
            _add(d.parent / ".ops" / "bus_directory.json")
    if repo_root:
        _add(pathlib.Path(repo_root) / ".ops" / "bus_directory.json")

    epochs: dict[str, float] = {}
    for cand in candidates:
        try:
            try:
                cand.lstat()
            except FileNotFoundError:
                continue  # An installation without a directory has no recorded rebinds.
            if _is_symlink_or_reparse(cand.parent) or _is_symlink_or_reparse(cand) or not cand.is_file():
                raise ValueError(f"unsafe bus directory: {cand}")
            raw_text = cand.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
            if not isinstance(data, dict) or any(
                key in data and not isinstance(data[key], dict) for key in ("entries", "roles")
            ):
                raise ValueError(f"invalid bus directory: {cand}")
        except (OSError, ValueError, RecursionError):
            if strict:
                raise
            continue

        entry_pairs: list[tuple[str, dict[str, Any]]] = []
        for container_key in ("entries", "roles"):
            sub = data.get(container_key)
            if isinstance(sub, dict):
                for ek, ev in sub.items():
                    if isinstance(ev, dict):
                        entry_pairs.append((str(ek), ev))
        # Also tolerate flat dict layouts where top-level keys map directly to entry dicts.
        for ek, ev in data.items():
            if ek in {"entries", "roles", "topics"}:
                continue
            if isinstance(ev, dict) and ("rebound_at_utc" in ev or "conversation_id" in ev or "cid" in ev):
                entry_pairs.append((str(ek), ev))

        for ek, entry in entry_pairs:
            ts = _parse_epoch_value(entry.get("rebound_at_utc"))
            if ts is None:
                continue
            _record_rebound_epoch(epochs, ek, ts)
            _record_rebound_epoch(epochs, entry.get("role_key"), ts)
            _record_rebound_epoch(epochs, entry.get("conversation_id") or entry.get("cid"), ts)
            prev_cids = entry.get("previous_cids")
            if isinstance(prev_cids, list):
                for prev in prev_cids:
                    _record_rebound_epoch(epochs, prev, ts)

    return epochs


def _is_coordinator_or_sniper(card: dict[str, Any]) -> bool:
    """Return True if card represents a coordinator (L0/L1/L2 or coord/lead/orchestrator) or sniper."""
    if _card_level(card) in _COORD_SNIPER_LEVELS or card.get("category") == "workspace_orphan":
        return True
    if (
        card.get("sniper") is True
        or card.get("is_sniper") is True
        or str(card.get("delegation_mode") or "").strip().lower() == "direct_sniper"
        or "[sniper]" in _card_title(card).lower()
    ):
        return True
    role = str(card.get("role") or "").strip().lower()
    if role and any(marker in role for marker in _COORD_SNIPER_ROLE_MARKERS):
        return True
    return False


def _card_rotation_epoch(card: dict[str, Any], rebound_epochs: dict[str, float]) -> float | None:
    """Return most recent rotation/rebind epoch from card metadata and bus_directory.json."""
    latest: float | None = None
    for field in _ROTATION_TS_FIELDS:
        ts = _parse_epoch_value(card.get(field))
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    lookup_keys: list[str] = [
        _card_cid(card),
        _card_parent_cid(card),
        str(card.get("role_key") or "").strip(),
        str(card.get("role") or "").strip(),
    ]
    prev_cids = card.get("previous_cids")
    if isinstance(prev_cids, list):
        for prev in prev_cids:
            p = str(prev or "").strip()
            if p:
                lookup_keys.append(p)
    for key in lookup_keys:
        if not key:
            continue
        ts = rebound_epochs.get(key)
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    return latest


def _resolve_authoritative_activity_ts(
    card: dict[str, Any],
    *,
    dirs: list[pathlib.Path] | None = None,
    brain_dir: str | pathlib.Path | None = None,
) -> float | None:
    """Return the freshest authoritative activity epoch from card fields and transcript/WAL/state files."""
    freshest: float | None = None

    def _consider(ts: float | None) -> None:
        nonlocal freshest
        if ts is not None and math.isfinite(ts) and ts > 0.0 and (freshest is None or ts > freshest):
            freshest = ts

    for field in _ACTIVITY_TS_FIELDS:
        _consider(_parse_epoch_value(card.get(field)))

    candidates: list[pathlib.Path] = []
    for key in ("transcript_path", "transcript", "wal_path", "state_path"):
        raw = str(card.get(key) or "").strip()
        if raw:
            candidates.append(pathlib.Path(raw))

    cid = _card_cid(card)
    if cid:
        for d in dirs or ():
            candidates.append(d / cid / "transcript.jsonl")
            candidates.append(d / cid / "wal.jsonl")
            candidates.append(d / cid / "state.json")

        bdir_raw = str(
            brain_dir
            or card.get("brain_dir")
            or os.environ.get("FRACTALPUS_BRAIN_DIR")
            or os.environ.get("ANTIGRAVITY_BRAIN_DIR")
            or ""
        ).strip()
        bdir = pathlib.Path(bdir_raw) if bdir_raw else (pathlib.Path.home() / ".gemini" / "antigravity" / "brain")
        candidates.append(bdir / cid / ".system_generated" / "logs" / "transcript.jsonl")
        candidates.append(bdir / cid / "transcript.jsonl")
        candidates.append(bdir / cid / "scratch" / ".fractalpus_shift_state.json")

    for cand in candidates:
        try:
            if not _is_symlink_or_reparse(cand) and cand.is_file():
                _consider(cand.stat().st_mtime)
        except OSError:
            continue

    return freshest


def _card_silence_age_sec(
    card: dict[str, Any],
    card_path: pathlib.Path | None,
    now_ts: float,
    *,
    dirs: list[pathlib.Path] | None = None,
    brain_dir: str | pathlib.Path | None = None,
) -> float | None:
    """Return smallest silence age across authoritative activity timestamps and explicit silence_age_sec."""
    activity = _resolve_authoritative_activity_ts(card, dirs=dirs, brain_dir=brain_dir)
    raw_silence = card.get("silence_age_sec")
    explicit_silence: float | None = None
    if raw_silence is not None and not isinstance(raw_silence, bool):
        try:
            val = float(raw_silence)
            if math.isfinite(val):
                explicit_silence = val
        except (TypeError, ValueError, OverflowError):
            pass
    if activity is not None:
        activity_silence = max(0.0, now_ts - activity)
        if explicit_silence is not None:
            return min(explicit_silence, activity_silence)
        return activity_silence
    if explicit_silence is not None:
        return explicit_silence
    card_ts = _card_effective_ts(card, card_path)
    if card_ts is None:
        return None
    return max(0.0, now_ts - card_ts)


def _evaluate_antireap_protection(
    card: dict[str, Any],
    *,
    live_state: str,
    has_done: bool,
    card_path: pathlib.Path | None,
    rebound_epochs: dict[str, float],
    now_ts: float,
    parent_card: dict[str, Any] | None = None,
    dirs: list[pathlib.Path] | None = None,
    brain_dir: str | pathlib.Path | None = None,
) -> str | None:
    """Fail-closed anti-reap check shared between candidate scan and pre-archive re-check.

    Returns guard reason ('running', 'unknown', 'rotation_grace', 'idle_grace') or None.
    Stale canceled=True NEVER bypasses any of these guards.
    """
    norm_state = _normalize_run_state(live_state)
    if norm_state == "RUNNING":
        return "running"
    if norm_state not in _NON_RUNNING_CONFIRMED_STATES:
        return "unknown"

    for source in (card, parent_card):
        if source:
            effective_rot_ts = _card_rotation_epoch(source, rebound_epochs)
            if effective_rot_ts is not None and now_ts - effective_rot_ts < _ROTATION_GRACE_SECONDS:
                return "rotation_grace"

    if (
        norm_state == "IDLE"
        and _is_coordinator_or_sniper(card)
        and not has_done
        and card.get("retired") is not True
        and not _card_title(card).startswith("[SHIFT-ENDED]")
    ):
        silence_age_sec = _card_silence_age_sec(card, card_path, now_ts, dirs=dirs, brain_dir=brain_dir)
        if silence_age_sec is None or silence_age_sec < _IDLE_COORD_SNIPER_GRACE_SECONDS:
            return "idle_grace"

    return None


def _query_single_live_state(org_bus: Any, cid: str) -> str:
    """Query a single conversation's normalized live state, or '' if CS is unavailable."""
    get_state = getattr(org_bus, "get_conv_state", None)
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(get_state) and not callable(call_cs):
        return ""
    if callable(get_state):
        try:
            return _normalize_run_state(get_state(cid)) or "UNKNOWN"
        except Exception as exc:
            return f"ERR({type(exc).__name__})"
    try:
        d = call_cs("GetConversation", {"conversationId": cid})
        c = d.get("conversation", d) if isinstance(d, dict) else {}
        if isinstance(c, dict) and (c.get("annotations") or {}).get("archived"):
            return "ARCHIVED"
        state_obj = c.get("state") if isinstance(c, dict) else {}
        return _normalize_run_state((state_obj or {}).get("runState")) or "UNKNOWN"
    except Exception as exc:
        return f"ERR({type(exc).__name__})"


def _fetch_live_states(org_bus: Any, cids: list[str]) -> dict[str, str]:
    """Query live ConversationService run states for cids. Returns {} if CS unavailable."""
    unique_cids = list(dict.fromkeys(c for c in cids if c))
    if not unique_cids:
        return {}

    get_state = getattr(org_bus, "get_conv_state", None)
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(get_state) and not callable(call_cs):
        return {}

    def _query_one(cid: str) -> str:
        return _query_single_live_state(org_bus, cid)

    states: dict[str, str] = {}
    parallel_fetch = getattr(org_bus, "parallel_fetch_status", None)
    if callable(parallel_fetch) and len(unique_cids) > 1:
        try:
            results = parallel_fetch(unique_cids, _query_one)
            for r in results:
                cid_item = getattr(r, "item", None)
                if not cid_item:
                    continue
                if getattr(r, "ok", False) and isinstance(getattr(r, "value", None), str):
                    states[str(cid_item)] = _normalize_run_state(r.value) or "UNKNOWN"
                else:
                    states[str(cid_item)] = "ERR(FetchFailed)"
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


def _index_card_paths(
    dirs: list[pathlib.Path], *, conflicts: set[str] | None = None,
) -> dict[str, pathlib.Path]:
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
            if cid in mapping and conflicts is not None and mapping[cid] != p:
                try:
                    other = json.loads(mapping[cid].read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    other = None
                if data != other:
                    conflicts.add(cid)
            elif cid and cid not in mapping:
                mapping[cid] = p
    return mapping


def _discover_workspace_orphans(
    org_bus: Any,
    *,
    repo_root: str,
    known_cids: set[str],
    skipped_running: list[str],
    skipped_unknown: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fail-open workspace-scoped ListConversations sweep for unarchived orphans missing shift cards."""
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(call_cs):
        return []
    ws_root_str = str(repo_root or "").strip()
    if not ws_root_str:
        return []
    target_ws_norm = _normalize_ws_path(ws_root_str)
    if not target_ws_norm:
        return []
    target_project_name = pathlib.Path(ws_root_str).name

    try:
        resp = call_cs("ListConversations", {})
    except Exception:
        return []
    if not isinstance(resp, dict):
        return []
    raw_convs = resp.get("conversations") or resp.get("items") or []
    if not isinstance(raw_convs, list):
        return []

    orphans: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for conv in raw_convs:
        if not isinstance(conv, dict):
            continue
        cid = str(conv.get("conversationId") or conv.get("conversation_id") or conv.get("id") or "").strip()
        if not cid or cid in known_cids or cid in seen_cids:
            continue
        annotations = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        if bool(annotations.get("archived")) or bool(conv.get("archived")):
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

        raw_run_state = state_obj.get("runState") or conv.get("runState") or "UNKNOWN"
        run_state = _normalize_run_state(raw_run_state) or "UNKNOWN"
        if run_state == "RUNNING":
            if cid not in skipped_running:
                skipped_running.append(cid)
            continue
        if run_state == "UNKNOWN":
            if skipped_unknown is not None and cid not in skipped_unknown:
                skipped_unknown.append(cid)
            continue
        if run_state not in {"IDLE", "ERROR"}:
            continue

        # A missing shift card supplies no evidence of age. An active workspace
        # conversation needs positive evidence of two hours of silence too.
        last_activity = max(
            (_parse_epoch_value(source.get(key)) or 0.0
             for source in (conv, state_obj, annotations)
             for key in ("lastActivityTime", "updateTime", "lastModifiedTime", "last_activity_epoch")),
            default=0.0,
        )
        seen_cids.add(cid)
        orphans.append(
            {
                "conversation_id": cid,
                "slot": "",
                "level": "",
                "parent_conversation_id": "",
                "title": title[:120],
                "run_state": run_state,
                "category": "workspace_orphan",
                "last_activity_epoch": last_activity,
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
    stale_zombie_minutes: float = 30.0,
    prune_retired_cards: bool = False,
    include_workspace_sweep: bool = True,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Unpin and archive orphaned, superseded, zombie, and workspace-orphan conversations."""
    org_bus = resolve_org_bus(org_bus_mod)
    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
    cards = _load_cards(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
    card_paths_by_cid = _index_card_paths(dirs)
    now_ts = time.time()
    now_iso = _utc_now_iso()

    known_cids: set[str] = set()
    non_archived_cids: list[str] = []
    retired_cids: set[str] = set()
    for card in cards:
        cid = _card_cid(card)
        if not cid:
            continue
        known_cids.add(cid)
        if _is_terminal_card(card):
            retired_cids.add(cid)
        if not bool(card.get("archived")):
            non_archived_cids.append(cid)

    # Query live ConversationService run states (returns {} when CS unavailable).
    live_states = _fetch_live_states(org_bus, non_archived_cids)
    rebound_epochs = _load_bus_directory_rebound_epochs(dirs, repo_root=repo_root)
    cards_by_cid: dict[str, dict[str, Any]] = {}
    for card in cards:
        c = _card_cid(card)
        if c and c not in cards_by_cid:
            cards_by_cid[c] = card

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
        cid for _, cid, _ in l0_entries if _normalize_run_state(live_states.get(cid, "")) == "RUNNING"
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
    if latest_active_l0_cid and len(l0_entries) > 1:
        for ts, cid, _ in l0_entries:
            if cid == latest_active_l0_cid or cid in running_l0_cids:
                continue
            l_state = _normalize_run_state(live_states.get(cid, ""))
            if l_state in _NON_RUNNING_CONFIRMED_STATES and (
                cid not in running_l0_cids and (bool(running_l0_cids) or ts < latest_active_l0_ts)
            ):
                superseded_l0_cids.add(cid)
                retired_cids.add(cid)

    candidates: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    skipped_protected = 0
    skipped_running: list[str] = []
    skipped_unknown: list[str] = []
    skipped_rotation_grace: list[str] = []
    skipped_idle_grace: list[str] = []
    skipped_recheck: list[str] = []

    def _record_guard_skip(guard: str, target_cid: str) -> None:
        if guard == "running":
            if target_cid not in skipped_running:
                skipped_running.append(target_cid)
        elif guard == "unknown":
            if target_cid not in skipped_unknown:
                skipped_unknown.append(target_cid)
        elif guard == "rotation_grace":
            if target_cid not in skipped_rotation_grace:
                skipped_rotation_grace.append(target_cid)
        elif guard == "idle_grace":
            if target_cid not in skipped_idle_grace:
                skipped_idle_grace.append(target_cid)

    for card in cards:
        cid = _card_cid(card)
        if not cid or cid in seen_candidates:
            continue
        if bool(card.get("archived")):
            continue

        live_state = _normalize_run_state(live_states.get(cid, ""))
        has_done = _done_sentinel_exists(card)
        # Offline dry runs can preview structural orphans. Applying always needs a live verdict.
        guard = None if dry_run and not live_state else _evaluate_antireap_protection(
            card,
            live_state=live_state,
            has_done=has_done,
            card_path=card_paths_by_cid.get(cid),
            rebound_epochs=rebound_epochs,
            now_ts=now_ts,
            parent_card=cards_by_cid.get(_card_parent_cid(card)),
            dirs=dirs,
        )
        # HARD INVARIANTS (P1 #19 + P2 #1): never reap RUNNING, UNKNOWN, recent rotation grace,
        # or active IDLE coordinator/sniper without DONE.json and silence < 7200s.
        if guard is not None:
            _record_guard_skip(guard, cid)
            continue

        level = _card_level(card)
        parent_cid = _card_parent_cid(card)

        if level in _PROTECTED_LEVELS:
            if level == "L0" and cid in superseded_l0_cids:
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
            if level == "L1" and live_state in _NON_RUNNING_CONFIRMED_STATES and latest_active_l0_cid:
                card_ts = _card_effective_ts(card, card_paths_by_cid.get(cid)) or 0.0
                parent_is_superseded = bool(parent_cid and parent_cid in retired_cids)
                older_than_running_l0 = bool(
                    running_l0_cids
                    and parent_cid
                    and parent_cid not in running_l0_cids
                    and card_ts < latest_active_l0_ts
                )
                if parent_is_superseded or older_than_running_l0:
                    seen_candidates.add(cid)
                    retired_cids.add(cid)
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
            skipped_protected += 1
            continue

        parent_retired = bool(parent_cid and parent_cid in retired_cids)
        self_terminal = (
            bool(card.get("retired"))
            or has_done
            or _card_title(card).startswith("[SHIFT-ENDED]")
        )
        if parent_retired or self_terminal:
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
        # whose live run_state is confirmed IDLE and older than grace window.
        if live_state == "IDLE":
            silence = _card_silence_age_sec(card, card_paths_by_cid.get(cid), now_ts, dirs=dirs)
            age_minutes = silence / 60.0 if silence is not None else None
            if age_minutes is not None and age_minutes >= max(0.0, float(stale_zombie_minutes)):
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
            org_bus,
            repo_root=repo_root,
            known_cids=known_cids,
            skipped_running=skipped_running,
            skipped_unknown=skipped_unknown,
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
            "skipped_idle_grace": skipped_idle_grace,
            "skipped_recheck": skipped_recheck,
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

    for cand in candidates:
        cid = cand["conversation_id"]
        if not callable(apply_pin):
            errors.append({"conversation_id": cid, "error": "_apply_conversation_pin unavailable"})
            continue

        cat = cand.get("category", "orphan")
        # A state RPC can block while the slot is rebound, a DONE is withdrawn,
        # or a new card is published. Read the filesystem *after* it returns.
        fresh_state = _query_single_live_state(org_bus, cid)
        card_path = card_paths_by_cid.get(cid)
        conflicts: set[str] = set()
        fresh_paths = _index_card_paths(dirs, conflicts=conflicts)
        if cid in conflicts or fresh_paths.get(cid) != card_path:
            skipped_recheck.append(cid)
            continue
        if cat == "workspace_orphan":
            if cid in fresh_paths:
                skipped_recheck.append(cid)
                continue
            fresh_card = cand
        else:
            try:
                fresh_card = json.loads(card_path.read_text(encoding="utf-8-sig")) if card_path else None
            except (OSError, ValueError):
                fresh_card = None
            if not isinstance(fresh_card, dict) or fresh_card != cards_by_cid.get(cid):
                skipped_recheck.append(cid)
                continue
        parent_cid = _card_parent_cid(fresh_card)
        parent_path = fresh_paths.get(parent_cid)
        if parent_cid in conflicts or (parent_path is None and parent_cid in card_paths_by_cid):
            skipped_recheck.append(cid)
            continue
        fresh_parent = None
        if parent_path:
            try:
                fresh_parent = json.loads(parent_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                fresh_parent = None
            if not isinstance(fresh_parent, dict) or _card_cid(fresh_parent) != parent_cid:
                skipped_recheck.append(cid)
                continue
            if cand["reason"] == "parent_retired" and not _is_terminal_card(fresh_parent):
                skipped_recheck.append(cid)
                continue
        try:
            fresh_epochs = _load_bus_directory_rebound_epochs(dirs, repo_root=repo_root, strict=True)
        except (OSError, ValueError, RecursionError) as exc:
            skipped_recheck.append(cid)
            errors.append({"conversation_id": cid, "error": f"cannot verify rotation: {exc}"})
            continue
        fresh_has_done = _done_sentinel_exists(fresh_card)
        guard = _evaluate_antireap_protection(
            fresh_card,
            live_state=fresh_state,
            has_done=fresh_has_done,
            card_path=card_path,
            rebound_epochs=fresh_epochs,
            now_ts=time.time(),
            parent_card=fresh_parent,
            dirs=dirs,
        )
        if guard is not None:
            skipped_recheck.append(cid)
            _record_guard_skip(guard, cid)
            continue
        if cand["reason"] in ("superseded_l0_shift", "superseded_l1_shift") and not _revalidate_superseded_shift(
            cand,
            fresh_card,
            card_path,
            fresh_parent,
            parent_path,
            fresh_paths=fresh_paths,
            org_bus=org_bus,
        ):
            skipped_recheck.append(cid)
            continue
        if cand["reason"] == "terminal_card" and not (
            fresh_has_done or fresh_card.get("retired") or _card_title(fresh_card).startswith("[SHIFT-ENDED]")
        ):
            skipped_recheck.append(cid)
            continue
        if cat == "zombie":
            silence = _card_silence_age_sec(fresh_card, card_path, time.time(), dirs=dirs)
            if fresh_state != "IDLE" or silence is None or silence < max(0.0, float(stale_zombie_minutes)) * 60:
                skipped_recheck.append(cid)
                continue

        try:
            apply_pin(cid, pinned=False, archived=True)
            reaped.append(cand)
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
        "skipped_idle_grace": skipped_idle_grace,
        "skipped_recheck": skipped_recheck,
        "cards_stamped": cards_stamped,
        "skipped_manifests": skipped_manifests,
        "would_prune_cards": would_prune_cards,
        "pruned_cards": pruned_cards,
        "errors": errors,
    }


def _is_l0_superseded_live(
    target_l0_cid: str,
    target_l0_ts: float,
    *,
    fresh_paths: dict[str, pathlib.Path],
    org_bus: Any,
    exclude_cid: str = "",
) -> bool:
    """Revalidate whether `target_l0_cid` is currently superseded by a newer or RUNNING L0."""
    target_state = _query_single_live_state(org_bus, target_l0_cid)
    if target_state not in _NON_RUNNING_CONFIRMED_STATES:
        return False
    for other_cid, other_path in fresh_paths.items():
        if not other_cid or other_cid == target_l0_cid or other_cid == exclude_cid:
            continue
        try:
            other_card = json.loads(other_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(other_card, dict) or bool(other_card.get("archived")):
            continue
        if _card_level(other_card) != "L0":
            continue
        other_state = _query_single_live_state(org_bus, other_cid)
        if other_state == "RUNNING":
            return True
        if not _is_terminal_card(other_card):
            other_ts = _card_effective_ts(other_card, other_path) or 0.0
            if other_ts > target_l0_ts:
                return True
    return False


def _revalidate_superseded_shift(
    cand: dict[str, Any],
    fresh_card: dict[str, Any],
    card_path: pathlib.Path | None,
    fresh_parent: dict[str, Any] | None,
    parent_path: pathlib.Path | None,
    *,
    fresh_paths: dict[str, pathlib.Path],
    org_bus: Any,
) -> bool:
    """Fail-closed revalidation of L0/L1 supersession predicate right before archive."""
    reason = str(cand.get("reason") or "")
    cid = _card_cid(fresh_card)
    if reason == "superseded_l0_shift":
        my_ts = _card_effective_ts(fresh_card, card_path) or 0.0
        return _is_l0_superseded_live(cid, my_ts, fresh_paths=fresh_paths, org_bus=org_bus)
    if reason == "superseded_l1_shift":
        parent_cid = _card_parent_cid(fresh_card)
        if not parent_cid or fresh_parent is None:
            return False
        if _is_terminal_card(fresh_parent):
            return True
        parent_state = _query_single_live_state(org_bus, parent_cid)
        if parent_state not in _NON_RUNNING_CONFIRMED_STATES:
            return False
        parent_ts = _card_effective_ts(fresh_parent, parent_path) or 0.0
        if _card_level(fresh_parent) == "L0":
            return _is_l0_superseded_live(
                parent_cid, parent_ts, fresh_paths=fresh_paths, org_bus=org_bus, exclude_cid=cid
            )
        # Non-L0 parent must still be superseded by a RUNNING L0 strictly newer than this L1.
        my_ts = _card_effective_ts(fresh_card, card_path) or 0.0
        for other_cid, other_path in fresh_paths.items():
            if not other_cid or other_cid == cid or other_cid == parent_cid:
                continue
            try:
                other_card = json.loads(other_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(other_card, dict) or bool(other_card.get("archived")):
                continue
            if _card_level(other_card) != "L0":
                continue
            other_state = _query_single_live_state(org_bus, other_cid)
            if other_state == "RUNNING":
                other_ts = _card_effective_ts(other_card, other_path) or 0.0
                if other_ts > my_ts:
                    return True
        return False
    return True


def _cmd_reap_orphans(args: Any) -> int:
    result = sweep_orphans(
        shifts_dir=getattr(args, "shifts_dir", ""),
        repo_root=getattr(args, "repo_root", ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        max_age_hours=float(getattr(args, "max_age_hours", 24.0)),
        stale_zombie_minutes=float(getattr(args, "stale_zombie_minutes", 30.0)),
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
        default=30.0,
        help="Grace window in minutes before confirmed IDLE non-L0/L1 cards without DONE.json are reaped as zombies",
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
