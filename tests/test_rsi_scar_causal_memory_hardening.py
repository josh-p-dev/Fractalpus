"""Behavioral hardening tests for RSI scar_compiler and causal_memory."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.rsi.causal_memory import (
    BiTemporalCausalGraph,
    CausalNode,
    _graveyard_record_to_node,
)
from fractalpus.rsi.scar_compiler import (
    CompiledScarRule,
    _should_prune_item,
    compile_scars_from_findings,
    run_scar_pipeline_3gear,
)


def _valid_rule_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "rule_id": "scar-rule-0123456789abcdef",
        "language": "python",
        "kind": "ast_predicate",
        "pattern_or_ast_predicate": "ast:bare_except",
        "severity": "P1",
        "counterexample": "try:\n    x = 1\nexcept:\n    pass",
        "source_pr": "#6255",
        "reason": "Avoid bare except clauses.",
        "expires_after_waves": 5,
        "wave_id": "rev100",
        "affected_globs": ["src/**/*.py"],
        "title": "Bare except",
        "created_wave_index": 100,
        "created_at_utc": "2026-12-31T00:00:00Z",
    }
    base.update(overrides)
    return base


def _valid_node_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "node_id": "scar-test-1",
        "kind": "scar",
        "claim": "Avoid bare except.",
        "file_scope": ["src/**/*.py"],
        "valid_from_utc": "2026-12-01T00:00:00Z",
        "valid_until_utc": "2026-12-31T00:00:00Z",
        "recorded_utc": "2026-12-01T00:00:00Z",
        "supersedes_id": None,
        "proven_on_commit": "abc1234",
        "ttl_days": 14,
        "recurrence_count": 2,
        "causal_parent_ids": [],
        "receipt_sha256": "0" * 64,
        "metadata": {"source": "unit"},
    }
    base.update(overrides)
    return base


class TestCompiledScarRuleHardening:
    def test_valid_roundtrip(self) -> None:
        rule = CompiledScarRule.from_dict(_valid_rule_dict())
        assert rule.rule_id == "scar-rule-0123456789abcdef"
        assert rule.expires_after_waves == 5
        assert rule.created_wave_index == 100

    @pytest.mark.parametrize("bad_input", [None, [], "str", 123, True])
    def test_rejects_non_mapping(self, bad_input: object) -> None:
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(bad_input)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "field",
        ["rule_id", "language", "kind", "pattern_or_ast_predicate", "severity"],
    )
    def test_rejects_missing_or_empty_required_field(self, field: str) -> None:
        data = _valid_rule_dict()
        data.pop(field)
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(data)

        empty_data = _valid_rule_dict(**{field: "   "})
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(empty_data)

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, -1, math.nan, math.inf, -math.inf, 1.5, "abc"],
    )
    def test_rejects_invalid_numeric_fields(self, bad_val: object) -> None:
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(expires_after_waves=bad_val))
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(created_wave_index=bad_val))

    @pytest.mark.parametrize("bad_globs", ["src/*.py", {"a": 1}, 42])
    def test_rejects_invalid_affected_globs(self, bad_globs: object) -> None:
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(affected_globs=bad_globs))

    def test_rejects_invalid_created_at_utc(self) -> None:
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(created_at_utc="not-a-timestamp"))


class TestScarPipelineAndCompilerHardening:
    @pytest.mark.parametrize(
        "bad_threshold",
        [True, False, -0.1, 1.1, math.nan, math.inf, -math.inf, "0.5"],
    )
    def test_rejects_invalid_jev_threshold(self, bad_threshold: object) -> None:
        with pytest.raises(ValueError):
            run_scar_pipeline_3gear([], offline=True, jev_threshold=bad_threshold)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_cand", [None, "oops", 42, []])
    def test_rejects_non_mapping_candidate(self, bad_cand: object) -> None:
        with pytest.raises(ValueError):
            run_scar_pipeline_3gear([bad_cand], offline=True)  # type: ignore[list-item]

    @pytest.mark.parametrize(
        "bad_val",
        [0, -3, True, math.nan, math.inf],
    )
    def test_compile_rejects_invalid_expiry_params(
        self, tmp_path: Path, bad_val: object
    ) -> None:
        with pytest.raises(ValueError):
            compile_scars_from_findings(
                [],
                repo_root=tmp_path,
                offline=True,
                expires_after_waves=bad_val,  # type: ignore[arg-type]
                emit_ledger=False,
            )
        with pytest.raises(ValueError):
            compile_scars_from_findings(
                [],
                repo_root=tmp_path,
                offline=True,
                tablet_expiry_days=bad_val,  # type: ignore[arg-type]
                emit_ledger=False,
            )

    def test_should_prune_malformed_items(self) -> None:
        from datetime import datetime, timezone

        now_dt = datetime(2026, 12, 31, tzinfo=timezone.utc)
        assert _should_prune_item(
            "not-a-dict",  # type: ignore[arg-type]
            id_key="rule_id",
            require_reason=True,
            current_wave_index=10,
            now_dt=now_dt,
            superseded_rules={},
        )
        assert _should_prune_item(
            {"rule_id": "r1", "reason": "ok", "expires_after_waves": math.nan},
            id_key="rule_id",
            require_reason=True,
            current_wave_index=10,
            now_dt=now_dt,
            superseded_rules={},
        )
        assert _should_prune_item(
            {
                "rule_id": "r2",
                "reason": "ok",
                "expires_after_waves": 5,
                "created_wave_index": -2,
            },
            id_key="rule_id",
            require_reason=True,
            current_wave_index=10,
            now_dt=now_dt,
            superseded_rules={},
        )


class TestCausalMemoryHardening:
    def test_valid_node_roundtrip(self) -> None:
        node = CausalNode.from_dict(_valid_node_dict())
        assert node.node_id == "scar-test-1"
        assert node.ttl_days == 14
        assert node.recurrence_count == 2

    @pytest.mark.parametrize("bad_input", [None, [], "str", 123])
    def test_from_dict_rejects_non_mapping(self, bad_input: object) -> None:
        with pytest.raises(ValueError):
            CausalNode.from_dict(bad_input)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field", ["node_id", "kind", "valid_from_utc"])
    def test_from_dict_rejects_missing_or_none_required_fields(
        self, field: str
    ) -> None:
        data = _valid_node_dict()
        data.pop(field)
        with pytest.raises(ValueError):
            CausalNode.from_dict(data)

        none_data = _valid_node_dict(**{field: None})
        with pytest.raises(ValueError):
            CausalNode.from_dict(none_data)

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, -1, math.nan, math.inf, -math.inf, 2.5, "bad"],
    )
    def test_rejects_invalid_ttl_and_recurrence(self, bad_val: object) -> None:
        with pytest.raises(ValueError):
            CausalNode.from_dict(_valid_node_dict(ttl_days=bad_val))
        with pytest.raises(ValueError):
            CausalNode.from_dict(_valid_node_dict(recurrence_count=bad_val))

    def test_rejects_inverted_validity_window(self) -> None:
        with pytest.raises(ValueError):
            CausalNode.from_dict(
                _valid_node_dict(
                    valid_from_utc="2026-12-31T00:00:00Z",
                    valid_until_utc="2026-12-01T00:00:00Z",
                )
            )

    def test_rejects_non_mapping_metadata(self) -> None:
        with pytest.raises(ValueError):
            CausalNode.from_dict(_valid_node_dict(metadata=["not", "a", "dict"]))

    def test_record_node_rejects_non_causal_node(self, tmp_path: Path) -> None:
        graph = BiTemporalCausalGraph(tmp_path)
        with pytest.raises(TypeError):
            graph.record_node({"node_id": "bad"})  # type: ignore[arg-type]

    def test_graveyard_record_to_node_rejects_malformed(self) -> None:
        assert _graveyard_record_to_node(None) is None  # type: ignore[arg-type]
        assert _graveyard_record_to_node("not-a-dict") is None  # type: ignore[arg-type]
        assert (
            _graveyard_record_to_node(
                {"id": "s1", "title": "bad ttl", "ttl_days": math.nan}
            )
            is None
        )
        assert (
            _graveyard_record_to_node(
                {"id": "s2", "title": "neg hits", "hit_count": -5}
            )
            is None
        )
