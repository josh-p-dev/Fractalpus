"""Regression tests for Wave 11 CLI glue deliverables (l3_wb_cli_glue).

Covers:
1. #268 fail-closed write paths (gear set, models set, preset) never mutate plugin config.
2. `gear show --json` and `models show --json` 100% agreement on primary model per tier.
3. `fractalpus vitals` passthrough dispatch, help/JSON forwarding, and AST cli=19 discovery.
4. `fractalpus init` stamps portable `scope_repo: "."` accepted by `validate_mission_authority`.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402
import fractalpus_cli  # noqa: E402
import gear_shifting as gs  # noqa: E402
import pcp_engine  # noqa: E402


def _make_fake_plugin(tmp_path: Path) -> tuple[Path, Path]:
    """Create an isolated fake plugin root with config and an eco preset."""
    plugin_root = tmp_path / "fake_plugin"
    plugin_root.mkdir(parents=True, exist_ok=True)
    cfg = {
        "schema_version": "1.0",
        "org_name": "FakeFractalpus",
        "models": {
            "l0": "gemini-4-neon-high",
            "l1": "gemini-4-neon-medium",
            "l2": "gemini-helium-high",
            "l3": "gemini-helium-medium",
            "l3_subagent": "gemini-helium-medium",
            "worker": "gemini-helium-medium",
            "subagent": "gemini-helium-medium",
            "peer_sniper": "gpt-6.3-astra",
            "allowed_l0_models": ["gemini-4-neon-high", "gemini-helium-medium"],
            "allowed_child_models": [
                "gemini-4-neon-medium",
                "gemini-helium-high",
                "gemini-helium-medium",
                "gemini-helium-low",
            ],
            "allowed_peer_sniper_models": ["gpt-6.3-astra"],
            "aliases": {},
            "role_overrides": {},
        },
        "banned_models": {
            "universal_substrings": ["neon-xhigh", "flash-lite", "claude"],
            "child_only_substrings": ["carbon"],
        },
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "high",
            "scopes": {},
        },
        "gears": json.loads(json.dumps(gs.DEFAULT_GEARS)),
    }
    cfg_path = plugin_root / "fractalpus.config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    examples_dir = plugin_root / "examples"
    examples_dir.mkdir(parents=True, exist_ok=True)
    preset_eco = {
        "models": {
            "l0": "gemini-helium-medium",
            "l1": "gemini-helium-low",
            "l2": "gemini-helium-low",
            "l3": "gemini-helium-low",
            "l3_subagent": "gemini-helium-low",
            "worker": "gemini-helium-low",
            "subagent": "gemini-helium-low",
            "peer_sniper": "gpt-6.3-astra",
        }
    }
    (examples_dir / "preset-eco.json").write_text(json.dumps(preset_eco, indent=2) + "\n", encoding="utf-8")

    templates_dst = plugin_root / "templates"
    templates_dst.mkdir(parents=True, exist_ok=True)
    for tmpl_name in ("MISSION.json.tmpl", "CURRENT.md.tmpl", "AGENTS.project.md.tmpl"):
        shutil.copy2(REPO_ROOT / "templates" / tmpl_name, templates_dst / tmpl_name)

    return plugin_root, cfg_path


def _isolate_env(monkeypatch: pytest.MonkeyPatch, plugin_root: Path, cwd: Path, tmp_path: Path) -> None:
    """Point CLI at the fake plugin root and isolate from host env/user configs."""
    monkeypatch.setenv("FRACTALPUS_ROOT", str(plugin_root))
    monkeypatch.setenv("PLUGIN_ROOT", str(plugin_root))
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent-user-config.json"))
    monkeypatch.delenv("FRACTALPUS_BANNED_MODELS", raising=False)
    monkeypatch.chdir(cwd)


# ---------------------------------------------------------------------------
# 1. #268 Fail-closed write paths (never mutate plugin config)
# ---------------------------------------------------------------------------


def test_fail_closed_write_paths_do_not_mutate_plugin_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin_root, plugin_cfg_path = _make_fake_plugin(tmp_path)
    downstream = tmp_path / "downstream_repo"
    downstream.mkdir()
    _isolate_env(monkeypatch, plugin_root, downstream, tmp_path)

    orig_bytes = plugin_cfg_path.read_bytes()

    # gear set without initialized repo
    rc = fractalpus_cli.main(["gear", "set", "cruise"])
    captured = capsys.readouterr()
    assert rc == 2
    err_low = captured.err.lower()
    assert "fractalpus init" in err_low or "refusing" in err_low
    assert plugin_cfg_path.read_bytes() == orig_bytes

    # gear set --json emits valid JSON error object on stderr
    rc = fractalpus_cli.main(["gear", "set", "cruise", "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    err_payload = json.loads(captured.err)
    assert isinstance(err_payload, dict) and err_payload.get("error")
    assert plugin_cfg_path.read_bytes() == orig_bytes

    # models set without initialized repo
    rc = fractalpus_cli.main(["models", "set", "--l1", "gemini-helium-medium"])
    captured = capsys.readouterr()
    assert rc == 2
    err_low = captured.err.lower()
    assert "fractalpus init" in err_low or "refusing" in err_low
    assert plugin_cfg_path.read_bytes() == orig_bytes

    # preset apply without initialized repo
    rc = fractalpus_cli.main(["preset", "eco"])
    captured = capsys.readouterr()
    assert rc == 2
    err_low = captured.err.lower()
    assert "fractalpus init" in err_low or "refusing" in err_low
    assert plugin_cfg_path.read_bytes() == orig_bytes

    # Explicit --config pointing at plugin config from outside plugin root must also fail closed
    for argv in (
        ["gear", "set", "cruise", "--config", str(plugin_cfg_path)],
        ["models", "set", "--l1", "gemini-helium-medium", "--config", str(plugin_cfg_path)],
        ["preset", "eco", "--config", str(plugin_cfg_path)],
    ):
        rc = fractalpus_cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 2, f"Expected exit 2 for {argv}, got {rc}"
        assert captured.err.strip(), f"Expected error message on stderr for {argv}"
        assert plugin_cfg_path.read_bytes() == orig_bytes, f"Plugin config mutated by {argv}"

    # Read-only gear show --json must still succeed
    rc = fractalpus_cli.main(["gear", "show", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    show_data = json.loads(captured.out)
    assert show_data["gear"] == "cruise"
    assert plugin_cfg_path.read_bytes() == orig_bytes


# ---------------------------------------------------------------------------
# 2. gear show --json and models show --json 100% agreement
# ---------------------------------------------------------------------------


def _assert_gear_and_models_agree(
    repo: Path, capsys: pytest.CaptureFixture[str], *, expected_gear: str
) -> None:
    rc_gear = fractalpus_cli.main(["gear", "show", "--repo", str(repo), "--json"])
    out_gear = capsys.readouterr().out
    assert rc_gear == 0
    gear_data = json.loads(out_gear)
    assert gear_data["gear"] == expected_gear

    rc_models = fractalpus_cli.main(["models", "show", "--repo", str(repo), "--json"])
    out_models = capsys.readouterr().out
    assert rc_models == 0
    models_data = json.loads(out_models)

    buckets = gear_data["models"]
    primary: dict[str, str] = {}
    for tier in ("l0", "l1", "l2", "l3", "worker", "peer_sniper"):
        bucket = buckets.get(tier)
        primary[tier] = bucket[0] if isinstance(bucket, list) and bucket else ""
        assert models_data["models"][tier] == primary[tier], (
            f"Mismatch for tier '{tier}' at gear '{expected_gear}': "
            f"models={models_data['models'].get(tier)!r} vs gear={primary[tier]!r}"
        )

    assert models_data["models"]["l3_subagent"] == primary["l3"]
    assert models_data["models"]["subagent"] == primary["worker"]


def test_gear_show_and_models_show_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin_root, plugin_cfg_path = _make_fake_plugin(tmp_path)
    repo = tmp_path / "initialized_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    repo_cfg = json.loads(plugin_cfg_path.read_text(encoding="utf-8"))
    (ops_dir / "fractalpus.json").write_text(json.dumps(repo_cfg, indent=2) + "\n", encoding="utf-8")

    _isolate_env(monkeypatch, plugin_root, repo, tmp_path)

    # Default gear (cruise)
    _assert_gear_and_models_agree(repo, capsys, expected_gear="cruise")

    # After shifting to high within explicit [eco, high] envelope
    rc_set = fractalpus_cli.main(
        ["gear", "set", "high", "--repo", str(repo), "--min-gear", "eco", "--max-gear", "high"]
    )
    capsys.readouterr()
    assert rc_set == 0
    _assert_gear_and_models_agree(repo, capsys, expected_gear="high")


# ---------------------------------------------------------------------------
# 3. fractalpus vitals passthrough & cli=19 AST discovery
# ---------------------------------------------------------------------------


def test_vitals_passthrough_and_cli_ast_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "vitals" in fractalpus_cli._PASSTHROUGH_DISPATCH

    cmds, err = check_public_hygiene._extract_cli_subcommands_ast(SCRIPTS_DIR / "fractalpus_cli.py")
    assert err is None
    assert "vitals" in cmds
    assert "dogfood" in cmds
    assert len(cmds) >= 33, f"Expected >= 33 CLI subcommands, got {len(cmds)}: {sorted(cmds)}"

    rc_help = fractalpus_cli.main(["vitals", "--help"])
    captured = capsys.readouterr()
    assert rc_help == 0
    assert "usage:" in captured.out.lower()
    assert "--assert-live" in captured.out

    target_repo = tmp_path / "vitals_repo"
    target_repo.mkdir()
    rc_json = fractalpus_cli.main(["vitals", "--json", "--repo-root", str(target_repo)])
    captured = capsys.readouterr()
    assert rc_json == 0
    report = json.loads(captured.out)
    assert isinstance(report, dict)


# ---------------------------------------------------------------------------
# 4. cmd_init stamps portable scope_repo: "."
# ---------------------------------------------------------------------------


def test_cmd_init_stamps_portable_scope_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin_root, _ = _make_fake_plugin(tmp_path)
    target_repo = tmp_path / "fresh_repo"
    target_repo.mkdir()
    _isolate_env(monkeypatch, plugin_root, target_repo, tmp_path)

    rc = fractalpus_cli.main(["init", str(target_repo), "--mission", "Test portable mission"])
    capsys.readouterr()
    assert rc == 0

    mission_path = target_repo / ".ops" / "MISSION.json"
    assert mission_path.is_file()
    raw_text = mission_path.read_text(encoding="utf-8")
    mission = json.loads(raw_text)

    assert mission["scope_repo"] == "."
    assert re.search(r"[A-Za-z]:[\\/]", raw_text) is None, f"Drive letter leaked in MISSION.json: {raw_text}"
    assert str(Path.home()) not in raw_text, f"Home directory leaked in MISSION.json: {raw_text}"
    assert pcp_engine.validate_mission_authority(mission, target_repo) == (True, "ok")
