"""Cellular registration and lean anti-reap orphan sweeper for `reap-orphans`."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import math
import os
import pathlib
import shutil
import stat
import subprocess
import threading
import time
from typing import Any, NamedTuple
from urllib.parse import unquote, urlparse

from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus.self_cleaning_lease import _atomic_write_json as _scl_atomic_write_json, _utc_now_iso
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_logger = logging.getLogger(__name__)

_SKIP_PCP_SUBDIRS = frozenset({"archive", "archived", "active"})
_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
_DONE_STATUSES = frozenset({"completed", "partial", "completed_partial", "blocked", "blocked_partial", "failed", "cancelled", "done", "handoff_requested"})
_PROTECTED_LEVELS = frozenset({"L0", "L1"})
_NON_RUNNING_CONFIRMED_STATES = frozenset({"IDLE", "ERROR", "ARCHIVED"})
_DEFAULT_SHIFT_ROTATION_GRACE_SECONDS = 900.0
_ROTATION_GRACE_SECONDS = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS
_DEFAULT_STALE_ZOMBIE_MINUTES = 120.0
_DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES = 60.0
_PROTECTED_COS_ROLES = frozenset({"chief_of_staff", "cos"})
_IDLE_COORD_SNIPER_GRACE_SECONDS = 7200.0
_COORD_SNIPER_LEVELS = frozenset({"L0", "L1", "L2"})
_COORD_SNIPER_ROLE_MARKERS = ("coord", "lead", "orchestrator", "sniper")
_ROTATION_TS_FIELDS = ("parent_rotated_epoch", "parent_rotated_at", "parent_rotated_utc", "parent_rebound_epoch", "parent_rebound_at_utc", "rotated_epoch", "rotated_at", "rotated_utc", "rebound_epoch", "rebound_at_utc")
_WORKSPACE_ORPHAN_TITLE_MARKERS = ("## Level Contract", "[Sniper]", "[SHIFT-ENDED]")
_TIMESTAMP_FIELDS = ("retired_utc", "archived_utc", "completed_utc", "updated_utc", "launch_utc", "created_utc", "timestamp")
_ACTIVITY_TS_FIELDS = ("last_activity_epoch", "last_activity_utc", "last_activity_at", "lastActivityTime", "updateTime", "lastModifiedTime", "updated_utc", "timestamp")
_SHIFT_CARD_CACHE_LOCK = threading.Lock()
_SHIFT_CARD_CACHE: dict[str, _CachedShiftCard] = {}


class _CachedShiftCard(NamedTuple):
    mtime_ns: int; size: int; path: pathlib.Path; data: dict[str, Any]; cid: str  # noqa: E702


class _LiveState(NamedTuple):
    run_state: str = "UNKNOWN"; pinned: bool = False; activity: float = 0.0  # noqa: E702


def _cache_key(path: pathlib.Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def clear_shift_card_cache() -> None:
    """Clear the in-process shift card parse cache (used by tests)."""
    with _SHIFT_CARD_CACHE_LOCK:
        _SHIFT_CARD_CACHE.clear()


def _read_json(path: pathlib.Path | str) -> dict[str, Any] | None:
    try:
        raw = pathlib.Path(path).read_bytes()
        return d if isinstance(d := json.loads(raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw), dict) else None
    except (OSError, ValueError):
        return None


def validate_exact_pid(raw: Any) -> int | None:
    """Return a positive exact integer PID, rejecting bools, floats, wildcards, and non-numeric values."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text and text.isascii() and text.isdecimal():
            pid = int(text)
            return pid if pid > 0 else None
    return None


def _is_symlink_or_reparse(path: pathlib.Path) -> bool:
    try:
        if os.path.islink(path):
            return True
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


def _card_cid(card: dict[str, Any]) -> str:
    return str(card.get("conversation_id") or card.get("cid") or "").strip()


def _card_level(card: dict[str, Any]) -> str:
    return str(card.get("level") or "").strip().upper()


def _card_title(card: dict[str, Any]) -> str:
    return str(card.get("title") or "").strip()


def card_worktree(card: Mapping[str, Any]) -> str:
    """Resolve the PCP workspace first, then older card spellings."""
    return next((v for k in ("workspace_root", "worktree", "worktree_path", "cwd") if (v := str(card.get(k) or "").strip())), "")


def card_issue(card: Mapping[str, Any]) -> int | None:
    """PCP writes ticket_issue as a string, sometimes prefixed by #."""
    for k in ("ticket_issue", "issue", "issue_number", "github_issue"):
        if (v := str(card.get(k) or "").strip().removeprefix("#")).isdecimal() and int(v) > 0:
            return int(v)
    return None


def _read_cached_card(raw_path: str, mtime_ns: int, size: int) -> _CachedShiftCard | None:
    key = _cache_key(raw_path)
    with _SHIFT_CARD_CACHE_LOCK:
        if (cached := _SHIFT_CARD_CACHE.get(key)) is not None and cached.mtime_ns == mtime_ns and cached.size == size:
            return cached
    if (data := _read_json(raw_path)) is None:
        return None
    entry = _CachedShiftCard(mtime_ns, size, pathlib.Path(raw_path), data, _card_cid(data))
    with _SHIFT_CARD_CACHE_LOCK:
        _SHIFT_CARD_CACHE[key] = entry
    return entry


def _iter_scandir_cards(dirs: list[pathlib.Path], *, include_pcp_subdirs: bool = True) -> list[_CachedShiftCard]:
    cards, seen = [], set()
    for d in dirs:
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        pcp_paths: list[str] = []
        for e in entries:
            try:
                if e.is_file(follow_symlinks=False):
                    low = e.name.lower()
                    if low.endswith(".json") and low != "manifest.json" and not low.endswith("_manifest.json") and (key := _cache_key(e.path)) not in seen:
                        seen.add(key)
                        st = e.stat(follow_symlinks=False)
                        if c := _read_cached_card(e.path, st.st_mtime_ns, st.st_size):
                            cards.append(c)
                elif include_pcp_subdirs and e.is_dir(follow_symlinks=False) and not e.name.startswith(".") and e.name.lower() not in _SKIP_PCP_SUBDIRS:
                    pcp_paths.append(os.path.join(e.path, "pcp_card.json"))
            except OSError:
                continue
        for p in pcp_paths:
            try:
                st = os.stat(p, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and (key := _cache_key(p)) not in seen:
                    seen.add(key)
                    if c := _read_cached_card(p, st.st_mtime_ns, st.st_size):
                        cards.append(c)
            except OSError:
                continue
    return cards


def _scan_shift_cards(dirs: list[pathlib.Path], *, conflicts: set[str] | None = None) -> tuple[list[dict[str, Any]], dict[str, pathlib.Path], dict[str, int | None]]:
    cards, mapping, mtimes, by_cid = [], {}, {}, {}
    for e in _iter_scandir_cards(dirs, include_pcp_subdirs=True):
        cards.append(e.data)
        if not e.cid:
            continue
        if e.cid in mapping:
            if conflicts is not None and mapping[e.cid] != e.path and e.data != by_cid.get(e.cid):
                conflicts.add(e.cid)
        else:
            mapping[e.cid], mtimes[e.cid], by_cid[e.cid] = e.path, e.mtime_ns, e.data
    return cards, mapping, mtimes


def _emit_bus_decision_effect(
    *, action: str, consumer_id: str, activation_mechanism: str, before: Any, after: Any,
    receipt_id: str, effective: bool = True, ops_dir: pathlib.Path | str | None = None, detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
        organ_id = "fractalpus.bus.reap_orphans"
        return record_organ_activation(
            organ_id, phase=f"bus:{action}", invoked=True, effective=bool(effective), provenance="live_execution",
            decision_contract={"schema_version": "DecisionContractV1", "producer_id": organ_id, "identified_consumer": consumer_id, "activation_mechanism": activation_mechanism, "default_on": True},
            decision_effect={"schema_version": "DecisionEffectV1", "producer_id": organ_id, "claimed_state": "EFFECTIVE" if effective else "INVOKED", "provenance": "live_execution", "crash_count": 0 if effective else 1, "behavioral_delta": {"changed": bool(effective), "before": str(before), "after": str(after), "receipt_id": str(receipt_id)}},
            detail={"action": action, **(detail or {})}, ops_dir=None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir,
        )
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("reap_orphans decision effect emission failed: %s", exc)
        return None


def _done_sentinel_exists(card: dict[str, Any]) -> bool:
    """Reject incomplete writes and receipts for a previous occupant of the slot."""
    if not (raw := str(card.get("done_sentinel") or "").strip()):
        return False
    p = pathlib.Path(raw)
    if _is_symlink_or_reparse(p) or not p.is_file() or not (done := _read_json(p)):
        return False
    return str(done.get("status") or "").strip().lower() in _DONE_STATUSES and _card_cid(done) == _card_cid(card) and (done.get("slot") or "") == (card.get("slot") or "")


def _normalize_ws_path(raw: str) -> str:
    if not (text := str(raw or "").strip()):
        return ""
    if text.lower().startswith("file://"):
        text = unquote(urlparse(text).path or "")
        text = text[1:] if len(text) >= 3 and text[0] == "/" and text[2] == ":" else text
    try:
        norm = str(pathlib.Path(text).resolve())
    except Exception:
        norm = text
    norm = norm.replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def _conv_matches_workspace(conv: dict[str, Any], target_ws_norm: str, target_project_name: str) -> bool:
    if not target_ws_norm:
        return False
    containers = [c for c in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")) if isinstance(c, dict)]
    cands = [v for c in containers for k in ("workspaceRoot", "workspace_root", "workspace", "workspaceUri", "workspace_uri", "cwd", "repoRoot", "repo_root") if isinstance(v := c.get(k), str) and v.strip()]
    for c in containers:
        for lk in ("workspaces", "workspaceUris", "workspace_uris", "workspaceRoots"):
            for item in (c.get(lk) if isinstance(c.get(lk), list) else ()):
                if isinstance(item, str) and item.strip():
                    cands.append(item)
                elif isinstance(item, dict):
                    cands.extend(v for sk in ("uri", "path", "root", "workspaceRoot", "workspaceUri") if isinstance(v := item.get(sk), str) and v.strip())
    if cands:
        return any(_normalize_ws_path(c) == target_ws_norm for c in cands)
    return bool(target_project_name and any(str(c.get("projectId") or c.get("project_id") or "").strip().lower() == target_project_name.lower() for c in containers[:3]))


def _parse_epoch_value(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            v = float(raw)
            return v if math.isfinite(v) and v > 0.0 else None
        except OverflowError:
            return None
    if not isinstance(raw, str) or not (text := raw.strip()):
        return None
    try:
        num = float(text)
        return num if math.isfinite(num) and num > 0.0 else None
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
        ts = (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()
        return ts if math.isfinite(ts) and ts > 0.0 else None
    except (OSError, OverflowError, ValueError):
        return None


def _card_ts(card: dict[str, Any], path: pathlib.Path | None) -> float | None:
    for f in _TIMESTAMP_FIELDS:
        if isinstance(card.get(f), str) and (ts := _parse_epoch_value(card[f])) is not None:
            return ts
    try:
        return path.stat().st_mtime if path is not None else None
    except OSError:
        return None


def _load_bus_directory_rebound_epochs(dirs: list[pathlib.Path], *, repo_root: str = "", strict: bool = False) -> dict[str, float]:
    """Load authoritative rebound_at_utc epochs from non-symlinked bus_directory.json files."""
    seen, cands, epochs = set(), [], {}
    for p in [*(d.parent / "bus_directory.json" if d.name == "shifts" else d.parent / ".ops" / "bus_directory.json" for d in dirs), *([pathlib.Path(repo_root) / ".ops" / "bus_directory.json"] if repo_root else [])]:
        if (k := _cache_key(p)) not in seen:
            seen.add(k)
            cands.append(p)
    for cand in cands:
        try:
            try:
                cand.lstat()
            except FileNotFoundError:
                continue
            if _is_symlink_or_reparse(cand.parent) or _is_symlink_or_reparse(cand) or not cand.is_file():
                raise ValueError(f"unsafe bus directory: {cand}")
            data = json.loads(cand.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or any(k in data and not isinstance(data[k], dict) for k in ("entries", "roles")):
                raise ValueError(f"invalid bus directory: {cand}")
        except (OSError, ValueError, RecursionError):
            if strict:
                raise
            continue
        pairs = [(str(ek), ev) for ck in ("entries", "roles") if isinstance(data.get(ck), dict) for ek, ev in data[ck].items() if isinstance(ev, dict)]
        pairs.extend((str(ek), ev) for ek, ev in data.items() if ek not in {"entries", "roles", "topics"} and isinstance(ev, dict) and any(k in ev for k in ("rebound_at_utc", "conversation_id", "cid")))
        for ek, entry in pairs:
            if (ts := _parse_epoch_value(entry.get("rebound_at_utc"))) is None:
                continue
            for raw_k in (ek, entry.get("role_key"), entry.get("conversation_id") or entry.get("cid"), *(entry.get("previous_cids") if isinstance(entry.get("previous_cids"), list) else ())):
                if (ck := str(raw_k or "").strip()) and (ck not in epochs or ts > epochs[ck]):
                    epochs[ck] = ts
    return epochs


def _card_silence_age_sec(card: dict[str, Any], card_path: pathlib.Path | None, now_ts: float, *, dirs: list[pathlib.Path] | None = None) -> float | None:
    vals = [ts for f in _ACTIVITY_TS_FIELDS if (ts := _parse_epoch_value(card.get(f))) is not None]
    paths = [pathlib.Path(str(card[k]).strip()) for k in ("transcript_path", "transcript", "wal_path", "state_path") if str(card.get(k) or "").strip()]
    if cid := _card_cid(card):
        for d in dirs or ():
            paths.extend((d / cid / "transcript.jsonl", d / cid / "wal.jsonl", d / cid / "state.json"))
        bdir_raw = str(card.get("brain_dir") or os.environ.get("FRACTALPUS_BRAIN_DIR") or os.environ.get("ANTIGRAVITY_BRAIN_DIR") or "").strip()
        bdir = pathlib.Path(bdir_raw) if bdir_raw else (pathlib.Path.home() / ".gemini" / "antigravity" / "brain")
        paths.extend((bdir / cid / ".system_generated" / "logs" / "transcript.jsonl", bdir / cid / "transcript.jsonl", bdir / cid / "scratch" / ".fractalpus_shift_state.json"))
    for p in paths:
        try:
            if not _is_symlink_or_reparse(p) and p.is_file() and math.isfinite(mt := p.stat().st_mtime) and mt > 0.0:
                vals.append(mt)
        except OSError:
            continue
    explicit: float | None = None
    if (raw_s := card.get("silence_age_sec")) is not None and not isinstance(raw_s, bool):
        try:
            explicit = v if math.isfinite(v := float(raw_s)) else None
        except (TypeError, ValueError, OverflowError):
            pass
    if vals:
        act_s = max(0.0, now_ts - max(vals))
        return min(explicit, act_s) if explicit is not None else act_s
    return explicit if explicit is not None else (max(0.0, now_ts - cts) if (cts := _card_ts(card, card_path)) is not None else None)


def _find_hook_policy_s0_binary(repo_root: str = "") -> pathlib.Path | None:
    """Locate the native ``hook_policy_s0`` binary, or return ``None`` for Python fallback."""
    env_raw = str(os.environ.get("FRACTALPUS_HOOK_POLICY_S0_BIN") or "").strip()
    if env_raw:
        if env_raw.lower() in {"0", "none", "disabled"}:
            return None
        cand = pathlib.Path(env_raw)
        return cand if cand.is_file() else None

    exe_name = "hook_policy_s0.exe" if os.name == "nt" else "hook_policy_s0"
    roots: list[pathlib.Path] = []
    if repo_root:
        roots.append(pathlib.Path(repo_root))
    pkg_repo_root = pathlib.Path(__file__).resolve().parents[2]
    if pkg_repo_root not in roots:
        roots.append(pkg_repo_root)

    rel_candidates = (
        pathlib.Path("fractalpus-native") / "hook_policy_s0" / exe_name,
        pathlib.Path("fractalpus-native") / "hook_policy_s0" / "target" / "release" / exe_name,
        pathlib.Path("fractalpus-native") / "hook_policy_s0" / "target" / "debug" / exe_name,
        pathlib.Path("fractalpus-native") / "hook_policy_s0" / "target" / exe_name,
    )
    for root in roots:
        for rel in rel_candidates:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


_UNSET: Any = object()


def _list_active_worktrees(repo_root: str) -> set[str] | None:
    """Run ``git worktree list --porcelain`` once and return normalized paths, or ``None`` on error."""
    if not repo_root:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        listed: set[str] = set()
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                norm = _normalize_ws_path(line[len("worktree "):].strip())
                if norm:
                    listed.add(norm)
        return listed
    except (OSError, subprocess.SubprocessError):
        return None


def _is_active_worktree(
    card: Mapping[str, Any],
    *,
    repo_root: str = "",
    active_worktrees: Any = _UNSET,
) -> bool:
    """Return True if *card* points to an active registered git worktree ([scar-03ad243f92ec])."""
    raw_wt = card_worktree(card)
    if not raw_wt:
        return False
    wt_norm = _normalize_ws_path(raw_wt)
    if not wt_norm:
        return False
    wt_path = pathlib.Path(raw_wt)
    try:
        if _is_symlink_or_reparse(wt_path):
            return True
        if not wt_path.is_dir() or not (wt_path / ".git").exists():
            return False
    except OSError:
        return True
    listed = _list_active_worktrees(repo_root or raw_wt) if active_worktrees is _UNSET else active_worktrees
    if listed is None:
        return True
    return wt_norm in listed


def evaluate_orphan_reap_s0(
    payload: Mapping[str, Any],
    *,
    repo_root: str = "",
) -> dict[str, Any]:
    """Evaluate orphan-reap eligibility via native ``hook_policy_s0`` or Python fallback."""
    t0 = time.perf_counter()
    active_wt = bool(payload.get("active_worktree", False))
    bin_path = _find_hook_policy_s0_binary(repo_root=repo_root)
    if bin_path is not None:
        try:
            proc = subprocess.run(
                [str(bin_path), "orphan-reap-eval"],
                **windows_silent_subprocess_kwargs(),
                input=json.dumps(dict(payload)),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if isinstance(data, Mapping) and isinstance(data.get("eligible"), bool):
                    return {
                        "ok": True,
                        "engine": "blood_s0",
                        "eligible": bool(data["eligible"]) and not active_wt,
                        "skip_reason": "active_worktree" if active_wt else str(data.get("skip_reason") or ""),
                        "active_worktree_preserved": bool(data.get("active_worktree_preserved", active_wt)) or active_wt,
                        "latency_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
                    }
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    live_state = str(payload.get("live_state") or "").strip().upper().removeprefix("RUN_STATE_").strip()
    active_wt_preserved = active_wt or bool(payload.get("worktree_dirty_or_recent", False))
    role = str(payload.get("role") or "").strip().lower()
    level = str(payload.get("level") or "").strip().upper()
    title = str(payload.get("title") or "").strip()
    is_protected_cos = (
        role in _PROTECTED_COS_ROLES
        or any(
            (v := str(payload.get(f) or "").strip().lower())
            and (v.startswith(("@cos", "cos-")) or "@cos-" in v or "chief_of_staff" in v)
            for f in ("slot", "handle", "name", "title")
        )
    )
    rot_epoch = _parse_epoch_value(payload.get("rotation_epoch")) or 0.0
    now_epoch = _parse_epoch_value(payload.get("now_epoch")) or 0.0
    raw_rot_grace = payload.get("rotation_grace_seconds")
    try:
        rot_grace = float(raw_rot_grace) if raw_rot_grace is not None and not isinstance(raw_rot_grace, bool) else _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS
    except (TypeError, ValueError):
        rot_grace = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS
    if not math.isfinite(rot_grace) or rot_grace < 0.0:
        rot_grace = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS
    raw_idle_grace = payload.get("idle_grace_seconds")
    try:
        idle_grace = float(raw_idle_grace) if raw_idle_grace is not None and not isinstance(raw_idle_grace, bool) else _IDLE_COORD_SNIPER_GRACE_SECONDS
    except (TypeError, ValueError):
        idle_grace = _IDLE_COORD_SNIPER_GRACE_SECONDS
    if not math.isfinite(idle_grace) or idle_grace < 0.0:
        idle_grace = _IDLE_COORD_SNIPER_GRACE_SECONDS
    raw_sil = payload.get("silence_age_seconds")
    try:
        silence_age = float(raw_sil) if raw_sil is not None and not isinstance(raw_sil, bool) else -1.0
    except (TypeError, ValueError):
        silence_age = -1.0
    if not math.isfinite(silence_age):
        silence_age = -1.0
    is_coord_sniper = (
        level in _COORD_SNIPER_LEVELS
        or payload.get("category") == "workspace_orphan"
        or payload.get("sniper") is True
        or payload.get("is_sniper") is True
        or "[sniper]" in title.lower()
        or any(m in role for m in _COORD_SNIPER_ROLE_MARKERS)
    )

    if live_state == "RUNNING":
        skip_reason = "running"
    elif live_state not in _NON_RUNNING_CONFIRMED_STATES:
        skip_reason = "unknown"
    elif active_wt_preserved:
        skip_reason = "active_worktree"
    elif payload.get("pinned") or payload.get("protected"):
        skip_reason = "protected"
    elif is_protected_cos:
        skip_reason = "protected_cos"
    elif rot_epoch > 0.0 and now_epoch >= rot_epoch and (now_epoch - rot_epoch) < rot_grace:
        skip_reason = "rotation_grace"
    elif (
        live_state == "IDLE"
        and is_coord_sniper
        and not payload.get("has_done")
        and payload.get("retired") is not True
        and not title.startswith("[SHIFT-ENDED]")
        and (silence_age < 0.0 or silence_age < idle_grace)
    ):
        skip_reason = "idle_grace"
    else:
        skip_reason = "eligible"
    return {
        "ok": True,
        "engine": "python_fallback",
        "eligible": skip_reason == "eligible",
        "skip_reason": skip_reason,
        "active_worktree_preserved": active_wt_preserved,
        "latency_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
    }


def _is_pid_alive_safe(pid: int) -> bool:
    """Best-effort OS process liveness probe for an exact positive PID."""
    if os.name == "nt":
        try:
            from fractalpus.autopilot.cross_os_proc import is_pid_alive

            return bool(is_pid_alive(pid))
        except (ImportError, OSError, ValueError, RuntimeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _has_live_background_task(
    card: Mapping[str, Any],
    *,
    dirs: list[pathlib.Path] | None = None,
    repo_root: str = "",
    now_ts: float | None = None,
    active_log_grace_seconds: float = 600.0,
) -> str | None:
    """Return a skip reason if an IDLE child still has a live background task, log, PID, or hardware lease."""
    now = float(now_ts) if now_ts is not None else time.time()
    cid = _card_cid(dict(card)) if isinstance(card, Mapping) else ""

    # 1. Explicit task state on card
    for key in ("background_tasks", "active_tasks", "tasks"):
        tasks = card.get(key)
        if not isinstance(tasks, list):
            continue
        for item in tasks:
            if not isinstance(item, Mapping):
                continue
            st = str(item.get("status") or item.get("state") or "").strip().upper().removeprefix("TASK_STATE_")
            if st in {"RUNNING", "IN_PROGRESS", "ACTIVE", "PENDING"}:
                return "live_background_task"

    # 2. Explicit live PID on card or nested task entries
    for key in ("background_pid", "task_pid", "active_pid", "pid"):
        if (pid := validate_exact_pid(card.get(key))) is not None and _is_pid_alive_safe(pid):
            return "live_task_pid"

    # 3. Active task log files
    log_paths: list[pathlib.Path] = []
    for key in ("active_log", "task_log", "log_path", "background_log"):
        raw = str(card.get(key) or "").strip()
        if raw:
            log_paths.append(pathlib.Path(raw))
    for lp in log_paths:
        try:
            if not _is_symlink_or_reparse(lp) and lp.is_file():
                if (now - lp.stat().st_mtime) < max(0.0, active_log_grace_seconds):
                    return "active_task_log"
        except OSError:
            continue

    # 4. Active hardware leases on card or in .ops/leases/*.json
    raw_leases = card.get("hardware_leases") or card.get("active_leases")
    if isinstance(raw_leases, list) and any(bool(item) for item in raw_leases):
        return "active_hardware_lease"
    if cid:
        ops_dirs: list[pathlib.Path] = []
        if repo_root:
            ops_dirs.append(pathlib.Path(repo_root) / ".ops")
        for d in dirs or ():
            parent = d.parent if d.name == "active" else d
            if parent.name == "shifts" and parent.parent not in ops_dirs:
                ops_dirs.append(parent.parent)
        for ops_dir in ops_dirs:
            leases_dir = ops_dir / "leases"
            if not leases_dir.is_dir():
                continue
            try:
                for lp in leases_dir.glob("*.json"):
                    data = _read_json(lp)
                    if not isinstance(data, dict):
                        continue
                    holder = str(data.get("owner_cid") or data.get("conversation_id") or data.get("cid") or data.get("holder") or "").strip()
                    if holder != cid:
                        continue
                    exp = _parse_epoch_value(data.get("expires_at") or data.get("expires_epoch"))
                    if exp is None or exp > now:
                        return "active_hardware_lease"
            except OSError:
                continue

    return None


def _release_stuck_leases(
    cid: str,
    *,
    repo_root: str = "",
    dirs: list[pathlib.Path] | None = None,
) -> list[str]:
    """Release any stuck lease files held by a reaped child conversation."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    released: list[str] = []
    ops_dirs: list[pathlib.Path] = []
    if repo_root:
        ops_dirs.append(pathlib.Path(repo_root) / ".ops")
    for d in dirs or ():
        parent = d.parent if d.name == "active" else d
        if parent.name == "shifts" and parent.parent not in ops_dirs:
            ops_dirs.append(parent.parent)
    for ops_dir in ops_dirs:
        leases_dir = ops_dir / "leases"
        if not leases_dir.is_dir():
            continue
        try:
            for lp in sorted(leases_dir.glob("*.json")):
                data = _read_json(lp)
                if not isinstance(data, dict):
                    continue
                holder = str(data.get("owner_cid") or data.get("conversation_id") or data.get("cid") or data.get("holder") or "").strip()
                if holder != clean_cid:
                    continue
                try:
                    lp.unlink(missing_ok=True)
                    released.append(str(lp))
                except OSError:
                    continue
        except OSError:
            continue
    return released


def _notify_child_reaped_unexpectedly(
    card: Mapping[str, Any],
    *,
    reason: str,
    cards_by_cid: Mapping[str, dict[str, Any]] | None = None,
    released_leases: list[str] | None = None,
    org_bus: Any = None,
) -> list[str]:
    """Push a high-priority [CHILD_REAPED_UNEXPECTEDLY] wakeup to BOTH parent L1 and L0."""
    cid = _card_cid(dict(card)) if isinstance(card, Mapping) else ""
    targets: list[str] = []
    for key in ("parent_l1_cid", "l1_cid", "parent_conversation_id", "parent_cid", "l0_cid", "official_l0_cid"):
        val = str(card.get(key) or "").strip()
        if val and val != cid and val not in targets:
            targets.append(val)
    if cards_by_cid:
        parent_cid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        if parent_cid and parent_cid in cards_by_cid:
            pcard = cards_by_cid[parent_cid]
            gp_cid = str(pcard.get("parent_conversation_id") or pcard.get("parent_cid") or "").strip()
            if gp_cid and gp_cid != cid and gp_cid not in targets:
                targets.append(gp_cid)
        for other_cid, other_card in cards_by_cid.items():
            if other_cid == cid or _is_terminal(other_card):
                continue
            lvl = _card_level(other_card)
            if lvl in {"L0", "L1"} and other_cid not in targets:
                targets.append(other_cid)

    if not targets:
        return []

    msg = (
        f"[CHILD_REAPED_UNEXPECTEDLY] Child conversation {cid} "
        f"(level={_card_level(dict(card)) or 'UNKNOWN'}, slot={card.get('slot') or ''}) "
        f"was reaped without DONE.json (reason={reason}, released_leases={len(released_leases or [])})."
    )
    notified: list[str] = []
    send_fn = getattr(org_bus, "send_message", None)
    call_cs = getattr(org_bus, "call_cs", None)
    for recipient in targets:
        try:
            if callable(send_fn):
                send_fn(recipient, msg)
                notified.append(recipient)
            elif callable(call_cs):
                call_cs("SendMessage", {"recipient": recipient, "message": msg, "priority": "high"})
                notified.append(recipient)
        except Exception:
            continue
    return notified


def _evaluate_antireap(
    card: dict[str, Any], *, live_state: str, has_done: bool, card_path: pathlib.Path | None,
    rebound_epochs: dict[str, float], now_ts: float, parent_card: dict[str, Any] | None = None,
    dirs: list[pathlib.Path] | None = None, extra_activity_ts: float = 0.0,
    repo_root: str = "",
) -> str | None:
    ns = str(live_state or "").strip().upper().removeprefix("RUN_STATE_").strip()
    if ns == "RUNNING":
        return "running"
    if ns not in _NON_RUNNING_CONFIRMED_STATES:
        return "unknown"
    if ns == "IDLE" and not has_done:
        if (task_reason := _has_live_background_task(card, dirs=dirs, repo_root=repo_root, now_ts=now_ts)) is not None:
            return task_reason
    for src in (card, parent_card):
        if not src:
            continue
        keys = [_card_cid(src), str(src.get("parent_conversation_id") or src.get("parent_cid") or "").strip(), str(src.get("role_key") or "").strip(), str(src.get("role") or "").strip(), *(str(p or "").strip() for p in (src.get("previous_cids") if isinstance(src.get("previous_cids"), list) else ()))]
        rot_ts = max((*(ts for f in _ROTATION_TS_FIELDS if (ts := _parse_epoch_value(src.get(f))) is not None), *(rebound_epochs[k] for k in keys if k and k in rebound_epochs)), default=None)
        if rot_ts is not None and now_ts - rot_ts < _ROTATION_GRACE_SECONDS:
            return "rotation_grace"
    is_coord_sniper = _card_level(card) in _COORD_SNIPER_LEVELS or card.get("category") == "workspace_orphan" or card.get("sniper") is True or card.get("is_sniper") is True or str(card.get("delegation_mode") or "").strip().lower() == "direct_sniper" or "[sniper]" in _card_title(card).lower() or any(m in str(card.get("role") or "").strip().lower() for m in _COORD_SNIPER_ROLE_MARKERS)
    if ns == "IDLE" and is_coord_sniper and not has_done and card.get("retired") is not True and not _card_title(card).startswith("[SHIFT-ENDED]"):
        sil = _card_silence_age_sec(card, card_path, now_ts, dirs=dirs)
        if extra_activity_ts > 0.0:
            es = max(0.0, now_ts - extra_activity_ts)
            sil = es if sil is None else min(sil, es)
        if sil is None or sil < _IDLE_COORD_SNIPER_GRACE_SECONDS:
            return "idle_grace"
    return None


def _conv_state(conv: dict[str, Any]) -> _LiveState:
    ann, st = conv.get("annotations") or {}, conv.get("state") or {}
    if not isinstance(ann, dict) or not isinstance(st, dict):
        return _LiveState()
    sources = [s for s in (st, conv, conv.get("metadata") or {}) if isinstance(s, dict)]
    states = [ns for s in sources for k in ("runState", "run_state") if (ns := str(s.get(k) or "").strip().upper().removeprefix("RUN_STATE_").strip())]
    rs = "RUNNING" if "RUNNING" in states else (states[0] if states else "UNKNOWN")
    rs = "ARCHIVED" if rs != "RUNNING" and (ann.get("archived") or conv.get("archived")) else rs
    act = max((_parse_epoch_value(s.get(f)) or 0.0 for s in sources for f in ("lastActivityTime", "lastModifiedTime", "updateTime", "updatedAt", "updated_utc", "last_activity_epoch")), default=0.0)
    return _LiveState(rs, bool(ann.get("pinned") or conv.get("pinned")), act)


def _query_live_snap(org_bus: Any, cid: str) -> _LiveState:
    get_state, call_cs = getattr(org_bus, "get_conv_state", None), getattr(org_bus, "call_cs", None)
    if not callable(get_state) and not callable(call_cs):
        return _LiveState("")
    try:
        if callable(call_cs):
            timeout = getattr(org_bus, "_status_cs_timeout_s", None)
            d = call_cs("GetConversation", {"conversationId": cid}, **({"timeout": timeout()} if callable(timeout) else {}))
            c = d.get("conversation", d) if isinstance(d, dict) else {}
            return _conv_state(c) if isinstance(c, dict) else _LiveState("UNKNOWN")
        return _conv_state({"runState": get_state(cid)})
    except Exception as exc:
        return _LiveState(f"ERR({type(exc).__name__})")


def _fetch_live_states(org_bus: Any, cids: list[str]) -> dict[str, _LiveState]:
    unique = list(dict.fromkeys(c for c in cids if c))
    if not unique or (not callable(getattr(org_bus, "get_conv_state", None)) and not callable(getattr(org_bus, "call_cs", None))):
        return {}
    if callable(pf := getattr(org_bus, "parallel_fetch_status", None)) and len(unique) > 1:
        try:
            if out := {str(r.item): (r.value if getattr(r, "ok", False) and isinstance(getattr(r, "value", None), _LiveState) else _LiveState()) for r in pf(unique, lambda c: _query_live_snap(org_bus, c)) if getattr(r, "item", None)}:
                return out
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError) as exc:
            _logger.debug("parallel_fetch_status failed; falling back to sequential query: %s", exc)
    return {cid: _query_live_snap(org_bus, cid) for cid in unique}


def _stamp_card_archived_on_disk(cid: str, *, dirs: list[pathlib.Path], org_bus: Any, shifts_dir: str = "", repo_root: str = "", now_iso: str = "") -> list[str]:
    ts, stamped, seen = now_iso or _utc_now_iso(), [], set()
    if callable(stamper := getattr(org_bus, "_stamp_retired_shift_cards", None)):
        try:
            for p_str in stamper(cid, archived=True, shifts_dir=shifts_dir, repo_root=repo_root, now_utc=ts) or ():
                if (k := _cache_key(p_str)) not in seen:
                    seen.add(k)
                    stamped.append(str(p_str))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            _logger.debug("_stamp_retired_shift_cards failed for %s: %s", cid, exc)
    for e in _iter_scandir_cards(dirs, include_pcp_subdirs=True):
        if e.cid != cid:
            continue
        d = e.data
        if not (bool(d.get("retired")) and bool(d.get("archived")) and d.get("active") is False and str(d.get("status") or "").strip().lower() == "retired" and str(d.get("archived_utc") or "").strip()):
            try:
                _scl_atomic_write_json(e.path, {**d, "retired": True, "archived": True, "active": False, "status": "retired", "retired_utc": d.get("retired_utc") or ts, "archived_utc": ts, "updated_utc": ts})
                with _SHIFT_CARD_CACHE_LOCK:
                    _SHIFT_CARD_CACHE.pop(_cache_key(e.path), None)
            except Exception:
                continue
        if (k := _cache_key(e.path)) not in seen:
            seen.add(k)
            stamped.append(str(e.path))
    return stamped


def _resolve_shifts_dirs_list(org_bus: Any, *, shifts_dir: str = "", repo_root: str = "") -> list[pathlib.Path]:
    if callable(resolver := getattr(org_bus, "_resolve_shifts_dirs", None)):
        try:
            return [pathlib.Path(d) for d in (resolver(shifts_dir=shifts_dir, repo_root=repo_root) or [])]
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            _logger.debug("_resolve_shifts_dirs failed: %s", exc)
            return []
    return [pathlib.Path(shifts_dir)] if shifts_dir else ([pathlib.Path(repo_root) / ".ops" / "shifts"] if repo_root else [])


def _load_cards(org_bus: Any, *, shifts_dir: str = "", repo_root: str = "") -> list[dict[str, Any]]:
    if callable(loader := getattr(org_bus, "_load_shift_cards", None)):
        for kw in ({"shifts_dir": shifts_dir, "repo_root": repo_root}, {"repo_root": repo_root}):
            try:
                if isinstance(cards := loader(**kw), list):
                    return [c for c in cards if isinstance(c, dict)]
            except TypeError:
                continue
            except Exception:
                break
    dirs = [d / "active" if (d / "active").is_dir() and not _is_symlink_or_reparse(d / "active") else d for d in _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)]
    return [e.data for e in _iter_scandir_cards(dirs, include_pcp_subdirs=False)]


def _is_terminal(card: dict[str, Any]) -> bool:
    return bool(card.get("retired") or card.get("archived") or card.get("active") is False or str(card.get("status") or "").strip().lower() in _TERMINAL_STATUSES or _card_title(card).startswith("[SHIFT-ENDED]"))


def _is_protected_cos(card: dict[str, Any]) -> bool:
    if str(card.get("role") or "").strip().lower() in _PROTECTED_COS_ROLES or any((v := str(card.get(f) or "").strip().lower()) and (v.startswith(("@cos", "cos-")) or "@cos-" in v or "chief_of_staff" in v) for f in ("slot", "handle", "name", "title")):
        return True
    return _card_level(card) in _PROTECTED_LEVELS and (card.get("pinned") is True or card.get("protected") is True)


def _parent_in_rot_grace(pcard: dict[str, Any] | None, *, now_ts: float, grace_seconds: float) -> bool:
    if not isinstance(pcard, dict):
        return False
    if str(pcard.get("successor_cid") or pcard.get("successor_conversation_id") or "").strip():
        return True
    return any((now_ts - ts) < max(0.0, float(grace_seconds)) for f in ("retired_utc", "retired_at", "archived_utc") if (ts := _parse_epoch_value(pcard.get(f))) is not None)


def _worktree_has_recent_unpushed_work(card: Mapping[str, Any], *, now_ts: float, recent_minutes: float = _DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES) -> bool:
    """Protect recent work and any bound checkout that cannot be inspected."""
    if not (raw_wt := card_worktree(card)):
        return False
    wt_path, cutoff = pathlib.Path(raw_wt), max(0.0, float(recent_minutes)) * 60.0
    try:
        if _is_symlink_or_reparse(wt_path) or not wt_path.is_dir() or not (wt_path / ".git").exists():
            return True
        st_p = subprocess.run(["git", "-C", str(wt_path), "--no-optional-locks", "status", "--porcelain"], **windows_silent_subprocess_kwargs(), capture_output=True, text=True, timeout=15, check=False)
        if st_p.returncode != 0:
            return True
        if st_p.stdout.strip():
            mtimes = [(wt_path / line[3:].strip().split(" -> ", 1)[-1].strip().strip('"')).stat().st_mtime for line in st_p.stdout.splitlines() if len(line) >= 4]
            if not mtimes or (now_ts - max(mtimes)) < cutoff:
                return True
        log_p = subprocess.run(["git", "-C", str(wt_path), "log", "HEAD", "--not", "--remotes", "--format=%ct", "-n", "1"], **windows_silent_subprocess_kwargs(), capture_output=True, text=True, timeout=15, check=False)
        return log_p.returncode != 0 or (bool(log_p.stdout.strip()) and (now_ts - int(log_p.stdout.strip())) < cutoff)
    except (OSError, subprocess.SubprocessError, ValueError):
        return True


def _prune_retired_shift_cards(dirs: list[pathlib.Path], *, max_age_hours: float, dry_run: bool, archive_subdir: str = "archive") -> dict[str, Any]:
    now_ts, seen, skipped_manifests, would_prune, pruned, errors = time.time(), set(), [], [], [], []
    for d in dirs:
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            try:
                if not e.is_file(follow_symlinks=False) or not e.name.endswith(".json") or (key := _cache_key(e.path)) in seen:
                    continue
                seen.add(key)
                low = e.name.lower()
                if low == "manifest.json" or low.endswith("_manifest.json"):
                    skipped_manifests.append(e.path)
                    continue
                if low in {"done.json", "deliverable.md"} or (cached := _read_cached_card(e.path, (st := e.stat(follow_symlinks=False)).st_mtime_ns, st.st_size)) is None:
                    continue
            except OSError:
                continue
            p, data = cached.path, cached.data
            if isinstance(data.get("conversations"), list) and not data.get("conversation_id"):
                skipped_manifests.append(str(p))
                continue
            if data.get("protected") is True or not _is_terminal(data):
                continue
            age_h = (now_ts - ts) / 3600.0 if (ts := _card_ts(data, p)) is not None else None
            if max_age_hours > 0 and (age_h is None or age_h < max_age_hours):
                continue
            dest = d / archive_subdir / p.name
            rec = {"file": str(p), "destination": str(dest), "conversation_id": cached.cid, "level": _card_level(data), "status": str(data.get("status") or ""), "age_hours": round(age_h, 2) if age_h is not None else 0.0}
            if dry_run:
                would_prune.append(rec)
            elif dest.exists():
                errors.append({"file": str(p), "error": f"destination already exists: {dest}"})
            else:
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(p), str(dest))
                    with _SHIFT_CARD_CACHE_LOCK:
                        _SHIFT_CARD_CACHE.pop(key, None)
                    pruned.append(rec)
                except Exception as exc:
                    errors.append({"file": str(p), "error": str(exc)})
    return {"skipped_manifests": skipped_manifests, "would_prune_cards": would_prune, "pruned_cards": pruned, "errors": errors}


def _revalidate_superseded(cand: dict[str, Any], fresh_card: dict[str, Any], cpath: pathlib.Path | None, fresh_parent: dict[str, Any] | None, ppath: pathlib.Path | None, *, fresh_paths: dict[str, pathlib.Path], org_bus: Any) -> bool:
    def _l0_sup(target_cid: str, target_ts: float, exclude: str = "") -> bool:
        if _query_live_snap(org_bus, target_cid).run_state not in _NON_RUNNING_CONFIRMED_STATES:
            return False
        return any(ocid and ocid not in (target_cid, exclude) and (o := _read_json(opath)) and not o.get("archived") and _card_level(o) == "L0" and (_query_live_snap(org_bus, ocid).run_state == "RUNNING" or (not _is_terminal(o) and (_card_ts(o, opath) or 0.0) > target_ts)) for ocid, opath in fresh_paths.items())

    reason, cid = str(cand.get("reason") or ""), _card_cid(fresh_card)
    if reason == "superseded_l0_shift":
        return _l0_sup(cid, _card_ts(fresh_card, cpath) or 0.0)
    if reason == "superseded_l1_shift":
        pcid = str(fresh_card.get("parent_conversation_id") or fresh_card.get("parent_cid") or "").strip()
        if not pcid or fresh_parent is None:
            return False
        if _is_terminal(fresh_parent):
            return True
        if _query_live_snap(org_bus, pcid).run_state not in _NON_RUNNING_CONFIRMED_STATES:
            return False
        if _card_level(fresh_parent) == "L0":
            return _l0_sup(pcid, _card_ts(fresh_parent, ppath) or 0.0, exclude=cid)
        my_ts = _card_ts(fresh_card, cpath) or 0.0
        return any(ocid and ocid not in (cid, pcid) and (o := _read_json(opath)) and not o.get("archived") and _card_level(o) == "L0" and _query_live_snap(org_bus, ocid).run_state == "RUNNING" and (_card_ts(o, opath) or 0.0) > my_ts for ocid, opath in fresh_paths.items())
    return True


def reap_closed_epic_worktrees(
    repo_root: str | pathlib.Path,
    *,
    base_ref: str = "origin/main",
    closed_epics: Any = None,
    dry_run: bool = True,
    shifts_dir: str = "",
    stale_hours: float = 0.0,
    skip_pid_probe: bool = True,
) -> dict[str, Any]:
    """Delegate closed-epic / merged worktree reaping to ``fractalpus.worktree_ops``."""
    from fractalpus.worktree_ops import reap_merged_or_closed_worktrees

    shifts_dirs = [shifts_dir] if shifts_dir else None
    return reap_merged_or_closed_worktrees(
        repo_root,
        base_ref=base_ref,
        closed_epics=closed_epics,
        apply=not bool(dry_run),
        stale_hours=stale_hours,
        shifts_dirs=shifts_dirs,
        skip_pid_probe=skip_pid_probe,
    )


def sweep_orphans(
    *, shifts_dir: str = "", repo_root: str = "", dry_run: bool = False, max_age_hours: float = 24.0,
    stale_zombie_minutes: float = _DEFAULT_STALE_ZOMBIE_MINUTES,
    shift_rotation_grace_seconds: float = _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS,
    dirty_worktree_grace_minutes: float = _DEFAULT_DIRTY_WORKTREE_GRACE_MINUTES,
    prune_retired_cards: bool = False, include_workspace_sweep: bool = True, org_bus_mod: Any = None,
    reap_worktrees: bool = False, closed_epics: Any = None, base_ref: str = "origin/main",
) -> dict[str, Any]:
    """Unpin and archive orphaned, superseded, zombie, and workspace-orphan conversations."""
    t0, org_bus = time.perf_counter(), resolve_org_bus(org_bus_mod)
    dirs = _resolve_shifts_dirs_list(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
    scan_dirs = [d / "active" if (d / "active").is_dir() and not _is_symlink_or_reparse(d / "active") else d for d in dirs]
    if callable(getattr(org_bus, "_load_shift_cards", None)):
        cards = _load_cards(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)
        _, card_paths, card_mtimes = _scan_shift_cards(scan_dirs)
    else:
        cards, card_paths, card_mtimes = _scan_shift_cards(scan_dirs)

    def _mtime(p: pathlib.Path) -> int | None:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return None

    transcripts = {_card_cid(c): pathlib.Path(c["transcript_path"]) for c in cards if not c.get("archived") and c.get("transcript_path")}
    transcript_mtimes = {cid: _mtime(p) for cid, p in transcripts.items()}
    now_ts, now_iso = time.time(), _utc_now_iso()
    cards_by_cid = {cid: c for c in cards if (cid := _card_cid(c))}
    known_cids, non_archived = set(cards_by_cid), [cid for cid, c in cards_by_cid.items() if not c.get("archived")]
    rebound_epochs = _load_bus_directory_rebound_epochs(dirs, repo_root=repo_root)

    conversations: dict[str, dict[str, Any]] = {}
    if (non_archived or include_workspace_sweep) and callable(call_cs := getattr(org_bus, "call_cs", None)):
        try:
            resp = call_cs("ListConversations", {})
            raw = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
            conversations = {cid: c for c in raw if isinstance(c, dict) and (cid := str(c.get("conversationId") or c.get("conversation_id") or c.get("id") or "").strip())} if isinstance(raw, list) else {}
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError) as exc:
            _logger.debug("ListConversations failed during sweep_orphans: %s", exc)
    summaries = {cid: _conv_state(conv) for cid, conv in conversations.items()}
    parents = {str(c.get("parent_conversation_id") or c.get("parent_cid") or "").strip() for c in cards if not c.get("archived")}
    snapshots = _fetch_live_states(org_bus, non_archived + list(parents & known_cids))
    live_states = {cid: st.run_state for cid, st in snapshots.items()} | {cid: "RUNNING" for cid, s in summaries.items() if s.run_state == "RUNNING"}
    pinned = {cid for cid, st in (*summaries.items(), *snapshots.items()) if st.pinned} | {cid for cid, c in cards_by_cid.items() if c.get("pinned") or c.get("protected")}
    retired_cids = {cid for cid, c in cards_by_cid.items() if _is_terminal(c) and cid not in pinned and live_states.get(cid) in _NON_RUNNING_CONFIRMED_STATES}
    skips: dict[str, list[str]] = {"running": [], "unknown": [], "rotation_grace": [], "idle_grace": [], "recheck": [], "dirty_wt": [], "live_background_task": [], "live_task_pid": [], "active_task_log": [], "active_hardware_lease": []}

    def _skip(k: str, cid: str) -> None:
        if cid not in skips[k]:
            skips[k].append(cid)

    worktree_list_cache: dict[str, set[str] | None] = {}

    def _get_active_worktrees(base: str) -> set[str] | None:
        key = _normalize_ws_path(base) or base
        if key not in worktree_list_cache:
            worktree_list_cache[key] = _list_active_worktrees(base)
        return worktree_list_cache[key]

    def _protect_wt(card: dict[str, Any]) -> bool:
        raw_wt = card_worktree(card)
        is_active = (
            _is_active_worktree(
                card,
                repo_root=repo_root,
                active_worktrees=_get_active_worktrees(repo_root or raw_wt),
            )
            if raw_wt
            else False
        )
        if is_active or _worktree_has_recent_unpushed_work(card, now_ts=now_ts, recent_minutes=dirty_worktree_grace_minutes):
            _skip("dirty_wt", _card_cid(card))
            return True
        return False

    l0_entries = sorted(((_card_ts(c, card_paths.get(cid)) or 0.0, cid, c) for cid, c in cards_by_cid.items() if not c.get("archived") and _card_level(c) == "L0"), key=lambda x: x[0], reverse=True)
    running_l0 = {cid for _, cid, _ in l0_entries if str(live_states.get(cid, "")).strip().upper().removeprefix("RUN_STATE_").strip() == "RUNNING"}
    latest_l0_cid, latest_l0_ts = next(((cid, ts) for ts, cid, c in l0_entries if (cid in running_l0 if running_l0 else not _is_terminal(c))), ("", 0.0))
    superseded_l0, superseded_l1, newly_superseded, grace_sec = set(), set(), set(), max(0.0, float(shift_rotation_grace_seconds))
    if latest_l0_cid and len(l0_entries) > 1:
        for ts, cid, card in l0_entries:
            if cid != latest_l0_cid and cid not in running_l0 and cid not in pinned and not _is_protected_cos(card) and live_states.get(cid, "") in _NON_RUNNING_CONFIRMED_STATES and (bool(running_l0) or ts < latest_l0_ts) and not _protect_wt(card):
                superseded_l0.add(cid)
                newly_superseded.add(cid) if cid not in retired_cids else None
                retired_cids.add(cid)
    for cid, card in cards_by_cid.items():
        if card.get("archived") or _card_level(card) != "L1" or live_states.get(cid, "") not in _NON_RUNNING_CONFIRMED_STATES or not latest_l0_cid or cid in pinned or _is_protected_cos(card):
            continue
        pcid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        if pcid in retired_cids and not ((pcid in newly_superseded and grace_sec > 0.0) or _parent_in_rot_grace(cards_by_cid.get(pcid), now_ts=now_ts, grace_seconds=grace_sec)) and not _protect_wt(card):
            superseded_l1.add(cid)
            newly_superseded.add(cid) if cid not in retired_cids else None
            retired_cids.add(cid)

    candidates, seen_cands, skipped_protected = [], set(), 0

    def _add_cand(card: dict[str, Any], cat: str, reason: str, **extra: Any) -> None:
        seen_cands.add(cid := _card_cid(card))
        candidates.append({"conversation_id": cid, "slot": str(card.get("slot") or ""), "level": _card_level(card), "parent_conversation_id": str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip(), "category": cat, "reason": reason, **extra})

    for card in cards:
        cid = _card_cid(card)
        if not cid or cid in seen_cands or bool(card.get("archived")):
            continue
        level, pcid = _card_level(card), str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        pcard = cards_by_cid.get(pcid) if pcid else None
        p_grace = (bool(pcid and pcid in newly_superseded) and grace_sec > 0.0) or _parent_in_rot_grace(pcard, now_ts=now_ts, grace_seconds=grace_sec)
        ls, has_done = str(live_states.get(cid, "")).strip().upper().removeprefix("RUN_STATE_").strip(), _done_sentinel_exists(card)
        if (g := None if (dry_run and not ls) else _evaluate_antireap(card, live_state=ls, has_done=has_done, card_path=card_paths.get(cid), rebound_epochs=rebound_epochs, now_ts=now_ts, parent_card=pcard, dirs=dirs, repo_root=repo_root)) is not None:
            _skip("rotation_grace" if (g == "idle_grace" and p_grace and pcid in retired_cids and not _is_protected_cos(card)) else g, cid)
            continue
        if ls not in _NON_RUNNING_CONFIRMED_STATES:
            _skip("unknown", cid)
            continue
        if cid in pinned:
            skipped_protected += 1
            continue
        if level in _PROTECTED_LEVELS:
            if level == "L0" and cid in superseded_l0 and not _is_protected_cos(card):
                _add_cand(card, "superseded_shift", "superseded_l0_shift", run_state=ls)
            elif level == "L1" and cid in superseded_l1 and not _is_protected_cos(card):
                _add_cand(card, "superseded_shift", "superseded_l1_shift", run_state=ls)
            else:
                if level == "L1" and p_grace and pcid in retired_cids and not _is_protected_cos(card):
                    _skip("rotation_grace", cid)
                skipped_protected += 1
            continue
        self_term, parent_ret = bool(card.get("retired")) or has_done or _card_title(card).startswith("[SHIFT-ENDED]"), bool(pcid and pcid in retired_cids)
        if parent_ret and not self_term:
            if _is_protected_cos(card):
                skipped_protected += 1
                continue
            if p_grace:
                _skip("rotation_grace", cid)
                continue
        if parent_ret or self_term:
            if not _protect_wt(card):
                _add_cand(card, "orphan", "parent_retired" if parent_ret else "terminal_card")
        elif ls == "IDLE":
            if _is_protected_cos(card):
                skipped_protected += 1
                continue
            sil = _card_silence_age_sec(card, card_paths.get(cid), now_ts, dirs=dirs)
            if (cs_act := max(snapshots.get(cid, _LiveState()).activity, summaries.get(cid, _LiveState()).activity)) > 0.0:
                sil = max(0.0, now_ts - cs_act) if sil is None else min(sil, max(0.0, now_ts - cs_act))
            if sil is not None and (sil / 60.0) >= max(0.0, float(stale_zombie_minutes)) and not _protect_wt(card):
                _add_cand(card, "zombie", "zombie_stale_idle", run_state=ls, age_minutes=round(sil / 60.0, 2))

    if include_workspace_sweep and (target_ws := _normalize_ws_path(repo_root)):
        proj = pathlib.Path(repo_root).name
        for cid, conv in conversations.items():
            if cid in known_cids or cid in seen_cands or (live := _conv_state(conv)).pinned or not _conv_matches_workspace(conv, target_ws, proj):
                continue
            ann, st = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}, conv.get("state") if isinstance(conv.get("state"), dict) else {}
            title = str(ann.get("title") or st.get("summary") or conv.get("title") or conv.get("summary") or "").strip()
            if not any(m in title for m in _WORKSPACE_ORPHAN_TITLE_MARKERS):
                continue
            if live.run_state in ("RUNNING", "UNKNOWN"):
                _skip(live.run_state.lower(), cid)
            elif live.run_state in {"IDLE", "ERROR"}:
                seen_cands.add(cid)
                candidates.append({"conversation_id": cid, "slot": "", "level": "", "parent_conversation_id": "", "title": title[:120], "run_state": live.run_state, "category": "workspace_orphan", "last_activity_epoch": live.activity, "reason": "workspace_orphan_no_card"})

    reaped, reaped_sup, reaped_zomb, reaped_ws, cards_stamped, errors = [], [], [], [], [], []
    released_leases_all: list[str] = []
    unexpected_reap_notifications: list[dict[str, Any]] = []
    apply_pin = getattr(org_bus, "_apply_conversation_pin", None)
    for cand in ([] if dry_run else candidates):
        cid, cat = cand["conversation_id"], cand.get("category", "orphan")
        if not callable(apply_pin):
            errors.append({"conversation_id": cid, "error": "_apply_conversation_pin unavailable"})
            continue
        if cand["reason"] in {"parent_retired", "superseded_l1_shift"}:
            pc = cand["parent_conversation_id"]
            pf, pb, pp = _fetch_live_states(org_bus, [pc]).get(pc, _LiveState()), snapshots.get(pc) or summaries.get(pc, _LiveState()), card_paths.get(pc)
            if pf.run_state == "RUNNING" or pf.run_state not in _NON_RUNNING_CONFIRMED_STATES:
                _skip("running" if pf.run_state == "RUNNING" else "unknown", pc)
                skips["recheck"].append(cid)
                continue
            if pf.pinned or pf.activity > pb.activity or (pp and (card_mtimes[pc] is None or _mtime(pp) != card_mtimes[pc])) or (pc in transcripts and _mtime(transcripts[pc]) != transcript_mtimes[pc]):
                skipped_protected += 1
                skips["recheck"].append(cid)
                continue
        fs, bs = _query_live_snap(org_bus, cid), snapshots.get(cid) or summaries.get(cid, _LiveState())
        if fs.pinned or fs.activity > bs.activity or (cid in transcripts and _mtime(transcripts[cid]) != transcript_mtimes[cid]):
            skipped_protected += 1
            skips["recheck"].append(cid)
            continue
        conflicts: set[str] = set()
        _, fresh_paths, _ = _scan_shift_cards(scan_dirs, conflicts=conflicts)
        cpath = card_paths.get(cid)
        if cid in conflicts or fresh_paths.get(cid) != cpath or (cat == "workspace_orphan" and cid in fresh_paths):
            skips["recheck"].append(cid)
            continue
        fresh_card = cand if cat == "workspace_orphan" else (_read_json(cpath) if cpath else None)
        if cat != "workspace_orphan" and fresh_card != cards_by_cid.get(cid):
            skips["recheck"].append(cid)
            continue
        pcid = str(fresh_card.get("parent_conversation_id") or fresh_card.get("parent_cid") or "").strip()
        ppath = fresh_paths.get(pcid)
        fresh_parent = _read_json(ppath) if ppath else None
        if pcid in conflicts or (ppath is None and pcid in card_paths) or (ppath and (not isinstance(fresh_parent, dict) or _card_cid(fresh_parent) != pcid or (cand["reason"] == "parent_retired" and not _is_terminal(fresh_parent)))):
            skips["recheck"].append(cid)
            continue
        try:
            fresh_epochs = _load_bus_directory_rebound_epochs(dirs, repo_root=repo_root, strict=True)
        except (OSError, ValueError, RecursionError) as exc:
            skips["recheck"].append(cid)
            errors.append({"conversation_id": cid, "error": f"cannot verify rotation: {exc}"})
            continue
        fdone = _done_sentinel_exists(fresh_card)
        if (g := _evaluate_antireap(fresh_card, live_state=fs.run_state, has_done=fdone, card_path=cpath, rebound_epochs=fresh_epochs, now_ts=time.time(), parent_card=fresh_parent, dirs=dirs, extra_activity_ts=fs.activity, repo_root=repo_root)) is not None:
            skips["recheck"].append(cid)
            _skip(g, cid)
            continue
        if (cand["reason"] in ("superseded_l0_shift", "superseded_l1_shift") and not _revalidate_superseded(cand, fresh_card, cpath, fresh_parent, ppath, fresh_paths=fresh_paths, org_bus=org_bus)) or (cand["reason"] == "terminal_card" and not (fdone or fresh_card.get("retired") or _card_title(fresh_card).startswith("[SHIFT-ENDED]"))) or (cat == "zombie" and (fs.run_state != "IDLE" or (sil := _card_silence_age_sec(fresh_card, cpath, time.time(), dirs=dirs)) is None or sil < max(0.0, float(stale_zombie_minutes)) * 60)):
            skips["recheck"].append(cid)
            continue
        try:
            apply_pin(cid, pinned=False, archived=True)
            reaped.append(cand)
            {"superseded_shift": reaped_sup, "zombie": reaped_zomb, "workspace_orphan": reaped_ws}.get(cat, []).append(cand)
            if not fdone:
                rel = _release_stuck_leases(cid, repo_root=repo_root, dirs=dirs)
                released_leases_all.extend(rel)
                notified = _notify_child_reaped_unexpectedly(
                    fresh_card,
                    reason=str(cand.get("reason") or cat),
                    cards_by_cid=cards_by_cid,
                    released_leases=rel,
                    org_bus=org_bus,
                )
                if notified or rel:
                    unexpected_reap_notifications.append({
                        "conversation_id": cid,
                        "reason": str(cand.get("reason") or cat),
                        "notified": notified,
                        "released_leases": rel,
                    })
            if cat != "workspace_orphan":
                stamped = _stamp_card_archived_on_disk(cid, dirs=scan_dirs, org_bus=org_bus, shifts_dir=shifts_dir, repo_root=repo_root, now_iso=now_iso)
                cards_stamped.extend(sp for sp in stamped if sp not in cards_stamped)
                if stamped and cid in card_paths:
                    card_mtimes[cid] = _mtime(card_paths[cid])
        except Exception as exc:
            errors.append({"conversation_id": cid, "error": str(exc)})

    prune_res = _prune_retired_shift_cards(dirs, max_age_hours=max_age_hours, dry_run=dry_run) if prune_retired_cards else {"skipped_manifests": [], "would_prune_cards": [], "pruned_cards": [], "errors": []}
    errors.extend(prune_res["errors"])
    eff_ops = (pathlib.Path(repo_root) / ".ops") if repo_root else (pathlib.Path(shifts_dir).parent if shifts_dir else None)
    _emit_bus_decision_effect(action="sweep_orphans", effective=(not dry_run) and bool(reaped or prune_res["pruned_cards"] or cards_stamped), consumer_id="org_bus.reap_orphans_consumer", activation_mechanism="fractalpus.bus.reap_orphans:sweep_orphans", before=f"scanned:{len(cards)}", after=f"dry_run_found:{len(candidates)}" if dry_run else f"reaped:{len(reaped)}:pruned:{len(prune_res['pruned_cards'])}:stamped:{len(cards_stamped)}", receipt_id=f"reap_orphans:dry_run:{len(candidates)}" if dry_run else f"reap_orphans:{len(reaped)}:{len(prune_res['pruned_cards'])}", ops_dir=eff_ops, detail={"dry_run": dry_run, "scanned": len(cards), "orphans_found": len(candidates), "reaped": len(reaped), "pruned_cards": len(prune_res["pruned_cards"]), "cards_stamped": len(cards_stamped), "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))})
    result: dict[str, Any] = {"ok": True, "dry_run": dry_run, "scanned": len(cards), "orphans_found": len(candidates), "reaped": reaped, "reaped_superseded_shifts": reaped_sup, "reaped_zombies": reaped_zomb, "reaped_workspace_orphans": reaped_ws, "would_reap": candidates if dry_run else [], "skipped_protected": skipped_protected, "skipped_running": skips["running"], "skipped_unknown": skips["unknown"], "skipped_rotation_grace": skips["rotation_grace"], "skipped_idle_grace": skips["idle_grace"], "skipped_recheck": skips["recheck"], "skipped_dirty_worktree": skips["dirty_wt"], "skipped_live_task": skips["live_background_task"] + skips["live_task_pid"] + skips["active_task_log"] + skips["active_hardware_lease"], "released_leases": released_leases_all, "unexpected_reap_notifications": unexpected_reap_notifications, "cards_stamped": cards_stamped, "skipped_manifests": prune_res["skipped_manifests"], "would_prune_cards": prune_res["would_prune_cards"], "pruned_cards": prune_res["pruned_cards"], "errors": errors}
    if reap_worktrees and repo_root:
        try:
            from fractalpus.bus_cells.worktree_lock_healer import (
                heal_stale_worktree_locks,
            )

            result["lock_heal"] = heal_stale_worktree_locks(repo_root, dry_run=dry_run)
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            errors.append({"action": "heal_stale_worktree_locks", "error": str(exc)})
        result["worktree_reap"] = reap_closed_epic_worktrees(
            repo_root,
            base_ref=base_ref,
            closed_epics=closed_epics,
            dry_run=dry_run,
            shifts_dir=shifts_dir,
        )
    return result


def _cmd_reap_orphans(args: Any) -> int:
    t0 = time.perf_counter()
    repo_root, shifts_dir = str(getattr(args, "repo_root", "") or ""), str(getattr(args, "shifts_dir", "") or "")
    ops_hint = (pathlib.Path(repo_root) / ".ops") if repo_root else (pathlib.Path(shifts_dir).parent if shifts_dir else None)
    result = sweep_orphans(shifts_dir=shifts_dir, repo_root=repo_root, dry_run=bool(getattr(args, "dry_run", False)), max_age_hours=float(getattr(args, "max_age_hours", 24.0)), stale_zombie_minutes=float(getattr(args, "stale_zombie_minutes", _DEFAULT_STALE_ZOMBIE_MINUTES)), shift_rotation_grace_seconds=float(getattr(args, "shift_rotation_grace_seconds", _DEFAULT_SHIFT_ROTATION_GRACE_SECONDS)), prune_retired_cards=bool(getattr(args, "prune_retired_cards", False)), include_workspace_sweep=bool(getattr(args, "include_workspace_sweep", True)))
    _emit_bus_decision_effect(action="cmd_reap_orphans", effective=not bool(result.get("dry_run")) and bool(result.get("reaped") or result.get("pruned_cards") or result.get("cards_stamped")), consumer_id="org_bus.reap_orphans_cli_consumer", activation_mechanism="fractalpus.bus.reap_orphans:_cmd_reap_orphans", before=f"scanned:{result.get('scanned', 0)}", after=f"reaped:{len(result.get('reaped') or [])}:pruned:{len(result.get('pruned_cards') or [])}", receipt_id=f"cmd_reap_orphans:{'dry_run' if result.get('dry_run') else 'live'}:{result.get('orphans_found', 0)}", ops_dir=ops_hint, detail={"dry_run": bool(result.get("dry_run")), "orphans_found": int(result.get("orphans_found") or 0), "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))})
    print(json.dumps(result, indent=2))
    return 0


@register_bus_command(("reap-orphans",), help="Unpin and archive orphaned L2/L3/sniper/trial chats")
def register_reap_orphans_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p = subparsers.add_parser("reap-orphans", allow_abbrev=False, help="Unpin and archive orphaned L2/L3/sniper/trial chats")
    for flag in ("--dry-run", "--prune-retired-cards", "--json"):
        p.add_argument(flag, action="store_true")
    for flag in ("--shifts-dir", "--repo-root"):
        p.add_argument(flag, default="")
    p.add_argument("--max-age-hours", type=float, default=24.0)
    p.add_argument("--stale-zombie-minutes", type=float, default=_DEFAULT_STALE_ZOMBIE_MINUTES)
    p.add_argument("--shift-rotation-grace-seconds", type=float, default=_DEFAULT_SHIFT_ROTATION_GRACE_SECONDS)
    p.add_argument("--no-workspace-sweep", dest="include_workspace_sweep", action="store_false", default=True)
    p.set_defaults(func=_cmd_reap_orphans)
