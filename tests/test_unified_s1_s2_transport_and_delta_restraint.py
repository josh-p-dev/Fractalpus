"""Proof-of-contract tests for #3125 (E4-S4):
1. BudgetLedger never re-seeds legacy $1/$2/$0.5 scope_caps and reconciles stale rows under uncapped config.
2. gh_portal.py routes 100% of OpenRouter S2 calls through unified OpenRouterClient (provider.sort='price').
3. SemanticDeltaRestraint strips clock/UUID/nonce entropy, hits cache with 0 redundant calls, and records flip-vs-hold telemetry.
"""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
import threading
from unittest.mock import patch

from fractalpus.board import gh_portal
from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS,
    DEFAULT_DAILY_JEV_CAP_USD,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DAILY_JEV_WINDOW_SECONDS,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
    DEFAULT_DOGFOOD_RUN_CAP_USD,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    BudgetLedger,
)
from fractalpus.intel.openrouter_client import IntelResult, OpenRouterClient
from fractalpus.jev_cells.delta_restraint import (
    SemanticDeltaRestraint,
    semantic_digest,
    strip_clock_entropy,
)


def _seed_legacy_caps_raw_sqlite(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scope_caps (
                scope_key TEXT PRIMARY KEY,
                cap_usd TEXT NOT NULL,
                window_seconds TEXT
            )
            """
        )
        rows = [
            (DEFAULT_DAILY_EMBEDDED_LLM_SCOPE, str(DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD), str(int(DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS))),
            (DEFAULT_DAILY_JEV_SCOPE, str(DEFAULT_DAILY_JEV_CAP_USD), str(int(DEFAULT_DAILY_JEV_WINDOW_SECONDS))),
            (DEFAULT_DOGFOOD_RUN_SCOPE, str(DEFAULT_DOGFOOD_RUN_CAP_USD), "global"),
            (DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE, str(DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD), "global"),
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO scope_caps (scope_key, cap_usd, window_seconds) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()


def test_budget_ledger_default_init_never_seeds_legacy_caps(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"embedded_llm": {"daily_budget_usd": None}}),
        encoding="utf-8",
    )
    db_path = ops_dir / "budget_ledger.db"

    with BudgetLedger(db_path) as ledger:
        assert ledger.list_scope_caps() == {}


def test_budget_ledger_reconciles_stale_legacy_caps_and_preserves_explicit_caps(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"embedded_llm": {"daily_budget_usd": None}}),
        encoding="utf-8",
    )
    db_path = ops_dir / "budget_ledger.db"
    _seed_legacy_caps_raw_sqlite(db_path)

    # Add an explicit custom user cap that must survive reconciliation
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO scope_caps (scope_key, cap_usd, window_seconds) VALUES (?, ?, ?)",
            ("user_custom_scope", "25.0", "86400"),
        )
        conn.commit()

    with BudgetLedger(db_path) as ledger:
        caps = ledger.list_scope_caps()
        assert DEFAULT_DAILY_EMBEDDED_LLM_SCOPE not in caps
        assert DEFAULT_DAILY_JEV_SCOPE not in caps
        assert DEFAULT_DOGFOOD_RUN_SCOPE not in caps
        assert DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE not in caps
        assert caps == {"user_custom_scope": (25.0, 86400.0)}

    # Explicit user override on a legacy scope name with a non-legacy cap must also survive
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap(DEFAULT_DAILY_JEV_SCOPE, 50.0, window_seconds=86400.0)
    with BudgetLedger(db_path) as ledger:
        caps_after = ledger.list_scope_caps()
        assert caps_after[DEFAULT_DAILY_JEV_SCOPE] == (50.0, 86400.0)
        assert caps_after["user_custom_scope"] == (25.0, 86400.0)


def test_budget_ledger_high_numeric_config_also_reconciles_legacy_caps(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"embedded_llm": {"daily_budget_usd": 1000000.0}}),
        encoding="utf-8",
    )
    db_path = ops_dir / "budget_ledger.db"
    _seed_legacy_caps_raw_sqlite(db_path)

    with BudgetLedger(db_path) as ledger:
        assert ledger.list_scope_caps() == {}


def test_gh_portal_has_zero_urllib_request_and_routes_via_openrouter_client(tmp_path: Path) -> None:
    src_path = Path(gh_portal.__file__)
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("urllib"), f"Found raw urllib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("urllib"), f"Found raw urllib import: {node.module}"
    assert "urllib.request" not in source

    captured_payloads: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            payload = json.loads(raw)
            captured_payloads.append(payload)
            resp_body = {
                "model": payload["model"],
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "epic_title": "[MEGA] Unified Transport",
                                    "epic_body": "Unify S1/S2 transport.",
                                    "labels": ["type:mega-epic", "level:L0", "status:ready"],
                                    "sub_issues": [
                                        {
                                            "title": "[S0] Remove duplicate urllib",
                                            "body": "Route through OpenRouterClient.",
                                            "labels": ["type:feature", "priority:P0", "level:L2", "status:ready", "gear:S0"],
                                            "priority": "p0",
                                            "disjoint_files": ["fractalpus/board/gh_portal.py"],
                                            "gear_tag": "S0",
                                        }
                                    ],
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            }
            encoded = json.dumps(resp_body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/api/v1/chat/completions"
        client = OpenRouterClient(
            api_key="test-key-not-real",
            endpoint=endpoint,
            cache_path=tmp_path / "intel_cache.sqlite",
            cache_enabled=True,
            daily_budget_usd=None,
            auto_provider_routing=True,
            fail_open=False,
        )
        out1 = gh_portal._call_openrouter_deepseek("sys", "user prompt", client=client)
        out2 = gh_portal._call_openrouter_deepseek("sys", "user prompt", client=client)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert json.loads(out1)["epic_title"] == "[MEGA] Unified Transport"
    assert out1 == out2
    assert len(captured_payloads) == 1  # second call served from SHA-256 disk cache
    payload = captured_payloads[0]
    assert payload["provider"]["sort"] == "price"
    assert payload["provider"]["allow_fallbacks"] is True
    assert "max_tokens" not in payload
    assert "reasoning" not in payload


def test_gh_portal_default_client_instantiation_uses_openrouter_client() -> None:
    calls: list[dict] = []

    class _FakeClient:
        def __init__(self, **kwargs):
            calls.append({"init": kwargs})

        def ask_json(self, prompt, **kwargs):
            calls.append({"ask_json": kwargs, "prompt": prompt})
            return IntelResult(ok=True, text='{"ok": true}', parsed_json={"ok": True})

    with patch.object(gh_portal, "OpenRouterClient", _FakeClient):
        raw = gh_portal._call_openrouter_deepseek("sys", "usr")

    assert raw == '{"ok": true}'
    assert calls[0]["init"]["daily_budget_usd"] is None
    assert calls[0]["init"]["auto_provider_routing"] is True
    assert calls[0]["init"]["cache_enabled"] is True
    assert "max_tokens" not in calls[1]["ask_json"]


def test_semantic_delta_restraint_strips_clock_entropy_and_tracks_flip_vs_hold() -> None:
    p1 = {
        "status": "green",
        "timestamp": "2026-12-27T18:00:00Z",
        "request_id": "req-111",
        "note": "Checked at 2026-12-27T18:00:00.123Z uuid=550e8400-e29b-41d4-a716-446655440000 nonce=abc",
    }
    p2 = {
        "status": "green",
        "timestamp": "2026-12-27T19:30:45Z",
        "request_id": "req-999",
        "note": "Checked at 2026-12-27T19:30:45.999Z uuid=6ba7b810-9dad-11d1-80b4-00c04fd430c8 nonce=xyz",
    }
    assert strip_clock_entropy(p1) == strip_clock_entropy(p2)
    assert semantic_digest(p1) == semantic_digest(p2)

    restraint = SemanticDeltaRestraint()
    invocations = 0

    def _eval(val: str):
        nonlocal invocations
        invocations += 1
        return val

    # Initial semantic state
    r1 = restraint.evaluate("scope_a", p1, lambda: _eval("HOLD"))
    assert r1.cache_hit is False
    assert r1.transition == "initial"
    assert invocations == 1

    # Different wall-clock timestamp / UUID / nonce -> cache hit, 0 extra calls
    r2 = restraint.evaluate("scope_a", p2, lambda: _eval("FLIP"))
    assert r2.cache_hit is True
    assert r2.decision == "HOLD"
    assert r2.transition == "cache_hit_hold"
    assert invocations == 1

    # Genuine semantic change, same decision -> miss + hold telemetry
    p3 = {**p2, "status": "green_minor_note"}
    r3 = restraint.evaluate("scope_a", p3, lambda: _eval("HOLD"))
    assert r3.cache_hit is False
    assert r3.transition == "hold"
    assert invocations == 2

    # Genuine semantic change, decision flips -> miss + flip telemetry
    p4 = {**p2, "status": "red_ci_failure"}
    r4 = restraint.evaluate("scope_a", p4, lambda: _eval("ESCALATE"))
    assert r4.cache_hit is False
    assert r4.transition == "flip"
    assert invocations == 3

    tel = restraint.telemetry()
    assert tel.calls == 4
    assert tel.cache_hits == 1
    assert tel.cache_misses == 3
    assert tel.decisions_held == 2
    assert tel.decisions_flipped == 1
    assert tel.hit_rate == 0.25
    assert tel.flip_rate == round(1 / 3, 6)
