"""Behavioral tests for L0 self-rotation allowed under RED lock (P54).

Exercises `hooks.shift_staleness_guard.handle_pre_tool_use` and
`hooks.pre_tool_use_dispatcher.dispatch_pre_tool_use` against a real
`tmp_path` repository, shift card, and RED-triggering transcript.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hooks.pre_tool_use_dispatcher import dispatch_pre_tool_use
from hooks.shift_staleness_guard import handle_pre_tool_use

_L0_CID = "11111111-2222-3333-4444-555555555555"
_L1_CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _setup_red_lock_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cid: str,
    level: str,
) -> tuple[Path, Path, Path]:
    """Create a real tmp_path repo, shift card, and RED-triggering transcript."""
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    active_dir = ops_dir / "shifts" / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    (active_dir / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": level, "status": "active"}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    level: {
                        "red_compactions": 1,
                        "pcp_rotation_compactions": 1,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    art_dir = tmp_path / "artifact"
    (art_dir / "scratch").mkdir(parents=True, exist_ok=True)

    transcript = art_dir / "transcript.jsonl"
    # Default red_compactions is 1: two completed checkpoints guarantees RED.
    cp1 = json.dumps(
        {
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "step_index": 100,
            "content": "checkpoint done",
        }
    )
    cp2 = json.dumps(
        {
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "step_index": 200,
            "content": "checkpoint done",
        }
    )
    transcript.write_text(f"{cp1}\n{cp2}\n", encoding="utf-8")

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.delenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", raising=False)
    return repo, art_dir, transcript


def _make_payload(
    *,
    repo: Path,
    art_dir: Path,
    transcript: Path,
    cid: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "conversationId": cid,
        "cwd": str(repo),
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(art_dir),
        "transcriptPath": str(transcript),
        "tool_name": tool_name,
        "tool_input": tool_input,
    }


def _is_denied(resp: dict[str, Any]) -> bool:
    return str(resp.get("decision") or "").strip().lower() == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "fractalpus bus launch-one --level L0 --role coordinator --slot l0_next",
        'fractalpus bus launch-one --role coordinator --level=L0 --title "Shift N+1"',
        'python -m fractalpus bus launch-one --title "Shift N+1" --level L0',
        f"fractalpus bus rotate-shift --cid {_L0_CID}",
        "python -m fractalpus bus rotate-shift",
    ],
)
def test_l0_red_lock_allows_self_rotation_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    repo, art_dir, transcript = _setup_red_lock_env(
        tmp_path, monkeypatch, cid=_L0_CID, level="L0"
    )
    payload = _make_payload(
        repo=repo,
        art_dir=art_dir,
        transcript=transcript,
        cid=_L0_CID,
        tool_name="run_command",
        tool_input={"CommandLine": command},
    )

    guard_resp = handle_pre_tool_use(payload)
    assert not _is_denied(guard_resp), f"guard denied {command!r}: {guard_resp}"

    disp_resp = dispatch_pre_tool_use(payload, allow_native=False)
    assert not _is_denied(disp_resp), f"dispatcher denied {command!r}: {disp_resp}"


@pytest.mark.parametrize(
    ("tool_name", "rel_path"),
    [
        ("write_file", ".ops/shifts/SHIFT_HANDOFF.md"),
        ("edit_file", ".ops/shifts/SHIFT_HANDOFF.md"),
        ("write_file", ".ops/shifts/SHIFT_HANDOFF.json"),
        ("edit_file", ".ops/shifts/SHIFT_HANDOFF.json"),
    ],
)
def test_l0_red_lock_allows_shift_handoff_file_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    rel_path: str,
) -> None:
    repo, art_dir, transcript = _setup_red_lock_env(
        tmp_path, monkeypatch, cid=_L0_CID, level="L0"
    )
    target = repo / rel_path
    tool_input = (
        {"Path": str(target), "Content": "handoff"}
        if tool_name == "write_file"
        else {"Path": str(target), "Target": "old", "Replacement": "new"}
    )
    payload = _make_payload(
        repo=repo,
        art_dir=art_dir,
        transcript=transcript,
        cid=_L0_CID,
        tool_name=tool_name,
        tool_input=tool_input,
    )

    guard_resp = handle_pre_tool_use(payload)
    assert not _is_denied(guard_resp), f"guard denied {tool_name} {rel_path}: {guard_resp}"

    disp_resp = dispatch_pre_tool_use(payload, allow_native=False)
    assert not _is_denied(disp_resp), f"dispatcher denied {tool_name} {rel_path}: {disp_resp}"


@pytest.mark.parametrize(
    "command",
    [
        "fractalpus bus launch-one --level L1 --role coordinator",
        "fractalpus bus launch-one --level L2 --role coordinator",
        "fractalpus bus launch-one --level L3 --role coordinator",
        'fractalpus bus launch-one --title "--level L0" --level L1',
        "fractalpus bus launch-one --level L0 --level L1",
        "pytest tests/",
    ],
)
def test_l0_red_lock_blocks_non_l0_launches_and_unrelated_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    repo, art_dir, transcript = _setup_red_lock_env(
        tmp_path, monkeypatch, cid=_L0_CID, level="L0"
    )
    payload = _make_payload(
        repo=repo,
        art_dir=art_dir,
        transcript=transcript,
        cid=_L0_CID,
        tool_name="run_command",
        tool_input={"CommandLine": command},
    )

    guard_resp = handle_pre_tool_use(payload)
    assert guard_resp.get("decision") == "deny", f"guard allowed {command!r}: {guard_resp}"

    disp_resp = dispatch_pre_tool_use(payload, allow_native=False)
    assert disp_resp.get("decision") == "deny", f"dispatcher allowed {command!r}: {disp_resp}"


def test_l0_red_lock_blocks_arbitrary_source_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, art_dir, transcript = _setup_red_lock_env(
        tmp_path, monkeypatch, cid=_L0_CID, level="L0"
    )
    target = repo / "src" / "app.py"
    payload = _make_payload(
        repo=repo,
        art_dir=art_dir,
        transcript=transcript,
        cid=_L0_CID,
        tool_name="write_file",
        tool_input={"Path": str(target), "Content": "print('nope')\n"},
    )

    guard_resp = handle_pre_tool_use(payload)
    assert guard_resp.get("decision") == "deny", f"guard allowed src/app.py: {guard_resp}"

    disp_resp = dispatch_pre_tool_use(payload, allow_native=False)
    assert disp_resp.get("decision") == "deny", f"dispatcher allowed src/app.py: {disp_resp}"


def test_non_l0_shift_under_red_lock_blocks_launch_one_level_l0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, art_dir, transcript = _setup_red_lock_env(
        tmp_path, monkeypatch, cid=_L1_CID, level="L1"
    )
    payload = _make_payload(
        repo=repo,
        art_dir=art_dir,
        transcript=transcript,
        cid=_L1_CID,
        tool_name="run_command",
        tool_input={"CommandLine": "fractalpus bus launch-one --level L0"},
    )

    guard_resp = handle_pre_tool_use(payload)
    assert guard_resp.get("decision") == "deny", f"guard allowed L1->L0 launch: {guard_resp}"

    disp_resp = dispatch_pre_tool_use(payload, allow_native=False)
    assert disp_resp.get("decision") == "deny", f"dispatcher allowed L1->L0 launch: {disp_resp}"
