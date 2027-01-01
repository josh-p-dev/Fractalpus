"""Tests for CL-2 (#9298): fractalpus claude-pool, ClaudeCodeProvider S2, and MCP parity."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fractalpus.claude_pool import (
    ClaudeMissionSpec,
    claude_pool_explain,
    claude_pool_status,
    compile_auto_scars,
    parse_claude_audit_report,
    run_claude_pool,
    validate_disjoint_missions,
)
from fractalpus.commands import claude_pool_cell
from fractalpus.mcp_server import octopus_unified_tools
from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
from fractalpus.smartscripts.s2_providers.claude_code import ClaudeCodeProvider
from fractalpus.smartscripts.s2_providers.registry import get_default_registry


def test_command_spec_and_cli_subcommands(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    spec = claude_pool_cell.COMMAND_SPEC
    assert spec.name == "claude-pool"
    assert spec.group == "orchestration"

    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    spec.register_parser(sub)

    for action in ("status", "explain"):
        args = parser.parse_args(["claude-pool", action, "--json"])
        rc = claude_pool_cell.cmd_claude_pool(args)
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "missions": [
                    {
                        "slot": "lane-a",
                        "mode": "audit",
                        "cwd": str(tmp_path),
                        "prompt": "Audit test lane",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    args = parser.parse_args(["claude-pool", "run", "--manifest", str(manifest), "--dry-run", "--json"])
    rc = claude_pool_cell.cmd_claude_pool(args)
    assert rc == 0
    run_data = json.loads(capsys.readouterr().out)
    assert run_data["ok"] is True
    assert run_data["dry_run"] is True


def test_disjoint_owned_globs_fencing() -> None:
    disjoint = [
        ClaudeMissionSpec(slot="a", mode="challenger", cwd=".", prompt="p1", owned_globs=["src/alpha/**"]),
        ClaudeMissionSpec(slot="b", mode="challenger", cwd=".", prompt="p2", owned_globs=["src/beta/**"]),
    ]
    validate_disjoint_missions(disjoint)

    overlapping = [
        ClaudeMissionSpec(slot="a", mode="challenger", cwd=".", prompt="p1", owned_globs=["src/shared/*.py"]),
        ClaudeMissionSpec(slot="b", mode="challenger", cwd=".", prompt="p2", owned_globs=["src/shared/app.py"]),
    ]
    with pytest.raises(ValueError, match="overlap"):
        validate_disjoint_missions(overlapping)

    missing_globs = [
        ClaudeMissionSpec(slot="a", mode="challenger", cwd=".", prompt="p1"),
    ]
    with pytest.raises(ValueError, match="owned_globs"):
        validate_disjoint_missions(missing_globs)


def test_auto_scar_compilation_and_audit_parse() -> None:
    report = (
        "Verdict: FAIL\n"
        "[P0] Unvalidated path traversal in src/api.py:12\n"
        "[P1] Missing timeout guard in src/worker.py:45\n"
        "[P2] Redundant cast in src/util.py:8\n"
    )
    parsed = parse_claude_audit_report(report, exit_code=0)
    assert parsed["verdict"] == "FAIL"
    assert parsed["p0_count"] == 1
    assert parsed["p1_count"] == 1
    assert parsed["p2_count"] == 1

    scars = compile_auto_scars(report, slot="audit-pr", source_pr="#99")
    assert len(scars) == 3
    severities = [s["severity"] for s in scars]
    assert severities == ["P0", "P1", "P2"]


def test_claude_pool_status_and_explain_and_dry_run(tmp_path: Path) -> None:
    st = claude_pool_status()
    assert st["ok"] is True
    assert "claude_available" in st

    exp = claude_pool_explain()
    assert exp["ok"] is True
    exp_keys = {k.lower() for k in exp}
    assert {"what", "how", "why"} <= exp_keys or "summary" in exp_keys or "command" in exp_keys

    res = run_claude_pool(
        [ClaudeMissionSpec(slot="dry-audit", mode="audit", cwd=".", prompt="check diff")],
        repo_root=tmp_path,
        dry_run=True,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True


def test_zero_invented_caps_in_claude_pool() -> None:
    pool_dir = Path("fractalpus/claude_pool")
    cap_re = re.compile(r"\b(MAX_WORKERS|HARD_CAP_[A-Z_]*|MAX_CONCURRENCY|MAX_TABS)\b")
    for py_file in pool_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert cap_re.search(text) is None, f"Found invented cap in {py_file}"


def test_claude_code_s2_provider_registration_and_invoke(tmp_path: Path) -> None:
    provider_obj = get_default_registry().get("claude_code")
    assert isinstance(provider_obj, ClaudeCodeProvider)

    captured: dict[str, object] = {}

    def fake_runner(**kwargs: object) -> str:
        captured.update(kwargs)
        return json.dumps({"verdict": "PASS", "summary": "looks good"})

    provider = ClaudeCodeProvider(runner_fn=fake_runner, repo_root=tmp_path)
    assert provider.is_available(tmp_path) is True

    req = MultimodalS2Request(prompt="Review this change", repo_root=tmp_path)
    resp = provider.invoke(req)
    assert resp.status == "ok"
    assert resp.provider_id == "claude_code"
    assert resp.payload == {"verdict": "PASS", "summary": "looks good"}
    assert "Review this change" in str(captured.get("prompt", ""))


def test_mcp_astra_sniper_provider_routing(tmp_path: Path) -> None:
    spec = next(s for s in octopus_unified_tools.OCTOPUS_UNIFIED_TOOL_SPECS if s.name == "astra_sniper")
    assert "provider" in spec.input_schema["properties"]
    assert spec.input_schema["properties"]["provider"]["enum"] == ["auto", "claude-code", "codex"]

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "models": {"peer_sniper_enabled": True},
                "peer_reviewers": {"codex": {"enabled": True}},
            }
        ),
        encoding="utf-8",
    )
    out_codex = octopus_unified_tools._handle_astra_sniper(
        {"action": "status", "provider": "codex"}, tmp_path
    )
    assert out_codex["ok"] is True

    out_claude = octopus_unified_tools._handle_astra_sniper(
        {"action": "status", "provider": "claude-code"}, tmp_path
    )
    assert out_claude["ok"] is True

    out_auto = octopus_unified_tools._handle_astra_sniper(
        {"action": "status", "provider": "auto"}, tmp_path
    )
    assert out_auto["ok"] is True
