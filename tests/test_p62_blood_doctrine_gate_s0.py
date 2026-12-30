"""P62-1 tests for Pure-Blood S0 doctrine_gate_s0 wiring and 100% Python fallback parity."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import doctrine_cmd
from fractalpus.doctrine.capture import (
    _validate_candidates,
    validate_capture_candidates_s0,
)
from fractalpus.doctrine.gate import (
    evaluate_doctrine_rules_s0,
    load_active_doctrine,
    resolve_doctrine_gate_s0_binary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FIXED_NOW = 1_750_000_000


def _sample_rules() -> list[dict[str, Any]]:
    return [
        {
            "doctrine_id": "DOC-001",
            "slug": "no-silent-swallow",
            "title": "No Silent Swallow",
            "status": "active",
            "severity": "high",
            "reason": "Silent exception swallowing hides production failures.",
            "polarity": "require",
            "scope_key": "error_handling",
        },
        {
            "doctrine_id": "DOC-002",
            "slug": "expired-rule",
            "title": "Expired Rule",
            "status": "active",
            "severity": "medium",
            "reason": "Temporary migration guard.",
            "expires_epoch_s": _FIXED_NOW - 60,
            "polarity": "forbid",
            "scope_key": "legacy_migration",
        },
        {
            "doctrine_id": "DOC-003",
            "slug": "missing-reason-and-expiry",
            "title": "Unjustified Rule",
            "status": "active",
            "severity": "low",
            "reason": "",
            "polarity": "require",
            "scope_key": "style",
        },
        {
            "doctrine_id": "DOC-004",
            "slug": "conflicting-error-handling",
            "title": "Conflicting Error Handling",
            "status": "active",
            "severity": "high",
            "reason": "Swallow errors for speed.",
            "polarity": "forbid",
            "scope_key": "error_handling",
        },
        {
            "doctrine_id": "DOC-001",
            "slug": "duplicate-id",
            "title": "Duplicate ID",
            "status": "active",
            "severity": "medium",
            "reason": "Duplicate rule entry.",
            "polarity": "require",
            "scope_key": "other_scope",
        },
        {
            "doctrine_id": "DOC-005",
            "slug": "archived-rule",
            "title": "Archived Rule",
            "status": "archived",
            "severity": "low",
            "reason": "No longer active.",
        },
    ]


def _valid_candidate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "doctrine_id": "DOC-CAND-1",
        "slug": "candidate-one",
        "title": "Candidate One",
        "principle": "Preserve explicit error propagation.",
        "anti_pattern": "Swallowing exceptions silently.",
        "three_gear_division": {
            "system_0": "Validate structural invariants deterministically.",
            "system_1": "Triage semantic violations with hosted Jev.",
            "system_2": "Explore nuanced architectural trade-offs.",
        },
        "audit_question": "Does the change propagate errors explicitly?",
        "rubric": {
            "aligned": "Errors are propagated with clear context.",
            "violation": "Errors are silently discarded.",
            "escalate": "Error handling boundary is ambiguous.",
        },
        "repetition_rank": 1,
        "repetition_count": 3,
        "status": "candidate",
        "generator_reasoning": "Errors must remain observable across boundaries.",
        "known_flattening_modes": ["broad_except_pass"],
        "constituent_channel": "engineering_review",
        "polarity": "require",
        "scope_key": "error_handling",
    }
    base.update(overrides)
    return base


def _strip_engine(receipt: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in receipt.items() if k != "engine"}


def test_doctrine_gate_s0_binary_health_and_fast_evaluate() -> None:
    binary = resolve_doctrine_gate_s0_binary(_REPO_ROOT)
    if binary is None:
        pytest.skip("doctrine_gate_s0 native binary not built yet")

    proc = subprocess.run(
        [str(binary), "health"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=5,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0
    health = json.loads(proc.stdout)
    assert health["ok"] is True
    assert health["package"] == "doctrine_gate_s0"
    assert health["engine"] == "pure_blood_s0"
    assert health["unsafe_used"] is False

    t0 = time.perf_counter()
    receipt = evaluate_doctrine_rules_s0(
        _sample_rules(),
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert receipt["ok"] is True
    assert receipt["engine"] == "pure_blood_s0"
    assert elapsed_ms < 2000.0


def test_evaluate_doctrine_rules_s0_expiry_reason_and_contradictions() -> None:
    receipt = evaluate_doctrine_rules_s0(
        _sample_rules(),
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=True,
    )
    assert receipt["ok"] is True
    assert receipt["engine"] == "python_fallback"
    assert receipt["expired_ids"] == ["DOC-002"]
    assert receipt["missing_reason_expiry_ids"] == ["DOC-003"]
    assert receipt["inactive_ids"] == ["DOC-005"]
    assert "DOC-001" in receipt["active_ids"]
    assert "DOC-004" in receipt["active_ids"]

    pruned_reasons = {(p["doctrine_id"], p["reason"]) for p in receipt["pruned_rules"]}
    assert ("DOC-002", "expired") in pruned_reasons
    assert ("DOC-003", "missing_reason_and_expiry") in pruned_reasons

    contradiction_reasons = {c["reason"] for c in receipt["contradictions"]}
    assert "duplicate_doctrine_id" in contradiction_reasons
    assert "conflicting_polarity" in contradiction_reasons


def test_evaluate_doctrine_rules_s0_pure_blood_python_parity() -> None:
    py_receipt = evaluate_doctrine_rules_s0(
        _sample_rules(),
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=True,
    )
    assert py_receipt["engine"] == "python_fallback"

    binary = resolve_doctrine_gate_s0_binary(_REPO_ROOT)
    if binary is None:
        pytest.skip("doctrine_gate_s0 native binary not built yet")

    blood_receipt = evaluate_doctrine_rules_s0(
        _sample_rules(),
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=False,
    )
    assert blood_receipt["engine"] == "pure_blood_s0"
    assert _strip_engine(blood_receipt) == _strip_engine(py_receipt)


def test_load_active_doctrine_prunes_expired_and_attaches_s0_receipt(tmp_path: Path) -> None:
    doctrine_file = tmp_path / "docs" / "DOCTRINE.json"
    doctrine_file.parent.mkdir(parents=True, exist_ok=True)
    doctrine_file.write_text(
        json.dumps(
            {
                "schema_version": "DoctrineRegistryV1",
                "principles": [
                    {
                        "doctrine_id": "DOC-LIVE",
                        "title": "Live Rule",
                        "status": "active",
                        "generator_reasoning": "Active invariant.",
                        "expires_utc": "2099-01-01T00:00:00Z",
                    },
                    {
                        "doctrine_id": "DOC-EXPIRED",
                        "title": "Expired Rule",
                        "status": "active",
                        "generator_reasoning": "Old temporary invariant.",
                        "expires_utc": "2020-01-01T00:00:00Z",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_active_doctrine(tmp_path, doctrine_path=doctrine_file)
    assert loaded["status"] == "ok"
    assert [p["doctrine_id"] for p in loaded["principles"]] == ["DOC-LIVE"]
    assert loaded["active_count"] == 1
    assert "s0_gate_receipt" in loaded
    assert loaded["s0_gate_receipt"]["expired_ids"] == ["DOC-EXPIRED"]
    assert loaded["s0_gate_receipt"]["engine"] in {"pure_blood_s0", "python_fallback"}


def test_capture_validate_candidates_s0_parity_and_expired_rejection() -> None:
    existing = [
        {
            "doctrine_id": "DOC-EXIST",
            "status": "active",
            "reason": "Existing rule.",
            "polarity": "forbid",
            "scope_key": "error_handling",
        }
    ]
    candidates = [
        _valid_candidate(doctrine_id="DOC-OK"),
        _valid_candidate(doctrine_id="DOC-EXP", expires_epoch_s=_FIXED_NOW - 10),
        {
            "doctrine_id": "DOC-NO-ARMOR",
            "status": "candidate",
            "reason": "Missing ARMOR fields.",
        },
    ]

    py_res = validate_capture_candidates_s0(
        candidates,
        existing_principles=existing,
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=True,
    )
    assert py_res["ok"] is True
    assert py_res["engine"] == "python_fallback"
    assert py_res["valid_indices"] == [0]
    assert py_res["expired_indices"] == [1]
    assert 1 in py_res["rejected_indices"]
    assert 2 in py_res["rejected_indices"]
    assert any(c["reason"] == "conflicting_polarity" for c in py_res["contradictions"])

    binary = resolve_doctrine_gate_s0_binary(_REPO_ROOT)
    if binary is not None:
        blood_res = validate_capture_candidates_s0(
            candidates,
            existing_principles=existing,
            now_epoch_s=_FIXED_NOW,
            repo_root=_REPO_ROOT,
            force_python_fallback=False,
        )
        assert blood_res["engine"] == "pure_blood_s0"
        assert _strip_engine(blood_res) == _strip_engine(py_res)

    valid_list, errors = _validate_candidates(
        candidates,
        existing_principles=existing,
        now_epoch_s=_FIXED_NOW,
        repo_root=_REPO_ROOT,
        force_python_fallback=True,
    )
    assert len(valid_list) == 1
    assert valid_list[0]["doctrine_id"] == "DOC-OK"
    assert valid_list[0]["s0_engine"] == "python_fallback"
    assert any("expired" in err.lower() for err in errors)


def test_doctrine_cmd_show_live_entrypoint_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    doctrine_file = tmp_path / "docs" / "DOCTRINE.json"
    doctrine_file.parent.mkdir(parents=True, exist_ok=True)
    doctrine_file.write_text(
        json.dumps(
            {
                "schema_version": "DoctrineRegistryV1",
                "repo": "example/repo",
                "generated_utc": "2026-01-01T00:00:00Z",
                "coverage_receipt": {
                    "records_read": 1,
                    "total_records": 1,
                    "truncated_bytes": 0,
                    "sources": ["manual"],
                    "airgap_ok": True,
                    "s1_model": "jev-1.16.0",
                    "s2_model": "deepseek/deepseek-v4.1-flash-1214:floor",
                },
                "principles": [_valid_candidate(doctrine_id="DOC-CLI-1", status="active")],
            }
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    doctrine_cmd.COMMAND_SPEC.register_parser(sub)
    args = parser.parse_args(["doctrine", "show", "--repo", str(tmp_path), "--json"])
    rc = doctrine_cmd.COMMAND_SPEC.handler(args)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert any(p.get("doctrine_id") == "DOC-CLI-1" for p in payload.get("principles", []))
