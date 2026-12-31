"""Behavioral fail-closed edge tests for intent_archaeology audit_pipeline & plan_compiler."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.intent_archaeology.audit_pipeline import (
    EvidenceReceiptV1,
    RecoveredRequirementV1,
    chunk_prompts_lossless,
    load_prompts_corpus,
    run_audit_pipeline,
)
from fractalpus.intent_archaeology.plan_compiler import compile_intent_action_plan


class TestEvidenceReceiptFailClosed:
    @pytest.mark.parametrize("bad_input", [None, "file.py:1", 42, ["file.py"]])
    def test_from_dict_rejects_non_mapping(self, bad_input: Any) -> None:
        with pytest.raises(ValueError, match="expects a mapping"):
            EvidenceReceiptV1.from_dict(bad_input)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"line_start": True},
            {"line_end": False},
            {"line_start": 0},
            {"line_start": -5},
            {"line_end": 0},
            {"line_start": "not-a-number"},
            {"line_start": 10, "line_end": 5},
        ],
    )
    def test_from_dict_rejects_invalid_line_bounds(self, kwargs: dict[str, Any]) -> None:
        payload = {"file_path": "fractalpus/intent_archaeology/audit_pipeline.py", **kwargs}
        with pytest.raises(ValueError):
            EvidenceReceiptV1.from_dict(payload)


class TestRecoveredRequirementFailClosed:
    @pytest.mark.parametrize("bad_input", [None, "req-1", 123, []])
    def test_from_dict_rejects_non_mapping(self, bad_input: Any) -> None:
        with pytest.raises(ValueError, match="expects a mapping"):
            RecoveredRequirementV1.from_dict(bad_input)

    def test_from_dict_rejects_invalid_verdict(self) -> None:
        with pytest.raises(ValueError, match="Invalid verdict"):
            RecoveredRequirementV1.from_dict({"verdict": "MAYBE_DONE"})

    @pytest.mark.parametrize(
        "field_name",
        [
            "receipts",
            "prompt_ids",
            "target_files",
            "rejected_paths",
            "hollowing_risks",
            "recommended_organs",
        ],
    )
    def test_from_dict_rejects_string_instead_of_sequence(self, field_name: str) -> None:
        with pytest.raises(ValueError, match="must be a sequence"):
            RecoveredRequirementV1.from_dict({"verdict": "DROPPED", field_name: "oops"})

    def test_from_dict_rejects_non_mapping_receipt_entry(self) -> None:
        with pytest.raises(ValueError, match="receipts\\[0\\]"):
            RecoveredRequirementV1.from_dict({"verdict": "DROPPED", "receipts": ["bad"]})

    @pytest.mark.parametrize("bad_repeat", [True, False, "abc"])
    def test_from_dict_rejects_invalid_repeat_count(self, bad_repeat: Any) -> None:
        with pytest.raises(ValueError, match="repeat_count"):
            RecoveredRequirementV1.from_dict({"verdict": "DROPPED", "repeat_count": bad_repeat})


class TestAuditPipelineEdges:
    def test_empty_corpus_loads_empty_and_chunks_losslessly(self, tmp_path: Path) -> None:
        prompts = load_prompts_corpus(tmp_path)
        assert prompts == []
        chunks, receipt = chunk_prompts_lossless(prompts)
        assert chunks == []
        assert receipt.total_records == 0
        assert receipt.records_read == 0
        assert receipt.coverage_pct == 100.0

    def test_run_audit_pipeline_rejects_non_object_audit_json(self, tmp_path: Path) -> None:
        bad_json = tmp_path / "bad_audit.json"
        bad_json.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        with pytest.raises(ValueError, match="must be an object"):
            run_audit_pipeline(tmp_path, audit_json_path=bad_json)

    def test_run_audit_pipeline_rejects_malformed_requirement_entry(self, tmp_path: Path) -> None:
        bad_json = tmp_path / "bad_req.json"
        bad_json.write_text(json.dumps({"requirements": ["not-a-mapping"]}), encoding="utf-8")
        with pytest.raises(ValueError, match="requirements\\[0\\]"):
            run_audit_pipeline(tmp_path, audit_json_path=bad_json)

    def test_run_audit_pipeline_rejects_string_rejected_paths(self, tmp_path: Path) -> None:
        bad_json = tmp_path / "bad_rejected.json"
        bad_json.write_text(
            json.dumps({"requirements": [], "rejected_paths": "single-string"}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="rejected_paths"):
            run_audit_pipeline(tmp_path, audit_json_path=bad_json)


class TestPlanCompilerFailClosed:
    @pytest.mark.parametrize("bad_total", [True, False, -1, "nan"])
    def test_rejects_invalid_coverage_total_records(self, tmp_path: Path, bad_total: Any) -> None:
        with pytest.raises(ValueError, match="total_records"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={
                    "ok": True,
                    "coverage": {"total_records": bad_total},
                    "requirements": [],
                },
                dry_run=True,
            )

    def test_rejects_non_mapping_requirement_element(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="requirements\\[0\\]"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={
                    "ok": True,
                    "coverage": {"total_records": 0},
                    "requirements": ["malformed"],
                },
                dry_run=True,
            )

    def test_rejects_string_rejected_paths(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="rejected_paths"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={
                    "ok": True,
                    "coverage": {"total_records": 0},
                    "requirements": [],
                    "rejected_paths": "not-a-list",
                },
                dry_run=True,
            )

    def test_empty_valid_audit_compiles_cleanly(self, tmp_path: Path) -> None:
        out = compile_intent_action_plan(
            tmp_path,
            audit_payload={
                "ok": True,
                "coverage": {"total_records": 0},
                "requirements": [],
                "rejected_paths": [],
            },
            dry_run=True,
        )
        assert out["ok"] is True
        assert out["lane_count"] == 0
        assert out["disjoint_verified"] is True
