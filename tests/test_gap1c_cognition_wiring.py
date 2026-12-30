"""Behavioral tests verifying Gap #1C live wiring of 11 cognition/pilots/sovereign organs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.pilots.distill_mind.blueprint_compiler import compile_blueprint
from fractalpus.pilots.handoff_capsule import packager
from fractalpus.pilots.reopen_ideas.intake_engine import status_summary
from fractalpus.pilots.truth_check import gauntlet_runner
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)
from fractalpus.sovereign.harness_adapter import (
    ExecutiveDispatchRequest,
    SovereignStandaloneAdapter,
    dispatch_with_substrate_failover,
)
from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner
from fractalpus.sovereign.squad_process import (
    AutonomicProcessRunner,
    SquadMemberSlot,
    SquadTopology,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNED_PATHS = (
    "fractalpus/pilots/specialize/specialist_forge.py",
    "fractalpus/pilots/truth_check/honesty_ladder.py",
    "fractalpus/pilots/unhollow/unhollow_engine.py",
    "fractalpus/sovereign/harness_telemetry.py",
    "fractalpus/sovereign/mission_handoff.py",
    "fractalpus/sovereign/substrate_runtime.py",
    "fractalpus/astra_pool/cli.py",
    "fractalpus/contracts/schema_contracts.py",
    "fractalpus/native/parity_oracle.py",
    "fractalpus/onboarding/starter_config.py",
    "fractalpus/pivot_controller.py",
)


def test_blueprint_compiler_wires_starter_config() -> None:
    """compile_blueprint consumes build_starter_config into ephemeral_spec_preview."""
    receipt = compile_blueprint(
        {
            "specialty": "gap1c-wiring-check",
            "objective": "Verify starter_config defaults flow into compiled blueprints.",
            "system_prompt": "Return a concise JSON object.",
        }
    )
    preview = receipt.ephemeral_spec_preview
    assert "starter_schema_version" in preview
    assert preview["starter_schema_version"]
    assert "starter_topology_mode" in preview


def test_intake_engine_wires_unhollow_engine(tmp_path: Path) -> None:
    """status_summary(include_unhollow=True) invokes scan_unhollow and reports counts."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "sample.py").write_text(
        "def hello() -> str:\n    return 'ok'\n", encoding="utf-8"
    )

    summary_default = status_summary(tmp_path, store_path=tmp_path / "radar.json")
    assert "unhollow_summary" not in summary_default

    summary = status_summary(tmp_path, store_path=tmp_path / "radar.json", include_unhollow=True)
    unhollow = summary["unhollow_summary"]
    assert unhollow["scanned_files"] >= 1
    assert isinstance(unhollow["hollow_stubs"], int)
    assert isinstance(unhollow["zero_caller_modules"], int)
    assert isinstance(unhollow["duplicate_implementations"], int)


def test_packager_wires_specialist_forge_and_schema_contracts(tmp_path: Path) -> None:
    """pack_handoff_capsule consumes validate_disjoint_globs and freeze_contract."""
    artifacts_override = {
        "specialist_deltas": [
            {
                "role": "alpha",
                "why": "first writer",
                "write_globs": ["fractalpus/a.py", "fractalpus/shared.py"],
            },
            {
                "role": "beta",
                "why": "overlapping writer",
                "write_globs": ["fractalpus/shared.py"],
            },
        ],
    }
    capsule_path = tmp_path / "capsule" / "capsule.json"
    result = packager.pack_handoff_capsule(
        source_repo=tmp_path,
        output_path=capsule_path,
        title="gap1c-capsule",
        domain_pack="core",
        artifacts_override=artifacts_override,
    )
    assert result is not None
    raw = json.loads(capsule_path.read_text(encoding="utf-8"))
    params = raw["squad_cartridge"]["parameters"]
    assert params["disjoint_overlap_count"] >= 1
    assert params["disjoint_overlaps"]
    verifier_sha = raw["verifier_spec"]["contract_sha256"]
    assert isinstance(verifier_sha, str) and len(verifier_sha) == 64


def test_gauntlet_runner_wires_parity_oracle(tmp_path: Path) -> None:
    """_run_smoke_command consumes normalize_hook_decision from native.parity_oracle."""
    smoke, errors = gauntlet_runner._run_smoke_command(
        smoke_command=[sys.executable, "-c", 'print(\'{"decision":"allow"}\')'],
        repo_root=tmp_path,
        timeout_s=10,
    )
    assert errors == []
    assert smoke["exit_code"] == 0
    assert "normalized_decision" in smoke
    assert smoke["normalized_decision"]


def test_harness_adapter_wires_mission_handoff_and_substrate_runtime(tmp_path: Path) -> None:
    """Executive adapters seal env overrides via mission_handoff and failover uses substrate_runtime."""
    request = ExecutiveDispatchRequest(
        role="L0",
        prompt="Verify sealed handoff",
        repo_root=str(tmp_path),
        goal_mode=True,
    )
    receipt = SovereignStandaloneAdapter().build_dispatch(request)
    assert receipt.env_overrides["FRACTALPUS_HANDOFF_VERIFIED"] == "1"
    sha = receipt.env_overrides.get("FRACTALPUS_HANDOFF_SHA256", "")
    assert len(sha) == 64

    failover = dispatch_with_substrate_failover(
        request,
        preferred_order=("sovereign_standalone",),
        dry_run=True,
        telemetry_path=tmp_path / "substrate_telemetry.jsonl",
    )
    assert isinstance(failover, dict)
    assert failover.get("ok") is True


def test_squad_process_wires_harness_telemetry_and_circuit_breaker(tmp_path: Path) -> None:
    """AutonomicProcessRunner records HarnessTelemetryEvent and gates stages via CircuitBreakerState."""
    telemetry_path = tmp_path / "ops" / "autonomic.jsonl"
    runner = AutonomicProcessRunner(telemetry_path=telemetry_path)
    topology = SquadTopology(
        topology_id="gap1c-topo",
        name="gap1c-wiring",
        slots=(
            SquadMemberSlot(
                slot_id="s1",
                role="builder",
                stage=1,
                cartridge=IndividualCartridge(
                    cartridge_id="c1",
                    specialty="test",
                    system_prompt="Return ok.",
                ),
            ),
        ),
    )

    def _fake_client(_payload: dict) -> dict:
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }

    runner = AutonomicProcessRunner(
        telemetry_path=telemetry_path,
        api_key="test-key",
    )
    report = runner.run(
        topology,
        "Run stage",
        client_fn=_fake_client,
    )
    assert report.ok is True
    assert runner.last_harness_event is not None
    assert runner.last_harness_event.timestamp_utc == report.telemetry.timestamp_utc
    assert (tmp_path / "ops" / "harness_telemetry.jsonl").exists()


def test_hyper_squad_runner_wires_astra_pool_cli(tmp_path: Path) -> None:
    """HyperSquadRunner.dispatch_astra_manifest delegates to astra_pool.cli and enriches the report."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "wave_id": "gap1c-test",
                "conversations": [
                    {
                        "slot": "a1",
                        "level": "L3",
                        "role": "builder",
                        "title": "gap1c check",
                        "brief": "check",
                        "owned_globs": ["x.py"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    runner = HyperSquadRunner(model="test-model", daily_budget_usd=3.5)
    report = runner.dispatch_astra_manifest(manifest, repo_root=tmp_path, dry_run=True)
    assert report["runner_model"] == "test-model"
    assert report["daily_budget_usd"] == 3.5


def test_ephemeral_mind_wires_pivot_controller() -> None:
    """run_ephemeral_mind escalates schema contract breaches via PivotController."""
    spec = EphemeralMindSpec(
        cartridge=IndividualCartridge(
            cartridge_id="pivot-check",
            specialty="schema-breach",
            system_prompt="Return JSON.",
        ),
        api_key="test-key",
        output_schema={"type": "object", "required": ["answer"]},
        max_retries=1,
    )

    def _bad_json_client(_payload: dict) -> dict:
        return {
            "choices": [{"message": {"content": '{"wrong": 1}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4},
        }

    receipt = run_ephemeral_mind(
        spec,
        "Produce an object with required key 'answer'.",
        client_fn=_bad_json_client,
    )
    assert receipt.ok is False
    assert receipt.output_schema_ok is False
    assert any(lesson.startswith("pivot_escalated:") for lesson in receipt.lessons_extracted)


def test_check_organ_wiring_reports_zero_gap1c_findings() -> None:
    """Regression guard: check_organ_wiring.py must report 0 findings for all 11 owned paths."""
    proc = subprocess.run(
        [sys.executable, "-B", "scripts/check_organ_wiring.py", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    data = json.loads(proc.stdout)
    findings = data.get("findings", data) if isinstance(data, dict) else data
    hits = [
        f
        for f in findings
        if any(
            target in json.dumps(f).replace("\\\\", "/").replace("\\", "/")
            for target in OWNED_PATHS
        )
    ]
    assert hits == [], f"Unexpected Gap #1C wiring findings: {hits}"
