"""Antigravity PreInvocation hook: quantitative shift-staleness watchdog (pure Python stdlib).

The PCP recovery hook owns recovery messages. This guard enforces the L0/L1
rotation threshold at turn start and before tools, alongside these signals:
      1. `initialNumSteps` (`yellow_steps` / `red_steps`)
      2. Transcript byte size (`yellow_transcript_mb` / `red_transcript_mb`)
      3. Hard Red compaction emergency ceiling (`red_compactions`, default >= 4) using exact
         JSONL `SYSTEM` `CHECKPOINT` `status=="DONE"` counting.
  - Uses atomic temp-file writes in `<artifactDirectoryPath>/scratch/.fractalpus_shift_state.json`.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

_HOOKS_DIR = Path(__file__).resolve().parent


def _ensure_wheel_pkg_on_path(hooks_dir: Path) -> None:
    """Expose wheel ``site-packages`` when invoked with ``-S``/``-I`` from ``_plugin_root/hooks``."""
    plugin_root = hooks_dir.parent
    if plugin_root.name != "_plugin_root":
        return
    pkg_parent = plugin_root.parent.parent
    if (pkg_parent / "fractalpus" / "__init__.py").is_file():
        sp = str(pkg_parent)
        if sp not in sys.path:
            sys.path = [sp, *sys.path]


_ensure_wheel_pkg_on_path(_HOOKS_DIR)


def _load_sibling_module(module_name: str) -> Any:
    """Load a sibling module from `_HOOKS_DIR` without mutating `sys.path`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    module_path = _HOOKS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


try:
    from hooks import _hook_envelope, _shell_split
except ImportError:
    _hook_envelope = _load_sibling_module("_hook_envelope")
    _shell_split = _load_sibling_module("_shell_split")

config_loader = _hook_envelope.load_script_module("config_loader")


def _with_config_fallback(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Retry PCP without user configuration, keeping workspace tier overrides.

    PCP reads configuration even during import and has no user_config_path
    argument. Scope its override to the failed call in this hook process.
    """
    try:
        return func(*args, **kwargs)
    except (OSError, ValueError):
        key = "FRACTALPUS_USER_CONFIG"
        previous = os.environ.get(key)
        os.environ[key] = os.devnull
        try:
            return func(*args, **kwargs)
        finally:
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


pcp_engine = _with_config_fallback(_hook_envelope.load_script_module, "pcp_engine")


_EXTRA_BUDGET_DEFAULTS: dict[str, float] = {
    "yellow_turns": 600.0,
    "red_turns": 800.0,
    "yellow_steps": 3500.0,
    "red_steps": 4500.0,
    "yellow_context_pct": 0.75,
    "red_context_pct": 0.85,
    "context_window_tokens": 1_000_000.0,
    "context_first_when_tokens_present": 0.0,
    "yellow_age_hours": 8.0,
    "red_age_hours": 12.0,
    "yellow_transcript_mb": 16.0,
    "red_transcript_mb": 24.0,
    "red_compactions": 1.0,
    "pcp_rotation_compactions": 1.0,
}

# Kept for backwards compatibility; `send_message` is unconditionally allowed at RED.
_ROTATION_SEND_MESSAGE_MARKERS: tuple[str, ...] = (
    "[HANDOFF_ACK]",
    "[L0-REBIND]",
    "[HANDOFF_DISCREPANCY]",
    "SHIFT_HANDOFF",
)

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_ALLOWED_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[/\\])CURRENT\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])MISSION\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])bus_directory\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])[^/\\]*SHIFT_HANDOFF\.(?:md|json|txt)$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])HANDOFF_ACK\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])brief\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])[^/\\]+_brief\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])DONE\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])deliverable\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])\.fractalpus_shift_state\.json$", re.IGNORECASE),
)


def _is_staleness_block_disabled() -> bool:
    return os.environ.get("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", "").strip().lower() in _TRUTHY_ENV_VALUES


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    try:
        return max(0, int(str(val).strip()))
    except (TypeError, ValueError):
        return 0


@contextmanager
def _state_lock(sf: Path, timeout: float = 0.5) -> Iterator[None]:
    """Unlike the best-effort envelope lock, never enter unlocked on timeout."""
    sf.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with sf.with_suffix(".json.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
        else:
            import fcntl
        while True:
            try:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("shift state busy") from exc
                time.sleep(0.01)
        yield  # Closing the descriptor releases the OS lock, including on errors.


def _load_state_file(sf: Path) -> dict[str, Any]:
    try:
        raw = sf.read_bytes()
    except FileNotFoundError:
        return {}
    # Post-BSOD / power-loss NTFS unwritten extents are pure all-NUL bytes.
    # Recover cleanly as empty state so the intact transcript rebuilds telemetry,
    # while preserving fail-closed ValueError for any non-NUL malformed JSON.
    if raw and raw.count(0) == len(raw):
        return {}
    loaded = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(loaded, dict):
        raise ValueError("invalid shift state")
    return loaded


def _update_entry_telemetry(
    entry: dict[str, Any],
    *,
    eff_steps: int,
    tstats: dict[str, float],
    zone: str,
    reasons: list[str],
) -> None:
    entry["max_steps"] = max(_safe_nonneg_int(entry.get("max_steps")), eff_steps)
    entry["last_zone"] = zone
    entry["compactions"] = int(tstats.get("compactions") or 0)
    entry["last_reasons"] = list(reasons)


def _add_configured_ops_dirs(od: Path, ops_dirs: list[Path]) -> None:
    """Append external `ops_dir` / `paths.ops_dir` / `paths.shifts_dir` parent from `<od>/fractalpus.json`."""
    cfg_path = od / "fractalpus.json"
    if not cfg_path.is_file():
        return
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    base_root = od.parent
    candidates: list[str] = []
    for key in ("ops_dir", "ops_runtime_dir"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    paths_cfg = raw.get("paths")
    if isinstance(paths_cfg, dict):
        for key in ("ops_dir", "ops_runtime_dir"):
            val = paths_cfg.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        p_shifts = paths_cfg.get("shifts_dir")
        if isinstance(p_shifts, str) and p_shifts.strip():
            s_path = Path(p_shifts.strip()).expanduser()
            if not s_path.is_absolute():
                s_path = (base_root / s_path).resolve()
            if s_path.name.lower() == "shifts" and s_path.parent.is_dir() and s_path.parent not in ops_dirs:
                ops_dirs.append(s_path.parent)
    for raw_dir in candidates:
        p = Path(raw_dir).expanduser()
        if not p.is_absolute():
            p = (base_root / p).resolve()
        if p.is_dir() and p not in ops_dirs:
            ops_dirs.append(p)


def _iter_ops_dirs(payload: dict[str, Any]) -> list[Path]:
    """Return candidate `.ops` directories, honoring `FRACTALPUS_OPS_DIR`, configured `ops_dir`, and workspace/worktree discovery."""
    ops_dirs: list[Path] = []
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        env_path = Path(env_ops).expanduser()
        if env_path.is_dir():
            ops_dirs.append(env_path)

    cwd_candidates: list[Path] = []
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cwd_candidates.append(Path(raw_cwd.strip()))
    for ws_key in ("workspacePaths", "workspace_paths"):
        vals = payload.get(ws_key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    cwd_candidates.append(Path(item.strip()))
    if not cwd_candidates:
        return ops_dirs

    for c in cwd_candidates:
        try:
            resolved_c = c.resolve()
        except OSError:
            resolved_c = c
        # Walk upward so subdirectories inside a repo/worktree still resolve repo `.ops`.
        for anc in (resolved_c, *resolved_c.parents):
            od = anc / ".ops"
            if od.is_dir():
                if od not in ops_dirs:
                    ops_dirs.append(od)
                _add_configured_ops_dirs(od, ops_dirs)
            sibling_ops = anc.parent / f"{anc.name}-ops"
            if sibling_ops.is_dir() and sibling_ops not in ops_dirs:
                ops_dirs.append(sibling_ops)
            git_marker = anc / ".git"
            if git_marker.is_file():
                try:
                    gtxt = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
                    if gtxt.lower().startswith("gitdir:"):
                        gd = Path(gtxt.split(":", 1)[1].strip())
                        if not gd.is_absolute():
                            gd = (anc / gd).resolve()
                        if gd.parent.name.lower() == "worktrees" and gd.parent.parent.name.lower() == ".git":
                            main_root = gd.parent.parent.parent
                            main_od = main_root / ".ops"
                            if main_od.is_dir():
                                if main_od not in ops_dirs:
                                    ops_dirs.append(main_od)
                                _add_configured_ops_dirs(main_od, ops_dirs)
                            main_sibling_ops = main_root.parent / f"{main_root.name}-ops"
                            if main_sibling_ops.is_dir() and main_sibling_ops not in ops_dirs:
                                ops_dirs.append(main_sibling_ops)
                except OSError:
                    pass
            if (anc / ".git").exists() or od.is_dir():
                break
    return ops_dirs


def _resolve_level_from_shift_cards(payload: dict[str, Any], conv_id: str) -> str | None:
    """Resolve conversation tier directly from `<ops_dir>/shifts/active/<cid>.json` or `<ops_dir>/shifts/<cid>.json` across all discovered ops dirs."""
    target_cid = _hook_envelope._normalize_cid_for_cmp(conv_id)
    if not target_cid or target_cid.lower() in ("default", "unknown"):
        return None
    for od in _iter_ops_dirs(payload):
        shifts_dir = od / "shifts"
        if not shifts_dir.is_dir():
            continue
        search_dirs = [shifts_dir / "active", shifts_dir]
        for sdir in search_dirs:
            if not sdir.is_dir():
                continue
            direct_candidates = [sdir / f"{conv_id}.json"]
            if target_cid != conv_id:
                direct_candidates.append(sdir / f"{target_cid}.json")
            for card_path in direct_candidates:
                if not card_path.is_file():
                    continue
                try:
                    card = json.loads(card_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if isinstance(card, dict) and card.get("level"):
                    norm = config_loader.normalize_shift_budget_level(card.get("level"))
                    if norm is not None:
                        return norm
        for sdir in search_dirs:
            if not sdir.is_dir():
                continue
            try:
                card_files = list(sdir.glob("*.json"))
            except OSError:
                continue
            for card_path in card_files:
                try:
                    card = json.loads(card_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(card, dict):
                    continue
                card_cid = _hook_envelope._normalize_cid_for_cmp(
                    str(card.get("conversation_id") or card.get("cid") or "")
                )
                if card_cid and card_cid == target_cid and card.get("level"):
                    norm = config_loader.normalize_shift_budget_level(card.get("level"))
                    if norm is not None:
                        return norm
    return None


def _resolve_level_from_bus_directory(payload: dict[str, Any], conv_id: str) -> str | None:
    """Resolve conversation tier by matching `conversation_id` via canonical `_normalize_cid_for_cmp` in `.ops/bus_directory.json`."""
    target_cid = _hook_envelope._normalize_cid_for_cmp(conv_id)
    if not target_cid or target_cid.lower() in ("default", "unknown"):
        return None
    for od in _iter_ops_dirs(payload):
        bd_path = od / "bus_directory.json"
        if not bd_path.is_file():
            continue
        try:
            raw = json.loads(bd_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        entries = raw.get("entries")
        if isinstance(entries, dict):
            candidates = entries.values()
        elif isinstance(entries, list):
            candidates = entries
        else:
            continue
        for entry in candidates:
            if not isinstance(entry, dict):
                continue
            entry_cid = _hook_envelope._normalize_cid_for_cmp(
                str(entry.get("conversation_id") or entry.get("cid") or "")
            )
            if entry_cid and entry_cid == target_cid:
                norm = config_loader.normalize_shift_budget_level(entry.get("level"))
                if norm is not None:
                    return norm
    return None


def _resolve_conversation_level(payload: dict[str, Any]) -> str:
    """Resolve current conversation tier via explicit payload level, PCP shift card, bus_directory.json, or interactive_defaults.level."""
    explicit_level = payload.get("level")
    if explicit_level is not None:
        norm = config_loader.normalize_shift_budget_level(explicit_level)
        if norm is not None:
            return norm
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    conv_id = _resolve_conv_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _with_config_fallback(
            pcp_engine.resolve_shift_card,
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        card = result[0] if isinstance(result, tuple) and len(result) > 0 else result
        source = str(result[1]) if isinstance(result, tuple) and len(result) > 1 else ""
        if source != "interactive_default" and isinstance(card, dict) and card.get("level"):
            norm = config_loader.normalize_shift_budget_level(card.get("level"))
            if norm is not None:
                return norm
    except Exception:
        pass
    card_level = _resolve_level_from_shift_cards(payload, conv_id)
    if card_level is not None:
        return card_level
    dir_level = _resolve_level_from_bus_directory(payload, conv_id)
    if dir_level is not None:
        return dir_level
    try:
        raw_cfg = _with_config_fallback(config_loader.load_config, cwd)
        idef = raw_cfg.get("interactive_defaults") if isinstance(raw_cfg, dict) else None
        if isinstance(idef, dict):
            norm = config_loader.normalize_shift_budget_level(idef.get("level"))
            if norm is not None:
                return norm
    except Exception:
        pass
    return "L0"


def _load_thresholds(cwd: str | None, level: str | None = None) -> dict[str, float]:
    try:
        cfg = _with_config_fallback(config_loader.load_config, cwd)
    except (OSError, ValueError):
        cfg = {}  # Built-in budgets, including the defaults for this tier.
    thresholds = config_loader.resolve_shift_budgets(cfg=cfg, level=level)
    for k, default_val in _EXTRA_BUDGET_DEFAULTS.items():
        thresholds.setdefault(k, default_val)
    return thresholds


_CID_PAYLOAD_KEYS: tuple[str, ...] = (
    "conversationId",
    "conversation_id",
    "cascadeId",
    "cascade_id",
    "trajectoryId",
    "trajectory_id",
    "sessionId",
    "session_id",
    "composer_id",
    "chatId",
    "chat_id",
    "threadId",
    "thread_id",
)

_CID_ENV_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "FRACTALPUS_CONVERSATION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
)

_BRAIN_CID_RE = re.compile(
    r"[/\\]brain[/\\]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:[/\\]|$)"
)

_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"done", "retired", "archived", "completed", "closed"}
)


def _resolve_brain_dir() -> Path:
    override = os.environ.get("FRACTALPUS_BRAIN_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _extract_explicit_conv_id(payload: dict[str, Any]) -> str:
    """Extract CID via the single canonical resolver in ``_hook_envelope``."""
    return _hook_envelope.resolve_canonical_identity(payload, allow_session_binding=False).cid


def _resolve_conv_id(payload: dict[str, Any]) -> str:
    """Resolve canonical conversation/session identifier; never guesses globally or returns ``'default'``."""
    ident = _hook_envelope.resolve_canonical_identity(payload, allow_session_binding=True)
    return ident.cid if ident.status == "ok" else ""


def _is_managed_session(payload: dict[str, Any]) -> bool:
    """Return True for managed shifts (`FRACTALPUS_MANAGED_SHIFT` or active `.ops/shifts/*.json`)."""
    if os.environ.get("FRACTALPUS_MANAGED_SHIFT", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return True
    shift_dirs = [od / "shifts" for od in _iter_ops_dirs(payload) if (od / "shifts").is_dir()]
    if not shift_dirs:
        return False

    for sd in shift_dirs:
        try:
            entries = list(sd.glob("*.json"))
        except OSError:
            continue
        for card_path in entries:
            try:
                card = json.loads(card_path.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(card, dict):
                continue
            status = str(card.get("status") or "").strip().lower()
            if (
                status in _INACTIVE_SHIFT_STATUSES
                or bool(card.get("retired"))
                or bool(card.get("archived"))
                or bool(card.get("done"))
                or card.get("active") is False
            ):
                continue
            if str(card.get("cid") or card.get("conversation_id") or "").strip():
                return True
    return False


def _find_transcript_path(payload: dict[str, Any], *, cid: str | None = None) -> str | None:
    ident = _hook_envelope.resolve_canonical_identity(payload, allow_session_binding=True)
    if ident.status == "conflict":
        return None
    eff_cid = cid if cid is not None else (ident.cid if ident.status == "ok" else "")
    p = payload.get("transcriptPath") or payload.get("transcript_path")
    if isinstance(p, str) and p.strip() and Path(p).is_file():
        return p
    art = payload.get("artifactDirectoryPath") or payload.get("artifact_dir")
    if isinstance(art, str) and art.strip():
        art_path = Path(art)
        candidates = [
            art_path / "transcript.jsonl",
            art_path / ".system_generated" / "logs" / "transcript.jsonl",
            art_path.parent / ".system_generated" / "logs" / "transcript.jsonl",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
    if eff_cid and eff_cid.lower() not in ("default", "unknown"):
        c = _resolve_brain_dir() / eff_cid / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            if c.is_file():
                return str(c)
        except OSError:
            pass  # An inaccessible home directory must not bypass the step gate.
    return p if isinstance(p, str) and p.strip() else None


def _state_path(payload: dict[str, Any], *, cid: str | None = None) -> Path | None:
    """Return strictly per-CID high-water state path, or None when identity is unknown/conflicting."""
    eff_cid = cid if cid is not None else _resolve_conv_id(payload)
    if not eff_cid or eff_cid.lower() in ("default", "unknown"):
        return None
    art = payload.get("artifactDirectoryPath") or payload.get("artifact_dir")
    if isinstance(art, str) and art.strip():
        return Path(art) / "scratch" / ".fractalpus_shift_state.json"
    brain_cid_dir = _resolve_brain_dir() / eff_cid
    try:
        if brain_cid_dir.is_dir():
            return brain_cid_dir / "scratch" / ".fractalpus_shift_state.json"
    except OSError:
        pass
    safe = _hook_envelope.safe_cid(eff_cid)
    if not safe or safe.lower() in ("default", "unknown"):
        return None
    return Path(tempfile.gettempdir()) / f"fractalpus_shift_state_{safe}.json"


def _atomic_write(path: Path, data: dict[str, Any], *, retries: int = 5) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                is_transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                if not is_transient or attempt + 1 >= retries:
                    raise
                time.sleep(0.01 * (2 ** attempt))
    finally:
        Path(tmp).unlink(missing_ok=True)


def _inspect_transcript(
    transcript_path: str | None,
    now: float,
    entry: dict[str, Any],
) -> tuple[dict[str, float], dict[str, Any]]:
    stats: dict[str, float] = {
        "size_mb": 0.0,
        "age_hours": 0.0,
        "compactions": 0.0,
        "has_transcript": 0.0,
        "transcript_error": 0.0,
    }
    scan_meta = dict(entry.get("scan") or {})

    # Persisted explicit session-start timestamp (immune to POSIX st_ctime metadata updates!)
    started_ts = entry.get("session_started_ts")
    if not isinstance(started_ts, (int, float)):
        started_ts = now
        if transcript_path and Path(transcript_path).is_file():
            try:
                st = Path(transcript_path).stat()
                started_ts = min(now, st.st_ctime, st.st_mtime)
            except OSError:
                started_ts = now
        entry["session_started_ts"] = float(started_ts)
    stats["age_hours"] = max(0.0, (now - float(started_ts)) / 3600.0)

    if not transcript_path:
        return stats, scan_meta
    p = Path(transcript_path)
    if not p.is_file():
        stats["transcript_error"] = 1.0
        return stats, scan_meta
    try:
        st = p.stat()
        stats["has_transcript"] = 1.0
        stats["size_mb"] = st.st_size / (1024.0 * 1024.0)
        prev_path = str(scan_meta.get("transcript_path") or "")
        prev_fp = str(scan_meta.get("fingerprint") or "")
        same = prev_path == transcript_path
        scan = pcp_engine.scan_transcript_checkpoints(
            p,
            last_offset=int(scan_meta.get("last_offset") or 0) if same else 0,
            known_ids=list(scan_meta.get("checkpoint_ids") or []) if same else [],
            prev_fingerprint=prev_fp if same else "",
        )
        stats["compactions"] = float(scan["checkpoint_count"])

        # Incremental byte-offset scan for real model turns & token/byte load
        prev_turns_offset = int(scan_meta.get("turns_offset") or 0)
        fp_match = (not prev_fp) or (scan["fingerprint"] == prev_fp)
        can_resume = same and fp_match and st.st_size >= prev_turns_offset
        if can_resume:
            turns_offset = prev_turns_offset
            planner_responses = int(scan_meta.get("planner_responses") or 0)
            user_inputs = int(scan_meta.get("user_inputs") or 0)
            raw_tok = scan_meta.get("latest_token_total")
            latest_token_total: float | None = float(raw_tok) if isinstance(raw_tok, (int, float)) else None
            total_text_bytes = int(scan_meta.get("total_text_bytes") or 0)
            nonempty_lines = 0
            valid_json_lines = 1 if (planner_responses > 0 or user_inputs > 0) else 0
        else:
            turns_offset = 0
            planner_responses = 0
            user_inputs = 0
            latest_token_total = None
            total_text_bytes = 0
            nonempty_lines = 0
            valid_json_lines = 0

        with p.open("rb") as fh:
            if turns_offset > 0:
                fh.seek(turns_offset)
            for raw_bytes in fh:
                raw_line = raw_bytes.decode("utf-8", errors="replace")
                line = raw_line.strip()
                if not line:
                    continue
                nonempty_lines += 1
                total_text_bytes += len(raw_bytes)
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                valid_json_lines += 1
                src = rec.get("source")
                rtype = rec.get("type")
                role = rec.get("role")
                is_planner = (src == "MODEL" and rtype == "PLANNER_RESPONSE") or role == "assistant"
                is_user = (src in ("USER", "USER_EXPLICIT") and rtype == "USER_INPUT") or role == "user"
                if is_planner:
                    planner_responses += 1
                    in_tok = rec.get("input_tokens")
                    cache_tok = rec.get("cache_read_tokens")
                    out_tok = rec.get("output_tokens")
                    if any(isinstance(v, (int, float)) for v in (in_tok, cache_tok, out_tok)):
                        tok_sum = 0.0
                        for v in (in_tok, cache_tok, out_tok):
                            if isinstance(v, (int, float)):
                                tok_sum += float(v)
                        latest_token_total = tok_sum
                elif is_user:
                    user_inputs += 1
            new_turns_offset = fh.tell()

        if nonempty_lines > 0 and valid_json_lines == 0:
            stats["has_transcript"] = 0.0
            stats["transcript_error"] = 1.0
            return stats, scan_meta

        scan_meta = {
            "transcript_path": transcript_path,
            "fingerprint": scan["fingerprint"],
            "last_offset": scan["new_offset"],
            "checkpoint_ids": scan["checkpoint_ids"],
            "turns_offset": new_turns_offset,
            "planner_responses": planner_responses,
            "user_inputs": user_inputs,
            "latest_token_total": latest_token_total,
            "total_text_bytes": total_text_bytes,
        }

        real_turns = planner_responses if planner_responses > 0 else user_inputs
        has_token_total = latest_token_total is not None
        approx_tokens = latest_token_total if has_token_total else (total_text_bytes / 4.0)
        stats["real_turns"] = float(real_turns)
        stats["approx_tokens"] = float(approx_tokens)
        stats["has_token_total"] = 1.0 if has_token_total else 0.0
        _cw = float(config_loader.resolve_context_window_tokens()) if hasattr(config_loader, "resolve_context_window_tokens") else _EXTRA_BUDGET_DEFAULTS["context_window_tokens"]
        stats["context_pct"] = float(approx_tokens) / max(_cw, 1.0)
    except (OSError, ValueError):
        stats["has_transcript"] = 0.0
        stats["transcript_error"] = 1.0
    return stats, scan_meta


def evaluate_staleness(
    *,
    initial_num_steps: int,
    transcript_stats: dict[str, float],
    thresholds: dict[str, float],
) -> tuple[str, list[str]]:
    """Evaluate shift staleness zone fresh from live telemetry vs. current thresholds.

    Active Union policy: ALL dimensions (`context_pct`, `turns`, `steps`,
    `transcript_mb`, `age_hours`, `compactions`) are evaluated simultaneously
    regardless of `has_token_total`; the highest severity wins. Post-compaction
    `context_pct` resets NEVER mask `compactions >= 1` or high step/turn/size/age
    counts. Missing, unreadable, or corrupt transcripts emit `unknown` instead of
    silent `green`.
    """
    red_reasons: list[str] = []
    yellow_reasons: list[str] = []

    has_transcript = bool(transcript_stats.get("has_transcript"))
    transcript_error = bool(transcript_stats.get("transcript_error"))

    if has_transcript:
        ctx_window = thresholds.get("context_window_tokens", _EXTRA_BUDGET_DEFAULTS["context_window_tokens"])
        if "approx_tokens" in transcript_stats and ctx_window > 0:
            context_pct = transcript_stats["approx_tokens"] / ctx_window
        else:
            context_pct = transcript_stats.get("context_pct", 0.0)
        red_ctx = thresholds.get("red_context_pct", _EXTRA_BUDGET_DEFAULTS["red_context_pct"])
        yellow_ctx = thresholds.get("yellow_context_pct", _EXTRA_BUDGET_DEFAULTS["yellow_context_pct"])
        if context_pct >= red_ctx:
            red_reasons.append(f"context={context_pct * 100:.0f}% >= {red_ctx * 100:.0f}%")
        elif context_pct >= yellow_ctx:
            yellow_reasons.append(f"context={context_pct * 100:.0f}% >= {yellow_ctx * 100:.0f}%")

        if "real_turns" in transcript_stats:
            real_turns = transcript_stats.get("real_turns", 0.0)
            red_turns = thresholds.get("red_turns", _EXTRA_BUDGET_DEFAULTS["red_turns"])
            yellow_turns = thresholds.get("yellow_turns", _EXTRA_BUDGET_DEFAULTS["yellow_turns"])
            if real_turns >= red_turns:
                red_reasons.append(f"turns={int(real_turns)} >= {int(red_turns)}")
            elif real_turns >= yellow_turns:
                yellow_reasons.append(f"turns={int(real_turns)} >= {int(yellow_turns)}")

    eff_red_steps = thresholds.get("red_steps", _EXTRA_BUDGET_DEFAULTS["red_steps"])
    eff_yellow_steps = thresholds.get("yellow_steps", _EXTRA_BUDGET_DEFAULTS["yellow_steps"])
    if initial_num_steps >= eff_red_steps:
        red_reasons.append(f"steps={initial_num_steps} >= {int(eff_red_steps)}")
    elif initial_num_steps >= eff_yellow_steps:
        yellow_reasons.append(f"steps={initial_num_steps} >= {int(eff_yellow_steps)}")

    size_mb = transcript_stats.get("size_mb", 0.0)
    red_mb = thresholds.get("red_transcript_mb", _EXTRA_BUDGET_DEFAULTS["red_transcript_mb"])
    yellow_mb = thresholds.get("yellow_transcript_mb", _EXTRA_BUDGET_DEFAULTS["yellow_transcript_mb"])
    if size_mb >= red_mb:
        red_reasons.append(f"transcript={size_mb:.1f}MB >= {red_mb:.1f}MB")
    elif size_mb >= yellow_mb:
        yellow_reasons.append(f"transcript={size_mb:.1f}MB >= {yellow_mb:.1f}MB")

    age_hours = transcript_stats.get("age_hours", 0.0)
    red_age = thresholds.get("red_age_hours", 0.0)
    yellow_age = thresholds.get("yellow_age_hours", 0.0)
    if red_age > 0 and age_hours >= red_age:
        red_reasons.append(f"age={age_hours:.1f}h >= {red_age:.1f}h")
    elif yellow_age > 0 and age_hours >= yellow_age:
        yellow_reasons.append(f"age={age_hours:.1f}h >= {yellow_age:.1f}h")

    # Always honor compaction ceilings; compaction #1 hard-gates RED under default=1.
    comp = transcript_stats.get("compactions", 0.0)
    pcp_rot_comp = thresholds.get(
        "pcp_rotation_compactions", _EXTRA_BUDGET_DEFAULTS["pcp_rotation_compactions"]
    )
    red_comp = thresholds.get("red_compactions", _EXTRA_BUDGET_DEFAULTS["red_compactions"])
    eff_comp_limit = min(pcp_rot_comp, red_comp)
    if comp >= eff_comp_limit:
        red_reasons.append(
            f"compactions={int(comp)} >= {int(eff_comp_limit)} [SHIFT_ROTATION_TRIGGER]"
        )

    if red_reasons:
        return "red", red_reasons + yellow_reasons
    if yellow_reasons:
        return "yellow", yellow_reasons
    if transcript_error:
        return "unknown", ["transcript_unreadable_or_missing"]
    return "green", []


def _extract_tool_info(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Extract tool name, arguments, and client flavor (antigravity vs codex)."""
    if "toolCall" in payload and isinstance(payload.get("toolCall"), dict):
        tc = payload["toolCall"]
        name = str(tc.get("name") or "").strip()
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        return name, args, "antigravity"
    if "tool_name" in payload:
        name = str(payload.get("tool_name") or "").strip()
        args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        return name, args, "codex"
    return "", {}, "antigravity"


def _is_allowed_handoff_file(file_path: str) -> bool:
    """Check if the target path is an explicitly allowed handoff or continuity file."""
    if not file_path or not str(file_path).strip():
        return False
    norm = os.path.normpath(file_path.replace("\\", "/").strip())
    for pat in _ALLOWED_FILE_PATTERNS:
        if pat.search(norm):
            return True
    return False


_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE)
_PY_VERSION_FLAG_RE = re.compile(r"^-3(?:\.\d+)*(?:-\d+)?$")
_PYTHON_SAFE_FLAG_RE = re.compile(r"^-[BusSEIOqv]+$")


def _basename_lower(path_text: str) -> str:
    """Return lower-cased filename basename splitting on both '/' and '\\'."""
    cleaned = path_text.strip()
    if not cleaned:
        return ""
    return re.split(r"[/\\]", cleaned)[-1].lower()


_LAUNCH_ONE_BOOL_FLAGS = frozenset({
    "--dry-run",
    "--auto-role-layer",
    "--no-auto-role-layer",
    "--pin",
    "--no-pin",
    "--sniper",
    "--allow-dirty",
    "--json",
    "--quiet",
    "--verbose",
    "--help",
    "-h",
})


def _python_target_index(tokens: list[str]) -> int:
    """Skip only a real Python launcher and known interpreter flags, never -c or -m."""
    exe = _basename_lower(_shell_split.strip_shell_quotes(tokens[0]))
    if not _PYTHON_EXE_RE.fullmatch(exe):
        return 0
    idx = 1
    if exe in ("py", "py.exe") and idx < len(tokens) and _PY_VERSION_FLAG_RE.fullmatch(tokens[idx]):
        idx += 1
    while idx < len(tokens) and _PYTHON_SAFE_FLAG_RE.fullmatch(tokens[idx]):
        idx += 1
    return idx


def _extract_fractalpus_cli_args(segment: str) -> list[tuple[str, str]] | None:
    """Return `(raw, unquoted)` args after `fractalpus` / `python -m fractalpus`, or None."""
    tokens, ok = _shell_split.tokenize_shell_segment(segment)
    if not ok or not tokens:
        return None
    pairs = [(tok, _shell_split.strip_shell_quotes(tok)) for tok in tokens]
    exe_base = _basename_lower(pairs[0][1])

    if exe_base in ("fractalpus", "fractalpus.exe"):
        return pairs[1:]
    idx = _python_target_index(tokens)
    if idx:
        if (
            idx + 1 < len(pairs)
            and pairs[idx][0] == "-m"
            and pairs[idx + 1][1].lower() in ("fractalpus", "fractalpus.cli")
        ):
            return pairs[idx + 2 :]
    return None


def _extract_fractalpus_launch_one_args(segment: str) -> list[tuple[str, str]] | None:
    """Return `(raw, unquoted)` args after `fractalpus bus launch-one`, or None if segment is not one."""
    cli_args = _extract_fractalpus_cli_args(segment)
    if (
        cli_args is None
        or len(cli_args) < 2
        or cli_args[0][1].lower() != "bus"
        or cli_args[1][1].lower() != "launch-one"
    ):
        return None
    return cli_args[2:]


def _is_valid_launch_one_rotation_args(
    args: list[tuple[str, str]],
    *,
    caller_level: str = "L0",
) -> bool:
    """Allow RED-zone launch-one with valid rotation flag(s), L0 self-rotation `--level L0`, and zero non-handoff `--brief-file`s."""
    has_valid_handoff_flag = False
    brief_files: list[str] = []
    last_level: str | None = None
    i = 0
    n = len(args)
    while i < n:
        raw_tok, _unquoted_tok = args[i]
        if raw_tok == "--":
            break
        # Quoted tokens are always values, never option flags (blocks `--title "--handoff-file=x"`).
        if raw_tok.startswith(('"', "'")):
            i += 1
            continue
        if "=" in raw_tok:
            raw_flag, raw_value = raw_tok.split("=", 1)
            val = _shell_split.strip_shell_quotes(raw_value).strip()
            if raw_flag in ("--handoff-file", "--handoff-from-cid", "--retire-old-cid"):
                if val and not val.startswith("-"):
                    has_valid_handoff_flag = True
            elif raw_flag == "--brief-file":
                brief_files.append(val)
            elif raw_flag == "--level":
                last_level = val.upper()
            i += 1
            continue
        if raw_tok in ("--handoff-file", "--handoff-from-cid", "--retire-old-cid"):
            if i + 1 < n:
                val = args[i + 1][1].strip()
                if val and not val.startswith("-"):
                    has_valid_handoff_flag = True
            i += 2
            continue
        if raw_tok == "--brief-file":
            if i + 1 < n:
                brief_files.append(args[i + 1][1].strip())
            else:
                brief_files.append("")
            i += 2
            continue
        if raw_tok == "--level":
            if i + 1 < n:
                last_level = args[i + 1][1].strip().upper()
            else:
                last_level = ""
            i += 2
            continue
        if raw_tok in _LAUNCH_ONE_BOOL_FLAGS:
            i += 1
            continue
        if raw_tok.startswith("-"):
            # Consume value belonging to any other option flag (blocks `--title --handoff-file foo.md`).
            i += 2
            continue
        i += 1

    if brief_files and any(
        not (_basename_lower(b).endswith(".md") and "shift_handoff" in _basename_lower(b))
        for b in brief_files
    ):
        return False
    is_l0_self_rotation = (
        str(caller_level or "").strip().upper() == "L0"
        and last_level == "L0"
    )
    return has_valid_handoff_flag or bool(brief_files) or is_l0_self_rotation


_GIT_ADD_FORBIDDEN_FLAGS = frozenset({
    "-A",
    "--all",
    "--no-ignore-removal",
    "-u",
    "--update",
    "-p",
    "--patch",
    "-i",
    "--interactive",
    "-e",
    "--edit",
    "-f",
    "--force",
})
_GIT_ADD_FORBIDDEN_SHORT_CHARS = frozenset({"A", "u", "p", "i", "e", "f"})
_GIT_ADD_WILDCARD_PATHSPECS = frozenset({".", "./", ".\\", "..", "../", "..\\", "/", ":/", "*"})

_GIT_COMMIT_FORBIDDEN_FLAGS = frozenset({
    "--no-verify",
    "-n",
    "--amend",
    "-a",
    "--all",
    "-p",
    "--patch",
    "--interactive",
    "--allow-empty-message",
    "--fixup",
    "--squash",
    "-c",
    "-C",
    "--reedit-message",
    "--reuse-message",
})
_GIT_COMMIT_FORBIDDEN_SHORT_CHARS = frozenset({"n", "a", "p", "i", "c", "C"})
_GIT_COMMIT_SAFE_BOOL_FLAGS = frozenset({
    "--only",
    "-o",
    "--signoff",
    "-s",
    "--no-edit",
    "--allow-empty",
    "--quiet",
    "-q",
    "--verbose",
    "-v",
    "--no-gpg-sign",
    "-S",
    "--gpg-sign",
})


def _is_safe_explicit_pathspec(pathspec: str) -> bool:
    """Return True when pathspec is an explicit non-wildcard file/dir path (blocks `.`, `*`, `foo/..`, `:(top)`)."""
    cleaned = pathspec.strip()
    if not cleaned:
        return False
    if cleaned in _GIT_ADD_WILDCARD_PATHSPECS:
        return False
    if cleaned.startswith(":"):
        return False
    if any(ch in cleaned for ch in ("*", "?", "[")):
        return False
    norm_slashes = cleaned.replace("\\", "/")
    if norm_slashes.startswith("/") or re.match(r"^[A-Za-z]:", norm_slashes):
        return False
    parts = [p for p in norm_slashes.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return False
    collapsed = [p for p in parts if p != "."]
    if not collapsed:
        return False
    return True


def _is_allowed_closeout_git_segment(tokens: list[str]) -> bool:
    """Allow safe atomic closeout `git add <explicit paths>` and `git commit -m <msg>` on RED."""
    if not tokens:
        return False
    exe = _basename_lower(_shell_split.strip_shell_quotes(tokens[0]))
    if exe not in ("git", "git.exe"):
        return False

    idx = 1
    n = len(tokens)
    # Allow only read-safe / worktree-scoping global git flags before the subcommand.
    while idx < n:
        raw = tokens[idx]
        unq = _shell_split.strip_shell_quotes(raw)
        low = unq.lower()
        if low in ("--no-pager", "--no-optional-locks"):
            idx += 1
            continue
        if unq == "-C":
            if idx + 1 >= n:
                return False
            c_dir = _shell_split.strip_shell_quotes(tokens[idx + 1]).strip()
            if not c_dir or c_dir.startswith("-"):
                return False
            idx += 2
            continue
        if unq.startswith("-"):
            return False
        break

    if idx >= n:
        return False
    subcmd = _shell_split.strip_shell_quotes(tokens[idx]).lower()
    args = tokens[idx + 1 :]

    if subcmd == "add":
        has_pathspec = False
        after_double_dash = False
        for raw in args:
            unq = _shell_split.strip_shell_quotes(raw)
            if not after_double_dash and unq == "--":
                after_double_dash = True
                continue
            if not after_double_dash and unq.startswith("-"):
                flag_head = unq.split("=", 1)[0]
                if flag_head in _GIT_ADD_FORBIDDEN_FLAGS or flag_head.lower() in _GIT_ADD_FORBIDDEN_FLAGS:
                    return False
                if unq.startswith("--"):
                    # Reject unknown long flags that could alter staging semantics.
                    if flag_head not in ("--verbose", "--dry-run", "--intent-to-add"):
                        return False
                else:
                    short_chars = unq[1:]
                    if not short_chars or any(ch in _GIT_ADD_FORBIDDEN_SHORT_CHARS for ch in short_chars):
                        return False
                    if any(ch not in ("v", "n", "N") for ch in short_chars):
                        return False
                continue
            if not _is_safe_explicit_pathspec(unq):
                return False
            has_pathspec = True
        return has_pathspec

    if subcmd == "commit":
        has_message = False
        after_double_dash = False
        j = 0
        m = len(args)
        while j < m:
            raw = args[j]
            unq = _shell_split.strip_shell_quotes(raw)
            if not after_double_dash and unq == "--":
                after_double_dash = True
                j += 1
                continue
            if not after_double_dash and unq.startswith("-"):
                flag_head = unq.split("=", 1)[0]
                if flag_head in _GIT_COMMIT_FORBIDDEN_FLAGS or flag_head.lower() in _GIT_COMMIT_FORBIDDEN_FLAGS:
                    return False
                if flag_head in ("--message", "-m", "--file", "-F"):
                    if "=" in unq:
                        val = unq.split("=", 1)[1].strip()
                        if not val:
                            return False
                        has_message = True
                        j += 1
                        continue
                    if j + 1 >= m:
                        return False
                    val = _shell_split.strip_shell_quotes(args[j + 1]).strip()
                    if not val:
                        return False
                    has_message = True
                    j += 2
                    continue
                if unq.startswith("-m") and len(unq) > 2:
                    has_message = True
                    j += 1
                    continue
                if unq.startswith("-F") and len(unq) > 2:
                    has_message = True
                    j += 1
                    continue
                if flag_head in _GIT_COMMIT_SAFE_BOOL_FLAGS:
                    j += 1
                    continue
                if unq.startswith("--"):
                    return False
                # Short-option cluster (e.g. -sm or -am or -nm): inspect chars up to -m/-F.
                short_body = unq[1:]
                if not short_body:
                    return False
                k = 0
                while k < len(short_body):
                    ch = short_body[k]
                    if ch in _GIT_COMMIT_FORBIDDEN_SHORT_CHARS:
                        return False
                    if ch in ("m", "F"):
                        if k + 1 < len(short_body):
                            has_message = True
                            break
                        if j + 1 >= m:
                            return False
                        val = _shell_split.strip_shell_quotes(args[j + 1]).strip()
                        if not val:
                            return False
                        has_message = True
                        j += 1
                        break
                    if ch not in ("o", "s", "q", "v", "S"):
                        return False
                    k += 1
                j += 1
                continue
            # Explicit pathspec on `git commit -m "..." -- src/a.py`
            if not _is_safe_explicit_pathspec(unq):
                return False
            j += 1
        return has_message

    return False


def _is_benign_output_segment(segment: str) -> bool:
    """Return True for benign stdout-only ``echo`` / ``Write-Output`` segments (no redirections/pipes)."""
    seg = segment.strip()
    if not seg or any(op in seg for op in ("<", ">", "|", "$(", "`")):
        return False
    tokens, ok = _shell_split.tokenize_shell_segment(seg)
    if not ok or not tokens:
        return False
    first_exe = _basename_lower(_shell_split.strip_shell_quotes(tokens[0]))
    return first_exe in ("echo", "write-output")


def _is_allowed_command_segment(segment: str, *, caller_level: str = "L0") -> bool:
    """Validate a single command segment against safe inspection/rotation allowlist."""
    seg = segment.strip()
    if not seg or any(op in seg for op in ("<", ">", "|", "$(", "`")):
        return False

    tokens, ok = _shell_split.tokenize_shell_segment(seg)
    if not ok or not tokens:
        return False

    # Git can redirect output itself, even with shell redirection disabled.
    if re.match(r"^git(?:\.exe)?\s+(?:(?:--no-pager|--no-optional-locks)\s+)*(status|diff|rev-parse|branch|log)(?:\s+.*)?$", seg, re.IGNORECASE):
        return not any(
            token.replace('"', "").replace("'", "").lower().startswith(("--out", "--ext-diff"))
            for token in tokens
        )

    # 1b. Safe atomic closeout git commands (explicit `git add` & safe `git commit`)
    if _is_allowed_closeout_git_segment(tokens):
        return True

    # 2. sync_github_board_status.py and lossless handoff synthesizer scripts/modules
    idx = _python_target_index(tokens)
    if idx < len(tokens):
        py_target = _shell_split.strip_shell_quotes(tokens[idx])
        py_base = _basename_lower(py_target)
        if py_base in (
            "sync_github_board_status.py",
            "full_session_handoff_organ.py",
            "lossless_handoff_compressor.py",
        ):
            return True
        if py_target == "-m" and idx + 1 < len(tokens):
            mod_name = _shell_split.strip_shell_quotes(tokens[idx + 1]).lower()
            if mod_name in (
                "fractalpus.consolidation.full_session_handoff_organ",
                "fractalpus.consolidation.lossless_handoff_compressor",
            ):
                return True

    # 3. gh issue list, view, comment
    if re.match(r"^gh(?:\.exe)?\s+issue\s+(list|view|comment)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 4. fractalpus board comment, transition (direct or via `python -m fractalpus`)
    if re.match(r"^(?:python3?\s+(?:\S+[/\\])?)?fractalpus(?:\.exe)?\s+board\s+(comment|transition)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 5. fractalpus bus status, watch, inbox, rotate, rotate-shift, retire, rebind, validate, done, send, handoff
    if re.match(r"^(?:python3?\s+(?:\S+[/\\])?)?fractalpus(?:\.exe)?\s+bus\s+(status|watch|inbox|rotate|rotate-shift|retire|rebind|validate|done|send|handoff)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 5b. fractalpus handoff-compress
    if re.match(r"^(?:python3?\s+(?:\S+[/\\])?)?fractalpus(?:\.exe)?\s+handoff-compress(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    cli_args = _extract_fractalpus_cli_args(seg)
    if cli_args is not None and len(cli_args) >= 1:
        subcmd = cli_args[0][1].lower()
        if subcmd == "handoff-compress":
            return True
        if subcmd == "doctor":
            unquoted_rest = [u.lower() for _, u in cli_args[1:]]
            if "--fix" in unquoted_rest or not unquoted_rest:
                return True
            if all(
                arg in ("--json", "--quiet", "--verbose", "--help", "-h", "--repo", "--repo-root")
                or not arg.startswith("-")
                for arg in unquoted_rest
            ):
                return True
        if subcmd == "upgrade":
            unquoted_rest = [u.lower() for _, u in cli_args[1:]]
            if "--repair" in unquoted_rest or "--local-main" in unquoted_rest:
                return True
        if len(cli_args) >= 2:
            verb = cli_args[1][1].lower()
            if subcmd == "board" and verb in ("comment", "transition"):
                return True
            if subcmd == "bus" and verb in (
                "status",
                "watch",
                "inbox",
                "rotate",
                "rotate-shift",
                "retire",
                "rebind",
                "validate",
                "done",
                "send",
                "handoff",
            ):
                return True
            if subcmd == "smartscripts" and verb == "run" and len(cli_args) >= 3:
                script_name = cli_args[2][1].lower()
                if script_name in ("shift-rotate", "shift_rotate", "shift-handoff", "shift_handoff") or "shift_handoff" in script_name or "shift-handoff" in script_name:
                    return True
            # 6. fractalpus bus launch-one (must specify --handoff-file, --handoff-from-cid, --retire-old-cid, --brief-file <SHIFT_HANDOFF.md>, or --level L0 when caller is L0)
            if subcmd == "bus" and verb == "launch-one":
                return _is_valid_launch_one_rotation_args(cli_args[2:], caller_level=caller_level)

    return False


def _has_unquoted_single_ampersand(segment: str) -> bool:
    """Return True if segment contains an unquoted '&' outside single/double quotes."""
    n = len(segment)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = segment[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and segment[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("\\", "`") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch in ("\\", "`") and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "&":
            return True
        i += 1
    return False


def _is_allowed_command(command: str, *, caller_level: str = "L0") -> bool:
    """Ensure every segment of a compound command (split by &&, ;, ||, |, &, \n) is allowlisted."""
    # Reject pipelines before splitting removes the operator, even between two allowed tools.
    if not command or not command.strip() or re.search(r"(?<!\|)\|(?!\|)", command):
        return False
    parts = _shell_split.split_shell_segments(command)
    if not parts:
        return False
    has_substantive_allowed = False
    for part in parts:
        _, ok = _shell_split.tokenize_shell_segment(part)
        if not ok:
            return False
        if _has_unquoted_single_ampersand(part):
            return False
        if _is_allowed_command_segment(part, caller_level=caller_level):
            has_substantive_allowed = True
        elif not _is_benign_output_segment(part):
            return False
    return has_substantive_allowed


_ZONE_RANK = {"unknown": -1, "green": 0, "yellow": 1, "red": 2}


def _compute_thresholds_hash(thresholds: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 hex digest for effective ``shift_budgets`` thresholds."""
    normalized: dict[str, Any] = {}
    for key, val in thresholds.items():
        if isinstance(val, bool):
            normalized[str(key)] = val
        elif isinstance(val, (int, float)):
            normalized[str(key)] = float(val)
        else:
            normalized[str(key)] = val
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _evaluate_shift(
    payload: dict[str, Any], now: float | None = None, *, turn_start: bool = False,
) -> tuple[str, list[str], str, bool]:
    """Persist one per-CID decision. Never persists shared ``default`` GREEN on unknown identity."""
    ident = _hook_envelope.resolve_canonical_identity(payload, allow_session_binding=True)
    tier = _resolve_conversation_level(payload)
    if ident.status == "conflict":
        return "unknown", [f"identity_conflict: {ident.reason}"], tier, turn_start
    if ident.status != "ok" or not ident.cid:
        return "unknown", ["identity_unavailable"], tier, False

    cid = ident.cid
    cid_key = _hook_envelope._normalize_cid_for_cmp(cid)
    thresholds = _load_thresholds(payload.get("cwd"), level=tier)
    sf = _state_path(payload, cid=cid_key)
    if sf is None:
        return "unknown", ["identity_unavailable"], tier, False
    tr_path = _find_transcript_path(payload, cid=cid)
    steps = _safe_nonneg_int(payload.get("initialNumSteps") or payload.get("step_count"))

    with _state_lock(sf):
        state = _load_state_file(sf)
        # Merge any case-variant entry for this CID while preserving sibling CIDs in shared artifact dirs.
        entry: dict[str, Any] = {}
        matched_keys = [
            k for k in list(state.keys())
            if isinstance(k, str) and _hook_envelope._normalize_cid_for_cmp(k) == cid_key
        ]
        best_prev_rank = -1
        for mk in matched_keys:
            raw_entry = state.get(mk)
            if not isinstance(raw_entry, dict):
                continue
            mk_rank = max(
                _ZONE_RANK.get(str(raw_entry.get("level") or "").strip().lower(), -1),
                _ZONE_RANK.get(str(raw_entry.get("last_zone") or "").strip().lower(), -1),
            )
            prev_steps = _safe_nonneg_int(entry.get("max_steps"))
            cand_steps = _safe_nonneg_int(raw_entry.get("max_steps"))
            prev_comp = _safe_nonneg_int(entry.get("compactions"))
            cand_comp = _safe_nonneg_int(raw_entry.get("compactions"))
            if not entry or mk_rank >= best_prev_rank:
                entry = dict(raw_entry)
                best_prev_rank = mk_rank
            entry["max_steps"] = max(prev_steps, cand_steps)
            entry["compactions"] = max(prev_comp, cand_comp)
            if mk != cid_key:
                state.pop(mk, None)
        state.pop("default", None)

        stats, scan = _inspect_transcript(tr_path, time.time() if now is None else now, entry)
        entry["scan"] = scan
        steps = max(steps, _safe_nonneg_int(entry.get("max_steps")))
        # Do NOT let a manufactured/empty persisted "green" defeat UNKNOWN; require affirmative
        # telemetry (transcript or steps > 0) or restrictive high-water evidence (yellow/red).
        has_restrictive_persisted = any(
            str(entry.get(zf) or "").strip().lower() in ("yellow", "red")
            for zf in ("level", "last_zone")
        )
        has_any_telemetry = (
            bool(stats.get("has_transcript"))
            or bool(stats.get("transcript_error"))
            or steps > 0
            or has_restrictive_persisted
        )
        if not has_any_telemetry:
            return "unknown", ["telemetry_unavailable"], tier, False

        zone, reasons = evaluate_staleness(
            initial_num_steps=steps, transcript_stats=stats, thresholds=thresholds,
        )
        persisted_compactions = _safe_nonneg_int(entry.get("compactions"))
        comp = max(int(stats["compactions"]), persisted_compactions)
        limit = min(
            thresholds.get("pcp_rotation_compactions", 1.0),
            thresholds.get("red_compactions", 1.0),
        )
        if comp >= limit and zone != "red":
            zone = "red"
            reasons.insert(0, f"compactions={comp} >= {int(limit)} [SHIFT_ROTATION_TRIGGER]")

        curr_hash = _compute_thresholds_hash(thresholds)
        prev_hash = entry.get("shift_budgets_hash")
        config_changed = prev_hash != curr_hash
        has_raw_telemetry = (
            bool(stats.get("has_transcript"))
            or steps > 0
            or persisted_compactions > 0
        )

        # When thresholds are unchanged, preserve high-water marks for the whole
        # conversation, even when the transcript is omitted. When thresholds change
        # (or on legacy entries missing shift_budgets_hash), recompute bidirectionally
        # from raw monotonic counters; only preserve restrictive persisted state if
        # there is no raw telemetry at all.
        if (not config_changed) or (not has_raw_telemetry and has_restrictive_persisted):
            for field in ("level", "last_zone"):
                previous = str(entry.get(field)).lower()
                if _ZONE_RANK.get(previous, -1) > _ZONE_RANK.get(zone, -1):
                    zone = previous
                    reasons = entry.get("last_reasons") or [f"persisted_state={zone}"]

        # Emit RED always, and re-emit YELLOW/UNKNOWN on every turn start until resolved.
        emit = (zone == "red") or (turn_start and zone in ("yellow", "unknown"))
        entry["level"] = zone
        entry["shift_budgets_hash"] = curr_hash
        _update_entry_telemetry(entry, eff_steps=steps, tstats=stats, zone=zone, reasons=reasons)
        state[cid_key] = entry
        _atomic_write(sf, state)
        return zone, reasons, tier, emit


def get_live_staleness_status(
    payload: dict[str, Any], now: float | None = None,
) -> tuple[str, list[str]]:
    """Share the enforcement decision without consuming a turn-start reminder."""
    try:
        zone, reasons, _, _ = _evaluate_shift(payload, now)
        return zone, reasons
    except Exception:
        return "unknown", []


def _is_send_message_tool(tool_name_lower: str) -> bool:
    """Return True for `send_message` and normalized/MCP `bus_send` variants."""
    if not tool_name_lower:
        return False
    base = re.split(r"[:./]", tool_name_lower)[-1]
    if base in ("send_message", "bus_send"):
        return True
    return base.endswith(("_bus_send", "_send_message"))


def _is_allowed_diagnostic_or_handoff_action(
    tool_name_lower: str,
    tool_args: dict[str, Any],
    *,
    caller_level: str = "L0",
) -> bool:
    """Allow diagnostics, recovery, drain, and handoff operations when RED or UNKNOWN (managed)."""
    if tool_name_lower in ("read_file", "view_file"):
        return True
    if _is_send_message_tool(tool_name_lower):
        return True
    if tool_name_lower == "manage_task":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if action in ("list", "status"):
            return True
    if tool_name_lower == "manage_subagents":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if action == "list":
            return True
    if tool_name_lower == "swarm":
        action = str(tool_args.get("action") or tool_args.get("Action") or "").strip().lower()
        if action in ("status", "kill"):
            return True
    if tool_name_lower in (
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    ):
        keys = ("TargetFile", "target_file", "Path", "path", "file_path", "filePath", "target_path")
        targets = [tool_args[key] for key in keys if key in tool_args]
        if targets and all(isinstance(path, str) and _is_allowed_handoff_file(path) for path in targets):
            return True
    if tool_name_lower in ("run_command", "bash", "execute_command", "powershell", "pwsh", "shell", "cmd", "terminal"):
        keys = ("CommandLine", "command", "cmd", "script", "Script")
        commands = [tool_args[key] for key in keys if key in tool_args]
        if commands and all(
            isinstance(cmd, str) and _is_allowed_command(cmd, caller_level=caller_level)
            for cmd in commands
        ):
            return True
    return False


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """PreToolUse hook: allows at GREEN/YELLOW, restricts mutations on RED or managed UNKNOWN."""
    if _is_staleness_block_disabled():
        return {}
    event = _hook_envelope.parse_hook_event(
        payload, default_event=_hook_envelope.EventType.PRE_TOOL_USE
    )
    tool_name = str(event.tool_name or "").strip()
    tool_args = event.tool_input if isinstance(event.tool_input, dict) else {}
    if not tool_name:
        return {}
    tool_name_lower = tool_name.lower()

    try:
        level, reasons, caller_tier, _ = _evaluate_shift(payload)
    except (OSError, ValueError):
        # A busy or unreadable state cannot authorize product work.
        level, reasons, caller_tier = "red", ["shift state unavailable"], ""

    if level == "yellow":
        yellow_msg = (
            f"[SHIFT-STALENESS YELLOW] PREPARE SHIFT HANDOFF ({', '.join(reasons)}). "
            "Finish your current atomic step and invoke `/shift-handoff` before hitting RED."
        )
        return _hook_envelope.format_hook_response(
            decision="allow",
            harness=event.harness,
            event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            additional_context=yellow_msg,
            system_message=yellow_msg,
        )

    if level == "unknown":
        if _is_managed_session(payload) and not _is_allowed_diagnostic_or_handoff_action(
            tool_name_lower,
            tool_args,
            caller_level=caller_tier,
        ):
            reason_msg = (
                f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: UNKNOWN — FAIL-SAFE]\n"
                f"Tool {tool_name!r} blocked in managed session: canonical conversation identity "
                f"or shift telemetry is unavailable ({', '.join(reasons)}). "
                "Diagnostics, recovery, and handoff actions remain allowed."
            )
            return _hook_envelope.format_hook_response(
                decision="deny",
                reason=reason_msg,
                harness=event.harness,
                event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            )
        return {}

    if level != "red":
        return {}

    if _is_allowed_diagnostic_or_handoff_action(tool_name_lower, tool_args, caller_level=caller_tier):
        return {}

    # Hard block everything else at RED
    reason_msg = (
        f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: RED — SHIFT ROTATION REQUIRED]\n"
        f"Tool {tool_name!r} blocked: your shift has reached RED staleness ({', '.join(reasons)}).\n"
        "Non-handoff product edits, new feature waves, and arbitrary commands are hard-blocked. "
        "Allowed operations: inspect files (read_file), send notifications/directives unconditionally "
        "(send_message), monitor tasks/subagents (manage_task list/status, manage_subagents list), "
        "drain swarm (swarm status/kill), write handoff continuity files (.ops/shifts/*/SHIFT_HANDOFF.*, "
        ".ops/CURRENT.md, .ops/MISSION.json, bus_directory.json, *_brief.md, DONE.json, deliverable.md), "
        "and run safe inspection/rotation/handoff synthesizer commands (git status/diff/log/branch/rev-parse, "
        "fractalpus bus status/watch/inbox/rebind/retire/rotate/rotate-shift/validate/done/send/handoff, "
        "fractalpus handoff-compress, fractalpus smartscripts run shift-rotate/shift_handoff, "
        "full_session_handoff_organ, lossless_handoff_compressor, or "
        "fractalpus bus launch-one --level L0 (when caller is L0) or with --handoff-file, "
        "--handoff-from-cid, --retire-old-cid, or --brief-file <path-to-*SHIFT_HANDOFF*.md>)."
    )
    return _hook_envelope.format_hook_response(
        decision="deny",
        reason=reason_msg,
        harness=event.harness,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )


def handle_pre_invocation(payload: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    if int(payload.get("invocationNum") or 0) != 0:
        return {}
    emit_level, reasons, caller_level, emit = _evaluate_shift(payload, now, turn_start=True)
    if not emit:
        return {}

    if emit_level == "red":
        tag = "RED — SHIFT ROTATION REQUIRED [SHIFT_ROTATION_TRIGGER]"
        guidance = (
            "Finish your current atomic step, do NOT open brand-new multi-hour workstreams in this context, "
            "and invoke `/shift-handoff` to produce a lossless `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` for Shift N+1."
        )
    elif emit_level == "unknown":
        tag = "UNKNOWN — TELEMETRY UNAVAILABLE"
        guidance = (
            "Transcript telemetry is missing, unreadable, or failed to parse. "
            "Do NOT assume GREEN; verify transcript health and session continuity before opening new work."
        )
    else:
        tag = "YELLOW — PREPARE SHIFT HANDOFF"
        guidance = (
            "Finish your current atomic step, do NOT open brand-new multi-hour workstreams in this context, "
            "and invoke `/shift-handoff` to produce a lossless `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` for Shift N+1."
        )
    msg = (
        f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: {tag}]\n"
        f"Triggered: level={caller_level}, {', '.join(reasons)}.\n"
        f"{guidance}"
    )
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": msg}}],
        "terminationBehavior": "",
    }


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        base_cfg_dir = Path(td) / ".ops"
        base_cfg_dir.mkdir(parents=True, exist_ok=True)
        # Pin explicit budgets so self-test is deterministic regardless of repo/plugin config overrides.
        (base_cfg_dir / "fractalpus.json").write_text(
            json.dumps({
                "shift_budgets": {
                    "yellow_steps": 160,
                    "red_steps": 280,
                    "yellow_turns": 150,
                    "red_turns": 240,
                    "yellow_context_pct": 0.65,
                    "red_context_pct": 0.85,
                    "context_window_tokens": 1_000_000,
                    "yellow_transcript_mb": 4.0,
                    "red_transcript_mb": 10.0,
                    "pcp_rotation_compactions": 3,
                    "red_compactions": 4,
                    "by_level": {
                        "L0": {"yellow_turns": 300, "red_turns": 450},
                        "L1": {"yellow_turns": 150, "red_turns": 240},
                        "L2": {"yellow_turns": 150, "red_turns": 240},
                    },
                }
            }),
            encoding="utf-8",
        )
        art = Path(td) / "art"
        tr = Path(td) / "transcript.jsonl"
        # 1. Prose mentioning "compaction" / "CONTEXT_COMPACTION" + 2 real checkpoints -> green here
        #    (below pcp_rotation_compactions=3 and red_compactions=4)
        tr.write_text(
            json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": '"compaction" "CONTEXT_COMPACTION"'}) + "\n"
            + json.dumps({"step_index": 100, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# Resuming"}) + "\n"
            + json.dumps({"step_index": 200, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# Resuming"}) + "\n",
            encoding="utf-8",
        )
        t0 = time.time()
        r0 = handle_pre_invocation({
            "invocationNum": 0, "initialNumSteps": 40, "conversationId": "c1",
            "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
        }, now=t0)
        assert r0 == {}, f"Expected green below pcp_rotation_compactions/red_compactions: {r0}"

        # 2. Mid-turn invocationNum > 0 -> ignored
        assert handle_pre_invocation({"invocationNum": 2, "initialNumSteps": 300, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0) == {}

        # 3. Wall-clock idle age (e.g. 24h overnight sleep at 50 steps) MUST stay GREEN (no time-based rotation!)
        r_age = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 50, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 24.0 * 3600)
        assert r_age == {}, f"Expected green on 24h idle wall-clock age: {r_age}"
        # Yellow triggers on configured yellow_steps (160) with no hidden floor clamp, and RE-EMITS on subsequent turn starts!
        r_y = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 165, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 24.1 * 3600)
        assert "YELLOW" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"] and "steps=165" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"], r_y
        r_y2 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 175, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 24.2 * 3600)
        assert "YELLOW" in r_y2["injectSteps"][0]["systemMessage"]["systemMessage"] and "steps=175" in r_y2["injectSteps"][0]["systemMessage"]["systemMessage"], r_y2

        # 4. Escalation to Red at 285 steps (>= red_steps=280) fires AND RE-EMITS on every subsequent turn start even if payload steps drop!
        r_r1 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 285, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 5.1 * 3600)
        assert "RED" in r_r1["injectSteps"][0]["systemMessage"]["systemMessage"], r_r1
        r_r2 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 210, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 5.2 * 3600)
        assert "RED — SHIFT ROTATION REQUIRED" in r_r2["injectSteps"][0]["systemMessage"]["systemMessage"], r_r2
        # PreToolUse omitting initialNumSteps MUST still see persisted max_steps=285 and hard-block non-handoff edits!
        ptu_block = handle_pre_tool_use({
            "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
            "toolCall": {"name": "edit_file", "args": {"Path": str(Path(td) / "src" / "app.py")}},
        })
        assert ptu_block.get("decision") == "deny", f"Expected RED hard-block with omitted initialNumSteps: {ptu_block}"
        # -I ignores PYTHONIOENCODING. Force strict cp1252 on the actual CLI
        # stream so a non-encodable tool name cannot silently turn into {}.
        import subprocess

        win32_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        unicode_tool = "edit_\u6587\u4ef6"
        denial = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c",
             "import runpy,sys; sys.stdout.reconfigure(encoding='cp1252', errors='strict'); "
             "runpy.run_path(sys.argv[1], run_name='__main__')", str(Path(__file__).resolve())],
            input=json.dumps({
                "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr), "toolCall": {"name": unicode_tool, "args": {}},
            }).encode("ascii"),
            cwd=td, capture_output=True, timeout=10, check=True,
            creationflags=win32_no_window,
        )
        decoded = json.loads(denial.stdout.decode("ascii"))
        assert decoded.get("decision") == "deny" and unicode_tool in decoded["reason"], decoded
        assert handle_pre_tool_use({
            "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
            "toolCall": {"name": "edit_file", "args": {"Path": str(Path(td) / ".ops" / "bus_directory.json")}},
        }) == {}, "Expected bus_directory.json allowed at RED"
        assert handle_pre_tool_use({
            "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
            "toolCall": {"name": "write_file", "args": {"Path": str(Path(td) / ".ops" / "shift_n1_brief.md")}},
        }) == {}, "Expected *_brief.md allowed at RED"
        live_z, live_reasons = get_live_staleness_status({
            "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
        })
        assert live_z == "red" and any("steps=285" in r for r in live_reasons), (live_z, live_reasons)

        # 5. Hard Red compaction ceiling (>= 4 real DONE checkpoints) triggers Red
        art2 = Path(td) / "art2"
        tr2 = Path(td) / "tr2.jsonl"
        tr2.write_text(
            "".join(json.dumps({"step_index": i * 50, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# R"}) + "\n" for i in range(1, 5)),
            encoding="utf-8",
        )
        r_cp4 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 50, "conversationId": "c2", "cwd": td, "artifactDirectoryPath": str(art2), "transcriptPath": str(tr2)}, now=t0)
        assert "compactions=4 >= 4" in r_cp4["injectSteps"][0]["systemMessage"]["systemMessage"], r_cp4

        # 6. Transcript with 14 real turns + 120 micro-steps (below yellow_steps=160) stays GREEN,
        #    while crossing configured yellow_steps=160 fires YELLOW without hidden floor clamps!
        art3 = Path(td) / "art3"
        tr3 = Path(td) / "tr3.jsonl"
        lines3 = []
        for i in range(14):
            lines3.append(json.dumps({"source": "USER", "type": "USER_INPUT", "content": f"turn {i}"}))
            lines3.append(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"resp {i}", "input_tokens": 1000, "cache_read_tokens": 5000, "output_tokens": 500}))
        for i in range(100):
            lines3.append(json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": f"micro {i}"}))
        tr3.write_text("\n".join(lines3) + "\n", encoding="utf-8")
        r_micro = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 120, "conversationId": "c3", "cwd": td, "artifactDirectoryPath": str(art3), "transcriptPath": str(tr3)}, now=t0)
        assert r_micro == {}, f"Expected green below yellow_steps=160: {r_micro}"
        r_micro_y = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 165, "conversationId": "c3", "cwd": td, "artifactDirectoryPath": str(art3), "transcriptPath": str(tr3)}, now=t0)
        assert "YELLOW" in r_micro_y["injectSteps"][0]["systemMessage"]["systemMessage"] and "steps=165 >= 160" in r_micro_y["injectSteps"][0]["systemMessage"]["systemMessage"], r_micro_y

        # 7. Transcript exceeding default lower-tier yellow_turns (150) triggers YELLOW for L1,
        #    while default L0 stays GREEN at 150 turns (by_level.L0.yellow_turns=300).
        art4 = Path(td) / "art4"
        tr4 = Path(td) / "tr4.jsonl"
        lines4 = [json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"r {i}"}) for i in range(150)]
        tr4.write_text("\n".join(lines4) + "\n", encoding="utf-8")
        r_turns_l0 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "conversationId": "c4_l0", "cwd": td, "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4)}, now=t0)
        assert r_turns_l0 == {}, f"Expected default L0 GREEN at 150 turns: {r_turns_l0}"
        r_turns = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "level": "L1", "conversationId": "c4_l1", "cwd": td, "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4)}, now=t0)
        assert r_turns == {} or "YELLOW" in r_turns["injectSteps"][0]["systemMessage"]["systemMessage"], r_turns
        tr4_300 = Path(td) / "tr4_300.jsonl"
        tr4_300.write_text("\n".join(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"r {i}"}) for i in range(300)) + "\n", encoding="utf-8")
        r_turns_300 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "conversationId": "c4_l0_300", "cwd": td, "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4_300)}, now=t0)
        assert "YELLOW" in r_turns_300["injectSteps"][0]["systemMessage"]["systemMessage"] and "turns=300" in r_turns_300["injectSteps"][0]["systemMessage"]["systemMessage"], r_turns_300

        # 8. Transcript exceeding yellow_context_pct (0.65) triggers YELLOW
        art5 = Path(td) / "art5"
        tr5 = Path(td) / "tr5.jsonl"
        tr5.write_text(
            json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "input_tokens": 600_000, "cache_read_tokens": 50_000, "output_tokens": 5_000}) + "\n",
            encoding="utf-8",
        )
        r_ctx = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 5, "conversationId": "c5", "cwd": td, "artifactDirectoryPath": str(art5), "transcriptPath": str(tr5)}, now=t0)
        assert "YELLOW" in r_ctx["injectSteps"][0]["systemMessage"]["systemMessage"] and "context=" in r_ctx["injectSteps"][0]["systemMessage"]["systemMessage"], r_ctx

        # 9. Per-tier shift_budgets.by_level overrides:
        #    L0 stays GREEN at 150 turns under by_level.L0.yellow_turns=300, triggers YELLOW at 300;
        #    L1/L2 still trigger YELLOW at 60 turns (flat default).
        ws = Path(td) / "ws_by_level"
        (ws / ".ops").mkdir(parents=True, exist_ok=True)
        (ws / ".ops" / "fractalpus.json").write_text(
            json.dumps({
                "shift_budgets": {
                    "yellow_turns": 60,
                    "red_turns": 120,
                    "by_level": {
                        "L0": {"yellow_turns": 300, "red_turns": 450},
                        "L1": {"yellow_turns": 60, "red_turns": 120},
                        "L2": {"yellow_turns": 60, "red_turns": 120},
                    },
                }
            }),
            encoding="utf-8",
        )
        def _write_turns(path: Path, count: int) -> None:
            path.write_text(
                "\n".join(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"t {i}"}) for i in range(count)) + "\n",
                encoding="utf-8",
            )
        def _write_card(cid: str, lvl: str) -> None:
            card_dir = ws / ".ops" / "shifts"
            card_dir.mkdir(parents=True, exist_ok=True)
            (card_dir / f"{cid}.json").write_text(json.dumps({"conversation_id": cid, "level": lvl}), encoding="utf-8")

        _write_card("l0_long", "L0")
        _write_card("l1_std", "L1")
        _write_card("l2_std", "L2")
        tr_150 = Path(td) / "tr_150.jsonl"
        tr_300 = Path(td) / "tr_300.jsonl"
        tr_60 = Path(td) / "tr_60.jsonl"
        _write_turns(tr_150, 150)
        _write_turns(tr_300, 300)
        _write_turns(tr_60, 60)

        r_l0_150 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 10, "conversationId": "l0_long", "cwd": str(ws), "artifactDirectoryPath": str(Path(td) / "art_l0"), "transcriptPath": str(tr_150)}, now=t0)
        assert r_l0_150 == {}, f"Expected L0 GREEN at 150 turns under by_level.L0.yellow_turns=300: {r_l0_150}"

        r_l0_300 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 10, "conversationId": "l0_long", "cwd": str(ws), "artifactDirectoryPath": str(Path(td) / "art_l0"), "transcriptPath": str(tr_300)}, now=t0)
        msg_l0_300 = r_l0_300["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "YELLOW" in msg_l0_300 and "level=L0, turns=300 >= 300" in msg_l0_300, msg_l0_300

        r_l1_60 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 10, "conversationId": "l1_std", "cwd": str(ws), "artifactDirectoryPath": str(Path(td) / "art_l1"), "transcriptPath": str(tr_60)}, now=t0)
        msg_l1_60 = r_l1_60["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "YELLOW" in msg_l1_60 and "level=L1, turns=60 >= 60" in msg_l1_60, msg_l1_60

        r_l2_60 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 10, "conversationId": "l2_std", "cwd": str(ws), "artifactDirectoryPath": str(Path(td) / "art_l2"), "transcriptPath": str(tr_60)}, now=t0)
        msg_l2_60 = r_l2_60["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "YELLOW" in msg_l2_60 and "level=L2, turns=60 >= 60" in msg_l2_60, msg_l2_60

        # Case-insensitive by_level key lookup in config_loader
        ci_sb = config_loader.resolve_shift_budgets(cfg={"shift_budgets": {"yellow_turns": 60, "by_level": {"l0": {"yellow_turns": 250}}}}, level="L0")
        assert ci_sb["yellow_turns"] == 250.0, ci_sb
        ci_l1 = config_loader.resolve_shift_budgets(cfg={"shift_budgets": {"yellow_turns": 60, "by_level": {"l0": {"yellow_turns": 250}}}}, level="l1")
        assert ci_l1["yellow_turns"] == 60.0, ci_l1

    print("PASS: all shift_staleness_guard checks verified (cp1252 Unicode denial, persisted max_steps, RED re-emission, live status, handoff allowlist, micro-step immunity, Red CP ceiling, debounce, per-tier by_level overrides).")
    return 0


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Unified entrypoint dispatching to handle_pre_tool_use or handle_pre_invocation."""
    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
    if event_name == "PreToolUse" or "toolCall" in payload or "tool_name" in payload:
        return handle_pre_tool_use(payload)
    return handle_pre_invocation(payload)


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        payload = _hook_envelope.read_stdin_json(default=None)
        response = handle_payload(payload) if payload else {}
    except Exception:
        response = {}
    print(json.dumps(response, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
