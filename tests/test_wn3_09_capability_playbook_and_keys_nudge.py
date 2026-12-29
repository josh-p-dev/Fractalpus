"""Behavioral tests for WN3-09: Capability Playbook, Keys Nudge Cell, and Playbook CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.playbook_cmd import register_parser
from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib
from fractalpus.onboarding_cells import (
    PLAYBOOK_REL_PATH,
    capability_playbook_status,
    collect_live_capability_metadata,
    render_capability_playbook,
    sync_capability_playbook,
)
from hooks.session_start_cells import keys_nudge_cell

REPO_ROOT = Path(__file__).resolve().parents[1]

_HOST_PATH_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s`\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9_])/Users/[^\s`\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9_])/home/[^\s`\"'<>|]+"),
)


def _run_playbook_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    """Dispatch the real ``fractalpus playbook`` parser and handler, returning (rc, json_payload)."""
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)
    args = parser.parse_args(["playbook", *argv])
    rc = args.func(args)
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON output on stdout for {argv}"
    return rc, json.loads(captured.out)


def _read_ledger_entries(ops_dir: Path) -> list[dict]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. Playbook generator (fractalpus.onboarding_cells)
# ---------------------------------------------------------------------------


def test_render_capability_playbook_is_deterministic_byte_for_byte(tmp_path: Path) -> None:
    first = render_capability_playbook(tmp_path)
    second = render_capability_playbook(tmp_path)
    assert first == second
    sha_first = hashlib.sha256(first.encode("utf-8")).hexdigest()
    sha_second = hashlib.sha256(second.encode("utf-8")).hexdigest()
    assert sha_first == sha_second
    assert len(first) > 1000


def test_render_capability_playbook_encoding_newlines_and_hygiene(tmp_path: Path) -> None:
    content = render_capability_playbook(tmp_path)
    raw = content.encode("utf-8")

    assert not raw.startswith(b"\xef\xbb\xbf"), "Playbook must not have UTF-8 BOM"
    assert "\r\n" not in content and "\r" not in content, "Playbook must use LF newlines only"
    assert content.endswith("\n")

    for pattern in _HOST_PATH_PATTERNS:
        assert pattern.search(content) is None, f"Host-local path leaked: {pattern.pattern}"


def test_render_capability_playbook_contains_all_required_recipes(tmp_path: Path) -> None:
    content = render_capability_playbook(tmp_path)

    required_snippets = [
        # 4-System Yin-Yang Stack
        "Blood S0",
        "<5ms",
        "jev-1.16.0",
        "fractalpus jev-craft",
        "deepseek/deepseek-v4.1-flash-1214",
        "fractalpus intel",
        "fractalpus compose",
        "HyperSquadRunner",
        "fractalpus keys set --both --prompt --whitelist-recommended --verify-live",
        "fractalpus bus launch-one",
        "fractalpus bus launch-sniper",
        # Ghost Hands
        "fractalpus hands multitab",
        "fractalpus hands web-rag",
        "fractalpus hands",
        "Tier A",
        "Tier B",
        ".ops/captures/",
        "*.cul-capture.png",
        "*.cul-capture.mp4",
        # Quality & Media
        "fractalpus verify-falsify",
        "fractalpus bon-mav race",
        "fractalpus humanizer",
        "fractalpus podcast",
        "fractalpus gh-portal",
        # Living 23-Tool MCP
        "fractalpus autopilot mcp",
    ]
    for snippet in required_snippets:
        assert snippet in content, f"Missing required recipe snippet: {snippet!r}"


def test_collect_live_metadata_discovers_playbook_and_live_commands(tmp_path: Path) -> None:
    meta = collect_live_capability_metadata(tmp_path)
    command_names = {entry["name"] for entry in meta["commands"]}

    assert meta["command_count"] == len(meta["commands"])
    assert meta["command_count"] > 0
    assert "playbook" in command_names
    assert "status" in command_names

    rendered = render_capability_playbook(tmp_path, metadata=meta)
    assert "`playbook`" in rendered
    assert "`fractalpus lab playbook`" in rendered


def test_sync_capability_playbook_create_idempotent_drift_force_and_dry_run(
    tmp_path: Path,
) -> None:
    target = tmp_path / PLAYBOOK_REL_PATH
    assert not target.exists()

    # Dry-run on missing file must not write to disk
    dry = sync_capability_playbook(tmp_path, dry_run=True)
    assert dry["changed"] is True
    assert dry["written"] is False
    assert dry["in_sync"] is False
    assert dry["dry_run"] is True
    assert not target.exists()

    # Initial sync creates file
    created = sync_capability_playbook(tmp_path)
    assert created["changed"] is True
    assert created["written"] is True
    assert created["in_sync"] is True
    assert target.is_file()
    initial_bytes = target.read_bytes()
    assert not initial_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in initial_bytes

    # Second sync is idempotent
    idem = sync_capability_playbook(tmp_path)
    assert idem["changed"] is False
    assert idem["written"] is False
    assert idem["in_sync"] is True

    # Force rewrites even when in sync
    forced = sync_capability_playbook(tmp_path, force=True)
    assert forced["changed"] is True
    assert forced["written"] is True
    assert forced["in_sync"] is True

    # Manual drift is detected and repaired
    target.write_text("# drifted content\n", encoding="utf-8", newline="\n")
    repaired = sync_capability_playbook(tmp_path)
    assert repaired["changed"] is True
    assert repaired["written"] is True
    assert repaired["in_sync"] is True
    assert target.read_bytes() == initial_bytes


def test_capability_playbook_status_missing_synced_and_drifted(tmp_path: Path) -> None:
    missing = capability_playbook_status(tmp_path)
    assert missing["exists"] is False
    assert missing["in_sync"] is False
    assert missing["stale"] is True
    assert missing["existing_sha256"] is None

    sync_capability_playbook(tmp_path)
    synced = capability_playbook_status(tmp_path)
    assert synced["exists"] is True
    assert synced["in_sync"] is True
    assert synced["stale"] is False
    assert synced["existing_sha256"] == synced["expected_sha256"]

    target = tmp_path / PLAYBOOK_REL_PATH
    target.write_text(target.read_text(encoding="utf-8") + "\n<!-- drift -->\n", encoding="utf-8")
    drifted = capability_playbook_status(tmp_path)
    assert drifted["exists"] is True
    assert drifted["in_sync"] is False
    assert drifted["stale"] is True
    assert drifted["existing_sha256"] != drifted["expected_sha256"]


# ---------------------------------------------------------------------------
# 2. Keys nudge cell (hooks/session_start_cells/keys_nudge_cell.py)
# ---------------------------------------------------------------------------


def test_keys_nudge_missing_both_returns_two_line_nudge_and_persists_offered(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / ".fractalpus" / "config.json"
    secrets_path = tmp_path / ".fractalpus" / "secrets.json"

    nudge = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    lines = nudge.splitlines()
    assert len(lines) == 2
    assert "[HIGHLY RECOMMENDED]" in lines[0]
    assert "OPENROUTER_API_KEY" in lines[0]
    assert "JEV_API_KEY" in lines[0]
    assert "fractalpus keys set --both --prompt --whitelist-recommended --verify-live" in lines[0]
    assert "fractalpus playbook dismiss-keys-nudge" in lines[1]

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved[keys_nudge_cell.NUDGE_STATE_KEY] == keys_nudge_cell.NUDGE_STATE_OFFERED


def test_keys_nudge_second_run_returns_empty_never_nags(tmp_path: Path) -> None:
    config_path = tmp_path / ".fractalpus" / "config.json"
    secrets_path = tmp_path / ".fractalpus" / "secrets.json"

    first = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    second = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert first != ""
    assert second == ""


def test_keys_nudge_declined_state_returns_empty(tmp_path: Path) -> None:
    config_path = tmp_path / ".fractalpus" / "config.json"
    secrets_path = tmp_path / ".fractalpus" / "secrets.json"

    res = keys_nudge_cell.set_keys_nudge_state(
        keys_nudge_cell.NUDGE_STATE_DECLINED,
        config_path=config_path,
    )
    assert res["ok"] is True

    nudge = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert nudge == ""


def test_keys_nudge_preserves_unrelated_config_keys_atomically(tmp_path: Path) -> None:
    config_path = tmp_path / ".fractalpus" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"theme": "midnight", "nested": {"keep": 42}}, indent=2) + "\n",
        encoding="utf-8",
    )

    nudge = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=tmp_path / "missing_secrets.json",
        env={},
        allow_windows_registry=False,
    )
    assert nudge != ""

    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["theme"] == "midnight"
    assert updated["nested"] == {"keep": 42}
    assert updated[keys_nudge_cell.NUDGE_STATE_KEY] == "offered"


def test_keys_nudge_detects_keys_via_env_vars_and_never_leaks(tmp_path: Path) -> None:
    or_secret = "openrouter-env-secret-value-987654"
    jev_secret = "jev-env-secret-value-123456"
    config_path = tmp_path / "config.json"
    secrets_path = tmp_path / "secrets.json"

    # Only one key present -> nudges for the missing one without leaking the present one
    nudge_partial = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={"OPENROUTER_API_KEY": or_secret},
        allow_windows_registry=False,
        persist_offered=False,
    )
    assert "JEV_API_KEY" in nudge_partial
    assert "OPENROUTER_API_KEY" not in nudge_partial
    assert or_secret not in nudge_partial

    # Both keys present -> empty nudge
    nudge_both = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=secrets_path,
        env={"OPENROUTER_API_KEY": or_secret, "JEV_API_KEY": jev_secret},
        allow_windows_registry=False,
    )
    assert nudge_both == ""
    assert not config_path.exists()


def test_keys_nudge_detects_keys_via_file_env_vars(tmp_path: Path) -> None:
    or_file = tmp_path / "or.key"
    jev_file = tmp_path / "jev.key"
    or_secret = "file-env-openrouter-secret-abc"
    jev_secret = "file-env-jev-secret-xyz"
    or_file.write_text(or_secret + "\n", encoding="utf-8")
    jev_file.write_text(jev_secret + "\n", encoding="utf-8")

    nudge_one = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=tmp_path / "cfg1.json",
        secrets_path=tmp_path / "sec.json",
        env={"JEV_API_KEY_FILE": str(jev_file)},
        allow_windows_registry=False,
        persist_offered=False,
    )
    assert "OPENROUTER_API_KEY" in nudge_one
    assert "JEV_API_KEY" not in nudge_one
    assert jev_secret not in nudge_one

    nudge_both = keys_nudge_cell.build_keys_setup_nudge(
        repo_root=tmp_path,
        config_path=tmp_path / "cfg2.json",
        secrets_path=tmp_path / "sec.json",
        env={
            "OPENROUTER_API_KEY_FILE": str(or_file),
            "JEV_API_KEY_FILE": str(jev_file),
        },
        allow_windows_registry=False,
    )
    assert nudge_both == ""


def test_keys_nudge_detects_keys_via_repo_local_json(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    local_json = ops_dir / "fractalpus.local.json"
    local_json.write_text(
        json.dumps(
            {
                "openrouter_api_key": "local-json-openrouter-token",
                "jev_api_key": "local-json-jev-token",
            }
        ),
        encoding="utf-8",
    )

    configured = keys_nudge_cell.detect_configured_keys(
        repo_root=tmp_path,
        secrets_path=tmp_path / "missing_secrets.json",
        env={},
        allow_windows_registry=False,
    )
    assert configured == {"openrouter": True, "jev": True}
    assert (
        keys_nudge_cell.build_keys_setup_nudge(
            repo_root=tmp_path,
            config_path=tmp_path / "cfg.json",
            secrets_path=tmp_path / "missing_secrets.json",
            env={},
            allow_windows_registry=False,
        )
        == ""
    )


def test_keys_nudge_detects_keys_via_repo_local_key_files(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / ".openrouter.key").write_text("repo-keyfile-openrouter\n", encoding="utf-8")
    (ops_dir / ".jev.key").write_text("repo-keyfile-jev\n", encoding="utf-8")

    configured = keys_nudge_cell.detect_configured_keys(
        repo_root=tmp_path,
        secrets_path=tmp_path / "missing_secrets.json",
        env={},
        allow_windows_registry=False,
    )
    assert configured == {"openrouter": True, "jev": True}


def test_keys_nudge_detects_keys_via_global_secrets_json(tmp_path: Path) -> None:
    secrets_path = tmp_path / ".fractalpus" / "secrets.json"
    secrets_path.parent.mkdir(parents=True, exist_ok=True)
    secrets_path.write_text(
        json.dumps(
            {
                "openrouter_api_key": "global-secrets-openrouter",
                "jev_api_key": "global-secrets-jev",
            }
        ),
        encoding="utf-8",
    )

    configured = keys_nudge_cell.detect_configured_keys(
        repo_root=tmp_path,
        secrets_path=secrets_path,
        env={},
        allow_windows_registry=False,
    )
    assert configured == {"openrouter": True, "jev": True}


def test_keys_nudge_corrupt_config_json_fails_open_without_crashing(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{corrupt json not valid!!!", encoding="utf-8")

    assert keys_nudge_cell.get_keys_nudge_state(config_path=config_path) is None

    result = keys_nudge_cell.evaluate_keys_nudge(
        repo_root=tmp_path,
        config_path=config_path,
        secrets_path=tmp_path / "missing_secrets.json",
        env={},
        allow_windows_registry=False,
    )
    assert result["should_nudge"] is True
    assert result["persisted"] is False
    assert "[HIGHLY RECOMMENDED]" in result["nudge"]
    # Corrupt file is left untouched rather than overwritten
    assert config_path.read_text(encoding="utf-8") == "{corrupt json not valid!!!"


def test_keys_nudge_isolated_python_i_s_b_subprocess(tmp_path: Path) -> None:
    cell_path = REPO_ROOT / "hooks" / "session_start_cells" / "keys_nudge_cell.py"
    config_path = tmp_path / "iso_config.json"
    secrets_path = tmp_path / "iso_secrets.json"

    script = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('keys_nudge_cell', {str(cell_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "nudge = mod.build_keys_setup_nudge(\n"
        f"    repo_root={str(tmp_path)!r},\n"
        f"    config_path={str(config_path)!r},\n"
        f"    secrets_path={str(secrets_path)!r},\n"
        "    env={},\n"
        "    allow_windows_registry=False,\n"
        ")\n"
        "print(json.dumps({'nudge': nudge}))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "OPENROUTER_API_KEY", "JEV_API_KEY", "OPENROUTER_API_KEY_FILE", "JEV_API_KEY_FILE"}
    }
    env["PYTHONPATH"] = ""
    env["PYTHONNOUSERSITE"] = "1"

    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated subprocess failed: {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert "[HIGHLY RECOMMENDED]" in payload["nudge"]
    assert len(payload["nudge"].splitlines()) == 2
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["keys_onboarding_nudge_state"] == "offered"


def test_audit_hooks_pure_stdlib_has_zero_violations() -> None:
    violations = audit_hooks_pure_stdlib(REPO_ROOT / "hooks")
    assert violations == [], f"Hook stdlib violations found: {violations}"


# ---------------------------------------------------------------------------
# 3. Playbook CLI command (fractalpus/commands/playbook_cmd.py)
# ---------------------------------------------------------------------------


def test_playbook_command_is_auto_discovered() -> None:
    spec = get_command_spec("playbook")
    assert spec is not None
    assert spec.name == "playbook"
    assert spec.group == "onboarding"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_playbook_cli_sync_and_dry_run_emit_valid_decision_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    # Dry-run must NOT write playbook or ledger
    rc_dry, dry_payload = _run_playbook_cli(
        ["sync", "--repo-root", str(tmp_path), "--dry-run", "--json"],
        capsys,
    )
    assert rc_dry == 0
    assert dry_payload["command"] == "sync"
    assert dry_payload["dry_run"] is True
    assert dry_payload["written"] is False
    assert dry_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert dry_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert dry_payload["decision_effect"]["provenance"] == "dry_run"
    assert _read_ledger_entries(tmp_path / ".ops") == []

    # Real sync writes playbook and appends ledger entry
    rc_sync, sync_payload = _run_playbook_cli(
        ["sync", "--repo-root", str(tmp_path), "--json"],
        capsys,
    )
    assert rc_sync == 0
    assert sync_payload["written"] is True
    assert sync_payload["in_sync"] is True
    assert sync_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert sync_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert sync_payload["decision_effect"]["provenance"] == "live_execution"

    entries = _read_ledger_entries(tmp_path / ".ops")
    playbook_entries = [
        e for e in entries if e.get("capability_id") == "fractalpus.commands.playbook"
    ]
    assert len(playbook_entries) >= 1
    assert any(
        e.get("detail", {}).get("action") == "sync"
        and e.get("detail", {}).get("decision_contract", {}).get("schema_version")
        == "DecisionContractV1"
        and e.get("detail", {}).get("decision_effect", {}).get("schema_version")
        == "DecisionEffectV1"
        for e in playbook_entries
    )


def test_playbook_cli_status_dismiss_and_reset_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    config_path = tmp_path / "global_config.json"
    secrets_path = tmp_path / "global_secrets.json"

    # 1. status before sync
    rc_status, status_payload = _run_playbook_cli(
        [
            "status",
            "--repo-root",
            str(tmp_path),
            "--config-path",
            str(config_path),
            "--secrets-path",
            str(secrets_path),
            "--json",
        ],
        capsys,
    )
    assert rc_status == 0
    assert status_payload["command"] == "status"
    assert status_payload["playbook"]["exists"] is False
    assert status_payload["keys"]["nudge_state"] is None
    assert status_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert status_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # 2. dismiss-keys-nudge
    rc_dismiss, dismiss_payload = _run_playbook_cli(
        [
            "dismiss-keys-nudge",
            "--repo-root",
            str(tmp_path),
            "--config-path",
            str(config_path),
            "--json",
        ],
        capsys,
    )
    assert rc_dismiss == 0
    assert dismiss_payload["command"] == "dismiss-keys-nudge"
    assert dismiss_payload["before_state"] is None
    assert dismiss_payload["after_state"] == "declined"
    assert dismiss_payload["changed"] is True
    assert dismiss_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert dismiss_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # 3. reset-keys-nudge
    rc_reset, reset_payload = _run_playbook_cli(
        [
            "reset-keys-nudge",
            "--repo-root",
            str(tmp_path),
            "--config-path",
            str(config_path),
            "--json",
        ],
        capsys,
    )
    assert rc_reset == 0
    assert reset_payload["command"] == "reset-keys-nudge"
    assert reset_payload["before_state"] == "declined"
    assert reset_payload["after_state"] is None
    assert reset_payload["changed"] is True
    assert reset_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert reset_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # Verify all 3 live CLI invocations recorded valid contracts/effects in the ledger
    entries = _read_ledger_entries(tmp_path / ".ops")
    playbook_entries = [
        e for e in entries if e.get("capability_id") == "fractalpus.commands.playbook"
    ]
    recorded_actions = {
        e.get("detail", {}).get("action")
        for e in playbook_entries
        if e.get("detail", {}).get("decision_contract", {}).get("schema_version")
        == "DecisionContractV1"
        and e.get("detail", {}).get("decision_effect", {}).get("schema_version")
        == "DecisionEffectV1"
    }
    assert recorded_actions == {"status", "dismiss-keys-nudge", "reset-keys-nudge"}
