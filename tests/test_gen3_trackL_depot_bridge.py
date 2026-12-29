"""Tests for the optional smartscript_depot v0.21 bridge and ``fractalpus depot`` CLI."""

from __future__ import annotations

import argparse
import builtins
import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges.ssdepot_v021_bridge import (
    descend_context,
    explain_dag,
    probe_depot_capabilities,
    run_race,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.depot_cmd import cmd_depot, register_parser

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_CAPABILITIES = (
    "pipe_fanout",
    "dag_core",
    "context_descend",
    "still_gate",
    "video_judge",
    "race_speculate",
    "distill",
    "visualize",
    "explain",
    "s0_fastpath",
)


def _is_smartscript_depot_installed() -> bool:
    try:
        return importlib.util.find_spec("smartscript_depot") is not None
    except Exception:
        return False


HAS_SMARTSCRIPT_DEPOT = _is_smartscript_depot_installed()
DEPOT_SUBCOMMANDS = ("status", "explain", "descend", "race")


def _block_smartscript_depot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block importing ``smartscript_depot`` and any submodule during a test."""
    for mod_name in list(sys.modules):
        if mod_name == "smartscript_depot" or mod_name.startswith("smartscript_depot."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    real_import = builtins.__import__
    real_import_module = importlib.import_module
    real_find_spec = importlib.util.find_spec

    def _is_blocked(name: str) -> bool:
        return name == "smartscript_depot" or name.startswith("smartscript_depot.")

    def _guarded_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if _is_blocked(name):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    def _guarded_import_module(name: str, package: str | None = None) -> Any:
        if _is_blocked(name):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import_module(name, package)

    def _guarded_find_spec(name: str, package: str | None = None) -> Any:
        if _is_blocked(name):
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(builtins, "__import__", _guarded_import)
    monkeypatch.setattr(importlib, "import_module", _guarded_import_module)
    monkeypatch.setattr(importlib.util, "find_spec", _guarded_find_spec)


def _build_depot_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)
    return parser


def _assert_fail_open_payload(payload: Any) -> None:
    assert isinstance(payload, dict)
    assert payload.get("installed") is False
    hint = payload.get("missing_hint")
    assert isinstance(hint, str) and hint.strip()


def _assert_numeric(value: Any) -> None:
    assert isinstance(value, (int, float)) and not isinstance(value, bool)


def _capability_available(cap_key: str) -> bool:
    """Dynamically check whether a probed smartscript_depot capability is available."""
    probe = probe_depot_capabilities()
    capabilities = probe.get("capabilities")
    if not isinstance(capabilities, dict):
        return False
    entry = capabilities.get(cap_key)
    return isinstance(entry, dict) and entry.get("available") is True


# ---------------------------------------------------------------------------
# 1. Fail-open contract tests (ALWAYS run, even when smartscript_depot is absent)
# ---------------------------------------------------------------------------


def test_bridge_fail_open_when_depot_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _block_smartscript_depot(monkeypatch)

    _assert_fail_open_payload(probe_depot_capabilities())
    _assert_fail_open_payload(explain_dag())
    _assert_fail_open_payload(descend_context(query="architecture invariants", path=tmp_path))
    _assert_fail_open_payload(run_race())


def test_depot_command_registers_under_discover_commands() -> None:
    commands = discover_commands(reload=False)
    assert "depot" in commands
    spec = commands["depot"]
    assert spec.name == "depot"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


@pytest.mark.parametrize("subcmd", DEPOT_SUBCOMMANDS)
def test_depot_cli_json_fail_open(
    subcmd: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _block_smartscript_depot(monkeypatch)
    parser = _build_depot_parser()

    argv = ["depot", subcmd, "--json"]
    if subcmd == "descend":
        argv.extend(["--query", "architecture invariants", "--path", str(tmp_path)])
    args = parser.parse_args(argv)
    rc = cmd_depot(args)

    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    _assert_fail_open_payload(payload)


@pytest.mark.parametrize("subcmd", DEPOT_SUBCOMMANDS)
def test_depot_cli_human_fail_open(
    subcmd: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _block_smartscript_depot(monkeypatch)
    parser = _build_depot_parser()

    argv = ["depot", subcmd]
    if subcmd == "descend":
        argv.extend(["--path", str(tmp_path)])
    args = parser.parse_args(argv)
    rc = cmd_depot(args)

    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip()
    assert "installed=False" in out
    assert "hint:" in out


def test_depot_cli_defaults_to_status_subcommand(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_smartscript_depot(monkeypatch)
    parser = _build_depot_parser()
    args = parser.parse_args(["depot", "--json"])
    rc = cmd_depot(args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    _assert_fail_open_payload(payload)


# ---------------------------------------------------------------------------
# 2. Real unmocked live tests (skipped ONLY when smartscript_depot is absent)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="smartscript_depot is not installed")
def test_live_probe_depot_capabilities() -> None:
    result = probe_depot_capabilities()
    assert isinstance(result, dict)
    assert result.get("installed") is True
    assert result.get("ok") is True

    version = result.get("version")
    assert isinstance(version, str) and version.strip()

    capabilities = result.get("capabilities")
    assert isinstance(capabilities, dict)
    for cap in REQUIRED_CAPABILITIES:
        assert cap in capabilities, f"missing capability key: {cap}"
        entry = capabilities[cap]
        assert isinstance(entry, dict), f"capability {cap} must be a dict"
        assert isinstance(entry.get("available"), bool), f"capability {cap} available must be bool"
        if entry.get("available") is True:
            assert entry.get("symbols_found"), f"no detected symbols for capability: {cap}"
            assert not entry.get("symbols_missing"), f"missing symbols for {cap}: {entry.get('symbols_missing')}"

    uri_schemes = result.get("uri_schemes")
    assert isinstance(uri_schemes, (list, tuple, set))

    v020_entries = [entry for entry in capabilities.values() if entry.get("tier") == "v0.2.0"]
    v021_entries = [entry for entry in capabilities.values() if entry.get("tier") == "v0.2.1"]
    assert isinstance(result.get("v020_unlocked"), bool)
    assert isinstance(result.get("v021_unlocked"), bool)
    assert result["v020_unlocked"] == all(entry["available"] for entry in v020_entries)
    assert result["v021_unlocked"] == any(entry["available"] for entry in v021_entries)

    if result["v020_unlocked"]:
        assert "depot://context/descend" in uri_schemes


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="smartscript_depot is not installed")
def test_live_explain_dag_default_and_custom_manifest() -> None:
    explain_available = _capability_available("explain")
    visualize_available = _capability_available("visualize")

    default_result = explain_dag()
    assert isinstance(default_result, dict)
    assert default_result.get("installed") is True
    if not explain_available:
        assert default_result.get("ok") is False
    else:
        assert default_result.get("ok") is True
        explanation = default_result.get("explanation")
        assert isinstance(explanation, str) and explanation.strip(), "empty explanation"
        if visualize_available:
            for field in ("ascii_tree", "mermaid"):
                value = default_result.get(field)
                assert isinstance(value, str) and value.strip(), f"empty {field}"

    custom_manifest = {
        "name": "test-manifest",
        "nodes": [
            {"id": "ingest", "kind": "source"},
            {"id": "summarize", "kind": "transform", "depends_on": ["ingest"]},
        ],
    }
    custom_result = explain_dag(spec=custom_manifest)
    assert isinstance(custom_result, dict)
    assert custom_result.get("installed") is True
    if not explain_available:
        assert custom_result.get("ok") is False
    else:
        assert custom_result.get("ok") is True
        explanation = custom_result.get("explanation")
        assert isinstance(explanation, str) and explanation.strip(), "empty explanation for custom manifest"
        if visualize_available:
            for field in ("ascii_tree", "mermaid"):
                value = custom_result.get(field)
                assert isinstance(value, str) and value.strip(), f"empty {field} for custom manifest"


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="smartscript_depot is not installed")
def test_live_descend_context(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text(
        "# Sample\n\nArchitecture invariants keep modules decoupled.\n",
        encoding="utf-8",
    )
    result = descend_context(query="architecture invariants", path=tmp_path)
    assert isinstance(result, dict)
    assert result.get("installed") is True

    if not _capability_available("context_descend"):
        assert result.get("ok") is False
        return

    assert result.get("ok") is True
    assert result.get("uri") == "depot://context/descend"

    receipt = result.get("receipt")
    assert isinstance(receipt, dict)
    _assert_numeric(receipt.get("elapsed_ms"))


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="smartscript_depot is not installed")
def test_live_run_race_default_and_speculate() -> None:
    race_available = _capability_available("race_speculate")
    for spec, expected_combinator in (
        (None, "Race"),
        ({"mode": "speculate"}, "Speculate"),
    ):
        result = run_race(spec=spec)
        assert isinstance(result, dict)
        assert result.get("installed") is True

        if not race_available:
            assert result.get("ok") is False
            continue

        assert result.get("ok") is True
        assert result.get("combinator") == expected_combinator

        winner_id = result.get("winner_id")
        assert isinstance(winner_id, str) and winner_id.strip()

        digest = result.get("sha256_digest")
        assert isinstance(digest, str) and digest.strip()

        arms = result.get("arms")
        assert isinstance(arms, list) and len(arms) >= 1

        _assert_numeric(result.get("latency_ms"))


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="smartscript_depot is not installed")
@pytest.mark.parametrize("subcmd", DEPOT_SUBCOMMANDS)
def test_live_subprocess_cli_json(subcmd: str, tmp_path: Path) -> None:
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(REPO_ROOT)
    )

    cmd = [sys.executable, "-m", "fractalpus", "depot", subcmd, "--json"]
    if subcmd == "descend":
        cmd.extend(["--query", "architecture invariants", "--path", str(tmp_path)])

    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert payload.get("installed") is True
