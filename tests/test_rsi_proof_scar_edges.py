"""Focused edge-case and fail-closed validation tests for proof_receipt and scar_compiler."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.proof_receipt import (
    SCHEMA_VERSION,
    build_zero_bounce_proof_receipt,
    compute_proof_receipt_sha256,
    evaluate_proof_bundle,
    persist_proof_receipt,
    render_proof_receipt_markdown,
    validate_proof_receipt,
)
from fractalpus.rsi.scar_compiler import (
    CompiledScarRule,
    _read_guards,
    _read_rules,
    _read_tablets,
    compile_scars_from_findings,
    evaluate_compiled_scar_rules,
    prune_compiled_scars_and_guards,
    synthesize_candidate_rule,
)


def _valid_v1_receipt() -> dict:
    return evaluate_proof_bundle(
        {"run_id": "run-edge-1", "evaluated_at_utc": "2027-01-01T00:00:00+00:00"},
        required_window_seconds=0.0,
        min_distinct_scars=3,
    )


class TestProofReceiptEdges:
    @pytest.mark.parametrize("bad", [None, "str", 123, ["list"], object()])
    def test_render_proof_receipt_markdown_rejects_non_mapping(self, bad: object) -> None:
        with pytest.raises(TypeError, match="receipt must be a Mapping"):
            render_proof_receipt_markdown(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["bad", 42, ["s0_blood"], True])
    def test_build_zero_bounce_rejects_non_mapping_three_gear(self, bad: object) -> None:
        with pytest.raises(TypeError, match="three_gear_execution"):
            build_zero_bounce_proof_receipt(
                run_id="r1",
                scope="tests",
                exit_code=0,
                three_gear_execution=bad,  # type: ignore[arg-type]
            )

    def test_build_zero_bounce_valid_and_none_three_gear(self) -> None:
        r = build_zero_bounce_proof_receipt(
            run_id="r1",
            scope="tests",
            exit_code=0,
            three_gear_execution=None,
            evaluated_at_utc="2027-01-01T00:00:00+00:00",
        )
        assert validate_proof_receipt(r)["valid"] is True

    @pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf, True, False, -1.0, "10"])
    def test_validate_v1_rejects_bad_required_window_seconds(self, bad_num: object) -> None:
        r = _valid_v1_receipt()
        r["required_window_seconds"] = bad_num
        res = validate_proof_receipt(r)
        assert res["valid"] is False
        assert "invalid_required_window_seconds" in res["errors"]

    @pytest.mark.parametrize("bad_int", [True, False, -1, 1.5, math.nan, "3"])
    def test_validate_v1_rejects_bad_min_distinct_scars(self, bad_int: object) -> None:
        r = _valid_v1_receipt()
        r["min_distinct_scars"] = bad_int
        res = validate_proof_receipt(r)
        assert res["valid"] is False
        assert "invalid_min_distinct_scars" in res["errors"]

    def test_validate_v1_rejects_bad_conditions_and_lists_and_proven(self) -> None:
        r = _valid_v1_receipt()
        assert r["schema_version"] == SCHEMA_VERSION
        r["conditions"] = ["not-a-mapping"]
        r["missing_rungs"] = "not-a-list"
        r["failed_checks"] = {"not": "a-list"}
        r["proven"] = True  # verdict is INCOMPLETE
        res = validate_proof_receipt(r)
        assert res["valid"] is False
        for err in (
            "invalid_conditions",
            "invalid_missing_rungs",
            "invalid_failed_checks",
            "proven_verdict_mismatch",
        ):
            assert err in res["errors"]

    def test_validate_v1_rejects_non_bool_proven(self) -> None:
        r = _valid_v1_receipt()
        r["proven"] = 0
        res = validate_proof_receipt(r)
        assert res["valid"] is False
        assert "invalid_proven" in res["errors"]

    @pytest.mark.parametrize("bad_float", [math.nan, math.inf, -math.inf])
    def test_compute_sha256_and_persist_reject_non_finite(
        self, tmp_path: Path, bad_float: float
    ) -> None:
        r = _valid_v1_receipt()
        r["required_window_seconds"] = bad_float
        r.pop("receipt_sha256", None)
        with pytest.raises(ValueError):
            compute_proof_receipt_sha256(r)
        with pytest.raises(ValueError):
            persist_proof_receipt(tmp_path, r)

    def test_persist_and_roundtrip_valid_v1_receipt(self, tmp_path: Path) -> None:
        r = _valid_v1_receipt()
        assert validate_proof_receipt(r)["valid"] is True
        paths = persist_proof_receipt(tmp_path, r)
        loaded = json.loads(Path(paths["json_path"]).read_text(encoding="utf-8"))
        assert validate_proof_receipt(loaded)["valid"] is True
        md = Path(paths["md_path"]).read_text(encoding="utf-8")
        assert "RSI Proof Crucible Receipt" in md


class TestScarCompilerEdges:
    @pytest.mark.parametrize(
        "payload",
        [
            "{not valid json",
            "42",
            '"just a string"',
            json.dumps({"rules": "not-a-list", "guards": "not-a-list"}),
        ],
    )
    def test_readers_handle_corrupt_json_safely(self, tmp_path: Path, payload: str) -> None:
        p = tmp_path / "store.json"
        p.write_text(payload, encoding="utf-8")
        assert _read_rules(p) == []
        assert _read_guards(p) == []
        with pytest.raises(ValueError):
            _read_tablets(p)

    def test_readers_filter_non_mapping_entries(self, tmp_path: Path) -> None:
        p = tmp_path / "mixed.json"
        p.write_text(
            json.dumps({"rules": [1, "bad", None, {"rule_id": "ok"}]}),
            encoding="utf-8",
        )
        assert _read_rules(p) == [{"rule_id": "ok"}]

        g = tmp_path / "guards.json"
        g.write_text(
            json.dumps({"guards": [True, ["x"], {"guard_id": "g1"}]}),
            encoding="utf-8",
        )
        assert _read_guards(g) == [{"guard_id": "g1"}]

        t = tmp_path / "tablets.json"
        t.write_text(
            json.dumps({"tablets": [0, "str", {"tablet_id": "t1"}]}),
            encoding="utf-8",
        )
        assert _read_tablets(t) == [{"tablet_id": "t1"}]

    @pytest.mark.parametrize("bad_finding", [None, "str", 123, []])
    def test_synthesize_candidate_rule_skips_non_mapping(self, bad_finding: object) -> None:
        assert synthesize_candidate_rule(bad_finding, wave_id="rev1") is None  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_wave", [True, False, -1, 1.5, math.nan, math.inf])
    def test_synthesize_candidate_rule_rejects_bad_wave_index(self, bad_wave: object) -> None:
        finding = {
            "severity": "P0",
            "title": "Bad subprocess call",
            "reason": "shell=True is unsafe",
            "counterexample": "subprocess.run(cmd, shell=True)",
            "ast_predicate": "ast:call:subprocess.run:kwarg_true:shell",
            "affected_paths": ["scripts/foo.py"],
            "created_wave_index": bad_wave,
        }
        with pytest.raises(ValueError):
            synthesize_candidate_rule(finding, wave_id="rev1")

    def test_synthesize_candidate_rule_rejects_bad_timestamp(self) -> None:
        finding = {
            "severity": "P0",
            "title": "Bad subprocess call",
            "reason": "shell=True is unsafe",
            "counterexample": "subprocess.run(cmd, shell=True)",
            "ast_predicate": "ast:call:subprocess.run:kwarg_true:shell",
            "affected_paths": ["scripts/foo.py"],
            "created_at_utc": "not-a-timestamp",
        }
        with pytest.raises(ValueError, match="created_at_utc"):
            synthesize_candidate_rule(finding, wave_id="rev1")

    def test_from_dict_rejects_corrupt_inputs(self) -> None:
        with pytest.raises(ValueError, match="Mapping"):
            CompiledScarRule.from_dict("not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-empty string"):
            CompiledScarRule.from_dict(
                {
                    "rule_id": "   ",
                    "language": "python",
                    "kind": "ast_predicate",
                    "pattern_or_ast_predicate": "ast:bare_except",
                    "severity": "P0",
                }
            )
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(
                {
                    "rule_id": "r1",
                    "language": "python",
                    "kind": "ast_predicate",
                    "pattern_or_ast_predicate": "ast:bare_except",
                    "severity": "P0",
                    "expires_after_waves": True,
                }
            )

    def test_evaluate_skips_corrupt_rule_rows(self, tmp_path: Path) -> None:
        rules_path = tmp_path / "rules.json"
        rules_path.write_text(
            json.dumps(
                {
                    "rules": [
                        {"rule_id": "bad-row"},
                        "not-a-mapping",
                        {
                            "rule_id": "r-valid",
                            "language": "python",
                            "kind": "ast_predicate",
                            "pattern_or_ast_predicate": "ast:bare_except",
                            "severity": "P0",
                            "counterexample": "try:\n    pass\nexcept:\n    pass",
                            "source_pr": "#1",
                            "reason": "no bare except",
                            "expires_after_waves": 5,
                            "created_wave_index": 0,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        res = evaluate_compiled_scar_rules(
            ["a.py"],
            repo_root=tmp_path,
            rules_path=rules_path,
            diff_texts={"a.py": "try:\n    x = 1\nexcept:\n    x = 2\n"},
            emit_ledger=False,
        )
        assert res["passed"] is False
        assert res["rules_evaluated"] == 1
        assert len(res["violations"]) == 1

    def test_compile_scars_from_findings_skips_non_mapping(self, tmp_path: Path) -> None:
        res = compile_scars_from_findings(
            ["bad", 123, None],  # type: ignore[list-item]
            repo_root=tmp_path,
            wave_id="rev1",
            offline=True,
            use_3gear=True,
            emit_ledger=False,
        )
        assert res["promoted_count"] == 0
        assert res["graveyard_count"] == 0

    def test_prune_handles_corrupt_rules_and_tablets_files(self, tmp_path: Path) -> None:
        r_path = tmp_path / "rules.json"
        t_path = tmp_path / "tablets.json"
        r_path.write_text("{corrupt", encoding="utf-8")
        t_path.write_text("{corrupt", encoding="utf-8")
        res = prune_compiled_scars_and_guards(
            tmp_path,
            rules_path=r_path,
            tablets_path=t_path,
            dry_run=True,
        )
        assert res["before_counts"]["rules"] == 0
        assert res["before_counts"]["tablets"] == 0
