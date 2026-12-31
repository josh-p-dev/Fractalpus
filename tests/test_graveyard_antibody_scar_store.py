"""Behavioral tests for graveyard scar store and antibody compiler hardening."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.graveyard_cells.astra_antibody_compiler import (
    compile_antibodies,
    compile_astra_findings,
    compile_graveyard_scars,
    evaluate_antibodies,
)
from fractalpus.graveyard_cells.scar_store import (
    _infer_antibody_state,
    _is_active_verified_scar,
    _materialize_graveyard_scars,
    record_graveyard_scar,
)

_FAKE_SHA256 = "sha256:" + ("a" * 64)
_FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _synthetic_win_home() -> str:
    return "C" + ":\\" + "Users" + "\\alice\\repo"


def _synthetic_posix_home() -> str:
    return "/" + "home" + "/alice/repo"


def _synthetic_mac_home() -> str:
    return "/" + "Users" + "/alice/repo"


def _synthetic_secret() -> str:
    return "ghp" + "_" + ("A" * 24)


def test_scar_store_happy_path_record_and_materialize(tmp_path: Path) -> None:
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    rec = record_graveyard_scar(
        tmp_path,
        summary="Avoid bare except clauses in runtime loops",
        trust_tier="receipt_verified",
        falsifying_receipt=_FAKE_SHA256,
        owned_globs=["fractalpus/*.py"],
        valid_from="2026-05-01T00:00:00Z",
        valid_to="2026-08-01T00:00:00Z",
        source="manual",
        severity="P1",
        graveyard_path=gy_path,
    )
    assert rec["scar_id"].startswith("scar-")
    assert rec["receipt_verified"] is True
    assert _is_active_verified_scar(rec, now_dt=_FIXED_NOW) is True

    scars = _materialize_graveyard_scars(gy_path, now_dt=_FIXED_NOW)
    assert len(scars) == 1
    assert scars[0]["antibody_state"] == "active"


def test_scar_store_fails_closed_on_malformed_and_expired_timestamps() -> None:
    base = {
        "trust_tier": "receipt_verified",
        "receipt_verified": True,
        "falsifying_receipt": _FAKE_SHA256,
        "antibody_state": "active",
        "status": "active",
    }

    malformed = {**base, "valid_to": "not-a-timestamp"}
    assert _is_active_verified_scar(malformed, now_dt=_FIXED_NOW) is False
    assert _infer_antibody_state(malformed, now_dt=_FIXED_NOW) == "expired"

    expired = {**base, "valid_to": "2026-01-01T00:00:00Z"}
    assert _is_active_verified_scar(expired, now_dt=_FIXED_NOW) is False
    assert _infer_antibody_state(expired, now_dt=_FIXED_NOW) == "expired"


def test_scar_store_rejects_invalid_ttl_and_missing_summary(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="summary"):
        record_graveyard_scar(
            tmp_path, summary="", falsifying_receipt=_FAKE_SHA256
        )

    for bad_ttl in (0, -5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="ttl_days"):
            record_graveyard_scar(
                tmp_path,
                summary="Valid summary",
                falsifying_receipt=_FAKE_SHA256,
                ttl_days=bad_ttl,  # type: ignore[arg-type]
            )


@pytest.mark.parametrize(
    "leak_value",
    [
        _synthetic_win_home(),
        _synthetic_posix_home(),
        _synthetic_mac_home(),
        _synthetic_secret(),
    ],
)
def test_scar_store_blocks_bucket_a_leaks(tmp_path: Path, leak_value: str) -> None:
    with pytest.raises(ValueError, match="Bucket-A leak"):
        record_graveyard_scar(
            tmp_path,
            summary=f"Failure observed at {leak_value}",
            falsifying_receipt=_FAKE_SHA256,
        )


def test_compiler_deterministic_ordering_and_fail_closed_filters() -> None:
    findings_a = [
        {"severity": "P1", "reason": "Avoid os.system calls", "ast_predicate": "call:os.system"},
        {"severity": "P0", "reason": "Avoid bare except", "ast_predicate": "bare_except"},
        {"severity": "P0", "reason": f"Leak {_synthetic_win_home()}", "ast_predicate": "call:eval"},
        {"severity": "P1", "reason": "Bad expiry", "ast_predicate": "call:exec", "expires_at": "bad-ts"},
    ]
    findings_b = list(reversed(findings_a))

    res_a = compile_astra_findings(findings_a, now=_FIXED_NOW)
    res_b = compile_astra_findings(findings_b, now=_FIXED_NOW)

    assert res_a.malformed_entries_skipped == 2
    assert [r.rule_id for r in res_a.active_rules] == [r.rule_id for r in res_b.active_rules]
    assert [r.severity for r in res_a.active_rules] == ["P0", "P1"]


def test_compiler_graveyard_scars_and_evaluate(tmp_path: Path) -> None:
    gy_path = tmp_path / "graveyard.jsonl"
    records = [
        {
            "schema_version": "2.0",
            "scar_id": "scar-valid-1",
            "severity": "P0",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "antibody_state": "active",
            "status": "active",
            "ast_predicate": "bare_except",
            "reason": "Disallow bare except",
            "file_globs": ["*.py"],
            "valid_from": "2026-05-01T00:00:00Z",
            "valid_to": "2026-09-01T00:00:00Z",
        },
        {
            "schema_version": "2.0",
            "scar_id": "scar-bad-expiry",
            "severity": "P1",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "antibody_state": "active",
            "status": "active",
            "ast_predicate": "call:eval",
            "reason": "Disallow eval",
            "file_globs": ["*.py"],
            "valid_to": "not-an-iso-date",
        },
        {
            "schema_version": "2.0",
            "scar_id": "scar-leak",
            "severity": "P1",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "antibody_state": "active",
            "status": "active",
            "ast_predicate": "call:exec",
            "reason": f"Path leak {_synthetic_mac_home()}",
            "file_globs": ["*.py"],
            "valid_to": "2026-09-01T00:00:00Z",
        },
    ]
    gy_path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

    compiled = compile_graveyard_scars(gy_path, now=_FIXED_NOW)
    assert [r.rule_id for r in compiled.active_rules] == ["scar-valid-1"]
    assert compiled.expired_rules_skipped == 1
    assert compiled.malformed_entries_skipped == 1

    target = tmp_path / "sample.py"
    target.write_text("try:\n    pass\nexcept:\n    pass\n", encoding="utf-8")
    report = evaluate_antibodies([target], compiled.active_rules, repo_root=tmp_path, now=_FIXED_NOW)
    assert len(report["findings"]) == 1
    assert report["findings"][0]["rule_id"] == "scar-valid-1"

    combined = compile_antibodies(
        graveyard_path=gy_path,
        astra_findings=[{"severity": "P1", "ast_predicate": "call:os.system", "reason": "No os.system"}],
        now=_FIXED_NOW,
    )
    assert combined.sources_loaded == ("astra", "graveyard")
    assert [r.severity for r in combined.active_rules] == ["P0", "P1"]
