"""Behavioral edge-case tests for SmartScript v2 graduation and subplaybook facade."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts import graduation, subplaybook


class TestGraduationThresholds:
    """Fail-closed threshold and numeric metric validation."""

    @pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, True, False, -0.01, 1.01, "0.5"])
    def test_check_skill_shadowing_rejects_invalid_threshold(self, bad_threshold: object) -> None:
        with pytest.raises(ValueError, match="threshold must be a finite number"):
            graduation.check_skill_shadowing(
                "cand-skill",
                "Run lint checks",
                [],
                threshold=bad_threshold,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, True, False, -0.1, 1.5, "0.6"])
    def test_run_meaning_sensitivity_probes_rejects_invalid_threshold(self, bad_threshold: object) -> None:
        with pytest.raises(ValueError, match="threshold must be a finite number"):
            graduation.run_meaning_sensitivity_probes(
                "Compile Rust crates and verify binary output",
                threshold=bad_threshold,  # type: ignore[arg-type]
            )

    def test_check_skill_shadowing_detects_exact_id_and_allows_distinct(self) -> None:
        existing = [
            {
                "skill_id": "py-lint",
                "description": "Run ruff lint checks on python source files",
            }
        ]
        hit = graduation.check_skill_shadowing("py-lint", "Different text", existing)
        assert hit["collision"] is True
        assert hit["max_score"] == 1.0
        assert hit["flagged"][0]["skill_id"] == "py-lint"

        miss = graduation.check_skill_shadowing(
            "disk-gc",
            "Prune stale temporary cache directories from workspace",
            existing,
        )
        assert miss["collision"] is False
        assert miss["flagged"] == []

    def test_select_winner_incumbent_tiebreak_fails_closed(self) -> None:
        assert graduation.select_winner_incumbent_tiebreak(0.8, 0.8) == "incumbent"
        assert graduation.select_winner_incumbent_tiebreak(0.8, 0.81) == "candidate"
        assert graduation.select_winner_incumbent_tiebreak(0.8, math.nan) == "incumbent"
        assert graduation.select_winner_incumbent_tiebreak(math.inf, 10.0) == "incumbent"
        assert graduation.select_winner_incumbent_tiebreak(True, 1.0) == "incumbent"  # type: ignore[arg-type]
        assert graduation.select_winner_incumbent_tiebreak(0.0, False) == "incumbent"  # type: ignore[arg-type]


class TestPrepareGraduation:
    """Fail-closed graduation packaging and immutable safety rails."""

    def _write_active(self, store_dir: Path, payload: dict[str, object]) -> None:
        store_dir.mkdir(parents=True, exist_ok=True)
        (store_dir / "active.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_prepare_graduation_valid_eligible(self, tmp_path: Path) -> None:
        self._write_active(
            tmp_path,
            {
                "skills": {
                    "clean-skill": {
                        "skill_id": "clean-skill",
                        "description": "Format markdown tables cleanly",
                        "live_pass_count": 12,
                        "distinct_sessions": 4,
                        "pass_rate": 0.98,
                        "consecutive_failures": 0,
                        "tokens_saved_est": 500.0,
                        "provenance": "live_execution",
                        "compiler_abi": graduation.COMPILER_ABI_V2,
                        "fractalpus_version_compat": ">=1.0.0",
                    }
                }
            },
        )
        res = graduation.prepare_graduation("clean-skill", store_dir=tmp_path, dry_run=True)
        assert res["eligible"] is True
        assert res["blocking_reasons"] == []
        assert res["open_pr"] is False

    def test_prepare_graduation_rejects_nan_bool_and_synthetic_provenance(self, tmp_path: Path) -> None:
        self._write_active(
            tmp_path,
            {
                "skills": {
                    "bad-skill": {
                        "skill_id": "bad-skill",
                        "description": "Test invalid numeric fields",
                        "live_pass_count": True,
                        "distinct_sessions": -1,
                        "pass_rate": float("nan"),
                        "consecutive_failures": 0,
                        "tokens_saved_est": float("inf"),
                        "provenance": "synthetic_test",
                    }
                }
            },
        )
        res = graduation.prepare_graduation("bad-skill", store_dir=tmp_path)
        assert res["eligible"] is False
        reasons = " ".join(res["blocking_reasons"])
        assert "bool_rejected" in reasons
        assert "negative" in reasons
        assert "non_finite" in reasons
        assert "synthetic_provenance_rejected" in reasons

    def test_prepare_graduation_missing_skill_fails_closed(self, tmp_path: Path) -> None:
        self._write_active(tmp_path, {"skills": {}})
        res = graduation.prepare_graduation("missing", store_dir=tmp_path)
        assert res["eligible"] is False
        assert "skill_not_found:missing" in res["blocking_reasons"]


class TestContractFreezeAndProbes:
    """Pre-candidate contract freeze and meaning-sensitivity probes."""

    def test_validate_pre_candidate_contract_freeze_valid_and_invalid(self) -> None:
        ok = graduation.validate_pre_candidate_contract_freeze(
            {
                "frozen_at": "2026-01-01T00:00:00Z",
                "authored_at": "2026-01-01T01:00:00Z",
                "incumbent_wins_on_tie": True,
            }
        )
        assert ok["ok"] is True
        assert ok["errors"] == []

        bad = graduation.validate_pre_candidate_contract_freeze(
            {
                "frozen_at": "2026-01-01T02:00:00Z",
                "authored_at": "2026-01-01T01:00:00Z",
                "incumbent_wins_on_tie": False,
            }
        )
        assert bad["ok"] is False
        assert "frozen_at_not_before_authored_at" in bad["errors"]
        assert "incumbent_wins_on_tie_must_be_true" in bad["errors"]

    def test_run_meaning_sensitivity_probes_behavior(self) -> None:
        good = graduation.run_meaning_sensitivity_probes(
            "Enable strict schema validation for release artifacts"
        )
        assert good["ok"] is True
        assert good["passed_count"] == good["total_count"] == 3

        empty = graduation.run_meaning_sensitivity_probes("")
        assert empty["ok"] is False
        assert empty["passed_count"] == 0


class TestSubplaybookFacade:
    """API-compatibility and fail-closed checks for the subplaybook facade."""

    def test_subplaybook_exports_contract_and_helpers(self) -> None:
        for name in subplaybook.__all__:
            assert hasattr(subplaybook, name), f"Missing re-export: {name}"

    def test_detect_call_graph_cycles_and_depth(self) -> None:
        acyclic = {"a": ["b"], "b": ["c"], "c": []}
        assert subplaybook.detect_call_graph_cycles(acyclic) == []
        assert subplaybook.compute_acyclic_depth("a", acyclic) == 2

        cyclic = {"a": ["b"], "b": ["a"]}
        cycles = subplaybook.detect_call_graph_cycles(cyclic)
        assert cycles

    def test_bind_parameters_and_namespace_outputs(self) -> None:
        bound = subplaybook.bind_parameters({"x": 1, "z": "val"}, {"y": 3})
        assert bound == {"x": 1, "z": "val"}

        receipt = subplaybook.SubPlaybookReceipt(
            playbook_id="skill",
            version=1,
            sha256="0" * 64,
            status="ok",
            cache_hit=False,
            cache_key="abc123",
            call_chain=("skill",),
            depth=1,
            bound_inputs={},
            outputs={"result": "ok"},
            latency_ms=1.0,
            tokens_used=10,
            estimated_cost_usd=0.0,
        )
        namespaced = subplaybook.apply_output_namespace(receipt, "sub")
        assert namespaced == {"sub": {"result": "ok"}}
