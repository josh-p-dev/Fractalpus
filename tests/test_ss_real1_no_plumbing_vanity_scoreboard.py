"""Real unmocked tests for SS-REAL-1 (#9961): kill SmartScript vanity scoreboard."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.organ_probes.compounding_vitality_probe import (
    _seed_healthy_ops,
    evaluate_compounding_vitality,
    format_scorecard,
)
from fractalpus.organ_probes.compounding_vitality_probe import main as probe_main
from fractalpus.vitals.live_hud_receipt_generator import (
    _infer_gear,
    generate_smartscript_adoption_cockpit,
)


def _now() -> datetime:
    return datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_plumbing_only_receipts_yield_zero_adoption_and_fail_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)

    rows = []
    for idx in range(5000):
        skill = "worktree-forge" if idx % 2 == 0 else "retire-and-prune"
        rows.append(
            {
                "execution_id": f"plumb-{idx}",
                "skill_id": skill,
                "execution_mode": "system0",
                "success": True,
                "provenance": "live_execution",
            }
        )
    _write_jsonl(tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl", rows)

    cockpit = generate_smartscript_adoption_cockpit(tmp_path, now_utc=now)
    assert cockpit["plumbing_runs"] == 5000
    assert cockpit["real_workflow_runs"] == 0
    assert cockpit["gear_mix_non_plumbing"] == {"S0": 0, "S1": 0, "S2": 0}
    assert cockpit["adoption_pct"] == 0.0

    _write_json(tmp_path / ".ops" / "smartscript_adoption_cockpit.json", cockpit)

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    assert report["healthy"] is False
    assert report["exit_code"] == 1
    assert any(
        "zero_real_workflow_runs" in v
        for v in report["loops"]["smartscript_adoption"]["violations"]
    )
    assert probe_main(["--repo-root", str(tmp_path), "--strict"]) == 1


def test_infer_gear_classifies_system1_system2_and_explicit_tiers() -> None:
    assert (
        _infer_gear(
            {
                "skill_id": "ci-unblock",
                "execution_mode": "system1",
                "success": True,
            }
        )
        == "S1"
    )
    assert (
        _infer_gear(
            {
                "skill_id": "ci-unblock",
                "execution_mode": "system2",
                "success": True,
            }
        )
        == "S2"
    )
    assert (
        _infer_gear(
            {
                "skill_id": "ci-unblock",
                "execution_mode": "system2_fallback",
                "success": False,
            }
        )
        == "S2"
    )
    assert (
        _infer_gear(
            {
                "skill_id": "pre-pr-verify",
                "execution_mode": "system0",
                "success": True,
            }
        )
        == "S0"
    )
    assert _infer_gear({"skill_id": "pre-pr-verify", "tier": "S1", "success": True}) == "S1"
    assert _infer_gear({"skill_id": "pre-pr-verify", "gear": "S2", "success": True}) == "S2"
    assert _infer_gear({"skill_id": "pre-pr-verify", "tier": "S0", "success": True}) == "S0"
    assert _infer_gear({"skill_id": "pre-pr-verify", "execution_mode": "jev_router"}) == "S1"
    assert (
        _infer_gear({"skill_id": "pre-pr-verify", "execution_mode": "deepseek_reason"}) == "S2"
    )


@pytest.mark.parametrize("env_key", ["JEV_API_KEY", "OPENROUTER_API_KEY"])
def test_non_plumbing_s0_only_fails_strict_when_api_key_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv(env_key, "configured-sentinel")

    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "execution_id": "real-s0-1",
                "skill_id": "pre-pr-verify",
                "execution_mode": "system0",
                "success": True,
            },
            {
                "execution_id": "real-s0-2",
                "skill_id": "py-test",
                "tier": "S0",
                "success": True,
            },
        ],
    )

    cockpit = generate_smartscript_adoption_cockpit(tmp_path, now_utc=now)
    assert cockpit["plumbing_runs"] == 0
    assert cockpit["real_workflow_runs"] == 2
    assert cockpit["gear_mix_non_plumbing"] == {"S0": 2, "S1": 0, "S2": 0}
    _write_json(tmp_path / ".ops" / "smartscript_adoption_cockpit.json", cockpit)

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    assert report["healthy"] is False
    assert report["exit_code"] == 1
    assert any(
        "zero_s1_s2_with_api_keys" in v
        for v in report["loops"]["smartscript_adoption"]["violations"]
    )
    assert probe_main(["--repo-root", str(tmp_path), "--strict"]) == 1


def test_real_non_plumbing_s0_plus_s1_passes_and_renders_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "configured-sentinel")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "execution_id": "plumb-1",
                "skill_id": "worktree-forge",
                "execution_mode": "system0",
                "success": True,
            },
            {
                "execution_id": "plumb-2",
                "skill_id": "custom-hook",
                "kind": "plumbing",
                "execution_mode": "system0",
                "success": True,
            },
            {
                "execution_id": "real-s0",
                "skill_id": "py-lint",
                "execution_mode": "system0",
                "success": True,
            },
            {
                "execution_id": "real-s1",
                "skill_id": "ci-unblock",
                "execution_mode": "system1",
                "success": True,
            },
        ],
    )
    _write_json(
        tmp_path / ".ops" / "smartscripts" / "crystallizer_cursor.json",
        {"newly_crystallized_names": ["ci-auto-triage"]},
    )

    cockpit = generate_smartscript_adoption_cockpit(tmp_path, now_utc=now)
    assert cockpit["plumbing_runs"] == 2
    assert cockpit["real_workflow_runs"] == 2
    assert cockpit["gear_mix_non_plumbing"] == {"S0": 1, "S1": 1, "S2": 0}
    assert cockpit["newly_crystallized_count"] == 1
    assert cockpit["adoption_pct"] == 50.0

    _write_json(tmp_path / ".ops" / "smartscript_adoption_cockpit.json", cockpit)

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    assert report["healthy"] is True
    assert report["exit_code"] == 0

    rendered = format_scorecard(report)
    assert "plumbing=2" in rendered
    assert "real_workflows=2" in rendered
    assert "non_plumbing_mix=1/1/0" in rendered
    assert "crystallized=1" in rendered
    assert probe_main(["--repo-root", str(tmp_path), "--strict"]) == 0
