"""Real unmocked temp-repo tests for SS-REAL-4 (#9964).

Verifies:
1. Noisy 1-liners (reflex-gh-run-view-*, reflex-python-b-*, <n>>&<n>, bare git status)
   are strictly rejected by both trace_compiler.py and smartscript_crystallizer.py
   (including drafts placed in .ops/smartscripts/reflex_drafts/).
2. A genuine recurring multi-step draft in reflex_drafts/ passes deterministic
   shadow-replay verification, promotes into active .ops/smartscripts/<skill_id>/,
   writes verifiable shadow receipt + active.json + manifest.json + script.py, and
   increments newly_crystallized_count >= 1 on real disk.
3. A failing/divergent shadow replay is strictly rejected without graduating
   (newly_crystallized_count == 0, zero active pack artifacts written).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    DEFAULT_REFLEX_DRAFTS_RELPATH,
    run_smartscript_crystallizer_tick,
)
from fractalpus.consolidation.reflex_cells.trace_compiler import (
    check_reflex_draft_candidate,
    compile_traces_to_smartscripts,
    is_noisy_reflex_step,
)
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    verify_shadow_receipt_integrity,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _setup_repo(repo_root: Path, *, auto_activate: bool = True) -> Path:
    ops = repo_root / ".ops"
    _write_json(
        ops / "fractalpus.json",
        {"smartscripts": {"auto_activate": auto_activate}},
    )
    drafts_dir = repo_root / DEFAULT_REFLEX_DRAFTS_RELPATH
    drafts_dir.mkdir(parents=True, exist_ok=True)
    return drafts_dir


def _noisy_drafts() -> list[dict[str, Any]]:
    return [
        {
            "schema_version": "smartscript.v2.1",
            "portal_id": "reflex-gh-run-view-0e4c08",
            "workflow_name": "Reflex Extracted: reflex-gh-run-view-0e4c08",
            "recurrence_count": 3,
            "steps": [
                {
                    "step_index": 0,
                    "step_kind": "shell_command",
                    "modality": "cli",
                    "action": "gh run view <sha> --log-failed <n>>&<n>",
                    "params": {},
                }
            ],
        },
        {
            "schema_version": "smartscript.v2.1",
            "portal_id": "reflex-python-b-07e3e3",
            "workflow_name": "Reflex Extracted: reflex-python-b-07e3e3",
            "recurrence_count": 4,
            "steps": [
                {
                    "step_index": 0,
                    "step_kind": "shell_command",
                    "modality": "cli",
                    "action": 'python -B -c "print(1)"',
                    "params": {},
                }
            ],
        },
        {
            "schema_version": "smartscript.v2.1",
            "portal_id": "git-status-oneshot-112233",
            "workflow_name": "Status check",
            "recurrence_count": 5,
            "steps": [
                {
                    "step_index": 0,
                    "step_kind": "shell_command",
                    "modality": "cli",
                    "action": "git status",
                    "params": {},
                },
                {
                    "step_index": 1,
                    "step_kind": "shell_command",
                    "modality": "cli",
                    "action": "git status --short",
                    "params": {},
                },
            ],
        },
        {
            "schema_version": "smartscript.v2.1",
            "portal_id": "redirect-junk-445566",
            "workflow_name": "Redirect fragment",
            "recurrence_count": 3,
            "steps": [
                {
                    "step_index": 0,
                    "step_kind": "shell_command",
                    "modality": "cli",
                    "action": "pytest -q <n>>&<n>",
                    "params": {},
                },
                {
                    "step_index": 1,
                    "step_kind": "verify",
                    "modality": "cli",
                    "action": "verify_exit_zero",
                    "params": {"expected": "ok"},
                },
            ],
        },
    ]


def _genuine_multistep_draft() -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2.1",
        "portal_id": "ci-lint-and-pytest-workflow",
        "workflow_name": "Lint And Targeted Pytest",
        "recurrence_count": 3,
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
                "step_kind": "verify",
                "modality": "cli",
                "action": "verify_pytest_green",
                "params": {"expected": "ok"},
            },
        ],
    }


def test_trace_compiler_rejects_noisy_oneliners_and_fragments(tmp_path: Path) -> None:
    """Both step filter and trace compiler reject noisy 1-liners and redirect junk."""
    assert is_noisy_reflex_step("reflex-gh-run-view-0e4c08")
    assert is_noisy_reflex_step("reflex-python-b-07e3e3")
    assert is_noisy_reflex_step("gh run view <sha> --log-failed <n>>&<n>")
    assert is_noisy_reflex_step('python -B -c "print(1)"')
    assert is_noisy_reflex_step("pytest -q 2>&1")
    assert is_noisy_reflex_step("run_ruff_check") == ""

    for draft in _noisy_drafts():
        reason = check_reflex_draft_candidate(draft, min_steps=2, min_recurrence=2)
        assert reason, f"Expected noisy draft to be rejected: {draft['portal_id']}"

    assert check_reflex_draft_candidate(_genuine_multistep_draft(), min_steps=2, min_recurrence=2) == ""

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    trace_rows = []
    for idx in range(3):
        sid = f"noisy-sess-{idx}"
        trace_rows.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command:gh",
                    "command_skeleton": "gh run view <sha> --log-failed <n>>&<n>",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command:python",
                    "command_skeleton": 'python -B -c "print(1)"',
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command:git",
                    "command_skeleton": "git status",
                },
            ]
        )
    traces_path = ops_dir / "cognitive_traces.jsonl"
    traces_path.write_text("\n".join(json.dumps(r) for r in trace_rows) + "\n", encoding="utf-8")

    report = compile_traces_to_smartscripts(ops_dir, dry_run=False, min_occurrences=3)
    assert report.candidates_compiled == 0
    assert report.skills_written == []
    assert report.candidates_rejected >= 1


def test_crystallizer_rejects_noisy_reflex_drafts_without_graduating(tmp_path: Path) -> None:
    """Noisy drafts placed in reflex_drafts/ are rejected with newly_crystallized_count == 0."""
    repo = tmp_path / "repo_noisy_drafts"
    drafts_dir = _setup_repo(repo, auto_activate=True)
    # Include a metadata health.json that must be skipped, not counted as a draft.
    _write_json(drafts_dir / "health.json", {"state": "healthy"})
    for draft in _noisy_drafts():
        _write_json(drafts_dir / f"{draft['portal_id']}.smartscript.json", draft)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={"time_budget_ms": 450.0},
    )
    assert tick["reflex_drafts_scanned"] == len(_noisy_drafts())
    assert len(tick["reflex_drafts_rejected"]) == len(_noisy_drafts())
    assert tick["reflex_drafts_graduated"] == []
    assert tick["newly_crystallized_count"] == 0
    assert tick["newly_crystallized_names"] == []
    assert tick["activated_packs"] == []

    store_dir = repo / ".ops" / "smartscripts"
    for draft in _noisy_drafts():
        assert not (store_dir / draft["portal_id"]).exists()


def test_genuine_reflex_draft_graduates_end_to_end_on_disk(tmp_path: Path) -> None:
    """A genuine multi-step draft passes shadow verification and activates on disk."""
    repo = tmp_path / "repo_genuine_draft"
    drafts_dir = _setup_repo(repo, auto_activate=True)
    for noisy in _noisy_drafts():
        _write_json(drafts_dir / f"{noisy['portal_id']}.smartscript.json", noisy)
    genuine = _genuine_multistep_draft()
    _write_json(drafts_dir / f"{genuine['portal_id']}.smartscript.json", genuine)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 450.0,
            "shadow_replay": lambda normalized: normalized,
        },
    )
    skill_id = genuine["portal_id"]
    assert tick["status"] == "ok"
    assert tick["newly_crystallized_count"] >= 1
    assert skill_id in tick["newly_crystallized_names"]
    assert skill_id in tick["activated_packs"]
    assert len(tick["reflex_drafts_graduated"]) == 1
    assert len(tick["reflex_drafts_rejected"]) == len(_noisy_drafts())

    skill_dir = repo / ".ops" / "smartscripts" / skill_id
    assert (skill_dir / "active.json").is_file()
    assert (skill_dir / "manifest.json").is_file()
    assert (skill_dir / "script.py").is_file()
    assert (skill_dir / "health.json").is_file()

    manifest = json.loads((skill_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["skill_id"] == skill_id
    assert manifest["provenance"] == "live_execution"
    assert manifest["source_kind"] == "reflex_draft_shadow_verified"
    receipt_path = manifest["shadow_receipt_path"]
    assert receipt_path and Path(receipt_path).is_file()
    assert verify_shadow_receipt_integrity(receipt_path) is True

    # Re-running the tick is idempotent and does not double-graduate.
    second = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 450.0,
            "shadow_replay": lambda normalized: normalized,
        },
    )
    assert second["newly_crystallized_count"] == 0
    assert second["reflex_drafts_graduated"] == []


def test_failing_shadow_replay_rejects_draft_without_graduating(tmp_path: Path) -> None:
    """A genuine-looking draft whose shadow replay fails MUST NOT graduate."""
    repo = tmp_path / "repo_shadow_fail"
    drafts_dir = _setup_repo(repo, auto_activate=True)
    genuine = _genuine_multistep_draft()
    _write_json(drafts_dir / f"{genuine['portal_id']}.smartscript.json", genuine)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 450.0,
            "shadow_replay": lambda _steps: [{"step_index": 0, "action": "diverged"}],
        },
    )
    skill_id = genuine["portal_id"]
    assert tick["newly_crystallized_count"] == 0
    assert tick["newly_crystallized_names"] == []
    assert tick["activated_packs"] == []
    assert tick["reflex_drafts_graduated"] == []
    assert len(tick["shadow_gate_rejected"]) == 1
    assert tick["shadow_gate_rejected"][0]["skill_id"] == skill_id

    skill_dir = repo / ".ops" / "smartscripts" / skill_id
    assert not skill_dir.exists()
    receipts_dir = repo / ".ops" / "smartscripts" / "shadow_receipts"
    assert not receipts_dir.exists() or list(receipts_dir.iterdir()) == []
