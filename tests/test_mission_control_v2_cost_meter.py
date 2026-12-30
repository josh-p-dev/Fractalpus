"""Behavioral tests for Mission Control v2 substrates, Ghost Hands PiP, and cost meter (#4450)."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.cost_arbitrage import collect_cost_arbitrage, format_cost_summary
from fractalpus.mission_control.data import (
    collect_ghost_hands_status,
    collect_snapshot,
    collect_substrates_status,
)
from fractalpus.mission_control.server import (
    CockpitHTTPServer,
    create_cockpit_server,
)
from fractalpus.mission_control.tui import render_tui

_GENESIS_SHA256 = "0" * 64


@contextmanager
def _running_server(
    repo_root: Path,
    *,
    host: str = "127.0.0.1",
    include_prs: bool = False,
) -> Iterator[tuple[CockpitHTTPServer, str, str]]:
    """Start a real loopback CockpitHTTPServer on an ephemeral port."""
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


def _http_get(
    url: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sha256_hex(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _seed_substrates_ops(root: Path) -> None:
    ops = root / ".ops"

    # 1. Antigravity L0->L1->L2->L3 live tree
    _write_json(
        ops / "bus" / "directory.json",
        {
            "agents": [
                {"conversation_id": "ag-l0", "level": "L0", "role": "exec", "title": "Exec L0", "status": "active"},
                {"conversation_id": "ag-l1", "level": "L1", "role": "domain", "title": "Domain L1", "status": "active", "parent_id": "ag-l0"},
                {"conversation_id": "ag-l2", "level": "L2", "role": "coord", "title": "Coord L2", "status": "running", "parent_id": "ag-l1"},
                {"conversation_id": "ag-l3", "level": "L3", "role": "builder", "title": "Builder L3", "status": "running", "parent_id": "ag-l2"},
            ]
        },
    )

    # 2. Codex Astra sniper pool across all three sources
    _write_json(
        ops / "astra_pool" / "pool_a.json",
        {"sniper_id": "sniper-pool-1", "status": "running", "model": "codex-astra-1"},
    )
    _write_json(
        ops / "astra_runs" / "run_b.json",
        {"id": "sniper-run-2", "status": "pending", "model": "codex-astra-1"},
    )
    _write_json(
        ops / "sniper_redteam_DONE.json",
        {"status": "completed", "verdict": "PASS", "model": "codex-astra-1"},
    )

    # 3. 1,000-mind OpenRouter :floor squad telemetry across openrouter/, squads/, routing_ledger.jsonl
    _write_json(
        ops / "openrouter" / "squad_alpha.json",
        {
            "run_id": "or-run-1",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "mind_count": 400,
            "spend_usd": 0.125,
            "cache_hit": True,
            "status": "completed",
            "ts_utc": "2026-12-29T20:00:00Z",
        },
    )
    _write_json(
        ops / "squads" / "squad_beta.json",
        {
            "squad_id": "or-run-2",
            "models": ["qwen/qwen3-coder:floor", "deepseek/deepseek-v4.1-flash-1214:floor"],
            "mind_count": 350,
            "cost_usd": 0.075,
            "cache_hit": True,
            "status": "completed",
            "ts_utc": "2026-12-29T20:05:00Z",
        },
    )
    _write_jsonl(
        ops / "routing_ledger.jsonl",
        [
            {
                "id": "or-run-3",
                "provider": "openrouter",
                "model": "openai/gpt-5-mini:floor",
                "mind_count": 250,
                "cost_usd_est": 0.05,
                "cache_hit": False,
                "status": "completed",
                "ts_utc": "2026-12-29T20:10:00Z",
            },
            # Non-OpenRouter row should be ignored by OpenRouter squad collector
            {
                "id": "local-s0",
                "provider": "local-blood",
                "model": "blood-s0",
                "mind_count": 999,
                "cost_usd": 9.99,
            },
        ],
    )


def _seed_ghost_hands_leases(root: Path) -> bytes:
    ops = root / ".ops"
    _write_json(
        ops / "leases" / "lease_local_1.json",
        {
            "lease_id": "lease-loopback-1",
            "hdesk_name": "cul-desktop-1",
            "tab_group_id": "tg-101",
            "surface": "browser",
            "tier_b_paused": False,
            "take_control_status": "autonomous",
            "watch_url": "http://127.0.0.1:9222/pip/1",
        },
    )
    _write_json(
        ops / "ghost_hands" / "leases" / "lease_localhost_2.json",
        {
            "lease_id": "lease-localhost-2",
            "hdesk_name": "cul-desktop-2",
            "tab_group_id": "tg-202",
            "surface": "desktop",
            "tier_b_paused": True,
            "take_control_status": "human_control",
            "watch_url": "http://localhost:9333/pip/2",
        },
    )
    _write_json(
        ops / "leases" / "lease_evil_https.json",
        {
            "lease_id": "lease-evil-https",
            "hdesk_name": "cul-desktop-3",
            "tab_group_id": "tg-303",
            "surface": "browser",
            "tier_b_paused": False,
            "watch_url": "https://evil.example/stream",
        },
    )
    _write_json(
        ops / "ghost_hands" / "leases" / "lease_evil_ip.json",
        {
            "lease_id": "lease-evil-ip",
            "hdesk_name": "cul-desktop-4",
            "tab_group_id": "tg-404",
            "surface": "browser",
            "tier_b_paused": False,
            "watch_url": "http://203.0.113.5:8080/live",
        },
    )
    captures = ops / "captures"
    captures.mkdir(parents=True, exist_ok=True)
    secret_bytes = b"\x89PNG-SECRET-CAPTURE-BYTES-DO-NOT-EXPOSE"
    (captures / "frame-001.cul-capture.png").write_bytes(secret_bytes)
    (captures / "frame-002.cul-capture.png").write_bytes(b"SECOND-PRIVATE-CAPTURE")
    return secret_bytes


# ---------------------------------------------------------------------------
# 1. Live 3-Substrate Topology
# ---------------------------------------------------------------------------


def test_substrates_graceful_degradation_when_ops_absent(tmp_path: Path) -> None:
    sub = collect_substrates_status(tmp_path)
    assert sub["antigravity"]["observed"] is False
    assert sub["antigravity"]["total_agents"] == 0
    assert sub["antigravity"]["counts"] == {"L0": 0, "L1": 0, "L2": 0, "L3": 0}

    assert sub["codex_astra"]["observed"] is False
    assert sub["codex_astra"]["active_count"] == 0
    assert sub["codex_astra"]["recent_count"] == 0
    assert sub["codex_astra"]["snipers"] == []

    assert sub["openrouter_squad"]["observed"] is False
    assert sub["openrouter_squad"]["run_count"] == 0
    assert sub["openrouter_squad"]["mind_count"] == 0
    assert sub["openrouter_squad"]["cache_hit_rate"] == 0.0
    assert sub["openrouter_squad"]["spend_usd"] == 0.0
    assert sub["openrouter_squad"]["models"] == []
    assert sub["openrouter_squad"]["runs"] == []


def test_substrates_live_topology_and_api_endpoint(tmp_path: Path) -> None:
    _seed_substrates_ops(tmp_path)

    sub = collect_substrates_status(tmp_path)
    ag = sub["antigravity"]
    assert ag["observed"] is True
    assert ag["total_agents"] == 4
    assert ag["counts"] == {"L0": 1, "L1": 1, "L2": 1, "L3": 1}

    ca = sub["codex_astra"]
    assert ca["observed"] is True
    assert ca["active_count"] == 2
    assert ca["recent_count"] == 3
    by_id = {s["id"]: s for s in ca["snipers"]}
    assert by_id["sniper-pool-1"]["status"] == "running"
    assert by_id["sniper-run-2"]["status"] == "pending"
    assert by_id["sniper_redteam"]["verdict"] == "PASS"

    orq = sub["openrouter_squad"]
    assert orq["observed"] is True
    assert orq["run_count"] == 3
    assert orq["mind_count"] == 1000
    assert orq["cache_hit_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert orq["spend_usd"] == pytest.approx(0.25, abs=1e-6)
    assert set(orq["models"]) == {
        "deepseek/deepseek-v4.1-flash-1214:floor",
        "qwen/qwen3-coder:floor",
        "openai/gpt-5-mini:floor",
    }
    assert len(orq["runs"]) == 3

    snap = collect_snapshot(tmp_path, include_prs=False)
    assert snap["substrates"]["openrouter_squad"]["mind_count"] == 1000

    with _running_server(tmp_path, include_prs=False) as (_server, base_url, token):
        unauth_status, _, _ = _http_get(f"{base_url}/api/substrates")
        assert unauth_status == 401

        status, _, body = _http_get(
            f"{base_url}/api/substrates",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert status == 200
        api_sub = json.loads(body)
        assert api_sub["antigravity"]["total_agents"] == 4
        assert api_sub["codex_astra"]["recent_count"] == 3
        assert api_sub["openrouter_squad"]["mind_count"] == 1000


# ---------------------------------------------------------------------------
# 2. Embedded Ghost Hands PiP Mosaic Status Strip
# ---------------------------------------------------------------------------


def test_ghost_hands_leases_loopback_validation_and_privacy(tmp_path: Path) -> None:
    secret_bytes = _seed_ghost_hands_leases(tmp_path)

    gh = collect_ghost_hands_status(tmp_path)
    assert gh["observed"] is True
    assert gh["active_lease_count"] == 4
    assert gh["local_capture_count"] == 2

    by_id = {lease["lease_id"]: lease for lease in gh["leases"]}

    safe_1 = by_id["lease-loopback-1"]
    assert safe_1["hdesk_name"] == "cul-desktop-1"
    assert safe_1["tab_group_id"] == "tg-101"
    assert safe_1["surface"] == "browser"
    assert safe_1["tier_b_paused"] is False
    assert safe_1["take_control_status"] == "autonomous"
    assert safe_1["watch_url"] == "http://127.0.0.1:9222/pip/1"
    assert safe_1["watch_url_safe"] is True

    safe_2 = by_id["lease-localhost-2"]
    assert safe_2["hdesk_name"] == "cul-desktop-2"
    assert safe_2["tab_group_id"] == "tg-202"
    assert safe_2["surface"] == "desktop"
    assert safe_2["tier_b_paused"] is True
    assert safe_2["take_control_status"] == "human_control"
    assert safe_2["watch_url"] == "http://localhost:9333/pip/2"
    assert safe_2["watch_url_safe"] is True

    evil_https = by_id["lease-evil-https"]
    assert evil_https["watch_url"] == ""
    assert evil_https["watch_url_safe"] is False

    evil_ip = by_id["lease-evil-ip"]
    assert evil_ip["watch_url"] == ""
    assert evil_ip["watch_url_safe"] is False

    # Privacy rail: raw capture bytes and filenames/paths must never appear in snapshot JSON.
    snap_json = json.dumps(collect_snapshot(tmp_path, include_prs=False))
    assert "frame-001.cul-capture.png" not in snap_json
    assert "frame-002.cul-capture.png" not in snap_json
    assert secret_bytes.decode("latin-1") not in snap_json
    assert "SECRET-CAPTURE-BYTES" not in snap_json
    assert "SECOND-PRIVATE-CAPTURE" not in snap_json
    assert "evil.example" not in snap_json
    assert "203.0.113.5" not in snap_json


# ---------------------------------------------------------------------------
# 3. Real-Time Cost Arbitrage Meter v2
# ---------------------------------------------------------------------------


def test_cost_arbitrage_v2_empty_repo_fields(tmp_path: Path) -> None:
    report = collect_cost_arbitrage(tmp_path, since="all")
    assert report["observed"] is False
    assert report["usd_saved"] == 0.0
    assert report["cache_hit_rate"] == 0.0
    assert report["jev_calls"] == 0
    assert report["s0_blood_zero_cost_calls"] == 0
    assert report["jev_chain"]["observed"] is False
    assert report["jev_chain"]["valid"] is False

    totals = report["totals"]
    assert totals["usd_saved"] == 0.0
    assert totals["cache_hit_rate"] == 0.0
    assert totals["jev_calls"] == 0
    assert totals["s0_blood_zero_cost_calls"] == 0


def test_cost_arbitrage_v2_valid_hash_chain_and_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 12, 29, 21, 0, 0, tzinfo=timezone.utc)
    ts = now.isoformat().replace("+00:00", "Z")
    ops = tmp_path / ".ops"

    h1 = _sha256_hex("jev-receipt-1")
    h2 = _sha256_hex("jev-receipt-2")
    h3 = _sha256_hex("jev-receipt-3")

    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {"ts_utc": ts, "cost_usd_est": 0.001, "cache_hit": True, "prev_receipt_sha256": _GENESIS_SHA256, "receipt_sha256": h1},
            {"ts_utc": ts, "cost_usd_est": 0.001, "cache_hit": False, "prev_receipt_sha256": h1, "receipt_sha256": h2},
            {"ts_utc": ts, "cost_usd_est": 0.001, "cache_savings_usd": 0.0004, "prev_receipt_sha256": h2, "receipt_sha256": h3},
        ],
    )
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {"ts_utc": ts, "kind": "native_blood", "state": "completed", "cost_usd": 0.0},
            {"ts_utc": ts, "kind": "native_blood", "state": "completed", "cost_usd": 0.0},
        ],
    )
    _write_jsonl(
        ops / "openrouter" / "receipts.jsonl",
        [
            {"ts_utc": ts, "cost_usd": 0.005, "cache_savings_usd": 0.002, "cache_hit": True},
        ],
    )

    report = collect_cost_arbitrage(tmp_path, since="24h", now=now)
    assert report["observed"] is True
    assert report["jev_chain"]["observed"] is True
    assert report["jev_chain"]["valid"] is True
    assert report["jev_chain"]["verified_links"] == 3
    assert report["jev_chain"]["broken_links"] == 0
    assert report["jev_chain"]["head_sha256"] == h3

    # 3 Jev S1 + 1 OpenRouter S2 = 4 S1/S2 calls, 3 cache hits -> 0.75
    assert report["jev_calls"] == 3
    assert report["s0_blood_zero_cost_calls"] == 2
    assert report["cache_hit_rate"] == pytest.approx(0.75, abs=1e-6)
    assert report["usd_saved"] >= report["totals"]["cache_savings_usd"]
    assert report["usd_saved"] > 0.0

    for key in ("usd_saved", "cache_hit_rate", "jev_calls", "s0_blood_zero_cost_calls"):
        assert report["totals"][key] == report[key]

    summary = format_cost_summary(report)
    assert "usd_saved=" in summary
    assert "cache_hit_rate=75.0%" in summary
    assert "jev_calls=3" in summary
    assert "s0_blood_zero_cost_calls=2" in summary
    assert "valid=True" in summary

    rc = cli_main(["cost", "--json", "--repo", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    cli_report = json.loads(out.out)
    assert cli_report["jev_chain"]["valid"] is True
    assert cli_report["jev_calls"] == 3
    assert cli_report["s0_blood_zero_cost_calls"] == 2


def test_cost_arbitrage_v2_detects_tampered_jev_hash_chain(tmp_path: Path) -> None:
    ts = "2026-12-29T21:00:00Z"
    h1 = _sha256_hex("ok-1")
    h2 = _sha256_hex("tampered-2")
    _write_jsonl(
        tmp_path / ".ops" / "jev_receipts.jsonl",
        [
            {"ts_utc": ts, "cost_usd_est": 0.001, "prev_receipt_sha256": _GENESIS_SHA256, "receipt_sha256": h1},
            {"ts_utc": ts, "cost_usd_est": 0.001, "prev_receipt_sha256": _sha256_hex("wrong-prev"), "receipt_sha256": h2},
        ],
    )

    report = collect_cost_arbitrage(tmp_path, since="all")
    chain = report["jev_chain"]
    assert chain["observed"] is True
    assert chain["valid"] is False
    assert chain["verified_links"] == 1
    assert chain["broken_links"] == 1
    assert chain["head_sha256"] == h2


# ---------------------------------------------------------------------------
# 4. All 3 Views (CLI JSON, TUI, Local Web HTML) + Loopback Enforcement
# ---------------------------------------------------------------------------


def test_all_three_views_and_loopback_auth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_substrates_ops(tmp_path)
    _seed_ghost_hands_leases(tmp_path)
    ts = "2026-12-29T21:00:00Z"
    _write_jsonl(
        tmp_path / ".ops" / "jev_receipts.jsonl",
        [
            {
                "ts_utc": ts,
                "cost_usd_est": 0.001,
                "cache_savings_usd": 0.0005,
                "cache_hit": True,
                "prev_receipt_sha256": _GENESIS_SHA256,
                "receipt_sha256": _sha256_hex("view-1"),
            }
        ],
    )
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [{"ts_utc": ts, "kind": "native_blood", "state": "completed", "cost_usd": 0.0}],
    )

    # View 1: CLI JSON
    rc = cli_main(["ui", "--once", "--json", "--no-prs", "--repo", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    snap = json.loads(out.out)
    assert snap["substrates"]["openrouter_squad"]["mind_count"] == 1000
    assert len(snap["ghost_hands"]["leases"]) == 4
    assert snap["cost"]["jev_calls"] == 1
    assert snap["cost"]["s0_blood_zero_cost_calls"] == 1
    assert snap["cost"]["jev_chain"]["valid"] is True

    # View 2: ANSI TUI (plain mode for exact substring checks)
    tui_text = render_tui(snap, use_color=False)
    assert "[3-Substrate Topology]" in tui_text
    assert "Codex Astra Sniper Pool" in tui_text
    assert "OpenRouter :floor Squad" in tui_text
    assert "minds=1000" in tui_text
    assert "lease-loopback-1" in tui_text
    assert "cul-desktop-1" in tui_text
    assert "TIER-B-PAUSED" in tui_text
    assert "evil.example" not in tui_text
    assert "usd_saved:" in tui_text
    assert "cache_hit_rate:" in tui_text
    assert "jev_calls:" in tui_text
    assert "s0_blood_zero_cost_calls:" in tui_text

    # View 3: Local Web HTML + loopback/auth check on /api/substrates
    with _running_server(tmp_path, host="127.0.0.1", include_prs=False) as (server, base_url, token):
        assert server.server_address[0] == "127.0.0.1"
        unauth_sub, _, _ = _http_get(f"{base_url}/api/substrates")
        assert unauth_sub == 401

        status, headers, html = _http_get(f"{base_url}/?token={token}")
        assert status == 200
        assert "text/html" in headers.get("content-type", "")
        assert 'id="card-substrates"' in html
        assert 'id="card-ghost"' in html
        assert 'id="card-cost"' in html

        lower = html.lower()
        assert "https://" not in lower
        assert "evil.example" not in lower
        assert "203.0.113.5" not in lower
        assert not re.search(r"<script\b[^>]*\bsrc\s*=", lower)
        assert not re.search(r"<link\b[^>]*\bhref\s*=", lower)
        for cdn in ("cdn.", "unpkg.com", "jsdelivr.net", "googleapis.com", "cdnjs.cloudflare.com"):
            assert cdn not in lower
