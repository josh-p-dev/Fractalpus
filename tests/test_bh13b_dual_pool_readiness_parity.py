"""Tests for BH-13B (#9545): Unified Dual-Pool readiness & plain-English explain parity."""

from __future__ import annotations

import argparse
import json
import re
import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import claude_pool_cell
from fractalpus.commands.cli_cells import astra_pool_cell

_STATUS_KEYS = frozenset(
    {
        "ok",
        "pool",
        "ready",
        "cli_binary",
        "cli_path",
        "cli_available",
        "auth_ready",
        "headroom",
        "remediation_hint",
    }
)
_HEADROOM_KEYS = frozenset({"cpu_count", "ram_available_mb", "ram_total_mb"})
_EXPLAIN_KEYS = frozenset(
    {
        "ok",
        "pool",
        "what",
        "how",
        "why",
        "cli_binary",
        "cli_available",
        "cli_path",
        "auth_ready",
        "remediation_hint",
        "usage",
    }
)
_INVENTED_CAP_RE = re.compile(
    r"\b(MAX_POOL_WORKERS|MAX_WORKERS|HARD_CAP_[A-Z_]*|MAX_TABS|clamp_\w*_concurrency)\b"
)


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Network call attempted during offline pool status/explain check")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(urllib.request, "urlopen", _blocked)


def _run_claude(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, str]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    claude_pool_cell.register_parser(sub)
    args = parser.parse_args(["claude-pool", *argv])
    rc = claude_pool_cell.cmd_claude_pool(args)
    return rc, capsys.readouterr().out


def _run_astra(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, str]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    astra_pool_cell.register_parser(sub)
    args = parser.parse_args(["astra-pool", *argv])
    rc = astra_pool_cell.cmd_astra_pool_v2(args)
    return rc, capsys.readouterr().out


def _clear_auth_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "empty_home"
    fake_home.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    for var in (
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_HOME",
    ):
        monkeypatch.delenv(var, raising=False)


def test_unified_status_and_readiness_json_schema_parity_offline(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_network(monkeypatch)
    _clear_auth_env(monkeypatch, tmp_path)

    for action in ("status", "readiness"):
        rc_claude, out_claude = _run_claude(capsys, [action, "--json"])
        rc_astra, out_astra = _run_astra(
            capsys, [action, "--repo", str(tmp_path), "--json"]
        )
        assert rc_claude == 0
        assert rc_astra == 0

        data_claude = json.loads(out_claude)
        data_astra = json.loads(out_astra)

        assert _STATUS_KEYS <= set(data_claude.keys())
        assert _STATUS_KEYS <= set(data_astra.keys())
        assert _HEADROOM_KEYS <= set(data_claude["headroom"].keys())
        assert _HEADROOM_KEYS <= set(data_astra["headroom"].keys())

        assert data_claude["pool"] == "claude-pool"
        assert data_claude["cli_binary"] == "claude"
        assert data_astra["pool"] == "astra-pool"
        assert data_astra["cli_binary"] == "codex"

        # Preserve backward-compat fields on both pools
        assert "claude_available" in data_claude
        assert "codex_available" in data_astra
        assert "pool_version" in data_astra
        assert "audited_prs_count" in data_astra

        assert isinstance(data_claude["ready"], bool)
        assert isinstance(data_astra["ready"], bool)
        assert isinstance(data_claude["headroom"]["cpu_count"], int)
        assert data_claude["headroom"]["cpu_count"] >= 1
        assert isinstance(data_astra["headroom"]["cpu_count"], int)
        assert data_astra["headroom"]["cpu_count"] >= 1

        assert _INVENTED_CAP_RE.search(out_claude) is None
        assert _INVENTED_CAP_RE.search(out_astra) is None


def test_unified_status_human_output_and_remediation_states(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_network(monkeypatch)
    _clear_auth_env(monkeypatch, tmp_path)

    # 1. Missing CLI binary -> install + login hint
    monkeypatch.setattr(claude_pool_cell.shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(astra_pool_cell.shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        claude_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (
            False,
            None,
            False,
            claude_pool_cell._claude_remediation_hint(cli_available=False, auth_ready=False),
        ),
    )
    monkeypatch.setattr(
        astra_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (
            False,
            None,
            False,
            astra_pool_cell._codex_remediation_hint(cli_available=False, auth_ready=False),
        ),
    )

    rc_c, out_c = _run_claude(capsys, ["status"])
    rc_a, out_a = _run_astra(capsys, ["status", "--repo", str(tmp_path)])
    assert rc_c == 0 and rc_a == 0
    for text, pool_name, cli_name, expected_hint in (
        (
            out_c,
            "claude-pool",
            "claude",
            "npm install -g @anthropic-ai/claude-code && claude login",
        ),
        (
            out_a,
            "astra-pool",
            "codex",
            "npm install -g @openai/codex && codex login",
        ),
    ):
        assert not text.lstrip().startswith("{")
        assert f"POOL: {pool_name} | STATUS: not ready" in text
        assert f"CLI: {cli_name} | not detected" in text
        assert "AUTH: missing" in text
        assert "HEADROOM:" in text
        assert f"REMEDIATION: {expected_hint}" in text
        assert _INVENTED_CAP_RE.search(text) is None

    # 2. CLI present but auth missing -> login-only hint
    monkeypatch.setattr(
        claude_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (
            True,
            "/usr/local/bin/claude",
            False,
            claude_pool_cell._claude_remediation_hint(cli_available=True, auth_ready=False),
        ),
    )
    monkeypatch.setattr(
        astra_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (
            True,
            "/usr/local/bin/codex",
            False,
            astra_pool_cell._codex_remediation_hint(cli_available=True, auth_ready=False),
        ),
    )
    _, out_c_auth = _run_claude(capsys, ["status", "--json"])
    _, out_a_auth = _run_astra(capsys, ["status", "--repo", str(tmp_path), "--json"])
    assert json.loads(out_c_auth)["remediation_hint"] == "claude login"
    assert json.loads(out_a_auth)["remediation_hint"] == "codex login"

    # 3. Both CLI present and auth ready -> ready=True, remediation_hint=""
    monkeypatch.setattr(
        claude_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (True, "/usr/local/bin/claude", True, ""),
    )
    monkeypatch.setattr(
        astra_pool_cell,
        "_resolve_cli_state",
        lambda _raw=None: (True, "/usr/local/bin/codex", True, ""),
    )
    _, out_c_ok = _run_claude(capsys, ["status", "--json"])
    _, out_a_ok = _run_astra(capsys, ["status", "--repo", str(tmp_path), "--json"])
    c_ok = json.loads(out_c_ok)
    a_ok = json.loads(out_a_ok)
    assert c_ok["ready"] is True and c_ok["remediation_hint"] == ""
    assert a_ok["ready"] is True and a_ok["remediation_hint"] == ""


def test_unified_explain_human_and_json_parity(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_network(monkeypatch)
    _clear_auth_env(monkeypatch, tmp_path)

    rc_c_txt, out_c_txt = _run_claude(capsys, ["explain"])
    rc_a_txt, out_a_txt = _run_astra(capsys, ["explain", "--repo", str(tmp_path)])
    assert rc_c_txt == 0 and rc_a_txt == 0
    for text in (out_c_txt, out_a_txt):
        assert not text.lstrip().startswith("{")
        assert "WHAT:" in text
        assert "HOW:" in text
        assert "WHY:" in text
        assert "CLI:" in text
        assert "AUTH:" in text
        assert "USAGE:" in text
        assert _INVENTED_CAP_RE.search(text) is None

    rc_c_json, out_c_json = _run_claude(capsys, ["explain", "--json"])
    rc_a_json, out_a_json = _run_astra(
        capsys, ["explain", "--repo", str(tmp_path), "--json"]
    )
    assert rc_c_json == 0 and rc_a_json == 0

    data_c = json.loads(out_c_json)
    data_a = json.loads(out_a_json)
    assert _EXPLAIN_KEYS <= set(data_c.keys())
    assert _EXPLAIN_KEYS <= set(data_a.keys())
    assert data_c["pool"] == "claude-pool"
    assert data_c["cli_binary"] == "claude"
    assert data_a["pool"] == "astra-pool"
    assert data_a["cli_binary"] == "codex"
    assert _INVENTED_CAP_RE.search(out_c_json) is None
    assert _INVENTED_CAP_RE.search(out_a_json) is None


def test_astra_passthrough_dispatch_routes_explain_status_readiness(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_network(monkeypatch)
    _clear_auth_env(monkeypatch, tmp_path)

    for action in ("explain", "status", "readiness"):
        assert action in astra_pool_cell._V2_ACTIONS
        assert action in astra_pool_cell._ALL_V2_ACTIONS
        rc = astra_pool_cell.passthrough_dispatch(
            ["astra-pool", action, "--repo", str(tmp_path), "--json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["pool"] == "astra-pool"


def test_source_files_have_no_invented_caps_or_datetime_utc() -> None:
    for rel in (
        "fractalpus/commands/claude_pool_cell.py",
        "fractalpus/commands/cli_cells/astra_pool_cell.py",
    ):
        text = Path(rel).read_text(encoding="utf-8")
        assert _INVENTED_CAP_RE.search(text) is None, f"Found invented cap in {rel}"
        assert "from datetime import UTC" not in text, f"Non-3.10 UTC import in {rel}"
