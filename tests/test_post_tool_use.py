"""Unit tests for hooks/post_tool_use.py (Wave 10 K1 / Issue #207)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
HOOK_SCRIPT = HOOKS_DIR / "post_tool_use.py"

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import post_tool_use  # noqa: E402


def _run_hook(stdin_text: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def test_non_matching_tool_is_noop(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-1"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "read_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_matching_tool_non_done_path_is_noop(tmp_path: Path) -> None:
    other = tmp_path / "notes.md"
    other.write_text("hello", encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(other)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_done_json_with_parent_cid_invokes_notifier(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_demo",
            "conversation_id": "child-123",
            "parent_conversation_id": "parent-456",
            "level": "L3",
            "role": "builder",
            "status": "completed",
            "deliverable_path": str(tmp_path / "deliverable.md"),
        }),
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    cid, msg = calls[0]
    assert cid == "parent-456"
    assert "[DONE]" in msg
    assert "slot=l3_demo" in msg
    assert "conversation_id=child-123" in msg


def test_fallback_to_sibling_pcp_card_json(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_card",
            "conversation_id": "child-789",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )
    card = tmp_path / "pcp_card.json"
    card.write_text(json.dumps({"parent_conversation_id": "parent-from-card"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "edit_file", "tool_input": {"TargetFile": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-from-card"
    assert "[DONE]" in calls[0][1]


def test_malformed_json_stdin_fails_open() -> None:
    proc = _run_hook("{not valid json")
    assert proc.returncode == 0


def test_empty_stdin_fails_open() -> None:
    proc = _run_hook("")
    assert proc.returncode == 0


def test_missing_done_file_is_graceful_noop(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist" / "DONE.json"
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"file_path": str(missing)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_notifier_error_is_non_blocking(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-err"}), encoding="utf-8")

    def boom(_cid: str, _msg: str) -> None:
        raise RuntimeError("bus down")

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_to_file", "tool_input": {"path": str(done)}},
        notify_fn=boom,
    )
    assert fired is False


def test_hooks_json_registers_post_tool_use() -> None:
    data = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    entry = data["fractalpus-post-tool-use-done"]
    assert entry["enabled"] is True
    post_hooks = entry["PostToolUse"]
    matchers = {item["matcher"] for item in post_hooks}
    assert {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }.issubset(matchers)
    for item in post_hooks:
        cmds = [h["command"] for h in item["hooks"]]
        assert "python ./hooks/post_tool_use.py" in cmds


def test_dispatches_tool_output_spooled_filter(tmp_path: Path, monkeypatch) -> None:
    import sys

    hooks_dir = str(REPO_ROOT / "hooks")
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import tool_output_spooled_filter

    assert callable(getattr(tool_output_spooled_filter, "handle_post_tool_use", None))

    captured: list[dict] = []
    monkeypatch.setattr(
        tool_output_spooled_filter,
        "handle_post_tool_use",
        lambda payload: captured.append(payload),
    )

    payload = {
        "tool_name": "run_command",
        "tool_output": "x" * 5000,
    }
    fired = post_tool_use.handle_post_tool_use(payload)
    assert fired is False
    assert len(captured) == 1
    assert captured[0] == payload

    # Also verify DONE.json wake-up still works alongside the wired filter.
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-1"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []
    fired_done = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired_done is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-1"
