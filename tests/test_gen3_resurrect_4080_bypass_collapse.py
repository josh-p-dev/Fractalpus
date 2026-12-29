"""AST bypass guard and behavioral contract tests for #4127 (Part of #4080).

Verifies that ``fractalpus/intel/hook_accelerators.py`` has collapsed its raw
``urllib.request`` OpenRouter bypass onto canonical ``OpenRouterClient`` while
preserving:
- Zero raw HTTP client imports/calls (``urllib.request``, ``http.client``,
  ``requests``, ``httpx``) via Python AST inspection.
- Pre-egress Bucket-A secret and home-path redaction BEFORE reaching
  ``OpenRouterClient``.
- Universal price-sorted provider routing (``provider.sort == "price"``) with
  zero artificial ``max_tokens``, ``reasoning.effort="none"``, or USD caps.
- Fail-open fallback to deterministic S0 (``ENGINE_S0_DETERMINISTIC`` /
  ``ENGINE_S0_COMPACT``) when disabled or when ``OpenRouterClient`` fails,
  plus chronological negation preservation on truncation.
"""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from fractalpus.intel import hook_accelerators as ha
from fractalpus.intel.openrouter_client import IntelResult, OpenRouterClient

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK_ACC_PATH = _REPO_ROOT / "fractalpus" / "intel" / "hook_accelerators.py"

_FORBIDDEN_HTTP_MODULES = frozenset(
    {
        "urllib.request",
        "urllib.error",
        "http.client",
        "requests",
        "httpx",
    }
)


class _RecordingOpenRouterServer:
    """Real loopback HTTP server recording every outbound OpenRouter JSON payload."""

    def __init__(self, reply_text: str, status_code: int = 200) -> None:
        self.reply_text = reply_text
        self.status_code = status_code
        self.requests: list[dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                body = json.loads(raw) if raw else {}
                outer.requests.append({"path": self.path, "body": body})
                resp_payload = {
                    "id": "chatcmpl-4127-test",
                    "model": body.get("model", ha.DEFAULT_OPENROUTER_MODEL),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": outer.reply_text,
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 90, "completion_tokens": 25},
                }
                encoded = json.dumps(resp_payload).encode("utf-8")
                self.send_response(outer.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RecordingOpenRouterServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture(autouse=True)
def _reset_cache_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    ha._SUMMARY_MEM_CACHE.clear()
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPENROUTER_URL", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)


# ---------------------------------------------------------------------------
# 1. AST Bypass Guard
# ---------------------------------------------------------------------------


def test_hook_accelerators_ast_has_zero_raw_http_and_delegates_to_openrouter_client() -> None:
    source = _HOOK_ACC_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_HOOK_ACC_PATH))

    forbidden_imports: list[str] = []
    forbidden_calls: list[str] = []
    imports_openrouter_client = False
    calls_openrouter_client = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in _FORBIDDEN_HTTP_MODULES or name.split(".")[0] in ("requests", "httpx"):
                    forbidden_imports.append(f"line {node.lineno}: import {name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in _FORBIDDEN_HTTP_MODULES or mod.split(".")[0] in ("requests", "httpx"):
                forbidden_imports.append(f"line {node.lineno}: from {mod} import ...")
            if mod == "urllib":
                for alias in node.names:
                    if alias.name in ("request", "error"):
                        forbidden_imports.append(
                            f"line {node.lineno}: from urllib import {alias.name}"
                        )
            if mod == "fractalpus.intel.openrouter_client":
                for alias in node.names:
                    if alias.name == "OpenRouterClient":
                        imports_openrouter_client = True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "OpenRouterClient":
                calls_openrouter_client = True
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "urlopen":
                forbidden_calls.append(f"line {node.lineno}: .urlopen()")

    assert not forbidden_imports, f"Forbidden raw HTTP imports found: {forbidden_imports}"
    assert not forbidden_calls, f"Forbidden raw urlopen calls found: {forbidden_calls}"
    assert imports_openrouter_client, "hook_accelerators.py must import OpenRouterClient"
    assert calls_openrouter_client, "hook_accelerators.py must instantiate/delegate to OpenRouterClient"


# ---------------------------------------------------------------------------
# 2. Routing Through OpenRouterClient + Pre-Egress Redaction + Zero Caps
# ---------------------------------------------------------------------------


def test_all_three_capabilities_route_through_openrouter_client_with_pre_egress_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_init_kwargs: list[dict[str, Any]] = []
    observed_prompts: list[tuple[str, str | None, dict[str, Any]]] = []

    class _SpyOpenRouterClient(OpenRouterClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            observed_init_kwargs.append(dict(kwargs))
            super().__init__(*args, **kwargs)

        def ask_text(self, prompt: str, *args: Any, **kwargs: Any) -> IntelResult:
            observed_prompts.append((prompt, kwargs.get("system"), dict(kwargs)))
            return super().ask_text(prompt, *args, **kwargs)

    monkeypatch.setattr(ha, "OpenRouterClient", _SpyOpenRouterClient)

    fake_secret = "sk-or-" + "v1-bypasscollapse9876543210"
    fake_home = str(Path.home())

    # 1. summarize_spooled_output
    big_log = (
        ("INFO step running...\n" * 450)
        + f"Leaked secret={fake_secret} path={fake_home}/work/app.py\n"
        + "FAILED tests/test_alpha.py::test_route - AssertionError: mismatch\n"
    )
    assert len(big_log.encode("utf-8")) > 8192

    with _RecordingOpenRouterServer("Root failure: AssertionError: mismatch") as srv:
        res_spool = ha.summarize_spooled_output(
            big_log,
            spool_path=tmp_path / "spool.log",
            cache_dir=tmp_path / "spool_cache",
            api_key="test-4127-key-spool",
            base_url=srv.url,
        )
        assert res_spool["engine"] == ha.ENGINE_EMBEDDED_S2
        assert len(srv.requests) == 1
        spool_body = srv.requests[0]["body"]

    # 2. synthesize_lane_briefing
    long_ctx = (
        " ".join(f"item_{i}" for i in range(40))
        + f" secret={fake_secret} file={fake_home}/repo/mod.py"
    )
    with _RecordingOpenRouterServer("Briefing: keep edits disjoint and verified.") as srv:
        res_brief = ha.synthesize_lane_briefing(
            long_ctx,
            max_words=150,
            api_key="test-4127-key-brief",
            base_url=srv.url,
        )
        assert res_brief["engine"] == ha.ENGINE_EMBEDDED_S2
        assert len(srv.requests) == 1
        brief_body = srv.requests[0]["body"]

    # 3. distill_trace_candidates
    distill_reply = json.dumps(
        {
            "arrival_tablets": [
                {"title": "single-transport", "lesson": "Route via OpenRouterClient", "severity": "high"}
            ],
            "smartscripts": [
                {"id": "verify-transport", "description": "Check AST guard", "command_template": "pytest -q"}
            ],
        }
    )
    traces = [
        {"error": f"AssertionError with {fake_secret} at {fake_home}/proj/x.py"},
        "pytest -q tests/test_core.py",
    ]
    with _RecordingOpenRouterServer(distill_reply) as srv:
        res_distill = ha.distill_trace_candidates(
            traces,
            api_key="test-4127-key-distill",
            base_url=srv.url,
        )
        assert res_distill["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res_distill["arrival_tablets"][0]["title"] == "single-transport"
        assert len(srv.requests) == 1
        distill_body = srv.requests[0]["body"]

    # Every capability must have constructed and invoked OpenRouterClient with zero caps.
    assert len(observed_init_kwargs) == 3
    for init_kw in observed_init_kwargs:
        assert init_kw.get("auto_provider_routing") is True
        assert init_kw.get("daily_budget_usd") is None

    # Pre-egress redaction MUST occur BEFORE the prompt reaches OpenRouterClient.ask_text.
    assert len(observed_prompts) == 3
    for prompt_arg, _sys_arg, ask_kw in observed_prompts:
        assert fake_secret not in prompt_arg
        assert "[REDACTED_API_KEY]" in prompt_arg
        assert fake_home not in prompt_arg
        assert "<USER_HOME>" in prompt_arg
        assert ask_kw.get("max_tokens") is None
        assert ask_kw.get("reasoning") is None

    # Outbound HTTP payloads must carry price-sorted routing and zero invented caps.
    for body in (spool_body, brief_body, distill_body):
        assert body["provider"] == {"sort": "price", "allow_fallbacks": True}
        assert "max_tokens" not in body
        assert "reasoning" not in body


# ---------------------------------------------------------------------------
# 3. Fail-Open S0 Fallbacks & Negation Preservation
# ---------------------------------------------------------------------------


def test_fail_open_to_s0_when_disabled_or_openrouter_client_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized_log = (
        ("INFO normal line\n" * 500)
        + "FAILED tests/test_mod.py::test_fn - RuntimeError: boom\n"
    )
    long_ctx = " ".join(f"constraint_{i}" for i in range(60))
    traces = [
        {"error": "RuntimeError: boom"},
        "pytest -q tests/test_mod.py",
    ]

    # Case A: FRACTALPUS_DISABLE_EMBEDDED_LLM=1
    monkeypatch.setenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", "1")
    r_spool = ha.summarize_spooled_output(oversized_log, api_key="test-4127-disabled", cache_dir=tmp_path)
    r_brief = ha.synthesize_lane_briefing(long_ctx, api_key="test-4127-disabled")
    r_distill = ha.distill_trace_candidates(traces, api_key="test-4127-disabled")
    assert r_spool["engine"] == ha.ENGINE_S0_DETERMINISTIC
    assert r_brief["engine"] == ha.ENGINE_S0_COMPACT
    assert r_distill["engine"] == ha.ENGINE_S0_DETERMINISTIC

    # Case B: OpenRouterClient returns ok=False / raises RuntimeError
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    ha._SUMMARY_MEM_CACHE.clear()

    class _FailingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def ask_text(self, *args: Any, **kwargs: Any) -> IntelResult:
            return IntelResult(ok=False, fallback_used=True, error="simulated_outage")

    monkeypatch.setattr(ha, "OpenRouterClient", _FailingClient)
    r_spool_fail = ha.summarize_spooled_output(oversized_log, api_key="test-4127-fail", cache_dir=tmp_path)
    r_brief_fail = ha.synthesize_lane_briefing(long_ctx, api_key="test-4127-fail")
    r_distill_fail = ha.distill_trace_candidates(traces, api_key="test-4127-fail")
    assert r_spool_fail["engine"] == ha.ENGINE_S0_DETERMINISTIC
    assert r_brief_fail["engine"] == ha.ENGINE_S0_COMPACT
    assert r_distill_fail["engine"] == ha.ENGINE_S0_DETERMINISTIC

    # Case C: OpenRouterClient raises unexpected exception -> still fails open to S0
    ha._SUMMARY_MEM_CACHE.clear()

    class _ExplodingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("transport init failure")

    monkeypatch.setattr(ha, "OpenRouterClient", _ExplodingClient)
    r_spool_exc = ha.summarize_spooled_output(oversized_log, api_key="test-4127-exc", cache_dir=tmp_path)
    assert r_spool_exc["engine"] == ha.ENGINE_S0_DETERMINISTIC


def test_truncation_preserves_negations_in_chronological_order() -> None:
    pad = "INFO filler line " * 400
    first_neg = "USER: Never bypass OpenRouterClient with raw urllib."
    second_neg = "USER: Do not invent max_tokens caps."
    raw = "\n".join([pad, first_neg, pad, second_neg, pad])

    truncated_text, was_truncated = ha.truncate_preserving_negations(
        raw,
        4000,
        head_chars=500,
        tail_chars=500,
    )
    assert was_truncated is True
    assert "history_was_truncated=True" in truncated_text
    assert truncated_text.index(first_neg) < truncated_text.index(second_neg)
