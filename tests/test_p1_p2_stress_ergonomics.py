"""Behavioral tests for P1/P2 Live Stress-Test Hardening (#4306) & Codex cli_available (#4049)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# 1. Fail-Loud architect cones --lanes + warm AST graph cache
# ---------------------------------------------------------------------------


def test_architect_cones_rejects_unknown_files_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.architect import ast_conflict_cones

    (tmp_path / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    lanes = json.dumps([{"slot": "lane-a", "files": ["app.py"]}])
    rc = ast_conflict_cones.main(["--repo", str(tmp_path), "--lanes", lanes])
    captured = capsys.readouterr()
    assert rc == 2
    assert "unknown key 'files'" in captured.err
    assert "owned_globs" in captured.err


def test_architect_cones_rejects_empty_lane_without_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.architect import ast_conflict_cones

    (tmp_path / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    lanes = json.dumps([{"slot": "lane-empty", "owned_globs": ["does/not/exist.py"]}])
    rc = ast_conflict_cones.main(["--repo", str(tmp_path), "--lanes", lanes])
    captured = capsys.readouterr()
    assert rc == 2
    assert "matched 0 files" in captured.err

    # With --allow-empty-lanes, it succeeds
    rc_allow = ast_conflict_cones.main(
        ["--repo", str(tmp_path), "--lanes", lanes, "--allow-empty-lanes", "--json"]
    )
    assert rc_allow == 0


def test_architect_cones_valid_globs_and_warm_cache(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.architect import ast_conflict_cones

    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
    lanes = json.dumps([
        {"slot": "lane-a", "owned_globs": ["a.py"]},
        {"slot": "lane-b", "owned_globs": ["b.py"]},
    ])
    rc1 = ast_conflict_cones.main(["--repo", str(tmp_path), "--lanes", lanes, "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["safe_for_parallel_dispatch"] is True

    # Warm call hits cache and completes fast
    rc2 = ast_conflict_cones.main(["--repo", str(tmp_path), "--lanes", lanes, "--json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["safe_for_parallel_dispatch"] is True
    assert out2["elapsed_ms"] < 500.0


# ---------------------------------------------------------------------------
# 2. Day-0 Green smartscripts doctor & sealed seeded scripts
# ---------------------------------------------------------------------------


def test_day0_seeds_sealed_smartscripts_pass_integrity_and_doctor(tmp_path: Path) -> None:
    from fractalpus.octopus_bootstrap.day0 import _seed_smartscripts
    from fractalpus.smartscripts.compiler import SmartScriptManifest
    from fractalpus.smartscripts.runtime import SmartScriptStore

    seeded, _preserved = _seed_smartscripts(tmp_path, [{"stack_id": "python"}])
    assert "pulse" in seeded
    assert "py-test" in seeded

    store_dir = tmp_path / ".ops" / "smartscripts"
    store = SmartScriptStore(str(store_dir))
    manifest, _mpath, script_path = store.load_manifest("pulse")
    assert manifest.manifest_sha256
    ok, msg = manifest.verify_integrity(script_path)
    assert ok is True, msg

    # Verify auto-reseal repairs an unsealed Day-0 seed
    mpath = store_dir / "pulse" / "v1.manifest.json"
    raw = json.loads(mpath.read_text(encoding="utf-8"))
    raw["manifest_sha256"] = ""
    mpath.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    _seed_smartscripts(tmp_path, [{"stack_id": "python"}])
    reloaded = SmartScriptManifest.from_dict(json.loads(mpath.read_text(encoding="utf-8")))
    ok2, msg2 = reloaded.verify_integrity(script_path)
    assert ok2 is True, msg2


# ---------------------------------------------------------------------------
# 3. CLI Parity & Windows PowerShell 5.1 Ergonomics + #4049
# ---------------------------------------------------------------------------


def test_manifest_accepts_epic_and_issue_aliases() -> None:
    from fractalpus.bus_cells.manifest_launch_cell import (
        _normalize_manifest_issue_aliases,
        _validate_launch_manifest_schema,
    )

    manifest = {
        "epic": "4301",
        "conversations": [
            {"slot": "lane-1", "issue": "4306", "brief_path": "brief.md"},
        ],
    }
    err = _validate_launch_manifest_schema(manifest)
    assert err is None
    norm = _normalize_manifest_issue_aliases(manifest)
    assert norm["epic_issue"] == "4301"
    assert norm["conversations"][0]["ticket_issue"] == "4306"


def test_bus_directory_defaults_to_list_and_normalizes_bare_role_keys() -> None:
    from fractalpus.bus.send import _normalize_role_key_arg, register_subcommands

    assert _normalize_role_key_arg("l0") == "@l0"
    assert _normalize_role_key_arg("cos") == "@cos"
    assert _normalize_role_key_arg("parent") == "@parent"
    assert _normalize_role_key_arg("@l0") == "@l0"
    assert _normalize_role_key_arg("#topic") == "#topic"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_subcommands(sub)
    ns = parser.parse_args(["directory"])
    assert ns.dir_action == "list"


def test_smartscripts_info_alias_and_archived_hunter_guidance(capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.commands.smartscripts_cmd import _dispatch_smartscripts_cli
    from fractalpus.smartscripts.__main__ import build_parser

    parser = build_parser()
    ns = parser.parse_args(["info", "pulse"])
    assert ns.skill_id == "pulse"

    ns_rec = parser.parse_args(["record", "--workflow", "demo", "--cmd", "echo hello"])
    assert ns_rec.cmd_opt == "echo hello"

    rc = _dispatch_smartscripts_cli(["hunt", "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["archived"] is True
    assert any("record-start" in c for c in payload["recommended_commands"])


def test_peer_review_enable_harness_flag_and_dynamic_peer_sniper_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.commands.cli_cells.jev_ci_peer_cell import register_parser
    import scripts.peer_reviewer as pr_mod

    # Configure models.peer_sniper in .ops/fractalpus.json
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"models": {"peer_sniper": "gpt-5.4-codex-sniper"}}),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    ns_flag = parser.parse_args(["peer-review", "enable", "--harness", "codex", "--repo", str(tmp_path), "--json"])
    assert ns_flag.func(ns_flag) == 0

    cfg = json.loads((ops_dir / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["peer_reviewers"]["codex"]["enabled"] is True
    assert cfg["peer_reviewers"]["codex"]["default_model"] == "gpt-5.4-codex-sniper"

    # Also test positional form
    ns_pos = parser.parse_args(["peer-review", "enable", "codex", "--repo", str(tmp_path), "--json"])
    assert ns_pos.func(ns_pos) == 0

    # Issue #4049: cli_available aligns with _can_discover_codex()
    monkeypatch.setattr(pr_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(pr_mod, "_can_discover_codex", lambda: True)
    monkeypatch.setattr(pr_mod, "_can_discover_claude", lambda: False)
    det = pr_mod.detect_peer_reviewers(cwd=tmp_path)
    assert det["providers"]["codex"]["available"] is True
    assert det["providers"]["codex"]["cli_available"] is True
    assert det["providers"]["claude_code"]["available"] is False
    assert det["providers"]["claude_code"]["cli_available"] is False


# ---------------------------------------------------------------------------
# 4. Resilient --handoff-from-cid Synthesis
# ---------------------------------------------------------------------------


def test_handoff_timeout_and_large_transcript_synthesis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.bus import launch

    assert launch._DEFAULT_HANDOFF_TIMEOUT_S >= 45.0

    cid = "11111111-2222-3333-4444-555555555555"
    brain_dir = tmp_path / "brain"
    log_dir = brain_dir / cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # Create a >260KB JSONL transcript with issue/PR/branch milestones
    padding_line = json.dumps({"role": "assistant", "content": "log line filler for large transcript test " * 4}) + "\n"
    tail_line = json.dumps({
        "role": "assistant",
        "content": (
            "Working on Epic #4301 and sub-issue #4306 on branch fix/p1-p2-stress-ergonomics. "
            "Opened https://github.com/josh-p-dev/Fractalpus/pull/4399 with green CI."
        ),
    }) + "\n"
    (log_dir / "transcript.jsonl").write_text(padding_line * 1500 + tail_line, encoding="utf-8")

    monkeypatch.setenv("FRACTALPUS_BRAIN_DIR", str(brain_dir))
    out_dir = tmp_path / "out"
    res = launch.synthesize_and_attach_handoff_from_cid(cid, out_dir=out_dir, transcript_dir=log_dir)
    assert res["ok"] is True
    assert len(res["markdown"].splitlines()) >= 6
    assert "#4306" in res["markdown"] or "#4301" in res["markdown"]


# ---------------------------------------------------------------------------
# 5. Zero Background Signal Noise (speciation_engine & proprioception)
# ---------------------------------------------------------------------------


def test_speciation_engine_filters_banned_templates_silently(tmp_path: Path) -> None:
    from fractalpus.squads.speciation_engine import SpeciationEngine

    # Create a directory whose name matches a banned model substring ("claude")
    (tmp_path / "claude").mkdir(parents=True, exist_ok=True)
    (tmp_path / "claude" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "mod.py").write_text("y = 2\n", encoding="utf-8")

    engine = SpeciationEngine()
    # Must NOT raise ValueError from boundary firewall on "claude-squad"
    report = engine.run_speciation_cycle(
        tmp_path,
        use_jev=False,
        persist=False,
        config={"banned_models": ["claude"]},
    )
    assert "claude-squad" not in report.birthed_ids
    assert "core-squad" in report.birthed_ids


def test_proprioception_suppresses_false_drift_warning_on_null_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.autopilot.subsystems import proprioception as prop_mod

    def fake_probe(_repo_root: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "max_pr_gate_s": None,
            "active_shifts": 0,
            "telemetry_records": 0,
            "signals": [],
        }

    def fake_critic(_snapshot: Any, **_kw: Any) -> dict[str, Any]:
        return {"health_state": "drift_warning"}

    def fake_reflexes(_snapshot: Any, _verdict: Any, **_kw: Any) -> dict[str, Any]:
        return {"actions_taken": []}

    monkeypatch.setattr(
        prop_mod,
        "_resolve_dependencies",
        lambda: (
            {
                "fractalpus.autopilot.proprioception.probes": fake_probe,
                "fractalpus.autopilot.proprioception.critic": fake_critic,
                "fractalpus.autopilot.proprioception.reflexes": fake_reflexes,
            },
            [],
        ),
    )
    receipt = prop_mod.run_proprioception(tmp_path, dry_run=True)
    assert receipt["status"] == "ok"
    assert receipt["classification"] == "insufficient_telemetry"
    assert receipt["health_state"] == "insufficient_telemetry"
