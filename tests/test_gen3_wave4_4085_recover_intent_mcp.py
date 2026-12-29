"""Real behavioral tests for Wave-4C (#4085 / #4163):
Autonomic ``recover-intent`` SessionStart trigger & Living MCP Parity.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from fractalpus.mcp_server.discovery import discover_gen3_organs
from fractalpus.mcp_server.gen3_organs import handoff_capsule_organ, truth_check_organ
from fractalpus.pilots.truth_check.gauntlet_runner import run_truth_check_gauntlet
from fractalpus.recover_intent.mcp_parity import verify_wave4_mcp_parity
from fractalpus.recover_intent.session_trigger import (
    AUTO_TRIGGER_LOCK_REL_PATH,
    evaluate_and_trigger_recover_intent,
    maybe_trigger_recover_intent_on_session_start,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _make_unmined_claude_session(repo_root: Path, claude_root: Path) -> Path:
    """Create a realistic repo-scoped Claude Code JSONL session under *claude_root*."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(repo_root.resolve()).replace("\\", "/")).strip("-").lower()
    proj_dir = claude_root / slug
    proj_dir.mkdir(parents=True, exist_ok=True)
    session_file = proj_dir / "session-wave4c.jsonl"
    record = {
        "type": "user",
        "cwd": str(repo_root.resolve()),
        "timestamp": "2026-12-28T10:00:00Z",
        "message": {
            "role": "user",
            "content": "Please refactor the payment adapter to be idempotent.",
        },
    }
    session_file.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return session_file


def test_session_trigger_no_unmined_intent_does_not_trigger(tmp_path: Path) -> None:
    """When UnminedIntentTriggerV1.should_trigger is False, return clean noop receipt."""
    repo = tmp_path / "clean_repo"
    repo.mkdir()
    empty_roots = {
        "claude_code": tmp_path / "empty_claude",
        "codex_cli": tmp_path / "empty_codex",
        "antigravity": tmp_path / "empty_ag",
    }
    for d in empty_roots.values():
        d.mkdir()

    receipt = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        hook_mode=True,
        use_cache=False,
        extra_roots=empty_roots,
    )
    assert receipt.ok is True
    assert receipt.triggered is False
    assert receipt.mode == "noop"
    assert receipt.debounced is False
    assert receipt.airlocked_read_only is True
    assert not (repo / AUTO_TRIGGER_LOCK_REL_PATH).exists()


def test_session_trigger_airlocked_sync_harvest_and_debounce(tmp_path: Path) -> None:
    """Unmined repo intent triggers Bucket-A airlocked harvest and debounces immediate retries."""
    repo = tmp_path / "brownfield_repo"
    repo.mkdir()
    tracked_file = repo / "app.py"
    tracked_file.write_text("VALUE = 1\n", encoding="utf-8")

    claude_root = tmp_path / "claude_store"
    _make_unmined_claude_session(repo, claude_root)
    empty_codex = tmp_path / "empty_codex"
    empty_ag = tmp_path / "empty_ag"
    empty_codex.mkdir()
    empty_ag.mkdir()
    extra_roots = {
        "claude_code": claude_root,
        "codex_cli": empty_codex,
        "antigravity": empty_ag,
    }

    first = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        hook_mode=True,
        use_cache=False,
        time_budget_ms=500.0,
        debounce_seconds=300.0,
        extra_roots=extra_roots,
    )
    assert first.ok is True
    assert first.triggered is True
    assert first.mode == "sync_harvest"
    assert first.airlocked_read_only is True
    assert first.debounced is False
    assert first.unmined_sessions_detected >= 1
    assert tracked_file.read_text(encoding="utf-8") == "VALUE = 1\n"

    lock_path = repo / AUTO_TRIGGER_LOCK_REL_PATH
    assert lock_path.is_file()
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert lock_data["airlocked_read_only"] is True
    assert lock_data["mode"] == "sync_harvest"

    # Immediate second call must be debounced.
    second = evaluate_and_trigger_recover_intent(
        repo,
        mode="sync_harvest",
        hook_mode=True,
        use_cache=False,
        time_budget_ms=500.0,
        debounce_seconds=300.0,
        extra_roots=extra_roots,
    )
    assert second.ok is True
    assert second.triggered is False
    assert second.debounced is True
    assert second.mode == "debounced"


def test_session_trigger_background_dispatch_uses_windows_silent_kwargs(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Background mode spawns headless command with windows_silent_subprocess_kwargs."""
    repo = tmp_path / "bg_repo"
    repo.mkdir()
    tracked_file = repo / "main.py"
    tracked_file.write_text("print('hi')\n", encoding="utf-8")

    claude_root = tmp_path / "claude_bg"
    _make_unmined_claude_session(repo, claude_root)
    empty_codex = tmp_path / "empty_codex_bg"
    empty_ag = tmp_path / "empty_ag_bg"
    empty_codex.mkdir()
    empty_ag.mkdir()
    extra_roots = {
        "claude_code": claude_root,
        "codex_cli": empty_codex,
        "antigravity": empty_ag,
    }

    captured: dict[str, Any] = {}

    class _FakeProc:
        pid = 42424

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    receipt = maybe_trigger_recover_intent_on_session_start(
        repo,
        hook_mode=True,
        spawn_background=True,
        time_budget_ms=500.0,
        use_cache=False,
        extra_roots=extra_roots,
    )
    assert receipt.ok is True
    assert receipt.triggered is True
    assert receipt.mode == "background"
    assert receipt.pid == 42424
    assert receipt.airlocked_read_only is True
    assert tracked_file.read_text(encoding="utf-8") == "print('hi')\n"

    assert captured["cmd"][:6] == [
        sys.executable,
        "-B",
        "-m",
        "fractalpus",
        "recover-intent",
        "harvest",
    ]
    expected_silent = windows_silent_subprocess_kwargs()
    if "creationflags" in expected_silent:
        assert captured["kwargs"].get("creationflags") == expected_silent["creationflags"]


def test_discover_gen3_organs_and_wave4_mcp_parity() -> None:
    """discover_gen3_organs dynamically discovers truth_check and handoff_capsule with zero errors."""
    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(record_errors=errors)
    names = {o["name"] for o in organs}
    assert errors == []
    assert "truth_check" in names
    assert "handoff_capsule" in names

    parity = verify_wave4_mcp_parity()
    assert parity["ok"] is True
    assert parity["missing_organs"] == []
    assert parity["discovery_errors"] == []
    assert "truth_check" in parity["discovered_organs"]
    assert "handoff_capsule" in parity["discovered_organs"]


def test_truth_check_organ_status_and_verify_receipt(tmp_path: Path) -> None:
    """truth_check_organ handles status, valid receipt verification, tampered receipts, and path traversal."""
    artifact = tmp_path / "deliverable.txt"
    artifact.write_text("hello world\n", encoding="utf-8")
    receipt_file = tmp_path / ".ops" / "truth_check" / "latest.json"

    receipt = run_truth_check_gauntlet(
        repo_root=tmp_path,
        artifact_path=artifact,
        allow_s0_without_judge=True,
        deterministic_only=True,
        require_head_sha=False,
        out_path=receipt_file,
    )
    assert receipt_file.is_file()

    status_res = truth_check_organ.handle({"action": "status"}, tmp_path)
    assert status_res["ok"] is True
    assert status_res["organ"] == "truth_check"
    assert status_res["receipt_count"] >= 1
    assert status_res["latest"] is not None

    verify_valid = truth_check_organ.handle(
        {"action": "verify_receipt", "receipt_path": str(receipt_file)},
        tmp_path,
    )
    assert verify_valid["ok"] is True
    assert verify_valid["valid"] is True
    assert verify_valid["errors"] == []

    tampered = receipt.to_dict()
    tampered["verdict"] = "tampered_verdict"
    verify_tampered = truth_check_organ.handle(
        {"action": "verify_receipt", "receipt": tampered},
        tmp_path,
    )
    assert verify_tampered["ok"] is False
    assert verify_tampered["valid"] is False
    assert "OUTER_SIGNATURE_INVALID" in verify_tampered["errors"]

    traversal = truth_check_organ.handle(
        {"action": "verify_receipt", "receipt_path": "../../outside_secret.json"},
        tmp_path,
    )
    assert traversal["ok"] is False
    assert any("PATH_TRAVERSAL_REJECTED" in e for e in traversal["errors"])


def test_handoff_capsule_organ_airgap_pack_verify_and_traversal(tmp_path: Path) -> None:
    """handoff_capsule_organ supports scan_airgap, pack+verify round-trip, and rejects unsafe paths."""
    status_res = handoff_capsule_organ.handle({"action": "status"}, tmp_path)
    assert status_res["ok"] is True
    assert status_res["organ"] == "handoff_capsule"

    clean_scan = handoff_capsule_organ.handle(
        {"action": "scan_airgap", "payload": {"note": "pure architecture summary"}},
        tmp_path,
    )
    assert clean_scan["ok"] is True
    assert clean_scan["clean"] is True
    assert clean_scan["violation_count"] == 0

    dirty_scan = handoff_capsule_organ.handle(
        {
            "action": "scan_airgap",
            "payload": {"token": "ghp_" + "1234567890abcdef1234567890abcdef1234"},
        },
        tmp_path,
    )
    assert dirty_scan["ok"] is False
    assert dirty_scan["clean"] is False
    assert dirty_scan["violation_count"] >= 1

    capsule_out = tmp_path / ".ops" / "handoff_capsules" / "wave4c.capsule.json"
    pack_res = handoff_capsule_organ.handle(
        {
            "action": "pack",
            "output_path": str(capsule_out),
            "title": "Wave4C Test Capsule",
        },
        tmp_path,
    )
    assert pack_res["ok"] is True
    assert capsule_out.is_file()
    assert pack_res["capsule_id"]

    verify_res = handoff_capsule_organ.handle(
        {"action": "verify", "capsule_path": str(capsule_out)},
        tmp_path,
    )
    assert verify_res["ok"] is True
    assert verify_res["valid"] is True
    assert verify_res["hygiene_clean"] is True

    # Fail-closed path traversal and forbidden secret path checks.
    bad_traversal = handoff_capsule_organ.handle(
        {"action": "pack", "output_path": "../../escape.capsule.json"},
        tmp_path,
    )
    assert bad_traversal["ok"] is False
    assert "PATH_TRAVERSAL_REJECTED" in str(bad_traversal.get("error", ""))

    bad_secret = handoff_capsule_organ.handle(
        {"action": "verify", "capsule_path": ".env"},
        tmp_path,
    )
    assert bad_secret["ok"] is False
    assert "FORBIDDEN_SECRET_PATH" in str(bad_secret.get("error", ""))
