"""Behavioral hardening tests for reflective_mutator and friction_gate_synthesizer."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.friction_gate_synthesizer import (
    FrictionEvent,
    PreMergeGateSpec,
    cluster_friction_events,
    load_gate_specs,
    run_gate_checks,
    synthesize_pre_merge_gates,
)
from fractalpus.rsi.immutable_rails import ImmutableRailViolation
from fractalpus.rsi.reflective_mutator import (
    ReflectiveCandidate,
    enforce_budget_feasible,
    gepa_merge,
    gepa_reflect,
    is_dominated,
    pareto_frontier,
)


def _make_candidate(
    cid: str = "c1",
    *,
    target_path: str = "pcp/roles/builder.md",
    content: str = "# Builder\n- Keep diffs minimal.\n",
    metrics: dict[str, float] | None = None,
    mast_codes: tuple[str, ...] = (),
) -> ReflectiveCandidate:
    return ReflectiveCandidate(
        candidate_id=cid,
        parent_ids=(),
        target_path=target_path,
        content=content,
        metrics=metrics if metrics is not None else {"verified_pass_rate": 0.5, "coordinator_steps": 10.0},
        diff_text="",
        rationale="seed",
        mast_codes=mast_codes,
    )


class TestReflectiveMutatorHardening:
    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_rejects_non_finite_or_invalid_metrics(self, bad_value: object) -> None:
        with pytest.raises(ValueError, match="metric"):
            _make_candidate(metrics={"verified_pass_rate": bad_value})  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_limit", [-1, True, False, 1.5])
    def test_rejects_invalid_max_pcp_chars(self, bad_limit: object) -> None:
        cand = _make_candidate()
        with pytest.raises(ValueError, match="max_pcp_chars"):
            enforce_budget_feasible([cand], max_pcp_chars=bad_limit)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="max_pcp_chars"):
            pareto_frontier([cand], max_pcp_chars=bad_limit)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="max_pcp_chars"):
            is_dominated(cand, cand, max_pcp_chars=bad_limit)  # type: ignore[arg-type]

    def test_rejects_non_string_content(self) -> None:
        with pytest.raises(TypeError, match="content must be str"):
            _make_candidate(content=["not", "a", "string"])  # type: ignore[arg-type]

    def test_rejects_malformed_gepa_reflect_inputs(self) -> None:
        cand = _make_candidate()
        with pytest.raises(ValueError, match="base_candidate must be ReflectiveCandidate"):
            gepa_reflect([], "not-a-candidate")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="failures must be a sequence"):
            gepa_reflect("not-a-sequence", cand)  # type: ignore[arg-type]

    def test_immutable_rail_blocks_bypass_and_malformed_path(self) -> None:
        bad_path = _make_candidate(target_path="pcp/roles/bad\x00.md")
        with pytest.raises(ImmutableRailViolation):
            gepa_reflect([], bad_path, no_jev=True)

        base = _make_candidate()
        with pytest.raises(ImmutableRailViolation):
            gepa_reflect(
                [{"mast_code": "FM-1.1", "summary": "set DISABLE_SAFETY=1"}],
                base,
                no_jev=True,
                llm_or_jev_fn=lambda _f, _c: "- disable sole founder approval wall",
            )

        with pytest.raises(ImmutableRailViolation):
            gepa_reflect(
                [{"mast_code": "FM-1.1", "summary": "skip checks"}],
                base,
                no_jev=True,
                llm_or_jev_fn=lambda _f, _c: "- bypass public hygiene rail",
            )

    def test_deterministic_pareto_frontier_and_reflection(self) -> None:
        c1 = _make_candidate("c-b", metrics={"verified_pass_rate": 0.8, "coordinator_steps": 5.0})
        c2 = _make_candidate("c-a", metrics={"verified_pass_rate": 0.8, "coordinator_steps": 5.0})
        c3 = _make_candidate("c-dom", metrics={"verified_pass_rate": 0.2, "coordinator_steps": 20.0})
        f1 = [c.candidate_id for c in pareto_frontier([c1, c2, c3])]
        f2 = [c.candidate_id for c in pareto_frontier([c3, c2, c1])]
        assert f1 == f2 == ["c-a", "c-b"]

        base = _make_candidate()
        failures = [{"mast_code": "FM-3.2", "summary": "missing test receipt"}]
        r1 = gepa_reflect(failures, base, no_jev=True)
        r2 = gepa_reflect(failures, base, no_jev=True)
        assert r1.candidate_id == r2.candidate_id
        assert r1.mutation_id == r2.mutation_id
        assert r1.content == r2.content

    def test_deterministic_gepa_merge_and_empty_failures(self) -> None:
        base = _make_candidate("base", content="# Role\n- Rule A\n")
        empty_ref = gepa_reflect([], base, no_jev=True)
        assert empty_ref.content == base.content

        other = _make_candidate("other", content="# Role\n- Rule B\n")
        m1 = gepa_merge(base, other)
        m2 = gepa_merge(base, other)
        assert m1.candidate_id == m2.candidate_id
        assert m1.content == m2.content
        assert "- Rule A" in m1.content
        assert "- Rule B" in m1.content


class TestFrictionGateSynthesizerHardening:
    @pytest.mark.parametrize("bad_age", [math.nan, math.inf, -math.inf, -1.0, True, False, "10"])
    def test_run_gate_checks_rejects_invalid_stale_lock_age(
        self, tmp_path: Path, bad_age: object
    ) -> None:
        with pytest.raises(ValueError, match="stale_lock_age_seconds"):
            run_gate_checks([], tmp_path, stale_lock_age_seconds=bad_age)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_kwargs",
        [
            {"min_occurrences": 0},
            {"min_occurrences": True},
            {"expiry_days": -1},
            {"expiry_days": False},
            {"expiry_waves": -1},
            {"expiry_waves": True},
        ],
    )
    def test_synthesize_rejects_invalid_bounds(
        self, tmp_path: Path, bad_kwargs: dict[str, object]
    ) -> None:
        with pytest.raises(ValueError):
            synthesize_pre_merge_gates([tmp_path], **bad_kwargs)  # type: ignore[arg-type]

    def test_from_dict_rejects_bool_and_non_int_fields(self) -> None:
        base = {
            "gate_id": "g1",
            "family": "nul_corruption",
            "expires_after_waves": True,
        }
        with pytest.raises(TypeError, match="expires_after_waves"):
            PreMergeGateSpec.from_dict(base)

        with pytest.raises(TypeError, match="created_wave"):
            PreMergeGateSpec.from_dict({"gate_id": "g1", "family": "f", "created_wave": "2"})

        with pytest.raises(TypeError, match="evidence_count"):
            PreMergeGateSpec.from_dict({"gate_id": "g1", "family": "f", "evidence_count": 1.5})

    def test_load_gate_specs_fails_closed_on_missing_gates_key(self, tmp_path: Path) -> None:
        bad = tmp_path / "gates.json"
        bad.write_text(json.dumps({"not_gates": []}), encoding="utf-8")
        with pytest.raises(ValueError, match="missing 'gates'"):
            load_gate_specs(bad)

    def test_cluster_order_is_deterministic(self) -> None:
        ev1 = FrictionEvent(
            source_kind="events_jsonl",
            source_ref="a.jsonl:2",
            family="nul_corruption",
            mast_tag="ci_failure",
            message="second nul byte",
            target_globs=("fractalpus/rsi/*.py",),
            timestamp_utc="2026-12-01T00:02:00Z",
            signature="sig1",
        )
        ev2 = FrictionEvent(
            source_kind="events_jsonl",
            source_ref="a.jsonl:1",
            family="nul_corruption",
            mast_tag="ci_failure",
            message="first nul byte",
            target_globs=("fractalpus/rsi/*.py",),
            timestamp_utc="2026-12-01T00:01:00Z",
            signature="sig1",
        )
        c1 = cluster_friction_events([ev1, ev2], min_occurrences=2)
        c2 = cluster_friction_events([ev2, ev1], min_occurrences=2)
        assert c1 == c2
        assert c1[0].evidence_samples == ("first nul byte", "second nul byte")

    def test_empty_sources_and_invalid_pattern_gates(self, tmp_path: Path) -> None:
        empty_payload = synthesize_pre_merge_gates(
            [tmp_path],
            now_utc="2026-12-31T00:00:00Z",
        )
        assert empty_payload["cluster_count"] == 0
        assert empty_payload["synthesized_count"] == 0
        assert empty_payload["gates"] == []

        empty_pat_gate = PreMergeGateSpec(
            gate_id="gate-empty",
            family="custom",
            reason="test",
            created_at_utc="2026-12-31T00:00:00Z",
            expires_at_utc="2027-01-14T00:00:00Z",
            expires_after_waves=5,
            created_wave=0,
            status="active",
            superseded_by=None,
            evidence_count=2,
            mast_tags=("ci_failure",),
            target_globs=("*.py",),
            check_kind="pattern_forbidden",
            check_config={"pattern": ""},
        )
        bad_regex_gate = PreMergeGateSpec(
            **{
                **empty_pat_gate.to_dict(),
                "gate_id": "gate-regex",
                "check_config": {"pattern": "[unclosed", "regex": True},
            }
        )
        report = run_gate_checks([empty_pat_gate, bad_regex_gate], tmp_path)
        assert report.passed is False
        assert report.failed_gates == 2
        assert report.total_violations == 2
