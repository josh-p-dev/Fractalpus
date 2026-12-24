"""Unit tests for Wave 20e stall-immunity guards, spool filter, and CLI contracts."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
if str(REPO_ROOT / "hooks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "hooks"))

from hooks import fractal_topology_guard as topo_guard  # noqa: E402
from hooks import tool_output_spooled_filter as spool_filter  # noqa: E402
from hooks import wire_lexicon_guard as wire_guard  # noqa: E402
from scripts import invoke_astra_portable as astra  # noqa: E402
from scripts import org_bus  # noqa: E402


# ---------------------------------------------------------------------------
# 1. hooks/tool_output_spooled_filter.py + hooks.json registration
# ---------------------------------------------------------------------------

def test_spool_filter_passthrough_under_4kb(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spools"
    ledger_path = tmp_path / "ledger.jsonl"
    raw = "ok: 12 passed in 0.14s\n"
    res = spool_filter.filter_tool_output(
        raw,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        live=False,
        log_ledger=False,
    )
    assert res["spooled"] is False
    assert res["verdict"] == "passthrough"
    assert res["reason"] == "below_threshold"
    assert res["text"] == raw
    assert not spool_dir.exists() or list(spool_dir.iterdir()) == []


def test_spool_filter_lossless_sha256_spool_over_4kb(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spools"
    ledger_path = tmp_path / "ledger.jsonl"
    raw = (
        "pytest output header\n"
        "FAILED tests/test_demo.py::test_x - AssertionError: boom\n"
        "exit code: 1\n"
        + ("log line padding abcdef1234567890\n" * 200)
    )
    expected_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    res = spool_filter.filter_tool_output(
        raw,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        live=False,
        log_ledger=False,
    )
    assert res["spooled"] is True
    spool_file = spool_dir / f"{expected_sha}.txt"
    assert spool_file.is_file()
    assert spool_file.read_text(encoding="utf-8") == raw
    card = res["card"]
    assert "[SPOOL RECEIPT]" in card
    assert expected_sha in card or str(spool_file) in card
    assert len(card.encode("utf-8")) <= spool_filter.TARGET_CARD_MAX_BYTES


def test_hooks_json_registers_tool_output_spooled_filter() -> None:
    hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    # NC-W1 single-fire: no standalone duplicate registration in hooks.json;
    # delegated via hooks/post_tool_use.py on PostToolUse run_command.
    assert "fractalpus-tool-output-spooled-filter" not in hooks_cfg
    entry = hooks_cfg.get("fractalpus-post-tool-use-done")
    assert isinstance(entry, dict)
    assert entry.get("enabled") is True
    post_hooks = entry.get("PostToolUse")
    assert isinstance(post_hooks, list) and post_hooks
    run_cmd_matchers = [h for h in post_hooks if h.get("matcher") == "run_command"]
    assert run_cmd_matchers, "Expected PostToolUse matcher 'run_command'"
    commands = [
        inner.get("command", "")
        for h in run_cmd_matchers
        for inner in (h.get("hooks") or [])
    ]
    assert any("post_tool_use.py" in cmd for cmd in commands)
    post_tool_src = (REPO_ROOT / "hooks" / "post_tool_use.py").read_text(encoding="utf-8")
    assert "tool_output_spooled_filter.py" in post_tool_src


# ---------------------------------------------------------------------------
# 2. scripts/org_bus.py — parent CID resolution, validation, watch
# ---------------------------------------------------------------------------

def test_org_bus_env_parent_cid_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("FRACTALPUS_CONVERSATION_ID", "22222222-2222-2222-2222-222222222222")
    assert org_bus._resolve_env_parent_cid() == "11111111-1111-1111-1111-111111111111"

    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    assert org_bus._resolve_env_parent_cid() == "22222222-2222-2222-2222-222222222222"

    monkeypatch.delenv("FRACTALPUS_CONVERSATION_ID", raising=False)
    assert org_bus._resolve_env_parent_cid() == ""


def test_org_bus_invalid_explicit_parent_cid_fails_closed_with_hint(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    real_cid = "aaaaaaaa-bbbb-cccc-dddd-1234567890ab"
    (shifts_dir / "l1.json").write_text(
        json.dumps({"conversation_id": real_cid, "slot": "L1-Alpha"}),
        encoding="utf-8",
    )
    typo_cid = "aaaaaaaa-bbbb-cccc-dddd-1234567890ac"
    with mock.patch.object(org_bus, "get_conv_state", side_effect=RuntimeError("not found")):
        ok, err = org_bus._validate_explicit_parent_cid(
            typo_cid,
            shifts_dir=shifts_dir,
            allow_unverified=False,
        )
    assert ok is False
    assert "did you mean" in err.lower()
    assert real_cid in err

    # Escape hatch allows unverified parent CIDs.
    ok_esc, err_esc = org_bus._validate_explicit_parent_cid(
        typo_cid,
        shifts_dir=shifts_dir,
        allow_unverified=True,
    )
    assert ok_esc is True
    assert err_esc == ""


def test_org_bus_cmd_launch_returns_exit_2_on_invalid_parent_cid(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    real_cid = "abcdef12-3456-7890-abcd-ef1234567890"
    (shifts_dir / "l1.json").write_text(
        json.dumps({"conversation_id": real_cid, "slot": "L1-Owner"}),
        encoding="utf-8",
    )
    manifest = tmp_path / "MANIFEST.json"
    manifest.write_text(json.dumps({"project_id": "proj-1", "conversations": []}), encoding="utf-8")
    ns = argparse.Namespace(
        manifest=str(manifest),
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        parent_cid="abcdef12-3456-7890-abcd-ef1234567891",
        allow_unverified_parent=False,
    )
    with mock.patch.object(org_bus, "get_conv_state", side_effect=RuntimeError("missing")):
        rc = org_bus.cmd_launch(ns)
    assert rc == 2
    err = capsys.readouterr().err
    assert "did you mean" in err.lower()
    assert real_cid in err


def test_org_bus_watch_parent_cid_detects_stall_delivery_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    parent_cid = "11111111-aaaa-bbbb-cccc-000000000001"
    child_cid = "22222222-aaaa-bbbb-cccc-000000000002"
    done_path = tmp_path / "out" / "DONE.json"
    (shifts_dir / "child.json").write_text(
        json.dumps(
            {
                "conversation_id": child_cid,
                "parent_conversation_id": parent_cid,
                "slot": "L2-Child",
                "done_sentinel": str(done_path),
            }
        ),
        encoding="utf-8",
    )
    ns = argparse.Namespace(
        parent_cid=parent_cid,
        manifest="",
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        poll_interval=0.05,
        max_wait=1.0,
    )
    with mock.patch.object(org_bus, "get_conv_state", return_value="CASCADE_RUN_STATUS_IDLE"), \
         mock.patch.object(org_bus, "_detect_delivery_failure", return_value="recipient_not_found"):
        rc = org_bus.cmd_watch(ns)
    assert rc == 1
    out = capsys.readouterr().out.strip()
    event = json.loads(out)
    assert event["event"] == "STALL_DELIVERY_FAILURE"
    assert event["child_cid"] == child_cid
    assert event["reason"] == "recipient_not_found"


# ---------------------------------------------------------------------------
# 3. hooks/wire_lexicon_guard.py — UUID typo denial & fail-open cases
# ---------------------------------------------------------------------------

def test_wire_guard_blocks_typo_uuid_with_exact_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    real_parent = "11111111-2222-3333-4444-555555555555"
    child_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    (shifts_dir / "child.json").write_text(
        json.dumps(
            {
                "slot": "L2-Builder",
                "conversation_id": child_cid,
                "parent_conversation_id": real_parent,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(wire_guard, "DEFAULT_SHIFTS_DIR", shifts_dir)

    # Close typo match (prefix / edit distance)
    typo_payload = {
        "cwd": str(tmp_path),
        "hook_event_name": "PreToolUse",
        "tool_name": "send_message",
        "tool_input": {
            "Recipient": "11111111-2222-3333-4444-555555555556",
            "Message": "!FWP1@abc|DONE|x=0",
        },
    }
    res_audit = wire_guard.evaluate_hook_payload(typo_payload, mode="audit", audit_path=tmp_path / "audit.jsonl")
    assert res_audit["decision"] == "allow"
    assert res_audit["exit_code"] == 0
    assert real_parent in res_audit["reason"]
    assert "slot=L2-Builder" in res_audit["reason"]

    res = wire_guard.evaluate_hook_payload(typo_payload, mode="1", audit_path=tmp_path / "audit.jsonl")
    assert res["decision"] == "deny"
    assert res["exit_code"] == 0
    assert real_parent in res["reason"]
    assert "slot=L2-Builder" in res["reason"]

    # Completely different UUID from a known caller falls back to caller's parent_conversation_id
    caller_payload = {
        "cwd": str(tmp_path),
        "hook_event_name": "PreToolUse",
        "conversation_id": child_cid,
        "tool_name": "send_message",
        "tool_input": {
            "Recipient": "99999999-8888-7777-6666-444444444444",
            "Message": "!FWP1@abc|DONE|x=0",
        },
    }
    res_caller = wire_guard.evaluate_hook_payload(caller_payload, mode="1", audit_path=tmp_path / "audit.jsonl")
    assert res_caller["decision"] == "deny"
    assert res_caller["exit_code"] == 0
    assert real_parent in res_caller["reason"]
    assert "slot=L2-Builder" in res_caller["reason"]


def test_wire_guard_fail_open_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Missing shifts dir -> fail open
    missing_dir = tmp_path / "no_such_shifts"
    monkeypatch.setattr(wire_guard, "DEFAULT_SHIFTS_DIR", missing_dir)
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "send_message",
        "tool_input": {
            "Recipient": "11111111-2222-3333-4444-555555555556",
            "Message": "!FWP1@abc|DONE|x=0",
        },
    }
    res = wire_guard.evaluate_hook_payload(payload, mode="audit", audit_path=tmp_path / "audit.jsonl")
    assert res["decision"] == "allow"
    assert res["exit_code"] == 0

    # 2. Empty shifts dir -> fail open
    empty_dir = tmp_path / "empty_shifts"
    empty_dir.mkdir()
    monkeypatch.setattr(wire_guard, "DEFAULT_SHIFTS_DIR", empty_dir)
    res_empty = wire_guard.evaluate_hook_payload(payload, mode="audit", audit_path=tmp_path / "audit.jsonl")
    assert res_empty["decision"] == "allow"
    assert res_empty["exit_code"] == 0

    # 3. FRACTALPUS_WIRE_ENFORCE=0 -> fail open immediately
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    real_parent = "11111111-2222-3333-4444-555555555555"
    (shifts_dir / "l1.json").write_text(
        json.dumps({"slot": "L1-Alpha", "conversation_id": real_parent}),
        encoding="utf-8",
    )
    monkeypatch.setattr(wire_guard, "DEFAULT_SHIFTS_DIR", shifts_dir)
    monkeypatch.setenv("FRACTALPUS_WIRE_ENFORCE", "0")
    res_off = wire_guard.evaluate_hook_payload(payload, mode=None, audit_path=tmp_path / "audit.jsonl")
    assert res_off["decision"] == "allow"
    assert res_off["exit_code"] == 0

    # 4. Valid known UUID -> allow
    monkeypatch.setenv("FRACTALPUS_WIRE_ENFORCE", "audit")
    valid_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "send_message",
        "tool_input": {
            "Recipient": real_parent,
            "Message": "!FWP1@abc|DONE|x=0",
        },
    }
    res_ok = wire_guard.evaluate_hook_payload(valid_payload, mode="audit", audit_path=tmp_path / "audit.jsonl")
    assert res_ok["decision"] == "allow"
    assert res_ok["exit_code"] == 0

    # 5. Non-conflicting unknown UUID (no caller card, no close match) -> allow
    unknown_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "send_message",
        "tool_input": {
            "Recipient": "deadbeef-0000-0000-0000-000000000000",
            "Message": "!FWP1@abc|DONE|x=0",
        },
    }
    res_unk = wire_guard.evaluate_hook_payload(unknown_payload, mode="audit", audit_path=tmp_path / "audit.jsonl")
    assert res_unk["decision"] == "allow"
    assert res_unk["exit_code"] == 0


# ---------------------------------------------------------------------------
# 4. hooks/fractal_topology_guard.py + Zero-Unwatched-Wait Law in PCP/SKILL
# ---------------------------------------------------------------------------

def test_topology_guard_l2_cos_exempt_for_ops_commands_only(tmp_path: Path) -> None:
    cos_payload = {
        "conversationId": "l2-cos-test-1",
        "cwd": str(tmp_path),
        "level": "L2",
        "role": "chief_of_staff",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "git status -sb"},
    }
    res_ops = topo_guard.handle_payload(cos_payload)
    assert res_ops.get("permissionDecision") != "deny"
    assert res_ops.get("terminationBehavior") != "block"

    # edit_file on tracked code should still be denied for L2 under strict mode (or via _is_exempt_cos_ops_cmd)
    assert topo_guard._resolve_is_chief_of_staff(cos_payload, tmp_path) is True
    non_cos_payload = {
        "conversationId": "l2-builder-test-1",
        "cwd": str(tmp_path),
        "level": "L2",
        "role": "builder",
    }
    assert topo_guard._resolve_is_chief_of_staff(non_cos_payload, tmp_path) is False
    assert topo_guard._is_exempt_cos_ops_cmd("git status -sb") is True
    assert topo_guard._is_exempt_cos_ops_cmd("gh issue list") is True
    assert topo_guard._is_exempt_cos_ops_cmd("fractalpus board list") is True
    assert topo_guard._is_exempt_cos_ops_cmd("python scripts/org_bus.py status") is True


def test_topology_guard_l1_cos_exempt_past_8_calls(tmp_path: Path) -> None:
    cmd = r"Set-Location D:\Fractalpus; gh pr list"
    assert topo_guard._is_exempt_cos_ops_cmd(cmd) is True
    for _ in range(10):
        res = topo_guard.handle_payload(
            {
                "conversationId": "l1-cos-test-1",
                "cwd": str(tmp_path),
                "level": "L1",
                "role": "chief_of_staff",
                "tool_name": "run_command",
                "tool_input": {"CommandLine": cmd},
            }
        )
        assert res.get("permissionDecision") != "deny"
        assert res.get("terminationBehavior") != "block"


@pytest.mark.parametrize(
    "rel_path",
    [
        "pcp/levels/l0.md",
        "pcp/levels/l1.md",
        "pcp/levels/l2.md",
        "skills/chief-of-staff/SKILL.md",
    ],
)
def test_zero_unwatched_wait_law_present(rel_path: str) -> None:
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    assert "Zero-Unwatched-Wait Law" in text
    assert "fractalpus bus watch" in text


# ---------------------------------------------------------------------------
# 5. scripts/invoke_astra_portable.py — empty prompt guard & git diff synthesis
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["audit", "challenger"])
def test_invoke_astra_empty_prompt_fails_fast_exit_2(mode: str, tmp_path: Path) -> None:
    stderr_buf = io.StringIO()
    with redirect_stderr(stderr_buf):
        rc = astra.main(["--mode", mode, "--cwd", str(tmp_path)])
    assert rc == 2
    err = stderr_buf.getvalue()
    assert f"--mode {mode} requires a non-empty prompt" in err
    assert "--base" in err and "--uncommitted" in err


def test_invoke_astra_base_and_uncommitted_synthesize_prompt(tmp_path: Path) -> None:
    captured: list[str] = []

    def fake_prepare(*, caller_prompt: str, **kwargs):
        captured.append(caller_prompt)
        return caller_prompt

    fake_codex = tmp_path / "no_such_codex.exe"
    with mock.patch.object(astra, "prepare_dispatch_prompt", side_effect=fake_prepare):
        rc_base = astra.main(
            [
                "--mode",
                "audit",
                "--cwd",
                str(tmp_path),
                "--base",
                "main",
                "--codex-exe",
                str(fake_codex),
            ]
        )
        rc_unc = astra.main(
            [
                "--mode",
                "challenger",
                "--cwd",
                str(tmp_path),
                "--uncommitted",
                "--codex-exe",
                str(fake_codex),
            ]
        )
    # Missing codex_exe returns 1 (not 2!), meaning prompt synthesis succeeded.
    assert rc_base == 1
    assert rc_unc == 1
    assert len(captured) == 2
    assert "git diff main...HEAD" in captured[0]
    assert "uncommitted git diff" in captured[1]
