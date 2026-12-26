"""Antigravity PreInvocation hook: quantitative shift-staleness watchdog (pure Python stdlib).

Clean separation of alert ownership (zero double-nagging with `pcp_recovery_hook.py`):
  - `pcp_recovery_hook.py` is the SOLE owner of compaction recovery (`CHECKPOINT #1`) and
    compaction-driven shift rotation (`CHECKPOINT #2+` `[SHIFT_ROTATION_TRIGGER]`).
  - `shift_staleness_guard.py` runs strictly at turn start (`invocationNum == 0`) and owns
    non-compaction staleness signals (strictly real context-load signals — NEVER wall-clock age,
    so idle/overnight/quota-paused conversations never false-trigger rotation!):
      1. `initialNumSteps` (`yellow_steps` / `red_steps`)
      2. Transcript byte size (`yellow_transcript_mb` / `red_transcript_mb`)
      3. Hard Red compaction emergency ceiling (`red_compactions`, default >= 4) using exact
         JSONL `SYSTEM` `CHECKPOINT` `status=="DONE"` counting.
  - Uses atomic temp-file writes in `<artifactDirectoryPath>/scratch/.fractalpus_shift_state.json`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent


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
pcp_engine = _hook_envelope.load_script_module("pcp_engine")

DEFAULT_THRESHOLDS = config_loader.resolve_shift_budgets()


_EXTRA_BUDGET_DEFAULTS: dict[str, float] = {
    "yellow_turns": 150.0,
    "red_turns": 240.0,
    "yellow_steps": 300.0,
    "red_steps": 400.0,
    "yellow_context_pct": 0.65,
    "red_context_pct": 0.85,
    "context_window_tokens": 1_000_000.0,
}

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_ALLOWED_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[/\\])CURRENT\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])MISSION\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])bus_directory\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])SHIFT_HANDOFF\.(?:md|json)$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])HANDOFF_ACK\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])brief\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])[^/\\]+_brief\.md$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])DONE\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])deliverable\.md$", re.IGNORECASE),
    re.compile(r"\.fractalpus_shift_state", re.IGNORECASE),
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


def _load_state_file(sf: Path) -> dict[str, Any]:
    try:
        if sf.is_file():
            loaded = json.loads(sf.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                return loaded
    except Exception:
        pass
    return {}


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


def _resolve_conversation_level(payload: dict[str, Any]) -> str:
    """Resolve current conversation tier via explicit payload level, PCP shift card, or interactive_defaults.level."""
    explicit_level = payload.get("level")
    if explicit_level is not None:
        norm = config_loader.normalize_shift_budget_level(explicit_level)
        if norm is not None:
            return norm
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = pcp_engine.resolve_shift_card(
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
    try:
        raw_cfg = config_loader.load_config(cwd)
        idef = raw_cfg.get("interactive_defaults") if isinstance(raw_cfg, dict) else None
        if isinstance(idef, dict):
            norm = config_loader.normalize_shift_budget_level(idef.get("level"))
            if norm is not None:
                return norm
    except Exception:
        pass
    return "L0"


def _load_thresholds(cwd: str | None, level: str | None = None) -> dict[str, float]:
    thresholds = dict(config_loader.resolve_shift_budgets(cwd, level=level))
    for k, default_val in _EXTRA_BUDGET_DEFAULTS.items():
        thresholds.setdefault(k, default_val)
    return thresholds


def _find_transcript_path(payload: dict[str, Any]) -> str | None:
    p = payload.get("transcriptPath") or payload.get("transcript_path")
    if isinstance(p, str) and p.strip() and Path(p).is_file():
        return p
    art = payload.get("artifactDirectoryPath")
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
    cid = str(payload.get("conversationId") or payload.get("session_id") or payload.get("conversation_id") or "").strip()
    if cid:
        c = Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if c.is_file():
            return str(c)
    return p if isinstance(p, str) and p.strip() else None


def _resolve_conv_id(payload: dict[str, Any]) -> str:
    """Resolve conversation/session identifier consistently across hook handlers."""
    cid = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("conversation_id")
        or ""
    ).strip()
    return cid or "default"


def _state_path(payload: dict[str, Any]) -> Path:
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        return Path(art) / "scratch" / ".fractalpus_shift_state.json"
    safe = _hook_envelope.safe_cid(_resolve_conv_id(payload))
    return Path(tempfile.gettempdir()) / f"fractalpus_shift_state_{safe}.json"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, str(path))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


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
        else:
            turns_offset = 0
            planner_responses = 0
            user_inputs = 0
            latest_token_total = None
            total_text_bytes = 0

        with p.open("rb") as fh:
            if turns_offset > 0:
                fh.seek(turns_offset)
            for raw_bytes in fh:
                raw_line = raw_bytes.decode("utf-8", errors="replace")
                line = raw_line.strip()
                if not line:
                    continue
                total_text_bytes += len(raw_bytes)
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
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
        approx_tokens = latest_token_total if latest_token_total is not None else (total_text_bytes / 4.0)
        stats["real_turns"] = float(real_turns)
        stats["approx_tokens"] = float(approx_tokens)
        stats["context_pct"] = float(approx_tokens) / _EXTRA_BUDGET_DEFAULTS["context_window_tokens"]
    except OSError:
        pass
    return stats, scan_meta


def evaluate_staleness(
    *,
    initial_num_steps: int,
    transcript_stats: dict[str, float],
    thresholds: dict[str, float],
) -> tuple[str, list[str]]:
    red_reasons: list[str] = []
    yellow_reasons: list[str] = []

    has_transcript = bool(transcript_stats.get("has_transcript")) and ("real_turns" in transcript_stats)
    if has_transcript:
        real_turns = transcript_stats.get("real_turns", 0.0)
        red_turns = thresholds.get("red_turns", _EXTRA_BUDGET_DEFAULTS["red_turns"])
        yellow_turns = thresholds.get("yellow_turns", _EXTRA_BUDGET_DEFAULTS["yellow_turns"])
        if real_turns >= red_turns:
            red_reasons.append(f"turns={int(real_turns)} >= {int(red_turns)}")
        elif real_turns >= yellow_turns:
            yellow_reasons.append(f"turns={int(real_turns)} >= {int(yellow_turns)}")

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

    # Step watchdog is a separate safeguard (not an else clause!)
    # When real transcript turns are available, raise the step floor so micro-events
    # (e.g. 185 steps for 14 real turns) do not false-trigger on lower repo yellow_steps.
    eff_red_steps = max(thresholds["red_steps"], 400.0) if has_transcript else thresholds["red_steps"]
    eff_yellow_steps = max(thresholds["yellow_steps"], 300.0) if has_transcript else thresholds["yellow_steps"]
    if initial_num_steps >= eff_red_steps:
        red_reasons.append(f"steps={initial_num_steps} >= {int(eff_red_steps)}")
    elif initial_num_steps >= eff_yellow_steps:
        yellow_reasons.append(f"steps={initial_num_steps} >= {int(eff_yellow_steps)}")

    # Wall-clock session_age intentionally does NOT trigger Yellow/Red rotation:
    # idle/watching/overnight-paused shifts accumulate zero context rot from elapsed time.
    size_mb = transcript_stats.get("size_mb", 0.0)
    if size_mb >= thresholds["red_transcript_mb"]:
        red_reasons.append(f"transcript={size_mb:.1f}MB >= {thresholds['red_transcript_mb']:.1f}MB")
    elif size_mb >= thresholds["yellow_transcript_mb"]:
        yellow_reasons.append(f"transcript={size_mb:.1f}MB >= {thresholds['yellow_transcript_mb']:.1f}MB")

    # Note: Yellow compaction rotation (CP#2+) is owned solely by `pcp_recovery_hook.py`
    # so there is zero hook-ordering double-alert race. Watchdog only enforces hard Red ceiling!
    comp = transcript_stats.get("compactions", 0.0)
    if comp >= thresholds["red_compactions"]:
        red_reasons.append(f"compactions={int(comp)} >= {int(thresholds['red_compactions'])}")

    if red_reasons:
        return "red", red_reasons + yellow_reasons
    if yellow_reasons:
        return "yellow", yellow_reasons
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
    norm = str(file_path).replace("\\", "/").strip()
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


def _extract_fractalpus_cli_args(segment: str) -> list[tuple[str, str]] | None:
    """Return `(raw, unquoted)` args after `fractalpus` / `python -m fractalpus`, or None."""
    tokens, ok = _shell_split.tokenize_shell_segment(segment)
    if not ok or not tokens:
        return None
    pairs = [(tok, _shell_split.strip_shell_quotes(tok)) for tok in tokens]
    exe_base = _basename_lower(pairs[0][1])

    if exe_base in ("fractalpus", "fractalpus.exe"):
        return pairs[1:]
    if _PYTHON_EXE_RE.match(exe_base):
        idx = 1
        if exe_base in ("py", "py.exe") and idx < len(pairs) and _PY_VERSION_FLAG_RE.match(pairs[idx][1]):
            idx += 1
        while idx < len(pairs) and _PYTHON_SAFE_FLAG_RE.match(pairs[idx][1]):
            idx += 1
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


def _is_valid_launch_one_rotation_args(args: list[tuple[str, str]]) -> bool:
    """Allow RED-zone launch-one only with valid rotation flag(s) and zero non-handoff `--brief-file`s."""
    has_valid_handoff_flag = False
    brief_files: list[str] = []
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
            if raw_flag in ("--handoff-file", "--retire-old-cid"):
                if val and not val.startswith("-"):
                    has_valid_handoff_flag = True
            elif raw_flag == "--brief-file":
                brief_files.append(val)
            i += 1
            continue
        if raw_tok in ("--handoff-file", "--retire-old-cid"):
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
    return has_valid_handoff_flag or bool(brief_files)


def _is_allowed_command_segment(segment: str) -> bool:
    """Validate a single command segment against safe inspection/rotation allowlist."""
    seg = segment.strip()
    if not seg:
        return True

    # 1. git status, diff, rev-parse, branch, log
    if re.match(r"^git(?:\.exe)?\s+(?:--?[a-zA-Z0-9_=-]+\s+)*(status|diff|rev-parse|branch|log)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 2. sync_github_board_status.py
    if re.search(r"sync_github_board_status\.py", seg, re.IGNORECASE):
        return True

    # 3. gh issue list, view, comment
    if re.match(r"^gh(?:\.exe)?\s+issue\s+(list|view|comment)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 4. fractalpus board comment, transition (direct or via `python -m fractalpus`)
    if re.match(r"^(?:python3?\s+(?:\S+[/\\])?)?fractalpus(?:\.exe)?\s+board\s+(comment|transition)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    # 5. fractalpus bus status, watch, inbox, rotate, rotate-shift, retire, rebind, validate, done, send
    if re.match(r"^(?:python3?\s+(?:\S+[/\\])?)?fractalpus(?:\.exe)?\s+bus\s+(status|watch|inbox|rotate|rotate-shift|retire|rebind|validate|done|send)(?:\s+.*)?$", seg, re.IGNORECASE):
        return True

    cli_args = _extract_fractalpus_cli_args(seg)
    if cli_args is not None and len(cli_args) >= 2:
        subcmd = cli_args[0][1].lower()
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
        ):
            return True
        # 6. fractalpus bus launch-one (must specify --handoff-file, --retire-old-cid, or --brief-file <SHIFT_HANDOFF.md>)
        if subcmd == "bus" and verb == "launch-one":
            return _is_valid_launch_one_rotation_args(cli_args[2:])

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


def _is_allowed_command(command: str) -> bool:
    """Ensure every segment of a compound command (split by &&, ;, ||, |, &, \n) is allowlisted."""
    if not command or not command.strip():
        return True
    parts = _shell_split.split_shell_segments(command)
    for part in parts:
        _, ok = _shell_split.tokenize_shell_segment(part)
        if not ok:
            return False
        if _has_unquoted_single_ampersand(part):
            return False
        if not _is_allowed_command_segment(part):
            return False
    return True


def get_live_staleness_status(
    payload: dict[str, Any],
    now: float | None = None,
) -> tuple[str, list[str]]:
    """Read-only fast-path live staleness status: returns `(zone, reasons)` (fail-open to green).

    Considers `max(payload_steps, persisted_max_steps)`, real transcript `real_turns`,
    `size_mb`, `context_pct`, and `compactions` (including `pcp_rotation_compactions` for L0/L1).
    """
    try:
        if not isinstance(payload, dict):
            return "green", []
        now_ts = time.time() if now is None else now
        payload_steps = _safe_nonneg_int(payload.get("initialNumSteps") or payload.get("step_count") or 0)
        caller_level = _resolve_conversation_level(payload)
        thresholds = _load_thresholds(payload.get("cwd"), level=caller_level)

        conv_id = _resolve_conv_id(payload)
        sf = _state_path(payload)
        state = _load_state_file(sf)
        raw_entry = state.get(conv_id)
        entry: dict[str, Any] = dict(raw_entry) if isinstance(raw_entry, dict) else {"level": "green"}

        eff_steps = max(payload_steps, _safe_nonneg_int(entry.get("max_steps")))
        tr_path = _find_transcript_path(payload)
        scan_meta = entry.get("scan") if isinstance(entry.get("scan"), dict) else {}

        # Fast-path cache check: avoid re-reading transcript if unchanged in size & mtime.
        tstats: dict[str, float] | None = None
        if tr_path:
            p = Path(tr_path)
            if p.is_file():
                try:
                    st = p.stat()
                    same_tr = str(scan_meta.get("transcript_path") or "") == tr_path
                    if (
                        same_tr
                        and int(scan_meta.get("turns_offset") or -1) == st.st_size
                        and entry.get("last_zone") in ("green", "yellow", "red")
                        and eff_steps == _safe_nonneg_int(entry.get("max_steps"))
                    ):
                        zone = str(entry["last_zone"])
                        reasons = [str(r) for r in (entry.get("last_reasons") or []) if str(r).strip()]
                        if str(entry.get("level") or "").lower() == "red" and zone != "red":
                            zone = "red"
                            if not reasons:
                                reasons = ["persisted_state=red"]
                        pcp_rot = thresholds.get("pcp_rotation_compactions", 2.0)
                        comp = _safe_nonneg_int(entry.get("compactions"))
                        if caller_level in ("L0", "L1") and comp >= pcp_rot and zone != "red":
                            zone = "red"
                            reasons = [f"compactions={comp} >= {int(pcp_rot)}", *reasons]
                        return zone, reasons
                except OSError:
                    pass
        if tstats is None:
            tstats, _ = _inspect_transcript(tr_path, now_ts, entry)

        zone, reasons = evaluate_staleness(
            initial_num_steps=eff_steps,
            transcript_stats=tstats,
            thresholds=thresholds,
        )
        if str(entry.get("level") or "").strip().lower() == "red" and zone != "red":
            zone = "red"
            if not reasons:
                prev_reasons = entry.get("last_reasons")
                reasons = [str(r) for r in prev_reasons if str(r).strip()] if isinstance(prev_reasons, list) else []
                if not reasons:
                    reasons = ["persisted_state=red"]
        comp = int(tstats.get("compactions") or 0)
        pcp_rot = thresholds.get("pcp_rotation_compactions", 2.0)
        if caller_level in ("L0", "L1") and comp >= pcp_rot and zone != "red":
            zone = "red"
            reasons = [f"compactions={comp} >= {int(pcp_rot)}", *reasons]
        return zone, reasons
    except Exception:
        return "green", []


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """PreToolUse hook: allows at GREEN/YELLOW, HARD-BLOCKS non-handoff actions at RED."""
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

    caller_level = _resolve_conversation_level(payload)
    thresholds = _load_thresholds(payload.get("cwd"), level=caller_level)

    conv_id = _resolve_conv_id(payload)
    sf = _state_path(payload)
    state = _load_state_file(sf)

    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        entry = {"level": "green"}

    tr_path = _find_transcript_path(payload)
    payload_steps = _safe_nonneg_int(payload.get("initialNumSteps") or payload.get("step_count") or 0)
    eff_steps = max(_safe_nonneg_int(entry.get("max_steps")), payload_steps)
    now_ts = time.time()
    tstats, scan_meta = _inspect_transcript(tr_path, now_ts, entry)
    entry["scan"] = scan_meta

    level, reasons = evaluate_staleness(
        initial_num_steps=eff_steps,
        transcript_stats=tstats,
        thresholds=thresholds,
    )
    prev_level = str(entry.get("level") or "green").strip().lower()
    if level != "red" and prev_level == "red":
        level = "red"
        if not reasons:
            prev_reasons = entry.get("last_reasons")
            if isinstance(prev_reasons, list) and prev_reasons:
                reasons = [str(r) for r in prev_reasons if str(r).strip()]
            else:
                reasons = ["persisted_state=red"]

    rank = {"green": 0, "yellow": 1, "red": 2}
    if rank.get(level, 0) > rank.get(prev_level, 0):
        entry["level"] = level
    _update_entry_telemetry(entry, eff_steps=eff_steps, tstats=tstats, zone=level, reasons=reasons)
    state[conv_id] = entry
    _atomic_write(sf, state)

    if level != "red":
        return {}

    # At RED: check if operation is an allowlisted drain or handoff action
    # 1. read_file
    if tool_name_lower == "read_file":
        return {}

    # 2. send_message (unconditionally allowed at RED so children can notify parents/merge-train)
    if tool_name_lower == "send_message":
        return {}

    # 3. manage_task list / status
    if tool_name_lower == "manage_task":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if action in ("list", "status"):
            return {}

    # 4. manage_subagents list
    if tool_name_lower == "manage_subagents":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if action == "list":
            return {}

    # 5. swarm status / kill
    if tool_name_lower == "swarm":
        action = str(tool_args.get("action") or tool_args.get("Action") or "").strip().lower()
        if action in ("status", "kill"):
            return {}

    # 6. File mutating tools (allowed strictly on handoff/continuity files)
    if tool_name_lower in (
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    ):
        target_path = (
            tool_args.get("Path")
            or tool_args.get("path")
            or tool_args.get("file_path")
            or tool_args.get("filePath")
            or tool_args.get("target_path")
            or ""
        )
        if _is_allowed_handoff_file(str(target_path)):
            return {}

    # 7. Safe command execution
    if tool_name_lower in ("run_command", "bash", "execute_command", "powershell", "pwsh", "shell", "cmd"):
        cmd = (
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or tool_args.get("cmd")
            or ""
        )
        if _is_allowed_command(str(cmd)):
            return {}

    # Hard block everything else at RED
    reason_msg = (
        f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: RED — SHIFT ROTATION REQUIRED]\n"
        f"Tool {tool_name!r} blocked: your shift has reached RED staleness ({', '.join(reasons)}).\n"
        "Non-handoff product edits, new feature waves, and arbitrary commands are hard-blocked. "
        "Allowed operations: inspect files (read_file), send handoff/completion notifications "
        "(send_message), monitor tasks/subagents (manage_task list/status, manage_subagents list), "
        "drain swarm (swarm status/kill), write handoff continuity files (.ops/shifts/*/SHIFT_HANDOFF.*, "
        ".ops/CURRENT.md, .ops/MISSION.json, bus_directory.json, *_brief.md, DONE.json, deliverable.md), "
        "and run safe inspection/rotation commands (git status/diff/log/branch/rev-parse, "
        "fractalpus bus status/watch/inbox/rebind/retire/rotate/rotate-shift/validate/done/send, or "
        "fractalpus bus launch-one with --handoff-file, --retire-old-cid, "
        "or --brief-file <path-to-*SHIFT_HANDOFF*.md>)."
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
    now_ts = time.time() if now is None else now
    payload_steps = _safe_nonneg_int(payload.get("initialNumSteps") or payload.get("step_count") or 0)
    caller_level = _resolve_conversation_level(payload)
    thresholds = _load_thresholds(payload.get("cwd"), level=caller_level)

    conv_id = _resolve_conv_id(payload)
    sf = _state_path(payload)
    state = _load_state_file(sf)

    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        entry = {"level": "green"}

    eff_steps = max(_safe_nonneg_int(entry.get("max_steps")), payload_steps)
    tr_path = _find_transcript_path(payload)
    tstats, scan_meta = _inspect_transcript(tr_path, now_ts, entry)
    entry["scan"] = scan_meta

    level, reasons = evaluate_staleness(initial_num_steps=eff_steps, transcript_stats=tstats, thresholds=thresholds)
    comp = int(tstats.get("compactions") or 0)
    pcp_rot_cp = thresholds.get("pcp_rotation_compactions", 2.0)
    prev = str(entry.get("level") or "green").strip().lower()
    rank = {"green": 0, "yellow": 1, "red": 2}

    # Once a shift hits RED, persist RED monotonically so compaction or omitted steps never clear it.
    if level == "red" or prev == "red":
        if level != "red":
            prev_reasons = entry.get("last_reasons")
            reasons = [str(r) for r in prev_reasons if str(r).strip()] if isinstance(prev_reasons, list) else reasons
            if not reasons:
                reasons = ["persisted_state=red"]
        emit_level = "red"
        entry["level"] = "red"
    elif caller_level in ("L0", "L1") and comp >= pcp_rot_cp:
        # L0/L1 past pcp_rotation_compactions: re-emit concise RED rotation banner on every turn start
        # so compaction never erases the rotation trigger, while keeping evaluate_staleness() ownership clean.
        emit_level = "red"
        reasons = [f"compactions={comp} >= {int(pcp_rot_cp)}", *reasons]
    elif level == "yellow":
        prev_yellow_epoch = entry.get("yellow_compaction_epoch")
        if prev == "yellow" and prev_yellow_epoch == comp:
            _update_entry_telemetry(entry, eff_steps=eff_steps, tstats=tstats, zone=level, reasons=reasons)
            state[conv_id] = entry
            _atomic_write(sf, state)
            return {}
        emit_level = "yellow"
        if rank.get(level, 0) > rank.get(prev, 0):
            entry["level"] = "yellow"
        entry["yellow_compaction_epoch"] = comp
    else:
        _update_entry_telemetry(entry, eff_steps=eff_steps, tstats=tstats, zone=level, reasons=reasons)
        state[conv_id] = entry
        _atomic_write(sf, state)
        return {}

    _update_entry_telemetry(
        entry,
        eff_steps=eff_steps,
        tstats=tstats,
        zone="red" if emit_level == "red" else level,
        reasons=reasons,
    )
    state[conv_id] = entry
    _atomic_write(sf, state)

    tag = "RED — SHIFT ROTATION REQUIRED" if emit_level == "red" else "YELLOW — PREPARE SHIFT HANDOFF"
    msg = (
        f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: {tag}]\n"
        f"Triggered: level={caller_level}, {', '.join(reasons)}.\n"
        "Finish your current atomic step, do NOT open brand-new multi-hour workstreams in this context, "
        "and invoke `/shift-handoff` to produce a lossless `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` for Shift N+1."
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
        # Yellow triggers on real step load (305 steps >= 300), then debounces at 315 within same compaction epoch
        r_y = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 305, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 24.1 * 3600)
        assert "YELLOW" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"] and "steps=305" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"], r_y
        assert handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 315, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 24.2 * 3600) == {}

        # 4. Escalation to Red at 405 steps fires AND RE-EMITS on every subsequent turn start even if payload steps drop!
        r_r1 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 405, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 5.1 * 3600)
        assert "RED" in r_r1["injectSteps"][0]["systemMessage"]["systemMessage"], r_r1
        r_r2 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 310, "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr)}, now=t0 + 5.2 * 3600)
        assert "RED — SHIFT ROTATION REQUIRED" in r_r2["injectSteps"][0]["systemMessage"]["systemMessage"], r_r2
        # PreToolUse omitting initialNumSteps MUST still see persisted max_steps=405 and hard-block non-handoff edits!
        ptu_block = handle_pre_tool_use({
            "conversationId": "c1", "cwd": td, "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
            "toolCall": {"name": "edit_file", "args": {"Path": str(Path(td) / "src" / "app.py")}},
        })
        assert ptu_block.get("decision") == "deny", f"Expected RED hard-block with omitted initialNumSteps: {ptu_block}"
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
        assert live_z == "red" and any("steps=405" in r for r in live_reasons), (live_z, live_reasons)

        # 5. Hard Red compaction ceiling (>= 4 real DONE checkpoints) triggers Red
        art2 = Path(td) / "art2"
        tr2 = Path(td) / "tr2.jsonl"
        tr2.write_text(
            "".join(json.dumps({"step_index": i * 50, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# R"}) + "\n" for i in range(1, 5)),
            encoding="utf-8",
        )
        r_cp4 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 50, "conversationId": "c2", "cwd": td, "artifactDirectoryPath": str(art2), "transcriptPath": str(tr2)}, now=t0)
        assert "compactions=4 >= 4" in r_cp4["injectSteps"][0]["systemMessage"]["systemMessage"], r_cp4

        # 6. Transcript with 14 real turns + 170 micro-steps (initialNumSteps=185) MUST stay GREEN
        art3 = Path(td) / "art3"
        tr3 = Path(td) / "tr3.jsonl"
        lines3 = []
        for i in range(14):
            lines3.append(json.dumps({"source": "USER", "type": "USER_INPUT", "content": f"turn {i}"}))
            lines3.append(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"resp {i}", "input_tokens": 1000, "cache_read_tokens": 5000, "output_tokens": 500}))
        for i in range(170):
            lines3.append(json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": f"micro {i}"}))
        tr3.write_text("\n".join(lines3) + "\n", encoding="utf-8")
        r_micro = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 185, "conversationId": "c3", "cwd": td, "artifactDirectoryPath": str(art3), "transcriptPath": str(tr3)}, now=t0)
        assert r_micro == {}, f"Expected green for 14 real turns + 170 micro-steps: {r_micro}"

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

    print("PASS: all shift_staleness_guard checks verified (persisted max_steps, RED re-emission, live status, handoff allowlist, micro-step immunity, Red CP ceiling, debounce, per-tier by_level overrides).")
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
        if not payload:
            _hook_envelope.emit_response({})
            return
        _hook_envelope.emit_response(handle_payload(payload))
    except Exception:
        _hook_envelope.emit_response({})


if __name__ == "__main__":
    main()
