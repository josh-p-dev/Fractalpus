"""Behavioral tests for Mission Control cockpit UI, loopback auth, and cost arbitrage."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.cost_arbitrage import (
    SCHEMA_VERSION as COST_SCHEMA_VERSION,
)
from fractalpus.cost_arbitrage import (
    SOURCE_KEYS,
    collect_cost_arbitrage,
    format_cost_summary,
)
from fractalpus.mission_control.server import (
    CockpitHTTPServer,
    create_cockpit_server,
    is_loopback_host,
    validate_loopback_host,
)


@contextmanager
def _running_server(
    repo_root: Path,
    *,
    host: str = "127.0.0.1",
    include_prs: bool = False,
) -> Iterator[tuple[CockpitHTTPServer, str, str]]:
    """Start a real loopback HTTP server on an ephemeral port and tear it down cleanly."""
    server, url, token = create_cockpit_server(
        repo_root,
        host=host,
        port=0,
        include_prs=include_prs,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = url.split("/?", 1)[0]
        yield server, base_url, token
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


def _write_jsonl(path: Path, rows: list[dict[str, object] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Loopback-only binding & explicit non-loopback rejection
# ---------------------------------------------------------------------------


def test_loopback_binding_uses_ephemeral_port(tmp_path: Path) -> None:
    with _running_server(tmp_path, host="127.0.0.1", include_prs=False) as (server, base_url, token):
        bound_host, bound_port = server.server_address[0], server.server_address[1]
        assert bound_host == "127.0.0.1"
        assert isinstance(bound_port, int) and bound_port > 0
        assert base_url == f"http://127.0.0.1:{bound_port}"
        assert len(token) >= 20


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "203.0.113.1", "example.com", "evil.local"])
def test_non_loopback_hosts_rejected_explicitly(tmp_path: Path, bad_host: str) -> None:
    assert not is_loopback_host(bad_host)
    with pytest.raises(ValueError, match="non-loopback"):
        validate_loopback_host(bad_host)
    with pytest.raises(ValueError, match="non-loopback"):
        create_cockpit_server(tmp_path, host=bad_host, port=0, include_prs=False)


def test_cli_ui_rejects_non_loopback_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main(["ui", "--host", "0.0.0.0", "--repo", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "non-loopback" in (captured.err + captured.out).lower()


# ---------------------------------------------------------------------------
# 2. Per-session auth token enforcement
# ---------------------------------------------------------------------------

_PROTECTED_PATHS = ("/", "/api/snapshot", "/api/swarm", "/api/cost", "/api/handoffs")


def test_auth_token_enforced_on_all_routes(tmp_path: Path) -> None:
    with _running_server(tmp_path, include_prs=False) as (_server, base_url, token):
        for route in _PROTECTED_PATHS:
            # Missing token
            status, _headers, _body = _http_get(f"{base_url}{route}")
            assert status in (401, 403), f"Expected 401/403 for unauthenticated {route}, got {status}"

            # Invalid token via query param, Bearer header, and custom header
            bad_query, _, _ = _http_get(f"{base_url}{route}?token=not-the-real-token")
            bad_bearer, _, _ = _http_get(
                f"{base_url}{route}", headers={"Authorization": "Bearer not-the-real-token"}
            )
            bad_custom, _, _ = _http_get(
                f"{base_url}{route}", headers={"X-Fractalpus-Token": "not-the-real-token"}
            )
            assert bad_query in (401, 403), f"Bad query token accepted on {route}"
            assert bad_bearer in (401, 403), f"Bad Bearer token accepted on {route}"
            assert bad_custom in (401, 403), f"Bad X-Fractalpus-Token accepted on {route}"

            # Valid token via all 3 supported mechanisms
            ok_bearer, _, _ = _http_get(
                f"{base_url}{route}", headers={"Authorization": f"Bearer {token}"}
            )
            ok_custom, _, _ = _http_get(
                f"{base_url}{route}", headers={"X-Fractalpus-Token": token}
            )
            ok_query, _, _ = _http_get(f"{base_url}{route}?token={token}")
            assert ok_bearer == 200, f"Bearer token failed on {route}"
            assert ok_custom == 200, f"X-Fractalpus-Token failed on {route}"
            assert ok_query == 200, f"Query token failed on {route}"

        # Authenticated unknown API endpoint returns 404
        nf_status, _, _ = _http_get(
            f"{base_url}/api/does-not-exist", headers={"Authorization": f"Bearer {token}"}
        )
        assert nf_status == 404


# ---------------------------------------------------------------------------
# 3. Zero external CDN links in rendered HTML
# ---------------------------------------------------------------------------


def test_rendered_html_has_zero_external_urls_or_cdns(tmp_path: Path) -> None:
    with _running_server(tmp_path, include_prs=False) as (_server, base_url, token):
        status, headers, html = _http_get(f"{base_url}/?token={token}")
        assert status == 200
        assert "text/html" in headers.get("content-type", "")

        lower = html.lower()
        assert "http://" not in lower, "Found external http:// reference in dashboard HTML"
        assert "https://" not in lower, "Found external https:// reference in dashboard HTML"
        assert not re.search(r"<script\b[^>]*\bsrc\s*=", lower), "Found external <script src=...> tag"
        assert not re.search(r"<link\b[^>]*\bhref\s*=", lower), "Found external <link href=...> tag"
        for cdn_marker in ("cdn.", "unpkg.com", "jsdelivr.net", "googleapis.com", "cdnjs.cloudflare.com"):
            assert cdn_marker not in lower, f"Found CDN marker {cdn_marker!r} in dashboard HTML"


# ---------------------------------------------------------------------------
# 4. Live JSON API endpoints
# ---------------------------------------------------------------------------


def test_live_api_endpoints_return_real_schemas(tmp_path: Path) -> None:
    # Seed fixture .ops/ state
    bus_dir = tmp_path / ".ops" / "bus"
    bus_dir.mkdir(parents=True, exist_ok=True)
    (bus_dir / "directory.json").write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "conversation_id": "cid-l0",
                        "level": "L0",
                        "role": "coordinator",
                        "title": "Executive L0",
                        "status": "active",
                    },
                    {
                        "conversation_id": "cid-l3",
                        "level": "L3",
                        "role": "verifier",
                        "title": "Verifier L3",
                        "status": "running",
                        "parent_id": "cid-l0",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".ops" / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"status": "completed", "role": "L2", "summary": "Ready for review"}),
        encoding="utf-8",
    )

    with _running_server(tmp_path, include_prs=False) as (_server, base_url, token):
        auth = {"Authorization": f"Bearer {token}"}

        status, _, body = _http_get(f"{base_url}/api/snapshot", headers=auth)
        assert status == 200
        snap = json.loads(body)
        assert snap["schema_version"] == "cockpit.snapshot.v1"
        for key in ("generated_utc", "repo_root", "swarm", "prs_ci", "smartscripts", "ghost_hands", "handoffs", "decisions", "worktrees", "cost"):
            assert key in snap

        status, _, body = _http_get(f"{base_url}/api/swarm", headers=auth)
        assert status == 200
        swarm = json.loads(body)
        assert swarm["observed"] is True
        assert swarm["total_agents"] == 2
        assert swarm["counts"]["L0"] == 1
        assert swarm["counts"]["L3"] == 1
        assert set(swarm["hierarchy"].keys()) == {"L0", "L1", "L2", "L3"}

        status, _, body = _http_get(f"{base_url}/api/cost", headers=auth)
        assert status == 200
        cost = json.loads(body)
        assert cost["available"] is True
        assert cost["schema_version"] == COST_SCHEMA_VERSION
        assert cost["observed"] is False
        assert cost["totals"]["total_events"] == 0

        status, _, body = _http_get(f"{base_url}/api/handoffs", headers=auth)
        assert status == 200
        handoffs = json.loads(body)
        assert handoffs["observed"] is True
        assert handoffs["handoff_count"] == 1
        assert handoffs["handoffs"][0]["file"] == "SHIFT_HANDOFF.json"
        assert "decisions" in handoffs
        assert "prs_ci" in handoffs


# ---------------------------------------------------------------------------
# 5. TUI snapshot rendering & CLI modes
# ---------------------------------------------------------------------------


def test_cli_ui_tui_and_json_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tui_rc = cli_main(["ui", "--tui", "--once", "--no-prs", "--repo", str(tmp_path)])
    tui_out = capsys.readouterr()
    assert tui_rc == 0, tui_out.err
    assert "FRACTALPUS MISSION CONTROL" in tui_out.out
    assert "[Fleet Hierarchy L0->L3]" in tui_out.out
    assert "[Cost Arbitrage Meter]" in tui_out.out

    json_rc = cli_main(["ui", "--once", "--json", "--no-prs", "--repo", str(tmp_path)])
    json_out = capsys.readouterr()
    assert json_rc == 0, json_out.err
    payload = json.loads(json_out.out)
    assert payload["schema_version"] == "cockpit.snapshot.v1"
    assert "swarm" in payload and "cost" in payload

    cost_rc = cli_main(["cost", "--json", "--repo", str(tmp_path)])
    cost_out = capsys.readouterr()
    assert cost_rc == 0, cost_out.err
    cost_payload = json.loads(cost_out.out)
    assert cost_payload["schema_version"] == COST_SCHEMA_VERSION
    assert cost_payload["observed"] is False


# ---------------------------------------------------------------------------
# 6. Honest cost arbitrage aggregation
# ---------------------------------------------------------------------------


def test_cost_arbitrage_empty_repo_reports_unobserved(tmp_path: Path) -> None:
    report = collect_cost_arbitrage(tmp_path, since="all")
    assert report["schema_version"] == COST_SCHEMA_VERSION
    assert report["observed"] is False
    totals = report["totals"]
    assert totals["total_events"] == 0
    assert totals["s0_events"] == 0
    assert totals["s1_events"] == 0
    assert totals["s2_events"] == 0
    assert totals["realized_spend_usd"] == 0.0
    assert totals["cache_savings_usd"] == 0.0
    assert totals["s0_offload_ratio"] == 0.0
    assert totals["s1_offload_ratio"] == 0.0
    assert totals["s2_offload_ratio"] == 0.0
    for key in SOURCE_KEYS:
        src = report["sources"][key]
        assert src["observed"] is False
        assert src["events"] == 0
        assert src["spend_usd"] == 0.0
        assert src["cache_savings_usd"] == 0.0

    summary = format_cost_summary(report)
    assert "observed: no" in summary
    assert "no fabricated figures" in summary.lower()


def test_cost_arbitrage_fixture_aggregation_and_window_filtering(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    ts_2h = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    ts_3d = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    ts_14d = (now - timedelta(days=14)).isoformat().replace("+00:00", "Z")

    ops = tmp_path / ".ops"

    # Jev S1 receipts (1 in 24h, 1 in 7d, 1 older + 1 malformed line)
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {"ts_utc": ts_2h, "cost_usd_est": 0.002, "cache_savings_usd": 0.0005},
            "{not valid json",
            {"ts_utc": ts_3d, "cost_usd_est": 0.003, "cache_savings_usd": 0.0},
            {"ts_utc": ts_14d, "cost_usd_est": 0.005, "cache_savings_usd": 0.001},
        ],
    )

    # Capability ledger: Blood S0 + SmartScript S0, plus paired invoked event that must NOT double-count
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {"ts_utc": ts_2h, "kind": "native_blood", "state": "invoked", "cost_usd": 0.0},
            {"ts_utc": ts_2h, "kind": "native_blood", "state": "completed", "cost_usd": 0.0},
            {"ts_utc": ts_3d, "kind": "smartscript", "state": "completed", "cost_usd": 0.0},
        ],
    )

    # SmartScript exec receipts (1 in 24h)
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [
            {"ts_utc": ts_2h, "cost_usd": 0.0},
        ],
    )

    # OpenRouter S2 receipts (1 in 24h, 1 in 14d)
    _write_jsonl(
        ops / "openrouter" / "receipts.jsonl",
        [
            {"ts_utc": ts_2h, "cost_usd": 0.01, "cache_savings_usd": 0.004},
            {"ts_utc": ts_14d, "cost_usd": 0.02, "cache_savings_usd": 0.006},
        ],
    )

    # 24h window: 1 jev + 1 blood + 1 smartscript + 1 openrouter = 4 events
    r24 = collect_cost_arbitrage(tmp_path, since="24h", now=now)
    assert r24["observed"] is True
    assert r24["totals"]["total_events"] == 4
    assert r24["totals"]["s0_events"] == 2
    assert r24["totals"]["s1_events"] == 1
    assert r24["totals"]["s2_events"] == 1
    assert r24["totals"]["realized_spend_usd"] == pytest.approx(0.012)
    assert r24["totals"]["cache_savings_usd"] == pytest.approx(0.0045)
    assert r24["totals"]["s0_offload_ratio"] == pytest.approx(0.5)
    assert r24["totals"]["s1_offload_ratio"] == pytest.approx(0.25)
    assert r24["totals"]["s2_offload_ratio"] == pytest.approx(0.25)

    # 7d window: adds 1 jev + 1 smartscript = 6 events
    r7 = collect_cost_arbitrage(tmp_path, since="7d", now=now)
    assert r7["observed"] is True
    assert r7["totals"]["total_events"] == 6
    assert r7["totals"]["s0_events"] == 3
    assert r7["totals"]["s1_events"] == 2
    assert r7["totals"]["s2_events"] == 1
    assert r7["totals"]["realized_spend_usd"] == pytest.approx(0.015)
    assert r7["totals"]["cache_savings_usd"] == pytest.approx(0.0045)

    # all window: adds 1 jev + 1 openrouter = 8 events
    r_all = collect_cost_arbitrage(tmp_path, since="all", now=now)
    assert r_all["observed"] is True
    assert r_all["totals"]["total_events"] == 8
    assert r_all["totals"]["s0_events"] == 3
    assert r_all["totals"]["s1_events"] == 3
    assert r_all["totals"]["s2_events"] == 2
    assert r_all["totals"]["realized_spend_usd"] == pytest.approx(0.04)
    assert r_all["totals"]["cache_savings_usd"] == pytest.approx(0.0115)
    assert r_all["sources"]["blood_s0"]["events"] == 1
    assert r_all["sources"]["smartscripts"]["events"] == 2
    assert r_all["sources"]["jev_s1"]["events"] == 3
    assert r_all["sources"]["openrouter_s2"]["events"] == 2

    ratio_sum = (
        r_all["totals"]["s0_offload_ratio"]
        + r_all["totals"]["s1_offload_ratio"]
        + r_all["totals"]["s2_offload_ratio"]
    )
    assert ratio_sum == pytest.approx(1.0, abs=1e-5)

    summary = format_cost_summary(r_all)
    assert "observed: yes" in summary
    assert "events=8" in summary


@pytest.mark.parametrize("bad_since", ["1h", "30d", "", "yesterday", "ALL"])
def test_cost_arbitrage_rejects_invalid_since(tmp_path: Path, bad_since: str) -> None:
    with pytest.raises(ValueError, match="Unsupported since window"):
        collect_cost_arbitrage(tmp_path, since=bad_since)
