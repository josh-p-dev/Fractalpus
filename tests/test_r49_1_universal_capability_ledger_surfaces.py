"""Behavioral E2E tests for Rev 49.1 Universal Capability Ledger surfaces.

Covers:
1. Self-registering CLI cell auto-discovery (``octopus-census``) and flag parsing.
2. ``cmd_octopus_census`` live JSON, banner-only, strict-report (exit 2 & 0), and ``--record``.
3. ``MCPServer`` JSON-RPC 2.0 end-to-end:
   - zero import-time mutation of ``_TOOL_REGISTRY``
   - ``initialize``, ``tools/list``, ``tools/call`` for ``octopus_organ_census`` (full & compact)
   - ``tools/call`` for ``octopus_ledger_report`` (``organ_id``, ``kind``, ``limit``)
   - traversal, credential paths, link escapes, and historical event sanitization
4. End-to-end ``available -> enabled -> invoked -> effective`` rollup across
   ``record_organ_activation`` -> ``run_organ_census`` -> MCP tools.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_discovery_errors
from fractalpus.mcp_server import octopus_ledger_tools
from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import _TOOL_REGISTRY, MCPToolError

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _make_temp_repo(tmp_path: Path, name: str = "sample_repo") -> Path:
    """Create an isolated temp repo with a minimal ``fractalpus/`` package and ``.ops/``."""
    repo = tmp_path / name
    pkg = repo / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (pkg / "alpha_organ.py").write_text(
        '"""Sample live organ module."""\n\ndef run() -> str:\n    return "ok"\n',
        encoding="utf-8",
    )
    return repo


def _decode_tool_response(response: dict[str, Any]) -> dict[str, Any]:
    """Extract and parse JSON payload from a successful MCPServer tools/call response."""
    assert "error" not in response or response["error"] is None, f"Unexpected JSON-RPC error: {response}"
    result = response["result"]
    assert result.get("isError") is False, f"Tool returned isError=True: {result}"
    content = result.get("content")
    assert isinstance(content, list) and content
    payload = json.loads(content[0]["text"])
    assert isinstance(payload, dict)
    return payload


@pytest.fixture()
def registered_octopus_tools() -> list[str]:
    """Restore only ledger tools so lazily bootstrapped defaults survive teardown."""
    snapshot = dict(_TOOL_REGISTRY)
    names = octopus_ledger_tools.register_octopus_ledger_tools()
    try:
        yield names
    finally:
        for name in names:
            if name in snapshot:
                _TOOL_REGISTRY[name] = snapshot[name]
            else:
                _TOOL_REGISTRY.pop(name, None)


# ---------------------------------------------------------------------------
# 1. CLI Cell Auto-Discovery & Argument Parsing
# ---------------------------------------------------------------------------


def test_cli_cell_auto_discovery_registers_octopus_census_cleanly() -> None:
    specs = discover_commands(reload=True)
    assert get_discovery_errors() == []
    assert "octopus-census" in specs

    spec = specs["octopus-census"]
    assert spec.group == "telemetry"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_cli_cell_register_parser_parses_all_flags() -> None:
    specs = discover_commands(reload=True)
    assert get_discovery_errors() == []
    spec = specs["octopus-census"]
    assert spec.register_parser is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(
        [
            "octopus-census",
            "--live",
            "--json",
            "--strict-report",
            "--banner-only",
            "--ops-dir",
            ".ops",
            "--repo-root",
            ".",
            "--top-n",
            "5",
            "--autophagy-min-waves",
            "4",
            "--status",
            "EFFECTIVE_LIVE",
            "--record",
        ]
    )

    assert args.command == "octopus-census"
    assert args.live is True
    assert args.json is True
    assert args.strict_report is True
    assert args.banner_only is True
    assert args.ops_dir == ".ops"
    assert args.repo_root == "."
    assert args.top_n == 5
    assert args.autophagy_min_waves == 4
    assert args.status == "EFFECTIVE_LIVE"
    assert args.record is True
    assert args.func is spec.handler


# ---------------------------------------------------------------------------
# 2. CLI cmd_octopus_census Behavioral Tests
# ---------------------------------------------------------------------------


def test_cli_cmd_octopus_census_live_json_and_banner_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("fractalpus.octopus_ledger.census")
    emitter = pytest.importorskip("fractalpus.octopus_ledger.emitter")

    repo = _make_temp_repo(tmp_path)
    ops_dir = repo / ".ops"
    emitter.record_organ_activation(
        "fractalpus.alpha_organ",
        phase="cli_test",
        invoked=True,
        effective=True,
        latency_ms=12.5,
        tokens_saved_est=250,
        cost_usd_saved=0.05,
        ops_dir=ops_dir,
        kind="python_module",
    )

    specs = discover_commands(reload=True)
    spec = specs["octopus-census"]
    assert spec.register_parser is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    # --live --json
    json_args = parser.parse_args(
        [
            "octopus-census",
            "--live",
            "--json",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
        ]
    )
    rc_json = json_args.func(json_args)
    assert rc_json == 0
    stdout_json = capsys.readouterr().out
    report = json.loads(stdout_json)
    for key in ("counts", "digest_banner", "organs", "ledger_summary"):
        assert key in report
    assert isinstance(report["counts"], dict)
    assert isinstance(report["organs"], list)
    assert isinstance(report["ledger_summary"], dict)
    assert report["counts"]["effective_live"] >= 1

    # --banner-only
    banner_args = parser.parse_args(
        [
            "octopus-census",
            "--live",
            "--banner-only",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
        ]
    )
    rc_banner = banner_args.func(banner_args)
    assert rc_banner == 0
    banner_out = capsys.readouterr().out.strip()
    assert banner_out
    assert "\n" not in banner_out
    assert len(banner_out) <= 200


def test_cli_cmd_octopus_census_strict_report_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("fractalpus.octopus_ledger.census")
    emitter = pytest.importorskip("fractalpus.octopus_ledger.emitter")

    repo = _make_temp_repo(tmp_path, "strict_repo")
    ops_dir = repo / ".ops"

    specs = discover_commands(reload=True)
    spec = specs["octopus-census"]
    assert spec.register_parser is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    strict_args = parser.parse_args(
        [
            "octopus-census",
            "--live",
            "--strict-report",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
        ]
    )

    # Empty ledger -> alpha_organ is UNWIRED and effective_live == 0 -> exit code 2
    rc_fail = strict_args.func(strict_args)
    capsys.readouterr()
    assert rc_fail == 2

    # Seed real activation event making every discovered organ EFFECTIVE_LIVE -> exit code 0
    emitter.record_organ_activation(
        "fractalpus.alpha_organ",
        phase="runtime",
        invoked=True,
        effective=True,
        ops_dir=ops_dir,
        kind="python_module",
    )
    rc_pass = strict_args.func(strict_args)
    capsys.readouterr()
    assert rc_pass == 0


@pytest.mark.parametrize("custom_ops", [False, True])
def test_cli_cmd_octopus_census_record_writes_activation_event(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    custom_ops: bool,
) -> None:
    pytest.importorskip("fractalpus.octopus_ledger.census")
    emitter = pytest.importorskip("fractalpus.octopus_ledger.emitter")

    repo = _make_temp_repo(tmp_path, "record_repo")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "unrelated"))
    ops_dir = repo / ("custom" if custom_ops else ".ops")
    ledger_path = ops_dir / emitter.LEDGER_FILENAME
    assert emitter.emit_organ_event("seed", "invoked", ops_dir=ops_dir)

    specs = discover_commands(reload=True)
    spec = specs["octopus-census"]
    assert spec.register_parser is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(
        [
            "octopus-census",
            "--live",
            "--record",
            "--json",
            "--repo-root",
            str(repo),
            *(["--ops-dir", str(ops_dir)] if custom_ops else []),
        ]
    )
    rc = args.func(args)
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["ledger_summary"]["total_events"] == 1
    assert report["ledger_only_capabilities"][0]["capability_id"] == "seed"
    assert not (tmp_path / "unrelated").exists()

    events = emitter.read_ledger_events(ledger_path=ledger_path)
    census_events = [e for e in events if e.get("organ_id") == "octopus_census"]
    assert any(e.get("event_type") == "invoked" for e in census_events)
    assert any(e.get("event_type") == "effective" for e in census_events)
    assert all(e.get("kind") == "cli_cell" for e in census_events)


def test_failed_census_never_records_effectiveness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.commands.octopus_census_cell import cmd_octopus_census
    from fractalpus.octopus_ledger import census, read_ledger_events

    def fail(**kwargs: Any) -> None:
        raise OSError("census interrupted")

    monkeypatch.setattr(census, "run_organ_census", fail)
    with pytest.raises(OSError, match="census interrupted"):
        cmd_octopus_census(argparse.Namespace(ops_dir=tmp_path, record=True))
    assert all(e["event_type"] != "effective" for e in read_ledger_events(tmp_path))


# ---------------------------------------------------------------------------
# 3. MCPServer JSON-RPC 2.0 End-to-End & Security
# ---------------------------------------------------------------------------


def test_mcp_octopus_ledger_tools_zero_import_time_registry_mutation() -> None:
    code = (
        "import json\n"
        "from fractalpus.mcp_server.tools import _TOOL_REGISTRY\n"
        "before = sorted(_TOOL_REGISTRY.keys())\n"
        "from fractalpus.mcp_server import octopus_ledger_tools as mod\n"
        "after_import = sorted(_TOOL_REGISTRY.keys())\n"
        "registered = mod.register_octopus_ledger_tools()\n"
        "after_register = sorted(_TOOL_REGISTRY.keys())\n"
        "print(json.dumps({\n"
        "    'before': before,\n"
        "    'after_import': after_import,\n"
        "    'registered': registered,\n"
        "    'after_register': after_register,\n"
        "}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKTREE_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    data = json.loads(proc.stdout.strip())
    assert data["after_import"] == data["before"]
    assert "octopus_organ_census" not in data["after_import"]
    assert "octopus_ledger_report" not in data["after_import"]
    assert data["registered"] == ["octopus_ledger_report", "octopus_organ_census"]
    assert "octopus_organ_census" in data["after_register"]
    assert "octopus_ledger_report" in data["after_register"]


def test_mcp_server_jsonrpc_census_and_report_roundtrip(
    tmp_path: Path,
    registered_octopus_tools: list[str],
) -> None:
    pytest.importorskip("fractalpus.octopus_ledger.census")
    emitter = pytest.importorskip("fractalpus.octopus_ledger.emitter")

    assert registered_octopus_tools == ["octopus_ledger_report", "octopus_organ_census"]

    repo = _make_temp_repo(tmp_path, "mcp_repo")
    ops_dir = repo / ".ops"
    emitter.record_organ_activation(
        "fractalpus.alpha_organ",
        phase="mcp_test",
        invoked=True,
        effective=True,
        latency_ms=8.0,
        tokens_saved_est=120,
        cost_usd_saved=0.02,
        ops_dir=ops_dir,
        kind="python_module",
    )
    emitter.record_organ_activation(
        "other_helper",
        phase="mcp_test",
        invoked=True,
        effective=False,
        ops_dir=ops_dir,
        kind="cli_cell",
    )

    server = MCPServer(repo_root=repo)

    # initialize
    init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert "serverInfo" in init_resp["result"]

    # tools/list
    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert "octopus_organ_census" in tool_names
    assert "octopus_ledger_report" in tool_names

    # tools/call octopus_organ_census (full)
    census_full_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "octopus_organ_census",
                "arguments": {"ops_dir": ".ops", "top_n": 5},
            },
        }
    )
    assert census_full_resp is not None
    census_full = _decode_tool_response(census_full_resp)
    assert "organs" in census_full
    assert len(census_full["organs"]) == 1
    assert census_full["counts"]["effective_live"] == 1
    assert len(census_full["digest_banner"]) <= 200

    # tools/call octopus_organ_census (compact=True omits organs)
    census_compact_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "octopus_organ_census",
                "arguments": {"ops_dir": ".ops", "compact": True},
            },
        }
    )
    assert census_compact_resp is not None
    census_compact = _decode_tool_response(census_compact_resp)
    assert "organs" not in census_compact
    for key in ("counts", "digest_banner", "top_roi_organs", "autophagy_candidates", "ledger_summary"):
        assert key in census_compact

    # tools/call octopus_ledger_report with organ_id, kind, limit
    report_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "octopus_ledger_report",
                "arguments": {
                    "ops_dir": ".ops",
                    "organ_id": "fractalpus.alpha_organ",
                    "kind": "python_module",
                    "limit": 1,
                },
            },
        }
    )
    assert report_resp is not None
    report_payload = _decode_tool_response(report_resp)
    assert report_payload["summary"]["total_events"] == 2  # invoked + effective
    assert len(report_payload["recent_events"]) == 1
    assert report_payload["recent_events"][0]["organ_id"] == "fractalpus.alpha_organ"


@pytest.mark.parametrize(
    ("ops_dir", "error"),
    [("../outside", "Path traversal"), (".env", "Hard Privacy Rail")],
)
def test_mcp_path_traversal_and_privacy_rail_fail_closed(
    tmp_path: Path,
    registered_octopus_tools: list[str],
    ops_dir: str,
    error: str,
) -> None:
    _ = registered_octopus_tools
    repo = _make_temp_repo(tmp_path, "sec_repo")
    server = MCPServer(repo_root=repo)

    for tool_name in ("octopus_organ_census", "octopus_ledger_report"):
        with pytest.raises(MCPToolError, match=error):
            octopus_ledger_tools.call_octopus_ledger_tool(
                tool_name,
                {"ops_dir": ops_dir},
                repo_root=repo,
            )

        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": {"ops_dir": ops_dir},
                },
            }
        )
        assert resp is not None
        assert resp.get("error") is not None or resp["result"].get("isError") is True


def _link_ledger_fixture(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Unprivileged Windows can still redirect either path component via a junction.
        import _winapi

        if target.is_file():
            target.unlink()
            target.mkdir()
        _winapi.CreateJunction(str(target), str(link))
    assert link.resolve() == target.resolve()


@pytest.mark.parametrize("tool_name", ["octopus_organ_census", "octopus_ledger_report"])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("link_at", ["directory", "ledger", "credential_alias"])
def test_mcp_handlers_reject_unsafe_ledger_links(
    tmp_path: Path, tool_name: str, explicit: bool, link_at: str,
) -> None:
    repo = _make_temp_repo(tmp_path)
    ops = repo / ("custom" if explicit else ".ops")
    args = {"ops_dir": ops.name} if explicit else {}
    if link_at == "directory":
        if ops.exists():
            ops.rmdir()
        target = tmp_path / "outside"
        target.mkdir()
        _link_ledger_fixture(ops, target)
        # The final file resolves back inside. Only the directory check can reject this.
        safe = repo / "safe.jsonl"
        safe.write_text("{}\n", encoding="utf-8")
        _link_ledger_fixture(target / "capability_ledger.jsonl", safe)
        assert (ops / "capability_ledger.jsonl").resolve() == safe.resolve()
    else:
        ops.mkdir(exist_ok=True)
        link = ops / "capability_ledger.jsonl"
        target = repo / ".env" if link_at == "credential_alias" else tmp_path / "outside.jsonl"
        target.write_text('{"organ_id":"outside"}\n', encoding="utf-8")
        _link_ledger_fixture(link, target)

    # Exercise each handler directly so pre-validation in the dispatcher can't mask a bug.
    spec = octopus_ledger_tools.get_octopus_ledger_tool(tool_name)
    assert spec is not None
    error = "Hard Privacy Rail" if link_at == "credential_alias" else "Path traversal"
    with pytest.raises(MCPToolError, match=error):
        spec.handler(args, repo)


def test_mcp_report_scrubs_historical_events_and_rollups(
    tmp_path: Path, registered_octopus_tools: list[str],
) -> None:
    repo = _make_temp_repo(tmp_path)
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    old = {
        "organ_id": "legacy",
        "event_type": "invoked",
        "kind": "bearer old-kind",
        "detail": {"apiKey": "old-key", "nested": ["b'ghp_old'", "useful"]},
        "tokens_saved_est": 17,
    }
    ledger.write_text(json.dumps(old) + "\n", encoding="utf-8")
    response = MCPServer(repo_root=repo).handle_message(
        {
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {"name": "octopus_ledger_report", "arguments": {}},
        }
    )
    assert response is not None
    report = _decode_tool_response(response)
    for secret in ("old-kind", "old-key", "ghp_old"):
        assert secret not in json.dumps(response)
    (event,) = report["recent_events"]
    assert event["detail"] == {"apiKey": "[REDACTED]", "nested": ["[REDACTED]", "useful"]}
    assert report["summary"]["by_organ"]["legacy"]["kind"] == "[REDACTED]"
    assert report["summary"]["totals"]["tokens_saved_est"] == 17
    assert json.loads(ledger.read_text(encoding="utf-8")) == old


# ---------------------------------------------------------------------------
# 4. End-to-End available -> enabled -> invoked -> effective Rollup
# ---------------------------------------------------------------------------


def test_end_to_end_lifecycle_rollup_emitter_census_and_mcp(
    tmp_path: Path,
    registered_octopus_tools: list[str],
) -> None:
    census = pytest.importorskip("fractalpus.octopus_ledger.census")
    emitter = pytest.importorskip("fractalpus.octopus_ledger.emitter")
    _ = registered_octopus_tools

    repo = _make_temp_repo(tmp_path, "rollup_repo")
    ops_dir = repo / ".ops"
    organ_id = "fractalpus.alpha_organ"

    # Emit the full Honesty Ladder lifecycle through record_organ_activation
    emitter.record_organ_activation(
        organ_id,
        event_type="available",
        phase="boot",
        ops_dir=ops_dir,
        kind="python_module",
    )
    emitter.record_organ_activation(
        organ_id,
        event_type="enabled",
        phase="config",
        ops_dir=ops_dir,
        kind="python_module",
    )
    emitter.record_organ_activation(
        organ_id,
        phase="runtime",
        invoked=True,
        effective=True,
        latency_ms=17.25,
        tokens_saved_est=400,
        cost_usd_saved=0.08,
        ops_dir=ops_dir,
        kind="python_module",
    )
    emitter.record_organ_activation(
        organ_id,
        phase="runtime",
        invoked=True,
        effective=True,
        latency_ms=22.75,
        tokens_saved_est=600,
        cost_usd_saved=0.12,
        ops_dir=ops_dir,
        kind="python_module",
    )

    # Verify via run_organ_census
    census_report = census.run_organ_census(repo_root=repo, ops_dir=ops_dir)
    assert census_report["counts"]["effective_live"] == 1
    assert census_report["counts"]["unwired"] == 0
    row = next(r for r in census_report["organs"] if r["organ_id"] == organ_id)
    assert row["status"] == "EFFECTIVE_LIVE"
    assert row["available"] == 1
    assert row["enabled"] == 1
    assert row["invoked"] == 2
    assert row["effective"] == 2
    assert row["tokens_saved_est"] == 1000
    assert row["cost_usd_saved"] == pytest.approx(0.20, abs=1e-6)
    assert row["latency_ms"] is not None

    # Verify via MCP octopus_organ_census and octopus_ledger_report
    server = MCPServer(repo_root=repo)
    mcp_census_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "octopus_organ_census",
                "arguments": {"ops_dir": ".ops"},
            },
        }
    )
    assert mcp_census_resp is not None
    mcp_census = _decode_tool_response(mcp_census_resp)
    mcp_row = next(r for r in mcp_census["organs"] if r["organ_id"] == organ_id)
    assert mcp_row["available"] == 1
    assert mcp_row["enabled"] == 1
    assert mcp_row["invoked"] == 2
    assert mcp_row["effective"] == 2
    assert mcp_row["tokens_saved_est"] == 1000
    assert mcp_row["cost_usd_saved"] == pytest.approx(0.20, abs=1e-6)

    mcp_report_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "octopus_ledger_report",
                "arguments": {"ops_dir": ".ops", "organ_id": organ_id, "limit": 20},
            },
        }
    )
    assert mcp_report_resp is not None
    mcp_report = _decode_tool_response(mcp_report_resp)
    totals = mcp_report["summary"]["totals"]
    assert mcp_report["summary"]["total_events"] == 6
    assert totals["available"] == 1
    assert totals["enabled"] == 1
    assert totals["invoked"] == 2
    assert totals["effective"] == 2
    assert totals["latency_ms"] == pytest.approx(40.0, abs=1e-6)
    assert totals["tokens_saved_est"] == 1000
    assert totals["cost_usd_saved"] == pytest.approx(0.20, abs=1e-6)
    assert len(mcp_report["recent_events"]) == mcp_report["summary"]["total_events"]
