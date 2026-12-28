"""Behavioral tests for the downstream Reopen Ideas intake engine & CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.reopen_ideas_cmd import _dispatch_reopen_ideas
from fractalpus.pilots.reopen_ideas import (
    DEFAULT_S2_MODEL,
    extract_predicates_s0,
    scan_and_ingest,
    status_summary,
)
from fractalpus.reopen_radar import DEFAULT_STORE_REL, ReopenRadarRegistry


def _build_fixture_repo(root: Path) -> Path:
    """Create a fixture repo with 3 deferred ADRs, 1 accepted ADR, and 2 blocked TODOs."""
    adr_dir = root / "docs" / "adr"
    adr_dir.mkdir(parents=True, exist_ok=True)
    decisions_dir = root / "docs" / "decisions"
    decisions_dir.mkdir(parents=True, exist_ok=True)
    src_dir = root / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    # Deferred ADR 1 (YAML frontmatter + numeric predicate)
    (adr_dir / "0001-rust-hook-rewrite.md").write_text(
        """---
title: Rewrite Hot Hook in Rust
status: deferred
expiry: 2027-06-01
---
# Rewrite Hot Hook in Rust

## Context
Python hook overhead is currently acceptable until latency spikes.

## Reopen Trigger
Reopen when hook_latency_ms <= 10 ms or native_crate_live == true.
""",
        encoding="utf-8",
    )

    # Deferred ADR 2 (Markdown Status heading + numeric predicate)
    (adr_dir / "0002-batch-reranker.md").write_text(
        """# Batch Cross-Encoder Reranker

## Status
Deferred pending lower API pricing.

## Rationale
Per-token inference costs make full reranking uneconomical today.

## Unlock Criteria
Enable when inference_cost_per_1m < 0.25 USD.
""",
        encoding="utf-8",
    )

    # Deferred ADR 3 (docs/decisions/ + inline Status line)
    (decisions_dir / "0003-full-context-indexing.md").write_text(
        """# Full Context Repository Indexing

**Status:** On hold until larger context windows land.

## Revisit When
context_window >= 200000 tokens
""",
        encoding="utf-8",
    )

    # Accepted ADR (must NOT be ingested)
    (adr_dir / "0004-use-pytest.md").write_text(
        """---
title: Use Pytest
status: accepted
---
# Use Pytest

Already implemented and live.
""",
        encoding="utf-8",
    )

    # Blocked TODO 1 (capability blocker)
    (src_dir / "cache.py").write_text(
        """def get_cache():
    # TODO(blocked-by: native_crate_live): switch to mmap cache backend
    return {}
""",
        encoding="utf-8",
    )

    # Blocked TODO 2 (issue blocker + numeric predicate)
    (src_dir / "worker.ts").write_text(
        """export function runWorker() {
  // TODO(blocked-by: #412): enable speculative prefetch when p95_latency_ms <= 25 ms
  return true;
}
""",
        encoding="utf-8",
    )

    return root


def test_fixture_repo_ingests_five_hypotheses_idempotently(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)

    expected_sources = {
        "docs/adr/0001-rust-hook-rewrite.md",
        "docs/adr/0002-batch-reranker.md",
        "docs/decisions/0003-full-context-indexing.md",
        "src/cache.py",
        "src/worker.ts",
    }

    first = scan_and_ingest(repo, use_s2=False)
    assert first.mined_count == len(expected_sources)
    assert first.ingested_count == len(expected_sources)
    assert first.skipped_existing_count == 0
    assert first.source_counts == {"adr": 3, "todo_blocked": 2, "graveyard": 0}
    assert {idea.source_path for idea in first.ideas} == expected_sources
    assert len(set(first.hypothesis_ids)) == len(first.hypothesis_ids)

    store_file = repo / DEFAULT_STORE_REL
    assert store_file.is_file()
    first_lines = store_file.read_text(encoding="utf-8").splitlines()
    assert len(first_lines) == first.ingested_count

    reg = ReopenRadarRegistry(repo_root=repo)
    hypotheses = reg.list_all()
    assert {h.metadata["source_path"] for h in hypotheses} == expected_sources
    for hyp in hypotheses:
        assert hyp.status == "dormant"
        assert len(hyp.conditions) >= 1
        assert hyp.metadata["schema_version"] == "ReopenIdeaV1"
        assert hyp.metadata["intake_fingerprint"]

    # Re-run must be strictly idempotent: zero new records, zero duplicates.
    second = scan_and_ingest(repo, use_s2=False)
    assert second.mined_count == first.mined_count
    assert second.ingested_count == 0
    assert second.skipped_existing_count == first.ingested_count
    second_lines = store_file.read_text(encoding="utf-8").splitlines()
    assert len(second_lines) == len(first_lines)


def test_mined_numeric_predicate_triggers_reopen_radar_evaluate(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    scan_and_ingest(repo, use_s2=False)

    reg = ReopenRadarRegistry(repo_root=repo)
    report = reg.evaluate(metrics={"inference_cost_per_1m": 0.15})
    assert report.reopened_count >= 1
    assert any("0002_batch_reranker" in hid for hid in report.reopened_ids)


def test_idempotency_preserves_reopened_status(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    scan_and_ingest(repo, use_s2=False)

    reg = ReopenRadarRegistry(repo_root=repo)
    target_id = next(h.hypothesis_id for h in reg.list_all() if "0001_rust_hook" in h.hypothesis_id)
    reg.reopen(target_id, reason="trial started")

    rerun = scan_and_ingest(repo, use_s2=False)
    assert rerun.ingested_count == 0
    assert rerun.skipped_existing_count == 5

    reg_after = ReopenRadarRegistry(repo_root=repo)
    hyp_after = reg_after.get(target_id)
    assert hyp_after is not None
    assert hyp_after.status == "reopened_for_trial"


def test_graveyard_notes_mined(tmp_path: Path) -> None:
    graveyard_dir = tmp_path / "docs" / "graveyard"
    graveyard_dir.mkdir(parents=True)
    (graveyard_dir / "ideas.md").write_text(
        """# Graveyard

## Speculative AST Indexing
Paused because memory_mb <= 512 was not met on large monorepos.
""",
        encoding="utf-8",
    )

    report = scan_and_ingest(tmp_path, use_s2=False)
    assert report.source_counts["graveyard"] == 1
    assert report.ingested_count == 1
    conds = report.ideas[0].conditions
    assert any(c.metric_key == "memory_mb" and c.operator == "<=" and c.threshold == 512 for c in conds)


def test_s2_refinement_and_graceful_fallback(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)

    class _FakeS2Client:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail
            self.models: list[str] = []

        def ask_json(self, prompt: str, *, model: str, **kwargs: object) -> SimpleNamespace:
            self.models.append(model)
            if self.fail:
                return SimpleNamespace(ok=False, parsed_json=None)
            return SimpleNamespace(
                ok=True,
                parsed_json={
                    "conditions": [
                        {
                            "metric_key": "s2_latency_ms",
                            "operator": "<=",
                            "threshold": 5,
                            "unit": "ms",
                            "description": "Refined by S2",
                        }
                    ]
                },
            )

    fake_ok = _FakeS2Client(fail=False)
    refined = scan_and_ingest(repo, use_s2=True, s2_client=fake_ok, dry_run=True)
    assert refined.s2_enabled is True
    assert refined.s2_refined_count == 5
    assert refined.s2_fallback_count == 0
    assert all(m == DEFAULT_S2_MODEL for m in fake_ok.models)
    assert all(i.extraction_mode == "s2_deepseek_floor" for i in refined.ideas)

    fake_fail = _FakeS2Client(fail=True)
    fallback = scan_and_ingest(repo, use_s2=True, s2_client=fake_fail, dry_run=True)
    assert fallback.s2_enabled is True
    assert fallback.s2_refined_count == 0
    assert fallback.s2_fallback_count == 5
    assert all(i.extraction_mode == "s0_deterministic" for i in fallback.ideas)


def test_extract_predicates_s0_covers_numeric_and_blocker() -> None:
    conds_num = extract_predicates_s0("Reopen when hook_latency_ms <= 12.5 ms")
    assert any(
        c.metric_key == "hook_latency_ms" and c.operator == "<=" and c.threshold == pytest.approx(12.5)
        for c in conds_num
    )

    conds_issue = extract_predicates_s0("waiting on upstream fix", blocker="#987")
    assert any(c.metric_key == "resolved_blockers" and c.operator == "contains" and c.threshold == "#987" for c in conds_issue)

    conds_flag = extract_predicates_s0("switch backend", blocker="wasm_sandbox_ready")
    assert any(c.metric_key == "wasm_sandbox_ready" and c.operator == "==" and c.threshold is True for c in conds_flag)


def test_cli_self_registers_and_runs_scan_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec = get_command_spec("reopen-ideas")
    assert spec is not None
    assert spec.name == "reopen-ideas"
    assert spec.passthrough is True

    repo = _build_fixture_repo(tmp_path)
    rc_scan = _dispatch_reopen_ideas(["scan", "--repo-root", str(repo), "--no-s2", "--json"])
    assert rc_scan == 0
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["ok"] is True
    assert scan_out["mined_count"] == 5
    assert scan_out["ingested_count"] == 5

    rc_status = _dispatch_reopen_ideas(["status", "--repo-root", str(repo), "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["ok"] is True
    assert status_out["intake_count"] == 5
    assert status_out["intake_by_source"] == {"adr": 3, "todo_blocked": 2, "graveyard": 0}

    summary = status_summary(repo)
    assert summary["intake_count"] == 5


def test_scan_skips_tests_and_docstrings_and_placeholder_blockers(tmp_path: Path) -> None:
    # 1. Test directories and test filenames must be skipped even with valid blockers.
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_fixture.py").write_text(
        "# TODO(blocked-by: real_capability_flag): inside tests dir\n",
        encoding="utf-8",
    )
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "helper.test.ts").write_text(
        "// TODO(blocked-by: #901): inside test.ts file\n",
        encoding="utf-8",
    )
    (src_dir / "test_inline.py").write_text(
        "# TODO(blocked-by: #902): inside test_*.py file\n",
        encoding="utf-8",
    )

    # 2. Docstrings, CLI help strings, and placeholder blockers must be ignored.
    (src_dir / "intake_self.py").write_text(
        '''"""Mines TODO(blocked-by: real_looking_docstring_blocker) notes."""

HELP_TEXT = """
Usage: scan TODO(blocked-by: #777) entries
"""
PATTERN = r"TODO(blocked-by:([^)]+?))"

# TODO(blocked-by: ...): ellipsis placeholder
# TODO(blocked-by: <blocker>): angle-bracket placeholder
# TODO(blocked-by: <...>): angle ellipsis placeholder
# TODO(blocked-by: foo): foo placeholder
# TODO(blocked-by: bar): bar placeholder
# TODO(blocked-by: TODO): todo placeholder
# TODO(blocked-by: ???): punctuation-only placeholder
# TODO(blocked-by: ): empty placeholder
# TODO(blocked-by: real_unlock_flag): genuine blocked TODO in production code
''',
        encoding="utf-8",
    )

    report = scan_and_ingest(tmp_path, use_s2=False, dry_run=True)
    assert report.source_counts["todo_blocked"] == 1
    assert report.mined_count == 1
    idea = report.ideas[0]
    assert idea.source_path == "src/intake_self.py"
    assert idea.blocker == "real_unlock_flag"
    assert "genuine blocked TODO" in idea.title


def test_graveyard_jsonl_mines_real_schemas_and_skips_inactive(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    records = [
        # Shape 1: sleep_autophagy scar_recorded (active)
        {
            "active": True,
            "antibody_advice": "Stop coupling tests/test_example.py to internal refactors.",
            "antibody_state": "active",
            "created_utc": "2026-12-25T13:41:02Z",
            "do_instead": "Refactor tests/test_example.py to assert public behavior contracts.",
            "event": "scar_recorded",
            "expires_utc": "2027-01-08T13:41:02Z",
            "fingerprint": "abc123def456",
            "id": "scar-autophagy-abc123",
            "scar_id": "scar-autophagy-abc123",
            "schema_version": "2.0",
            "severity": "P2",
            "source": "sleep_autophagy",
            "state": "active",
            "status": "active",
            "superseded_by": None,
            "symptom": "tests/test_example.py edited in unrelated refactors (ratio=1.0)",
            "tags": ["autophagy", "cement_test"],
            "title": "Cement test churn: tests/test_example.py",
        },
        # Shape 2: astra scar (active)
        {
            "antibody_state": "active",
            "created_utc": "2026-12-27T09:57:39+00:00",
            "event": "scar",
            "expires_after_waves": 5,
            "fingerprint": "sha256:9e8f2b257eec",
            "id": "scar-9e8f2b257eec",
            "reason": "Broken installations shadow working interpreters when fallback_ms >= 50 ms.",
            "rejection_reason": "no deterministic rule",
            "scar_id": "scar-9e8f2b257eec",
            "schema_version": "2.0",
            "severity": "P1",
            "source": "astra",
            "title": "Broken installations shadow working interpreters.",
        },
        # Inactive: active=False (must skip)
        {
            "active": False,
            "id": "scar-inactive-1",
            "scar_id": "scar-inactive-1",
            "title": "Should be skipped because active is false",
        },
        # Superseded (must skip)
        {
            "active": True,
            "id": "scar-superseded-1",
            "scar_id": "scar-superseded-1",
            "superseded_by": "scar-9e8f2b257eec",
            "title": "Should be skipped because superseded",
        },
        # Resolved status (must skip)
        {
            "status": "resolved",
            "id": "scar-resolved-1",
            "scar_id": "scar-resolved-1",
            "title": "Should be skipped because resolved",
        },
    ]
    jsonl_lines = [json.dumps(r) for r in records]
    jsonl_lines.insert(2, "{not valid json")
    (ops_dir / "graveyard.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    first = scan_and_ingest(tmp_path, use_s2=False)
    assert first.source_counts["graveyard"] == 2
    assert first.ingested_count == 2
    by_path = {i.source_path for i in first.ideas}
    assert by_path == {".ops/graveyard.jsonl"}
    titles = {i.title for i in first.ideas}
    assert "Cement test churn: tests/test_example.py" in titles
    assert "Broken installations shadow working interpreters." in titles
    astra_idea = next(i for i in first.ideas if "Broken installations" in i.title)
    assert astra_idea.line_number == 2
    assert any(c.metric_key == "fallback_ms" and c.operator == ">=" and c.threshold == 50 for c in astra_idea.conditions)
    auto_idea = next(i for i in first.ideas if "Cement test churn" in i.title)
    assert auto_idea.expiry_utc == "2027-01-08T13:41:02Z"
    assert "cement_test" in auto_idea.tags

    second = scan_and_ingest(tmp_path, use_s2=False)
    assert second.mined_count == 2
    assert second.ingested_count == 0
    assert second.skipped_existing_count == 2
