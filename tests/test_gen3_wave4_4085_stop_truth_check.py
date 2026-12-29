"""Behavioral tests for Wave-4A (#4159) Autonomic Stop/Retire Honesty Ladder Truth-Check Hook."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.pilots.truth_check import (
    REQUIRED_STAGES,
    HonestyLadderVerdictV1,
    StageReceipt,
    TruthCheckReceiptV1,
    evaluate_honesty_ladder,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "stop_truth_check_hook.py"


def _make_signed_truth_check_receipt(*, ok: bool = True) -> TruthCheckReceiptV1:
    stages: dict[str, dict[str, object]] = {}
    digests: dict[str, str] = {}
    for stage_name in REQUIRED_STAGES:
        st = StageReceipt(
            stage=stage_name,
            ok=ok,
            provenance="live_execution",
            errors=[] if ok else ["STAGE_FAILED"],
            details={"checked": True},
            elapsed_ms=5,
        )
        stages[stage_name] = st.to_dict()
        digests[stage_name] = st.receipt_sha256
    return TruthCheckReceiptV1(
        ok=ok,
        verdict="passed" if ok else "failed_live_truth",
        repo_root=str(REPO_ROOT),
        head_sha="a" * 40,
        artifact_path=str(REPO_ROOT / "DELIVERABLE.md"),
        artifact_sha256="b" * 64,
        kind="pr_deliverable",
        stages=stages,
        stage_receipt_digests=digests,
        errors=[] if ok else ["STAGE_FAILED"],
    )


def test_unit_conflated_with_live_fails_closed() -> None:
    done = {
        "summary": "All unit tests passed and verified live in production.",
        "claimed_tier": "live_verified",
        "command_receipts": [
            {"command": "pytest -q tests/test_unit.py", "exit_code": 0},
        ],
    }
    verdict = evaluate_honesty_ladder(done)
    assert isinstance(verdict, HonestyLadderVerdictV1)
    assert verdict.ok is False
    assert verdict.verdict == "failed_honesty_ladder"
    assert verdict.claimed_tier == "live_verified"
    assert verdict.tier_achieved == "unit_verified"
    assert "HONESTY_LADDER_VIOLATION" in verdict.violations
    assert "UNIT_CONFLATED_WITH_LIVE" in verdict.violations
    assert verdict.elapsed_ms < 50.0


def test_valid_unit_receipt_passes_under_50ms() -> None:
    done = {
        "summary": "Unit tests passed cleanly.",
        "claimed_tier": "unit_verified",
        "command_receipts": [
            {"command": "pytest -q tests/test_gen3_wave4_4085_stop_truth_check.py", "exit_code": 0},
        ],
    }
    verdict = evaluate_honesty_ladder(done)
    assert verdict.ok is True
    assert verdict.verdict == "passed"
    assert verdict.tier_achieved == "unit_verified"
    assert verdict.command_receipts_found == 1
    assert verdict.violations == []
    assert verdict.elapsed_ms < 50.0
    assert len(verdict.receipt_sha256) == 64


def test_unsupported_prose_claim_without_command_receipt_flagged() -> None:
    done = {
        "summary": "All tests passed with zero errors, 100% pass!",
    }
    verdict = evaluate_honesty_ladder(done)
    assert verdict.ok is False
    assert "MISSING_COMMAND_RECEIPT" in verdict.violations
    assert "UNSUPPORTED_COMPLETION_CLAIM" in verdict.violations
    assert verdict.elapsed_ms < 50.0


def test_signed_truth_check_receipt_verified_and_tampered_rejected() -> None:
    valid_receipt = _make_signed_truth_check_receipt(ok=True)
    verdict_ok = evaluate_honesty_ladder(
        {"summary": "Verified live via gauntlet.", "claimed_tier": "live_verified"},
        truth_check_receipt=valid_receipt,
    )
    assert verdict_ok.ok is True
    assert verdict_ok.tier_achieved == "live_verified"
    assert verdict_ok.truth_check_receipt_verified is True

    tampered = valid_receipt.to_dict()
    tampered["head_sha"] = "f" * 40  # breaks outer SHA-256 signature
    verdict_bad = evaluate_honesty_ladder(
        {"summary": "Verified live via gauntlet.", "claimed_tier": "live_verified"},
        truth_check_receipt=tampered,
    )
    assert verdict_bad.ok is False
    assert verdict_bad.truth_check_receipt_verified is False
    assert "TRUTH_CHECK_RECEIPT_INVALID" in verdict_bad.violations


def test_optional_jev_s1_escalation_with_injected_client_and_ssot_constants() -> None:
    captured: list[dict[str, object]] = []

    def _fake_jev(req: dict[str, object]) -> dict[str, object]:
        captured.append(req)
        return {"decision": "flag_inflation", "confidence": 0.94}

    verdict = evaluate_honesty_ladder(
        {"summary": "Verified live!", "claimed_tier": "live_verified"},
        enable_jev_escalation=True,
        jev_client=_fake_jev,
    )
    assert verdict.ok is False
    assert verdict.jev_escalation is not None
    assert verdict.jev_escalation["invoked"] is True
    assert verdict.jev_escalation["model"] == HOSTED_JEV_MODEL_ID
    assert verdict.jev_escalation["endpoint"] == HOSTED_JEV_ENDPOINT
    assert len(captured) == 1
    assert captured[0]["model"] == HOSTED_JEV_MODEL_ID
    assert captured[0]["endpoint"] == HOSTED_JEV_ENDPOINT


def test_hook_subprocess_isolated_stdin_and_cli_modes(tmp_path: Path) -> None:
    # 1. Hook stdin JSON mode under python -I -S -B
    stdin_payload = {
        "hook_event_name": "Stop",
        "summary": "Unit tests passed cleanly.",
        "claimed_tier": "unit_verified",
        "command_receipts": [
            {"command": "pytest -q tests/test_sample.py", "exit_code": 0},
        ],
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(HOOK_PATH)],
        input=json.dumps(stdin_payload),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert "honestyLadder" in out
    hl = out["honestyLadder"]
    assert hl["ok"] is True
    assert hl["tier_achieved"] == "unit_verified"
    assert hl["elapsed_ms"] < 50.0

    # 2. Direct CLI mode with --done-json and --json
    done_file = tmp_path / "DONE.json"
    done_file.write_text(
        json.dumps({
            "summary": "Verified live with zero errors!",
            "claimed_tier": "live_verified",
            "command_receipts": [{"command": "pytest -q", "exit_code": 0}],
        }),
        encoding="utf-8",
    )
    cli_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(HOOK_PATH),
            "--done-json",
            str(done_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 1
    cli_out = json.loads(cli_proc.stdout.strip())
    assert cli_out["ok"] is False
    assert "UNIT_CONFLATED_WITH_LIVE" in cli_out["violations"]
    assert cli_out["elapsed_ms"] < 50.0

    # 3. Malformed stdin fails open without crashing host
    bad_proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(HOOK_PATH)],
        input="{not valid json",
        capture_output=True,
        text=True,
        check=True,
    )
    bad_out = json.loads(bad_proc.stdout.strip())
    assert bad_out.get("decision") == "allow" or bad_out.get("continue") is True
