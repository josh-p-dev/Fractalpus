"""Behavioral fail-closed tests for autopilot CI triage v2 and merge train v2."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    _check_status_token,
    _is_accepted_dispatch_entry,
    _is_zero_step_or_billing_failure,
    classify_failure,
)
from fractalpus.autopilot.merge_train_v2 import (
    _classify_status_check,
    _exact_sha_matches,
    _has_verified_invariant_ci_checks,
    _is_executed_success_check,
    has_verified_local_and_peer_review_receipt,
)


class TestCheckStatusTokenFailClosed:
    def test_normalizes_whitespace_and_case(self) -> None:
        assert _check_status_token({"conclusion": "  failure "}) == "FAILURE"
        assert _check_status_token({"state": " success "}) == "SUCCESS"
        assert _check_status_token({"status": " in_progress "}) == "IN_PROGRESS"

    def test_malformed_inputs_return_empty(self) -> None:
        assert _check_status_token(None) == ""
        assert _check_status_token("FAILURE") == ""
        assert _check_status_token(42) == ""
        assert _check_status_token({}) == ""


class TestAcceptedDispatchEntryFailClosed:
    def test_rejects_empty_and_malformed_entries(self) -> None:
        assert _is_accepted_dispatch_entry({}) is False
        assert _is_accepted_dispatch_entry(None) is False
        assert _is_accepted_dispatch_entry("ok") is False
        assert _is_accepted_dispatch_entry({"pr_number": 123}) is False

    def test_rejects_non_zero_bool_or_unaccepted(self) -> None:
        assert _is_accepted_dispatch_entry({"returncode": 1}) is False
        assert _is_accepted_dispatch_entry({"returncode": False}) is False
        assert _is_accepted_dispatch_entry({"returncode": 0, "launch_accepted": False}) is False
        assert _is_accepted_dispatch_entry({"returncode": 0, "launch_accepted": None}) is False
        assert _is_accepted_dispatch_entry({"returncode": 0, "launch_accepted": "true"}) is False

    def test_accepts_explicit_success(self) -> None:
        assert _is_accepted_dispatch_entry({"returncode": 0, "launch_accepted": True}) is True
        assert _is_accepted_dispatch_entry({"returncode": 0}) is True


class TestClassifyFailureHardening:
    def test_billing_and_zero_step_short_circuit(self) -> None:
        assert _is_zero_step_or_billing_failure("recent account payments have failed") is True
        assert _is_zero_step_or_billing_failure("", check={"runner_id": 0}) is True
        assert _is_zero_step_or_billing_failure("", check={"steps": []}) is True
        assert _is_zero_step_or_billing_failure(None, check_name=None) is False  # type: ignore[arg-type]

        res = classify_failure(
            "Recent account payments have failed or your spending limit needs to be increased.",
            check_name="ci",
            use_jev=False,
        )
        assert res["classification"] == "EXTERNAL_INFRA_BLOCK"
        assert res["spawn_sniper"] is False
        assert res["family"] == "infra_billing_or_quota"

    def test_timed_out_without_log_classified_fail_closed(self) -> None:
        res = classify_failure(
            "   ",
            check_name="pytest",
            use_jev=False,
            check={"conclusion": "TIMED_OUT"},
        )
        assert res["family"] == "infra_flake"
        assert res["deterministic_category"] == "infra_flake"
        assert res["missing_log"] is True
        assert res["spawn_sniper"] is True

    def test_unknown_empty_or_malformed_never_returns_green(self) -> None:
        for log_val, name_val in [("", ""), ("   ", "mystery"), (None, None)]:
            res = classify_failure(log_val, check_name=name_val, use_jev=False)  # type: ignore[arg-type]
            assert res["spawn_sniper"] is True
            assert res["classification"] not in {"SUCCESS", "GREEN", "PASS"}

    def test_valid_failure_categories(self) -> None:
        assert classify_failure("E501 line too long (ruff)", use_jev=False)["deterministic_category"] == "lint"
        assert classify_failure("mypy: error: incompatible types", use_jev=False)["deterministic_category"] == "type"
        assert classify_failure("ModuleNotFoundError: No module named 'foo'", use_jev=False)["deterministic_category"] == "import"
        assert classify_failure("CONFLICT (content): merge conflict", use_jev=False)["deterministic_category"] == "merge_conflict"
        assert classify_failure("502 Bad Gateway", use_jev=False)["deterministic_category"] == "infra_flake"


class TestCITriageIncidentResolutionNoSilentGreen:
    def test_malformed_check_entry_does_not_resolve_as_green(self, tmp_path: Path) -> None:
        state_path = tmp_path / "state.json"
        events_path = tmp_path / "events.jsonl"
        state_path.write_text(
            json.dumps(
                {
                    "dispatched": {},
                    "open_incidents": {
                        "101": {
                            "pr_number": 101,
                            "first_failed_ts": 10.0,
                            "first_head_sha": "abc123def456",
                            "deterministic_category": "test_regression",
                            "family": "isolated_test_failure",
                            "check_name": "pytest",
                        }
                    },
                    "mttg_history": [],
                    "infra_alerts": {},
                }
            ),
            encoding="utf-8",
        )

        prs_payload = [
            {
                "number": 101,
                "headRefName": "feat/x",
                "headRefOid": "abc123def456",
                "statusCheckRollup": [{"conclusion": "SUCCESS"}, "malformed-entry"],
            }
        ]

        def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs_payload), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        triage = CITriageSniperV2(
            repo_root=tmp_path,
            state_path=state_path,
            events_path=events_path,
            use_jev=False,
            subprocess_runner=runner,
            clock=lambda: 20.0,
        )
        result = triage.run_once()
        assert result["ok"] is True
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        # Incident MUST remain open because statusCheckRollup contains a malformed entry.
        assert "101" in saved["open_incidents"]
        assert saved["mttg_history"] == []


class TestMergeTrainV2FailClosed:
    def test_is_executed_success_check_strict(self) -> None:
        assert _is_executed_success_check({"status": "COMPLETED", "conclusion": "SUCCESS"}) is True
        assert _is_executed_success_check({"status": "COMPLETED", "conclusion": " success "}) is True
        assert _is_executed_success_check({"state": "SUCCESS"}) is True
        assert _is_executed_success_check({"status": "COMPLETED", "conclusion": "SKIPPED"}) is False
        assert _is_executed_success_check({"status": "COMPLETED", "conclusion": "NEUTRAL"}) is False
        assert _is_executed_success_check({"status": "IN_PROGRESS", "conclusion": "SUCCESS"}) is False
        assert _is_executed_success_check(None) is False
        assert _is_executed_success_check("SUCCESS") is False

    def test_classify_status_check_fail_closed(self) -> None:
        assert _classify_status_check({"status": "COMPLETED", "conclusion": "SUCCESS"}) == "green"
        assert _classify_status_check({"status": "COMPLETED", "conclusion": "SKIPPED"}) == "green"
        assert _classify_status_check({"status": "COMPLETED", "conclusion": ""}) == "failed"
        assert _classify_status_check({"status": "IN_PROGRESS", "conclusion": ""}) == "pending"
        assert _classify_status_check({"state": "PENDING"}) == "pending"
        assert _classify_status_check({"state": "UNKNOWN_STATE"}) == "failed"
        assert _classify_status_check(None) == "failed"
        assert _classify_status_check("bad") == "failed"

    def test_has_verified_invariant_ci_checks(self) -> None:
        assert _has_verified_invariant_ci_checks([], ["fractalpus/a.py"]) is False
        assert (
            _has_verified_invariant_ci_checks(
                [{"name": "pytest", "status": "COMPLETED", "conclusion": "SKIPPED"}],
                ["fractalpus/a.py"],
            )
            is False
        )
        assert (
            _has_verified_invariant_ci_checks(
                [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                ["fractalpus/a.py"],
            )
            is True
        )

    def test_exact_sha_matching_and_missing_receipts(self, tmp_path: Path) -> None:
        assert _exact_sha_matches("abc1234", "abc1234") is True
        assert _exact_sha_matches("abc1234", "ABC1234") is True
        assert _exact_sha_matches("abc1234", "abc123456789") is False
        assert _exact_sha_matches("", "abc1234") is False

        ok, details = has_verified_local_and_peer_review_receipt(
            {"number": 9, "headRefOid": "deadbeef1234"},
            repo_dir=tmp_path,
        )
        assert ok is False
        assert details["local_verified"] is False
        assert details["peer_review_verified"] is False

        ok_missing_sha, details_missing_sha = has_verified_local_and_peer_review_receipt(
            {"number": 9, "headRefOid": ""},
            repo_dir=tmp_path,
        )
        assert ok_missing_sha is False
        assert details_missing_sha["reason"] == "missing_head_sha"

    def test_valid_inline_receipts_for_exact_sha(self) -> None:
        pr: dict[str, Any] = {
            "number": 10,
            "headRefOid": "abcdef123456",
            "local_verification_receipt": {"head_sha": "abcdef123456", "passed": True},
            "peer_review_receipt": {"head_sha": "abcdef123456", "verdict": "approved"},
        }
        ok, details = has_verified_local_and_peer_review_receipt(pr)
        assert ok is True
        assert details["local_verified"] is True
        assert details["peer_review_verified"] is True

        # Mismatched SHA must NOT pass.
        pr_stale = dict(pr)
        pr_stale["headRefOid"] = "999999999999"
        ok_stale, _ = has_verified_local_and_peer_review_receipt(pr_stale)
        assert ok_stale is False
