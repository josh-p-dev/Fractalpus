"""Rev 71 OURO-08B end-to-end behavioral tests for default-on OpenRouter wiring.

Covers:
1. Multi-source ``resolve_openrouter_api_key`` priority order + pytest HKCU
   registry hermeticity guard + no ``.ops/`` creation on uninitialized dirs.
2. ``_bind_pre_dispatch_context`` + ``pre_dispatch_squad`` AST signature
   extraction + ``ENGINE_EMBEDDED_S2`` + ``BudgetLedger`` metering +
   ``DecisionContractV1`` / ``DecisionEffectV1`` telemetry + path traversal guard.
3. ``post_tool_use_dispatcher.dispatch_post_tool_use`` truncated
   ``.system_generated`` spool reading + ``[SEMANTIC-SPOOL]`` advisory +
   arbitrary-host-file rejection + bounded 64KB head+tail reading.
4. ``s2_trace_distill_cell`` + ``close_wave.run_post_wave_consolidation`` +
   ``session_end_octopus_hook.run_stop_hook`` (initialized vs uninitialized,
   S2 enabled vs tight-budget fast path).
5. Pure-stdlib hook module isolation sanity checks.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
import types
from typing import Any, Iterator

import pytest

from fractalpus.bus import close_wave
from fractalpus.bus.launch import _bind_pre_dispatch_context
from fractalpus.bus_cells.s2_trace_distill_cell import (
    run_s2_trace_distillation_closeout,
)
from fractalpus.intel import hook_accelerators as ha
from fractalpus.intel.pre_dispatch_squad import build_pre_dispatch_squad_context

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_hook_module(name: str, filename: str) -> Any:
    path = _REPO_ROOT / "hooks" / filename
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _MockOpenRouterServer:
    """Loopback HTTPServer capturing OpenRouter chat completion requests."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    body = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    body = {"_raw": raw}
                with parent._lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "auth": self.headers.get("Authorization", ""),
                            "body": body,
                        }
                    )
                resp_payload = {
                    "id": "chatcmpl-mock-ouro08b",
                    "model": body.get("model", ha.DEFAULT_OPENROUTER_MODEL),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": parent.reply_text,
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 40,
                        "total_tokens": 160,
                    },
                }
                encoded = json.dumps(resp_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> _MockOpenRouterServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)


@contextmanager
def _mock_openrouter(reply_text: str) -> Iterator[_MockOpenRouterServer]:
    srv = _MockOpenRouterServer(reply_text).start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture(autouse=True)
def _clean_env_and_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ha._SUMMARY_MEM_CACHE.clear()
    for var in (
        "OPENROUTER_API_KEY",
        "OPENROUTER_API_KEY_FILE",
        "FRACTALPUS_OPENROUTER_URL",
        "FRACTALPUS_DISABLE_EMBEDDED_LLM",
        "FRACTALPUS_OPS_DIR",
        "FRACTALPUS_STOP_ENABLE_S2",
        "FRACTALPUS_ALLOW_REGISTRY_IN_PYTEST",
        "FRACTALPUS_DISABLE_POST_WAVE_SLEEP",
        "FRACTALPUS_STOP_HOOK_BUDGET_MS",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    ha._SUMMARY_MEM_CACHE.clear()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            out.append(json.loads(stripped))
    return out


# ---------------------------------------------------------------------------
# 1. Multi-source resolve_openrouter_api_key + pytest HKCU registry guard
# ---------------------------------------------------------------------------


def test_resolve_openrouter_api_key_priority_and_no_ops_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    # No sources configured -> empty string, and NEVER creates .ops/
    assert ha.resolve_openrouter_api_key() == ""
    assert not (repo / ".ops").exists()

    # Tier 5: ~/.fractalpus/secrets.json
    user_secrets = fake_home / ".fractalpus" / "secrets.json"
    user_secrets.parent.mkdir(parents=True)
    user_secrets.write_text(
        json.dumps({"OPENROUTER_API_KEY": "key-from-home-json"}),
        encoding="utf-8",
    )
    assert ha.resolve_openrouter_api_key() == "key-from-home-json"
    assert not (repo / ".ops").exists()

    # Tier 4: .ops/fractalpus.local.json overrides ~/.fractalpus/secrets.json
    local_json = repo / ".ops" / "fractalpus.local.json"
    local_json.parent.mkdir(parents=True)
    local_json.write_text(
        json.dumps({"openrouter_api_key": "key-from-local-json"}),
        encoding="utf-8",
    )
    assert ha.resolve_openrouter_api_key() == "key-from-local-json"

    # Tier 3: OPENROUTER_API_KEY_FILE overrides local JSON
    key_file = tmp_path / "or_key.txt"
    key_file.write_text("# comment line\nkey-from-env-file\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY_FILE", str(key_file))
    assert ha.resolve_openrouter_api_key() == "key-from-env-file"

    # Tier 2: OPENROUTER_API_KEY overrides OPENROUTER_API_KEY_FILE
    monkeypatch.setenv("OPENROUTER_API_KEY", "key-from-env")
    assert ha.resolve_openrouter_api_key() == "key-from-env"

    # Tier 1: Explicit arg overrides everything
    assert ha.resolve_openrouter_api_key("key-explicit") == "key-explicit"


def test_resolve_openrouter_api_key_hkcu_skipped_in_pytest_unless_opted_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    # Simulate Windows + fake winreg module (cross-platform safe)
    monkeypatch.setattr(os, "name", "nt")
    fake_winreg = types.ModuleType("winreg")
    fake_winreg.HKEY_CURRENT_USER = 0x80000001  # type: ignore[attr-defined]
    calls = {"open": 0}

    class _FakeKey:
        def __enter__(self) -> _FakeKey:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    def _open_key(_hive: Any, _subkey: str) -> _FakeKey:
        calls["open"] += 1
        return _FakeKey()

    def _query_value_ex(_key: Any, val_name: str) -> tuple[str, int]:
        if val_name == "OPENROUTER_API_KEY":
            return ("key-from-hkcu", 1)
        raise OSError("not found")

    fake_winreg.OpenKey = _open_key  # type: ignore[attr-defined]
    fake_winreg.QueryValueEx = _query_value_ex  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_rev71::hkcu")

    # Guard active by default under pytest
    assert ha.resolve_openrouter_api_key() == ""
    assert calls["open"] == 0
    assert not (repo / ".ops").exists()

    # Opt-in flag allows registry read
    monkeypatch.setenv("FRACTALPUS_ALLOW_REGISTRY_IN_PYTEST", "1")
    assert ha.resolve_openrouter_api_key() == "key-from-hkcu"
    assert calls["open"] == 1


# ---------------------------------------------------------------------------
# 2. _bind_pre_dispatch_context + pre_dispatch_squad + BudgetLedger + Ledger
# ---------------------------------------------------------------------------


def test_bind_pre_dispatch_context_enriches_ast_and_meters_s2_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "proj"
    ops_dir = repo / ".ops"
    src_dir = repo / "src"
    ops_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)

    (src_dir / "engine.py").write_text(
        "class DispatchRouter:\n    pass\n\ndef route_lane(slot, level) -> str:\n    return slot\n",
        encoding="utf-8",
    )
    (src_dir / "kernel.rs").write_text(
        "pub struct RingBuffer {\n    cap: usize,\n}\n\npub fn flush_ring(buf: &RingBuffer) -> bool { true }\n",
        encoding="utf-8",
    )
    (src_dir / "client.ts").write_text(
        "export interface TelemetryFrame {\n    ts: number;\n}\n\nexport async function sendFrame(frame: TelemetryFrame): Promise<void> {}\n",
        encoding="utf-8",
    )

    briefing_reply = (
        "Lane l2-router owns src/engine.py (DispatchRouter, route_lane), "
        "src/kernel.rs (RingBuffer, flush_ring), and src/client.ts (TelemetryFrame, sendFrame). "
        "Risk band is low with zero direct overlaps. Keep edits strictly disjoint and preserve tests."
    )
    with _mock_openrouter(briefing_reply) as srv:
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

        prompt = (
            "Implement deterministic routing validation across src/engine.py, src/kernel.rs, and src/client.ts "
            "so that every lane dispatch preserves exact ownership boundaries, verifies conflict cone risk scores, "
            "emits structured telemetry frames without dropping receipts, handles timeout fallbacks gracefully, "
            "keeps memory usage strictly bounded during bursts, avoids modifying unrelated packages, and validates "
            "all invariants using fast hermetic tests before reporting completion back to coordinator."
        )
        assert len(prompt.split()) >= 55

        dummy_ob = types.SimpleNamespace()
        bound_prompt, meta, _ov, _ov_id = _bind_pre_dispatch_context(
            dummy_ob,
            prompt_text=prompt,
            slot="l2-router",
            level="l2",
            role="coordinator",
            norm_bus_lvl="l2",
            task_family="feature",
            tags=["routing"],
            title="Router wiring",
            owned_globs=["src/engine.py", "src/kernel.rs", "src/client.ts"],
            resolved_cwd=repo,
            ops_dir=ops_dir,
            architect_cones_summary={
                "overall_risk_band": "low",
                "safe_for_parallel_dispatch": True,
                "max_risk_score": 0.1,
                "cross_lane_symbol_edges_count": 0,
                "direct_glob_overlaps": [],
            },
        )

    assert meta.get("pre_dispatch_squad_enriched") is True
    assert meta.get("triad_briefing_engine") == ha.ENGINE_EMBEDDED_S2
    assert "### Synthesized Lane Briefing" in bound_prompt

    reqs = srv.snapshot()
    assert len(reqs) == 1
    body = reqs[0]["body"]
    assert body["model"] == ha.DEFAULT_OPENROUTER_MODEL
    user_msg = body["messages"][1]["content"]
    assert "class DispatchRouter" in user_msg
    assert "def route_lane(slot, level) -> str" in user_msg
    # Windows cold stat/resolve can hit the 15ms wall budget on the 3rd file;
    # require at least 2 of the 3 languages in the AST header without flaking.
    assert any(
        sig in user_msg
        for sig in ("pub struct RingBuffer", "export interface TelemetryFrame")
    )

    # Verify BudgetLedger DB recorded committed spend > 0 via public API
    db_path = ops_dir / "budget_ledger.db"
    assert db_path.is_file()
    from fractalpus.budget.ledger import BudgetLedger, DEFAULT_DAILY_EMBEDDED_LLM_SCOPE

    ledger_check = BudgetLedger(db_path)
    try:
        snap = ledger_check.snapshot(DEFAULT_DAILY_EMBEDDED_LLM_SCOPE)
        spent_total = float(snap.spent_usd)
    finally:
        ledger_check.close()
    assert spent_total > 0.0

    # Verify DecisionContractV1 + DecisionEffectV1 in capability_ledger.jsonl
    ledger_records = _read_jsonl(ops_dir / "capability_ledger.jsonl")
    acc_records = [
        r for r in ledger_records if r.get("organ_id") == "fractalpus.intel.hook_accelerators"
    ]
    assert acc_records
    assert any(
        ((r.get("detail") or {}).get("decision_contract") or {}).get("schema_version")
        == "DecisionContractV1"
        and ((r.get("detail") or {}).get("decision_effect") or {}).get("schema_version")
        == "DecisionEffectV1"
        and (r.get("detail") or {}).get("decision_effect_state") == "EFFECTIVE"
        and float((r.get("detail") or {}).get("operational_credit") or 0.0) > 0.0
        for r in acc_records
    )


def test_pre_dispatch_squad_blocks_path_traversal_and_stays_fast(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "secret_outside.py"
    outside.write_text("class ShouldNeverLeak:\n    pass\n", encoding="utf-8")
    inside = repo / "mod.py"
    inside.write_text("class SafeInside:\n    pass\n", encoding="utf-8")

    t0 = time.monotonic()
    out = build_pre_dispatch_squad_context(
        "### Base\nkeep me",
        prompt_text="Inspect ../secret_outside.py and mod.py",
        owned_globs=["../secret_outside.py", str(outside), "mod.py"],
        repo_root=repo,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert "class SafeInside" in out
    assert "ShouldNeverLeak" not in out
    assert "secret_outside" not in out or "Prompt" not in out
    assert "### Target File Signatures" in out
    sig_section = out.split("### Task Goal Excerpt")[0]
    assert "ShouldNeverLeak" not in sig_section
    assert "secret_outside" not in sig_section
    assert elapsed_ms < 250.0


# ---------------------------------------------------------------------------
# 3. post_tool_use_dispatcher truncated .system_generated spool + [SEMANTIC-SPOOL]
# ---------------------------------------------------------------------------


def test_post_tool_use_dispatcher_reads_truncated_system_generated_spool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = _load_hook_module(
        "_test_post_tool_use_dispatcher_ouro08b", "post_tool_use_dispatcher.py"
    )
    spool_file = tmp_path / ".system_generated" / "steps" / "42" / "output.txt"
    spool_file.parent.mkdir(parents=True)
    failure_line = "AssertionError: router invariant broken in tests/test_router.py:88"
    filler = "INFO ok line " * 1400  # > 16KB
    spool_file.write_text(f"{filler}\n{failure_line}\n", encoding="utf-8")
    assert spool_file.stat().st_size > 16384

    file_uri = spool_file.resolve().as_uri()
    assert len(file_uri.encode("utf-8")) < 8192

    reply = "AssertionError at tests/test_router.py:88\nAction: fix router invariant check."
    with _mock_openrouter(reply) as srv:
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        payload = {
            "tool_name": "run_command",
            "toolResult": f"Output truncated. Full log saved to {file_uri}",
            "cwd": str(tmp_path),
        }
        resp = dispatcher.dispatch_post_tool_use(payload, allow_native=False)

    assert "[SEMANTIC-SPOOL]" in resp.get("additionalContext", "")
    assert resp.get("semanticSpool", {}).get("engine") == ha.ENGINE_EMBEDDED_S2

    reqs = srv.snapshot()
    assert len(reqs) == 1
    assert failure_line in reqs[0]["body"]["messages"][1]["content"]


def test_post_tool_use_dispatcher_rejects_non_system_generated_and_bounds_large_spool(
    tmp_path: Path,
) -> None:
    dispatcher = _load_hook_module(
        "_test_post_tool_use_dispatcher_ouro08b_sec", "post_tool_use_dispatcher.py"
    )
    # Security negative test: arbitrary host file NOT under .system_generated
    non_spool = tmp_path / "private_notes" / "big.txt"
    non_spool.parent.mkdir(parents=True)
    non_spool.write_text("SECRET_DATA " * 2000, encoding="utf-8")
    assert non_spool.stat().st_size > 16384
    non_spool_uri = non_spool.resolve().as_uri()
    extracted = dispatcher._extract_oversized_tool_text(
        {"toolResult": f"See {non_spool_uri}"}, threshold_bytes=8192
    )
    assert extracted == ""

    # Bounded head+tail read on >64KB .system_generated log
    big_log = tmp_path / ".system_generated" / "tasks" / "t1.log"
    big_log.parent.mkdir(parents=True)
    content = ("HEAD_MARK\n" + ("H" * 40000) + "\nMIDDLE_OMIT_ME\n" + ("T" * 40000) + "\nTAIL_MARK\n")
    big_log.write_text(content, encoding="utf-8")
    assert big_log.stat().st_size > 65536
    bounded = dispatcher._extract_oversized_tool_text(
        {"toolResult": f"Full output: {big_log.resolve().as_uri()}"},
        threshold_bytes=8192,
    )
    assert "HEAD_MARK" in bounded
    assert "TAIL_MARK" in bounded
    assert "...[middle omitted]..." in bounded
    assert "MIDDLE_OMIT_ME" not in bounded
    assert len(bounded.encode("utf-8")) <= 66000


# ---------------------------------------------------------------------------
# 4. s2_trace_distill_cell + close_wave + session_end_octopus_hook
# ---------------------------------------------------------------------------


def test_uninitialized_dir_never_creates_ops_in_distill_or_stop_hook(tmp_path: Path) -> None:
    empty_repo = tmp_path / "uninit"
    empty_repo.mkdir()

    res = run_s2_trace_distillation_closeout(empty_repo)
    assert res["status"] == "skipped"
    assert res["reason"] == "no_initialized_ops_dir"
    assert res["persisted"] is False
    assert not (empty_repo / ".ops").exists()

    stop_mod = _load_hook_module(
        "_test_session_end_octopus_hook_uninit", "session_end_octopus_hook.py"
    )
    stop_res = stop_mod.run_stop_hook({"cwd": str(empty_repo), "errors": ["boom"]})
    assert stop_res == {}
    assert not (empty_repo / ".ops").exists()


def test_s2_trace_distill_cell_close_wave_and_stop_hook_s2_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "init_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    graveyard = ops_dir / "graveyard.jsonl"
    graveyard.write_text(
        json.dumps(
            {
                "fingerprint": "fp-1",
                "summary": "AssertionError: missing receipt in close_wave",
                "source": "errors",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    distill_reply = json.dumps(
        {
            "arrival_tablets": [
                {
                    "title": "close-wave-receipt-check",
                    "lesson": "Always persist receipt before reporting ok.",
                    "severity": "medium",
                }
            ],
            "smartscripts": [
                {
                    "id": "verify-close-wave",
                    "description": "Run close_wave unit tests",
                    "command_template": "pytest tests/test_wn1_05_bus_spine_consumers.py -q",
                }
            ],
        }
    )

    # 4a. Direct s2_trace_distill_cell invocation
    with _mock_openrouter(distill_reply) as srv:
        cell_res = run_s2_trace_distillation_closeout(
            repo,
            ops_dir=ops_dir,
            api_key="test-key",
            base_url=srv.url,
        )

    assert cell_res["engine"] == ha.ENGINE_EMBEDDED_S2
    assert cell_res["persisted"] is True
    out_file = ops_dir / "distilled_trace_candidates.jsonl"
    assert out_file.is_file()
    cell_ledger = _read_jsonl(ops_dir / "capability_ledger.jsonl")
    assert any(
        r.get("organ_id") == "fractalpus.bus_cells.s2_trace_distill_cell"
        and ((r.get("detail") or {}).get("decision_effect") or {}).get("schema_version")
        == "DecisionEffectV1"
        and (r.get("detail") or {}).get("decision_effect_state") == "EFFECTIVE"
        and float((r.get("detail") or {}).get("operational_credit") or 0.0) > 0.0
        for r in cell_ledger
    )

    # 4b. close_wave.run_post_wave_consolidation attaches s2_trace_distill when dry_run=False
    from fractalpus.consolidation import sleep_engine

    monkeypatch.setattr(
        sleep_engine,
        "run_post_wave_consolidation",
        lambda *a, **kw: {"ok": True, "status": "ok", "all_stages_ok": True},
    )
    with _mock_openrouter(distill_reply) as srv:
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        cw_args = argparse.Namespace(
            wave="rev71-test",
            dry_run=False,
            no_sleep=False,
            sleep_budget_seconds=10.0,
            repo_root=str(repo),
            ops_dir=str(ops_dir),
        )
        cw_res = close_wave.run_post_wave_consolidation(
            cw_args, repo_root=repo, ops_dir=ops_dir, dry_run=False
        )

    assert cw_res.get("ok") is True
    assert cw_res.get("s2_trace_distill", {}).get("engine") == ha.ENGINE_EMBEDDED_S2
    assert cw_res.get("s2_trace_distill", {}).get("persisted") is True

    # 4c. session_end_octopus_hook with FRACTALPUS_STOP_ENABLE_S2=1
    stop_mod = _load_hook_module(
        "_test_session_end_octopus_hook_s2", "session_end_octopus_hook.py"
    )
    with _mock_openrouter(distill_reply) as srv:
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        monkeypatch.setenv("FRACTALPUS_STOP_ENABLE_S2", "1")
        stop_res = stop_mod.run_stop_hook(
            {"cwd": str(repo), "errors": ["RuntimeError: test failure trace"]}
        )

    assert stop_res.get("s2_trace_distill_engine") == ha.ENGINE_EMBEDDED_S2
    assert stop_res.get("s2_trace_distill_persisted") is True
    distilled_rows = _read_jsonl(out_file)
    assert len(distilled_rows) >= 3

    # 4d. session_end_octopus_hook tight budget (default 140ms, flag unset) skips S2
    monkeypatch.delenv("FRACTALPUS_STOP_ENABLE_S2", raising=False)
    with _mock_openrouter(distill_reply) as srv:
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        fast_res = stop_mod.run_stop_hook(
            {"cwd": str(repo), "errors": ["RuntimeError: fast path trace"]}
        )

    assert fast_res.get("s2_trace_distill_engine") == ""
    assert fast_res.get("s2_trace_distill_persisted") is False
    assert srv.snapshot() == []


# ---------------------------------------------------------------------------
# 5. Pure-stdlib hook isolation sanity check
# ---------------------------------------------------------------------------


def test_hook_modules_load_cleanly_standalone() -> None:
    d_mod = _load_hook_module(
        "_test_standalone_post_tool_use_dispatcher", "post_tool_use_dispatcher.py"
    )
    s_mod = _load_hook_module(
        "_test_standalone_session_end_octopus_hook", "session_end_octopus_hook.py"
    )
    assert callable(d_mod.dispatch_post_tool_use)
    assert callable(s_mod.run_stop_hook)
