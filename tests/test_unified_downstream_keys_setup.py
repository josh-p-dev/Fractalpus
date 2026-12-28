"""Tests for unified downstream keys setup, model whitelisting, and provider auto-routing."""

from __future__ import annotations

import argparse
import contextlib
import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import threading
from typing import Any, Iterator
import warnings

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands.init_smartscripts_cell import _inject_four_system_playbook
from fractalpus.commands.keys_cmd import COMMAND_SPEC, register_keys_parser
from fractalpus.intel.provider_router import (
    EU_OPENROUTER_BASE_URL,
    OPENROUTER_BASE_URL,
    RECOMMENDED_MODEL,
    fetch_endpoints_snapshot,
    select_provider_route,
    why_recommended_deepseek_v41_1214,
)
from fractalpus.keys_setup import (
    DEFAULT_JEV_MODEL,
    DEFAULT_WHITELIST_MODELS,
    _get_json,
    _post_json,
    clear_key,
    configure_model_whitelist,
    keys_status,
    resolve_key,
    set_key,
    set_keys,
    verify_live,
)
from fractalpus import polyglot_onboard
from fractalpus.smartscripts.model_autoroute_pack import (
    MODEL_AUTOROUTE_SMARTSCRIPT_ID,
    build_model_autoroute_manifest,
    materialize_model_autoroute_smartscript,
)


def test_resolution_precedence_and_zero_secret_leak(tmp_path: Path) -> None:
    prefix = "sk" + "-or-"
    secret_env = prefix + "synthetic-env-9999"
    secret_file_val = prefix + "synthetic-file-8888"
    secret_local = prefix + "synthetic-local-7777"
    secret_store = prefix + "synthetic-store-6666"

    key_file = tmp_path / "or.key"
    key_file.write_text(secret_file_val + "\n", encoding="utf-8")

    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True)
    (repo_root / ".ops" / "fractalpus.local.json").write_text(
        json.dumps({"openrouter_api_key": secret_local}),
        encoding="utf-8",
    )

    secrets_path = tmp_path / "secrets.json"
    set_res = set_key("openrouter", secret_store, secrets_path=secrets_path)
    assert set_res["ok"] is True
    assert secret_store not in json.dumps(set_res)

    # 1. Direct env wins
    val, src = resolve_key(
        "openrouter",
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={"OPENROUTER_API_KEY": secret_env, "OPENROUTER_API_KEY_FILE": str(key_file)},
        allow_windows_registry=False,
    )
    assert val == secret_env
    assert src == "env:OPENROUTER_API_KEY"

    # 2. Key-file env wins over local & global store
    val, src = resolve_key(
        "openrouter",
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={"OPENROUTER_API_KEY_FILE": str(key_file)},
        allow_windows_registry=False,
    )
    assert val == secret_file_val
    assert src == "env_file:OPENROUTER_API_KEY_FILE"

    # 3. Repo-local .ops/fractalpus.local.json wins over global store
    val, src = resolve_key(
        "openrouter",
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert val == secret_local
    assert src == "local_json:inline"

    # 4. Global store wins when no repo-local override
    val, src = resolve_key(
        "openrouter",
        repo_root=tmp_path / "other_repo",
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert val == secret_store
    assert src == "global_secrets:inline"

    # keys_status NEVER leaks any secret bytes
    status = keys_status(
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={"OPENROUTER_API_KEY": secret_env},
        allow_windows_registry=False,
    )
    serialized = json.dumps(status)
    for leaked in (secret_env, secret_file_val, secret_local, secret_store):
        assert leaked not in serialized
    assert status["providers"]["openrouter"]["configured"] is True
    assert status["providers"]["jev"]["configured"] is False

    # clear_key removes from global store
    clr = clear_key("openrouter", clear_user_env=False, secrets_path=secrets_path)
    assert clr["ok"] is True
    assert "openrouter" in clr["removed_from_store"]
    val_after, _ = resolve_key(
        "openrouter",
        repo_root=tmp_path / "other_repo",
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert val_after is None


def test_configure_model_whitelist_preserves_existing_keys(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    repo_cfg = ops_dir / "fractalpus.json"
    repo_cfg.write_text(
        json.dumps(
            {
                "custom_flag": "keep-me",
                "topology": {"max_parallel_l1": None},
                "banned_models": {
                    "patterns": ["flash_lite", "claude"],
                    "allow_overrides": ["existing/model"],
                },
            }
        ),
        encoding="utf-8",
    )
    global_cfg = tmp_path / "global_config.json"
    global_cfg.write_text(json.dumps({"global_note": "preserve"}), encoding="utf-8")

    res = configure_model_whitelist(
        repo_root=repo_root,
        default_routing_mode="balanced",
        write_global=True,
        global_config_path=global_cfg,
    )
    assert res["ok"] is True
    assert len(res["updated_paths"]) == 2

    loaded_repo = json.loads(repo_cfg.read_text(encoding="utf-8"))
    assert loaded_repo["custom_flag"] == "keep-me"
    assert loaded_repo["topology"]["max_parallel_l1"] is None
    assert loaded_repo["banned_models"]["patterns"] == ["flash_lite", "claude"]
    assert "existing/model" in loaded_repo["banned_models"]["allow_overrides"]
    for m in DEFAULT_WHITELIST_MODELS:
        assert m in loaded_repo["banned_models"]["allow_overrides"]
        assert m in loaded_repo["embedded_llm"]["whitelisted_models"]
    assert loaded_repo["embedded_llm"]["default_model"] == RECOMMENDED_MODEL
    assert loaded_repo["embedded_llm"]["auto_provider_routing"] is True
    assert loaded_repo["embedded_llm"]["default_routing_mode"] == "balanced"

    loaded_global = json.loads(global_cfg.read_text(encoding="utf-8"))
    assert loaded_global["global_note"] == "preserve"
    assert loaded_global["embedded_llm"]["default_model"] == RECOMMENDED_MODEL


def test_select_provider_route_all_five_modes() -> None:
    # 1. floor
    floor = select_provider_route(task_kind="bulk_logs")
    assert floor["mode"] == "floor"
    assert floor["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert floor["reasoning"] is None
    assert floor["base_url"] == OPENROUTER_BASE_URL

    # 2. balanced (default) — price-sorted with zero reasoning or max_price caps
    balanced = select_provider_route(task_kind="humanizer")
    assert balanced["mode"] == "balanced"
    assert balanced["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert balanced["reasoning"] is None

    # 3. interactive_hook & low latency budget default to price-sorted floor;
    # nitro requires explicit_nitro_override
    hook_task = select_provider_route(task_kind="interactive_hook")
    assert hook_task["mode"] == "floor"
    assert hook_task["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert hook_task["reasoning"] is None
    lat_task = select_provider_route(task_kind="general", latency_budget_ms=500)
    assert lat_task["mode"] == "floor"
    assert lat_task["provider"] == {"sort": "price", "allow_fallbacks": True}
    explicit_nitro = select_provider_route(task_kind="explicit_nitro_override")
    assert explicit_nitro["mode"] == "nitro"
    assert explicit_nitro["provider"] == {"sort": "throughput", "allow_fallbacks": True}
    assert explicit_nitro["reasoning"] is None

    # 4. deep_reasoning
    deep = select_provider_route(task_kind="root_cause_forensics")
    assert deep["mode"] == "deep_reasoning"
    assert deep["reasoning"] == {"effort": "high"}
    assert deep["provider"]["sort"] == "price"
    assert deep["provider"]["require_parameters"] is True
    deep_flag = select_provider_route(task_kind="general", needs_reasoning=True)
    assert deep_flag["mode"] == "deep_reasoning"
    assert deep_flag["provider"]["sort"] == "price"

    # 5. privacy_strict & eu_in_region
    priv = select_provider_route(task_kind="general", privacy_mode="privacy_strict")
    assert priv["mode"] == "privacy_strict"
    assert priv["provider"]["sort"] == "price"
    assert priv["provider"]["data_collection"] == "deny"
    assert priv["reasoning"] is None
    assert priv["base_url"] == OPENROUTER_BASE_URL

    eu = select_provider_route(task_kind="general", privacy_mode="eu_in_region")
    assert eu["mode"] == "eu_in_region"
    assert eu["provider"]["sort"] == "price"
    assert eu["provider"]["data_collection"] == "deny"
    assert eu["reasoning"] is None
    assert eu["base_url"] == EU_OPENROUTER_BASE_URL


def test_why_recommended_and_smartscript_manifest(tmp_path: Path) -> None:
    why = why_recommended_deepseek_v41_1214()
    assert why["recommended_model"] == RECOMMENDED_MODEL
    assert why["pricing"]["listed_input_per_1m_usd"] == 0.02
    assert why["pricing"]["effective_cached_input_per_1m_usd"] == 0.00677
    assert why["reliability"]["routed_availability_pct"] == 99.94

    manifest = build_model_autoroute_manifest()
    assert manifest["id"] == MODEL_AUTOROUTE_SMARTSCRIPT_ID
    assert manifest["cost_tier"] == "$0-local"
    assert len(manifest["steps"]) == 3

    mat = materialize_model_autoroute_smartscript(tmp_path)
    assert mat["changed"] is True
    assert Path(mat["path"]).is_file()
    mat2 = materialize_model_autoroute_smartscript(tmp_path, overwrite=False)
    assert mat2["changed"] is False


@contextlib.contextmanager
def _run_loopback_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: Any,
) -> None:
    raw = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def test_verify_live_loopback_http_server_and_redaction(tmp_path: Path) -> None:
    received: list[dict[str, Any]] = []
    secret_or = "sk" + "-or-loopback-synthetic-12345"
    secret_jev = "jev" + "-loopback-synthetic-67890"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            received.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": None,
                }
            )
            if self.path == "/v1/models":
                _send_json(self, 200, {"models": ["jev-1.16.0", "jev-latest"]})
                return
            _send_json(self, 404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                }
            )
            if self.path == "/chat/completions":
                _send_json(self, 200, {"choices": [{"message": {"content": "OK"}}]})
                return
            if self.path == "/v1/systemone":
                _send_json(
                    self,
                    200,
                    {"model": "jev-1.16.0", "answers": {"health": {"noul": 0.95}}},
                )
                return
            _send_json(self, 404, {"error": "not found"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is True
    assert res["results"]["openrouter"]["ok"] is True
    assert res["results"]["jev"]["ok"] is True
    assert res["results"]["jev"]["models_endpoint_ok"] is True
    assert res["results"]["jev"]["systemone_ok"] is True
    assert res["results"]["jev"]["available_models"] == ["jev-1.16.0", "jev-latest"]
    serialized = json.dumps(res)
    assert secret_or not in serialized
    assert secret_jev not in serialized

    assert [(r["method"], r["path"]) for r in received] == [
        ("POST", "/chat/completions"),
        ("GET", "/v1/models"),
        ("POST", "/v1/systemone"),
    ]
    assert received[0]["auth"] == f"Bearer {secret_or}"
    assert received[0]["body"]["model"] == RECOMMENDED_MODEL
    assert received[0]["body"]["reasoning"] == {"effort": "none"}

    assert received[1]["auth"] == f"Bearer {secret_jev}"
    assert received[2]["auth"] == f"Bearer {secret_jev}"
    jev_body = received[2]["body"]
    assert jev_body["model"] == DEFAULT_JEV_MODEL
    assert isinstance(jev_body["state"], dict)
    assert jev_body["questions"]["health"]["type"] == "noul"
    assert isinstance(jev_body["questions"]["health"]["instructions"], str)
    assert jev_body["questions"]["health"]["instructions"].strip()


def test_fetch_endpoints_snapshot_offline_fallback() -> None:
    snap = fetch_endpoints_snapshot(
        model=RECOMMENDED_MODEL,
        base_url="http://127.0.0.1:1",
        timeout_s=0.2,
    )
    assert snap["ok"] is False
    assert snap["offline_fallback"] is True
    assert snap["endpoints"] == []


def test_cli_command_spec_and_route_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from fractalpus.commands import discover_commands, get_command_spec

    discover_commands()
    spec = get_command_spec("keys")
    assert spec is not None
    assert spec.name == COMMAND_SPEC.name == "keys"
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_keys_parser(sub)
    ns = parser.parse_args(["keys", "route", "--task", "bulk_logs", "--explain", "--json"])
    rc = ns.func(ns)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "floor"
    assert out["why_recommended"]["recommended_model"] == RECOMMENDED_MODEL


# ---------------------------------------------------------------------------
# 1. Real loopback HTTP tests for verify_live (Jev + OpenRouter + redaction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "models_payload,expected_models",
    [
        ({"models": ["jev-1.16.0", "jev-latest"]}, ["jev-1.16.0", "jev-latest"]),
        (
            {"models": [{"id": "jev-1.16.0"}, {"name": "jev-preview"}]},
            ["jev-1.16.0", "jev-preview"],
        ),
        ({"data": ["jev-1.16.0", "jev-latest"]}, ["jev-1.16.0", "jev-latest"]),
        (
            {"data": [{"id": "jev-1.16.0"}, {"name": "jev-preview"}]},
            ["jev-1.16.0", "jev-preview"],
        ),
    ],
)
def test_verify_live_jev_models_response_shapes(
    models_payload: dict[str, Any],
    expected_models: list[str],
) -> None:
    secret_jev = "jev" + "-shape-synthetic-0001"
    seen: list[tuple[str, str, str | None]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path == "/v1/models":
                _send_json(self, 200, models_payload)
                return
            _send_json(self, 404, {"error": "unexpected path"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append(("POST", self.path, self.headers.get("Authorization")))
            assert self.path == "/v1/systemone"
            assert body["model"] == DEFAULT_JEV_MODEL
            assert isinstance(body["state"], dict)
            assert body["questions"]["health"]["type"] == "noul"
            assert isinstance(body["questions"]["health"]["instructions"], str)
            assert body["questions"]["health"]["instructions"].strip()
            _send_json(
                self,
                200,
                {"model": "jev-1.16.0", "answers": {"health": {"noul": 0.95}}},
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="jev",
            env={"JEV_API_KEY": secret_jev},
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is True
    jev = res["results"]["jev"]
    assert jev["ok"] is True
    assert jev["status_code"] == 200
    assert jev["models_endpoint_ok"] is True
    assert jev["systemone_ok"] is True
    assert jev["available_models"] == expected_models
    assert jev["error"] is None
    assert secret_jev not in json.dumps(res)
    assert seen == [
        ("GET", "/v1/models", f"Bearer {secret_jev}"),
        ("POST", "/v1/systemone", f"Bearer {secret_jev}"),
    ]


@pytest.mark.parametrize(
    "case_name,models_resp,sys_resp,expect_models_ok,expect_sys_ok",
    [
        (
            "models_404",
            (404, {"error": "not found"}),
            (200, {"model": "jev-1.16.0", "answers": {"health": {"noul": 0.95}}}),
            False,
            True,
        ),
        (
            "systemone_404",
            (200, {"models": ["jev-1.16.0"]}),
            (404, {"error": "missing endpoint"}),
            True,
            False,
        ),
        (
            "both_401",
            (401, {"error": "unauthorized"}),
            (401, {"error": "unauthorized"}),
            False,
            False,
        ),
        (
            "missing_answers",
            (200, {"models": ["jev-1.16.0"]}),
            (200, {"model": "jev-1.16.0"}),
            True,
            False,
        ),
        (
            "invalid_answers_type",
            (200, {"models": ["jev-1.16.0"]}),
            (200, {"model": "jev-1.16.0", "answers": "not-a-dict"}),
            True,
            False,
        ),
    ],
)
def test_verify_live_jev_failure_modes(
    case_name: str,
    models_resp: tuple[int, dict[str, Any]],
    sys_resp: tuple[int, dict[str, Any]],
    expect_models_ok: bool,
    expect_sys_ok: bool,
) -> None:
    secret_jev = "jev" + f"-fail-{case_name}-9999"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, models_resp[0], models_resp[1])

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            _send_json(self, sys_resp[0], sys_resp[1])

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="jev",
            env={"JEV_API_KEY": secret_jev},
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is False
    jev = res["results"]["jev"]
    assert jev["ok"] is False
    assert jev["models_endpoint_ok"] is expect_models_ok
    assert jev["systemone_ok"] is expect_sys_ok
    assert jev["error"]
    assert secret_jev not in json.dumps(res)


def test_verify_live_strict_redaction_when_server_echoes_secret() -> None:
    secret_or = "sk" + "-or-echo-leak-test-5555"
    secret_jev = "jev" + "-echo-leak-test-6666"

    class _ErrorEchoHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 401, {"error": f"bad bearer {secret_jev}"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/chat/completions":
                _send_json(self, 401, {"error": f"rejected key {secret_or}"})
                return
            _send_json(self, 401, {"error": f"rejected key {secret_jev}"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_ErrorEchoHandler) as base:
        res_err = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res_err["ok"] is False
    serialized_err = json.dumps(res_err)
    assert secret_or not in serialized_err
    assert secret_jev not in serialized_err
    assert "[REDACTED]" in serialized_err

    class _OkEchoHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"models": [f"echo-{secret_jev}"]})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/chat/completions":
                _send_json(
                    self,
                    200,
                    {"choices": [{"message": {"content": f"ok-{secret_or}"}}]},
                )
                return
            _send_json(
                self,
                200,
                {
                    "model": f"model-{secret_jev}",
                    "answers": {
                        "health": {
                            "type": "noul",
                            "noul": 0.95,
                            "note": f"ans-{secret_jev}",
                        }
                    },
                },
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_OkEchoHandler) as base:
        res_ok = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res_ok["ok"] is True
    serialized_ok = json.dumps(res_ok)
    assert secret_or not in serialized_ok
    assert secret_jev not in serialized_ok


def test_verify_live_truncation_boundary_redaction() -> None:
    secret_or = "sk" + "-or-v1-TRUNCBOUNDARY-OPENROUTER-9999"
    secret_jev = "jev" + "-v1-TRUNCBOUNDARY-TYPESAFE-8888"
    prefix_or = secret_or[:6]
    prefix_jev = secret_jev[:6]

    # Case 1: reply_preview 40-char boundary ('x' * 30 + secret)
    class _PreviewBoundaryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"models": ["jev-1.16.0"]})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/chat/completions":
                _send_json(
                    self,
                    200,
                    {"choices": [{"message": {"content": ("x" * 30) + secret_or}}]},
                )
                return
            _send_json(
                self,
                200,
                {
                    "model": "jev-1.16.0",
                    "answers": {"health": {"noul": 0.95, "note": ("x" * 9) + secret_jev}},
                },
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_PreviewBoundaryHandler) as base:
        res_preview = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res_preview["ok"] is True
    ser_preview = json.dumps(res_preview)
    assert prefix_or not in ser_preview
    assert prefix_jev not in ser_preview
    assert "[REDACTED]" in res_preview["results"]["openrouter"]["reply_preview"]
    assert "[REDACTED]" in res_preview["results"]["jev"]["reply_preview"]
    assert prefix_or not in res_preview["results"]["openrouter"]["reply_preview"]
    assert prefix_jev not in res_preview["results"]["jev"]["reply_preview"]

    # Case 2: HTTP error body 200-char boundary ('x' * 190 + secret)
    class _ErrorBoundaryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = (("x" * 190) + secret_jev).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            sec = secret_or if self.path == "/chat/completions" else secret_jev
            body = (("x" * 190) + sec).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_ErrorBoundaryHandler) as base:
        res_err = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res_err["ok"] is False
    ser_err = json.dumps(res_err)
    assert prefix_or not in ser_err
    assert prefix_jev not in ser_err

    # Case 3: non-JSON raw 200 body 200-char boundary ('x' * 190 + secret)
    class _RawBoundaryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = (("x" * 190) + secret_jev).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            sec = secret_or if self.path == "/chat/completions" else secret_jev
            body = (("x" * 190) + sec).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_RawBoundaryHandler) as base:
        res_raw = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res_raw["ok"] is False
    ser_raw = json.dumps(res_raw)
    assert prefix_or not in ser_raw
    assert prefix_jev not in ser_raw


# ---------------------------------------------------------------------------
# 2. resolve_key repo-local .ops/ keyfiles & full precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,filename",
    [
        ("jev", ".jev.key"),
        ("jev", "jev.key"),
        ("openrouter", ".openrouter.key"),
        ("openrouter", "openrouter.key"),
    ],
)
def test_resolve_key_local_ops_keyfiles_autodetect(
    tmp_path: Path,
    provider: str,
    filename: str,
) -> None:
    secret_val = f"synthetic-{provider}-{filename.strip('.')}-key-4242"
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / filename).write_text(secret_val + "\n", encoding="utf-8")

    secrets_path = tmp_path / "secrets.json"
    val, src = resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert val == secret_val
    assert src == f"local_ops_keyfile:{filename}"

    status = keys_status(
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert status["providers"][provider]["configured"] is True
    assert status["providers"][provider]["source"] == f"local_ops_keyfile:{filename}"
    assert secret_val not in json.dumps(status)


@pytest.mark.parametrize(
    "provider,env_var,file_env_var,local_field,dot_keyfile,plain_keyfile",
    [
        (
            "openrouter",
            "OPENROUTER_API_KEY",
            "OPENROUTER_API_KEY_FILE",
            "openrouter_api_key",
            ".openrouter.key",
            "openrouter.key",
        ),
        (
            "jev",
            "JEV_API_KEY",
            "JEV_API_KEY_FILE",
            "jev_api_key",
            ".jev.key",
            "jev.key",
        ),
    ],
)
def test_resolve_key_full_precedence_and_zero_leak(
    tmp_path: Path,
    provider: str,
    env_var: str,
    file_env_var: str,
    local_field: str,
    dot_keyfile: str,
    plain_keyfile: str,
) -> None:
    s_env = f"syn-{provider}-1-env"
    s_envfile = f"syn-{provider}-2-envfile"
    s_localjson = f"syn-{provider}-3-localjson"
    s_dotkey = f"syn-{provider}-4-dotkey"
    s_plainkey = f"syn-{provider}-5-plainkey"
    s_global = f"syn-{provider}-6-global"
    all_secrets = (s_env, s_envfile, s_localjson, s_dotkey, s_plainkey, s_global)

    env_key_file = tmp_path / f"{provider}_env.key"
    env_key_file.write_text(s_envfile + "\n", encoding="utf-8")

    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    local_json = ops_dir / "fractalpus.local.json"
    local_json.write_text(json.dumps({local_field: s_localjson}), encoding="utf-8")
    dot_path = ops_dir / dot_keyfile
    dot_path.write_text(s_dotkey + "\n", encoding="utf-8")
    plain_path = ops_dir / plain_keyfile
    plain_path.write_text(s_plainkey + "\n", encoding="utf-8")

    secrets_path = tmp_path / "secrets.json"
    set_res = set_key(provider, s_global, secrets_path=secrets_path)
    assert set_res["ok"] is True
    for s in all_secrets:
        assert s not in json.dumps(set_res)

    # 1. Direct env wins over everything
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={env_var: s_env, file_env_var: str(env_key_file)},
        allow_windows_registry=False,
    ) == (s_env, f"env:{env_var}")

    # 2. Env file wins over local JSON, keyfiles, global store
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={file_env_var: str(env_key_file)},
        allow_windows_registry=False,
    ) == (s_envfile, f"env_file:{file_env_var}")

    # 3. .ops/fractalpus.local.json wins over keyfiles & global store
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (s_localjson, "local_json:inline")

    # 4. .ops/.*.key wins over .ops/*.key & global store
    local_json.unlink()
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (s_dotkey, f"local_ops_keyfile:{dot_keyfile}")

    # 5. .ops/*.key wins over global store
    dot_path.unlink()
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (s_plainkey, f"local_ops_keyfile:{plain_keyfile}")

    # 6. Global store wins when no repo-local overrides exist
    plain_path.unlink()
    assert resolve_key(
        provider,
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (s_global, "global_secrets:inline")

    # Zero leaks in keys_status and clear_key
    status = keys_status(
        repo_root=repo_root,
        secrets_path=secrets_path,
        env={env_var: s_env},
        allow_windows_registry=False,
    )
    clr = clear_key(provider, clear_user_env=False, secrets_path=secrets_path)
    for blob in (json.dumps(status), json.dumps(clr)):
        for s in all_secrets:
            assert s not in blob


# ---------------------------------------------------------------------------
# 3. CLI `fractalpus keys set --both / --all` tests
# ---------------------------------------------------------------------------


def _build_keys_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_keys_parser(sub)
    return parser


@pytest.mark.parametrize("flag", ["--both", "--all"])
@pytest.mark.parametrize("as_json", [False, True])
def test_cli_keys_set_both_and_all_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    as_json: bool,
) -> None:
    import fractalpus.commands.keys_cmd as keys_cmd_mod
    import fractalpus.keys_setup as keys_setup_mod

    secret_or = "sk" + "-or-prompt-synthetic-1111"
    secret_jev = "jev" + "-prompt-synthetic-2222"
    stale_or = "sk" + "-or-stale-ambient-9999"
    stale_jev = "jev" + "-stale-ambient-8888"

    monkeypatch.setenv("OPENROUTER_API_KEY", stale_or)
    monkeypatch.setenv("JEV_API_KEY", stale_jev)

    secrets_path = tmp_path / "isolated_secrets.json"
    global_cfg_path = tmp_path / "isolated_global_config.json"
    (tmp_path / ".ops").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)
    monkeypatch.setattr(keys_setup_mod, "default_global_config_path", lambda: global_cfg_path)

    prompts_seen: list[str] = []
    answers = iter([secret_or, secret_jev])

    def _fake_getpass(prompt: str = "") -> str:
        prompts_seen.append(prompt)
        return next(answers)

    monkeypatch.setattr(keys_cmd_mod.getpass, "getpass", _fake_getpass)

    seen_auth: list[tuple[str, str | None]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen_auth.append((self.path, self.headers.get("Authorization")))
            if self.path == "/v1/models":
                _send_json(self, 200, {"models": ["jev-1.16.0"]})
                return
            _send_json(self, 404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            seen_auth.append((self.path, self.headers.get("Authorization")))
            if self.path == "/chat/completions":
                _send_json(self, 200, {"choices": [{"message": {"content": "OK"}}]})
                return
            if self.path == "/v1/systemone":
                _send_json(
                    self,
                    200,
                    {"model": "jev-1.16.0", "answers": {"health": {"noul": 0.95}}},
                )
                return
            _send_json(self, 404, {"error": "not found"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        monkeypatch.setattr(keys_setup_mod, "DEFAULT_OPENROUTER_BASE_URL", base)
        monkeypatch.setattr(keys_setup_mod, "DEFAULT_JEV_BASE_URL", base)

        argv = [
            "keys",
            "set",
            flag,
            "--prompt",
            "--whitelist-recommended",
            "--verify-live",
        ]
        if as_json:
            argv.append("--json")

        parser = _build_keys_parser()
        ns = parser.parse_args(argv)
        rc = ns.func(ns)
        captured = capsys.readouterr()

    assert rc == 0
    assert len(prompts_seen) == 2
    assert "OPENROUTER" in prompts_seen[0].upper()
    assert "JEV" in prompts_seen[1].upper()

    saved = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert saved["openrouter_api_key"] == secret_or
    assert saved["jev_api_key"] == secret_jev
    assert global_cfg_path.is_file()

    # Submitted keys MUST be sent — NEVER stale ambient env keys
    assert seen_auth == [
        ("/chat/completions", f"Bearer {secret_or}"),
        ("/v1/models", f"Bearer {secret_jev}"),
        ("/v1/systemone", f"Bearer {secret_jev}"),
    ]
    for _path, auth in seen_auth:
        assert stale_or not in (auth or "")
        assert stale_jev not in (auth or "")

    for secret in (secret_or, secret_jev, stale_or, stale_jev):
        assert secret not in captured.out
        assert secret not in captured.err

    if as_json:
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["verify"]["ok"] is True
        assert payload["verify"]["results"]["openrouter"]["source"] == "submitted"
        assert payload["verify"]["results"]["jev"]["source"] == "submitted"
        assert {"openrouter", "jev"}.issubset(payload["results"])
    else:
        assert "[PASS] openrouter" in captured.out
        assert "[PASS] jev" in captured.out


@pytest.mark.parametrize("multi_flag", ["--both", "--all"])
@pytest.mark.parametrize("source_flag", ["--stdin", "--from-file"])
@pytest.mark.parametrize("as_json", [False, True])
def test_cli_keys_set_multi_rejects_stdin_and_from_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    multi_flag: str,
    source_flag: str,
    as_json: bool,
) -> None:
    import fractalpus.keys_setup as keys_setup_mod

    secrets_path = tmp_path / "should_not_exist.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)

    secret_val = "sk" + "-or-rejected-input-7777"
    argv = ["keys", "set", multi_flag, source_flag]
    if source_flag == "--from-file":
        key_file = tmp_path / "key.txt"
        key_file.write_text(secret_val, encoding="utf-8")
        argv.append(str(key_file))
    if as_json:
        argv.append("--json")

    parser = _build_keys_parser()
    ns = parser.parse_args(argv)
    rc = ns.func(ns)
    captured = capsys.readouterr()

    assert rc != 0
    assert not secrets_path.exists()
    assert secret_val not in captured.out
    assert secret_val not in captured.err

    if as_json:
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "error" in payload and payload["error"]
    else:
        assert "error:" in captured.err.lower()


# ---------------------------------------------------------------------------
# 4. Onboarding & `fractalpus init` tests
# ---------------------------------------------------------------------------


def test_polyglot_onboard_gitignore_key_patterns_and_zero_write_guarantees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_jev = "jev" + "-onboard-env-synthetic-3333"
    monkeypatch.setenv("JEV_API_KEY", secret_jev)

    repo = tmp_path / "cold_repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    # check_jev_api_key_presence stays backward compatible & never leaks key
    jev_presence = polyglot_onboard.check_jev_api_key_presence()
    assert {"env_var", "configured", "endpoint", "fallback"}.issubset(jev_presence)
    assert jev_presence["env_var"] == "JEV_API_KEY"
    assert jev_presence["configured"] is True
    assert secret_jev not in json.dumps(jev_presence)

    # synthesize_ops_config & preview_onboarding remain zero-disk-write
    ops_cfg = polyglot_onboard.synthesize_ops_config(repo)
    assert isinstance(ops_cfg, dict)
    assert not (repo / ".ops").exists()
    assert not (repo / ".gitignore").exists()

    preview = polyglot_onboard.preview_onboarding(repo)
    assert preview["jev_api_key_status"]["configured"] is True
    assert secret_jev not in json.dumps(preview)
    assert not (repo / ".ops").exists()
    assert not (repo / ".gitignore").exists()

    # ensure_ghost_hands_gitignore dry_run writes nothing, real run adds key patterns
    dry = polyglot_onboard.ensure_ghost_hands_gitignore(repo, dry_run=True)
    assert dry["updated"] is False
    assert ".ops/*key*" in dry["patterns_added"]
    assert ".ops/.*key*" in dry["patterns_added"]
    assert not (repo / ".gitignore").exists()

    applied = polyglot_onboard.ensure_ghost_hands_gitignore(repo, dry_run=False)
    assert applied["updated"] is True
    assert ".ops/*key*" in applied["patterns_added"]
    assert ".ops/.*key*" in applied["patterns_added"]
    gi_lines = {
        line.strip()
        for line in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".ops/*key*" in gi_lines
    assert ".ops/.*key*" in gi_lines

    second = polyglot_onboard.ensure_ghost_hands_gitignore(repo, dry_run=False)
    assert second["updated"] is False
    assert second["patterns_added"] == []


def test_fractalpus_init_gitignore_playbook_idempotency_and_no_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_or = "sk" + "-or-init-synthetic-8888"
    secret_jev = "jev" + "-init-synthetic-9999"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret_or)
    monkeypatch.setenv("JEV_API_KEY", secret_jev)

    repo = tmp_path / "init_repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    # First init
    rc1 = cli_main(["init", str(repo), "--no-smartscripts", "--skip-native-binaries"])
    cap1 = capsys.readouterr()
    assert rc1 == 0
    assert "[4-System Keys]" in cap1.out
    assert "[HIGHLY RECOMMENDED]" in cap1.out
    assert secret_or not in cap1.out and secret_or not in cap1.err
    assert secret_jev not in cap1.out and secret_jev not in cap1.err

    gi_lines = {
        line.strip()
        for line in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".ops/*key*" in gi_lines
    assert ".ops/.*key*" in gi_lines

    agents_path = repo / "AGENTS.md"
    agents_1 = agents_path.read_text(encoding="utf-8")
    assert "<!-- FRACTALPUS:MANAGED:START -->" in agents_1
    assert "<!-- FRACTALPUS:MANAGED:END -->" in agents_1
    assert agents_1.count("4-System Yin-Yang Keys & Full Power Playbook") == 1
    assert secret_or not in agents_1 and secret_jev not in agents_1

    # Second init must be idempotent (no duplicate playbook heading, identical file)
    rc2 = cli_main(["init", str(repo), "--no-smartscripts", "--skip-native-binaries"])
    cap2 = capsys.readouterr()
    assert rc2 == 0
    assert "[4-System Keys]" in cap2.out
    assert "[HIGHLY RECOMMENDED]" in cap2.out
    assert secret_or not in cap2.out and secret_or not in cap2.err
    assert secret_jev not in cap2.out and secret_jev not in cap2.err

    agents_2 = agents_path.read_text(encoding="utf-8")
    assert "<!-- FRACTALPUS:MANAGED:START -->" in agents_2
    assert "<!-- FRACTALPUS:MANAGED:END -->" in agents_2
    assert agents_2.count("4-System Yin-Yang Keys & Full Power Playbook") == 1
    assert agents_2 == agents_1
    assert secret_or not in agents_2 and secret_jev not in agents_2

    ops_cfg_text = (repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8")
    assert secret_or not in ops_cfg_text and secret_jev not in ops_cfg_text


# ---------------------------------------------------------------------------
# 5. Strict HTTP 200 envelope validation (Jev & OpenRouter)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,raw_sys_body",
    [
        ("empty_answers", b'{"model":"jev-1.16.0","answers":{}}'),
        ("missing_model", b'{"answers":{"health":{"noul":0.9}}}'),
        ("empty_model", b'{"model":"","answers":{"health":{"noul":0.9}}}'),
        ("noul_out_of_range", b'{"model":"jev-1.16.0","answers":{"health":{"noul":12}}}'),
        ("noul_boolean", b'{"model":"jev-1.16.0","answers":{"health":{"noul":true}}}'),
        ("noul_negative", b'{"model":"jev-1.16.0","answers":{"health":{"noul":-0.1}}}'),
        (
            "http_200_error_envelope",
            b'{"model":"jev-1.16.0","error":"boom","answers":{"health":{"noul":0.9}}}',
        ),
        ("noul_nan", b'{"model":"jev-1.16.0","answers":{"health":{"noul":NaN}}}'),
        ("noul_infinity", b'{"model":"jev-1.16.0","answers":{"health":{"noul":Infinity}}}'),
    ],
)
def test_verify_live_jev_strict_systemone_envelope_rejections(
    case_name: str,
    raw_sys_body: bytes,
) -> None:
    secret_jev = f"jev-strict-reject-{case_name}-1234"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"models": ["jev-1.16.0"]})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw_sys_body)))
            self.end_headers()
            self.wfile.write(raw_sys_body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="jev",
            explicit_keys={"jev": secret_jev},
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is False
    jev = res["results"]["jev"]
    assert jev["ok"] is False
    assert jev["models_endpoint_ok"] is True
    assert jev["systemone_ok"] is False
    assert jev["error"]
    assert secret_jev not in json.dumps(res)


def test_verify_live_jev_models_http_200_error_envelope_rejected() -> None:
    secret_jev = "jev-models-error-200-5678"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"models": ["jev-1.16.0"], "error": "bad"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            _send_json(
                self,
                200,
                {"model": "jev-1.16.0", "answers": {"health": {"noul": 0.95}}},
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="jev",
            explicit_keys={"jev": secret_jev},
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is False
    jev = res["results"]["jev"]
    assert jev["models_endpoint_ok"] is False
    assert jev["systemone_ok"] is True
    assert jev["error"]
    assert secret_jev not in json.dumps(res)


@pytest.mark.parametrize(
    "health_answer",
    [
        0.95,
        {"type": "noul", "noul": 0.98},
    ],
)
def test_verify_live_jev_accepts_numeric_and_typed_noul_schemas(
    health_answer: Any,
) -> None:
    secret_jev = "jev-valid-schema-4321"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"models": ["jev-1.16.0"]})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            _send_json(
                self,
                200,
                {"model": "jev-1.16.0", "answers": {"health": health_answer}},
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="jev",
            explicit_keys={"jev": secret_jev},
            jev_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is True
    assert res["results"]["jev"]["systemone_ok"] is True
    assert res["results"]["jev"]["models_endpoint_ok"] is True
    assert secret_jev not in json.dumps(res)


@pytest.mark.parametrize(
    "case_name,payload",
    [
        ("error_only", {"error": {"message": "rate limited"}}),
        ("empty_choices", {"choices": []}),
        ("choice_missing_message", {"choices": [{"not_message": "x"}]}),
        (
            "error_with_choices",
            {"error": "bad", "choices": [{"message": {"content": "OK"}}]},
        ),
    ],
)
def test_verify_live_openrouter_strict_envelope_rejections(
    case_name: str,
    payload: dict[str, Any],
) -> None:
    secret_or = f"sk-or-strict-{case_name}-5678"

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            _send_json(self, 200, payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_Handler) as base:
        res = verify_live(
            provider="openrouter",
            explicit_keys={"openrouter": secret_or},
            openrouter_base_url=base,
            allow_windows_registry=False,
        )

    assert res["ok"] is False
    or_res = res["results"]["openrouter"]
    assert or_res["ok"] is False
    assert or_res["error"]
    assert secret_or not in json.dumps(res)


# ---------------------------------------------------------------------------
# 6. P1/P2 regressions: control chars, atomic set_keys, GetPassWarning,
#    invalid UTF-8, onboarding parity, managed-block CRLF & pair guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_sep", ["\r", "\n", "\r\n", "\x00"])
def test_multiline_and_nul_secret_rejected_without_leak(
    tmp_path: Path,
    bad_sep: str,
) -> None:
    part_a = "sk-or-prefixpart"
    part_b = "suffixpart-9999"
    bad_secret = f"{part_a}{bad_sep}{part_b}"
    secrets_path = tmp_path / "secrets.json"

    with pytest.raises(ValueError) as exc_single:
        set_key("openrouter", bad_secret, secrets_path=secrets_path)
    msg_single = str(exc_single.value)
    assert part_a not in msg_single and part_b not in msg_single
    assert bad_secret not in msg_single
    assert not secrets_path.exists()

    with pytest.raises(ValueError) as exc_multi:
        set_keys(
            {"openrouter": "sk-or-clean-1234", "jev": bad_secret},
            secrets_path=secrets_path,
        )
    msg_multi = str(exc_multi.value)
    assert part_a not in msg_multi and part_b not in msg_multi
    assert bad_secret not in msg_multi
    assert not secrets_path.exists()

    # verify_live, _get_json, and _post_json must reject BEFORE any HTTP request
    requests_seen: list[str] = []

    class _NeverHitHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests_seen.append(f"GET {self.path}")
            _send_json(self, 200, {"models": ["jev-1.16.0"]})

        def do_POST(self) -> None:  # noqa: N802
            requests_seen.append(f"POST {self.path}")
            _send_json(self, 200, {"choices": [{"message": {"content": "OK"}}]})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _run_loopback_server(_NeverHitHandler) as base:
        res_ver = verify_live(
            provider="all",
            explicit_keys={"openrouter": bad_secret, "jev": bad_secret},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )
        g_status, g_data, g_err = _get_json(f"{base}/v1/models", bad_secret, timeout_s=1.0)
        p_status, p_data, p_err = _post_json(
            f"{base}/chat/completions", {"ping": 1}, bad_secret, timeout_s=1.0
        )

    assert requests_seen == []
    assert res_ver["ok"] is False
    assert g_status == 0 and g_data is None and g_err
    assert p_status == 0 and p_data is None and p_err
    for blob in (json.dumps(res_ver), g_err, p_err):
        assert part_a not in blob
        assert part_b not in blob
        assert bad_secret not in blob
        assert repr(bad_secret)[1:-1] not in blob


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_keys_set_stdin_rejects_multiline_secret_without_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    import fractalpus.keys_setup as keys_setup_mod

    secrets_path = tmp_path / "secrets.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)

    part_a = "sk-or-stdin-line1"
    part_b = "stdin-line2-injected"
    bad_secret = f"{part_a}\r\n{part_b}\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(bad_secret))

    argv = ["keys", "set", "--openrouter", "--stdin"]
    if as_json:
        argv.append("--json")
    ns = _build_keys_parser().parse_args(argv)
    rc = ns.func(ns)
    captured = capsys.readouterr()

    assert rc != 0
    assert not secrets_path.exists()
    for blob in (captured.out, captured.err):
        assert part_a not in blob
        assert part_b not in blob


def test_set_keys_atomic_prevents_partial_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_path = tmp_path / "secrets.json"
    initial = {
        "openrouter_api_key": "sk-or-existing-0001",
        "jev_api_key": "jev-existing-0001",
    }
    secrets_path.write_text(json.dumps(initial, indent=2) + "\n", encoding="utf-8")
    initial_bytes = secrets_path.read_bytes()

    # Invalid second value, empty value, and unknown provider leave file untouched
    for bad_map in (
        {"openrouter": "sk-or-new-9999", "jev": "jev-bad\nline"},
        {"openrouter": "sk-or-new-9999", "jev": "   "},
        {"openrouter": "sk-or-new-9999", "unknown_provider": "xyz-123"},
    ):
        with pytest.raises(ValueError):
            set_keys(bad_map, secrets_path=secrets_path)
        assert secrets_path.read_bytes() == initial_bytes

    # Failure in os.replace leaves existing file untouched and cleans up temp files
    orig_replace = os.replace

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated disk full"):
        set_keys(
            {"openrouter": "sk-or-new-9999", "jev": "jev-new-9999"},
            secrets_path=secrets_path,
        )
    assert secrets_path.read_bytes() == initial_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    # Valid set_keys commits via os.replace EXACTLY once and writes both keys
    replace_calls = 0

    def _counting_replace(src: Any, dst: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _counting_replace)
    res = set_keys(
        {"openrouter": "sk-or-atomic-1111", "jev": "jev-atomic-2222"},
        secrets_path=secrets_path,
    )
    assert res["ok"] is True
    assert replace_calls == 1
    saved = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert saved["openrouter_api_key"] == "sk-or-atomic-1111"
    assert saved["jev_api_key"] == "jev-atomic-2222"


@pytest.mark.parametrize("second_key", ["", "jev-bad\ninjected"])
def test_cli_keys_set_both_refuses_partial_write_on_bad_second_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    second_key: str,
) -> None:
    import fractalpus.commands.keys_cmd as keys_cmd_mod
    import fractalpus.keys_setup as keys_setup_mod

    secrets_path = tmp_path / "secrets.json"
    initial_bytes = (
        json.dumps({"openrouter_api_key": "sk-or-orig", "jev_api_key": "jev-orig"}) + "\n"
    ).encode("utf-8")
    secrets_path.write_bytes(initial_bytes)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)

    first_key = "sk" + "-or-new-first-key-9999"
    answers = iter([first_key, second_key])
    monkeypatch.setattr(keys_cmd_mod.getpass, "getpass", lambda _p="": next(answers))

    ns = _build_keys_parser().parse_args(["keys", "set", "--both", "--prompt", "--json"])
    rc = ns.func(ns)
    captured = capsys.readouterr()

    assert rc != 0
    assert secrets_path.read_bytes() == initial_bytes
    assert first_key not in captured.out and first_key not in captured.err
    assert "jev-bad" not in captured.out and "jev-bad" not in captured.err


@pytest.mark.parametrize("prov_flag", ["--openrouter", "--both"])
def test_cli_getpass_warning_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prov_flag: str,
) -> None:
    import fractalpus.commands.keys_cmd as keys_cmd_mod
    import fractalpus.keys_setup as keys_setup_mod

    secrets_path = tmp_path / "secrets.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)

    leaked_secret = "sk" + "-or-should-never-persist-7777"

    def _warn_getpass(prompt: str = "") -> str:
        warnings.warn("Warning: Password input may be echoed.", getpass.GetPassWarning)
        return leaked_secret

    monkeypatch.setattr(keys_cmd_mod.getpass, "getpass", _warn_getpass)

    ns = _build_keys_parser().parse_args(["keys", "set", prov_flag, "--prompt", "--json"])
    rc = ns.func(ns)
    captured = capsys.readouterr()

    assert rc != 0
    assert not secrets_path.exists()
    assert leaked_secret not in captured.out
    assert leaked_secret not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "echo" in payload["error"].lower()


def test_invalid_utf8_and_crlf_keyfiles_handled_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import fractalpus.keys_setup as keys_setup_mod

    bad_file = tmp_path / "bad_utf8.key"
    bad_file.write_bytes(b"\xff\xfe\x00invalid")

    secrets_path = tmp_path / "secrets.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keys_setup_mod, "default_secrets_path", lambda: secrets_path)

    # CLI --from-file exits non-zero cleanly (no uncaught UnicodeDecodeError)
    ns = _build_keys_parser().parse_args(
        ["keys", "set", "--openrouter", "--from-file", str(bad_file), "--json"]
    )
    rc = ns.func(ns)
    captured = capsys.readouterr()
    assert rc != 0
    assert not secrets_path.exists()
    payload = json.loads(captured.out)
    assert payload["ok"] is False

    # resolve_key handles invalid UTF-8 and embedded CR/LF in .ops/.jev.key
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    jev_key_path = ops_dir / ".jev.key"

    jev_key_path.write_bytes(b"\xff\xfe\x00invalid")
    assert resolve_key(
        "jev",
        repo_root=repo,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (None, None)

    jev_key_path.write_bytes(b"jev-line1\r\njev-line2\n")
    assert resolve_key(
        "jev",
        repo_root=repo,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    ) == (None, None)


def test_check_recommended_keys_presence_parity(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    missing_secrets = tmp_path / "missing_secrets.json"

    res_none = polyglot_onboard.check_recommended_keys_presence(
        empty_repo,
        secrets_path=missing_secrets,
        env={},
        allow_windows_registry=False,
    )
    assert res_none["openrouter"]["configured"] is False
    assert res_none["jev"]["configured"] is False
    assert res_none["all_configured"] is False

    # 1. Global secrets store
    s_or_global = "sk" + "-or-parity-global-1111"
    s_jev_global = "jev-parity-global-2222"
    global_secrets = tmp_path / "global_secrets.json"
    set_keys(
        {"openrouter": s_or_global, "jev": s_jev_global},
        secrets_path=global_secrets,
    )
    res_global = polyglot_onboard.check_recommended_keys_presence(
        empty_repo,
        secrets_path=global_secrets,
        env={},
        allow_windows_registry=False,
    )
    assert res_global["all_configured"] is True
    assert s_or_global not in json.dumps(res_global)
    assert s_jev_global not in json.dumps(res_global)

    # 2. Repo-local .ops/.jev.key
    keyfile_repo = tmp_path / "keyfile_repo"
    (keyfile_repo / ".ops").mkdir(parents=True)
    s_jev_file = "jev-parity-keyfile-3333"
    (keyfile_repo / ".ops" / ".jev.key").write_text(s_jev_file + "\n", encoding="utf-8")
    res_keyfile = polyglot_onboard.check_recommended_keys_presence(
        keyfile_repo,
        secrets_path=missing_secrets,
        env={},
        allow_windows_registry=False,
    )
    assert res_keyfile["openrouter"]["configured"] is False
    assert res_keyfile["jev"]["configured"] is True
    assert s_jev_file not in json.dumps(res_keyfile)

    # 3. Repo-local .ops/fractalpus.local.json
    local_repo = tmp_path / "local_repo"
    (local_repo / ".ops").mkdir(parents=True)
    s_or_local = "sk" + "-or-parity-local-4444"
    (local_repo / ".ops" / "fractalpus.local.json").write_text(
        json.dumps({"openrouter_api_key": s_or_local}),
        encoding="utf-8",
    )
    res_local = polyglot_onboard.check_recommended_keys_presence(
        local_repo,
        secrets_path=missing_secrets,
        env={},
        allow_windows_registry=False,
    )
    assert res_local["openrouter"]["configured"] is True
    assert res_local["jev"]["configured"] is False
    assert s_or_local not in json.dumps(res_local)

    # 4. Environment variables
    s_or_env = "sk-or-parity-env-5555"
    s_jev_env = "jev-parity-env-6666"
    res_env = polyglot_onboard.check_recommended_keys_presence(
        empty_repo,
        secrets_path=missing_secrets,
        env={"OPENROUTER_API_KEY": s_or_env, "JEV_API_KEY": s_jev_env},
        allow_windows_registry=False,
    )
    assert res_env["all_configured"] is True
    assert s_or_env not in json.dumps(res_env)
    assert s_jev_env not in json.dumps(res_env)


@pytest.mark.parametrize(
    "case_name,content",
    [
        (
            "orphan_end",
            "# Header\n<!-- FRACTALPUS:MANAGED:END -->\nFooter\n",
        ),
        (
            "reversed_markers",
            "<!-- FRACTALPUS:MANAGED:END -->\nbody\n<!-- FRACTALPUS:MANAGED:START -->\n",
        ),
        (
            "duplicate_start",
            "<!-- FRACTALPUS:MANAGED:START -->\n<!-- FRACTALPUS:MANAGED:START -->\n<!-- FRACTALPUS:MANAGED:END -->\n",
        ),
        (
            "duplicate_end",
            "<!-- FRACTALPUS:MANAGED:START -->\nbody\n<!-- FRACTALPUS:MANAGED:END -->\n<!-- FRACTALPUS:MANAGED:END -->\n",
        ),
    ],
)
def test_inject_four_system_playbook_rejects_malformed_markers(
    tmp_path: Path,
    case_name: str,
    content: str,
) -> None:
    agents_path = tmp_path / "AGENTS.md"
    original_bytes = content.encode("utf-8")
    agents_path.write_bytes(original_bytes)

    assert _inject_four_system_playbook(tmp_path) is False
    assert agents_path.read_bytes() == original_bytes


def test_inject_four_system_playbook_preserves_crlf_and_is_idempotent(
    tmp_path: Path,
) -> None:
    agents_path = tmp_path / "AGENTS.md"
    prefix = "# Custom Header\r\n<!-- FRACTALPUS:MANAGED:START -->\r\nManaged line\r\n"
    suffix = "<!-- FRACTALPUS:MANAGED:END -->\r\n# Custom Footer\r\n"
    agents_path.write_bytes((prefix + suffix).encode("utf-8"))

    assert _inject_four_system_playbook(tmp_path) is True
    after_first = agents_path.read_bytes()
    decoded = after_first.decode("utf-8")
    # Every LF must be preceded by CR
    assert "\n" in decoded
    assert "\n" not in decoded.replace("\r\n", "")
    assert decoded.startswith("# Custom Header\r\n<!-- FRACTALPUS:MANAGED:START -->\r\n")
    assert decoded.endswith(suffix)
    assert decoded.count("4-System Yin-Yang Keys & Full Power Playbook") == 1

    # Second call is a strict byte-for-byte no-op
    assert _inject_four_system_playbook(tmp_path) is False
    assert agents_path.read_bytes() == after_first
