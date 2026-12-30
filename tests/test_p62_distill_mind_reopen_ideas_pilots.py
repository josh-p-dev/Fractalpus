"""Behavioral tests for P62.4 distill-mind + reopen-ideas pilots.

Covers:
1. Blueprint compilation from recurring insights (explicit and auto-derived
   ``falsification_criteria``, ``system_prompt``, ``to_dict``/``from_dict``
   round-trip, and ``validate_blueprint(..., require_falsification_criteria=...)``).
2. Revived graveyard / reopen ideas -> Blueprint compilation from both
   ``ReopenIdeaV1`` instances and dict payloads, plus ``compile_from_intake_report``
   and ``compile_ideas_to_blueprints``.
3. Duplicate-idea filtering & deduplicated intake receipts across ADR,
   ``TODO(blocked-by:...)``, and graveyard notes, including idempotent re-scan.
4. Live cellular CLI entrypoint dispatch for ``distill-mind`` and
   ``reopen-ideas`` with ``tmp_path`` fixtures.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands.distill_mind_cmd import cmd_distill_mind
from fractalpus.commands.reopen_ideas_cmd import cmd_reopen_ideas
from fractalpus.pilots.distill_mind.blueprint_compiler import (
    BLUEPRINT_SCHEMA_VERSION,
    DEFAULT_JEV_MODEL,
    CompiledBlueprintReceipt,
    JevVerificationGateV1,
    MicroMindBlueprintV1,
    compile_blueprint,
    compile_blueprint_from_reopen_idea,
    compile_from_intake_report,
    validate_blueprint,
)
from fractalpus.pilots.reopen_ideas.intake_engine import (
    ReopenIdeaV1,
    compile_ideas_to_blueprints,
    scan_and_ingest,
)
from fractalpus.reopen_radar import TriggerCondition


def _make_sample_idea(
    *,
    hypothesis_id: str = "hyp_cache_tier_v2",
    title: str = "Enable adaptive cache tiering",
    source_kind: str = "graveyard",
    blocker: str = "cache_hit_ratio >= 0.85",
) -> ReopenIdeaV1:
    cond = TriggerCondition(
        metric_key="cache_hit_ratio",
        operator=">=",
        threshold=0.85,
        unit="",
        description="Unlock when adaptive cache hit ratio reaches 0.85",
    )
    return ReopenIdeaV1(
        hypothesis_id=hypothesis_id,
        title=title,
        source_kind=source_kind,
        source_path="docs/graveyard/adaptive_cache.md",
        line_number=12,
        description="Revisit adaptive cache tiering once telemetry stabilizes.",
        reason_deferred="cache_hit_ratio < 0.85 in prior shift",
        blocker=blocker,
        conditions=(cond,),
        tags=("cache", "performance"),
    )


def _create_repo_with_duplicates(repo_root: Path) -> Path:
    """Create a realistic tmp_path repo with ADR, TODO(blocked-by:...), and graveyard notes."""
    adr_dir = repo_root / "docs" / "adr"
    adr_dir.mkdir(parents=True, exist_ok=True)
    (adr_dir / "0012-streaming-compactor.md").write_text(
        "---\n"
        "title: Streaming Compactor\n"
        "status: deferred\n"
        "---\n"
        "# Streaming Compactor\n\n"
        "Status: deferred\n"
        "Blocker: compaction_latency_ms <= 25\n"
        "Deferred until compaction_latency_ms <= 25 on production replay traces.\n",
        encoding="utf-8",
    )
    # Duplicate ADR note matching the same normalized title & blocker in graveyard below.
    (adr_dir / "0013-streaming-compactor-copy.md").write_text(
        "---\n"
        "title: Streaming Compactor\n"
        "status: deferred\n"
        "---\n"
        "# Streaming Compactor\n\n"
        "Status: deferred\n"
        "Blocker: compaction_latency_ms <= 25\n"
        "Repeated note for streaming compactor deferral.\n",
        encoding="utf-8",
    )

    src_dir = repo_root / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "scheduler.py").write_text(
        "# TODO(blocked-by: worker_queue_depth <= 10): Enable speculative batching\n"
        "def schedule_batch() -> None:\n"
        "    return None\n",
        encoding="utf-8",
    )

    graveyard_dir = repo_root / "docs" / "graveyard"
    graveyard_dir.mkdir(parents=True, exist_ok=True)
    (graveyard_dir / "parked_ideas.md").write_text(
        "# Parked Ideas\n\n"
        "## Streaming Compactor\n"
        "Status: deferred\n"
        "Blocker: compaction_latency_ms <= 25\n"
        "Cross-source duplicate of ADR-0012.\n\n"
        "## Adaptive Prefetcher\n"
        "Status: deferred\n"
        "Blocker: prefetch_precision >= 0.90\n"
        "Distinct graveyard idea awaiting higher prefetch precision.\n",
        encoding="utf-8",
    )
    return repo_root / ".ops" / "reopen_radar.jsonl"


# ---------------------------------------------------------------------------
# 1. Blueprint compilation from recurring insights
# ---------------------------------------------------------------------------


def test_compile_blueprint_explicit_falsification_criteria_roundtrip() -> None:
    task_spec = {
        "title": "PR Diff Hygiene Classifier",
        "description": "Classify recurring diff hygiene defects from shift traces.",
        "goal": "Emit concise, structured defect findings.",
        "inputs": ["git_diff", "changed_files"],
        "outputs": ["summary", "findings"],
        "falsification_criteria": [
            "Output omits any changed file that has a syntax error.",
            "Classifier fails hosted Jev gate >= 0.80.",
        ],
        "trace": [
            {"turn": 1, "role": "user", "content": "Inspect diff for missing docstrings."},
            {"turn": 2, "role": "assistant", "content": "Flagged 2 files."},
        ],
    }
    receipt = compile_blueprint(task_spec, blueprint_id="bp-diff-hygiene")
    assert isinstance(receipt, CompiledBlueprintReceipt)
    assert receipt.validation.ok is True

    bp = receipt.blueprint
    assert isinstance(bp, MicroMindBlueprintV1)
    assert bp.schema_version == BLUEPRINT_SCHEMA_VERSION
    assert bp.falsification_criteria
    assert "Output omits any changed file that has a syntax error." in bp.falsification_criteria
    assert "Falsification Criteria" in bp.system_prompt
    assert "Output omits any changed file that has a syntax error." in bp.system_prompt

    as_dict = bp.to_dict()
    assert as_dict["falsification_criteria"] == list(bp.falsification_criteria)
    restored = MicroMindBlueprintV1.from_dict(as_dict)
    assert restored.blueprint_id == bp.blueprint_id
    assert restored.falsification_criteria == bp.falsification_criteria
    assert restored.system_prompt == bp.system_prompt


def test_compile_blueprint_autoderives_falsification_criteria_from_conditions_and_gates() -> None:
    gate = JevVerificationGateV1(
        gate_id="grounding_check",
        instructions="Verify every finding cites a real diff hunk.",
        question_type="noul",
        model=DEFAULT_JEV_MODEL,
        threshold=0.75,
        required=True,
    )
    task_spec = {
        "title": "Latency Spike Triager",
        "description": "Triage recurring latency spike traces.",
        "conditions": [
            {"metric_key": "p99_latency_ms", "operator": "<=", "threshold": 120, "unit": "ms"}
        ],
        "jev_gates": [gate],
    }
    receipt = compile_blueprint(task_spec, blueprint_id="bp-latency-triage")
    assert receipt.validation.ok is True
    criteria = receipt.blueprint.falsification_criteria
    assert len(criteria) >= 2
    assert any("p99_latency_ms" in c for c in criteria)
    assert any("jev_gate:grounding_check" in c for c in criteria)


def test_validate_blueprint_require_falsification_criteria_flag() -> None:
    bp_without_criteria = MicroMindBlueprintV1(
        blueprint_id="bp-no-criteria",
        title="Legacy Blueprint",
        task_kind="recurring_chore",
        specialty="legacy_helper",
        system_prompt="Perform the legacy classification task accurately.",
        max_turns=2,
        output_schema={
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
        jev_gates=(),
        falsification_criteria=(),
    )

    compat_result = validate_blueprint(bp_without_criteria)
    assert compat_result.ok is True
    assert any("falsification_criteria" in w for w in compat_result.warnings)

    strict_result = validate_blueprint(
        bp_without_criteria,
        require_falsification_criteria=True,
    )
    assert strict_result.ok is False
    assert any("falsification_criteria" in e for e in strict_result.errors)


# ---------------------------------------------------------------------------
# 2. Revived graveyard / reopen ideas -> Blueprint compilation
# ---------------------------------------------------------------------------


def test_compile_blueprint_from_reopen_idea_instance_and_dict() -> None:
    idea = _make_sample_idea()

    from_obj = compile_blueprint_from_reopen_idea(idea)
    from_dict = compile_blueprint_from_reopen_idea(idea.to_dict())

    for receipt in (from_obj, from_dict):
        assert receipt.validation.ok is True
        bp = receipt.blueprint
        assert bp.task_kind == "reopen_idea_revival"
        assert bp.falsification_criteria
        assert any("cache_hit_ratio" in c for c in bp.falsification_criteria)
        assert any("jev_gate:" in c for c in bp.falsification_criteria)
        assert any(g.model == DEFAULT_JEV_MODEL for g in bp.jev_gates)
        assert validate_blueprint(bp, require_falsification_criteria=True).ok is True


def test_compile_from_intake_report_and_compile_ideas_to_blueprints(tmp_path: Path) -> None:
    store_path = _create_repo_with_duplicates(tmp_path)
    report = scan_and_ingest(tmp_path, store_path=store_path, use_s2=False)
    assert report.mined_count >= 2

    via_report = compile_from_intake_report(report)
    via_ideas = compile_ideas_to_blueprints(report.ideas)
    via_report_helper = compile_ideas_to_blueprints(report)

    assert len(via_report) == len(report.ideas)
    assert len(via_ideas) == len(report.ideas)
    assert len(via_report_helper) == len(report.ideas)
    for receipt in (*via_report, *via_ideas, *via_report_helper):
        assert receipt.validation.ok is True
        assert receipt.blueprint.task_kind == "reopen_idea_revival"
        assert receipt.blueprint.falsification_criteria


# ---------------------------------------------------------------------------
# 3. Duplicate-idea filtering & deduplicated intake receipts
# ---------------------------------------------------------------------------


def test_scan_and_ingest_filters_duplicates_and_rescan_is_idempotent(tmp_path: Path) -> None:
    store_path = _create_repo_with_duplicates(tmp_path)

    first = scan_and_ingest(tmp_path, store_path=store_path, use_s2=False)
    assert first.mined_count >= 2
    assert first.ingested_count >= 2
    assert first.duplicate_filtered_count >= 1
    assert len(first.deduplicated_fingerprints) >= 1

    first_dict = first.to_dict()
    assert first_dict["duplicate_filtered_count"] == first.duplicate_filtered_count
    assert first_dict["deduplicated_fingerprints"] == list(first.deduplicated_fingerprints)

    for idea in first.ideas:
        assert idea.falsification_criteria

    second = scan_and_ingest(tmp_path, store_path=store_path, use_s2=False)
    assert second.ingested_count == 0
    assert second.skipped_existing_count >= first.ingested_count
    assert second.duplicate_filtered_count >= first.duplicate_filtered_count
    assert len(second.deduplicated_fingerprints) >= 1


# ---------------------------------------------------------------------------
# 4. Live cellular CLI entrypoint dispatch
# ---------------------------------------------------------------------------


def test_cli_distill_mind_compile_validate_list(tmp_path: Path, capsys) -> None:
    spec_path = tmp_path / "task_spec.json"
    bp_dir = tmp_path / "blueprints"
    bp_out = bp_dir / "bp-cli-test.json"

    spec_path.write_text(
        json.dumps(
            {
                "title": "CLI Compile Smoke",
                "description": "Compile a blueprint through cmd_distill_mind.",
                "falsification_criteria": ["Must emit a summary string."],
            }
        ),
        encoding="utf-8",
    )

    rc_compile = cmd_distill_mind(
        argparse.Namespace(
            distill_mind_cmd="compile",
            input=str(spec_path),
            output=str(bp_out),
            store_dir=None,
            blueprint_id="bp-cli-test",
            task_kind=None,
            max_turns=2,
            no_redact=False,
            json=True,
        )
    )
    assert rc_compile == 0
    compile_payload = json.loads(capsys.readouterr().out)
    assert compile_payload["command"] == "compile"
    assert compile_payload["validation"]["ok"] is True
    assert bp_out.exists()

    rc_validate = cmd_distill_mind(
        argparse.Namespace(
            distill_mind_cmd="validate",
            input=str(bp_out),
            json=True,
        )
    )
    assert rc_validate == 0
    validate_payload = json.loads(capsys.readouterr().out)
    assert validate_payload["command"] == "validate"
    assert validate_payload["ok"] is True

    rc_list = cmd_distill_mind(
        argparse.Namespace(
            distill_mind_cmd="list",
            store_dir=str(bp_dir),
            json=True,
        )
    )
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["command"] == "list"
    assert list_payload["count"] >= 1
    assert any(entry["blueprint_id"] == "bp-cli-test" for entry in list_payload["blueprints"])


def test_cli_reopen_ideas_scan_and_status(tmp_path: Path, capsys) -> None:
    store_path = _create_repo_with_duplicates(tmp_path)

    rc_scan = cmd_reopen_ideas(
        argparse.Namespace(
            reopen_ideas_args=[
                "scan",
                "--repo-root",
                str(tmp_path),
                "--store",
                str(store_path),
                "--no-s2",
                "--json",
            ]
        )
    )
    assert rc_scan == 0
    scan_payload = json.loads(capsys.readouterr().out)
    assert scan_payload["ingested_count"] >= 2
    assert scan_payload["duplicate_filtered_count"] >= 1

    rc_status = cmd_reopen_ideas(
        argparse.Namespace(
            reopen_ideas_args=[
                "status",
                "--repo-root",
                str(tmp_path),
                "--store",
                str(store_path),
                "--json",
            ]
        )
    )
    assert rc_status == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["ok"] is True
    assert status_payload["intake_count"] >= 2
