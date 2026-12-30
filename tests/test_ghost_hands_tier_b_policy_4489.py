"""Behavioral and latency tests for the CUL Tier-B Policy Engine (#4489)."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.tier_b_policy import (
    ActionClass,
    ActionContext,
    ApprovalRequest,
    AuditLogError,
    PolicyValidationError,
    TierBApprovalBroker,
    TierBAuditLog,
    TierBPolicyEngine,
    TierBPolicyReceiptV1,
    TierBPolicyRule,
    TUIApprovalAdapter,
    VoiceApprovalAdapter,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

SENSITIVE_CONTEXTS: list[tuple[ActionClass, ActionContext]] = [
    (
        ActionClass.PAYMENT,
        ActionContext(
            url="https://checkout.stripe.com/pay/cs_test_123",
            element_role="button",
            description="Pay now $49.00",
        ),
    ),
    (
        ActionClass.EXTERNAL_POST_SEND,
        ActionContext(
            url="https://x.com/compose/post",
            element_role="button",
            description="Post public tweet",
        ),
    ),
    (
        ActionClass.AUTH_MFA_CAPTCHA,
        ActionContext(
            url="https://accounts.example.com/challenge/recaptcha",
            element_role="checkbox",
            description="Verify you are human",
        ),
    ),
    (
        ActionClass.DESTRUCTIVE_DELETE,
        ActionContext(
            url="https://github.com/org/repo/settings",
            element_role="button",
            description="Delete repository permanently",
        ),
    ),
    (
        ActionClass.SYSTEM_ADMIN,
        ActionContext(
            app_title="Windows PowerShell (Administrator)",
            element_role="window",
            description="Run sudo chmod 777 /etc/config",
        ),
    ),
]


def _make_request(
    request_id: str = "req-test-1",
    action_class: str = "payment",
) -> ApprovalRequest:
    return ApprovalRequest(
        request_id=request_id,
        action_class=action_class,
        matched_rules=("rule-test",),
        risk_level="high",
        summary=f"Approval needed for {action_class}",
        action_context={"url": "https://checkout.stripe.com/pay"},
        created_at_utc="2026-12-30T00:00:00Z",
    )


class _BrokenAdapter:
    """Adapter stub that simulates a broken IPC channel."""

    channel = "tui"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def request_decision(
        self, request: ApprovalRequest, *, timeout_s: float = 2.0
    ) -> Any:
        raise self._exc


# ---------------------------------------------------------------------------
# 1. Interception before execution across ALL 5 sensitive action classes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action_class,ctx", SENSITIVE_CONTEXTS)
def test_enforce_before_act_approve_runs_once(
    tmp_path: Path, action_class: ActionClass, ctx: ActionContext
) -> None:
    engine = TierBPolicyEngine()
    audit_log = TierBAuditLog(tmp_path / "audit.jsonl")
    q: queue.Queue[str] = queue.Queue()
    q.put("approve")
    broker = TierBApprovalBroker(
        TUIApprovalAdapter(response_queue=q), audit_log=audit_log
    )

    calls: list[str] = []

    def _exec() -> str:
        calls.append(action_class.value)
        return "executed"

    receipt, result = engine.enforce_before_act(
        ctx, broker, audit_log, execute_fn=_exec
    )

    assert receipt.schema_version == "tier_b_policy_receipt.v1"
    assert receipt.action_class == action_class.value
    assert receipt.decision == "approve"
    assert receipt.allowed is True
    assert result == "executed"
    assert calls == [action_class.value]
    # No duplicate audit entries when broker and enforce_before_act share audit_log.
    assert len(audit_log.read_all()) == 1


@pytest.mark.parametrize("action_class,ctx", SENSITIVE_CONTEXTS)
@pytest.mark.parametrize("decision", ["reject", "take_control"])
def test_enforce_before_act_blocks_non_approve_decisions(
    tmp_path: Path,
    action_class: ActionClass,
    ctx: ActionContext,
    decision: str,
) -> None:
    engine = TierBPolicyEngine()
    audit_log = TierBAuditLog(tmp_path / "audit.jsonl")
    q: queue.Queue[str] = queue.Queue()
    q.put(decision)
    broker = TierBApprovalBroker(
        TUIApprovalAdapter(response_queue=q), audit_log=audit_log
    )

    calls: list[str] = []

    receipt, result = engine.enforce_before_act(
        ctx,
        broker,
        audit_log,
        execute_fn=lambda: calls.append("must_not_run"),
    )

    assert receipt.action_class == action_class.value
    assert receipt.decision == decision
    assert receipt.allowed is False
    assert result is None
    assert calls == []


@pytest.mark.parametrize("action_class,ctx", SENSITIVE_CONTEXTS)
def test_enforce_before_act_blocks_on_timeout(
    tmp_path: Path, action_class: ActionClass, ctx: ActionContext
) -> None:
    engine = TierBPolicyEngine()
    audit_log = TierBAuditLog(tmp_path / "audit.jsonl")
    empty_q: queue.Queue[str] = queue.Queue()
    broker = TierBApprovalBroker(
        TUIApprovalAdapter(response_queue=empty_q), audit_log=audit_log
    )

    calls: list[str] = []

    receipt, result = engine.enforce_before_act(
        ctx,
        broker,
        audit_log,
        execute_fn=lambda: calls.append("must_not_run"),
        timeout_s=0.1,
    )

    assert receipt.action_class == action_class.value
    assert receipt.allowed is False
    assert receipt.decision == "abort"
    assert receipt.channel == "timeout"
    assert receipt.reason == "fail_closed_timeout"
    assert result is None
    assert calls == []


def test_tier_a_non_sensitive_action_passes_through(tmp_path: Path) -> None:
    engine = TierBPolicyEngine()
    audit_log = TierBAuditLog(tmp_path / "audit.jsonl")
    broker = TierBApprovalBroker(audit_log=audit_log)
    ctx = ActionContext(
        url="https://docs.python.org/3/library/index.html",
        element_role="link",
        description="Open stdlib documentation",
    )

    calls: list[str] = []
    receipt, result = engine.enforce_before_act(
        ctx,
        broker,
        audit_log,
        execute_fn=lambda: (calls.append("ok") or "doc-opened"),
    )

    assert receipt.allowed is True
    assert receipt.channel == "policy"
    assert receipt.decision == "approve"
    assert result == "doc-opened"
    assert calls == ["ok"]


# ---------------------------------------------------------------------------
# 2. Matching & secret sanitization
# ---------------------------------------------------------------------------


def test_rule_matching_glob_regex_domain_title_role_keyword() -> None:
    rules = (
        TierBPolicyRule(
            rule_id="r-glob",
            action_class=ActionClass.PAYMENT,
            url_patterns=("*://billing.example.org/*",),
        ),
        TierBPolicyRule(
            rule_id="r-regex",
            action_class=ActionClass.EXTERNAL_POST_SEND,
            url_patterns=(r"re:^https://forum\.example\.org/posts/\d+/publish$",),
        ),
        TierBPolicyRule(
            rule_id="r-domain",
            action_class=ActionClass.PAYMENT,
            url_patterns=("domain:stripe.com", "*.paypal.com"),
        ),
        TierBPolicyRule(
            rule_id="r-app-role-kw",
            action_class=ActionClass.DESTRUCTIVE_DELETE,
            app_titles=("Database Console",),
            element_roles=("button",),
            keywords=("truncate",),
        ),
    )
    engine = TierBPolicyEngine.from_rules(rules)

    ev_glob = engine.evaluate(ActionContext(url="https://billing.example.org/invoice"))
    assert ev_glob.requires_approval is True
    assert "r-glob" in ev_glob.matched_rules

    ev_regex = engine.evaluate(
        ActionContext(url="https://forum.example.org/posts/42/publish")
    )
    assert ev_regex.requires_approval is True
    assert "r-regex" in ev_regex.matched_rules

    ev_domain = engine.evaluate(ActionContext(url="https://checkout.stripe.com/pay"))
    assert ev_domain.requires_approval is True
    assert "r-domain" in ev_domain.matched_rules

    ev_subdomain = engine.evaluate(ActionContext(url="https://www.paypal.com/checkout"))
    assert ev_subdomain.requires_approval is True
    assert "r-domain" in ev_subdomain.matched_rules

    ev_app = engine.evaluate(
        ActionContext(
            app_title="Database Console - Prod",
            element_role="button",
            description="Truncate users table",
        )
    )
    assert ev_app.requires_approval is True
    assert "r-app-role-kw" in ev_app.matched_rules


def test_secret_sanitization_in_context_receipt_and_audit_log(tmp_path: Path) -> None:
    raw_password = "SuperSecretPassword!99"
    raw_token = "tok_live_9988776655"
    raw_api_key = "ak_secret_1234567890"
    raw_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc123.sig456"
    raw_sk = "sk-" + "proj-1234567890abcdef1234567890abcdef"
    raw_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    raw_card = "4111-1111-1111-1111"
    raw_cvv = "987"
    raw_ssn = "123-45-6789"
    raw_privkey = "-----BEGIN " + "PRIVATE KEY-----MIIE..."

    ctx = ActionContext(
        url="https://checkout.stripe.com/pay",
        element_role="button",
        description=f"Pay with {raw_bearer} and {raw_sk} and {raw_jwt}",
        metadata={
            "password": raw_password,
            "token": raw_token,
            "api_key": raw_api_key,
            "authorization": raw_bearer,
            "card": raw_card,
            "cvv": raw_cvv,
            "ssn": raw_ssn,
            "private_key": raw_privkey,
            "nested": {"note": f"key={raw_sk}", "items": [raw_jwt]},
        },
    )

    sanitized = ctx.sanitized_dict()
    sanitized_json = json.dumps(sanitized)

    audit_path = tmp_path / "audit.jsonl"
    audit_log = TierBAuditLog(audit_path)
    q: queue.Queue[str] = queue.Queue()
    q.put("approve")
    broker = TierBApprovalBroker(
        TUIApprovalAdapter(response_queue=q), audit_log=audit_log
    )
    engine = TierBPolicyEngine()
    receipt, _ = engine.enforce_before_act(ctx, broker, audit_log)
    receipt_json = json.dumps(receipt.to_dict())
    audit_text = audit_path.read_text(encoding="utf-8")

    secrets = [
        raw_password,
        raw_token,
        raw_api_key,
        raw_sk,
        raw_jwt,
        raw_card,
        raw_cvv,
        raw_ssn,
        raw_privkey,
    ]
    for secret in secrets:
        assert secret not in sanitized_json
        assert secret not in receipt_json
        assert secret not in audit_text


# ---------------------------------------------------------------------------
# 3. <2s interactive approve / reject / take_control flows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("decision", ["approve", "reject", "take_control"])
def test_tui_adapter_jsonl_file_ipc_under_2s(tmp_path: Path, decision: str) -> None:
    resp_path = tmp_path / "tui_responses.jsonl"
    req_path = tmp_path / "tui_requests.jsonl"
    req = _make_request(request_id=f"req-ipc-{decision}")

    def _writer() -> None:
        time.sleep(0.02)
        payload = {"request_id": req.request_id, "decision": decision}
        resp_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    t = threading.Thread(target=_writer, daemon=True)
    t.start()

    adapter = TUIApprovalAdapter(
        response_path=resp_path, request_path=req_path, poll_interval_s=0.005
    )
    broker = TierBApprovalBroker(adapter)

    t0 = time.monotonic()
    receipt = broker.request_approval(req, timeout_s=2.0)
    elapsed = time.monotonic() - t0
    t.join(timeout=1.0)

    assert receipt.schema_version == "tier_b_policy_receipt.v1"
    assert receipt.channel == "tui"
    assert receipt.decision == decision
    assert receipt.allowed is (decision == "approve")
    assert receipt.latency_ms < 2000
    assert elapsed < 2.0


@pytest.mark.parametrize("decision", ["approve", "reject", "take_control"])
def test_tui_adapter_queue_and_stdin_under_2s(decision: str) -> None:
    req = _make_request(request_id=f"req-q-{decision}")
    q: queue.Queue[dict[str, str]] = queue.Queue()
    q.put({"request_id": req.request_id, "decision": decision})

    broker_q = TierBApprovalBroker(TUIApprovalAdapter(response_queue=q))
    t0 = time.monotonic()
    r_q = broker_q.request_approval(req, timeout_s=2.0)
    elapsed_q = time.monotonic() - t0

    assert r_q.decision == decision
    assert r_q.allowed is (decision == "approve")
    assert r_q.latency_ms < 2000
    assert elapsed_q < 2.0

    stream = io.StringIO(
        json.dumps({"request_id": req.request_id, "decision": decision}) + "\n"
    )
    broker_s = TierBApprovalBroker(TUIApprovalAdapter(stdin_stream=stream))
    t0 = time.monotonic()
    r_s = broker_s.request_approval(req, timeout_s=2.0)
    elapsed_s = time.monotonic() - t0

    assert r_s.decision == decision
    assert r_s.allowed is (decision == "approve")
    assert r_s.latency_ms < 2000
    assert elapsed_s < 2.0


@pytest.mark.parametrize(
    "utterance,expected",
    [
        ("approve", "approve"),
        ("yes approve", "approve"),
        ("reject", "reject"),
        ("stop", "reject"),
        ("take control", "take_control"),
        ("hand over", "take_control"),
    ],
)
def test_voice_adapter_unambiguous_commands_under_2s(
    utterance: str, expected: str
) -> None:
    req = _make_request(request_id="req-voice-1")
    broker = TierBApprovalBroker(VoiceApprovalAdapter(utterance=utterance))

    t0 = time.monotonic()
    receipt = broker.request_approval(req, timeout_s=2.0)
    elapsed = time.monotonic() - t0

    assert receipt.schema_version == "tier_b_policy_receipt.v1"
    assert receipt.channel == "voice"
    assert receipt.decision == expected
    assert receipt.allowed is (expected == "approve")
    assert receipt.latency_ms < 2000
    assert elapsed < 2.0


# ---------------------------------------------------------------------------
# 4. Fail-closed guarantees
# ---------------------------------------------------------------------------


def test_fail_closed_eof_oserror_malformed_unknown_mismatch() -> None:
    req = _make_request(request_id="req-fc-1")

    # Empty EOF stdin
    r_eof = TierBApprovalBroker(TUIApprovalAdapter(stdin_stream=io.StringIO(""))).request_approval(
        req, timeout_s=0.5
    )
    assert (r_eof.allowed, r_eof.decision, r_eof.channel) == (False, "abort", "error")

    # BrokenPipeError / OSError
    r_err = TierBApprovalBroker(_BrokenAdapter(BrokenPipeError("pipe closed"))).request_approval(
        req, timeout_s=0.5
    )
    assert (r_err.allowed, r_err.decision, r_err.channel) == (False, "abort", "error")

    # Malformed JSON
    r_bad_json = TierBApprovalBroker(
        TUIApprovalAdapter(stdin_stream=io.StringIO("{not valid json\n"))
    ).request_approval(req, timeout_s=0.5)
    assert (r_bad_json.allowed, r_bad_json.decision, r_bad_json.channel) == (
        False,
        "abort",
        "error",
    )

    # Unknown decision
    r_unknown = TierBApprovalBroker(
        TUIApprovalAdapter(
            stdin_stream=io.StringIO(
                json.dumps({"request_id": req.request_id, "decision": "maybe"}) + "\n"
            )
        )
    ).request_approval(req, timeout_s=0.5)
    assert (r_unknown.allowed, r_unknown.decision, r_unknown.channel) == (
        False,
        "abort",
        "error",
    )

    # Mismatched request_id
    r_mismatch = TierBApprovalBroker(
        TUIApprovalAdapter(
            stdin_stream=io.StringIO(
                json.dumps({"request_id": "wrong-id", "decision": "approve"}) + "\n"
            )
        )
    ).request_approval(req, timeout_s=0.5)
    assert (r_mismatch.allowed, r_mismatch.decision, r_mismatch.channel) == (
        False,
        "abort",
        "error",
    )


@pytest.mark.parametrize(
    "utterance",
    [
        "approve wait no stop",
        "maybe approve",
        "",
        "should I approve?",
        "uh not sure",
    ],
)
def test_fail_closed_ambiguous_voice_utterances(utterance: str) -> None:
    req = _make_request(request_id="req-ambig-1")
    receipt = TierBApprovalBroker(VoiceApprovalAdapter(utterance=utterance)).request_approval(
        req, timeout_s=0.5
    )

    assert receipt.allowed is False
    assert receipt.decision == "abort"
    assert receipt.channel == "voice"
    assert receipt.reason == "fail_closed_ambiguous"


@pytest.mark.parametrize("action_class", [ActionClass.PAYMENT, ActionClass.AUTH_MFA_CAPTCHA])
def test_zero_captcha_or_payment_bypass_rules(action_class: ActionClass) -> None:
    with pytest.raises(PolicyValidationError):
        TierBPolicyRule(
            rule_id="bad-auto",
            action_class=action_class,
            allow_auto_approve=True,
        )

    with pytest.raises(PolicyValidationError):
        TierBPolicyRule(
            rule_id="bad-no-req",
            action_class=action_class,
            require_approval=False,
        )


def test_corrupt_or_missing_policy_json_fails_closed(tmp_path: Path) -> None:
    missing_engine = TierBPolicyEngine.from_json_file(tmp_path / "does_not_exist.json")
    ev_missing = missing_engine.evaluate(ActionContext(url="https://example.com"))
    assert ev_missing.requires_approval is True
    assert ev_missing.fail_closed is True
    assert ev_missing.risk_level == "critical"

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{corrupt json", encoding="utf-8")
    corrupt_engine = TierBPolicyEngine.from_json_file(corrupt_path)
    ev_corrupt = corrupt_engine.evaluate(ActionContext(url="https://example.com"))
    assert ev_corrupt.requires_approval is True
    assert ev_corrupt.fail_closed is True
    assert ev_corrupt.risk_level == "critical"


# ---------------------------------------------------------------------------
# 5. Append-only SHA-256 hash-chained TierBAuditLog
# ---------------------------------------------------------------------------


def _sample_receipt(idx: int, decision: str = "approve") -> TierBPolicyReceiptV1:
    return TierBPolicyReceiptV1(
        receipt_id=f"rcpt-{idx}",
        request_id=f"req-{idx}",
        action_class="payment",
        matched_rules=("rule-payment",),
        channel="tui",
        decision=decision,
        allowed=(decision == "approve"),
        reason="approved" if decision == "approve" else decision,
        latency_ms=12.5,
        timestamp_utc="2026-12-30T00:00:00Z",
        action_context={"url": "https://checkout.stripe.com/pay"},
    )


def test_audit_log_persistence_chain_and_summary(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log1 = TierBAuditLog(path)
    log1.append(_sample_receipt(0, "approve"))
    log1.append(_sample_receipt(1, "reject"))

    # New instance reads persisted chain.
    log2 = TierBAuditLog(path)
    log2.append(_sample_receipt(2, "take_control"))

    entries = log2.read_all()
    assert len(entries) == 3
    assert [e["index"] for e in entries] == [0, 1, 2]
    assert log2.verify_chain() == (True, [])

    summary = log2.summary()
    assert summary["total_entries"] == 3
    assert summary["allowed_count"] == 1
    assert summary["blocked_count"] == 2
    assert summary["chain_ok"] is True


def test_audit_log_tamper_detection(tmp_path: Path) -> None:
    # Mutating a field in a line
    p_mutate = tmp_path / "mutate.jsonl"
    log_m = TierBAuditLog(p_mutate)
    log_m.append(_sample_receipt(0, "approve"))
    log_m.append(_sample_receipt(1, "reject"))
    lines = p_mutate.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[0])
    obj["decision"] = "reject"
    lines[0] = json.dumps(obj)
    p_mutate.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, errors = log_m.verify_chain()
    assert ok is False
    assert errors

    # Deleting a middle line
    p_delete = tmp_path / "delete.jsonl"
    log_d = TierBAuditLog(p_delete)
    log_d.append(_sample_receipt(0, "approve"))
    log_d.append(_sample_receipt(1, "reject"))
    log_d.append(_sample_receipt(2, "approve"))
    lines_d = p_delete.read_text(encoding="utf-8").splitlines()
    p_delete.write_text("\n".join([lines_d[0], lines_d[2]]) + "\n", encoding="utf-8")
    ok_d, errors_d = log_d.verify_chain()
    assert ok_d is False
    assert errors_d

    # Appending corrupt JSON
    p_corrupt = tmp_path / "corrupt.jsonl"
    log_c = TierBAuditLog(p_corrupt)
    log_c.append(_sample_receipt(0, "approve"))
    with p_corrupt.open("a", encoding="utf-8") as fh:
        fh.write("{corrupt-line\n")
    ok_c, errors_c = log_c.verify_chain()
    assert ok_c is False
    assert errors_c
    with pytest.raises(AuditLogError):
        log_c.read_all()


# ---------------------------------------------------------------------------
# 6. Live CLI entrypoint tests
# ---------------------------------------------------------------------------


def test_cli_cul_policy_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    audit_path = tmp_path / "cli_audit.jsonl"

    # evaluate
    rc = cli_main(
        [
            "gh-policy",
            "evaluate",
            "--url",
            "https://checkout.stripe.com/pay",
            "--element-role",
            "button",
            "--description",
            "Pay now",
            "--json",
        ]
    )
    assert rc == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev["evaluation"]["requires_approval"] is True
    assert ev["evaluation"]["action_class"] == "payment"

    # approve (tui)
    rc = cli_main(
        [
            "gh-policy",
            "approve",
            "--channel",
            "tui",
            "--decision",
            "approve",
            "--url",
            "https://checkout.stripe.com/pay",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is True
    assert out["decision"] == "approve"
    assert out["latency_ms"] < 2000

    # reject (tui)
    rc = cli_main(
        [
            "gh-policy",
            "approve",
            "--channel",
            "tui",
            "--decision",
            "reject",
            "--url",
            "https://checkout.stripe.com/pay",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is False
    assert out["decision"] == "reject"

    # take_control (tui)
    rc = cli_main(
        [
            "gh-policy",
            "approve",
            "--channel",
            "tui",
            "--decision",
            "take_control",
            "--url",
            "https://checkout.stripe.com/pay",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is False
    assert out["decision"] == "take_control"

    # approve (voice)
    rc = cli_main(
        [
            "gh-policy",
            "approve",
            "--channel",
            "voice",
            "--utterance",
            "yes approve",
            "--url",
            "https://x.com/compose/post",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is True
    assert out["channel"] == "voice"

    # ambiguous (voice)
    rc = cli_main(
        [
            "gh-policy",
            "approve",
            "--channel",
            "voice",
            "--utterance",
            "approve wait no stop",
            "--url",
            "https://x.com/compose/post",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is False
    assert out["decision"] == "abort"
    assert out["reason"] == "fail_closed_ambiguous"

    # status
    rc = cli_main(
        [
            "gh-policy",
            "status",
            "--audit-log",
            str(audit_path),
            "--json",
        ]
    )
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["chain_ok"] is True
    assert status["audit"]["total_entries"] == 5


def test_cli_subprocess_discovery() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-policy",
            "evaluate",
            "--url",
            "https://example.com",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["evaluation"]["requires_approval"] is False
