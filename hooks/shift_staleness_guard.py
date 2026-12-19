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

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402

DEFAULT_THRESHOLDS = config_loader.resolve_shift_budgets()


def _load_thresholds(cwd: str | None) -> dict[str, float]:
    return config_loader.resolve_shift_budgets(cwd)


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
    stats = {"size_mb": 0.0, "age_hours": 0.0, "compactions": 0.0}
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
    thresholds = _load_thresholds(payload.get("cwd"))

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
        f"Triggered: {', '.join(reasons)}.\n"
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

    print("PASS: all 7 shift_staleness_guard checks verified (single alert owner, zero wall-clock false triggers, step Yellow/Red, Red CP#4 ceiling, debounce).")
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
