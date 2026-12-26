"""Real clean downstream consumer repo E2E tests for Day-0 Solo/Swarm Awakening.

Tests ``fractalpus.octopus_bootstrap.day0`` (both Python API and CLI) against
four real isolated temporary git repositories (Python, Rust, TypeScript, Godot).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.octopus_bootstrap import Day0AwakeningResult, awaken_repo_day0

BUDGET_SECONDS = 3.0


def _git_init(repo: Path) -> None:
    """Initialize a real git repository in ``repo``."""
    repo.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git init failed: {proc.stderr}"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_python_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "consumer-python"
    _git_init(repo)
    _write(
        repo / "pyproject.toml",
        '[project]\nname = "consumer-python"\nversion = "0.1.0"\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
    )
    _write(repo / "src" / "app.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(
        repo / "tests" / "test_app.py",
        "from src.app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    )
    return repo


def _make_rust_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "consumer-rust"
    _git_init(repo)
    _write(
        repo / "Cargo.toml",
        '[package]\nname = "consumer-rust"\nversion = "0.1.0"\nedition = "2021"\n',
    )
    _write(repo / "src" / "main.rs", 'fn main() {\n    println!("hello");\n}\n')
    return repo


def _make_typescript_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "consumer-ts"
    _git_init(repo)
    _write(
        repo / "package.json",
        json.dumps(
            {
                "name": "consumer-ts",
                "version": "0.1.0",
                "scripts": {"test": "node --test", "typecheck": "tsc --noEmit"},
                "devDependencies": {"typescript": "^5.0.0"},
            },
            indent=2,
        ),
    )
    _write(
        repo / "tsconfig.json",
        json.dumps(
            {"compilerOptions": {"target": "ES2022", "strict": True, "noEmit": True}},
            indent=2,
        ),
    )
    _write(repo / "src" / "index.ts", "export const greet = (name: string): string => `hi ${name}`;\n")
    return repo


def _make_godot_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "consumer-godot"
    _git_init(repo)
    _write(
        repo / "project.godot",
        '; Engine configuration file.\nconfig_version=5\n\n[application]\nconfig/name="ConsumerGodot"\n',
    )
    _write(
        repo / "scripts" / "player.gd",
        "extends CharacterBody2D\n\nvar speed: float = 200.0\n",
    )
    return repo


def _make_synthetic_plugin_root(tmp_path: Path) -> Path:
    plugin_root = tmp_path / "synthetic-plugin"
    plugin_root.mkdir(parents=True, exist_ok=True)
    _write(
        plugin_root / "plugin.json",
        json.dumps(
            {
                "name": "fractalpus",
                "version": "0.1.0",
                "mcpServers": {
                    "fractalpus": {"command": "fractalpus", "args": ["mcp", "serve"]}
                },
            },
            indent=2,
        ),
    )
    _write(
        plugin_root / "hooks.json",
        json.dumps(
            {
                "hooks": {
                    "SessionEnd": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python hooks/session_end_octopus_hook.py",
                                }
                            ]
                        }
                    ]
                }
            },
            indent=2,
        ),
    )
    _write(
        plugin_root / "hooks" / "session_end_octopus_hook.py",
        "def main() -> int:\n    return 0\n",
    )
    return plugin_root


def _read_ledger_events(repo: Path) -> list[dict[str, Any]]:
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"Missing capability ledger: {ledger_path}"
    events: list[dict[str, Any]] = []
    for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        events.append(json.loads(line))
    return events


def _seeded_names(repo: Path) -> set[str]:
    ss_dir = repo / ".ops" / "smartscripts"
    assert ss_dir.is_dir(), f"Missing smartscripts dir: {ss_dir}"
    names: set[str] = set()
    for p in ss_dir.iterdir():
        if p.is_dir() and ((p / "v1.manifest.json").is_file() or (p / "active.json").is_file()):
            names.add(p.name)
        elif p.is_file() and p.suffix == ".json":
            names.add(p.stem)
    return names


def _assert_common_awakening_invariants(repo: Path, payload: dict[str, Any]) -> None:
    assert payload["elapsed_seconds"] < BUDGET_SECONDS
    assert payload["within_budget"] is True
    assert payload["budget_seconds"] == BUDGET_SECONDS

    report_path = repo / ".ops" / "day0_awakening.json"
    assert report_path.is_file()
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["within_budget"] is True
    assert persisted["detected_stacks"] == payload["detected_stacks"]

    # Federation defaults
    cfg_path = repo / ".ops" / "fractalpus.json"
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["federation"]["consent_state"] == "unasked"
    assert cfg["federation"]["enabled"] is False
    assert payload["federation"]["consent_state"] == "unasked"
    assert payload["federation"]["enabled"] is False

    # Capability ledger schema and effective > 0
    assert payload["ledger_events_written"] > 0
    events = _read_ledger_events(repo)
    assert len(events) > 0
    states: set[str] = set()
    effective_count = 0
    for ev in events:
        assert "state" in ev
        assert "stage" in ev
        assert "latency_ms" in ev
        assert isinstance(ev["latency_ms"], (int, float))
        assert ev["latency_ms"] >= 0
        states.add(str(ev["state"]))
        if ev["state"] == "effective":
            effective_count += 1
    assert {"available", "enabled", "invoked", "effective"}.issubset(states)
    assert effective_count > 0

    # Universal SmartScripts always seeded
    seeded = _seeded_names(repo)
    assert {"pulse", "pre-pr-verify"}.issubset(seeded)

    # Readiness keys
    readiness = payload["readiness"]
    mcp = readiness.get("living_mcp") or readiness.get("mcp")
    assert isinstance(mcp, dict)
    for key in ("importable", "plugin_json_checked", "mcp_servers_configured", "ready"):
        assert key in mcp
    blood = readiness.get("native_blood") or readiness.get("blood")
    assert isinstance(blood, dict)
    assert blood.get("mode") in {"native_blood", "python_fallback"}
    stop = (
        readiness.get("stop_session_end_hook")
        or readiness.get("stop_session_end")
        or readiness.get("session_end")
        or readiness.get("hooks")
    )
    assert isinstance(stop, dict)
    for key in (
        "session_end_hook_present",
        "hooks_json_present",
        "stop_or_session_end_registered",
        "ready",
    ):
        assert key in stop


@pytest.mark.parametrize(
    ("stack_key", "factory", "expected_scripts"),
    [
        ("python", _make_python_repo, {"py-test", "py-lint", "pulse", "pre-pr-verify"}),
        ("rust", _make_rust_repo, {"rust-check", "rust-test", "pulse", "pre-pr-verify"}),
        ("typescript", _make_typescript_repo, {"ts-typecheck", "ts-test", "pulse", "pre-pr-verify"}),
        ("godot", _make_godot_repo, {"godot-headless-check", "pulse", "pre-pr-verify"}),
    ],
)
def test_awaken_repo_day0_api_across_stacks(
    tmp_path: Path,
    stack_key: str,
    factory: Any,
    expected_scripts: set[str],
) -> None:
    repo = factory(tmp_path)
    result = awaken_repo_day0(repo, budget_seconds=BUDGET_SECONDS)
    assert isinstance(result, Day0AwakeningResult)
    payload = result.to_dict()

    _assert_common_awakening_invariants(repo, payload)

    detected_lower = {str(s).lower() for s in payload["detected_stacks"]}
    assert any(stack_key in s or (stack_key == "typescript" and s == "ts") for s in detected_lower), (
        f"Expected stack {stack_key!r} in detected_stacks={payload['detected_stacks']}"
    )

    seeded = _seeded_names(repo)
    assert expected_scripts.issubset(seeded), (
        f"Expected {expected_scripts} in seeded SmartScripts {seeded}"
    )
    assert result.smartscripts_seeded
    assert result.smartscripts_preserved == []


@pytest.mark.parametrize(
    ("stack_key", "factory", "expected_scripts"),
    [
        ("python", _make_python_repo, {"py-test", "py-lint", "pulse", "pre-pr-verify"}),
        ("rust", _make_rust_repo, {"rust-check", "rust-test", "pulse", "pre-pr-verify"}),
        ("typescript", _make_typescript_repo, {"ts-typecheck", "ts-test", "pulse", "pre-pr-verify"}),
        ("godot", _make_godot_repo, {"godot-headless-check", "pulse", "pre-pr-verify"}),
    ],
)
def test_awaken_repo_day0_cli_json_across_stacks(
    tmp_path: Path,
    stack_key: str,
    factory: Any,
    expected_scripts: set[str],
) -> None:
    repo = factory(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.octopus_bootstrap.day0",
            "--repo",
            str(repo),
            "--budget",
            str(BUDGET_SECONDS),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed ({proc.returncode}): {proc.stderr}"
    payload = json.loads(proc.stdout)

    _assert_common_awakening_invariants(repo, payload)
    detected_lower = {str(s).lower() for s in payload["detected_stacks"]}
    assert any(stack_key in s or (stack_key == "typescript" and s == "ts") for s in detected_lower)
    assert expected_scripts.issubset(_seeded_names(repo))


def test_readiness_with_and_without_synthetic_plugin_root(tmp_path: Path) -> None:
    repo_without = _make_python_repo(tmp_path / "no-plugin")
    res_without = awaken_repo_day0(repo_without, budget_seconds=BUDGET_SECONDS)
    readiness_without = res_without.to_dict()["readiness"]

    mcp_without = readiness_without.get("living_mcp") or readiness_without.get("mcp")
    stop_without = (
        readiness_without.get("stop_session_end_hook")
        or readiness_without.get("stop_session_end")
        or readiness_without.get("session_end")
        or readiness_without.get("hooks")
    )
    blood_without = readiness_without.get("native_blood") or readiness_without.get("blood")

    assert isinstance(mcp_without["plugin_json_checked"], bool)
    assert isinstance(mcp_without["mcp_servers_configured"], bool)
    assert mcp_without["ready"] == bool(mcp_without["importable"])
    assert isinstance(stop_without["session_end_hook_present"], bool)
    assert stop_without["hooks_json_present"] is False
    assert stop_without["stop_or_session_end_registered"] is False
    assert stop_without["ready"] is False
    assert blood_without["mode"] in {"native_blood", "python_fallback"}

    repo_with = _make_python_repo(tmp_path / "with-plugin")
    plugin_root = _make_synthetic_plugin_root(tmp_path / "with-plugin")
    res_with = awaken_repo_day0(repo_with, budget_seconds=BUDGET_SECONDS, plugin_root=plugin_root)
    readiness_with = res_with.to_dict()["readiness"]

    mcp_with = readiness_with.get("living_mcp") or readiness_with.get("mcp")
    stop_with = (
        readiness_with.get("stop_session_end_hook")
        or readiness_with.get("stop_session_end")
        or readiness_with.get("session_end")
        or readiness_with.get("hooks")
    )
    blood_with = readiness_with.get("native_blood") or readiness_with.get("blood")

    assert mcp_with["plugin_json_checked"] is True
    assert mcp_with["mcp_servers_configured"] is True
    assert mcp_with["ready"] == bool(mcp_with["importable"])
    assert stop_with["session_end_hook_present"] is True
    assert stop_with["hooks_json_present"] is True
    assert stop_with["stop_or_session_end_registered"] is True
    assert stop_with["ready"] is True
    assert blood_with["mode"] in {"native_blood", "python_fallback"}


@pytest.mark.parametrize(
    ("consent_state", "enabled"),
    [
        ("declined", False),
        ("granted", True),
    ],
)
def test_federation_consent_preserved_and_other_keys_untouched(
    tmp_path: Path,
    consent_state: str,
    enabled: bool,
) -> None:
    repo = _make_python_repo(tmp_path / f"consent-{consent_state}")
    cfg_path = _write(
        repo / ".ops" / "fractalpus.json",
        json.dumps(
            {
                "custom_owner_key": "keep-me",
                "nested": {"flag": True},
                "federation": {
                    "consent_state": consent_state,
                    "enabled": enabled,
                    "note": "user-decision",
                },
            },
            indent=2,
        ),
    )

    result = awaken_repo_day0(repo, budget_seconds=BUDGET_SECONDS)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg["custom_owner_key"] == "keep-me"
    assert cfg["nested"] == {"flag": True}
    assert cfg["federation"]["consent_state"] == consent_state
    assert cfg["federation"]["enabled"] is enabled
    assert cfg["federation"]["note"] == "user-decision"
    assert result.federation["consent_state"] == consent_state
    assert result.federation["enabled"] is enabled


def test_idempotent_second_run_preserves_customized_smartscript(tmp_path: Path) -> None:
    repo = _make_python_repo(tmp_path)

    first = awaken_repo_day0(repo, budget_seconds=BUDGET_SECONDS)
    assert first.within_budget is True
    assert "pulse" in _seeded_names(repo)

    pulse_manifest = repo / ".ops" / "smartscripts" / "pulse" / "v1.manifest.json"
    pulse_flat = repo / ".ops" / "smartscripts" / "pulse.json"
    pulse_path = pulse_manifest if pulse_manifest.is_file() else pulse_flat
    assert pulse_path.is_file(), f"Expected seeded pulse manifest at {pulse_manifest}"
    custom_payload = {
        "name": "pulse",
        "description": "User customized pulse check",
        "commands": ["echo custom-pulse"],
        "custom_marker": "do-not-clobber-42",
    }
    pulse_path.write_text(json.dumps(custom_payload, indent=2), encoding="utf-8")
    before_entries = sorted(p.relative_to(repo / ".ops" / "smartscripts").as_posix() for p in (repo / ".ops" / "smartscripts").rglob("*") if p.is_file())

    second = awaken_repo_day0(repo, budget_seconds=BUDGET_SECONDS)
    assert second.within_budget is True

    after_entries = sorted(p.relative_to(repo / ".ops" / "smartscripts").as_posix() for p in (repo / ".ops" / "smartscripts").rglob("*") if p.is_file())
    assert after_entries == before_entries
    assert json.loads(pulse_path.read_text(encoding="utf-8")) == custom_payload

    preserved = {Path(p).stem for p in second.smartscripts_preserved}
    assert "pulse" in preserved

    # Capability ledger stays valid JSONL with no duplicate corruption
    events = _read_ledger_events(repo)
    assert len(events) >= first.ledger_events_written + second.ledger_events_written
    assert all(isinstance(ev.get("state"), str) and isinstance(ev.get("stage"), str) for ev in events)
