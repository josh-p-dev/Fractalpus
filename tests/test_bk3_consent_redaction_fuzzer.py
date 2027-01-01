"""Behavioral tests for BK-3 adversarial consent & Bucket-A redaction fuzz suite."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.security.consent_redaction_fuzzer import (
    generate_adversarial_consent_cases,
    run_consent_redaction_fuzz_audit,
)
from fractalpus.security.smartscript_share_consent import (
    audit_consent_redaction_resilience,
    build_required_consent_phrase,
    verify_verbatim_smartscript_share_consent,
)


def test_generate_cases_is_deterministic() -> None:
    first = generate_adversarial_consent_cases(seed=4242)
    second = generate_adversarial_consent_cases(seed=4242)
    assert [c.case_id for c in first] == [c.case_id for c in second]
    assert [c.category for c in first] == [c.category for c in second]
    assert len(first) > 20


def test_full_fuzz_audit_passes_and_restores_env() -> None:
    sentinel_key = "FRACTALPUS_AUTO_APPROVE_SHARE"
    before = os.environ.get(sentinel_key)
    report = run_consent_redaction_fuzz_audit(seed=8184)
    after = os.environ.get(sentinel_key)

    assert before == after
    assert report.all_passed is True
    assert report.failed_cases == 0
    assert report.passed_cases == report.total_cases
    assert "unicode_homoglyph" in report.categories_covered
    assert "zero_width_injection" in report.categories_covered
    assert "whitespace_injection" in report.categories_covered
    assert "bucket_a_secret_leak" in report.categories_covered
    assert "bucket_a_path_leak" in report.categories_covered
    assert "control_valid" in report.categories_covered


def test_homoglyph_and_zero_width_mutations_fail_closed() -> None:
    src = "alpha-repo"
    dst = "org/beta-repo"
    sha = "c" * 64
    phrase = build_required_consent_phrase(src, dst)
    base = {
        "source_repo_name": src,
        "target_repo": dst,
        "pack_sha256": sha,
        "preview_shown": True,
        "bucket_a_redacted": True,
    }

    # Cyrillic 'І' replacing ASCII 'I'.
    ok_homo, reason_homo = verify_verbatim_smartscript_share_consent(
        {**base, "typed_phrase": "\u0406" + phrase[1:]},
        source_repo_name=src,
        target_repo=dst,
        pack_sha256=sha,
    )
    assert ok_homo is False
    assert reason_homo == "typed_phrase_mismatch"

    # Zero-width joiner inside phrase.
    ok_zwj, reason_zwj = verify_verbatim_smartscript_share_consent(
        {**base, "typed_phrase": phrase[:5] + "\u200d" + phrase[5:]},
        source_repo_name=src,
        target_repo=dst,
        pack_sha256=sha,
    )
    assert ok_zwj is False
    assert reason_zwj == "typed_phrase_mismatch"


def test_atomic_receipt_export(tmp_path: Path) -> None:
    receipt_file = tmp_path / "nested" / "bk3_fuzz_receipt.json"
    report = run_consent_redaction_fuzz_audit(seed=1001, output_path=receipt_file)

    assert receipt_file.is_file()
    loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert loaded["all_passed"] is True
    assert loaded["seed"] == 1001
    assert loaded["total_cases"] == report.total_cases
    assert loaded["receipt_path"] == str(receipt_file)


def test_smartscript_share_consent_runtime_wiring(tmp_path: Path) -> None:
    out = tmp_path / "wired_audit.json"
    report = audit_consent_redaction_resilience(seed=8184, output_path=out)
    assert report.all_passed is True
    assert out.is_file()
