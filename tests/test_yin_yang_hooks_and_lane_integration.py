"""Tests for Rev 65 Yin-Yang Hook Accelerators, SessionStart readiness, and L0-L4 lane synthesis."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_local_module(name: str, rel_path: str) -> Any:
    path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ha = _load_local_module("fractalpus.intel.hook_accelerators", "fractalpus/intel/hook_accelerators.py")
session_start = _load_local_module("_worktree_session_start", "hooks/session_start.py")


class _MockOpenRouterServer:
    """Local loopback HTTPServer recording requests and returning deterministic OpenRouter responses."""

    def __init__(self, reply_text: str, status_code: int = 200) -> None:
        self.reply_text = reply_text
        self.status_code = status_code
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                outer.requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": json.loads(raw) if raw else {},
                    }
                )
                payload = {
                    "choices": [
                        {"message": {"role": "assistant", "content": outer.reply_text}}
                    ]
                }
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(outer.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockOpenRouterServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def test_summarize_spooled_output_redacts_caches_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha._SUMMARY_MEM_CACHE.clear()
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)

    fake_secret = "sk-or-" + "v1-supersecretkey1234567890"
    fake_home = str(Path.home())
    filler = "INFO: running integration step...\n" * 400
    raw_log = (
        f"{filler}"
        f"Leak check: token={fake_secret} path={fake_home}/secret_project/app.py\n"
        f"FAILED tests/test_core.py::test_checkout - AssertionError: expected 200 got 500\n"
        f"File \"fractalpus/core.py\", line 42, in checkout\n"
    )
    assert len(raw_log.encode("utf-8")) > 8192

    reply = (
        "Root failure: AssertionError expected 200 got 500\n"
        "Ref: fractalpus/core.py:42\n"
        "Target: tests/test_core.py::test_checkout"
    )
    with _MockOpenRouterServer(reply) as srv:
        res1 = ha.summarize_spooled_output(
            raw_log,
            spool_path=tmp_path / "spool.log",
            cache_dir=tmp_path,
            api_key="test-openrouter-key",
            base_url=srv.url,
        )
        assert res1["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res1["cache_hit"] is False
        assert len(res1["lines"]) <= 8
        assert "AssertionError" in res1["digest"]
        assert len(srv.requests) == 1

        # Verify pre-egress redaction stripped fake secret & user home path.
        sent_user_msg = srv.requests[0]["body"]["messages"][1]["content"]
        assert fake_secret not in sent_user_msg
        assert "[REDACTED_API_KEY]" in sent_user_msg
        assert fake_home not in sent_user_msg
        assert "<USER_HOME>" in sent_user_msg

        # Second call with same content hits SHA-256 cache with zero HTTP calls.
        res2 = ha.summarize_spooled_output(
            raw_log,
            spool_path=tmp_path / "spool.log",
            cache_dir=tmp_path,
            api_key="test-openrouter-key",
            base_url=srv.url,
        )
        assert res2["cache_hit"] is True
        assert res2["digest"] == res1["digest"]
        assert len(srv.requests) == 1

    # Fail-open when unconfigured / offline (no API key).
    ha._SUMMARY_MEM_CACHE.clear()
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(ha, "resolve_openrouter_api_key", lambda api_key=None: api_key or "")
    res_s0 = ha.summarize_spooled_output(raw_log, spool_path=tmp_path / "spool.log")
    assert res_s0["engine"] == ha.ENGINE_S0_DETERMINISTIC
    assert len(res_s0["lines"]) <= 8
    assert "AssertionError" in res_s0["root_failure"]


def test_synthesize_lane_briefing_bounds_words_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(ha, "resolve_openrouter_api_key", lambda api_key=None: api_key or "")

    short_ctx = "AST cones safe. No scars. Proceed with PR."
    res_short = ha.synthesize_lane_briefing(short_ctx)
    assert res_short["engine"] == ha.ENGINE_S0_COMPACT
    assert res_short["compressed"] is False

    long_ctx = " ".join(f"constraint_{i}" for i in range(220))
    res_fallback = ha.synthesize_lane_briefing(long_ctx, max_words=150)
    assert res_fallback["engine"] == ha.ENGINE_S0_COMPACT
    assert res_fallback["compressed"] is True
    assert res_fallback["word_count"] <= 150

    # With embedded S2 loopback server, response is also bounded <=150 words.
    verbose_reply = " ".join(f"word{i}" for i in range(180))
    with _MockOpenRouterServer(verbose_reply) as srv:
        res_s2 = ha.synthesize_lane_briefing(
            long_ctx,
            max_words=150,
            api_key="test-key",
            base_url=srv.url,
        )
        assert res_s2["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res_s2["compressed"] is True
        assert res_s2["word_count"] <= 150


def test_distill_trace_candidates_emits_valid_json_structure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    traces = [
        {"tool": "run_command", "error": "AssertionError: missing schema field"},
        "pytest -q tests/test_core.py",
    ]
    # Deterministic S0 path
    monkeypatch.setattr(ha, "resolve_openrouter_api_key", lambda api_key=None: api_key or "")
    s0 = ha.distill_trace_candidates(traces)
    assert s0["schema_version"] == "trace_distill.v1"
    assert s0["read_only"] is True
    assert isinstance(s0["arrival_tablets"], list) and len(s0["arrival_tablets"]) >= 1
    assert isinstance(s0["smartscripts"], list) and len(s0["smartscripts"]) >= 1
    assert json.loads(json.dumps(s0)) == s0

    # Embedded S2 path
    s2_reply = json.dumps(
        {
            "arrival_tablets": [{"title": "schema-guard", "lesson": "validate fields", "severity": "high"}],
            "smartscripts": [{"id": "core-test", "description": "run core tests", "command_template": "pytest -q"}],
        }
    )
    with _MockOpenRouterServer(s2_reply) as srv:
        s2 = ha.distill_trace_candidates(traces, api_key="test-key", base_url=srv.url)
        assert s2["engine"] == ha.ENGINE_EMBEDDED_S2
        assert s2["read_only"] is True
        assert s2["arrival_tablets"][0]["title"] == "schema-guard"
        assert s2["smartscripts"][0]["id"] == "core-test"


def test_session_start_triad_readiness_fast_and_never_leaks_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_val = "sk-or-" + "v1-never-leak-this-secret-9999"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret_val)

    t0 = time.perf_counter()
    hint_ready = session_start.build_triad_readiness_hint()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0
    assert "Triad: Blood S0 | Jev S1 | DeepSeek V4.1-1214 S2 (ready)" == hint_ready
    assert secret_val not in hint_ready

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    hint_unset = session_start.build_triad_readiness_hint()
    assert "set OPENROUTER_API_KEY" in hint_unset
    assert "$0.02/1M" in hint_unset


def test_bus_launch_pre_dispatch_binding_records_triad_briefing_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.bus import launch as bus_launch

    monkeypatch.setattr(ha, "resolve_openrouter_api_key", lambda api_key=None: "")
    bound_prompt, meta, _ov, _ov_id = bus_launch._bind_pre_dispatch_context(
        object(),
        prompt_text="Execute scoped sniper fix.",
        slot="sniper-test",
        level="l2",
        role="builder",
        norm_bus_lvl="l2",
        task_family="general",
        tags=[],
        title="Test Launch",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=None,
        architect_cones_summary={"overall_risk_band": "low", "safe_for_parallel_dispatch": True},
    )
    assert meta["triad_briefing_engine"] == ha.ENGINE_S0_COMPACT
    assert "AST Conflict Cones" in bound_prompt


def test_hook_isolation_canary_passes_strict() -> None:
    canary_script = _REPO_ROOT / "fractalpus" / "hook_isolation_canary.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(canary_script),
            "--plugin-root",
            str(_REPO_ROOT),
            "--strict",
            "--json",
        ],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Canary failed: {proc.stdout}\n{proc.stderr}"
    data = json.loads(proc.stdout)
    assert data.get("ok") is True or data.get("passed") == data.get("total")
