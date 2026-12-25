"""Behavioral tests for Self-Evolving Hosted-Jev Semantic Taste Rubric Optimizer (#2098)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.evolution.jev_rubric_optimizer import (
    EvaluatedRubric,
    LabeledOutcome,
    RubricInvariantError,
    RubricMetrics,
    RubricOptimizer,
    RubricParetoArchive,
    RubricSpec,
    VALID_RUBRIC_DOMAINS,
    assert_rubric_invariants,
    compute_rubric_frontier,
    default_rubric_for_domain,
    dominates_rubric,
    evaluate_rubric,
    generate_candidate_mutations,
    load_labeled_outcomes_jsonl,
    mutate_compress_phrasing,
    mutate_merge_criteria,
    mutate_prune_redundant_clauses,
    mutate_split_criterion,
    mutate_tune_threshold,
    save_labeled_outcomes_jsonl,
    validate_rubric_invariants,
)


def _sample_outcomes(domain: str = "anti_fossilization") -> list[LabeledOutcome]:
    return [
        LabeledOutcome(
            outcome_id="pr-101",
            domain=domain,
            pr_number=101,
            expected_positive=True,
            state={
                "summary": "Adds drop-in cell discovery and behavioral tests without hardcoded registries.",
                "files": ["fractalpus/commands/new_cmd.py", "tests/test_new_cmd.py"],
            },
            positive_signals=("drop-in", "behavioral"),
        ),
        LabeledOutcome(
            outcome_id="pr-102",
            domain=domain,
            pr_number=102,
            expected_positive=True,
            state={
                "summary": "Dynamic plugin registration with real integration behavior checks.",
                "files": ["fractalpus/plugins/loader.py"],
            },
            positive_signals=("dynamic", "behavior"),
        ),
        LabeledOutcome(
            outcome_id="pr-103",
            domain=domain,
            pr_number=103,
            expected_positive=False,
            state={
                "summary": "Hardcoded giant switch table and brittle snapshot pin.",
                "files": ["scripts/legacy_registry.py"],
            },
            positive_signals=("drop-in", "dynamic"),
        ),
        LabeledOutcome(
            outcome_id="pr-104",
            domain=domain,
            pr_number=104,
            expected_positive=False,
            state={
                "summary": "Duplicated constant literal and cement test asserting len(skills).",
                "files": ["tests/test_cement.py"],
            },
            positive_signals=("behavioral", "drop-in"),
        ),
    ]


def test_default_rubrics_all_domains_valid() -> None:
    for domain in VALID_RUBRIC_DOMAINS:
        rubric = default_rubric_for_domain(domain)
        assert rubric.domain == domain
        assert rubric.token_estimate > 0
        assert validate_rubric_invariants(rubric) == []
        roundtrip = RubricSpec.from_dict(rubric.to_dict())
        assert roundtrip.rubric_sha256() == rubric.rubric_sha256()


def test_rubric_invariants_reject_invalid_specs() -> None:
    bad_domain = RubricSpec(
        rubric_id="bad-1",
        domain="unknown_domain",
        prompt="Evaluate this PR.",
        questions=({"id": "q1", "type": "noul", "instructions": "Does it pass real checks?"},),
    )
    with pytest.raises(RubricInvariantError):
        assert_rubric_invariants(bad_domain)

    ambiguous = RubricSpec(
        rubric_id="bad-2",
        domain="routing",
        prompt="maybe",
        questions=({"id": "q1", "type": "noul", "instructions": "ok"},),
    )
    violations = validate_rubric_invariants(ambiguous)
    assert any("ambiguous" in v for v in violations)

    empty_q = RubricSpec(
        rubric_id="bad-3",
        domain="exorcism",
        prompt="Check whether dead code is removed.",
        questions=(),
    )
    assert any("at least one criterion" in v for v in validate_rubric_invariants(empty_q))


def test_deterministic_mutation_operators_preserve_invariants() -> None:
    seed = default_rubric_for_domain("anti_fossilization")

    compressed = mutate_compress_phrasing(seed)
    assert compressed is not None
    assert compressed.token_estimate < seed.token_estimate
    assert compressed.parent_id == seed.rubric_id
    assert validate_rubric_invariants(compressed) == []

    merged = mutate_merge_criteria(seed)
    assert merged is not None
    assert len(merged.questions) == len(seed.questions) - 1
    assert validate_rubric_invariants(merged) == []

    split = mutate_split_criterion(merged)
    assert split is not None
    assert len(split.questions) == len(merged.questions) + 1
    assert validate_rubric_invariants(split) == []

    tuned = mutate_tune_threshold(seed, +0.10)
    assert tuned is not None
    assert tuned.threshold == pytest.approx(0.60)

    redundant_seed = RubricSpec(
        rubric_id="dup-v1",
        domain="prior_art",
        prompt="Reuse SSOT helpers. Reuse SSOT helpers.",
        questions=(
            {"id": "q1", "type": "noul", "instructions": "Does it reuse canonical SSOT helpers?"},
            {"id": "q2", "type": "noul", "instructions": "Does it reuse canonical SSOT helpers?"},
        ),
    )
    pruned = mutate_prune_redundant_clauses(redundant_seed)
    assert pruned is not None
    assert len(pruned.questions) == 1

    candidates = generate_candidate_mutations(seed)
    assert len(candidates) >= 3
    for cand in candidates:
        assert validate_rubric_invariants(cand) == []


def test_jsonl_outcomes_roundtrip(tmp_path: Path) -> None:
    outcomes = _sample_outcomes("routing")
    path = tmp_path / "outcomes.jsonl"
    save_labeled_outcomes_jsonl(path, outcomes)
    loaded = load_labeled_outcomes_jsonl(path, domain="routing")
    assert len(loaded) == len(outcomes)
    assert [o.outcome_id for o in loaded] == [o.outcome_id for o in outcomes]
    assert load_labeled_outcomes_jsonl(path, domain="exorcism") == []


def test_offline_evaluation_and_cost_uses_ledger_ssot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    rubric = default_rubric_for_domain("anti_fossilization")
    outcomes = _sample_outcomes("anti_fossilization")

    metrics = evaluate_rubric(rubric, outcomes, use_live_jev=True)
    assert metrics.evidence_class == "offline_deterministic_fallback"
    assert metrics.model == HOSTED_JEV_MODEL_ID
    assert metrics.pricing_basis == HOSTED_JEV_PRICING_BASIS
    assert 0.0 <= metrics.f1 <= 1.0
    assert metrics.avg_input_tokens > 0
    assert metrics.p50_latency_ms > 0
    expected_cost = estimate_hosted_jev_cost_usd(
        int(round(metrics.avg_input_tokens * metrics.sample_count)), 0
    )
    assert metrics.estimated_cost_usd == pytest.approx(expected_cost, rel=1e-3)


def test_live_jev_path_records_call_id_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-ephemeral-key")

    def _fake_ask_pack(state, questions, **kwargs):
        is_pos = state.get("pr_number") in (101, 102)
        answers = {q["id"]: ("yes" if is_pos else "no") for q in questions}
        return SimpleNamespace(
            status="ok",
            call_id=f"jev-call-{state.get('pr_number')}",
            latency_ms=42.5,
            input_tokens=85,
            output_tokens=0,
            answer=answers,
        )

    monkeypatch.setattr(
        "fractalpus.evolution.jev_rubric_optimizer.ask_pack",
        _fake_ask_pack,
    )
    rubric = default_rubric_for_domain("anti_fossilization")
    outcomes = _sample_outcomes("anti_fossilization")
    metrics = evaluate_rubric(rubric, outcomes, use_live_jev=True)
    assert metrics.evidence_class == "live_hosted_jev"
    assert metrics.f1 == pytest.approx(1.0)
    assert metrics.p50_latency_ms == pytest.approx(42.5)
    assert metrics.call_ids == ("jev-call-101", "jev-call-102", "jev-call-103", "jev-call-104")


def test_pareto_dominance_and_archive_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    m_better = RubricMetrics(
        f1=0.92,
        precision=0.92,
        recall=0.92,
        avg_input_tokens=80.0,
        p50_latency_ms=55.0,
        estimated_cost_usd=0.00001,
        sample_count=4,
        evidence_class="offline_deterministic_fallback",
    )
    m_worse = RubricMetrics(
        f1=0.80,
        precision=0.80,
        recall=0.80,
        avg_input_tokens=120.0,
        p50_latency_ms=90.0,
        estimated_cost_usd=0.00002,
        sample_count=4,
        evidence_class="offline_deterministic_fallback",
    )
    assert dominates_rubric(m_better, m_worse)
    assert not dominates_rubric(m_worse, m_better)

    r1 = default_rubric_for_domain("prior_art")
    r2 = mutate_compress_phrasing(r1)
    assert r2 is not None
    ev1 = EvaluatedRubric(rubric=r1, metrics=m_worse)
    ev2 = EvaluatedRubric(rubric=r2, metrics=m_better)
    frontier = compute_rubric_frontier([ev1, ev2])
    assert [e.rubric.rubric_id for e in frontier] == [r2.rubric_id]

    archive = RubricParetoArchive(tmp_path / "archive")
    archive.record(ev1, generation=0)
    archive.record(ev2, generation=1)
    assert archive.archive_path.is_file()
    loaded_frontier = archive.frontier(domain="prior_art")
    assert [e.rubric.rubric_id for e in loaded_frontier] == [r2.rubric_id]

    snap_path = tmp_path / "snapshot.json"
    archive.save_snapshot_json(snap_path, domain="prior_art")
    loaded_snap = RubricParetoArchive.load_snapshot_json(snap_path)
    assert loaded_snap["frontier_count"] == 1
    assert loaded_snap["total_evaluated"] == 2


def test_optimizer_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    outcomes_path = tmp_path / "outcomes.jsonl"
    save_labeled_outcomes_jsonl(outcomes_path, _sample_outcomes("anti_fossilization"))

    optimizer = RubricOptimizer(tmp_path / "opt_archive")
    report = optimizer.optimize(
        default_rubric_for_domain("anti_fossilization"),
        load_labeled_outcomes_jsonl(outcomes_path, domain="anti_fossilization"),
        generations=1,
        use_live_jev=False,
    )
    assert report.total_evaluated >= 2
    assert len(report.frontier) >= 1
    assert report.meets_latency_target is True

    snap_out = tmp_path / "snap.json"
    optimizer.archive.save_snapshot_json(snap_out, domain="anti_fossilization")
    assert snap_out.is_file()
    loaded = RubricParetoArchive.load_snapshot_json(snap_out)
    assert loaded["frontier_count"] == len(report.frontier)
