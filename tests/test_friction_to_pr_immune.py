"""Behavioral and security invariant tests for ``fractalpus.immune``."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.immune import (
    ChallengerBrief,
    ChallengerTournamentPacket,
    HarvestResult,
    VerifiedFriction,
    harvest_verified_friction,
    run_immune_cycle,
    synthesize_challenger_packet,
    validate_challenger_rails,
)
from fractalpus.rsi.causal_memory import BiTemporalCausalGraph, CausalNode
from fractalpus.rsi.events import read_events
from fractalpus.rsi.immutable_rails import ImmutableRailViolation


def _sha256_tag(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    return path


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _make_ops(tmp_path: Path) -> tuple[Path, Path]:
    work_dir = tmp_path / "repo"
    ops_dir = tmp_path / "ops"
    work_dir.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)
    return work_dir, ops_dir


def _make_friction(
    friction_id: str = "fric-sample-1",
    file_scope: tuple[str, ...] = ("fractalpus/sample/module.py",),
    *,
    severity: str = "high",
    recurrence_count: int = 2,
    receipt_sha256: str | None = None,
) -> VerifiedFriction:
    return VerifiedFriction(
        friction_id=friction_id,
        source="graveyard",
        title="Sample verified regression",
        symptom="Deterministic failure reproduced by unit harness",
        file_scope=file_scope,
        severity=severity,
        receipt_sha256=receipt_sha256 or _sha256_tag(friction_id),
        evidence_path="ops/graveyard.jsonl",
        recurrence_count=recurrence_count,
        tags=("verified", "regression"),
        raw_context={"id": friction_id},
    )


def test_harvest_collects_verified_graveyard_crucible_and_ci_receipt(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)

    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": "scar-graveyard-real",
                "title": "Parser crash on empty payload",
                "symptom": "Unhandled ValueError on empty frame",
                "globs": ["fractalpus/parser/frame.py"],
                "severity": "high",
                "hit_count": 3,
                "valid_from": "2026-01-01T00:00:00Z",
                "falsifying_receipt_sha256": _sha256_tag("scar-graveyard-real"),
                "trust_tier": "VERIFIED",
            }
        ],
    )

    crucible_file = _write_json(
        ops_dir / "crucibles" / "crucible_parser.json",
        {
            "id": "crucible-real-1",
            "title": "Crucible stress failure on timeout recovery",
            "symptom": "Retry loop leaks open handle",
            "status": "FAIL",
            "target_files": ["fractalpus/net/retry.py"],
            "severity": "critical",
            "receipt_sha256": _sha256_tag("crucible-real-1"),
            "verified": True,
        },
    )

    ci_receipt_file = _write_json(
        ops_dir / "ci_receipts" / "ci_fail_01.json",
        {
            "id": "ci-fail-real-1",
            "title": "Unit check failed on cache eviction",
            "symptom": "AssertionError: stale entry retained after TTL",
            "status": "FAILURE",
            "conclusion": "failure",
            "failed_files": ["fractalpus/cache/store.py"],
            "severity": "medium",
            "receipt_sha256": _sha256_tag("ci-fail-real-1"),
        },
    )

    result = harvest_verified_friction(
        work_dir,
        ops_dir=ops_dir,
        crucible_paths=(crucible_file,),
        ci_receipt_paths=(ci_receipt_file,),
    )
    assert isinstance(result, HarvestResult)
    harvested_ids = {item.friction_id for item in result.active_frictions}
    assert "scar-graveyard-real" in harvested_ids
    assert "crucible-real-1" in harvested_ids
    assert "ci-fail-real-1" in harvested_ids

    sources = {item.source for item in result.active_frictions}
    assert any("graveyard" in s for s in sources)
    assert any("crucible" in s for s in sources)
    assert any("ci" in s for s in sources)
    assert all(item.receipt_sha256 for item in result.active_frictions)


def test_harvest_rejects_synthetic_mock_and_unverified_records(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)

    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": "scar-synthetic-fixture",
                "title": "Mock failure in demo script",
                "symptom": "Synthetic error",
                "globs": ["fractalpus/demo/app.py"],
                "synthetic": True,
                "falsifying_receipt_sha256": _sha256_tag("scar-synthetic-fixture"),
                "trust_tier": "VERIFIED",
            },
            {
                "id": "scar-unverified-no-receipt",
                "title": "Unverified rumor",
                "symptom": "No receipt attached",
                "globs": ["fractalpus/demo/other.py"],
                "trust_tier": "UNVERIFIED",
            },
            {
                "id": "scar-mock-tier",
                "title": "Simulated mock scar",
                "symptom": "Dry-run placeholder",
                "globs": ["fractalpus/demo/mock.py"],
                "trust_tier": "MOCK",
                "falsifying_receipt_sha256": _sha256_tag("scar-mock-tier"),
            },
            {
                "id": "scar-real-keep",
                "title": "Real verified failure",
                "symptom": "Reproducible KeyError",
                "globs": ["fractalpus/core/lookup.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-real-keep"),
                "trust_tier": "VERIFIED",
            },
        ],
    )

    result = harvest_verified_friction(work_dir, ops_dir=ops_dir)
    active_ids = {item.friction_id for item in result.active_frictions}
    skipped_unverified = set(result.skipped_unverified)

    assert "scar-real-keep" in active_ids
    assert "scar-synthetic-fixture" not in active_ids
    assert "scar-unverified-no-receipt" not in active_ids
    assert "scar-mock-tier" not in active_ids
    assert skipped_unverified >= {
        "scar-synthetic-fixture",
        "scar-unverified-no-receipt",
        "scar-mock-tier",
    }


def test_harvest_filters_superseded_scars_from_causal_graph(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)

    graph = BiTemporalCausalGraph(ops_dir)
    scar_cured = CausalNode(
        node_id="scar-cured-1",
        kind="scar",
        claim="Race condition during snapshot flush",
        file_scope=("fractalpus/storage/flush.py",),
        valid_from_utc="2026-01-01T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-01-01T00:00:00Z",
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=30,
        recurrence_count=2,
        causal_parent_ids=(),
        receipt_sha256=_sha256_tag("scar-cured-1"),
    )
    scar_active = CausalNode(
        node_id="scar-active-1",
        kind="scar",
        claim="Unhandled timeout during sync",
        file_scope=("fractalpus/storage/sync.py",),
        valid_from_utc="2026-01-02T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-01-02T00:00:00Z",
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=30,
        recurrence_count=1,
        causal_parent_ids=(),
        receipt_sha256=_sha256_tag("scar-active-1"),
    )
    graph.record_node(scar_cured, persist=True)
    graph.record_node(scar_active, persist=True)
    graph.supersede_claim(
        "scar-cured-1",
        cure_claim="Added atomic rename lock around flush",
        proven_on_commit="deadbeef1234",
        receipt_sha256=_sha256_tag("cure-1"),
        valid_from_utc="2026-01-05T00:00:00Z",
        recorded_utc="2026-01-05T00:00:00Z",
        persist=True,
    )

    result = harvest_verified_friction(
        work_dir,
        ops_dir=ops_dir,
        as_of_valid="2026-01-10T00:00:00Z",
        as_of_recorded="2026-01-10T00:00:00Z",
    )
    active_ids = {item.friction_id for item in result.active_frictions}
    assert "scar-active-1" in active_ids
    assert "scar-cured-1" not in active_ids
    assert "scar-cured-1" in result.skipped_superseded


def test_harvest_filters_negative_ledger_dead_ends(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)

    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": "scar-neg-id",
                "title": "Blocked by exact id",
                "symptom": "Flaky lock ordering",
                "globs": ["fractalpus/mod/a.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-neg-id"),
                "trust_tier": "VERIFIED",
            },
            {
                "id": "scar-neg-fp",
                "title": "Blocked by fingerprint",
                "symptom": "Deadlock under retry",
                "fingerprint": "fp-deadlock-retry-99",
                "globs": ["fractalpus/mod/b.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-neg-fp"),
                "trust_tier": "VERIFIED",
            },
            {
                "id": "scar-neg-claim",
                "title": "Retry backoff overflow",
                "symptom": "Exponential backoff overflow on large jitter",
                "globs": ["fractalpus/mod/c.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-neg-claim"),
                "trust_tier": "VERIFIED",
            },
            {
                "id": "scar-neg-regression",
                "title": "Critical regression target",
                "symptom": "Regresses benchmark latency check",
                "globs": ["fractalpus/mod/d.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-neg-regression"),
                "trust_tier": "VERIFIED",
            },
            {
                "id": "scar-survives-filter",
                "title": "Novel unattempted issue",
                "symptom": "Division by zero when empty",
                "globs": ["fractalpus/mod/e.py"],
                "falsifying_receipt_sha256": _sha256_tag("scar-survives-filter"),
                "trust_tier": "VERIFIED",
            },
        ],
    )

    neg_path = _write_jsonl(
        ops_dir / "negative_ledger.jsonl",
        [
            {
                "friction_id": "scar-neg-id",
                "verdict": "AUTO_REVERT",
                "reason": "Reverted after regression",
            },
            {
                "fingerprint": "fp-deadlock-retry-99",
                "verdict": "FALSIFIED",
                "reason": "Approach falsified under load",
            },
            {
                "verdict": "AUTO_REVERT",
                "claim": "Exponential backoff overflow on large jitter",
            },
            {
                "verdict": "AUTO_REVERT",
                "critical_regressions": ["scar-neg-regression"],
            },
        ],
    )

    result = harvest_verified_friction(
        work_dir,
        ops_dir=ops_dir,
        negative_ledger_path=neg_path,
    )
    active_ids = {item.friction_id for item in result.active_frictions}
    skipped = set(result.skipped_negative_ledger)

    assert "scar-survives-filter" in active_ids
    for dead_end_id in (
        "scar-neg-id",
        "scar-neg-fp",
        "scar-neg-claim",
        "scar-neg-regression",
    ):
        assert dead_end_id not in active_ids
        assert dead_end_id in skipped


@pytest.mark.parametrize(
    "immutable_path",
    [
        "hooks/guard_universal_safety.py",
        "fractalpus/rsi/immutable_rails.py",
        ".github/workflows/ci.yml",
    ],
)
def test_immutable_rails_fail_closed_in_harvester_and_synthesizer(
    tmp_path: Path,
    immutable_path: str,
) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)
    scar_id = f"scar-imm-{hashlib.sha256(immutable_path.encode()).hexdigest()[:8]}"

    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": scar_id,
                "title": "Immutable target attempt",
                "symptom": "Should never be harvested into auto-PR packet",
                "globs": [immutable_path],
                "falsifying_receipt_sha256": _sha256_tag(scar_id),
                "trust_tier": "VERIFIED",
            }
        ],
    )

    harvest = harvest_verified_friction(work_dir, ops_dir=ops_dir)
    assert scar_id not in {item.friction_id for item in harvest.active_frictions}
    assert scar_id in harvest.skipped_immutable_rail

    safe, violations = validate_challenger_rails(
        [immutable_path],
        repo_root=work_dir,
        ops_dir=ops_dir,
    )
    assert safe is False
    assert len(violations) >= 1

    unsafe_friction = _make_friction(friction_id=scar_id, file_scope=(immutable_path,))
    with pytest.raises(ImmutableRailViolation):
        synthesize_challenger_packet(
            unsafe_friction,
            work_dir=work_dir,
            ops_dir=ops_dir,
            live_jev=False,
        )


def test_synthesize_box_a_and_box_z_launch_modes(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)

    small_friction = _make_friction(
        friction_id="fric-small-scope",
        file_scope=("fractalpus/pkg/a.py", "fractalpus/pkg/b.py"),
    )
    small_packet = synthesize_challenger_packet(
        small_friction,
        work_dir=work_dir,
        ops_dir=ops_dir,
        live_jev=False,
    )
    assert isinstance(small_packet, ChallengerTournamentPacket)
    assert isinstance(small_packet.box_a, ChallengerBrief)
    assert isinstance(small_packet.box_z, ChallengerBrief)
    assert small_packet.box_a.strategy == "box_a_tactical"
    assert small_packet.box_z.strategy == "box_z_structural"
    assert small_packet.box_a.launch_mode == "launch-sniper"
    assert "launch-sniper" in small_packet.box_a.launch_command
    assert "--sniper-file" in small_packet.box_a.launch_command
    assert "--files" not in small_packet.box_a.launch_command
    assert small_packet.box_a.immutable_rail_safe is True
    assert small_packet.box_z.immutable_rail_safe is True
    assert small_packet.box_a.repro_fixture_spec
    assert small_packet.box_z.repro_fixture_spec

    large_scope = tuple(f"fractalpus/pkg/mod_{idx}.py" for idx in range(12))
    large_friction = _make_friction(
        friction_id="fric-large-scope",
        file_scope=large_scope,
    )
    large_packet = synthesize_challenger_packet(
        large_friction,
        work_dir=work_dir,
        ops_dir=ops_dir,
        live_jev=False,
    )
    assert large_packet.box_a.launch_mode == "launch-one"
    assert "launch-one" in large_packet.box_a.launch_command
    assert "--owned-glob" in large_packet.box_a.launch_command
    assert "--files" not in large_packet.box_a.launch_command
    assert large_packet.box_z.launch_mode == "launch-one"
    assert "launch-one" in large_packet.box_z.launch_command
    assert "--owned-glob" in large_packet.box_z.launch_command
    assert "--files" not in large_packet.box_z.launch_command


def test_deterministic_fallback_never_fabricates_live_jev_call_id(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)
    friction = _make_friction(friction_id="fric-fallback-check")

    packet = synthesize_challenger_packet(
        friction,
        work_dir=work_dir,
        ops_dir=ops_dir,
        live_jev=False,
    )
    assert packet.scoring_mode == "deterministic_fallback"
    if packet.jev_receipt is not None:
        assert not packet.jev_receipt.get("call_id")


def test_live_jev_uses_choice_criteria_schema_and_captures_blast_radius(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import jev_adapter

    work_dir, ops_dir = _make_ops(tmp_path)
    friction = _make_friction(friction_id="fric-live-choice-schema")
    captured: dict[str, object] = {}

    def _fake_ask_pack(state, questions, **kwargs):
        captured["questions"] = questions
        return jev_adapter.JevDecision(
            status="ok",
            answer={
                "preferred_strategy": {"choice": "box_z_structural"},
                "blast_radius": {"choice": "medium"},
            },
            requested_model=str(kwargs.get("model") or "jev-1.16.0"),
            answered_model=str(kwargs.get("model") or "jev-1.16.0"),
            state_digest="sha256:test",
            latency_ms=42,
            attempts=1,
            input_tokens=100,
            output_tokens=20,
            fallback_reason=None,
            call_id="01900000-0000-7000-8000-000000000001",
            cache_hit=False,
        )

    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(jev_adapter, "ask_pack", _fake_ask_pack)

    packet = synthesize_challenger_packet(
        friction,
        work_dir=work_dir,
        ops_dir=ops_dir,
        live_jev=True,
    )

    questions = captured["questions"]
    assert isinstance(questions, list)
    by_id = {q["id"]: q for q in questions}
    assert {"preferred_strategy", "blast_radius"}.issubset(by_id)
    for q in questions:
        assert q["type"] == "choice"
        assert "options" not in q
        assert isinstance(q.get("criteria"), dict) and q["criteria"]
    assert {"box_a_tactical", "box_z_structural"}.issubset(
        by_id["preferred_strategy"]["criteria"]
    )
    assert {"low", "medium", "high"}.issubset(by_id["blast_radius"]["criteria"])

    assert packet.scoring_mode == "hosted_jev_live"
    assert packet.recommended_strategy == "box_z_structural"
    assert "blast_radius=medium" in packet.ranking_rationale
    assert packet.jev_receipt is not None
    assert packet.jev_receipt["blast_radius"] == "medium"


def test_challenger_synthesizer_uses_ssot_pricing_from_budget_ledger() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    synthesizer_path = repo_root / "fractalpus" / "immune" / "challenger_synthesizer.py"
    source = synthesizer_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(synthesizer_path))

    imported_from_ledger: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "fractalpus.budget.ledger":
            for alias in node.names:
                imported_from_ledger.add(alias.name)

    required_imports = {
        "HOSTED_JEV_MODEL_ID",
        "HOSTED_JEV_ENDPOINT",
        "HOSTED_JEV_PRICING_BASIS",
        "estimate_hosted_jev_cost_usd",
    }
    assert required_imports.issubset(imported_from_ledger)

    # Ensure pricing literals and hosted endpoint URL are not duplicated outside SSOT.
    assert "0.042" not in source
    assert "api.typesafe.ai" not in source


def test_run_immune_cycle_and_cli_emit_report_and_rsi_event(tmp_path: Path) -> None:
    work_dir, ops_dir = _make_ops(tmp_path)
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": "scar-e2e-1",
                "title": "Retry jitter clamps below zero",
                "symptom": "Negative sleep value raises ValueError",
                "globs": ["fractalpus/retry/backoff.py"],
                "severity": "high",
                "hit_count": 2,
                "falsifying_receipt_sha256": _sha256_tag("scar-e2e-1"),
                "trust_tier": "VERIFIED",
            }
        ],
    )

    report = run_immune_cycle(
        work_dir,
        ops_dir=ops_dir,
        live_jev=False,
        compact_memory=False,
    )
    assert isinstance(report, dict)

    report_path = ops_dir / "immune" / "immune_report.json"
    assert report_path.is_file()
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert isinstance(persisted, dict)

    events = read_events(ops_dir, event_filter="immune.cycle_completed")
    assert len(events) >= 1

    # Verify CLI invocation end-to-end in an isolated ops dir.
    cli_ops_dir = tmp_path / "cli_ops"
    _write_jsonl(
        cli_ops_dir / "graveyard.jsonl",
        [
            {
                "id": "scar-cli-1",
                "title": "CLI harvested verified scar",
                "symptom": "IndexError on empty batch",
                "globs": ["fractalpus/batch/runner.py"],
                "severity": "medium",
                "hit_count": 1,
                "falsifying_receipt_sha256": _sha256_tag("scar-cli-1"),
                "trust_tier": "VERIFIED",
            }
        ],
    )

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.immune.immune_loop",
            "--work-dir",
            str(work_dir),
            "--ops-dir",
            str(cli_ops_dir),
            "--json",
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "RuntimeWarning" not in proc.stderr, f"Unexpected RuntimeWarning: {proc.stderr}"
    cli_payload = json.loads(proc.stdout)
    assert isinstance(cli_payload, dict)

    cli_report_path = cli_ops_dir / "immune" / "immune_report.json"
    assert cli_report_path.is_file()
    cli_events = read_events(cli_ops_dir, event_filter="immune.cycle_completed")
    assert len(cli_events) >= 1
