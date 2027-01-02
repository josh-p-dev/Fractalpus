"""Behavioral tests for SING-40A (#9995): 3-Gear exorcise-fast & update-and-verify."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import pack_loader, skill_ops_packs


def test_declarative_smartscript_v2_manifests_discovered() -> None:
    discovered = pack_loader.discover_declarative_packs()
    for skill_id in ("exorcise-fast", "update-and-verify"):
        assert skill_id in discovered, f"{skill_id} not discovered by pack_loader"
        manifest = json.loads(discovered[skill_id].read_text(encoding="utf-8"))
        assert manifest["schema_version"] == "smartscript.v2"
        assert manifest["id"] == skill_id
        assert manifest["skill_id"] == skill_id
        assert manifest["uses_jev"] is True
        assert manifest["cost_tier"] == "three_gear"
        tiers = [step.get("tier") for step in manifest["steps"]]
        assert tiers == ["S0", "S1", "S2"]


def test_offline_fail_closed_never_fabricates_s1_or_s2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_ops_packs.shutil, "which", lambda _name: None)

    def fake_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "worktree" in argv:
            return 0, f"worktree {cwd}\n", ""
        if "branch" in argv:
            return 0, "main\n", ""
        return 0, "", ""

    for fn in (skill_ops_packs.run_exorcise_fast, skill_ops_packs.run_update_and_verify):
        res = fn(repo_root=tmp_path, runner=fake_runner, env={})
        assert res["ok"] is True
        receipt = res["tier_receipt"]
        assert receipt["online"] is False
        assert receipt["mode"] == "offline_fail_closed"
        assert receipt["tiers_executed"] == ["s0_deterministic"]
        assert receipt["s1_ms"] == 0.0
        assert receipt["s2_ms"] == 0.0
        assert res["timing_ms"]["s1_ms"] == 0.0
        assert res["timing_ms"]["s2_ms"] == 0.0


def test_three_gear_cascade_escalates_and_records_ledger_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_ops_packs.shutil, "which", lambda _name: None)
    calls: list[str] = []

    def fake_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "worktree" in argv:
            return 0, "\n".join(f"worktree {cwd}/wt-{i}" for i in range(15)) + "\n", ""
        if "status" in argv:
            return 0, " M dirty.py\n", ""
        if "branch" in argv:
            return 0, "main\n", ""
        if "doctor" in argv:
            return 1, json.dumps({"dual_cli": {"codex": {"status": "not_ready"}}, "elapsed_ms": 1200}), ""
        return 0, "", ""

    def fake_s1(skill_id: str, context: dict[str, Any]) -> dict[str, Any]:
        calls.append(f"s1:{skill_id}")
        assert context["anomalies_detected"] is True
        return {
            "triage_status": "warn",
            "needs_s2_remediation": True,
            "confidence": 0.91,
            "model": "jev-1.16.0",
        }

    def fake_s2(
        skill_id: str,
        context: dict[str, Any],
        s1_triage: dict[str, Any] | None,
    ) -> dict[str, Any]:
        calls.append(f"s2:{skill_id}")
        assert s1_triage is not None
        assert s1_triage["triage_status"] == "warn"
        return {
            "summary": f"Remediation for {skill_id}",
            "severity": "medium",
            "remediation_steps": ["Inspect warnings"],
            "safe_next_command": "fractalpus doctor --check",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
        }

    fake_env = {
        "JEV_API_KEY": "jev-" + "synthetic-test-only",
        "OPENROUTER_API_KEY": "or-" + "synthetic-test-only",
    }

    for skill_id, fn in (
        ("exorcise-fast", skill_ops_packs.run_exorcise_fast),
        ("update-and-verify", skill_ops_packs.run_update_and_verify),
    ):
        res = fn(
            repo_root=tmp_path,
            runner=fake_runner,
            env=fake_env,
            s1_client=fake_s1,
            s2_client=fake_s2,
        )
        assert res["ok"] is True
        receipt = res["tier_receipt"]
        assert receipt["tiers_executed"] == ["s0_deterministic", "s1_jev", "s2_deepseek"]
        assert receipt["escalated_to_s2"] is True
        assert receipt["s1_ms"] > 0.0
        assert receipt["s2_ms"] > 0.0
        assert res["timing_ms"]["s1_ms"] > 0.0
        assert res["timing_ms"]["s2_ms"] > 0.0
        assert f"s1:{skill_id}" in calls
        assert f"s2:{skill_id}" in calls

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    cap_ids = {r.get("capability_id") for r in rows}
    assert "smartscript.exorcise-fast" in cap_ids
    assert "smartscript.update-and-verify" in cap_ids
    assert any(
        isinstance(r.get("metadata"), dict)
        and r["metadata"].get("s1_ms", 0.0) > 0.0
        and r["metadata"].get("s2_ms", 0.0) > 0.0
        for r in rows
    )


def test_update_and_verify_doctor_timeout_and_crash_fail_closed(tmp_path: Path) -> None:
    def timeout_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "doctor" in argv:
            return 124, "", "command timed out after 90.0s"
        return 0, "main\n", ""

    res_timeout = skill_ops_packs.run_update_and_verify(
        repo_root=tmp_path,
        runner=timeout_runner,
        env={},
        emit_telemetry=False,
    )
    assert res_timeout["ok"] is False
    assert res_timeout["doctor"]["status"] == "timeout"

    def crash_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "doctor" in argv:
            return 1, "", "boom"
        return 0, "main\n", ""

    res_crash = skill_ops_packs.run_update_and_verify(
        repo_root=tmp_path,
        runner=crash_runner,
        env={},
        emit_telemetry=False,
    )
    assert res_crash["ok"] is False
    assert res_crash["doctor"]["status"] == "error"


def test_failed_s1_and_s2_calls_are_not_fabricated_in_receipt(tmp_path: Path) -> None:
    def dirty_runner(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        if "worktree" in argv:
            return 0, f"worktree {cwd}\n", ""
        if "status" in argv:
            return 0, " M dirty.py\n", ""
        return 0, "", ""

    def bad_s1(_skill_id: str, _context: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("jev_unreachable")

    def bad_s2(
        _skill_id: str,
        _context: dict[str, Any],
        _s1_triage: dict[str, Any] | None,
    ) -> dict[str, Any]:
        raise RuntimeError("openrouter_unreachable")

    res = skill_ops_packs.run_exorcise_fast(
        repo_root=tmp_path,
        runner=dirty_runner,
        env={"JEV_API_KEY": "k1", "OPENROUTER_API_KEY": "k2"},
        s1_client=bad_s1,
        s2_client=bad_s2,
        emit_telemetry=False,
    )
    assert res["ok"] is True
    receipt = res["tier_receipt"]
    assert receipt["tiers_executed"] == ["s0_deterministic"]
    assert "jev_unreachable" in receipt["s1_error"]
    assert "openrouter_unreachable" in receipt["s2_error"]
