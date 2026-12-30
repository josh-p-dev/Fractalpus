"""Behavioral tests for P31 Autonomous CI Self-Heal & SmartScript v2 Crystallization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.tick_organ_wiring import AutopilotTickOrganWiring
from fractalpus.ci.autonomous_ci_healer import (
    CAUSE_FAMILIES,
    DEFAULT_CRYSTALLIZED_PREFIX,
    PROVENANCE_LIVE,
    SMARTSCRIPT_SCHEMA_VERSION,
    classify_ci_failure,
    crystallize_ci_repair_smartscript,
    discover_crystallized_ci_smartscripts,
    run_ci_self_heal_tick,
    run_fast_gate_precheck,
    validate_repair_safety,
)
from fractalpus.routing.s2_floor_arbitrage import (
    S2FloorArbitrageActivator,
    resolve_s2_floor_model_slug,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    heal_fleet_smartscripts,
    run_autopilot_smartscript_heal_tick,
)


def _fake_live_executor(model_slug: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
    return {"ok": True, "model": model_slug, "output": f"classified:{len(prompt)}"}


def _fake_nvidia_smi(_cmd: Any, **_kwargs: Any) -> str:
    return "0, NVIDIA RTX Test, 4096, 16384, 5, 42\n"


@pytest.mark.parametrize(
    ("log_text", "expected_family"),
    [
        ("ruff check failed: F401 unused import 'os' in foo.py", "lint_format"),
        ("ImportError: cannot import name 'run_tick' from organ_wiring", "organ_wiring"),
        ("FAILED tests/test_core.py::test_behavior - AssertionError: expected 1", "unit_regression"),
        ("ConnectionResetError: transient network timeout during retry", "flaky_infra"),
        ("ResolutionImpossible: poetry.lock conflict on package requests", "dependency_lock"),
        ("completely opaque crash code 0xDEADBEEF", "unknown"),
    ],
)
def test_classify_ci_failure_covers_all_cause_families(
    tmp_path: Path, log_text: str, expected_family: str
) -> None:
    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        cache_dir=tmp_path / "cache",
        receipts_path=tmp_path / "s2_receipts.jsonl",
    )
    result = classify_ci_failure(
        log_text,
        repo_root=tmp_path,
        target_paths=("fractalpus/ci/example.py",),
        activator=activator,
        live=False,
    )
    assert result.cause_family in CAUSE_FAMILIES
    assert result.cause_family == expected_family
    assert result.verification_tier == "unit_verified"
    assert result.model_slug == resolve_s2_floor_model_slug(repo_root=tmp_path)
    assert result.safe is True
    assert result.to_dict()["cause_family"] == expected_family


def test_classify_ci_failure_honest_live_provenance(tmp_path: Path) -> None:
    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        cache_dir=tmp_path / "cache",
        receipts_path=tmp_path / "s2_receipts.jsonl",
    )
    result = classify_ci_failure(
        "FAILED tests/test_api.py::test_route - AssertionError",
        repo_root=tmp_path,
        target_paths=("tests/test_api.py",),
        activator=activator,
        executor=_fake_live_executor,
        live=True,
    )
    assert result.verification_tier == "live_verified"
    assert result.provenance == PROVENANCE_LIVE
    assert result.cause_family == "unit_regression"


@pytest.mark.parametrize(
    ("target_paths", "proposed_steps"),
    [
        ((".env",), ("ruff check .",)),
        ((".git/config",), ("pytest -q",)),
        (("config/secrets.key",), ("pytest -q",)),
        (("fractalpus/ok.py",), ("git push --force origin main",)),
        (("fractalpus/ok.py",), ("git commit --no-verify -m x",)),
        (("fractalpus/ok.py",), ("rm -rf /tmp/build",)),
    ],
)
def test_validate_repair_safety_fail_closed(
    target_paths: tuple[str, ...], proposed_steps: tuple[str, ...]
) -> None:
    safe, reason = validate_repair_safety(target_paths, proposed_steps)
    assert safe is False
    assert reason


def test_run_fast_gate_precheck_pass_and_fail(tmp_path: Path) -> None:
    seen_cmds: list[Any] = []

    def pass_runner(cmd: Any, cwd: Any) -> tuple[int, str, str]:
        seen_cmds.append(cmd)
        return 0, "ok", ""

    passed = run_fast_gate_precheck(
        tmp_path,
        target_paths=("fractalpus/ci/autonomous_ci_healer.py",),
        proposed_steps=("ruff check fractalpus/ci/autonomous_ci_healer.py",),
        command_runner=pass_runner,
    )
    assert passed.ok is True
    assert len(seen_cmds) >= 1

    def fail_runner(cmd: Any, cwd: Any) -> tuple[int, str, str]:
        return 1, "", "lint failed"

    failed = run_fast_gate_precheck(
        tmp_path,
        target_paths=("fractalpus/ci/autonomous_ci_healer.py",),
        proposed_steps=("ruff check fractalpus/ci/autonomous_ci_healer.py",),
        command_runner=fail_runner,
    )
    assert failed.ok is False


def test_crystallize_ci_repair_smartscript_writes_artifact_and_receipt(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    classification = classify_ci_failure(
        "ruff check failed: E501 line too long",
        repo_root=tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        live=False,
    )
    fast_gate = run_fast_gate_precheck(
        tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        proposed_steps=classification.proposed_steps,
        command_runner=lambda cmd, cwd: (0, "ok", ""),
    )

    result = crystallize_ci_repair_smartscript(
        store_dir,
        classification=classification,
        fast_gate=fast_gate,
        trajectory_receipts=({"id": "r1"},),
        min_recurrence=1,
        shadow_verifier=lambda _c, _g: True,
    )
    assert result.crystallized is True
    assert result.skill_id.startswith(DEFAULT_CRYSTALLIZED_PREFIX)

    artifact_path = store_dir / f"{result.skill_id}.json"
    assert artifact_path.is_file()
    payload = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert payload.get("schema_version") == SMARTSCRIPT_SCHEMA_VERSION

    receipts_file = store_dir / "ci_crystallization_receipts.jsonl"
    assert receipts_file.is_file()
    lines = [ln for ln in receipts_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1

    discovered = discover_crystallized_ci_smartscripts(store_dir)
    assert result.skill_id in discovered


def test_crystallize_rejects_unsafe_failed_gate_low_recurrence_and_shadow_fail(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    safe_cls = classify_ci_failure(
        "ruff check failed: F401 unused import",
        repo_root=tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        live=False,
    )
    unsafe_cls = classify_ci_failure(
        "ruff check failed: F401 unused import",
        repo_root=tmp_path,
        target_paths=(".env",),
        live=False,
    )
    ok_gate = run_fast_gate_precheck(
        tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        proposed_steps=safe_cls.proposed_steps,
        command_runner=lambda cmd, cwd: (0, "ok", ""),
    )
    bad_gate = run_fast_gate_precheck(
        tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        proposed_steps=safe_cls.proposed_steps,
        command_runner=lambda cmd, cwd: (1, "", "boom"),
    )

    assert not crystallize_ci_repair_smartscript(
        store_dir, classification=unsafe_cls, fast_gate=ok_gate
    ).crystallized
    assert not crystallize_ci_repair_smartscript(
        store_dir, classification=safe_cls, fast_gate=bad_gate
    ).crystallized
    assert not crystallize_ci_repair_smartscript(
        store_dir,
        classification=safe_cls,
        fast_gate=ok_gate,
        trajectory_receipts=({"id": "r1"},),
        min_recurrence=3,
    ).crystallized
    assert not crystallize_ci_repair_smartscript(
        store_dir,
        classification=safe_cls,
        fast_gate=ok_gate,
        shadow_verifier=lambda _c, _g: False,
    ).crystallized


def test_autopilot_tick_organ_wiring_fast_path_and_crystallization(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True, exist_ok=True)
    wiring = AutopilotTickOrganWiring(
        repo_root=tmp_path,
        smartscript_store_dir=store_dir,
    )

    fast_receipt = wiring.run_tick(
        nvidia_smi_runner=_fake_nvidia_smi,
        dry_run=True,
    )
    assert "ci_self_heal_crystallization" in fast_receipt
    assert fast_receipt["ci_self_heal_crystallization"]["skipped_fast_path"] is True

    active_receipt = wiring.run_tick(
        nvidia_smi_runner=_fake_nvidia_smi,
        ci_pending_failures=[
            {
                "log_text": "ruff check failed: F401 unused import",
                "target_paths": ["fractalpus/ci/demo.py"],
            }
        ],
        ci_command_runner=lambda cmd, cwd: (0, "ok", ""),
        ci_shadow_verifier=lambda _c, _g: True,
        dry_run=False,
    )
    ci_phase = active_receipt["ci_self_heal_crystallization"]
    assert ci_phase["skipped_fast_path"] is False
    assert ci_phase["processed_count"] == 1
    assert ci_phase["crystallized_count"] == 1
    assert "ci_self_heal_crystallization" in active_receipt["phases"]

    history_lines = [
        json.loads(ln)
        for ln in wiring.history_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert history_lines[-1]["ci_self_heal_processed_count"] == 1
    assert history_lines[-1]["ci_self_heal_crystallized_count"] == 1


def test_fleet_pack_healer_discovers_crystallized_ci_smartscripts(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    tick_report = run_ci_self_heal_tick(
        tmp_path,
        store_dir=store_dir,
        pending_failures=[
            {
                "log_text": "FAILED tests/test_unit.py::test_x - AssertionError",
                "target_paths": ["tests/test_unit.py"],
            }
        ],
        command_runner=lambda cmd, cwd: (0, "ok", ""),
        shadow_verifier=lambda _c, _g: True,
    )
    assert tick_report.crystallized_count == 1
    skill_id = tick_report.crystallized_skills[0]

    report = heal_fleet_smartscripts(tmp_path, store_dir=store_dir, dry_run=True)
    assert report.skipped_fast_path is True
    assert skill_id in report.crystallized_ci_skills

    tick_payload = run_autopilot_smartscript_heal_tick(
        tmp_path, store_dir=store_dir, dry_run=True
    )
    assert tick_payload["ok"] is True
    assert skill_id in tick_payload["crystallized_ci_skills"]
