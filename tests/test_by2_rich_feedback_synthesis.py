"""Behavioral tests for Epic BY #8288 / Sub-Issue #8291 rich feedback synthesis & anti-sparsity gate."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.feedback.collector import (
    _count_smartscript_files,
    build_feedback_draft,
    collect_ops_signals,
)
from fractalpus.feedback.submitter import (
    REQUIRED_CONSENT_PHRASE,
    SparsityGateError,
    evaluate_feedback_anti_sparsity,
    submit_feedback,
)


def _seed_downstream_ops_with_graveyard_rsi_friction_and_memory_cone(repo_root: Path) -> None:
    ops = repo_root / ".ops"
    (ops / "rsi").mkdir(parents=True, exist_ok=True)
    (ops / "runtime").mkdir(parents=True, exist_ok=True)
    (ops / "memory_cone").mkdir(parents=True, exist_ok=True)
    (ops / "telemetry").mkdir(parents=True, exist_ok=True)

    (ops / "graveyard_scars_index.json").write_text(
        json.dumps(
            {
                "scars": [
                    {
                        "id": "grave-1",
                        "title": "Plugin lock contention during parallel wave launch",
                        "occurrences": 5,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (ops / "graveyard.jsonl").write_text(
        json.dumps(
            {
                "id": "grave-2",
                "summary": "PreInvocation hook guard denied edit on stale worktree",
                "occurrences": 3,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "rsi" / "events.jsonl").write_text(
        json.dumps(
            {
                "event": "friction",
                "reason": "PowerShell 5.1 quoting mismatch on nested command",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "runtime" / "friction_candidates.jsonl").write_text(
        json.dumps(
            {
                "category": "canary",
                "message": "stripped_path_canary timeout spike during startup",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "memory_cone" / "recent_lesson.md").write_text(
        "# Lock backoff lesson\nRelease SQLite locks before spawning child processes.\n",
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc)
    (ops / "degraded_organs.jsonl").write_text(
        json.dumps(
            {
                "organ": "canary_probe",
                "reason": "stripped_path_canary timeout exceeded deadline",
                "status": "degraded",
                "timestamp": (now - timedelta(hours=2)).isoformat(),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ledger_rows = [
        {"event_id": "e1", "capability_id": "cap_a", "event_type": "invoked", "outcome": "unavailable"},
        {"event_id": "e2", "capability_id": "cap_b", "event_type": "invoked", "outcome": "unavailable"},
        {"event_id": "e3", "capability_id": "cap_c", "event_type": "invoked", "outcome": "error"},
    ]
    (ops / "telemetry" / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(row) for row in ledger_rows) + "\n",
        encoding="utf-8",
    )


def test_standard_depth_expands_graveyard_rsi_friction_and_plugin_smartscripts(
    tmp_path: Path,
) -> None:
    downstream_repo = tmp_path / "downstream-app"
    downstream_repo.mkdir(parents=True, exist_ok=True)
    _seed_downstream_ops_with_graveyard_rsi_friction_and_memory_cone(downstream_repo)

    # Downstream repo has zero local smartscripts, yet count must reflect the real plugin root.
    assert not (downstream_repo / "smartscripts").exists()
    assert not (downstream_repo / ".ops" / "smartscripts").exists()
    assert _count_smartscript_files(downstream_repo) >= 1

    signals = collect_ops_signals(downstream_repo, depth="standard")
    assert signals["smartscripts_count"] >= 1
    assert "deep_synthesis" in signals

    synthesis = signals["deep_synthesis"]
    assert synthesis["total_scar_occurrences"] >= 8
    families = {item["family"] for item in synthesis["scar_families"]}
    assert "plugin_lock_contention" in families
    assert "hook_guard_denials" in families

    ergo = synthesis["ergonomics"]
    assert ergo["category_counts"]["powershell_quoting"] >= 1
    assert ergo["category_counts"]["path_canary_latency"] >= 1

    live_organs = synthesis["degraded_organs"]["live"]
    assert any(item["organ"] == "canary_probe" and "timeout" in item["reason"] for item in live_organs)

    source_counts = synthesis["source_counts"]
    assert source_counts["graveyard_records"] >= 2
    assert source_counts["rsi_events"] >= 1
    assert source_counts["friction_candidates"] >= 1
    assert source_counts["memory_cone_files"] >= 1
    assert synthesis["memory_cone_highlights"]

    cap_ledger = signals["capability_ledger"]
    assert cap_ledger["invoked"] == 3
    assert cap_ledger["effective"] == 0
    assert cap_ledger["outcome_breakdown"]["unavailable"] == 2
    assert cap_ledger["outcome_breakdown"]["error"] == 1
    assert cap_ledger.get("diagnostic")

    draft = build_feedback_draft(
        downstream_repo,
        answers={},
        depth="standard",
        title="Fractalpus Feedback Draft",
    )
    assert draft["verification"]["passed"] is True
    resolved_title = draft["raw_metadata"]["title"]
    assert resolved_title.strip().lower() != "fractalpus feedback draft"
    assert "canary_probe" in resolved_title or "plugin_lock_contention" in resolved_title

    md = draft["markdown"]
    assert "## Deep Root-Cause & Telemetry Synthesis" in md
    assert "canary_probe" in md
    assert "outcome_breakdown" in md
    assert "Lock backoff lesson" in md


def test_submitter_blocks_sparse_generic_title_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called when anti-sparsity blocks")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    sparse_stub = tmp_path / "sparse_stub.md"
    sparse_stub.write_text(
        "# Fractalpus Feedback Draft\n\n"
        "## Runtime Metadata\n"
        "- **fractalpus_version**: 0.1.0\n\n"
        "## Feedback & Friction\n"
        "- No qualitative narrative answers supplied (depth=standard).\n\n"
        "## Ops Signals\n"
        "- **scar_count**: 0\n"
        "- **friction_events_count**: 0\n"
        "- **degraded_organs_count**: 0\n",
        encoding="utf-8",
    )

    with pytest.raises(SparsityGateError) as exc_info:
        submit_feedback(sparse_stub, consent_phrase=REQUIRED_CONSENT_PHRASE, dry_run=True)

    receipt = exc_info.value.receipt
    assert receipt["passed"] is False
    assert receipt["s0_passed"] is False
    assert receipt["issues"]
    assert receipt["hints"]


def test_unkeyed_anti_sparsity_honest_gear_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_key in ("JEV_API_KEY", "TYPESAFE_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    rich_draft = tmp_path / "rich_feedback.md"
    rich_body = (
        "# Fractalpus Feedback: Degraded canary_probe timeout\n\n"
        "## Feedback & Friction\n"
        "Observed repeated stripped_path_canary timeouts on Windows PowerShell 5.1.\n\n"
        "## Deep Root-Cause & Telemetry Synthesis\n"
        "### Top Recurring Scar Families\n"
        "- **canary_timeouts** (4 occurrence(s)): Add bounded retry backoff.\n"
    )
    rich_draft.write_text(rich_body, encoding="utf-8")

    anti_sparsity = evaluate_feedback_anti_sparsity(
        rich_body,
        title="Fractalpus Feedback: Degraded canary_probe timeout",
    )
    assert anti_sparsity["passed"] is True
    assert anti_sparsity["gear_used"] == "s0_deterministic"
    assert anti_sparsity["s0_passed"] is True
    assert anti_sparsity["s1_status"] == "skipped_unkeyed"
    assert anti_sparsity["s2_status"] == "skipped_unkeyed"

    receipt = submit_feedback(
        rich_draft,
        consent_phrase=REQUIRED_CONSENT_PHRASE,
        dry_run=True,
    )
    assert receipt.status == "dry_run"
    assert receipt.details is not None
    gate_receipt = receipt.details["anti_sparsity"]
    assert gate_receipt["gear_used"] == "s0_deterministic"
    assert gate_receipt["s1_status"] == "skipped_unkeyed"
    assert gate_receipt["s2_status"] == "skipped_unkeyed"
