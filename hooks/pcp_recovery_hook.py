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


def _primary_and_fallback_state_files(payload: dict[str, Any]) -> list[Path]:
    cid = str(payload.get("conversationId") or "default").strip() or "default"
    safe_cid = "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"
    out: list[Path] = []
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        out.append(Path(art) / "scratch" / ".pcp_state.json")
    out.append(Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")
    return out


def _default_state(conv_id: str, transcript_path: str) -> dict[str, Any]:
    return {
        "schema_version": "1.1",
        "conversation_id": conv_id,
        "transcript_path": transcript_path,
        "fingerprint": "",
        "last_offset": 0,
        "checkpoint_ids": [],
        "injected_checkpoint_ids": [],
        "checkpoint_count": 0,
        "rotation_triggered_at_count": 0,
        "last_injected_utc": "",
    }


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
            return merged
        except Exception:
            continue
    return _default_state(conv_id, transcript_path)


def _save_state(paths: list[Path], state: dict[str, Any]) -> bool:
    for path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(state, indent=2) + "\n")
                os.replace(tmp, str(path))
                return True
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            continue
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
    injected_ids: list[str] = [] if scan["replaced"] else list(state.get("injected_checkpoint_ids") or [])
    injected_set = set(injected_ids)
    all_ids: list[str] = list(scan["checkpoint_ids"])
    uninjected = [cp_id for cp_id in all_ids if cp_id not in injected_set]

    state["fingerprint"] = scan["fingerprint"]
    state["last_offset"] = scan["new_offset"]
    state["checkpoint_ids"] = all_ids
    state["checkpoint_count"] = len(all_ids)

    if not uninjected:
        if scan["new_offset"] != prev_offset or scan["replaced"]:
            state["injected_checkpoint_ids"] = injected_ids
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
