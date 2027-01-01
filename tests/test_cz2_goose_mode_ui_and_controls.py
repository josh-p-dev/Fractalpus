"""Behavioral tests for CZ-2 (#8456): Goose Mode Web/TUI cards, 1-click controls, and X-Ray drawer."""

from __future__ import annotations

import html
import re

from fractalpus.humanizer.anti_slop_prose_gate import audit_prose_slop
from fractalpus.humanizer.mission_control_narrator import format_goose_mode_cards
from fractalpus.mission_control.html import render_dashboard_html
from fractalpus.mission_control.tui import render_tui

_FORBIDDEN_JARGON = (
    "pcp_card.json",
    "L1-EXEC GUARD",
    "shift_budgets",
    "memory_cone_digest",
)


def _sample_snapshot() -> dict:
    return {
        "generated_utc": "2027-01-01T00:00:00Z",
        "repo_root": "repo",
        "swarm": {
            "observed": True,
            "total_agents": 3,
            "counts": {"L0": 1, "L1": 1, "L2": 1, "L3": 0},
            "hierarchy": {},
            "receipt": {
                "sha": "abc123def456",
                "exit_code": 0,
                "receipt_path": ".ops/bus/registry.json",
                "note": "raw pcp_card.json L1-EXEC GUARD shift_budgets",
            },
        },
        "prs_ci": {
            "observed": True,
            "prs": [
                {
                    "number": 42,
                    "title": "Add plain-English summary for pcp_card.json and shift_budgets",
                    "branch": "feat/clean-copy",
                    "ci_status": "passing",
                    "checks": {"passed": 2, "failed": 0, "pending": 0},
                }
            ],
            "receipt": {
                "sha": "deadbeef1234",
                "exit_code": 0,
                "receipt_path": ".ops/receipts/prs_ci.json",
            },
        },
        "cost": {
            "observed": True,
            "totals": {"usd_saved": 4.25, "cache_hit_rate": 0.88},
            "receipt": {
                "sha": "cafe5678babe",
                "exit_code": 0,
                "receipt_path": ".ops/receipts/cost.json",
            },
        },
        "decisions": {
            "items": [
                {
                    "id": "dec-1",
                    "text": "Approve wave rollout after L1-EXEC GUARD check",
                    "priority": "tier-b",
                }
            ],
            "receipt": {
                "sha": "f00d9876face",
                "exit_code": 0,
                "receipt_path": ".ops/decisions.json",
            },
        },
    }


def test_goose_mode_jargon_density_and_xray_receipt_preserved() -> None:
    snap = _sample_snapshot()
    cards = format_goose_mode_cards(snap)
    assert len(cards) == 4

    for card in cards:
        for token in _FORBIDDEN_JARGON:
            assert token.lower() not in card.summary.lower(), (
                f"Jargon token {token!r} leaked into Goose Mode card {card.card_id!r}: {card.summary!r}"
            )
        assert card.xray["sha"] != "unrecorded"
        assert card.xray["exit_code"] == 0
        assert card.xray["receipt_path"]

    rendered_html = render_dashboard_html(session_token="tok-123", initial_snapshot=snap)
    assert "goose-mode-strip" in rendered_html
    assert "X-Ray Receipt Drawer" in rendered_html
    assert "abc123def456" in rendered_html
    assert "exit_code=0" in rendered_html
    assert ".ops/bus/registry.json" in rendered_html
    # Raw JSON preserved inside X-Ray drawer
    assert "pcp_card.json" in rendered_html
    # 1-click controls present
    assert "/api/actions/approve" in rendered_html
    assert "/api/actions/pause" in rendered_html
    assert "/api/actions/rollback" in rendered_html
    assert "Approve" in rendered_html
    assert "Pause Wave" in rendered_html
    assert "Rollback Slot" in rendered_html


def test_goose_mode_web_tui_parity() -> None:
    snap = _sample_snapshot()
    cards = format_goose_mode_cards(snap)
    rendered_html = render_dashboard_html(session_token="tok-123", initial_snapshot=snap)
    rendered_tui = render_tui(snap, use_color=False)

    for card in cards:
        assert html.escape(card.summary) in rendered_html
        assert card.summary in rendered_tui

    assert "/api/actions/approve" in rendered_tui
    assert "/api/actions/pause" in rendered_tui
    assert "/api/actions/rollback" in rendered_tui


def test_adversarial_xss_and_ansi_injection_neutralized() -> None:
    xss_title = '<script>alert("xss")</script>\x1b[31mRED\x1b[0m'
    xss_branch = 'feat/"><img src=x onerror=alert(1)>\x1b]0;pwned\x07'
    snap = _sample_snapshot()
    snap["prs_ci"]["prs"][0]["title"] = xss_title
    snap["prs_ci"]["prs"][0]["branch"] = xss_branch

    rendered_html = render_dashboard_html(session_token="tok-123", initial_snapshot=snap)
    assert '<script>alert("xss")</script>' not in rendered_html
    assert "<img src=x onerror=alert(1)>" not in rendered_html
    assert "&lt;script&gt;" in rendered_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered_html

    rendered_tui = render_tui(snap, use_color=False)
    ansi_re = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
    assert not ansi_re.search(rendered_tui), "ANSI escape sequence leaked into TUI output"


def test_goose_mode_narrator_passes_anti_slop_prose_gate() -> None:
    cards = format_goose_mode_cards(_sample_snapshot())
    for card in cards:
        verdict = audit_prose_slop(card.summary)
        if isinstance(verdict, dict):
            assert verdict.get("passed", verdict.get("ok", True)) is True
        else:
            assert bool(getattr(verdict, "passed", getattr(verdict, "ok", True))) is True
        assert card.prose_gate_ok is True
