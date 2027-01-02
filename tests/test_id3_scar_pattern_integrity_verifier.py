"""Deterministic tests for RSI scar-pattern deduplication, TTL decay, and integrity."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fractalpus.rsi.scar_pattern_cell import _globs, _normalize_single_glob
from fractalpus.rsi.scar_pattern_integrity_verifier import (
    SCHEMA_VERSION,
    canonical_scar_pattern_key,
    check_reason_expiry,
    detect_duplicate_scar_patterns,
    detect_pattern_issues,
    detect_ttl_violations,
    parse_utc_timestamp,
    validate_scar_pattern,
    verify_scar_pattern_integrity,
)

NOW = datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
FUTURE_ISO = "2027-02-15T12:00:00Z"


def _valid_record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "scar_id": "scar-001",
        "kind": "ast_predicate",
        "language": "python",
        "severity": "P0",
        "pattern_or_ast_predicate": "ast:call:os.system",
        "affected_globs": ["src/app/**/*.py"],
        "reason": "Block unguarded shell command invocation",
        "expiry": FUTURE_ISO,
    }
    base.update(overrides)
    return base


def test_canonical_dedup_normalizes_whitespace_case_slashes_and_glob_order() -> None:
    rec_a = _valid_record(
        scar_id="scar-a",
        kind="AST_PREDICATE",
        language="Python",
        pattern_or_ast_predicate="  ast:call:os.system  ",
        affected_globs=["src\\b\\*.py", "./src/a/*.py"],
    )
    rec_b = _valid_record(
        scar_id="scar-b",
        kind="ast_predicate",
        language="python",
        pattern_or_ast_predicate="ast:call:OS.SYSTEM",
        affected_globs=["src/a/*.py", "src/b/*.py"],
    )
    assert canonical_scar_pattern_key(rec_a) == canonical_scar_pattern_key(rec_b)

    dups = detect_duplicate_scar_patterns([rec_a, rec_b])
    assert len(dups) == 1
    assert dups[0]["index"] == 1
    assert dups[0]["first_index"] == 0
    assert dups[0]["scar_id"] == "scar-b"
    assert dups[0]["reason"] == "duplicate_canonical_pattern"


def test_distinct_patterns_are_not_flagged_as_duplicates() -> None:
    rec_a = _valid_record(scar_id="scar-a", pattern_or_ast_predicate="ast:call:os.system")
    rec_b = _valid_record(scar_id="scar-b", pattern_or_ast_predicate="ast:call:eval")
    assert canonical_scar_pattern_key(rec_a) != canonical_scar_pattern_key(rec_b)
    assert detect_duplicate_scar_patterns([rec_a, rec_b]) == []


def test_parse_utc_timestamp_accepts_aware_and_rejects_naive_or_invalid() -> None:
    assert parse_utc_timestamp("2027-02-01T00:00:00Z") == datetime(
        2027, 2, 1, 0, 0, 0, tzinfo=timezone.utc
    )
    assert parse_utc_timestamp("2027-02-01T02:00:00+02:00") == datetime(
        2027, 2, 1, 0, 0, 0, tzinfo=timezone.utc
    )
    aware_dt = datetime(2027, 2, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert parse_utc_timestamp(aware_dt) == datetime(
        2027, 2, 1, 5, 0, 0, tzinfo=timezone.utc
    )

    assert parse_utc_timestamp(None) is None
    assert parse_utc_timestamp("") is None
    assert parse_utc_timestamp("not-a-timestamp") is None
    assert parse_utc_timestamp("2027-02-01T00:00:00") is None
    assert parse_utc_timestamp(datetime(2027, 2, 1, 0, 0, 0)) is None


def test_check_reason_expiry_covers_active_missing_blank_invalid_and_expired() -> None:
    active = check_reason_expiry(_valid_record(), now=NOW)
    assert active["ok"] is True
    assert active["status"] == "ok"

    missing_reason = check_reason_expiry(_valid_record(reason=None), now=NOW)
    assert missing_reason["ok"] is False
    assert "missing_or_blank_reason" in missing_reason["issues"]

    blank_reason = check_reason_expiry(_valid_record(reason="   "), now=NOW)
    assert blank_reason["ok"] is False
    assert "missing_or_blank_reason" in blank_reason["issues"]

    missing_expiry = check_reason_expiry(_valid_record(expiry=None), now=NOW)
    assert missing_expiry["ok"] is False
    assert "missing_expiry" in missing_expiry["issues"]

    invalid_expiry = check_reason_expiry(_valid_record(expiry="bad-date"), now=NOW)
    assert invalid_expiry["ok"] is False
    assert "invalid_or_naive_expiry" in invalid_expiry["issues"]

    naive_expiry = check_reason_expiry(
        _valid_record(expiry="2027-02-15T12:00:00"), now=NOW
    )
    assert naive_expiry["ok"] is False
    assert "invalid_or_naive_expiry" in naive_expiry["issues"]

    boundary = check_reason_expiry(
        _valid_record(expiry=NOW.strftime("%Y-%m-%dT%H:%M:%SZ")), now=NOW
    )
    assert boundary["ok"] is False
    assert boundary["expired"] is True
    assert "expired_scar" in boundary["issues"]

    past = check_reason_expiry(_valid_record(expiry="2027-01-01T00:00:00Z"), now=NOW)
    assert past["ok"] is False
    assert past["expired"] is True
    assert "expired_scar" in past["issues"]

    fallback_key = check_reason_expiry(
        _valid_record(expiry=None, expires_at=FUTURE_ISO), now=NOW
    )
    assert fallback_key["ok"] is True
    assert fallback_key["expiry_key"] == "expires_at"


def test_validate_scar_pattern_syntax_and_predicate_integrity() -> None:
    assert validate_scar_pattern(_valid_record())["ok"] is True

    bad_ast = validate_scar_pattern(
        _valid_record(pattern_or_ast_predicate="ast:unknown:foo")
    )
    assert bad_ast["ok"] is False
    assert bad_ast["error"] == "invalid Python AST predicate"

    self_import = validate_scar_pattern(
        _valid_record(
            pattern_or_ast_predicate="ast:import:fractalpus",
            affected_globs=["fractalpus/hooks/*.py"],
        )
    )
    assert self_import["ok"] is False
    assert self_import["error"] == "self-package ast:import inversion"

    valid_regex = validate_scar_pattern(
        _valid_record(
            kind="regex",
            language="shell",
            pattern_or_ast_predicate=r"FORBIDDEN_TOKEN",
        )
    )
    assert valid_regex["ok"] is True

    broad_regex = validate_scar_pattern(
        _valid_record(kind="regex", language="python", pattern_or_ast_predicate="abc")
    )
    assert broad_regex["ok"] is False
    assert broad_regex["error"] == "overly broad regex"

    bad_regex = validate_scar_pattern(
        _valid_record(kind="regex", language="python", pattern_or_ast_predicate="(unclosed")
    )
    assert bad_regex["ok"] is False
    assert bad_regex["error"].startswith("invalid regex:")

    empty_pat = validate_scar_pattern(_valid_record(pattern_or_ast_predicate="   "))
    assert empty_pat["ok"] is False
    assert empty_pat["error"] == "empty pattern"

    bad_lang = validate_scar_pattern(_valid_record(language="cobol"))
    assert bad_lang["ok"] is False
    assert bad_lang["error"] == "invalid language or severity"

    bad_sev = validate_scar_pattern(_valid_record(severity="P9"))
    assert bad_sev["ok"] is False
    assert bad_sev["error"] == "invalid language or severity"


def test_verify_scar_pattern_integrity_pass_and_multi_failure_deterministic() -> None:
    clean = [
        _valid_record(scar_id="s1", pattern_or_ast_predicate="ast:call:os.system"),
        _valid_record(scar_id="s2", pattern_or_ast_predicate="ast:call:eval"),
    ]
    report_ok = verify_scar_pattern_integrity(clean, now=NOW)
    assert report_ok["schema_version"] == SCHEMA_VERSION
    assert report_ok["ok"] is True
    assert report_ok["total_records"] == 2
    assert report_ok["unique_records"] == 2
    assert report_ok["duplicate_count"] == 0
    assert report_ok["ttl_violation_count"] == 0
    assert report_ok["pattern_issue_count"] == 0
    assert report_ok["checked_utc"] == "2027-01-15T12:00:00Z"

    dirty = [
        _valid_record(scar_id="s1", pattern_or_ast_predicate="ast:call:os.system"),
        _valid_record(
            scar_id="s2",
            pattern_or_ast_predicate="ast:call:OS.SYSTEM",
            expiry="2027-01-01T00:00:00Z",
        ),
        _valid_record(
            scar_id="s3",
            kind="ast_predicate",
            pattern_or_ast_predicate="ast:bad",
            reason="",
        ),
    ]
    report_a = verify_scar_pattern_integrity(dirty, now=NOW)
    report_b = verify_scar_pattern_integrity(dirty, now=NOW)
    assert report_a == report_b
    assert report_a["ok"] is False
    assert report_a["duplicate_count"] == 1
    assert report_a["ttl_violation_count"] == 2
    assert report_a["pattern_issue_count"] == 1
    assert len(detect_ttl_violations(dirty, now=NOW)) == 2
    assert len(detect_pattern_issues(dirty)) == 1

    with pytest.raises(ValueError):
        verify_scar_pattern_integrity(clean, now="not-a-timestamp")


def test_scar_pattern_cell_helpers_remain_intact() -> None:
    norm = _normalize_single_glob("./src\\module\\file.py")
    assert norm == "src/module/file.py"
    assert _globs({"affected_globs": ["b/*.py", "./a\\*.py"]}) == ["a/*.py", "b/*.py"]
    ns = SimpleNamespace(
        kind="ast_predicate",
        language="python",
        severity="P1",
        pattern_or_ast_predicate="ast:call:eval",
        affected_globs=["src/*.py"],
    )
    assert validate_scar_pattern(ns)["ok"] is True


def test_post_wave_orchestrator_runs_scar_pattern_integrity_live(tmp_path) -> None:
    import json
    import subprocess

    from fractalpus.consolidation.sleep_engine_cells.post_wave_orchestrator import (
        run_post_wave_consolidation,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    ops_rsi = repo / ".ops" / "rsi"
    ops_rsi.mkdir(parents=True)
    rules_path = ops_rsi / "compiled_scar_rules.json"

    # Case 1: clean rule set
    rules_path.write_text(
        json.dumps({"rules": [_valid_record(scar_id="s1", expiry="2099-01-01T00:00:00Z")]}),
        encoding="utf-8",
    )
    clean_receipt = run_post_wave_consolidation(
        repo,
        wave_id="id3-clean",
        dry_run=True,
        enable_octopus_cycle=False,
    )
    clean_check = clean_receipt["scar_pattern_integrity"]
    assert clean_check["status"] == "ok"
    assert clean_check["ok"] is True
    assert clean_check["total_records"] == 1
    assert clean_check["unique_records"] == 1
    assert clean_check["duplicate_count"] == 0
    assert clean_check["ttl_violation_count"] == 0
    assert clean_check["pattern_issue_count"] == 0

    # Case 2: dirty rule set (duplicate + expired + invalid AST predicate) stays fail-open
    rules_path.write_text(
        json.dumps(
            {
                "rules": [
                    _valid_record(scar_id="s1", expiry="2099-01-01T00:00:00Z"),
                    _valid_record(
                        scar_id="s2",
                        pattern_or_ast_predicate="ast:call:OS.SYSTEM",
                        expiry="2020-01-01T00:00:00Z",
                    ),
                    _valid_record(
                        scar_id="s3",
                        pattern_or_ast_predicate="ast:invalid:nope",
                        reason="",
                        expiry="2099-01-01T00:00:00Z",
                    ),
                ]
            }
        ),
        encoding="utf-8",
    )
    dirty_receipt = run_post_wave_consolidation(
        repo,
        wave_id="id3-dirty",
        dry_run=True,
        enable_octopus_cycle=False,
    )
    dirty_check = dirty_receipt["scar_pattern_integrity"]
    assert dirty_check["status"] == "issues_found"
    assert dirty_check["ok"] is False
    assert dirty_check["total_records"] == 3
    assert dirty_check["duplicate_count"] == 1
    assert dirty_check["ttl_violation_count"] == 2
    assert dirty_check["pattern_issue_count"] == 1
