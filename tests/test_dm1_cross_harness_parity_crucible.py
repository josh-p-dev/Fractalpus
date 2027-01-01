"""Behavioral acceptance tests for the 5-harness parity crucible (DM-1 #8585)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.cross_harness_parity_crucible import (
    SUPPORTED_TARGETS,
    run_cross_harness_parity_crucible,
)
from fractalpus.native_cutover.harness_hook_compiler import (
    _CANONICAL_EVENT_MAP,
    TARGET_RELATIVE_PATHS,
    default_canonical_spec,
    sync_harnesses,
)

EXPECTED_TARGETS = (
    "antigravity",
    "claude-code",
    "codex",
    "cursor",
    "gemini-cli",
)


def _emit_all_targets(workspace_dir: Path) -> None:
    spec = default_canonical_spec()
    for target in SUPPORTED_TARGETS:
        sync_harnesses(spec, workspace_dir / target, targets=(target,))


def _load_target_config(workspace_dir: Path, target: str) -> tuple[Path, dict[str, Any]]:
    cfg_path = workspace_dir / target / TARGET_RELATIVE_PATHS[target]
    return cfg_path, json.loads(cfg_path.read_text(encoding="utf-8"))


def test_run_crucible_all_five_targets_pass() -> None:
    report = run_cross_harness_parity_crucible()

    assert report.all_passed is True
    assert report.divergent_harnesses == ()
    assert all(target in report.targets for target in EXPECTED_TARGETS)
    assert len(report.targets) == len(EXPECTED_TARGETS)
    assert report.mcp_tool_count > 0
    assert report.mcp_tools_digest

    for target in EXPECTED_TARGETS:
        result = report.targets[target]
        assert result.passed is True
        assert result.pre_tool_use_ok is True
        assert result.session_start_ok is True
        assert result.mcp_tools_ok is True
        assert result.mcp_tool_count == report.mcp_tool_count
        assert result.issues == ()


@pytest.mark.parametrize("target", EXPECTED_TARGETS)
def test_mutating_pre_tool_use_matcher_detects_single_divergence(
    tmp_path: Path,
    target: str,
) -> None:
    _emit_all_targets(tmp_path)
    cfg_path, payload = _load_target_config(tmp_path, target)

    native_event = _CANONICAL_EVENT_MAP[target]["pre_tool_use"]
    entries = payload["hooks"][native_event]
    assert entries
    entries[0]["matcher"] = "DivergentMatcherOnly"
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    report = run_cross_harness_parity_crucible(workspace_dir=tmp_path)

    assert report.all_passed is False
    assert report.divergent_harnesses == (target,)
    assert report.targets[target].pre_tool_use_ok is False
    assert report.targets[target].session_start_ok is True
    assert report.targets[target].mcp_tools_ok is True


@pytest.mark.parametrize("target", EXPECTED_TARGETS)
def test_mutating_session_start_command_detects_single_divergence(
    tmp_path: Path,
    target: str,
) -> None:
    _emit_all_targets(tmp_path)
    cfg_path, payload = _load_target_config(tmp_path, target)

    native_event = _CANONICAL_EVENT_MAP[target]["session_start"]
    entries = payload["hooks"][native_event]
    assert entries
    first = entries[0]
    if isinstance(first.get("hooks"), list) and first["hooks"]:
        first["hooks"][0]["command"] = "echo divergent-session-start"
    else:
        first["command"] = "echo divergent-session-start"
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    report = run_cross_harness_parity_crucible(workspace_dir=tmp_path)

    assert report.all_passed is False
    assert report.divergent_harnesses == (target,)
    assert report.targets[target].session_start_ok is False
    assert report.targets[target].pre_tool_use_ok is True
    assert report.targets[target].mcp_tools_ok is True


def test_to_dict_is_json_serializable() -> None:
    report = run_cross_harness_parity_crucible()
    serialized = report.to_dict()
    roundtripped = json.loads(json.dumps(serialized))

    assert roundtripped["all_passed"] is True
    assert roundtripped["divergent_harnesses"] == []
    assert roundtripped["mcp_tool_count"] == report.mcp_tool_count
    assert roundtripped["mcp_tools_digest"] == report.mcp_tools_digest
    assert all(target in roundtripped["targets"] for target in EXPECTED_TARGETS)
    assert len(roundtripped["targets"]) == len(EXPECTED_TARGETS)


def test_cli_parity_crucible_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.native_cutover.__main__ import main as cli_main

    exit_code = cli_main(["parity-crucible", "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["all_passed"] is True
    assert payload["divergent_harnesses"] == []
    assert payload["mcp_tool_count"] > 0
    assert all(target in payload["targets"] for target in EXPECTED_TARGETS)
