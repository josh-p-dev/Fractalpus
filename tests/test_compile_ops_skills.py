"""Tests for compiled recurring operational ceremonies (Addendum II §III, #1352)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_compile_ops_skills():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "compile_ops_skills.py"
    spec = importlib.util.spec_from_file_location("compile_ops_skills", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MOD = _load_compile_ops_skills()
POST_UPGRADE_WORKFLOW = _MOD.POST_UPGRADE_WORKFLOW
WHEEL_GAUNTLET_WORKFLOW = _MOD.WHEEL_GAUNTLET_WORKFLOW
compile_all_ops_skills = _MOD.compile_all_ops_skills
main = _MOD.main


def test_compile_all_ops_skills_lifecycle(tmp_path: Path) -> None:
    """Both ceremonies pass Runs 1-5 with SHA-256-sealed manifests and zero Run-3 fallback."""
    summary = compile_all_ops_skills(tmp_path)
    ceremonies = summary["ceremonies"]
    assert set(ceremonies.keys()) == {POST_UPGRADE_WORKFLOW, WHEEL_GAUNTLET_WORKFLOW}

    for name, data in ceremonies.items():
        # Runs 1 & 2 deterministic verification
        assert data["run_1_reasoning_capture"]["verified"] is True, name
        assert data["run_2_variable_extraction"]["verified"] is True, name
        assert data["run_2_variable_extraction"]["extracted_params"], name
        assert len(data["manifest_sha256"]) == 64, name

        # Persisted manifest exists on disk
        manifest_path = Path(data["manifest_path"])
        assert manifest_path.is_file(), name
        reloaded_dict = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert reloaded_dict["manifest_sha256"] == data["manifest_sha256"], name

        # Run 3 — held-out unseen target (both internal & fresh reloaded executor)
        r3 = data["run_3_held_out_operator"]
        assert r3["success"] is True, name
        assert r3["execution_mode"] == "system1_compiled", name
        assert r3["hit_or_miss"] == "hit", name
        assert r3["fallback_to_system2"] is False, name

        fresh = data["fresh_observation_run3"]
        assert fresh["success"] is True, name
        assert fresh["execution_mode"] == "system1_compiled", name
        assert fresh["hit_or_miss"] == "hit", name
        assert fresh["system2_fallback_count"] == 0, name

        # Run 4 — invalid-assumption detection + recovery (no silent fake PASS)
        r4 = data["run_4_invalid_assumption_recovery"]
        assert r4["detected"] is True, name
        assert r4["recovered"] is True, name
        assert r4["recovery_callback_count"] == 1, name

        # Run 5 — cross-lane reuse eliminates reasoning calls
        r5 = data["run_5_cross_lane_reuse"]
        assert r5["cross_lane_hits"] == 2, name
        assert r5["reasoning_calls_eliminated"] > 0, name
        assert data["deletable_prompt_instructions"], name


def test_cli_json_output(tmp_path: Path, capsys) -> None:
    """CLI emits valid JSON receipts with zero errors."""
    rc = main(["--output-dir", str(tmp_path), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert POST_UPGRADE_WORKFLOW in payload["ceremonies"]
    assert WHEEL_GAUNTLET_WORKFLOW in payload["ceremonies"]
