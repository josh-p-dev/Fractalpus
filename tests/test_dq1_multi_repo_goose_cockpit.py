"""Behavioral tests for DQ-1 #8588 Multi-Repo Live Goose Cockpit Aggregator."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.mission_control.html import (
    render_dashboard_html,
    render_multi_repo_cockpit_html,
)
from fractalpus.mission_control.multi_repo_cockpit import (
    build_multi_repo_goose_cards,
    collect_multi_repo_cockpit,
    translate_jargon_to_plain_english,
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_three_repo_aggregation_plain_english_and_xray_drawer(tmp_path: Path) -> None:
    alpha = tmp_path / "repo-alpha"
    beta = tmp_path / "repo-beta"
    gamma = tmp_path / "repo-gamma"

    _write_json(
        alpha / ".ops" / "autopilot_daemon.json",
        {
            "status": "healthy",
            "head_sha": "abc1234deadbeef",
            "receipt_path": ".ops/receipts/alpha.json",
            "active_waves": 2,
            "open_prs": 1,
            "queued_prs": 0,
            "last_errors": [],
        },
    )
    uuid_leak = "11111111-2222-3333-4444-555555555555"
    local_path_leak = "/Users/" + "alice/secret/file.json"
    _write_json(
        beta / ".ops" / "autopilot_daemon.json",
        {
            "status": "degraded",
            "head_sha": "fedcba987654",
            "active_waves": 1,
            "open_prs": 2,
            "queued_prs": 1,
            "degraded_organs": {
                "guard": f"pcp_card.json hit shift_budgets in L1-EXEC GUARD cid={uuid_leak} {local_path_leak}"
            },
            "last_errors": [],
        },
    )

    snapshot = collect_multi_repo_cockpit([alpha, beta, gamma])

    totals = snapshot["totals"]
    assert totals["enrolled_repos"] == 3
    assert totals["healthy_repos"] == 1
    assert totals["degraded_repos"] == 2

    cards = snapshot["goose_cards"]
    assert len(cards) == 4  # fleet overview + 3 repos
    assert cards[0]["card_id"] == "fleet-overview"

    beta_card = next(c for c in cards if c.get("repo_slug") == "repo-beta")
    summary = beta_card["summary"]
    assert "pcp_card" not in summary
    assert "shift_budgets" not in summary
    assert "L1-EXEC" not in summary
    assert _UUID_RE.search(summary) is None
    assert "agent status card" in summary
    assert "session limits" in summary
    assert "coordinator safety check" in summary

    standalone_html = render_multi_repo_cockpit_html(snapshot)
    dashboard_html = render_dashboard_html(initial_snapshot=snapshot)
    for html_doc in (standalone_html, dashboard_html):
        assert 'class="xray-drawer"' in html_doc
        assert "abc1234deadbeef" in html_doc
        assert ".ops/receipts/alpha.json" in html_doc
        assert "fedcba987654" in html_doc
        assert "#8277" not in html_doc


def test_translate_jargon_to_plain_english() -> None:
    raw = "\x1b[31mconflict_cone\x1b[0m blocked delegation_mode with l2_enforce_mode and memory_cone_digest"
    translated = translate_jargon_to_plain_english(raw)
    assert "file overlap check" in translated
    assert "team setup" in translated
    assert "delegation policy" in translated
    assert "context memory summary" in translated
    assert "\x1b[" not in translated


def test_adversarial_xss_escaping_and_zero_cdn_guarantee() -> None:
    xss_script = '<script>alert("xss")</script>'
    xss_img = '"><img src=x onerror=alert(1)>'
    snapshot = {
        "schema_version": "mission_control.multi_repo_cockpit.v1",
        "generated_utc": "2027-01-01T00:00:00Z",
        "discovery_source": "explicit",
        "totals": {
            "enrolled_repos": 1,
            "healthy_repos": 0,
            "degraded_repos": 1,
            "active_waves": 0,
            "active_shifts": 0,
            "open_prs": 0,
            "queued_prs": 0,
            "degraded_organ_alerts": 1,
        },
        "repos": [
            {
                "repo_name": f"bad {xss_script}",
                "status": "degraded",
                "exists": True,
                "active_waves": 0,
                "active_shifts": 0,
                "open_prs": 0,
                "queued_prs": 0,
                "head_sha": f"sha-{xss_img}",
                "receipt_path": f"path-{xss_script}",
                "degraded_organ_alerts": [
                    {
                        "organ": "alert",
                        "severity": "critical",
                        "summary": f"boom {xss_img}",
                        "detail": f"detail {xss_script}",
                    }
                ],
            }
        ],
    }
    snapshot["goose_cards"] = build_multi_repo_goose_cards(snapshot)

    for html_doc in (
        render_multi_repo_cockpit_html(snapshot),
        render_dashboard_html(initial_snapshot=snapshot),
    ):
        assert xss_script not in html_doc
        assert '<img src=x onerror=alert(1)>' not in html_doc
        assert "&lt;script&gt;" in html_doc
        assert "&lt;img" in html_doc
        assert re.search(r'<script[^>]+src=["\']https?://', html_doc, re.IGNORECASE) is None
        assert re.search(r'<link[^>]+href=["\']https?://', html_doc, re.IGNORECASE) is None
        assert "@import" not in html_doc


def test_atomic_isolation_for_corrupt_and_missing_repos(tmp_path: Path) -> None:
    healthy = tmp_path / "healthy-one"
    corrupt = tmp_path / "corrupt-one"
    missing = tmp_path / "missing-one"

    _write_json(
        healthy / ".ops" / "autopilot_daemon.json",
        {"status": "healthy", "active_waves": 1, "open_prs": 0, "queued_prs": 0, "last_errors": []},
    )
    corrupt_ops = corrupt / ".ops"
    corrupt_ops.mkdir(parents=True)
    (corrupt_ops / "autopilot_daemon.json").write_text("{broken json", encoding="utf-8")

    snapshot = collect_multi_repo_cockpit([healthy, corrupt, missing])
    assert snapshot["totals"]["enrolled_repos"] == 3
    assert snapshot["totals"]["healthy_repos"] == 1
    assert snapshot["totals"]["degraded_repos"] == 2
    by_name = {r["repo_name"]: r for r in snapshot["repos"]}
    assert by_name["healthy-one"]["status"] == "healthy"
    assert by_name["corrupt-one"]["status"] == "degraded"
    assert by_name["missing-one"]["status"] == "degraded"
