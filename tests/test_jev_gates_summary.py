"""Standalone tests for the ``--summary`` compact output flag in ``scripts/jev_gates.py``."""

from __future__ import annotations

import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_gates  # noqa: E402


def _assert_single_line(text: str) -> None:
    assert isinstance(text, str)
    assert text.strip() != ""
    assert "\n" not in text
    assert "\r" not in text


def test_format_routing_summary_pr_gate_and_smoke() -> None:
    payload = {
        "gate": "pr-gate",
        "mode": "dry-run",
        "jev_status": "ok",
        "needs_astra_sniper": True,
        "has_secret_or_leak": False,
    }
    summary = jev_gates.format_routing_summary(payload)
    _assert_single_line(summary)
    assert "jev-gates" in summary
    assert "mode=dry-run" in summary
    assert "status=ok" in summary
    assert "needs_astra_sniper=True" in summary
    assert "has_secret_or_leak=False" in summary


def test_format_routing_summary_audit_done() -> None:
    payload = {
        "gate": "audit-done",
        "mode": "dry-run",
        "jev_status": "ok",
        "claims_match_receipts": True,
        "unit_only_claiming_live": False,
    }
    summary = jev_gates.format_routing_summary(payload)
    _assert_single_line(summary)
    assert "jev-gates" in summary
    assert "claims_match_receipts=True" in summary
    assert "unit_only_claiming_live=False" in summary


def test_format_routing_summary_route_ticket() -> None:
    payload = {
        "topology": "l2_l3_single",
        "tier": "L2",
        "gear": "cruise",
        "astra_effort": "medium",
        "escalate": False,
    }
    summary = jev_gates.format_routing_summary(payload)
    _assert_single_line(summary)
    assert "topology=l2_l3_single" in summary
    assert "tier=L2" in summary
    assert "gear=cruise" in summary
    assert "astra_effort=medium" in summary
    assert "escalate=False" in summary


def test_format_routing_summary_benchmark_tickets() -> None:
    payload = {
        "passed": True,
        "total_tickets": 10,
        "topology_accuracy": 0.9,
        "effort_accuracy": 0.8,
    }
    summary = jev_gates.format_routing_summary(payload)
    _assert_single_line(summary)
    assert "passed=True" in summary
    assert "total=10" in summary
    assert "topo_acc=0.9" in summary
    assert "effort_acc=0.8" in summary


def test_format_routing_summary_explain() -> None:
    payload = {
        "inputs": {"active_gear": "eco"},
        "matched_rule": {"reason": "mechanical_docs_only"},
        "pass_decay": {"pass_index": 1},
        "result": {
            "effort": "low",
            "should_invoke": False,
        },
    }
    summary = jev_gates.format_routing_summary(payload)
    _assert_single_line(summary)
    assert "effort=low" in summary
    assert "invoke=False" in summary
    assert "gear=eco" in summary
    assert "reason=mechanical_docs_only" in summary


def test_cli_summary_smoke(capsys) -> None:
    rc = jev_gates.main(["--summary", "smoke"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    _assert_single_line(out)
    assert "jev-gates" in out


def test_cli_summary_pr_gate(capsys) -> None:
    rc = jev_gates.main(["--summary", "pr-gate", "--files", "README.md"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    _assert_single_line(out)
    assert "jev-gates" in out


def test_cli_summary_route_ticket(capsys) -> None:
    rc = jev_gates.main(["--summary", "route-ticket", "--title", "Fix typo"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    _assert_single_line(out)
    assert "topology=" in out


def test_cli_default_smoke_is_valid_multiline_json(capsys) -> None:
    rc = jev_gates.main(["smoke"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "\n" in out.strip()
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
