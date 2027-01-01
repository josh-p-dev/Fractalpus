"""Behavioral tests for HC-3 (#9242) Strangler-Fig extraction.

Covers ``fractalpus/live_probes.py`` -> ``fractalpus/strangler_cells/live_probes_helpers.py``
and ``fractalpus/mcp_server/ghost_hands_tools.py`` -> ``fractalpus/strangler_cells/mcp_ghost_hands_helpers.py``.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus import live_probes
from fractalpus.mcp_server import ghost_hands_tools
from fractalpus.mcp_server.tools import MCPToolError
from fractalpus.strangler_cells import live_probes_helpers, mcp_ghost_hands_helpers

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_strangler_cells_line_budgets() -> None:
    lp_helpers = REPO_ROOT / "fractalpus" / "strangler_cells" / "live_probes_helpers.py"
    gh_helpers = REPO_ROOT / "fractalpus" / "strangler_cells" / "mcp_ghost_hands_helpers.py"
    lp_orig = REPO_ROOT / "fractalpus" / "live_probes.py"
    gh_orig = REPO_ROOT / "fractalpus" / "mcp_server" / "ghost_hands_tools.py"

    assert len(lp_helpers.read_text(encoding="utf-8").splitlines()) < 800
    assert len(gh_helpers.read_text(encoding="utf-8").splitlines()) < 800
    assert len(lp_orig.read_text(encoding="utf-8").splitlines()) < 1600
    assert len(gh_orig.read_text(encoding="utf-8").splitlines()) < 1650


def test_public_api_reexports_match_cells() -> None:
    assert live_probes.ProbeSpec is live_probes_helpers.ProbeSpec
    assert live_probes.HONESTY_LEVELS == live_probes_helpers.HONESTY_LEVELS
    assert live_probes.build_scrubbed_env is live_probes_helpers.build_scrubbed_env
    assert live_probes.format_table is live_probes_helpers.format_table
    assert live_probes.run_subprocess_with_timeout is live_probes_helpers.run_subprocess_with_timeout
    assert live_probes._WarmHookWorker is live_probes_helpers._WarmHookWorker

    assert ghost_hands_tools.resolve_default_workspace_root is mcp_ghost_hands_helpers.resolve_default_workspace_root
    assert ghost_hands_tools._sanitize_payload is mcp_ghost_hands_helpers._sanitize_payload
    assert ghost_hands_tools._validate_loopback_host is mcp_ghost_hands_helpers._validate_loopback_host
    assert ghost_hands_tools._validate_port is mcp_ghost_hands_helpers._validate_port
    assert ghost_hands_tools._load_handoff_store is mcp_ghost_hands_helpers._load_handoff_store
    assert ghost_hands_tools._save_handoff_store is mcp_ghost_hands_helpers._save_handoff_store


def test_live_probes_helpers_behavior(tmp_path: Path) -> None:
    spec = live_probes_helpers.ProbeSpec(
        id="sample.probe",
        expected_level="UNIT_VERIFIED",
        budget_ms=100,
        failure_code="SAMPLE_FAIL",
        remediation="Fix sample.",
        target="sample.py",
    )
    res = live_probes_helpers._make_result(spec, "UNIT_VERIFIED", 42.5)
    assert res["id"] == "sample.probe"
    assert res["status"] == "UNIT_VERIFIED"
    assert res["over_budget"] is False
    assert res["budget_ms"] == 100

    env = live_probes_helpers.build_scrubbed_env(tmp_path)
    assert env["HOME"] == str(tmp_path)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"

    table = live_probes_helpers.format_table({"probes": [res], "over_budget_count": 0})
    assert "sample.probe" in table
    assert "UNIT_VERIFIED" in table


def test_mcp_ghost_hands_helpers_behavior(tmp_path: Path) -> None:
    assert mcp_ghost_hands_helpers._is_loopback_host("127.0.0.1") is True
    assert mcp_ghost_hands_helpers._is_loopback_host("localhost") is True
    assert mcp_ghost_hands_helpers._is_loopback_host("::1") is True
    assert mcp_ghost_hands_helpers._is_loopback_host("example.com") is False

    assert mcp_ghost_hands_helpers._validate_port({"port": 8787}, "port", 8787) == 8787
    try:
        mcp_ghost_hands_helpers._validate_port({"port": 0}, "port", 8787)
        raise AssertionError("expected MCPToolError for port 0")
    except MCPToolError:
        pass

    assert mcp_ghost_hands_helpers._format_loopback_url("127.0.0.1", 8787) == "http://127.0.0.1:8787"
    assert mcp_ghost_hands_helpers._format_loopback_url("::1", 8787) == "http://[::1]:8787"

    entry = mcp_ghost_hands_helpers._record_tier_b_handoff(
        tmp_path,
        action="click",
        target="submit",
        surface="desktop",
        reason="requires confirmation",
        rule_id="captcha_or_turnstile",
        summary="paused safely",
    )
    assert entry["status"] == "pending"
    loaded = mcp_ghost_hands_helpers._load_handoff_store(tmp_path)
    assert len(loaded) == 1
    assert loaded[0]["handoff_id"] == entry["handoff_id"]

    ts = mcp_ghost_hands_helpers._utc_now_iso()
    assert ts.endswith("Z")


def test_no_utc_import_in_owned_files() -> None:
    owned = [
        REPO_ROOT / "fractalpus" / "live_probes.py",
        REPO_ROOT / "fractalpus" / "mcp_server" / "ghost_hands_tools.py",
        REPO_ROOT / "fractalpus" / "strangler_cells" / "live_probes_helpers.py",
        REPO_ROOT / "fractalpus" / "strangler_cells" / "mcp_ghost_hands_helpers.py",
        Path(__file__).resolve(),
    ]
    forbidden = "from datetime " + "import UTC"
    for path in owned:
        text = path.read_text(encoding="utf-8")
        assert forbidden not in text, f"UTC import found in {path}"


def test_live_probes_helpers_live_entrypoints(tmp_path: Path) -> None:
    import sys

    timed_out, rc, stdout, _stderr = live_probes_helpers.run_subprocess_with_timeout(
        [sys.executable, "-c", "print('hc3_ok')"],
        timeout_s=15.0,
    )
    assert timed_out is False
    assert rc == 0
    assert "hc3_ok" in stdout

    spec = live_probes_helpers.ProbeSpec(
        id="core.bus_contract",
        expected_level="UNIT_VERIFIED",
        budget_ms=20,
        failure_code="BUS_CONTRACT_FAILED",
        remediation="Check bus contract.",
        target="fractalpus/bus_contract.py",
    )
    assert live_probes.effective_budget_ms(spec, is_windows=False) == 20
    worker = live_probes_helpers._WarmHookWorker(live_probes_helpers.build_scrubbed_env(tmp_path))
    worker.close()
    assert worker.broken is False


def test_mcp_ghost_hands_helpers_live_entrypoints(tmp_path: Path) -> None:
    from fractalpus.mcp_server import tools as mcp_tools

    registered = ghost_hands_tools.register_ghost_hands_tools()
    assert isinstance(registered, list)
    tool_names = [t["name"] for t in mcp_tools.list_tools()]
    assert "ghost_hands_watch" in tool_names

    parsed_path = mcp_ghost_hands_helpers._parse_uri_or_path(str(tmp_path))
    assert parsed_path == tmp_path

    parsed_json = mcp_ghost_hands_helpers._parse_cli_json_stdout('log line\n{"ok": true, "n": 3}\n')
    assert parsed_json == {"ok": True, "n": 3}

    assert mcp_ghost_hands_helpers._validate_loopback_host({"host": "127.0.0.1"}, "host", "127.0.0.1") == "127.0.0.1"
    redacted = mcp_ghost_hands_helpers._redact_secrets("Bearer abcdefghijklmnop")
    assert "<redacted>" in redacted
    sanitized = mcp_ghost_hands_helpers._sanitize_payload({"gh_cli_path": "bin", "token": "sk-1234567890123456"})
    assert "native_cli_path" in sanitized
    assert sanitized["token"] == "<redacted_key>"

    saved = mcp_ghost_hands_helpers._save_handoff_store(tmp_path, [{"handoff_id": "h1", "status": "pending"}])
    assert saved.is_file()
    loaded = mcp_ghost_hands_helpers._load_handoff_store(tmp_path)
    assert loaded == [{"handoff_id": "h1", "status": "pending"}]
