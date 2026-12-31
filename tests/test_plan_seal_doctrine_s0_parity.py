"""Parity, contract, and latency tests for plan_seal_s0 and doctrine_gate_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAN_SEAL_MAIN = REPO_ROOT / "fractalpus-native" / "plan_seal_s0" / "src" / "main.blood"
DOCTRINE_GATE_MAIN = REPO_ROOT / "fractalpus-native" / "doctrine_gate_s0" / "main.blood"


def _find_prebuilt_binary(crate_name: str) -> Path | None:
    """Locate a prebuilt Pure-Blood S0 binary if present in the repo."""
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / f"{crate_name}.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / crate_name,
        REPO_ROOT / "fractalpus-native" / crate_name / "target" / "release" / f"{crate_name}.exe",
        REPO_ROOT / "fractalpus-native" / crate_name / "target" / "release" / crate_name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_cli(
    binary: Path,
    args: list[str],
    payload: str | None = None,
) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary), *args],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout.strip())


def _evaluate_plan_seal_reference(inp: dict[str, Any]) -> dict[str, Any]:
    """Deterministic reference evaluator matching plan_seal_s0/src/main.blood."""
    reasons: list[str] = []
    if inp.get("force_reject"):
        reasons.append("FORCE_REJECT")
    if not str(inp.get("work_id", "")).strip():
        reasons.append("EMPTY_WORK_ID")
    expected_hash = str(inp.get("expected_hash", ""))
    computed_hash = str(inp.get("computed_hash", ""))
    if not expected_hash.strip() or not computed_hash.strip():
        reasons.append("MISSING_HASH")
    elif expected_hash != computed_hash:
        reasons.append("HASH_MISMATCH")
    seat_count = int(inp.get("council_seat_count", 0))
    required_quorum = int(inp.get("required_quorum", 0))
    if required_quorum <= 0 or seat_count < 0:
        reasons.append("INVALID_QUORUM")
    elif seat_count < required_quorum:
        reasons.append("QUORUM_NOT_MET")
    if not inp.get("has_independent_verifier"):
        reasons.append("MISSING_INDEPENDENT_VERIFIER")
    verdict = str(inp.get("skeptic_verdict", "")).strip()
    if verdict not in {"PASS", "APPROVED", "APPROVE"}:
        reasons.append("SKEPTIC_VERDICT_INVALID")

    is_sealed = len(reasons) == 0
    if is_sealed:
        reasons.append("SEAL_VALID")
    return {
        "ok": True,
        "backend": "native_blood_s0",
        "work_id": str(inp.get("work_id", "")),
        "sealed": is_sealed,
        "action": "accept" if is_sealed else "reject",
        "reason_codes": reasons,
        "council_seat_count": seat_count,
        "required_quorum": required_quorum,
    }


def _evaluate_doctrine_reference(req: dict[str, Any]) -> dict[str, Any]:
    """Deterministic reference evaluator matching doctrine_gate_s0/main.blood."""
    now_epoch_s = int(req.get("now_epoch_s", 0))
    rules: list[dict[str, Any]] = list(req.get("rules", []))
    active_ids: list[str] = []
    expired_ids: list[str] = []
    missing_reason_expiry_ids: list[str] = []
    inactive_ids: list[str] = []
    contradictions: list[dict[str, str]] = []
    active_rules: list[dict[str, Any]] = []

    for rule in rules:
        doc_id = str(rule.get("doctrine_id", ""))
        status = str(rule.get("status", ""))
        has_expiry = bool(rule.get("has_expiry", False))
        expires_epoch_s = int(rule.get("expires_epoch_s", 0))
        reason = str(rule.get("reason", ""))
        if status not in {"active", "candidate"}:
            inactive_ids.append(doc_id)
        elif has_expiry and expires_epoch_s <= now_epoch_s:
            expired_ids.append(doc_id)
        elif not reason.strip() and not has_expiry:
            missing_reason_expiry_ids.append(doc_id)
        else:
            active_ids.append(doc_id)
            active_rules.append(rule)

    for i, a in enumerate(active_rules):
        for b in active_rules[i + 1 :]:
            a_id = str(a.get("doctrine_id", ""))
            b_id = str(b.get("doctrine_id", ""))
            a_scope = str(a.get("scope_key", ""))
            b_scope = str(b.get("scope_key", ""))
            a_pol = str(a.get("polarity", ""))
            b_pol = str(b.get("polarity", ""))
            if a_id and a_id == b_id:
                contradictions.append(
                    {
                        "rule_a": a_id,
                        "rule_b": b_id,
                        "scope_key": a_scope,
                        "reason": "duplicate_doctrine_id",
                    }
                )
            elif (
                a_scope.strip()
                and a_scope == b_scope
                and (
                    (a_pol == "require" and b_pol == "forbid")
                    or (a_pol == "forbid" and b_pol == "require")
                )
            ):
                contradictions.append(
                    {
                        "rule_a": a_id,
                        "rule_b": b_id,
                        "scope_key": a_scope,
                        "reason": "conflicting_polarity",
                    }
                )

    return {
        "ok": True,
        "engine": "pure_blood_s0",
        "total_rules": len(rules),
        "active_count": len(active_ids),
        "expired_count": len(expired_ids),
        "missing_reason_expiry_count": len(missing_reason_expiry_ids),
        "contradiction_count": len(contradictions),
        "active_ids": active_ids,
        "expired_ids": expired_ids,
        "missing_reason_expiry_ids": missing_reason_expiry_ids,
        "inactive_ids": inactive_ids,
        "contradictions": contradictions,
    }


def test_blood_s0_cli_contract_markers() -> None:
    seal_src = PLAN_SEAL_MAIN.read_text(encoding="utf-8")
    assert "namespace plan_seal_s0" in seal_src
    for marker in ("--version", "health", "eval", "HASH_MISMATCH", "MISSING_HASH", "MALFORMED_INPUT"):
        assert f'"{marker}"' in seal_src, f"plan_seal_s0 missing marker {marker}"

    doc_src = DOCTRINE_GATE_MAIN.read_text(encoding="utf-8")
    assert "namespace doctrine_gate_s0" in doc_src
    for marker in ("health", "evaluate", "capture-validate", "invalid_json", "unknown_subcommand"):
        assert marker in doc_src, f"doctrine_gate_s0 missing marker {marker}"


def test_plan_seal_tamper_missing_and_stability_reference() -> None:
    valid_inp = {
        "work_id": "vl-3-ref",
        "expected_hash": "sha256:1234",
        "computed_hash": "sha256:1234",
        "council_seat_count": 3,
        "required_quorum": 2,
        "has_independent_verifier": True,
        "skeptic_verdict": "PASS",
        "force_reject": False,
    }
    v1 = _evaluate_plan_seal_reference(valid_inp)
    v2 = _evaluate_plan_seal_reference(valid_inp)
    assert v1 == v2
    assert v1["sealed"] is True
    assert v1["action"] == "accept"
    assert v1["reason_codes"] == ["SEAL_VALID"]

    tampered = dict(valid_inp, computed_hash="sha256:9999")
    vt = _evaluate_plan_seal_reference(tampered)
    assert vt["sealed"] is False
    assert vt["action"] == "reject"
    assert vt["reason_codes"] == ["HASH_MISMATCH"]

    missing = dict(valid_inp, expected_hash="   ")
    vm = _evaluate_plan_seal_reference(missing)
    assert vm["sealed"] is False
    assert vm["reason_codes"] == ["MISSING_HASH"]


def test_doctrine_gate_reference_fail_closed_and_boundary() -> None:
    req = {
        "now_epoch_s": 1000,
        "rules": [
            {
                "doctrine_id": "d-active",
                "status": "active",
                "reason": "Keep invariants",
                "has_expiry": True,
                "expires_epoch_s": 1001,
                "polarity": "require",
                "scope_key": "s1",
            },
            {
                "doctrine_id": "d-boundary",
                "status": "active",
                "reason": "Expires now",
                "has_expiry": True,
                "expires_epoch_s": 1000,
                "polarity": "require",
                "scope_key": "s2",
            },
            {
                "doctrine_id": "d-no-reason",
                "status": "candidate",
                "reason": "  ",
                "has_expiry": False,
                "expires_epoch_s": 0,
                "polarity": "forbid",
                "scope_key": "s3",
            },
            {
                "doctrine_id": "d-conflict",
                "status": "active",
                "reason": "Conflicts with d-active",
                "has_expiry": False,
                "expires_epoch_s": 0,
                "polarity": "forbid",
                "scope_key": "s1",
            },
        ],
    }
    res = _evaluate_doctrine_reference(req)
    assert res["ok"] is True
    assert res["active_count"] == 2
    assert res["expired_count"] == 1
    assert res["missing_reason_expiry_count"] == 1
    assert res["contradiction_count"] == 1
    assert res["contradictions"][0]["reason"] == "conflicting_polarity"


def test_optional_live_native_binary_parity() -> None:
    seal_bin = _find_prebuilt_binary("plan_seal_s0")
    doc_bin = _find_prebuilt_binary("doctrine_gate_s0")
    if seal_bin is None and doc_bin is None:
        pytest.skip("No prebuilt plan_seal_s0 / doctrine_gate_s0 binaries found")

    if seal_bin is not None:
        rc, health = _run_blood_cli(seal_bin, ["health"])
        assert rc == 0
        assert health["ok"] is True
        assert health["crate"] == "plan_seal_s0"

        bad_rc, bad_out = _run_blood_cli(seal_bin, ["eval"], payload="{not-json")
        assert bad_rc == 1
        assert bad_out["ok"] is False
        assert bad_out["sealed"] is False

        inp = {
            "work_id": "vl-3-live",
            "expected_hash": "abc123",
            "computed_hash": "abc123",
            "council_seat_count": 3,
            "required_quorum": 2,
            "has_independent_verifier": True,
            "skeptic_verdict": "PASS",
            "force_reject": False,
        }
        eval_rc, eval_out = _run_blood_cli(seal_bin, ["eval"], payload=json.dumps(inp))
        assert eval_rc == 0
        assert eval_out == _evaluate_plan_seal_reference(inp)

    if doc_bin is not None:
        rc, health = _run_blood_cli(doc_bin, ["health"])
        assert rc == 0
        assert health["ok"] is True
        assert health["package"] == "doctrine_gate_s0"

        unk_rc, unk_out = _run_blood_cli(doc_bin, ["__unknown__"])
        assert unk_rc == 1
        assert unk_out["ok"] is False


def test_reference_evaluators_latency_bounded() -> None:
    start = time.perf_counter()
    for i in range(100):
        _evaluate_plan_seal_reference(
            {
                "work_id": f"w-{i}",
                "expected_hash": f"h-{i}",
                "computed_hash": f"h-{i}",
                "council_seat_count": 3,
                "required_quorum": 2,
                "has_independent_verifier": True,
                "skeptic_verdict": "PASS",
                "force_reject": False,
            }
        )
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 2000.0, f"plan_seal reference exceeded latency bound: {elapsed_ms:.1f}ms"
