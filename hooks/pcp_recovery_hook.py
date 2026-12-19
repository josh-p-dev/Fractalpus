"""Antigravity PreInvocation hook: Automatic DRY Role+LevelN Post-Compaction Prompt (PCP) Recovery.

Sole alert owner for compaction (`SYSTEM` `CHECKPOINT`) events. Fires before EVERY model
invocation (including mid-turn `invocationNum > 0`, because Antigravity compaction frequently
fires right after a tool result!):

  - Normal calls (no new `SYSTEM` `CHECKPOINT` `status=="DONE"` in `transcript.jsonl`):
      O(1) stat + incremental byte-offset scan (`< 1 ms` in-process; ~100 ms cold Python spawn
      on Windows) -> returns `{}` (`0` injected tokens).
  - First call after `CHECKPOINT #1`:
      Compiles the DRY Role + LevelN + Project + Shift Card + Live Pins PCP via `pcp_engine`
      and injects it via strict Antigravity protojson `PreInvocationHookResult`.
  - First call after `CHECKPOINT #2+` (or configured `pcp_rotation_compactions` threshold):
      Injects the compiled DRY PCP PLUS `[SHIFT_ROTATION_TRIGGER]`
      ("Excellent work. Your shift is over. The mission continues.").
  - Tracks transcript head fingerprint + seen checkpoint IDs in `.pcp_state.json` (with
    fallback temp state if `artifactDirectoryPath` is unwritable) so replacement transcripts
    re-trigger cleanly while normal subsequent turns debounce to `{}`.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import pcp_engine  # noqa: E402

SCHEMA_VERSION = "1.2"
_MAX_PENDING_CI_CHECKS = 64
_ATOMIC_REPLACE_ATTEMPTS = 5
_ATOMIC_REPLACE_BASE_SLEEP = 0.05

_COMMAND_TOOL_NAMES: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "exec_command",
    "terminal",
    "powershell",
    "cmd",
})
_COMMAND_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "command_line", "Command")
_FILE_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write",
    "edit",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
})
_PATH_ARG_KEYS: tuple[str, ...] = ("Path", "path", "file_path", "TargetFile", "target_file")
_PATCH_ARG_KEYS: tuple[str, ...] = ("patch", "content", "input")

_OPS_CMD_RE = re.compile(
    r"(?:"
    r"\bgh_board\.py\b"
    r"|\bcheck_public_hygiene\.py\b"
    r"|\bpytest\b"
    r"|\bunittest\b"
    r"|\bgh\s+(?:pr|issue|run)\b"
    r"|\bgit\s+(?:-[Cc]\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*(?:status|diff|log|add|commit|push)\b"
    r"|--self-test\b"
    r")",
    re.IGNORECASE,
)
_ORG_BUS_LAUNCH_RE = re.compile(r"\borg_bus\.py\b.{0,120}\blaunch\w*", re.IGNORECASE)
_ORG_BUS_OPS_RE = re.compile(
    r"\borg_bus\.py\b.{0,120}\b(?:validate|watch|retire|close-wave|blackboard)\b",
    re.IGNORECASE,
)
_CI_CMD_RE = re.compile(
    r"(?:\bpytest\b|\bunittest\b|\bcheck_public_hygiene\.py\b|\bgh\s+run\b|\bgh\s+pr\s+checks\b|--self-test\b)",
    re.IGNORECASE,
)
_OPS_TARGET_PATH_RE = re.compile(r"(?:^|/)(?:\.ops(?:/|$)|done\.json$|shift_handoff\.[^/]+$)", re.IGNORECASE)
_PATCH_TARGET_RE = re.compile(r"^\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$", re.MULTILINE)


def _safe_cid(conversation_id: str) -> str:
    cid = str(conversation_id or "default").strip() or "default"
    return "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"


def _is_int_not_bool(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _unwrap_arg_str(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            pass
    return val


def _primary_and_fallback_state_files(payload: dict[str, Any]) -> list[Path]:
    safe_cid = _safe_cid(str(payload.get("conversationId") or "default"))
    out: list[Path] = []
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        out.append(Path(art) / "scratch" / ".pcp_state.json")
    out.append(Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")
    return out


def _default_state(conv_id: str, transcript_path: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "conversation_id": conv_id,
        "transcript_path": transcript_path,
        "fingerprint": "",
        "last_offset": 0,
        "checkpoint_ids": [],
        "injected_checkpoint_ids": [],
        "checkpoint_count": 0,
        "rotation_triggered_at_count": 0,
        "last_injected_utc": "",
        "compactions": 0,
        "steps": 0,
        "ops_steps": 0,
        "strategy_steps": 0,
        "pending_ci_checks": [],
        "ci_commands_seen": 0,
        "ci_failed_count": 0,
        "ci_caught": None,
        "ci_failed": None,
        "ci_passed": None,
        "telemetry_emitted_sig": "",
    }


def _reset_telemetry_accumulators(state: dict[str, Any]) -> None:
    state["compactions"] = 0
    state["steps"] = 0
    state["ops_steps"] = 0
    state["strategy_steps"] = 0
    state["pending_ci_checks"] = []
    state["ci_commands_seen"] = 0
    state["ci_failed_count"] = 0
    state["ci_caught"] = None
    state["ci_failed"] = None
    state["ci_passed"] = None
    state["telemetry_emitted_sig"] = ""


def _load_state(paths: list[Path], conv_id: str, transcript_path: str) -> dict[str, Any]:
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            if data.get("conversation_id") != conv_id:
                continue
            if transcript_path and data.get("transcript_path") and data.get("transcript_path") != transcript_path:
                continue
            merged = _default_state(conv_id, transcript_path)
            merged.update(data)
            if not isinstance(merged.get("pending_ci_checks"), list):
                merged["pending_ci_checks"] = []
            return merged
        except Exception:
            continue
    return _default_state(conv_id, transcript_path)


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, indent=2) + "\n")
        last_exc: PermissionError | None = None
        for attempt in range(_ATOMIC_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, str(path))
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < _ATOMIC_REPLACE_ATTEMPTS:
                    time.sleep(_ATOMIC_REPLACE_BASE_SLEEP * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_state(paths: list[Path], state: dict[str, Any]) -> bool:
    state["schema_version"] = SCHEMA_VERSION
    for path in paths:
        try:
            _atomic_write_json(path, state)
            return True
        except OSError:
            continue
    return False


def _is_ops_target_path(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return False
    return bool(_OPS_TARGET_PATH_RE.search(norm))


def _classify_tool_call(tool_call: dict[str, Any]) -> tuple[str, bool | None]:
    """Classify a transcript tool_call into ('ops'|'strategy', is_ci_cmd_or_none).

    Returns `is_ci_cmd` as a bool ONLY for command-execution calls (which yield a
    corresponding `GENERIC` record with `exit_code`); non-command tools return None
    so `pending_ci_checks` stays FIFO-aligned with real command exit codes.
    """
    raw_name = str(tool_call.get("name") or tool_call.get("tool") or "").strip().lower()
    tool_name = raw_name.rsplit(":", 1)[-1] if ":" in raw_name else raw_name

    raw_args = tool_call.get("args")
    if raw_args is None:
        raw_args = tool_call.get("input")
    if raw_args is None:
        raw_args = tool_call.get("arguments")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            args = parsed if isinstance(parsed, dict) else {}
        except Exception:
            args = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        args = {}

    cmd_text = ""
    for key in _COMMAND_ARG_KEYS:
        if key in args and isinstance(args[key], str):
            candidate = _unwrap_arg_str(args[key]).strip()
            if candidate:
                cmd_text = candidate
                break

    if tool_name in _COMMAND_TOOL_NAMES or cmd_text:
        is_ci_cmd = bool(_CI_CMD_RE.search(cmd_text)) if cmd_text else False
        if cmd_text:
            if "org_bus.py" in cmd_text.lower():
                if _ORG_BUS_LAUNCH_RE.search(cmd_text):
                    return "strategy", is_ci_cmd
                if _ORG_BUS_OPS_RE.search(cmd_text):
                    return "ops", is_ci_cmd
            if _OPS_CMD_RE.search(cmd_text):
                return "ops", is_ci_cmd
        return "strategy", is_ci_cmd

    if tool_name in _FILE_EDIT_TOOL_NAMES:
        if tool_name == "apply_patch":
            patch_text = ""
            for key in _PATCH_ARG_KEYS:
                if key in args and isinstance(args[key], str):
                    patch_text = _unwrap_arg_str(args[key])
                    if patch_text:
                        break
            targets = _PATCH_TARGET_RE.findall(patch_text)
            if targets and all(_is_ops_target_path(t) for t in targets):
                return "ops", None
            return "strategy", None
        for key in _PATH_ARG_KEYS:
            if key in args and isinstance(args[key], str):
                target_path = _unwrap_arg_str(args[key])
                if target_path:
                    return ("ops", None) if _is_ops_target_path(target_path) else ("strategy", None)
        return "strategy", None

    return "strategy", None


def _scan_telemetry_delta(
    transcript_path: str | Path,
    start_offset: int,
    end_offset: int,
    state: dict[str, Any],
) -> None:
    """Incrementally scan only completed bytes `[start_offset : end_offset]` for telemetry."""
    if end_offset <= start_offset:
        return
    try:
        with Path(transcript_path).open("rb") as fh:
            fh.seek(start_offset)
            chunk = fh.read(end_offset - start_offset)
    except OSError:
        return
    if not chunk:
        return

    max_step = int(state.get("steps") or 0)
    ops_steps = int(state.get("ops_steps") or 0)
    strategy_steps = int(state.get("strategy_steps") or 0)
    pending: list[bool] = [bool(x) for x in (state.get("pending_ci_checks") or [])]
    ci_commands_seen = int(state.get("ci_commands_seen") or 0)
    ci_failed_count = int(state.get("ci_failed_count") or 0)
    ci_caught: bool | None = state.get("ci_caught") if isinstance(state.get("ci_caught"), bool) else None
    ci_failed: bool | None = state.get("ci_failed") if isinstance(state.get("ci_failed"), bool) else None
    ci_passed: bool | None = state.get("ci_passed") if isinstance(state.get("ci_passed"), bool) else None

    for raw_line in chunk.splitlines():
        cleaned = raw_line.lstrip(b"\xef\xbb\xbf").strip()
        if not cleaned:
            continue
        try:
            obj = json.loads(cleaned.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        step_idx = obj.get("step_index")
        if _is_int_not_bool(step_idx) and step_idx > max_step:
            max_step = step_idx

        rec_type = obj.get("type")
        if rec_type == "PLANNER_RESPONSE" and isinstance(obj.get("tool_calls"), list):
            for tc in obj["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                bucket, is_ci_cmd = _classify_tool_call(tc)
                if bucket == "ops":
                    ops_steps += 1
                else:
                    strategy_steps += 1
                if is_ci_cmd is not None:
                    pending.append(is_ci_cmd)
                    if len(pending) > _MAX_PENDING_CI_CHECKS:
                        del pending[:-_MAX_PENDING_CI_CHECKS]
        elif rec_type == "GENERIC":
            exit_code = obj.get("exit_code")
            if _is_int_not_bool(exit_code) and pending:
                is_ci = pending.pop(0)
                if is_ci:
                    ci_commands_seen += 1
                    if exit_code != 0:
                        ci_failed_count += 1
                        ci_failed = True
                        ci_caught = True
                        ci_passed = False
                    elif ci_failed is not True:
                        ci_passed = True
                        ci_caught = False
                        ci_failed = False

    state["steps"] = max_step
    state["ops_steps"] = ops_steps
    state["strategy_steps"] = strategy_steps
    state["pending_ci_checks"] = pending
    state["ci_commands_seen"] = ci_commands_seen
    state["ci_failed_count"] = ci_failed_count
    state["ci_caught"] = ci_caught
    state["ci_failed"] = ci_failed
    state["ci_passed"] = ci_passed


def build_telemetry_snapshot(state: dict[str, Any], conversation_id: str = "") -> dict[str, Any]:
    """Build an anti-monkey-paw telemetry snapshot compatible with `rsi_metrics.py`.

    - Always includes `compactions` (int) and `steps` (int).
    - Includes `ops_steps` / `strategy_steps` ONLY when `ops_steps + strategy_steps > 0`.
    - Includes `ci_caught`, `ci_failed`, `ci_passed` ONLY when explicitly bool (never fake False).
    """
    snapshot: dict[str, Any] = {
        "compactions": int(state.get("compactions") or 0),
        "steps": int(state.get("steps") or 0),
    }
    cid = str(conversation_id or state.get("conversation_id") or "").strip()
    if cid:
        snapshot["conversation_id"] = cid
    ops_steps = int(state.get("ops_steps") or 0)
    strategy_steps = int(state.get("strategy_steps") or 0)
    if ops_steps + strategy_steps > 0:
        snapshot["ops_steps"] = ops_steps
        snapshot["strategy_steps"] = strategy_steps
    for key in ("ci_caught", "ci_failed", "ci_passed"):
        val = state.get(key)
        if isinstance(val, bool):
            snapshot[key] = val
    return snapshot


def _write_telemetry_sidecar(card: dict[str, Any], conv_id: str, snapshot: dict[str, Any]) -> bool | None:
    """Atomically write per-conversation telemetry sidecar next to `done_sentinel`.

    Returns:
      - `None` if `done_sentinel` is empty (no sidecar configured)
      - `True` if sidecar was written successfully
      - `False` if parent dir is missing or write failed with `OSError`

    Never creates or modifies `DONE.json`, `SHIFT_HANDOFF.json`, shared `registry.json`,
    or missing parent directories. Any OSError is swallowed so PCP recovery never breaks.
    """
    done_sentinel = str(card.get("done_sentinel") or "").strip()
    if not done_sentinel:
        return None
    try:
        parent = Path(done_sentinel).parent
        if not parent.is_dir():
            return False
        sidecar_path = parent / f"manifest_telemetry_{_safe_cid(conv_id)}.json"
        conv_entry = dict(snapshot)
        conv_entry["conversation_id"] = conv_id or "default"
        _atomic_write_json(
            sidecar_path,
            {
                "schema_version": "1.0",
                "conversations": [conv_entry],
            },
        )
        return True
    except OSError:
        return False


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    transcript_path = payload.get("transcriptPath")
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None

    state_paths = _primary_and_fallback_state_files(payload)
    state = _load_state(state_paths, conv_id, transcript_path)

    scan = pcp_engine.scan_transcript_checkpoints(
        transcript_path,
        last_offset=int(state.get("last_offset") or 0),
        known_ids=list(state.get("checkpoint_ids") or []),
        prev_fingerprint=str(state.get("fingerprint") or ""),
    )
    if not scan["exists"]:
        return {}

    prev_offset = int(state.get("last_offset") or 0)
    new_offset = int(scan["new_offset"])
    replaced = bool(scan["replaced"])
    prev_steps = int(state.get("steps") or 0)
    prev_emitted_sig = str(state.get("telemetry_emitted_sig") or "")
    prev_schema = str(state.get("schema_version") or "")

    raw_init_steps = payload.get("initialNumSteps")
    init_steps = raw_init_steps if (_is_int_not_bool(raw_init_steps) and raw_init_steps >= 0) else 0

    if replaced:
        _reset_telemetry_accumulators(state)
        injected_ids: list[str] = []
        delta_start = 0
    else:
        injected_ids = list(state.get("injected_checkpoint_ids") or [])
        delta_start = prev_offset

    if new_offset > delta_start:
        _scan_telemetry_delta(transcript_path, delta_start, new_offset, state)

    injected_set = set(injected_ids)
    all_ids: list[str] = list(scan["checkpoint_ids"])
    uninjected = [cp_id for cp_id in all_ids if cp_id not in injected_set]

    state["fingerprint"] = scan["fingerprint"]
    state["last_offset"] = new_offset
    state["checkpoint_ids"] = all_ids
    state["checkpoint_count"] = len(all_ids)
    state["compactions"] = len(all_ids)
    state["steps"] = max(int(state.get("steps") or 0), init_steps)

    snapshot = build_telemetry_snapshot(state, conv_id)
    snap_sig = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    telemetry_changed = snap_sig != prev_emitted_sig
    state_changed = (
        replaced
        or new_offset != prev_offset
        or int(state["steps"]) != prev_steps
        or telemetry_changed
        or prev_schema != SCHEMA_VERSION
    )

    if not uninjected:
        if not state_changed:
            return {}
        state["injected_checkpoint_ids"] = injected_ids
        if telemetry_changed:
            ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
            cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
            card, _, _ = pcp_engine.resolve_shift_card(
                conversation_id=conv_id,
                artifact_dir=art_path,
                cwd=cwd,
                workspace_paths=ws_paths,
            )
            wrote = _write_telemetry_sidecar(card, conv_id, snapshot)
            if wrote is not False:
                state["telemetry_emitted_sig"] = snap_sig
        _save_state(state_paths, state)
        return {}

    newest_id = uninjected[-1]
    newest_step = scan["latest_step_index"]
    if newest_step is None and newest_id.startswith("step:"):
        try:
            newest_step = int(newest_id.split(":", 1)[1])
        except ValueError:
            newest_step = None

    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    ws_root = pcp_engine.resolve_workspace_root(cwd, ws_paths)

    card, card_source, _ = pcp_engine.resolve_shift_card(
        conversation_id=conv_id,
        artifact_dir=art_path,
        cwd=cwd,
        workspace_paths=ws_paths,
    )
    rendered = pcp_engine.render_pcp(
        card=card,
        card_source=card_source,
        workspace_root=ws_root,
        checkpoint_count=len(all_ids),
        checkpoint_step=newest_step,
        output_format="markdown",
    )

    if telemetry_changed:
        wrote = _write_telemetry_sidecar(card, conv_id, snapshot)
        if wrote is not False:
            state["telemetry_emitted_sig"] = snap_sig

    state["injected_checkpoint_ids"] = list(all_ids)
    state["last_injected_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if rendered["rotation_triggered"]:
        state["rotation_triggered_at_count"] = len(all_ids)
    _save_state(state_paths, state)

    return {
        "injectSteps": [{"systemMessage": {"systemMessage": rendered["text"]}}],
        "terminationBehavior": "",
    }


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "demo_repo"
        (root / ".ops" / "pcp").mkdir(parents=True)
        (root / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay — SelfTest\n- Zero monkey's paw.\n", encoding="utf-8"
        )
        art = Path(td) / "art"
        tr = Path(td) / "transcript.jsonl"
        cid = "conv-pcp-test-1"

        pcp_engine.mint_shift_card(
            conversation_id=cid,
            level="L1",
            role="coordinator",
            slot="l1_test_shift",
            parent_conversation_id="conv-l0",
            workspace_root=root,
            custom_pins=["Verify CHECKPOINT debounce"],
            strict_index=True,
        )

        # 1. Normal chat mentioning "compaction" + unfinished RUNNING checkpoint -> {}
        tr.write_text(
            json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "let us discuss compaction"}) + "\n"
            + json.dumps({"step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT", "status": "RUNNING", "content": "running"}) + "\n",
            encoding="utf-8",
        )
        base_payload = {
            "conversationId": cid,
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "cwd": str(root),
            "invocationNum": 3,
            "initialNumSteps": 3,
        }
        assert handle_pre_invocation(base_payload) == {}

        # 2. Fast-path in-process check on unchanged file (< 5 ms)
        t0 = time.perf_counter()
        assert handle_pre_invocation(base_payload) == {}
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert dt_ms < 50.0, f"Unexpectedly slow fast-path: {dt_ms:.2f} ms"

        # 3. Mid-turn CHECKPOINT #1 (invocationNum=4!) -> injects DRY PCP without rotation trigger
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 210, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                "created_at": "2026-12-17T22:06:08Z", "content": "# Resuming from a compaction\n...",
            }) + "\n")
        r1 = handle_pre_invocation(dict(base_payload, invocationNum=4, initialNumSteps=211))
        assert list(r1.keys()) == ["injectSteps", "terminationBehavior"] and r1["terminationBehavior"] == ""
        msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "level=L1 | role=coordinator" in msg1
        assert "Verify CHECKPOINT debounce" in msg1
        assert "Zero monkey's paw." in msg1
        assert "[SHIFT_ROTATION_TRIGGER]" not in msg1

        # 4. Immediate next call debounces cleanly to {}
        assert handle_pre_invocation(dict(base_payload, invocationNum=5, initialNumSteps=212)) == {}

        # 5. CHECKPOINT #2 -> injects DRY PCP PLUS [SHIFT_ROTATION_TRIGGER]
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 380, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                "created_at": "2026-12-17T23:10:00Z", "content": "# Resuming from a compaction\n...",
            }) + "\n")
        r2 = handle_pre_invocation(dict(base_payload, invocationNum=0, initialNumSteps=381))
        msg2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[SHIFT_ROTATION_TRIGGER]" in msg2
        assert "Excellent work. Your shift is over. The mission continues." in msg2

        # 6. Next call after CHECKPOINT #2 debounces to {}
        assert handle_pre_invocation(dict(base_payload, invocationNum=1, initialNumSteps=382)) == {}

        # 7. Truncated & replaced transcript with lower step_index=19 MUST re-fire (Astra P1 #5!)
        tr.write_text(
            json.dumps({"step_index": 19, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "fresh"}) + "\n",
            encoding="utf-8",
        )
        r3 = handle_pre_invocation(dict(base_payload, invocationNum=0, initialNumSteps=20))
        assert "checkpoint_step=19" in r3["injectSteps"][0]["systemMessage"]["systemMessage"], r3

    print(f"PASS: all 7 pcp_recovery_hook checks verified (in-process fast-path={dt_ms:.2f} ms, RUNNING ignored, mid-turn CP#1, debounce, CP#2 rotation, transcript-replace reset).")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
        else:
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
