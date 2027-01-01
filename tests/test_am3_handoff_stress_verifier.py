"""Behavioral tests for AM-3 context-first 75%/85% handoff stress verifier."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation import handoff_prewarm, handoff_stress_verifier


def _make_state_payload(
    task_ids: list[str],
    active_issues: list[str],
    pinned_context: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": "shift_handoff/v1",
        "task_ids": task_ids,
        "active_issues": active_issues,
        "pinned_context": pinned_context,
    }


def _patch_fake_organ(monkeypatch: Any, payload: dict[str, Any]) -> None:
    from fractalpus.consolidation import full_session_handoff_organ as organ

    def _fake_synthesize(*, outgoing_cid: str, output_dir: Path, repo_root: Path) -> dict[str, Any]:
        del outgoing_cid, output_dir, repo_root
        md = "# Shift Handoff\n\nLossless state snapshot.\n"
        return {
            "handoff_payload": dict(payload),
            "handoff_markdown": md,
        }

    monkeypatch.setattr(organ, "synthesize_lossless_shift_handoff", _fake_synthesize)


def test_lossless_75_to_85_transition_passes(tmp_path: Path, monkeypatch: Any) -> None:
    expected = _make_state_payload(
        task_ids=["task-am3-1", "task-am3-2"],
        active_issues=["#8016", "#8020"],
        pinned_context=["keep-l3-disjoint", "zero-invented-caps"],
    )
    _patch_fake_organ(monkeypatch, expected)

    report_path = tmp_path / "out" / "stress_report.json"
    report = handoff_stress_verifier.run_handoff_stress_verifier(
        tmp_path,
        "cid-am3-lossless",
        expected_state=expected,
        step_index=7,
        trials=4,
        concurrency=4,
        report_path=report_path,
    )

    assert report.ok is True
    assert report.verification_tier == "unit_verified"
    assert report.digests_ok is True
    assert report.state_ok is True
    assert report.missing_state == {}
    assert report.mismatched_artifacts == []
    assert report.lock_idempotency["ok"] is True
    assert report.lock_idempotency["all_skipped_already_prewarmed"] is True
    assert report.lock_idempotency["artifacts_unchanged_during_duplicates"] is True
    assert report_path.is_file()

    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["verification_tier"] == "unit_verified"
    assert saved["conversation_id"] == "cid-am3-lossless"


def test_detects_dropped_state_and_mutated_digest(tmp_path: Path, monkeypatch: Any) -> None:
    initial = _make_state_payload(
        task_ids=["task-1"],
        active_issues=["#8020"],
        pinned_context=["pin-a"],
    )
    _patch_fake_organ(monkeypatch, initial)

    cid = "cid-am3-dropped"
    handoff_prewarm.run_prewarm_sync(tmp_path, cid, context_pct=75.0, step_index=2)

    expected = _make_state_payload(
        task_ids=["task-1", "task-missing"],
        active_issues=["#8020", "#9999"],
        pinned_context=["pin-a", "pin-lost"],
    )
    cache_dir = handoff_prewarm.handoff_cache_dir(tmp_path, cid)
    (cache_dir / "SHIFT_HANDOFF.md").write_text("mutated md\n", encoding="utf-8")

    report = handoff_stress_verifier.verify_handoff_lossless(
        tmp_path,
        cid,
        expected_state=expected,
    )

    assert report.ok is False
    assert report.verification_tier == "unit_verified"
    assert report.digests_ok is False
    assert report.state_ok is False
    assert report.missing_state == {
        "task_ids": ["task-missing"],
        "active_issues": ["#9999"],
        "pinned_context": ["pin-lost"],
    }
    assert any(item["artifact"] == "markdown" for item in report.mismatched_artifacts)


def test_handoff_prewarm_wiring_verify_flag(tmp_path: Path, monkeypatch: Any) -> None:
    expected = _make_state_payload(
        task_ids=["task-wire-1"],
        active_issues=["#8020"],
        pinned_context=["pin-wire"],
    )
    _patch_fake_organ(monkeypatch, expected)

    cid = "cid-am3-wire"
    default_res = handoff_prewarm.run_prewarm_sync(tmp_path, cid, context_pct=75.0, step_index=1)
    assert default_res["ok"] is True
    assert "verification" not in default_res

    verified_res = handoff_prewarm.run_prewarm_sync(
        tmp_path,
        cid,
        context_pct=85.0,
        step_index=1,
        verify=True,
    )
    assert verified_res["ok"] is True
    assert "verification" in verified_res
    assert verified_res["verification"]["ok"] is True
    assert verified_res["verification"]["verification_tier"] == "unit_verified"

    hook_res = handoff_prewarm.verify_prewarm_cache(tmp_path, cid, expected_state=expected)
    assert hook_res["ok"] is True
    assert hook_res["state_ok"] is True
    assert hook_res["digests_ok"] is True
