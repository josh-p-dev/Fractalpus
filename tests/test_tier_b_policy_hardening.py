"""Regression tests for Astra Round-2 Tier-B Policy hardening (B3A-01 through B3A-06).

Real-behavior tests with zero mock tautologies.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.tier_b_policy.approval_channel import (
    ApprovalDecision,
    ApprovalRequest,
    TierBApprovalBroker,
    TUIApprovalAdapter,
    VoiceApprovalAdapter,
)
from fractalpus.ghost_hands.tier_b_policy.audit_log import TierBAuditLog
from fractalpus.ghost_hands.tier_b_policy.policy_engine import (
    ActionClass,
    ActionContext,
    PolicyValidationError,
    TierBPolicyEngine,
    TierBPolicyRule,
)

# ---------------------------------------------------------------------------
# B3A-01: Empty policy JSON must NOT strip mandatory built-in protections
# ---------------------------------------------------------------------------


def test_b3a01_empty_policy_json_preserves_mandatory_protections(tmp_path: Path) -> None:
    policy_path = tmp_path / "empty_policy.json"
    policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")

    engine = TierBPolicyEngine.from_json_file(policy_path)
    broker = TierBApprovalBroker(default_adapter=None)  # fail-closed

    sensitive_cases = [
        ActionContext(target_label="Pay", description="Pay $99.00"),
        ActionContext(target_label="Sign in", description="Sign in to account"),
        ActionContext(target_label="CAPTCHA", description="Verify you are human"),
        ActionContext(target_label="Delete", description="Delete production database"),
    ]

    for ctx in sensitive_cases:
        evaluation = engine.evaluate(ctx)
        assert evaluation.requires_approval is True, f"Expected approval required for {ctx}"

        executed = False

        def _exec() -> str:
            nonlocal executed
            executed = True
            return "ran"

        receipt, result = engine.enforce_before_act(ctx, broker, execute_fn=_exec)
        assert receipt.allowed is False
        assert executed is False
        assert result is None


# ---------------------------------------------------------------------------
# B3A-02: destructive_delete in _NEVER_BYPASS_CLASSES + strict JSON booleans
# ---------------------------------------------------------------------------


def test_b3a02_destructive_delete_never_bypassed_and_string_bool_rejected(tmp_path: Path) -> None:
    # Direct rule construction rejects allow_auto_approve=True / require_approval=False
    with pytest.raises(PolicyValidationError):
        TierBPolicyRule(
            rule_id="bad-delete-auto",
            action_class=ActionClass.DESTRUCTIVE_DELETE,
            keywords=("delete",),
            allow_auto_approve=True,
        )

    with pytest.raises(PolicyValidationError):
        TierBPolicyRule(
            rule_id="bad-delete-noreq",
            action_class=ActionClass.DESTRUCTIVE_DELETE,
            keywords=("delete",),
            require_approval=False,
        )

    # JSON string "false" for allow_auto_approve must NOT coerce via bool("false") == True
    policy_path = tmp_path / "string_bool_policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "rule_id": "custom-delete",
                        "action_class": "destructive_delete",
                        "keywords": ["delete"],
                        "require_approval": True,
                        "allow_auto_approve": "false",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    engine = TierBPolicyEngine.from_json_file(policy_path)
    assert engine.is_healthy is False
    assert engine.load_error is not None

    ctx = ActionContext(
        action_class=ActionClass.DESTRUCTIVE_DELETE,
        description="Delete repository",
    )
    evaluation = engine.evaluate(ctx)
    assert evaluation.requires_approval is True
    assert evaluation.fail_closed is True


# ---------------------------------------------------------------------------
# B3A-03: Strict request-ID-bound, single-use responses on persistent ledgers
# ---------------------------------------------------------------------------


def test_b3a03_idless_response_cannot_authorize_tui_or_voice_requests(tmp_path: Path) -> None:
    ledger = tmp_path / "responses.jsonl"
    ledger.write_text(
        json.dumps({"decision": "approve"}) + "\napprove\n",
        encoding="utf-8",
    )

    tui_adapter = TUIApprovalAdapter(response_path=ledger, poll_interval_s=0.005)
    broker = TierBApprovalBroker(default_adapter=tui_adapter)

    req_a = ApprovalRequest(request_id="req-pay-A", action_class="payment")
    req_b = ApprovalRequest(request_id="req-pay-B", action_class="payment")

    receipt_a = broker.request_approval(req_a, timeout_s=0.05)
    receipt_b = broker.request_approval(req_b, timeout_s=0.05)
    assert receipt_a.allowed is False
    assert receipt_b.allowed is False

    voice_adapter = VoiceApprovalAdapter(response_path=ledger, poll_interval_s=0.005)
    voice_broker = TierBApprovalBroker(default_adapter=voice_adapter)

    req_v1 = ApprovalRequest(request_id="req-auth-1", action_class="auth_mfa_captcha")
    req_v2 = ApprovalRequest(request_id="req-auth-2", action_class="auth_mfa_captcha")
    rv1 = voice_broker.request_approval(req_v1, timeout_s=0.05)
    rv2 = voice_broker.request_approval(req_v2, timeout_s=0.05)
    assert rv1.allowed is False
    assert rv2.allowed is False


def test_b3a03_request_bound_response_is_single_use(tmp_path: Path) -> None:
    ledger = tmp_path / "bound_responses.jsonl"
    ledger.write_text(
        json.dumps({"request_id": "req-bound-1", "decision": "approve"}) + "\n",
        encoding="utf-8",
    )

    adapter1 = TUIApprovalAdapter(response_path=ledger, poll_interval_s=0.005)
    broker1 = TierBApprovalBroker(default_adapter=adapter1)
    r1 = broker1.request_approval(
        ApprovalRequest(request_id="req-bound-1", action_class="payment"),
        timeout_s=0.2,
    )
    assert r1.allowed is True
    assert r1.decision == "approve"

    # Replaying the same request_id on a fresh broker/adapter must fail closed
    adapter2 = TUIApprovalAdapter(response_path=ledger, poll_interval_s=0.005)
    broker2 = TierBApprovalBroker(default_adapter=adapter2)
    r2 = broker2.request_approval(
        ApprovalRequest(request_id="req-bound-1", action_class="payment"),
        timeout_s=0.05,
    )
    assert r2.allowed is False

    # A different request_id cannot reuse req-bound-1's decision
    r3 = broker2.request_approval(
        ApprovalRequest(request_id="req-bound-2", action_class="payment"),
        timeout_s=0.05,
    )
    assert r3.allowed is False


# ---------------------------------------------------------------------------
# B3A-04: Expired approval past deadline is rejected fail-closed
# ---------------------------------------------------------------------------


class _SlowAffirmativeAdapter:
    """Adapter that returns an affirmative decision after sleeping past the deadline."""

    channel = "tui"

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    def request_decision(self, request: ApprovalRequest, *, timeout_s: float = 2.0) -> ApprovalDecision:
        time.sleep(self._delay_s)
        return ApprovalDecision(
            request_id=request.request_id,
            decision="approve",
            channel="tui",
            raw_input="approve",
        )


def test_b3a04_expired_approval_past_deadline_is_rejected() -> None:
    broker = TierBApprovalBroker(default_adapter=_SlowAffirmativeAdapter(delay_s=0.06))
    req = ApprovalRequest(request_id="req-expired-1", action_class="payment")
    receipt = broker.request_approval(req, timeout_s=0.015)

    assert receipt.allowed is False
    assert receipt.decision == "abort"
    assert receipt.channel == "timeout"
    assert receipt.reason == "fail_closed_timeout"


# ---------------------------------------------------------------------------
# B3A-05: Concurrent independent TierBAuditLog writers preserve hash chain
# ---------------------------------------------------------------------------


def test_b3a05_concurrent_independent_audit_writers_preserve_valid_chain(tmp_path: Path) -> None:
    audit_path = tmp_path / "concurrent_audit.jsonl"
    num_threads = 6
    writes_per_thread = 10
    errors: list[BaseException] = []
    barrier = threading.Barrier(num_threads)

    def _worker(tid: int) -> None:
        try:
            # Independent TierBAuditLog instance per thread targeting the same path
            log = TierBAuditLog(audit_path)
            barrier.wait()
            for i in range(writes_per_thread):
                log.append(
                    {
                        "receipt_id": f"tbr-{tid}-{i}",
                        "request_id": f"req-{tid}-{i}",
                        "action_class": "payment",
                        "channel": "tui",
                        "decision": "approve",
                        "allowed": True,
                    }
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(t,)) for t in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Concurrent writer errors: {errors}"
    verifier = TierBAuditLog(audit_path)
    entries = verifier.read_all()
    assert len(entries) == num_threads * writes_per_thread
    chain_ok, chain_errors = verifier.verify_chain()
    assert chain_ok is True, f"Hash chain forked: {chain_errors}"
    assert chain_errors == []


# ---------------------------------------------------------------------------
# B3A-06: CLI fails closed with non-zero exit when policy file is broken/absent
# ---------------------------------------------------------------------------


def test_b3a06_cli_status_and_evaluate_fail_closed_on_broken_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_policy = tmp_path / "does_not_exist.json"
    absent_audit = tmp_path / "absent_audit.jsonl"

    # status --json
    rc = cli_main(
        [
            "gh-policy",
            "status",
            "--policy-file",
            str(missing_policy),
            "--audit-log",
            str(absent_audit),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc != 0
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["policy_ok"] is False
    assert payload["policy_error"]

    # status text mode
    rc_text = cli_main(
        [
            "gh-policy",
            "status",
            "--policy-file",
            str(missing_policy),
            "--audit-log",
            str(absent_audit),
        ]
    )
    out_text = capsys.readouterr().out
    assert rc_text != 0
    assert "status=FAIL" in out_text

    # evaluate --json on corrupt policy file
    corrupt_policy = tmp_path / "corrupt.json"
    corrupt_policy.write_text("{not valid json", encoding="utf-8")
    rc_eval = cli_main(
        [
            "gh-policy",
            "evaluate",
            "--policy-file",
            str(corrupt_policy),
            "--description",
            "Pay $10",
            "--json",
        ]
    )
    out_eval = capsys.readouterr().out
    assert rc_eval != 0
    eval_payload = json.loads(out_eval)
    assert eval_payload["ok"] is False
    assert eval_payload["policy_ok"] is False
    assert eval_payload["evaluation"]["fail_closed"] is True
    assert eval_payload["evaluation"]["requires_approval"] is True
