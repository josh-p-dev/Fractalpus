"""Unmocked end-to-end verification tests for CRUC-F4 (#10081).

Verifies:
1. Real-schema reflex drafts alongside a >2 MiB WAL file do not starve eligible
   multi-step recurring drafts (newly_crystallized_count > 0, status == "ok"),
   while noisy 1-liner fragments, malformed JSON, and unsafe drafts remain
   strictly fail-closed with zero pack artifacts.
2. load_crystallizer_cursor / save_crystallizer_cursor persist and round-trip
   reflex_draft_cursor atomically so deadline-interrupted ticks resume cleanly.
3. Graduated reflex drafts emit v1.manifest.json with version=1 so
   ledger_bridge._scan_smartscripts_on_disk resolves them as enabled.
4. ledger_bridge.record_execution_outcome, sync_receipts_to_ledger, and
   summarize_capability_ledger accurately persist and aggregate real
   non-plumbing S2 executions (s2_executed > 0, s2_ms > 0, provenance="live_execution")
   without double-counting or inflating synthetic, dry-run, noop, or plumbing traffic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    DEFAULT_CURSOR_RELPATH,
    DEFAULT_MAX_BYTES_PER_TICK,
    DEFAULT_REFLEX_DRAFTS_RELPATH,
    load_crystallizer_cursor,
    run_smartscript_crystallizer_tick,
    save_crystallizer_cursor,
)
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    verify_shadow_receipt_integrity,
)
from fractalpus.smartscripts.ledger_bridge import (
    _scan_smartscripts_on_disk,
    record_execution_outcome,
    summarize_capability_ledger,
    sync_receipts_to_ledger,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _setup_repo(repo_root: Path, *, auto_activate: bool = True) -> Path:
    _write_json(
        repo_root / ".ops" / "fractalpus.json",
        {"smartscripts": {"auto_activate": auto_activate}},
    )
    drafts_dir = repo_root / DEFAULT_REFLEX_DRAFTS_RELPATH
    drafts_dir.mkdir(parents=True, exist_ok=True)
    return drafts_dir


def _realistic_noisy_draft(portal_id: str, action: str) -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2.1",
        "portal_id": portal_id,
        "workflow_name": f"Reflex Extracted: {portal_id}",
        "description": "Auto-extracted SmartScript draft for recurring command pattern (3x).",
        "recurrence_count": 3,
        "parameters": [],
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": action,
                "params": {},
            }
        ],
        "redacted": True,
    }


def _eligible_multistep_draft(portal_id: str) -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2.1",
        "portal_id": portal_id,
        "workflow_name": f"Workflow: {portal_id}",
        "description": "Genuine recurring multi-step verification workflow.",
        "recurrence_count": 3,
        "parameters": [],
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "run_ruff_check",
                "params": {"argv": ["ruff", "check", "fractalpus"]},
            },
            {
                "step_index": 1,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "run_pytest_targeted",
                "params": {"argv": ["pytest", "-q", "-n", "0", "tests/test_smoke.py"]},
            },
        ],
        "redacted": True,
    }


def _unsafe_multistep_draft(portal_id: str) -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2.1",
        "portal_id": portal_id,
        "workflow_name": f"Unsafe: {portal_id}",
        "recurrence_count": 5,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "rm -rf /",
                "params": {"argv": ["rm", "-rf", "/"]},
            },
            {
                "step_index": 1,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "echo done",
                "params": {"argv": ["echo", "done"]},
            },
        ],
    }


def test_reflex_draft_cursor_persists_across_save_and_load(tmp_path: Path) -> None:
    """save_crystallizer_cursor and load_crystallizer_cursor preserve reflex_draft_cursor."""
    cursor_path = tmp_path / DEFAULT_CURSOR_RELPATH
    state = {
        "version": 1,
        "files": {
            "wal.jsonl": {
                "offset": 128,
                "size": 256,
                "mtime_ns": 1000,
                "inode": 42,
                "updated_at_utc": "2027-01-01T00:00:00Z",
            }
        },
        "reflex_draft_cursor": {
            "last_draft_name": "reflex-gh-run-view-0e4c08.smartscript.json",
            "updated_at_utc": "2027-01-01T00:00:01Z",
        },
    }
    save_crystallizer_cursor(cursor_path, state)
    loaded = load_crystallizer_cursor(cursor_path)
    assert loaded["reflex_draft_cursor"]["last_draft_name"] == (
        "reflex-gh-run-view-0e4c08.smartscript.json"
    )
    assert loaded["files"]["wal.jsonl"]["offset"] == 128

    # Clearing reflex_draft_cursor removes it from the persisted file.
    state.pop("reflex_draft_cursor")
    save_crystallizer_cursor(cursor_path, state)
    reloaded = load_crystallizer_cursor(cursor_path)
    assert "reflex_draft_cursor" not in reloaded


def test_large_wal_does_not_starve_eligible_draft_graduation(tmp_path: Path) -> None:
    """A >2 MiB WAL cannot starve eligible recurring drafts from graduating."""
    repo = tmp_path / "repo_large_wal"
    drafts_dir = _setup_repo(repo, auto_activate=True)

    # Create a >2 MiB WAL file to trigger byte-budget cap during WAL scan.
    wal_path = repo / ".ops" / "trajectory_wal.jsonl"
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    chunk_line = json.dumps({"session_id": "s-wal", "payload": "a" * 512}) + "\n"
    target_bytes = DEFAULT_MAX_BYTES_PER_TICK + 64 * 1024
    repeats = (target_bytes // len(chunk_line)) + 2
    wal_path.write_text(chunk_line * repeats, encoding="utf-8")
    assert wal_path.stat().st_size > DEFAULT_MAX_BYTES_PER_TICK

    # Populate drafts mirroring real-world noisy 1-liners plus unsafe, corrupt, and eligible drafts.
    noisy_specs = [
        ("reflex-gh-issue-view-b9762d", "gh issue view <n> -R org/repo --json number,title"),
        ("reflex-gh-run-view-0e4c08", "gh run view <sha> --log-failed <n>>&<n> | Select-Object -Last <n>"),
        ("reflex-python-b-07e3e3", 'python -B -c "print(1)"'),
        ("reflex-rg-hooks-fractalpus-f86805", 'rg -n "<arg>" hooks fractalpus'),
    ]
    for pid, action in noisy_specs:
        _write_json(drafts_dir / f"{pid}.smartscript.json", _realistic_noisy_draft(pid, action))

    (drafts_dir / "bad-json-draft.smartscript.json").write_text("{corrupt", encoding="utf-8")
    unsafe_id = "unsafe-rm-root-workflow"
    _write_json(drafts_dir / f"{unsafe_id}.smartscript.json", _unsafe_multistep_draft(unsafe_id))

    eligible_id = "verify-ruff-and-pytest-workflow"
    _write_json(drafts_dir / f"{eligible_id}.smartscript.json", _eligible_multistep_draft(eligible_id))

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 490.0,
            "shadow_replay": lambda normalized: normalized,
        },
    )

    assert tick["status"] == "ok"
    assert tick["newly_crystallized_count"] == 1
    assert tick["newly_crystallized_names"] == [eligible_id]
    assert eligible_id in tick["activated_packs"]
    assert len(tick["reflex_drafts_graduated"]) == 1
    assert tick["reflex_drafts_scanned"] == len(noisy_specs) + 3

    store_dir = repo / ".ops" / "smartscripts"
    skill_dir = store_dir / eligible_id
    assert (skill_dir / "active.json").is_file()
    assert (skill_dir / "manifest.json").is_file()
    assert (skill_dir / "v1.manifest.json").is_file()
    assert (skill_dir / "script.py").is_file()
    assert (skill_dir / "health.json").is_file()

    manifest = json.loads((skill_dir / "v1.manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert manifest["provenance"] == "live_execution"
    assert verify_shadow_receipt_integrity(manifest["shadow_receipt_path"]) is True

    # Ensure ledger_bridge disk scanner recognizes the graduated skill as enabled.
    disk_skills, _sig = _scan_smartscripts_on_disk(repo)
    by_id = {s["skill_id"]: s for s in disk_skills}
    assert eligible_id in by_id
    assert by_id[eligible_id]["enabled"] is True

    # Unsafe, corrupt, and noisy drafts must leave zero artifacts.
    for rejected_id in [p for p, _ in noisy_specs] + ["bad-json-draft", unsafe_id]:
        assert not (store_dir / rejected_id).exists()


def test_ledger_bridge_records_honest_non_plumbing_s2_executions(tmp_path: Path) -> None:
    """Real non-plumbing S2 receipts persist provenance='live_execution', s2_ms, and s2_executed > 0."""
    repo = tmp_path / "repo_s2_ledger"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    receipts_path = repo / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    receipts_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Real live non-plumbing S2 execution via record_execution_outcome.
    live_s2_receipt = {
        "skill_id": "ci-failure-triage",
        "receipt_id": "rcpt-s2-live-01",
        "execution_id": "exec-s2-live-01",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "verified": True,
        "s2_executed": True,
        "s2_ms": 142.75,
        "s2_model": "deepseek/deepseek-v4.1-flash-1214",
        "tokens_saved": 350,
    }
    res = record_execution_outcome(repo, live_s2_receipt, ledger_path=ledger_path)
    assert res["emitted_states"] == ["invoked", "executed", "effective", "verified"]

    # Inspect raw ledger rows for honest live_execution provenance and s2 attribution.
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    executed_rows = [r for r in rows if r["state"] == "executed"]
    assert len(executed_rows) == 1
    assert executed_rows[0]["provenance"] == "live_execution"
    assert executed_rows[0]["gear"] == "S2"
    assert executed_rows[0]["detail"]["s2_executed"] is True
    assert executed_rows[0]["detail"]["s2_ms"] == 142.75
    assert executed_rows[0]["detail"]["s2_model"] == "deepseek/deepseek-v4.1-flash-1214"

    # 2. Traffic that MUST NOT inflate s2_executed or s2_ms:
    # - synthetic_test provenance
    record_execution_outcome(
        repo,
        {
            "skill_id": "ci-failure-triage",
            "receipt_id": "rcpt-s2-synth-01",
            "execution_id": "exec-s2-synth-01",
            "execution_mode": "live",
            "provenance": "synthetic_test",
            "success": True,
            "s2_executed": True,
            "s2_ms": 999.0,
        },
        ledger_path=ledger_path,
    )
    # - dry_run mode
    record_execution_outcome(
        repo,
        {
            "skill_id": "ci-failure-triage",
            "receipt_id": "rcpt-s2-dry-01",
            "execution_id": "exec-s2-dry-01",
            "execution_mode": "dry_run",
            "provenance": "live_execution",
            "success": True,
            "s2_executed": True,
            "s2_ms": 500.0,
        },
        ledger_path=ledger_path,
    )
    # - plumbing envelope
    record_execution_outcome(
        repo,
        {
            "skill_id": "fractalpus.comms.envelope",
            "receipt_id": "rcpt-plumb-01",
            "execution_id": "exec-plumb-01",
            "execution_mode": "live",
            "provenance": "live_execution",
            "success": True,
            "s2_executed": True,
            "s2_ms": 200.0,
        },
        ledger_path=ledger_path,
    )
    # - explicit s2_executed=False even with s2_model present
    record_execution_outcome(
        repo,
        {
            "skill_id": "ci-failure-triage",
            "receipt_id": "rcpt-s2-false-01",
            "execution_id": "exec-s2-false-01",
            "execution_mode": "live",
            "provenance": "live_execution",
            "success": True,
            "s2_executed": False,
            "s2_model": "deepseek/deepseek-v4.1-flash-1214",
        },
        ledger_path=ledger_path,
    )

    summary = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert summary["telemetry"]["s2_executed"] == 1
    assert summary["telemetry"]["s2_ms"] == 142.75

    # 3. Sync a second real non-plumbing S2 receipt from exec_receipts.jsonl.
    second_receipt = {
        "skill_id": "merge-closeout",
        "receipt_id": "rcpt-s2-live-02",
        "execution_id": "exec-s2-live-02",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "s2_ms": 87.25,
        "tokens_saved": 200,
    }
    receipts_path.write_text(json.dumps(second_receipt) + "\n", encoding="utf-8")
    sync_res = sync_receipts_to_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert sync_res["bridged"] == 1

    # Re-summarizing counts each unique S2 execution exactly once.
    summary_after = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert summary_after["telemetry"]["s2_executed"] == 2
    assert summary_after["telemetry"]["s2_ms"] == 230.0


def test_graduated_v1_py_executes_unmocked_through_real_runner(tmp_path: Path) -> None:
    """CRUC-F4-R2 (#10081): Graduated v1.py passes SHA-256 integrity and executes via real SmartScriptRuntime."""
    repo = tmp_path / "repo_real_e2e"
    drafts_dir = _setup_repo(repo, auto_activate=True)

    skill_id = "verify-git-and-python-versions"
    draft = {
        "schema_version": "smartscript.v2.1",
        "portal_id": skill_id,
        "workflow_name": "Verify Git And Python Versions",
        "description": "Recurring 2-step version verification workflow (3x).",
        "recurrence_count": 3,
        "parameters": [],
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "check_git_version",
                "params": {"argv": ["git", "--version"]},
            },
            {
                "step_index": 1,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": "check_python_version",
                "params": {"argv": [sys.executable, "--version"]},
            },
        ],
        "redacted": True,
    }
    _write_json(drafts_dir / f"{skill_id}.smartscript.json", draft)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 490.0,
            "shadow_replay": lambda normalized: normalized,
        },
    )
    assert tick["status"] == "ok"
    assert tick["newly_crystallized_count"] == 1
    assert tick["newly_crystallized_names"] == [skill_id]

    store_dir = repo / ".ops" / "smartscripts"
    skill_dir = store_dir / skill_id
    v1_py = skill_dir / "v1.py"
    v1_manifest = skill_dir / "v1.manifest.json"
    assert v1_py.is_file()
    assert v1_manifest.is_file()

    # Exact SHA-256 match between v1.py on disk and v1.manifest.json.
    manifest_data = json.loads(v1_manifest.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256(v1_py.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    assert manifest_data["script_filename"] == "v1.py"
    assert manifest_data["script_sha256"] == actual_sha
    assert manifest_data["manifest_sha256"]

    # Direct execution of v1.py run() executes both commands and captures real output.
    spec = importlib.util.spec_from_file_location("graduated_v1_mod", v1_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    direct_res = mod.run()
    assert direct_res["success"] is True
    assert direct_res["exit_code"] == 0
    assert "git version" in direct_res["stdout"].lower()
    assert "python" in direct_res["stdout"].lower()
    assert len(direct_res["step_outputs"]) == 2
    assert all(s["exit_code"] == 0 for s in direct_res["step_outputs"])

    # Unmocked execution through the real SmartScriptRuntime runner.
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    runtime = SmartScriptRuntime(store_dir=store_dir, ledger_path=ledger_path)
    loaded_manifest, _mpath, loaded_script = runtime.store.load_manifest(skill_id, 1)
    assert loaded_script == v1_py
    ok, integrity_msg = loaded_manifest.verify_integrity(loaded_script)
    assert ok is True, f"Integrity check failed: {integrity_msg}"

    receipt = runtime.run(skill_id, inputs={}, repo_root=repo, ledger_path=ledger_path)
    assert receipt.success is True, f"Runner failed: reason={receipt.fallback_reason} details={receipt.error_details}"
    assert receipt.fallback_reason != "integrity_failed"
    assert len(receipt.step_outputs) == 2

    combined_stdout = "\n".join(
        str(s.get("outputs", {}).get("stdout", "")) + str(s.get("stdout", ""))
        for s in receipt.step_outputs
    ).lower()
    assert "git version" in combined_stdout
    assert "python" in combined_stdout

    # Real ledger event emitted for the graduated skill.
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    skill_rows = [r for r in rows if r.get("capability_id") == skill_id]
    emitted_states = {r.get("state") for r in skill_rows}
    assert "invoked" in emitted_states
    assert "executed" in emitted_states
    assert "effective" in emitted_states
    assert "verified" in emitted_states
