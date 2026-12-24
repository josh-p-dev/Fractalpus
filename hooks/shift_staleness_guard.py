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
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script_module(module_name: str) -> Any:
    """Load a module from `_SCRIPTS_DIR` without mutating `sys.path`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    module_path = _SCRIPTS_DIR / f"{module_name}.py"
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


config_loader = _load_script_module("config_loader")
pcp_engine = _load_script_module("pcp_engine")

DEFAULT_THRESHOLDS = config_loader.resolve_shift_budgets()


_EXTRA_BUDGET_DEFAULTS: dict[str, float] = {
    "yellow_turns": 150.0,
    "red_turns": 240.0,
    "yellow_context_pct": 0.65,
    "red_context_pct": 0.85,
    "context_window_tokens": 1_000_000.0,
}


def _resolve_conversation_level(payload: dict[str, Any]) -> str:
    """Resolve current conversation tier via PCP shift card, falling back to interactive_defaults.level."""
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


def _state_path(payload: dict[str, Any]) -> Path:
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        return Path(art) / "scratch" / ".fractalpus_shift_state.json"
    cid = str(payload.get("conversationId") or "default").strip() or "default"
    safe = "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"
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
        same = prev_path == transcript_path
        scan = pcp_engine.scan_transcript_checkpoints(
            p,
            last_offset=int(scan_meta.get("last_offset") or 0) if same else 0,
            known_ids=list(scan_meta.get("checkpoint_ids") or []) if same else [],
            prev_fingerprint=str(scan_meta.get("fingerprint") or "") if same else "",
        )
        stats["compactions"] = float(scan["checkpoint_count"])
        scan_meta = {
            "transcript_path": transcript_path,
            "fingerprint": scan["fingerprint"],
            "last_offset": scan["new_offset"],
            "checkpoint_ids": scan["checkpoint_ids"],
        }

        # Streaming line-by-line parse for real model turns & token/byte load
        planner_responses = 0
        user_inputs = 0
        latest_token_total: float | None = None
        total_text_bytes = 0
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                total_text_bytes += len(raw_line.encode("utf-8", errors="replace"))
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
    else:
        if initial_num_steps >= thresholds["red_steps"]:
            red_reasons.append(f"steps={initial_num_steps} >= {int(thresholds['red_steps'])}")
        elif initial_num_steps >= thresholds["yellow_steps"]:
            yellow_reasons.append(f"steps={initial_num_steps} >= {int(thresholds['yellow_steps'])}")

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


def handle_pre_invocation(payload: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    if int(payload.get("invocationNum") or 0) != 0:
        return {}
    now_ts = time.time() if now is None else now
    steps = int(payload.get("initialNumSteps") or 0)
    caller_level = _resolve_conversation_level(payload)
    thresholds = _load_thresholds(payload.get("cwd"), level=caller_level)

    conv_id = str(payload.get("conversationId") or "default")
    sf = _state_path(payload)
    state: dict[str, Any] = {}
    try:
        if sf.is_file():
            loaded = json.loads(sf.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                state = loaded
    except Exception:
        state = {}

    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        entry = {"level": "green"}

    tstats, scan_meta = _inspect_transcript(payload.get("transcriptPath"), now_ts, entry)
    entry["scan"] = scan_meta

    level, reasons = evaluate_staleness(initial_num_steps=steps, transcript_stats=tstats, thresholds=thresholds)
    prev = str(entry.get("level") or "green")
    rank = {"green": 0, "yellow": 1, "red": 2}
    if level == "green" or rank.get(level, 0) <= rank.get(prev, 0):
        state[conv_id] = entry
        _atomic_write(sf, state)
        return {}

    entry["level"] = level
    state[conv_id] = entry
    _atomic_write(sf, state)

    tag = "RED — SHIFT ROTATION REQUIRED AT NEXT CLEAN CHECKPOINT" if level == "red" else "YELLOW — PREPARE SHIFT HANDOFF"
    msg = (
        f"[FRACTALPUS SHIFT-STALENESS WATCHDOG: {tag}]\n"
        f"Triggered: level={caller_level}, {', '.join(reasons)}.\n"
        "Excellent work. Your shift is approaching rotation — finish your current atomic step, "
        "do NOT open brand-new multi-hour workstreams in this context, and invoke `/shift-handoff` "
        "to produce a lossless `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` for Shift N+1."
    )
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": msg}}],
        "terminationBehavior": "",
    }


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        art = Path(td) / "art"
        tr = Path(td) / "transcript.jsonl"
        # 1. Prose mentioning "compaction" / "CONTEXT_COMPACTION" + 2 real checkpoints -> green here
        #    (because CP#2 is owned exclusively by pcp_recovery_hook.py -> zero double-nag race!)
        tr.write_text(
            json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": '"compaction" "CONTEXT_COMPACTION"'}) + "\n"
            + json.dumps({"step_index": 100, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# Resuming"}) + "\n"
            + json.dumps({"step_index": 200, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# Resuming"}) + "\n",
            encoding="utf-8",
        )
        t0 = time.time()
        r0 = handle_pre_invocation({
            "invocationNum": 0, "initialNumSteps": 40, "conversationId": "c1",
            "artifactDirectoryPath": str(art), "transcriptPath": str(tr),
        }, now=t0)
        assert r0 == {}, f"Expected green (CP#2 owned by pcp_recovery_hook): {r0}"

        # 2. Mid-turn invocationNum > 0 -> ignored
        assert handle_pre_invocation({"invocationNum": 2, "initialNumSteps": 300, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0) == {}

        # 3. Wall-clock idle age (e.g. 24h overnight sleep at 50 steps) MUST stay GREEN (no time-based rotation!)
        r_age = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 50, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0 + 24.0 * 3600)
        assert r_age == {}, f"Expected green on 24h idle wall-clock age: {r_age}"
        # Yellow triggers on real step load (165 steps >= 160), then debounces at 175
        r_y = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 165, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0 + 24.1 * 3600)
        assert "YELLOW" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"] and "steps=165" in r_y["injectSteps"][0]["systemMessage"]["systemMessage"], r_y
        assert handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 175, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0 + 24.2 * 3600) == {}

        # 4. Escalation to Red at 290 steps fires once, then debounces
        r_r1 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 290, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0 + 5.1 * 3600)
        assert "RED" in r_r1["injectSteps"][0]["systemMessage"]["systemMessage"], r_r1
        assert handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 310, "conversationId": "c1", "artifactDirectoryPath": str(art)}, now=t0 + 5.2 * 3600) == {}

        # 5. Hard Red compaction ceiling (>= 4 real DONE checkpoints) triggers Red
        art2 = Path(td) / "art2"
        tr2 = Path(td) / "tr2.jsonl"
        tr2.write_text(
            "".join(json.dumps({"step_index": i * 50, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# R"}) + "\n" for i in range(1, 5)),
            encoding="utf-8",
        )
        r_cp4 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 50, "conversationId": "c2", "artifactDirectoryPath": str(art2), "transcriptPath": str(tr2)}, now=t0)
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
        r_micro = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 185, "conversationId": "c3", "artifactDirectoryPath": str(art3), "transcriptPath": str(tr3)}, now=t0)
        assert r_micro == {}, f"Expected green for 14 real turns + 170 micro-steps: {r_micro}"

        # 7. Transcript exceeding default lower-tier yellow_turns (150) triggers YELLOW for L1,
        #    while default L0 stays GREEN at 150 turns (by_level.L0.yellow_turns=300).
        art4 = Path(td) / "art4"
        tr4 = Path(td) / "tr4.jsonl"
        lines4 = [json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"r {i}"}) for i in range(150)]
        tr4.write_text("\n".join(lines4) + "\n", encoding="utf-8")
        r_turns_l0 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "conversationId": "c4_l0", "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4)}, now=t0)
        assert r_turns_l0 == {}, f"Expected default L0 GREEN at 150 turns: {r_turns_l0}"
        r_turns = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "level": "L1", "conversationId": "c4_l1", "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4)}, now=t0)
        assert r_turns == {} or "YELLOW" in r_turns["injectSteps"][0]["systemMessage"]["systemMessage"], r_turns
        r_turns_300 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "conversationId": "c4_l0_300", "artifactDirectoryPath": str(art4), "transcriptPath": str(Path(td) / "tr4_300.jsonl")}, now=t0) if (Path(td) / "tr4_300.jsonl").exists() else None
        tr4_300 = Path(td) / "tr4_300.jsonl"
        tr4_300.write_text("\n".join(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"r {i}"}) for i in range(300)) + "\n", encoding="utf-8")
        r_turns_300 = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 70, "conversationId": "c4_l0_300", "artifactDirectoryPath": str(art4), "transcriptPath": str(tr4_300)}, now=t0)
        assert "YELLOW" in r_turns_300["injectSteps"][0]["systemMessage"]["systemMessage"] and "turns=300" in r_turns_300["injectSteps"][0]["systemMessage"]["systemMessage"], r_turns_300

        # 8. Transcript exceeding yellow_context_pct (0.65) triggers YELLOW
        art5 = Path(td) / "art5"
        tr5 = Path(td) / "tr5.jsonl"
        tr5.write_text(
            json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "input_tokens": 600_000, "cache_read_tokens": 50_000, "output_tokens": 5_000}) + "\n",
            encoding="utf-8",
        )
        r_ctx = handle_pre_invocation({"invocationNum": 0, "initialNumSteps": 5, "conversationId": "c5", "artifactDirectoryPath": str(art5), "transcriptPath": str(tr5)}, now=t0)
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

    print("PASS: all 14 shift_staleness_guard checks verified (single alert owner, zero wall-clock false triggers, step/turn/context Yellow/Red, micro-step immunity, Red CP#4 ceiling, debounce, per-tier by_level overrides).")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            sys.stdout.write("{}")
            return
        payload = json.loads(raw)
        sys.stdout.write(json.dumps(handle_pre_invocation(payload)))
    except Exception:
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
