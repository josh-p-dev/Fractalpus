"""Self-registering CLI cell for ``fractalpus ghost-hands policy``."""

from __future__ import annotations

import argparse
import json
import queue
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.tier_b_policy.approval_channel import (
    ApprovalRequest,
    TierBApprovalBroker,
    TUIApprovalAdapter,
    VoiceApprovalAdapter,
)
from fractalpus.ghost_hands.tier_b_policy.audit_log import TierBAuditLog
from fractalpus.ghost_hands.tier_b_policy.policy_engine import ActionContext, TierBPolicyEngine


def _emit(payload: Any, *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def _load_engine(policy_file: str | None) -> TierBPolicyEngine:
    if policy_file:
        return TierBPolicyEngine.from_json_file(policy_file)
    return TierBPolicyEngine()


def _load_audit_log(audit_log_path: str | None) -> TierBAuditLog:
    if audit_log_path:
        return TierBAuditLog(audit_log_path)
    return TierBAuditLog()


def _build_action_context(args: argparse.Namespace) -> ActionContext:
    return ActionContext(
        action_class=getattr(args, "action_class", None) or None,
        url=str(getattr(args, "url", "") or ""),
        app_title=str(getattr(args, "app_title", "") or ""),
        element_role=str(getattr(args, "element_role", "") or ""),
        description=str(getattr(args, "description", "") or ""),
        target_label=str(getattr(args, "target_label", "") or ""),
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def cmd_gh_policy(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "gh_policy_command", ""))
    policy_file = getattr(args, "policy_file", None)
    audit_log_path = getattr(args, "audit_log", None)

    try:
        engine = _load_engine(policy_file)

        if subcmd == "evaluate":
            ctx = _build_action_context(args)
            evaluation = engine.evaluate(ctx)
            sanitized = ctx.sanitized_dict()
            policy_ok = engine.is_healthy
            payload = {
                "ok": policy_ok,
                "policy_ok": policy_ok,
                "policy_error": engine.load_error,
                "evaluation": evaluation.to_dict(),
                "action_context": sanitized,
            }
            lines = [
                (
                    f"requires_approval={evaluation.requires_approval} "
                    f"action_class={evaluation.action_class} "
                    f"risk_level={evaluation.risk_level} "
                    f"fail_closed={evaluation.fail_closed}"
                ),
                f"matched_rules={','.join(evaluation.matched_rules) or 'none'} reason={evaluation.reason}",
            ]
            if engine.load_error:
                lines.append(f"policy_error={engine.load_error}")
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if policy_ok else 1

        if subcmd == "approve":
            ctx = _build_action_context(args)
            evaluation = engine.evaluate(ctx)
            sanitized = ctx.sanitized_dict()
            req_id = str(getattr(args, "request_id", None) or uuid.uuid4().hex)
            channel = str(getattr(args, "channel", "tui") or "tui")
            decision = getattr(args, "decision", None)
            utterance = getattr(args, "utterance", None)
            timeout_s = float(getattr(args, "timeout_s", 2.0))

            summary = (
                ctx.description
                or ctx.target_label
                or ctx.app_title
                or ctx.url
                or f"{evaluation.action_class} action"
            )
            req = ApprovalRequest(
                request_id=req_id,
                action_class=evaluation.action_class,
                matched_rules=evaluation.matched_rules,
                risk_level=evaluation.risk_level,
                summary=summary,
                action_context=sanitized,
                created_at_utc=_utc_now_iso(),
            )

            audit_log = _load_audit_log(audit_log_path)
            broker = TierBApprovalBroker(audit_log=audit_log)

            if channel == "voice":
                raw_utterance = utterance if utterance is not None else (decision if decision is not None else "")
                adapter: TUIApprovalAdapter | VoiceApprovalAdapter = VoiceApprovalAdapter(utterance=raw_utterance)
            else:
                resp_queue: queue.Queue[Any] = queue.Queue()
                if decision is not None:
                    resp_queue.put({"request_id": req_id, "decision": decision})
                adapter = TUIApprovalAdapter(response_queue=resp_queue)

            receipt = broker.request_approval(req, timeout_s=timeout_s, adapter=adapter)
            receipt_dict = receipt.to_dict()
            line = (
                f"request_id={receipt.request_id} channel={receipt.channel} "
                f"decision={receipt.decision} allowed={receipt.allowed} "
                f"reason={receipt.reason} latency_ms={receipt.latency_ms:.2f}"
            )
            _emit(receipt_dict, as_json=as_json, text_lines=[line])
            return 0 if receipt.allowed else 1

        if subcmd == "status":
            audit_log = _load_audit_log(audit_log_path)
            chain_ok, chain_errors = audit_log.verify_chain()
            audit_summary = audit_log.summary()
            policy_ok = engine.is_healthy
            overall_ok = policy_ok and chain_ok
            action_classes = sorted({rule.action_class.value for rule in engine.rules})
            payload = {
                "ok": overall_ok,
                "policy_ok": policy_ok,
                "policy_error": engine.load_error,
                "rule_count": len(engine.rules),
                "action_classes": action_classes,
                "audit": audit_summary,
                "chain_ok": chain_ok,
                "chain_errors": chain_errors,
            }
            lines = [
                (
                    f"status={'OK' if overall_ok else 'FAIL'} "
                    f"rules={len(engine.rules)} "
                    f"action_classes={','.join(action_classes) or 'none'}"
                ),
                (
                    f"audit_path={audit_summary.get('audit_path', '')} "
                    f"total={audit_summary.get('total_entries', 0)} "
                    f"allowed={audit_summary.get('allowed_count', 0)} "
                    f"blocked={audit_summary.get('blocked_count', 0)} "
                    f"chain_ok={chain_ok}"
                ),
            ]
            if engine.load_error:
                lines.append(f"policy_error={engine.load_error}")
            if chain_errors:
                lines.append(f"chain_errors={chain_errors}")
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if overall_ok else 1

        return 2
    except (OSError, RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        err_payload = {
            "ok": False,
            "command": f"gh-policy {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            sys.stderr.write(f"error (gh-policy {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--policy-file",
        dest="policy_file",
        default=None,
        help="Optional path to JSON policy rules file (fail-closed on error).",
    )
    parser.add_argument(
        "--audit-log",
        dest="audit_log",
        default=None,
        help="Optional path to hash-chained JSONL audit log.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def _add_context_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default="", help="Target URL for the action.")
    parser.add_argument("--app-title", dest="app_title", default="", help="Target application window title.")
    parser.add_argument("--element-role", dest="element_role", default="", help="Target UI element role.")
    parser.add_argument("--action-class", dest="action_class", default=None, help="Explicit sensitive action class.")
    parser.add_argument("--description", default="", help="Human-readable action description.")
    parser.add_argument("--target-label", dest="target_label", default="", help="Target control or element label.")


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus ghost-hands policy`` subparser."""
    skip = set(skip_cmds or ())
    if "gh-policy" in skip:
        return

    p_cp = subparsers.add_parser(
        "gh-policy",
        help="Evaluate Tier B standing-rule policies, run human approval gates, and inspect audit logs.",
    )
    cp_sub = p_cp.add_subparsers(dest="gh_policy_command", required=True)

    p_eval = cp_sub.add_parser("evaluate", help="Evaluate an action context against Tier B standing rules.")
    _add_context_flags(p_eval)
    _add_common_flags(p_eval)
    p_eval.set_defaults(func=cmd_gh_policy)

    p_approve = cp_sub.add_parser("approve", help="Run a Tier B approval request via TUI or voice channel.")
    p_approve.add_argument("--request-id", dest="request_id", default=None, help="Optional explicit request ID.")
    p_approve.add_argument(
        "--decision",
        choices=("approve", "reject", "take_control"),
        default=None,
        help="Human decision token (omit to trigger fail-closed timeout/ambiguity).",
    )
    p_approve.add_argument(
        "--channel",
        choices=("tui", "voice"),
        default="tui",
        help="Approval channel adapter (default: tui).",
    )
    p_approve.add_argument("--utterance", default=None, help="Raw voice utterance when --channel voice is used.")
    p_approve.add_argument(
        "--timeout-s",
        dest="timeout_s",
        type=float,
        default=2.0,
        help="Fail-closed approval timeout in seconds (default: 2.0).",
    )
    _add_context_flags(p_approve)
    _add_common_flags(p_approve)
    p_approve.set_defaults(func=cmd_gh_policy)

    p_status = cp_sub.add_parser("status", help="Inspect Tier B policy rules and verify the audit log hash chain.")
    _add_common_flags(p_status)
    p_status.set_defaults(func=cmd_gh_policy)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_gh_policy",
    "register_parser",
)
