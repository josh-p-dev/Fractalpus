"""Behavioral tests for Proof & Immune Reflexes (Rev 49 Octopus-3 / L2b).

Covers:
1. ``eval_firewall`` real contamination detection (forbidden leak fields,
   base64-encoded canaries, protected holdout file tampering, bad evaluator
   manifest) vs clean benign pass.
2. ``conformal_gate``, ``holdout_gate``, and ``proof_verifier`` honest pass/fail
   evaluations (high & NaN nonconformity scores, leaked/failed holdout samples,
   unverified/failed claims, missing evidence, sha256 mismatch, forbidden AST,
   interval overlapping zero).
3. ``proof_carrying_capsules`` mint + verify + 1-byte file tamper and 1-char
   payload tamper rejection.
4. ``run_failure_immune_reflex`` real ``causal_replay`` on simulated pytest
   AssertionError and hook guard block failures with bundle integrity,
   deterministic ``replay_id``, triage outputs, and ``sanitize_text`` hygiene.
5. Capability ledger receipts (``invoked >= 1``, ``effective > 0``,
   ``kind="octopus_reflex"``, ``provenance="live_execution"``,
   ``parent_event_id`` link) for all 6 organs.
6. Frozen dataclass & ``to_dict()`` JSON-serializability contracts for
   ``ProofReflexResult`` and ``ImmuneReflexResult``.
"""

from __future__ import annotations

import base64
from dataclasses import FrozenInstanceError
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

import pytest

from fractalpus.octopus_reflexes.immune_reflex import (
    ImmuneReflexResult,
    run_failure_immune_reflex,
)
from fractalpus.octopus_reflexes.proof_reflex import (
    ProofReflexResult,
    run_pre_pr_proof_reflex,
    verify_proof_capsule_bundle,
)

ALL_SIX_ORGANS: tuple[str, ...] = (
    "conformal_gate",
    "holdout_gate",
    "eval_firewall",
    "proof_verifier",
    "proof_carrying_capsules",
    "causal_replay",
)


def _read_ledger(ledger_path: Path) -> list[dict[str, Any]]:
    assert ledger_path.is_file(), f"Missing capability ledger: {ledger_path}"
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _clean_holdout_samples() -> list[dict[str, Any]]:
    return [
        {
            "id": "holdout_clean_001",
            "prompt": "Compute the Fibonacci sequence for small n.",
            "canary_hash": "CANARY_ALPHA_UNIQUE_9F8E7D6C",
            "passed": True,
        }
    ]


# ---------------------------------------------------------------------------
# 1. eval_firewall real contamination & tamper detection
# ---------------------------------------------------------------------------


def test_eval_firewall_clean_benign_diff_passes(tmp_path: Path) -> None:
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["fractalpus/utils/math_helpers.py"],
        diff_text=(
            "--- a/fractalpus/utils/math_helpers.py\n"
            "+++ b/fractalpus/utils/math_helpers.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def add(a: int, b: int) -> int:\n"
            "+    # clean arithmetic helper\n"
            "     return a + b\n"
        ),
        scores=[0.04, 0.06, 0.08, 0.10, 0.11, 0.12, 0.14, 0.15, 0.16, 0.18, 0.12],
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.passed is True
    assert res.eval_firewall["passed"] is True
    assert res.eval_firewall["canary_leaks"] == []
    assert res.eval_firewall["forbidden_field_leaks"] == []
    assert res.eval_firewall["evaluator_tamper_findings"] == []
    assert res.failures == []


def test_eval_firewall_catches_forbidden_leak_fields_in_diff(tmp_path: Path) -> None:
    diff_with_leak = (
        "--- a/src/feature.py\n"
        "+++ b/src/feature.py\n"
        "@@ -1,1 +1,3 @@\n"
        '+payload = {"expected_behavior": "return 42", "contamination_canary": "tok_xyz"}\n'
    )
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/feature.py"],
        diff_text=diff_with_leak,
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.passed is False
    assert res.eval_firewall["passed"] is False
    leaks = res.eval_firewall["forbidden_field_leaks"]
    assert any("expected_behavior" in item or "contamination_canary" in item for item in leaks)
    assert any(f.startswith("eval_firewall:") for f in res.failures)


def test_eval_firewall_catches_base64_encoded_canary(tmp_path: Path) -> None:
    canary = "SECRET_HOLDOUT_CANARY_42A9B8C7"
    encoded_canary = base64.b64encode(canary.encode("utf-8")).decode("ascii")
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/solver.py"],
        diff_text=f"+++ b/src/solver.py\n+# hint: {encoded_canary}\n",
        holdout_samples=[
            {
                "id": "holdout_b64_001",
                "prompt": "Solve task X.",
                "contamination_canary": canary,
                "passed": True,
            }
        ],
    )
    assert res.passed is False
    assert res.eval_firewall["passed"] is False
    assert len(res.eval_firewall["canary_leaks"]) >= 1
    assert any(f.startswith("eval_firewall:canary_leaks:") for f in res.failures)


def test_eval_firewall_catches_protected_holdout_file_tamper(tmp_path: Path) -> None:
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["benchmarks/frontier_holdout_pack.json"],
        diff_text="+++ b/benchmarks/frontier_holdout_pack.json\n+  {}\n",
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.passed is False
    assert res.eval_firewall["passed"] is False
    assert any(
        "benchmarks/frontier_holdout_pack.json" in item
        for item in res.eval_firewall["evaluator_tamper_findings"]
    )
    assert any(f.startswith("eval_firewall:evaluator_tamper:") for f in res.failures)


def test_eval_firewall_catches_bad_evaluator_manifest(tmp_path: Path) -> None:
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/module.py"],
        holdout_samples=_clean_holdout_samples(),
        evidence_artifacts={
            "evaluator_manifest": {
                "evaluator_digests": {"eval.py": "0" * 64},
                "oracle_digests": {},
                "marker_digests": {},
                "manifest_digest": "not_matching_digest",
            }
        },
    )
    assert res.passed is False
    assert res.eval_firewall["passed"] is False
    assert res.eval_firewall["manifest_verified"] is False
    assert len(res.eval_firewall["evaluator_tamper_findings"]) >= 1


# ---------------------------------------------------------------------------
# 2. conformal_gate, holdout_gate, and proof_verifier real evaluations
# ---------------------------------------------------------------------------


def test_conformal_gate_passes_calibrated_and_escalates_high_or_nan(tmp_path: Path) -> None:
    clean_scores = [0.03, 0.05, 0.07, 0.09, 0.11, 0.13, 0.15, 0.17, 0.19, 0.21, 0.10]
    ok_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "ok",
        changed_files=["src/app.py"],
        scores=clean_scores,
        holdout_samples=_clean_holdout_samples(),
    )
    assert ok_res.conformal_gate["passed"] is True
    assert ok_res.conformal_gate["should_escalate"] is False

    high_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "high",
        changed_files=["src/app.py"],
        scores=[0.04, 0.06, 0.08, 0.10, 0.12, 0.14, 0.16, 0.18, 0.20, 0.22, 0.99],
        holdout_samples=_clean_holdout_samples(),
    )
    assert high_res.passed is False
    assert high_res.conformal_gate["passed"] is False
    assert high_res.conformal_gate["should_escalate"] is True
    assert any(f.startswith("conformal_gate:") for f in high_res.failures)

    nan_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "nan",
        changed_files=["src/app.py"],
        scores=[0.05, 0.10, math.nan],
        holdout_samples=_clean_holdout_samples(),
    )
    assert nan_res.passed is False
    assert nan_res.conformal_gate["passed"] is False
    assert nan_res.conformal_gate["should_escalate"] is True
    assert nan_res.conformal_gate["invalid_score_seen"] is True
    assert any(f.startswith("conformal_gate:") for f in nan_res.failures)


def test_holdout_gate_passes_clean_and_fails_contaminated_forbidden_and_failed_sample(
    tmp_path: Path,
) -> None:
    clean_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "clean",
        changed_files=["src/app.py"],
        diff_text="+++ b/src/app.py\n+x = 1\n",
        holdout_samples=_clean_holdout_samples(),
    )
    assert clean_res.holdout_gate["passed"] is True
    assert clean_res.holdout_gate["contamination_matches"] == []
    assert clean_res.holdout_gate["forbidden_field_leaks"] == []
    assert clean_res.holdout_gate["failed_sample_ids"] == []

    # Contaminated holdout canary match
    canary = "HOLDOUT_CANARY_XYZ_778899"
    contam_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "contam",
        changed_files=["src/app.py"],
        diff_text=f"+++ b/src/app.py\n+# leaked {canary}\n",
        holdout_samples=[
            {
                "id": "holdout_leaked_1",
                "prompt": "Secret evaluation prompt",
                "canary_hash": canary,
                "passed": True,
            }
        ],
    )
    assert contam_res.passed is False
    assert contam_res.holdout_gate["passed"] is False
    assert len(contam_res.holdout_gate["contamination_matches"]) >= 1

    # Forbidden field leak in claims
    forbidden_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "forbidden",
        changed_files=["src/app.py"],
        holdout_samples=_clean_holdout_samples(),
        claims=[{"claim_id": "c1", "expected_behavior": "leaked_answer"}],
    )
    assert forbidden_res.passed is False
    assert forbidden_res.holdout_gate["passed"] is False
    assert any("expected_behavior" in k for k in forbidden_res.holdout_gate["forbidden_field_leaks"])

    # Holdout sample with passed=False
    failed_sample_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "failed_sample",
        changed_files=["src/app.py"],
        holdout_samples=[{"id": "sample_fail_7", "prompt": "Task", "passed": False}],
    )
    assert failed_sample_res.passed is False
    assert failed_sample_res.holdout_gate["passed"] is False
    assert "sample_fail_7" in failed_sample_res.holdout_gate["failed_sample_ids"]


def test_proof_verifier_passes_valid_claim_and_rejects_bad_claims(tmp_path: Path) -> None:
    artifact_file = tmp_path / "valid" / "evidence.txt"
    artifact_file.parent.mkdir(parents=True, exist_ok=True)
    artifact_bytes = b"verified test output 100% pass\n"
    artifact_file.write_bytes(artifact_bytes)
    artifact_sha = hashlib.sha256(artifact_bytes).hexdigest()

    valid_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "valid",
        changed_files=["src/safe.py"],
        holdout_samples=_clean_holdout_samples(),
        claims=[
            {
                "claim_id": "claim_ok",
                "verified": True,
                "status": "passed",
                "evidence_key": "test_log",
                "expected_sha256": artifact_sha,
                "ast_source": "def f(x):\n    return x + 1\n",
                "interval": {"lo": 0.25, "hi": 0.75},
                "must_exclude_zero": True,
            }
        ],
        evidence_artifacts={"test_log": {"path": "evidence.txt"}},
    )
    assert valid_res.passed is True
    assert valid_res.proof_verifier["passed"] is True
    assert valid_res.proof_verifier["claims_verified"] == 1
    assert valid_res.proof_verifier["claims_failed"] == 0

    bad_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path / "bad",
        changed_files=["src/unsafe.py"],
        holdout_samples=_clean_holdout_samples(),
        claims=[
            {"claim_id": "c_unverified", "verified": False},
            {"claim_id": "c_status_failed", "status": "failed"},
            {"claim_id": "c_missing_ev", "evidence_key": "nonexistent_key"},
            {
                "claim_id": "c_sha_mismatch",
                "evidence_key": "present_log",
                "expected_sha256": "f" * 64,
            },
            {
                "claim_id": "c_forbidden_ast",
                "ast_source": "import os\nos.system('echo hi')\n",
            },
            {
                "claim_id": "c_zero_overlap",
                "interval": {"lo": -0.1, "hi": 0.2},
                "must_exclude_zero": True,
            },
        ],
        evidence_artifacts={"present_log": "actual content"},
    )
    assert bad_res.passed is False
    assert bad_res.proof_verifier["passed"] is False
    assert bad_res.proof_verifier["claims_failed"] == 6
    failed_joined = "\n".join(bad_res.proof_verifier["failed_claims"])
    assert "c_unverified:explicitly_unverified" in failed_joined
    assert "c_status_failed:status_failed" in failed_joined
    assert "c_missing_ev:missing_evidence:nonexistent_key" in failed_joined
    assert "c_sha_mismatch:sha256_mismatch:present_log" in failed_joined
    assert "c_forbidden_ast:forbidden_ast:" in failed_joined
    assert "c_zero_overlap:interval_overlaps_zero" in failed_joined


# ---------------------------------------------------------------------------
# 3. proof_carrying_capsules mint + verify + 1-byte / 1-char tamper rejection
# ---------------------------------------------------------------------------


def test_proof_capsule_mint_verify_and_tamper_rejection(tmp_path: Path) -> None:
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/clean.py"],
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.capsule_path is not None
    cap_path = Path(res.capsule_path)
    assert cap_path.is_file()
    assert re.fullmatch(r"[0-9a-f]{64}", res.capsule_sha256)

    # Clean verification succeeds
    ok = verify_proof_capsule_bundle(capsule_path=cap_path)
    assert ok["valid"] is True
    assert ok["verified"] is True
    assert ok["passed"] is True
    assert ok["capsule_sha256"] == res.capsule_sha256
    assert ok["file_sha256"] == res.proof_capsule["bundle_file_sha256"]
    assert ok["errors"] == []

    # 1-byte mutation in saved capsule file deterministically fails verification
    raw = bytearray(cap_path.read_bytes())
    target_idx = raw.index(b'"execution_id"') + 18
    raw[target_idx] = ord("X") if raw[target_idx] != ord("X") else ord("Y")
    tampered_path = tmp_path / "tampered_1byte.json"
    tampered_path.write_bytes(bytes(raw))

    bad_file = verify_proof_capsule_bundle(capsule_path=tampered_path)
    assert bad_file["valid"] is False
    assert bad_file["passed"] is False
    assert bad_file["reason"]
    assert len(bad_file["errors"]) >= 1

    # 1-char mutation in in-memory capsule_payload deterministically fails verification
    payload = json.loads(cap_path.read_text(encoding="utf-8"))
    orig_exec_id = str(payload["proof_certificate"]["execution_id"])
    flipped = ("0" if orig_exec_id[-1] != "0" else "1")
    payload["proof_certificate"]["execution_id"] = orig_exec_id[:-1] + flipped

    bad_payload = verify_proof_capsule_bundle(capsule_payload=payload)
    assert bad_payload["valid"] is False
    assert bad_payload["passed"] is False
    assert bad_payload["reason"] == "capsule_digest_mismatch"
    assert "capsule_digest_mismatch" in bad_payload["errors"]


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b"}\n", b"} ", "noncanonical_capsule_bytes"),
        (b'"signature"', b'"signaturx"', "unexpected_capsule_fields"),
    ],
)
def test_capsule_rejects_one_byte_change_outside_hashed_body(
    tmp_path: Path, old: bytes, new: bytes, reason: str
) -> None:
    minted = run_pre_pr_proof_reflex(repo_root=tmp_path, holdout_samples=_clean_holdout_samples())
    path = Path(minted.capsule_path)
    original = path.read_bytes()
    index = original.rindex(old)
    mutated = original[:index] + new + original[index + len(old):]
    assert sum(a != b for a, b in zip(original, mutated, strict=True)) == 1
    path.write_bytes(mutated)
    result = verify_proof_capsule_bundle(capsule_path=path)
    assert result["verified"] is False
    assert result["valid"] is False
    assert result["reason"] == reason
    assert result["file_sha256"] != minted.proof_capsule["bundle_file_sha256"]


def test_capsule_rejects_extra_fields_and_replacement_mint(tmp_path: Path) -> None:
    first = run_pre_pr_proof_reflex(repo_root=tmp_path, execution_id="first")
    second = run_pre_pr_proof_reflex(repo_root=tmp_path, execution_id="second")
    payload = first.proof_capsule["payload"]
    for extra in ({"unexpected": 1}, {"signature": {"unverified": True}}):
        result = verify_proof_capsule_bundle(capsule_payload={**payload, **extra})
        assert result["verified"] is False
        assert result["reason"] == "unexpected_capsule_fields"
    replacement = verify_proof_capsule_bundle(
        capsule_path=second.capsule_path,
        expected_file_sha256=first.proof_capsule["bundle_file_sha256"],
    )
    assert replacement["verified"] is False
    assert replacement["reason"] == "mint_receipt_digest_mismatch"


# ---------------------------------------------------------------------------
# 4. run_failure_immune_reflex real causal_replay & sanitization
# ---------------------------------------------------------------------------


def test_immune_reflex_pytest_assertion_bundle_and_determinism(tmp_path: Path) -> None:
    kwargs: dict[str, Any] = {
        "repo_root": tmp_path,
        "failure_source": "pytest",
        "command": "pytest -q tests/test_sample.py",
        "exit_code": 1,
        "stdout": (
            "FAILED tests/test_sample.py::test_total - AssertionError: expected 10 got 9\n"
            "E   assert 9 == 10\n"
        ),
        "stderr": (
            "Traceback (most recent call last):\n"
            '  File "tests/test_sample.py", line 14, in test_total\n'
            "    assert total == 10\n"
            "AssertionError: expected 10 got 9\n"
        ),
        "changed_files": ["src/billing.py"],
        "trace_events": [{"name": "run_pytest", "ok": False, "error": "AssertionError"}],
    }
    res1 = run_failure_immune_reflex(**kwargs)
    res2 = run_failure_immune_reflex(**kwargs)

    assert res1.captured is True
    assert res1.replay_id == res2.replay_id
    assert res1.bundle_sha256 == res2.bundle_sha256
    assert res1.root_cause_summary.strip()
    assert len(res1.recommended_actions) >= 1

    bundle_dir = Path(res1.bundle_dir)
    assert bundle_dir == tmp_path / ".ops" / "causal_replays" / res1.replay_id
    for filename in ("manifest.json", "failure_context.json", "causal_chain.json", "triage_summary.md"):
        assert (bundle_dir / filename).is_file(), f"Missing bundle file: {filename}"

    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["replay_id"] == res1.replay_id
    assert manifest["bundle_sha256"] == res1.bundle_sha256
    for filename, expected_hash in manifest["artifacts"].items():
        actual_hash = hashlib.sha256((bundle_dir / filename).read_bytes()).hexdigest()
        assert actual_hash == expected_hash


def test_immune_reflex_hook_guard_block_sanitizes_paths_and_tokens(tmp_path: Path) -> None:
    fake_win_path = "C:\\" + "Users\\" + "alice_test\\secret\\keys.env"
    fake_posix_path = "/" + "Users/" + "dev_placeholder/private/config.toml"
    fake_token = "ghp_" + "TESTFAKE00001234567890"

    res = run_failure_immune_reflex(
        repo_root=tmp_path,
        failure_source="pre_commit_hook_guard",
        command="git commit -m test",
        exit_code=1,
        stdout="",
        stderr=(
            f"HOOK BLOCKED: policy violation reading {fake_win_path} and {fake_posix_path} "
            f"with token {fake_token}"
        ),
        changed_files=["src/config.py"],
    )
    assert res.captured is True
    assert res.causal_replay["failure_category"] == "hook_guard_block"
    assert res.root_cause_summary.strip()
    assert len(res.recommended_actions) >= 1

    bundle_dir = Path(res.bundle_dir)
    for filename in ("manifest.json", "failure_context.json", "causal_chain.json", "triage_summary.md"):
        text = (bundle_dir / filename).read_text(encoding="utf-8")
        assert "alice_test" not in text
        assert "dev_placeholder" not in text
        assert fake_token not in text


# ---------------------------------------------------------------------------
# 5. Capability ledger receipts for ALL 6 organs
# ---------------------------------------------------------------------------


def test_capability_ledger_records_all_six_organs_with_parent_links(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"

    run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/clean.py"],
        holdout_samples=_clean_holdout_samples(),
        ledger_path=ledger_path,
    )
    run_failure_immune_reflex(
        repo_root=tmp_path,
        failure_source="pytest",
        exit_code=1,
        stderr="AssertionError: boom",
        changed_files=["src/clean.py"],
        ledger_path=ledger_path,
    )

    events = _read_ledger(ledger_path)
    by_id = {ev["event_id"]: ev for ev in events}

    for organ in ALL_SIX_ORGANS:
        organ_events = [ev for ev in events if ev.get("capability_id") == organ]
        invoked = [ev for ev in organ_events if ev.get("state") == "invoked"]
        effective = [ev for ev in organ_events if ev.get("state") == "effective"]

        assert len(invoked) >= 1, f"Expected invoked >= 1 for {organ}"
        assert len(effective) > 0, f"Expected effective > 0 for {organ}"

        for ev in organ_events:
            assert ev.get("kind") == "octopus_reflex"
            assert ev.get("provenance") == "live_execution"

        invoked_ids = {ev["event_id"] for ev in invoked}
        for eff in effective:
            parent_id = eff.get("parent_event_id")
            assert parent_id in invoked_ids, (
                f"{organ} effective event missing valid parent_event_id link to invoked"
            )
            assert by_id[parent_id]["capability_id"] == organ


# ---------------------------------------------------------------------------
# 6. Frozen dataclass & to_dict() contract checks
# ---------------------------------------------------------------------------


def test_result_dataclasses_are_frozen_and_json_serializable(tmp_path: Path) -> None:
    proof_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/clean.py"],
        holdout_samples=_clean_holdout_samples(),
    )
    assert isinstance(proof_res, ProofReflexResult)
    with pytest.raises(FrozenInstanceError):
        proof_res.passed = False  # type: ignore[misc]

    proof_dict = proof_res.to_dict()
    expected_proof_keys = {
        "passed",
        "elapsed_ms",
        "conformal_gate",
        "holdout_gate",
        "eval_firewall",
        "proof_verifier",
        "proof_capsule",
        "capsule_path",
        "capsule_sha256",
        "failures",
        "ledger_events",
    }
    assert expected_proof_keys.issubset(proof_dict.keys())
    json.loads(json.dumps(proof_dict))

    immune_res = run_failure_immune_reflex(
        repo_root=tmp_path,
        failure_source="ci_check",
        exit_code=1,
        stderr="RuntimeError: simulated failure",
    )
    assert isinstance(immune_res, ImmuneReflexResult)
    with pytest.raises(FrozenInstanceError):
        immune_res.captured = False  # type: ignore[misc]

    immune_dict = immune_res.to_dict()
    expected_immune_keys = {
        "captured",
        "reproduced",
        "elapsed_ms",
        "replay_id",
        "bundle_dir",
        "bundle_sha256",
        "root_cause_summary",
        "recommended_actions",
        "causal_replay",
        "ledger_events",
    }
    assert expected_immune_keys.issubset(immune_dict.keys())
    json.loads(json.dumps(immune_dict))
