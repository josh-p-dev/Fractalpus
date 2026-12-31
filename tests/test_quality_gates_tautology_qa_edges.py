"""Fail-closed edge tests for anti_mock_tautology_gate and deliverable_qa_gate."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

from fractalpus.quality.anti_mock_tautology_gate import scan_file, scan_source
from fractalpus.quality.deliverable_qa_gate import (
    DeliverableQAReceiptV1,
    _has_real_dom_or_window_proof,
    _parse_jev_noul,
    validate_deliverable_qa_receipt,
    verify_deliverable_qa,
    verify_receipt_signature,
)


class TestAntiMockTautologyGateFailClosed:
    """Ensure malformed AST/source inputs fail closed with PARSE_ERROR findings."""

    def test_null_byte_source_fails_closed(self) -> None:
        findings = scan_source("def foo():\n\x00    return 1\n", "tests/test_sample.py")
        assert len(findings) == 1
        assert findings[0].rule_id == "PARSE_ERROR"
        assert findings[0].category == "PARSE_ERROR"
        assert findings[0].severity == "error"

    def test_syntax_error_source_fails_closed(self) -> None:
        findings = scan_source("def broken(:\n    pass\n", "tests/test_broken.py")
        assert len(findings) == 1
        assert findings[0].rule_id == "PARSE_ERROR"
        assert findings[0].severity == "error"

    def test_non_utf8_file_fails_closed(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "test_bad_encoding.py"
        bad_file.write_bytes(b"\xff\xfe\x00\x00invalid utf-8")
        findings = scan_file(bad_file, repo_root=tmp_path)
        assert len(findings) == 1
        assert findings[0].rule_id == "PARSE_ERROR"
        assert findings[0].category == "PARSE_ERROR"

    def test_missing_file_fails_closed(self, tmp_path: Path) -> None:
        missing = tmp_path / "test_does_not_exist.py"
        findings = scan_file(missing, repo_root=tmp_path)
        assert len(findings) == 1
        assert findings[0].rule_id == "PARSE_ERROR"

    def test_valid_source_still_passes(self) -> None:
        src = "def test_real():\n    assert 1 + 1 == 2\n"
        assert scan_source(src, "tests/test_valid.py") == []


class TestDeliverableQAGateFailClosed:
    """Ensure invalid/non-finite QA fields and malformed inputs fail closed."""

    def test_parse_jev_noul_rejects_non_finite_scores(self) -> None:
        for bad in (math.nan, math.inf, -math.inf):
            assert _parse_jev_noul(bad) == (None, None)
            assert _parse_jev_noul({"prob": bad}) == (None, None)
            assert _parse_jev_noul({"value": True, "prob": bad}) == (True, None)

    def test_parse_jev_noul_preserves_valid_scores(self) -> None:
        assert _parse_jev_noul(0.8) == (True, 0.8)
        assert _parse_jev_noul(0.2) == (False, 0.2)
        assert _parse_jev_noul({"noul": 0.9}) == (True, 0.9)

    def test_validate_receipt_rejects_non_finite_max_age(self) -> None:
        receipt = DeliverableQAReceiptV1(
            kind="humanizer_report",
            ok=True,
            artifact_path="report.md",
            content_path="report.md",
            content_sha256="a" * 64,
            grounding_provenance="deterministic_fallback",
            checks={"content_readback": {"ok": True, "content_sha256": "a" * 64}},
        )
        for bad_age in (math.nan, math.inf, -math.inf, -10.0, True):
            ok, errors = validate_deliverable_qa_receipt(receipt, max_age_seconds=bad_age)  # type: ignore[arg-type]
            assert not ok
            assert "INVALID_QA_RECEIPT_MAX_AGE" in errors

    def test_verify_signature_rejects_non_serializable_receipt(self) -> None:
        bad = {
            "schema_version": "DeliverableQAReceiptV1",
            "receipt_sha256": "0" * 64,
            "extra": object(),
        }
        assert verify_receipt_signature(bad) is False

    def test_dom_nodes_verified_rejects_bool_and_non_finite(self) -> None:
        assert _has_real_dom_or_window_proof({"dom_nodes_verified": True}) is False
        assert _has_real_dom_or_window_proof({"dom_nodes_verified": math.inf}) is False
        assert _has_real_dom_or_window_proof({"dom_nodes_verified": math.nan}) is False
        assert _has_real_dom_or_window_proof({"dom_nodes_verified": 0}) is False
        assert _has_real_dom_or_window_proof({"dom_nodes_verified": 5}) is True

    def test_behavioral_checks_malformed_fails_closed(self, tmp_path: Path) -> None:
        content = "This is a real deliverable report with sufficient words for verification."
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        receipt = verify_deliverable_qa(
            kind="humanizer_report",
            artifact_path=tmp_path / "report.md",
            content_text=content,
            attested_sha256=sha,
            reviewer="independent-reviewer",
            author="author-a",
            deterministic_only=True,
            behavioral_checks="not-a-mapping",  # type: ignore[arg-type]
        )
        assert not receipt.ok
        assert "BEHAVIORAL_CHECK_FAILED" in receipt.errors

    def test_behavioral_checks_non_mapping_entry_fails_closed(self, tmp_path: Path) -> None:
        content = "This is a real deliverable report with sufficient words for verification."
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        receipt = verify_deliverable_qa(
            kind="humanizer_report",
            artifact_path=tmp_path / "report.md",
            content_text=content,
            attested_sha256=sha,
            reviewer="independent-reviewer",
            author="author-a",
            deterministic_only=True,
            behavioral_checks={"check_a": "invalid"},  # type: ignore[dict-item]
        )
        assert not receipt.ok
        assert "BEHAVIORAL_CHECK_FAILED" in receipt.errors
        assert receipt.checks["behavioral_checks"]["results"]["check_a"]["ok"] is False

    def test_empty_deliverable_fails_closed(self, tmp_path: Path) -> None:
        receipt = verify_deliverable_qa(
            kind="humanizer_report",
            artifact_path=tmp_path / "empty.md",
            content_text="   ",
            attested_sha256=hashlib.sha256(b"   ").hexdigest(),
            reviewer="independent-reviewer",
            author="author-a",
            deterministic_only=True,
        )
        assert not receipt.ok
        assert "EMPTY_OR_INSUFFICIENT_CONTENT" in receipt.errors
