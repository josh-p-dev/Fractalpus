"""Behavioral tests for normalized root-cause deduplication and fail-closed expiry bounds."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.immune.friction_harvester import harvest_verified_friction
from fractalpus.immune.negative_ledger_antibodies import (
    NegativeLedgerAntibody,
    compile_antibodies,
    crystallize_attack_antibody,
    mine_negative_ledger,
    normalize_root_cause_fingerprint,
    normalize_root_cause_text,
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True))
            fh.write("\n")


def _make_antibody(**overrides: Any) -> NegativeLedgerAntibody:
    defaults: dict[str, Any] = {
        "antibody_id": "ab-0000000000000001",
        "signature_key": "0123456789abcdef01234567",
        "file_patterns": ("fractalpus/immune/sample.py",),
        "command_patterns": ("pytest",),
        "error_patterns": ("valueerror: bad input",),
        "anti_pattern_tags": ("regression",),
        "subsystem": "immune",
        "counterfactual_warning": "Avoid repeating bad input.",
        "safe_alternative": "Validate input before processing.",
        "severity": "block",
        "source_receipt_ids": ("r-1",),
        "auto_revert_count": 1,
        "created_at": "2026-12-01T00:00:00Z",
        "expires_at": "",
    }
    defaults.update(overrides)
    return NegativeLedgerAntibody(**defaults)


def test_normalize_root_cause_fingerprint_dedups_volatile_tokens() -> None:
    win_sep = "\\"
    err_a = (
        f"2026-12-30T10:11:12Z shift 26 TypeError at "
        f"pkg{win_sep}core{win_sep}runner.py:123 obj=0xdeadbeef"
    )
    err_b = (
        "2026-12-31T23:59:59.456+00:00 S14 TypeError at "
        "pkg/core/runner.py:987 obj=0x1234abcd"
    )
    assert normalize_root_cause_text(err_a) == normalize_root_cause_text(err_b)
    assert normalize_root_cause_fingerprint(err_a) == normalize_root_cause_fingerprint(err_b)

    err_line_a = "RuntimeError in pkg/core/runner.py line 10, col 4 during dispatch"
    err_line_b = "RuntimeError in pkg/core/runner.py line 422, col 19 during dispatch"
    assert normalize_root_cause_fingerprint(err_line_a) == normalize_root_cause_fingerprint(
        err_line_b
    )

    err_distinct = "2026-12-31T23:59:59Z S14 KeyError at pkg/core/runner.py:987 obj=0x1234abcd"
    assert normalize_root_cause_fingerprint(err_a) != normalize_root_cause_fingerprint(err_distinct)


def test_compile_antibodies_dedups_across_shifts_and_separators() -> None:
    win_sep = "\\"
    trajectories = [
        {
            "status": "failed",
            "files": [f"pkg{win_sep}core{win_sep}worker.py"],
            "error": "2026-12-01T01:02:03Z shift 12 ValueError at pkg\\core\\worker.py:11 0xabc1",
            "subsystem": "core",
            "receipt_id": "rec-1",
            "created_at": "2026-12-01T01:02:03Z",
        },
        {
            "status": "failed",
            "files": ["pkg/core/worker.py"],
            "error": "2026-12-02T04:05:06Z s99 ValueError at pkg/core/worker.py:88 0xdef2",
            "subsystem": "core",
            "receipt_id": "rec-2",
            "created_at": "2026-12-02T04:05:06Z",
        },
        {
            "status": "failed",
            "files": ["pkg/core/worker.py"],
            "error": "2026-12-02T04:05:06Z s99 MemoryError at pkg/core/worker.py:88 0xdef2",
            "subsystem": "core",
            "receipt_id": "rec-3",
            "created_at": "2026-12-02T04:05:06Z",
        },
    ]
    entries, skipped = mine_negative_ledger(trajectories=trajectories)
    assert skipped == 0
    assert len(entries) == 3

    compiled = compile_antibodies(entries)
    assert len(compiled) == 2
    receipt_counts = sorted(len(ab.source_receipt_ids) for ab in compiled)
    assert receipt_counts == [1, 2]


def test_antibody_is_expired_fail_closed_bounds() -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)

    # Expired timestamp -> True
    assert _make_antibody(expires_at="2026-12-31T11:59:59Z").is_expired(now=now) is True
    # Future valid timestamp -> False
    assert _make_antibody(expires_at="2027-01-01T00:00:00Z").is_expired(now=now) is False
    # Malformed expires_at -> True (fail-closed)
    assert _make_antibody(expires_at="not-a-timestamp").is_expired(now=now) is True
    # Empty expires_at + valid created_at -> False (preserves compiled antibodies)
    assert _make_antibody(expires_at="", created_at="2026-12-01T00:00:00Z").is_expired(now=now) is False
    # Empty expires_at + missing created_at -> True (fail-closed)
    assert _make_antibody(expires_at="", created_at="").is_expired(now=now) is True
    # Empty expires_at + malformed created_at -> True (fail-closed)
    assert _make_antibody(expires_at="", created_at="garbage-date").is_expired(now=now) is True


@pytest.mark.parametrize(
    "bad_ttl",
    [float("nan"), float("inf"), float("-inf"), -1, -60.5, True, "invalid", None],
)
def test_crystallize_attack_antibody_bad_ttl_fails_closed(bad_ttl: Any) -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    ab = crystallize_attack_antibody(
        "untrusted payload",
        attack_category="prompt_injection",
        reason="bad ttl test",
        ttl_seconds=bad_ttl,
        now=now,
    )
    assert ab.expires_at == ab.created_at
    assert ab.is_expired(now=now) is True
    assert ab.is_expired(now=now + timedelta(seconds=1)) is True


def test_mine_negative_ledger_skips_malformed_expiry_fields() -> None:
    trajectories = [
        {
            "status": "failed",
            "error": "bad valid_to record",
            "valid_to": "not-an-iso-date",
        },
        {
            "status": "failed",
            "error": "bad expires_utc record",
            "expires_utc": "2026-99-99T99:99:99Z",
        },
        {
            "status": "failed",
            "error": "active valid record",
            "valid_to": "2099-01-01T00:00:00Z",
        },
    ]
    entries, skipped = mine_negative_ledger(trajectories=trajectories)
    assert skipped == 0
    assert len(entries) == 1
    assert entries[0].error_patterns == ("active valid record",)


def test_harvest_verified_friction_dedups_by_normalized_root_cause(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    win_sep = "\\"
    candidates_path = ops_dir / "friction_candidates.jsonl"
    _write_jsonl(
        candidates_path,
        [
            {
                "candidate_id": "fric-shift-10",
                "title": "Runner crash in shift 10",
                "symptom": (
                    f"2026-12-30T01:00:00Z shift 10 TimeoutError at "
                    f"src{win_sep}app{win_sep}runner.py:42 addr=0xaa11"
                ),
                "file_scope": [f"src{win_sep}app{win_sep}runner.py"],
                "recurrence_count": 2,
                "tags": ["timeout", "shift10"],
                "receipt_sha256": "sha-10",
            },
            {
                "candidate_id": "fric-shift-14",
                "title": "Runner crash in shift 14",
                "symptom": (
                    "2026-12-31T02:00:00Z s14 TimeoutError at "
                    "src/app/runner.py:99 addr=0xbb22"
                ),
                "file_scope": ["src/app/runner.py"],
                "recurrence_count": 3,
                "tags": ["timeout", "shift14"],
                "receipt_sha256": "sha-14",
            },
            {
                "candidate_id": "fric-distinct",
                "title": "Parser failure",
                "symptom": "2026-12-31T02:00:00Z s14 SyntaxError at src/app/parser.py:12",
                "file_scope": ["src/app/parser.py"],
                "recurrence_count": 1,
                "tags": ["syntax"],
                "receipt_sha256": "sha-parse",
            },
        ],
    )

    result = harvest_verified_friction(tmp_path, ops_dir=ops_dir)
    assert len(result.active_frictions) == 2

    by_id = {f.friction_id: f for f in result.active_frictions}
    assert "fric-shift-10" in by_id
    assert "fric-distinct" in by_id

    merged = by_id["fric-shift-10"]
    assert merged.recurrence_count == 5
    assert "shift10" in merged.tags
    assert "shift14" in merged.tags
    assert by_id["fric-distinct"].recurrence_count == 1
