"""Behavioral regressions for P0 OpenRouter universal sort=price floor routing (#3085).

Verifies:
1. ``select_provider_route`` defaults all standard/hyper_squad/interactive_hook/privacy
   modes to ``provider.sort == "price"`` with ``allow_fallbacks`` and ZERO forced
   ``reasoning={"effort": "none"}`` or ``max_price``/token caps; ``sort="throughput"``
   is only emitted on ``task_kind="explicit_nitro_override"``.
2. ``OpenRouterClient`` defaults ``auto_provider_routing=True`` and sends
   ``provider={"sort": "price", "allow_fallbacks": True}`` with zero forced
   ``reasoning`` or ``max_tokens`` caps (including for ``fast=True``, ``ask_json``,
   and ``run_micro_agent``).
3. ``hook_accelerators`` attaches ``provider={"sort": "price", "allow_fallbacks": True}``
   with zero ``max_tokens`` or ``reasoning`` caps AND automatically persists SHA-256
   disk cache under ``<ops_dir>/intel_cache/hook_accelerators`` across process restarts
   when ``cache_dir=None``.
4. ``HyperSquadRunner`` and ``run_ephemeral_mind`` route via ``sort="price"`` without
   forcing ``reasoning={"effort": "none"}``.
5. Direct stdlib OpenRouter callers (``bridge``, ``communication_profile``,
   ``investigative_engine``, ``gh_portal``, ``craft_advisor``, ``dag_executor``) all
   attach ``provider.sort == "price"`` and ``allow_fallbacks == True``.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from fractalpus.board import gh_portal
from fractalpus.humanizer import bridge as humanizer_bridge
from fractalpus.humanizer import communication_profile, investigative_engine
from fractalpus.intel import hook_accelerators as ha
from fractalpus.intel.openrouter_client import OpenRouterClient, openrouter_pricing_info
from fractalpus.intel.provider_router import (
    EU_OPENROUTER_BASE_URL,
    OPENROUTER_BASE_URL,
    select_provider_route,
)
from fractalpus.jev_cells import craft_advisor
from fractalpus.smartscripts import dag_executor
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)
from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner


class _RecordingOpenRouterServer:
    """Real loopback HTTP server recording every outbound OpenRouter JSON body."""

    def __init__(self, reply_text: str = '{"ok": true}') -> None:
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                body = json.loads(raw) if raw else {}
                parent.requests.append({"path": self.path, "body": body})
                resp_obj = {
                    "id": "chatcmpl-floor-test",
                    "model": body.get("model", "deepseek/deepseek-v4.1-flash-1214"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": parent.reply_text},
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 30},
                }
                encoded = json.dumps(resp_obj).encode("utf-8")
                self.send_response(200)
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


@pytest.mark.parametrize(
    "kwargs,expected_mode",
    [
        ({"task_kind": "general"}, "balanced"),
        ({"task_kind": "humanizer"}, "balanced"),
        ({"task_kind": "bulk_logs"}, "floor"),
        ({"task_kind": "hyper_squad"}, "floor"),
        ({"task_kind": "sovereign_sweep"}, "floor"),
        ({"task_kind": "high_throughput"}, "floor"),
        ({"task_kind": "interactive_hook"}, "floor"),
        ({"task_kind": "pre_tool_use"}, "floor"),
        ({"task_kind": "live_triage"}, "floor"),
        ({"task_kind": "general", "latency_budget_ms": 200}, "floor"),
    ],
)
def test_provider_router_all_standard_modes_use_price_sort_with_zero_caps(
    kwargs: dict[str, Any],
    expected_mode: str,
) -> None:
    route = select_provider_route(**kwargs)
    assert route["mode"] == expected_mode
    assert route["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "max_price" not in route["provider"]
    assert route["reasoning"] is None
    assert route["daily_budget_usd"] is None
    assert route["uncapped"] is True
    assert route["base_url"] == OPENROUTER_BASE_URL


def test_provider_router_deep_reasoning_privacy_and_explicit_nitro_override() -> None:
    deep = select_provider_route(task_kind="root_cause_forensics")
    assert deep["mode"] == "deep_reasoning"
    assert deep["provider"] == {
        "sort": "price",
        "require_parameters": True,
        "allow_fallbacks": True,
    }
    assert deep["reasoning"] == {"effort": "high"}

    priv = select_provider_route(privacy_mode="privacy_strict")
    assert priv["mode"] == "privacy_strict"
    assert priv["provider"] == {
        "sort": "price",
        "data_collection": "deny",
        "allow_fallbacks": True,
    }
    assert priv["reasoning"] is None

    eu = select_provider_route(privacy_mode="eu_in_region", needs_reasoning=True)
    assert eu["mode"] == "eu_in_region"
    assert eu["base_url"] == EU_OPENROUTER_BASE_URL
    assert eu["provider"] == {
        "sort": "price",
        "data_collection": "deny",
        "allow_fallbacks": True,
        "require_parameters": True,
    }
    assert eu["reasoning"] == {"effort": "high"}

    nitro = select_provider_route(task_kind="explicit_nitro_override")
    assert nitro["mode"] == "nitro"
    assert nitro["provider"] == {"sort": "throughput", "allow_fallbacks": True}
    assert nitro["reasoning"] is None


def _fake_key(label: str) -> str:
    return "test-openrouter-" + label + "-key"


def test_openrouter_client_defaults_to_price_routing_with_zero_caps(tmp_path: Path) -> None:
    with _RecordingOpenRouterServer('{"status": "ok"}') as srv:
        client = OpenRouterClient(
            api_key=_fake_key("floor"),
            endpoint=srv.url,
            cache_path=tmp_path / "intel.sqlite",
            allow_registry_fallback=False,
        )
        assert client.auto_provider_routing is True
        assert client.daily_budget_usd is None
        assert openrouter_pricing_info()["fast_provider_sort"] == "price"

        r_text = client.ask_text("plain question")
        r_fast = client.ask_text("fast question", fast=True)
        r_json = client.ask_json("json question", fast=True)
        r_agent = client.run_micro_agent(
            "agent question",
            tools={"ping": lambda: "pong"},
            fast=True,
        )

    assert r_text.ok and r_fast.ok and r_json.ok and r_agent.ok
    assert len(srv.requests) == 4

    # Plain ask_text & fast ask_text: sort=price, no require_parameters, no reasoning cap, no max_tokens
    for idx in (0, 1):
        body = srv.requests[idx]["body"]
        assert body["provider"] == {"sort": "price", "allow_fallbacks": True}
        assert "reasoning" not in body
        assert "max_tokens" not in body

    # ask_json & run_micro_agent: sort=price + require_parameters=True, no reasoning cap, no max_tokens
    for idx in (2, 3):
        body = srv.requests[idx]["body"]
        assert body["provider"] == {
            "sort": "price",
            "allow_fallbacks": True,
            "require_parameters": True,
        }
        assert "reasoning" not in body
        assert "max_tokens" not in body


def test_hook_accelerators_sends_price_sort_and_persists_disk_cache_when_cache_dir_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha._SUMMARY_MEM_CACHE.clear()
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    oversized_log = ("INFO step ok\n" * 800) + "FAILED tests/test_a.py::test_x - AssertionError: boom\n"
    assert len(oversized_log.encode("utf-8")) > 8192

    with _RecordingOpenRouterServer("Root failure: AssertionError: boom\nTarget: tests/test_a.py::test_x") as srv:
        # Call 1: cache_dir=None must automatically persist under <ops_dir>/intel_cache/hook_accelerators
        res1 = ha.summarize_spooled_output(
            oversized_log,
            spool_path=tmp_path / "tool.log",
            cache_dir=None,
            api_key=_fake_key("hook"),
            base_url=srv.url,
            ops_dir=ops_dir,
        )
        assert res1["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res1["cache_hit"] is False
        assert len(srv.requests) == 1

        req_body = srv.requests[0]["body"]
        assert req_body["provider"] == {"sort": "price", "allow_fallbacks": True}
        assert "max_tokens" not in req_body
        assert "reasoning" not in req_body

        expected_cache_file = (
            ops_dir / "intel_cache" / "hook_accelerators" / f"{res1['sha256']}.semantic.json"
        )
        assert expected_cache_file.is_file()

        # Simulate a brand-new short-lived hook subprocess by clearing in-memory cache.
        ha._SUMMARY_MEM_CACHE.clear()

        res2 = ha.summarize_spooled_output(
            oversized_log,
            spool_path=tmp_path / "tool.log",
            cache_dir=None,
            api_key=_fake_key("hook"),
            base_url=srv.url,
            ops_dir=ops_dir,
        )
        assert res2["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res2["cache_hit"] is True
        assert res2["digest"] == res1["digest"]
        assert len(srv.requests) == 1

        # Also verify production cwd/.ops auto-discovery when ops_dir=None and cache_dir=None.
        ha._SUMMARY_MEM_CACHE.clear()
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.chdir(tmp_path)
        res3 = ha.summarize_spooled_output(
            oversized_log,
            spool_path=tmp_path / "tool.log",
            cache_dir=None,
            api_key=_fake_key("hook"),
            base_url=srv.url,
        )
        assert res3["engine"] == ha.ENGINE_EMBEDDED_S2
        assert res3["cache_hit"] is True
        assert len(srv.requests) == 1


def test_hyper_squad_and_ephemeral_mind_use_price_sort_without_forced_effort_none() -> None:
    observed_squad: list[dict[str, Any]] = []

    def squad_client(payload: dict[str, Any]) -> dict[str, Any]:
        observed_squad.append(payload)
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "confidence": 0.95,
                                "disagreement": 0.02,
                                "perturbation_delta": 0.01,
                            }
                        ),
                    }
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }

    runner = HyperSquadRunner(
        api_key=_fake_key("squad"),
        daily_budget_usd=None,
        auto_provider_routing=True,
    )
    res = runner.run([{"context_slice": "check module"}], client_fn=squad_client)
    assert res.ok is True
    assert len(observed_squad) == 1
    assert observed_squad[0]["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "reasoning" not in observed_squad[0]
    assert "max_tokens" not in observed_squad[0]

    observed_mind: list[dict[str, Any]] = []

    def mind_client(payload: dict[str, Any]) -> dict[str, Any]:
        observed_mind.append(payload)
        return {
            "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 10},
        }

    spec = EphemeralMindSpec(
        cartridge=IndividualCartridge(
            cartridge_id="floor-check",
            specialty="verification",
            system_prompt="Return JSON.",
            routing_mode="fast",
        ),
        context_slice="verify",
        max_turns=1,
    )
    receipt = run_ephemeral_mind(spec, {"task": "verify"}, client_fn=mind_client)
    assert receipt.ok is True
    assert len(observed_mind) == 1
    assert observed_mind[0]["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "reasoning" not in observed_mind[0]
    assert "max_tokens" not in observed_mind[0]


def test_direct_openrouter_callers_attach_price_sort_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _RecordingOpenRouterServer(
        json.dumps(
            {
                "model": "jev-1.16.0",
                "state": {"context": "ok"},
                "questions": {
                    "q1": {"type": "noul", "instructions": "Is this valid?"}
                },
            }
        )
    ) as srv:
        monkeypatch.setenv("OPENROUTER_API_KEY", _fake_key("direct"))
        monkeypatch.setenv("FRACTALPUS_OPENROUTER_URL", srv.url)

        expected_callers: list[str] = []

        # 1. humanizer.bridge
        assert humanizer_bridge._call_openrouter_yin_yang("hi", system_prompt="sys")
        expected_callers.append("humanizer.bridge")

        # 2. humanizer.communication_profile
        assert communication_profile._call_openrouter_escalation("hi", "sys")
        expected_callers.append("humanizer.communication_profile")

        # 3. humanizer.investigative_engine
        investigative_engine._http_openrouter_call(
            {"model": investigative_engine.OPENROUTER_MODEL, "messages": [{"role": "user", "content": "hi"}]},
            api_url=srv.url,
            api_key=_fake_key("direct"),
        )
        expected_callers.append("humanizer.investigative_engine")

        # 4. board.gh_portal
        monkeypatch.setattr(gh_portal, "OPENROUTER_API_URL", srv.url)
        assert gh_portal._call_openrouter_deepseek("sys", "user")
        expected_callers.append("board.gh_portal")

        # 5. smartscripts.dag_executor
        dag_res = dag_executor._invoke_openrouter_embedded_s2(
            prompt="plan",
            system_prompt="sys",
            base_url=srv.url,
        )
        assert dag_res["status"] == "ok"
        expected_callers.append("smartscripts.dag_executor")

        # 6. jev_cells.craft_advisor
        orig_urlopen = craft_advisor.urllib_request.urlopen

        def _redirect_urlopen(req: Any, timeout: float = 15.0) -> Any:
            redirected = craft_advisor.urllib_request.Request(
                srv.url,
                data=req.data,
                headers=dict(req.header_items()),
                method=req.get_method(),
            )
            return orig_urlopen(redirected, timeout=timeout)

        monkeypatch.setattr(craft_advisor.urllib_request, "urlopen", _redirect_urlopen)
        pack_res = craft_advisor.design_jev_pack("design a gate", use_openrouter=True)
        assert pack_res["source"] == "openrouter"
        expected_callers.append("jev_cells.craft_advisor")

    assert len(srv.requests) == len(expected_callers)
    for caller_name, req in zip(expected_callers, srv.requests, strict=True):
        prov = req["body"].get("provider")
        assert isinstance(prov, dict), f"{caller_name} missing provider block"
        assert prov.get("sort") == "price", f"{caller_name} expected sort=price, got {prov}"
        assert prov.get("allow_fallbacks") is True, f"{caller_name} expected allow_fallbacks=True"
        assert "max_tokens" not in req["body"], f"{caller_name} unexpectedly capped max_tokens"
        assert "reasoning" not in req["body"], f"{caller_name} unexpectedly forced reasoning"
