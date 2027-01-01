"""Tests for fail-closed docs-vs-code drift receipt gate (YC-3 / #7552)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.docs_sync.drift_receipt_gate import (
    SCHEMA_VERSION,
    evaluate_drift_receipt_gate,
)
from fractalpus.docs_sync.pipeline import run_living_docs_pipeline

_VALID_HEX64 = "a" * 64
_OTHER_HEX64 = "b" * 64


def _valid_receipt(**overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "status": "ok",
        "exit_code": 0,
        "mismatches": [],
        "mismatched_keys": [],
        "facts_sha256": _VALID_HEX64,
        "docs_checked": ["README.md"],
        "smartscript_sha256": _OTHER_HEX64,
        "origin_sha": "deadbeef1234",
    }
    receipt.update(overrides)
    return receipt


def test_happy_path_passes_and_is_deterministic() -> None:
    receipt = _valid_receipt()
    first = evaluate_drift_receipt_gate(receipt, expected_origin_sha="deadbeef1234")
    second = evaluate_drift_receipt_gate(receipt, expected_origin_sha="deadbeef1234")

    assert first == second
    assert first["schema_version"] == SCHEMA_VERSION
    assert first["ok"] is True
    assert first["exit_code"] == 0
    assert first["violations"] == []
    assert len(first["receipt_sha256"]) == 64
    assert first["missing_from_docs"] == []
    assert first["stale_in_docs"] == []


def test_rejects_non_dict_and_missing_required_fields() -> None:
    non_dict = evaluate_drift_receipt_gate(["not", "a", "dict"])
    assert non_dict["ok"] is False
    assert non_dict["exit_code"] == 1
    assert "invalid_receipt_type:expected_dict" in non_dict["violations"]

    incomplete = evaluate_drift_receipt_gate({"status": "ok"})
    assert incomplete["ok"] is False
    assert incomplete["exit_code"] == 1
    assert any(v.startswith("missing_required_field:") for v in incomplete["violations"])


def test_rejects_status_not_ok_and_exit_code_not_zero_including_bool() -> None:
    bad_status = evaluate_drift_receipt_gate(_valid_receipt(status="drift"))
    assert bad_status["ok"] is False
    assert any(v.startswith("status_not_ok:") for v in bad_status["violations"])

    bad_exit = evaluate_drift_receipt_gate(_valid_receipt(exit_code=2))
    assert bad_exit["ok"] is False
    assert any(v.startswith("exit_code_not_zero:") for v in bad_exit["violations"])

    bool_exit = evaluate_drift_receipt_gate(_valid_receipt(exit_code=False))
    assert bool_exit["ok"] is False
    assert any(v.startswith("exit_code_not_zero:") for v in bool_exit["violations"])


def test_rejects_fake_green_with_non_empty_mismatches_or_keys() -> None:
    with_mismatches = evaluate_drift_receipt_gate(
        _valid_receipt(status="ok", exit_code=0, mismatches=[{"label": "version"}])
    )
    assert with_mismatches["ok"] is False
    assert "non_empty_mismatches:1" in with_mismatches["violations"]

    with_keys = evaluate_drift_receipt_gate(
        _valid_receipt(status="ok", exit_code=0, mismatched_keys=["version"])
    )
    assert with_keys["ok"] is False
    assert "non_empty_mismatched_keys:1" in with_keys["violations"]


def test_rejects_invalid_facts_sha256_and_empty_docs_checked() -> None:
    bad_sha = evaluate_drift_receipt_gate(_valid_receipt(facts_sha256="not-a-sha"))
    assert bad_sha["ok"] is False
    assert "invalid_facts_sha256" in bad_sha["violations"]

    empty_docs = evaluate_drift_receipt_gate(_valid_receipt(docs_checked=[]))
    assert empty_docs["ok"] is False
    assert "empty_docs_checked" in empty_docs["violations"]


def test_origin_sha_match_and_mismatch() -> None:
    matched = evaluate_drift_receipt_gate(
        _valid_receipt(origin_sha="abc123"), expected_origin_sha="abc123"
    )
    assert matched["ok"] is True

    mismatched = evaluate_drift_receipt_gate(
        _valid_receipt(origin_sha="abc123"), expected_origin_sha="def456"
    )
    assert mismatched["ok"] is False
    assert any(v.startswith("origin_sha_mismatch:") for v in mismatched["violations"])

    base_matched = evaluate_drift_receipt_gate(
        _valid_receipt(origin_sha="", base_sha="cafebabe"), expected_origin_sha="cafebabe"
    )
    assert base_matched["ok"] is True


def test_surface_divergence_and_exact_match() -> None:
    aligned = evaluate_drift_receipt_gate(
        _valid_receipt(),
        documented_surface=["status", "doctor"],
        live_surface=["doctor", "status"],
    )
    assert aligned["ok"] is True
    assert aligned["missing_from_docs"] == []
    assert aligned["stale_in_docs"] == []

    diverged = evaluate_drift_receipt_gate(
        _valid_receipt(),
        documented_surface=["status", "legacy_cmd"],
        live_surface=["status", "new_cmd"],
    )
    assert diverged["ok"] is False
    assert diverged["missing_from_docs"] == ["new_cmd"]
    assert diverged["stale_in_docs"] == ["legacy_cmd"]
    assert "surface_missing_from_docs:1" in diverged["violations"]
    assert "surface_stale_in_docs:1" in diverged["violations"]


def test_bucket_a_hygiene_detects_secrets_and_local_paths() -> None:
    synthetic_sk = "sk" + "-" + "A" * 20
    synthetic_ghp = "ghp" + "_" + "B" * 24
    synthetic_win = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "repo"
    synthetic_posix = "/" + "home" + "/" + "alice" + "/" + "repo"

    for sample in (synthetic_sk, synthetic_ghp, synthetic_win, synthetic_posix):
        verdict = evaluate_drift_receipt_gate(_valid_receipt(note=sample))
        assert verdict["ok"] is False
        assert any(v.startswith("receipt_hygiene_leak:") for v in verdict["violations"])


def test_pipeline_attaches_drift_receipt_gate(tmp_path: Path) -> None:
    result = run_living_docs_pipeline(tmp_path, offline=True)
    assert "drift_receipt_gate" in result
    gate = result["drift_receipt_gate"]
    assert gate["schema_version"] == SCHEMA_VERSION
    assert isinstance(gate["ok"], bool)
    assert gate["exit_code"] in (0, 1)
    assert len(gate["receipt_sha256"]) == 64
