"""Tests for unified downstream keys setup, model whitelisting, and provider auto-routing."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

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
    DEFAULT_WHITELIST_MODELS,
    clear_key,
    configure_model_whitelist,
    keys_status,
    resolve_key,
    set_key,
    verify_live,
)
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
    assert floor["provider"]["sort"] == "price"
    assert floor["provider"]["max_price"] == {"prompt": 0.05, "completion": 0.30}
    assert floor["reasoning"] == {"effort": "none"}
    assert floor["base_url"] == OPENROUTER_BASE_URL

    # 2. balanced (default) with Ultrafast spike guard
    balanced = select_provider_route(task_kind="humanizer")
    assert balanced["mode"] == "balanced"
    assert balanced["provider"]["require_parameters"] is True
    assert balanced["provider"]["max_price"] == {"prompt": 0.16, "completion": 0.65}
    assert balanced["reasoning"] == {"effort": "none"}

    # 3. nitro (by task kind and by latency budget <= 600ms)
    nitro_task = select_provider_route(task_kind="interactive_hook")
    assert nitro_task["mode"] == "nitro"
    assert nitro_task["provider"]["sort"] == "throughput"
    nitro_lat = select_provider_route(task_kind="general", latency_budget_ms=500)
    assert nitro_lat["mode"] == "nitro"

    # 4. deep_reasoning
    deep = select_provider_route(task_kind="root_cause_forensics")
    assert deep["mode"] == "deep_reasoning"
    assert deep["reasoning"] == {"effort": "high"}
    assert deep["provider"]["require_parameters"] is True
    deep_flag = select_provider_route(task_kind="general", needs_reasoning=True)
    assert deep_flag["mode"] == "deep_reasoning"

    # 5. privacy_strict & eu_in_region
    priv = select_provider_route(task_kind="general", privacy_mode="privacy_strict")
    assert priv["mode"] == "privacy_strict"
    assert priv["provider"]["data_collection"] == "deny"
    assert priv["base_url"] == OPENROUTER_BASE_URL

    eu = select_provider_route(task_kind="general", privacy_mode="eu_in_region")
    assert eu["mode"] == "eu_in_region"
    assert eu["provider"]["data_collection"] == "deny"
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


def test_verify_live_loopback_http_server_and_redaction(tmp_path: Path) -> None:
    received: list[dict[str, Any]] = []
    secret_or = "sk" + "-or-loopback-synthetic-12345"
    secret_jev = "jev" + "-loopback-synthetic-67890"

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            resp = json.dumps(
                {"choices": [{"message": {"content": "OK"}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        res = verify_live(
            provider="all",
            env={"OPENROUTER_API_KEY": secret_or, "JEV_API_KEY": secret_jev},
            openrouter_base_url=base,
            jev_base_url=base,
            allow_windows_registry=False,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert res["ok"] is True
    assert res["results"]["openrouter"]["ok"] is True
    assert res["results"]["jev"]["ok"] is True
    serialized = json.dumps(res)
    assert secret_or not in serialized
    assert secret_jev not in serialized
    assert len(received) == 2
    assert received[0]["body"]["model"] == RECOMMENDED_MODEL
    assert received[0]["body"]["reasoning"] == {"effort": "none"}
    assert received[1]["body"]["model"] == "jev-1.16.0"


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
