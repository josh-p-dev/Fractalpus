"""Behavioral tests for XD-2 (#7373) Mission Control surfaces.

Covers:
1. Zero-stale-cache HTTP headers on HTML, JSON, and SSE endpoints.
2. ``render_dashboard_html`` rendering, optional/empty handling, XSS escaping,
   and anti-cache ``<meta>`` tags.
3. ``render_tui`` rendering of computer runs, SmartScript provenance, freshness,
   and empty/partial snapshots.
"""

from __future__ import annotations

import threading
import urllib.request
from pathlib import Path

import pytest

from fractalpus.mission_control import server as mc_server
from fractalpus.mission_control.html import render_dashboard_html
from fractalpus.mission_control.tui import render_tui

EXPECTED_CACHE_CONTROL = "no-store, no-cache, must-revalidate, max-age=0"
EXPECTED_PRAGMA = "no-cache"
EXPECTED_EXPIRES = "0"


def _fetch_headers_and_body(url: str) -> tuple[int, dict[str, str], str]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        status = int(resp.status)
        headers = {k.lower(): v for k, v in resp.headers.items()}
        body = resp.read().decode("utf-8", errors="replace")
    return status, headers, body


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/api/snapshot",
        "/api/swarm",
        "/api/stream?once=true",
    ],
)
def test_zero_stale_cache_headers_on_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    fake_snapshot = {
        "generated_utc": "2027-01-01T00:00:00Z",
        "repo_root": str(tmp_path),
        "swarm": {"observed": False, "counts": {}, "total_agents": 0},
    }
    monkeypatch.setattr(
        mc_server,
        "collect_snapshot",
        lambda repo_root, include_prs=True: fake_snapshot,
    )
    monkeypatch.setattr(
        mc_server,
        "collect_swarm_status",
        lambda repo_root: {"observed": False, "counts": {}, "total_agents": 0},
    )

    server, _url, token = mc_server.create_cockpit_server(
        repo_root=tmp_path,
        host="127.0.0.1",
        port=0,
        include_prs=False,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        sep = "&" if "?" in path else "?"
        target = f"http://{host}:{port}{path}{sep}token={token}"
        status, headers, _body = _fetch_headers_and_body(target)

        assert status == 200
        assert headers.get("cache-control") == EXPECTED_CACHE_CONTROL
        assert headers.get("pragma") == EXPECTED_PRAGMA
        assert headers.get("expires") == EXPECTED_EXPIRES
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_render_dashboard_html_full_snapshot_and_meta_tags() -> None:
    snapshot = {
        "generated_utc": "2027-01-01T12:34:56Z",
        "read_share_hit_rate": 0.87,
        "hub_status": "online",
        "computer_runs": [
            {
                "run_id": "run-101",
                "hdesk_name": "desktop-alpha",
                "status": "running",
                "lane": "browser",
            }
        ],
        "smartscript_provenance": [
            {"gear": "S0", "script_name": "fast_check.py", "last_result": "ok"},
            {"gear": "S1", "script_name": "triage_flow.py", "last_result": "warn"},
            {"gear": "S2", "script_name": "deep_audit.py", "last_result": "pass"},
        ],
    }

    doc = render_dashboard_html(session_token="tok-test", initial_snapshot=snapshot)

    assert '<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate, max-age=0">' in doc
    assert '<meta http-equiv="Pragma" content="no-cache">' in doc
    assert '<meta http-equiv="Expires" content="0">' in doc
    assert "2027-01-01T12:34:56Z" in doc
    assert 'id="card-computer-runs"' in doc
    assert 'id="card-smartscript-provenance"' in doc
    assert "run-101" in doc
    assert "desktop-alpha" in doc
    assert "fast_check.py" in doc
    assert "triage_flow.py" in doc
    assert "deep_audit.py" in doc
    assert "0.87" in doc
    assert "online" in doc


@pytest.mark.parametrize("snapshot", [None, {}])
def test_render_dashboard_html_empty_or_none_snapshot(snapshot: dict[str, object] | None) -> None:
    doc = render_dashboard_html(session_token="tok-empty", initial_snapshot=snapshot)
    assert "<!DOCTYPE html>" in doc
    assert 'id="updated-at"' in doc
    assert 'id="card-computer-runs"' in doc
    assert 'id="card-smartscript-provenance"' in doc


def test_render_dashboard_html_escapes_xss_payloads() -> None:
    xss = "<script>alert(1)</script>"
    snapshot = {
        "generated_utc": xss,
        "computer_runs": [
            {
                "run_id": xss,
                "hdesk_name": xss,
                "status": xss,
                "lane": xss,
            }
        ],
        "smartscript_provenance": [
            {
                "gear": "S0",
                "script_name": xss,
                "last_result": xss,
            }
        ],
    }

    doc = render_dashboard_html(session_token="tok-xss", initial_snapshot=snapshot)
    assert xss not in doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in doc


def test_render_tui_full_snapshot() -> None:
    snapshot = {
        "generated_utc": "2027-01-01T12:34:56Z",
        "freshness": {"status": "live", "age_s": 2},
        "repo_root": "repo",
        "read_share_hit_rate": 0.92,
        "hub_status": "healthy",
        "computer_runs": [
            {
                "run_id": "run-202",
                "hdesk_name": "desktop-beta",
                "status": "active",
                "lane": "gui",
            }
        ],
        "smartscript_provenance": [
            {"gear": "S0", "script_name": "s0_check.py", "last_result": "ok"},
            {"gear": "S1", "script_name": "s1_check.py", "last_result": "warn"},
            {"gear": "S2", "script_name": "s2_check.py", "last_result": "pass"},
        ],
    }

    out = render_tui(snapshot, use_color=False)
    assert "2027-01-01T12:34:56Z" in out
    assert "live" in out
    assert "Concurrent Real-Computer Runs" in out
    assert "run-202" in out
    assert "desktop-beta" in out
    assert "3-Gear SmartScript Provenance" in out
    assert "S0" in out
    assert "S1" in out
    assert "S2" in out
    assert "s0_check.py" in out
    assert "s1_check.py" in out
    assert "s2_check.py" in out
    assert "0.92" in out
    assert "healthy" in out


def test_render_tui_empty_and_partial_snapshots() -> None:
    empty_out = render_tui({}, use_color=False)
    assert "FRACTALPUS MISSION CONTROL" in empty_out
    assert "Concurrent Real-Computer Runs" in empty_out
    assert "3-Gear SmartScript Provenance" in empty_out

    partial_out = render_tui(
        {
            "freshness": "stale",
            "computer_runs": [{}],
            "smartscript_provenance": [{}],
        },
        use_color=False,
    )
    assert "stale" in partial_out
    assert "Concurrent Real-Computer Runs" in partial_out
    assert "3-Gear SmartScript Provenance" in partial_out
