"""Behavioral wiring tests for immune loop and octopus reflexes telemetry & invariants.

Covers all 11 modules modified under WN1-10:
1. fractalpus/immune/immune_loop.py
2. fractalpus/immune/pipeline_core.py
3. fractalpus/immune/rail_gate.py
4. fractalpus/immune/friction_harvester.py
5. fractalpus/immune/challenger_synthesizer.py
6. fractalpus/immune/arena_runner.py
7. fractalpus/octopus_reflexes/ledger.py
8. fractalpus/octopus_reflexes/fast_reflex.py
9. fractalpus/octopus_reflexes/immune_reflex.py
10. fractalpus/octopus_reflexes/proof_reflex.py
11. fractalpus/octopus_reflexes/runner.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.effective_work import classify_organ_utilization
from fractalpus.immune.arena_runner import (
    confirm_failing_repro,
    evaluate_challenger_arms,
    generate_challenger_manifest,
)
from fractalpus.immune.challenger_synthesizer import synthesize_challenger_packet
from fractalpus.immune.friction_harvester import (
    VerifiedFriction,
    harvest_verified_friction,
)
from fractalpus.immune.immune_loop import (
    run_continuous_immune_shield_gate,
    run_immune_cycle,
)
from fractalpus.immune.pipeline_core import (
    FrictionReceipt,
    FrictionRunConfig,
    ingest_friction_candidate,
    ingest_github_issue,
    ingest_graveyard_scar,
    run_friction_to_pr,
)
from fractalpus.immune.rail_gate import (
    EXIT_IMMUTABLE_RAIL,
    EXIT_OK,
    check_immutable_rails_fail_closed,
    validate_targets_immutable_rails,
)
from fractalpus.octopus_ledger.emitter import resolve_ledger_path
from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex
from fractalpus.octopus_reflexes.immune_reflex import run_failure_immune_reflex
from fractalpus.octopus_reflexes.ledger import (
    emit_organ_receipt,
    summarize_organ_ledger,
)
from fractalpus.octopus_reflexes.proof_reflex import run_pre_pr_proof_reflex
from fractalpus.octopus_reflexes.runner import OctopusReflexRunner


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line:
            parsed = json.loads(line)
            assert isinstance(parsed, dict)
            records.append(parsed)
    return records


def _assert_contract_and_effect_valid(
    record: dict[str, Any],
    *,
    expected_state: str,
    expected_credit: float,
) -> None:
    assert record["provenance"] == "live_execution"
    detail = record["detail"]
    contract = detail["decision_contract"]
    effect = detail["decision_effect"]

    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["default_on"] is True
    assert contract["producer_id"]
    assert contract["identified_consumer"]
    assert contract["identified_consumer"] != contract["producer_id"]

    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["provenance"] == "live_execution"
    assert detail["decision_effect_state"] == expected_state
    assert detail["operational_credit"] == expected_credit


def _assert_paired_emitter_events(
    records: list[dict[str, Any]],
    *,
    organ_id: str,
    surface: str,
    event: str,
    action: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    matched = [
        r
        for r in records
        if r.get("organ_id") == organ_id
        and (r.get("detail") or {}).get("surface") == surface
        and (r.get("detail") or {}).get("event") == event
        and (action is None or (r.get("detail") or {}).get("action") == action)
    ]
    invoked = [r for r in matched if r.get("event_type") == "invoked"]
    effective = [r for r in matched if r.get("event_type") == "effective"]
    assert invoked, f"Expected invoked event for {organ_id} ({surface}:{event}, action={action})"
    assert effective, f"Expected effective event for {organ_id} ({surface}:{event}, action={action})"

    eff = effective[-1]
    inv_for_exec = [r for r in invoked if r.get("execution_id") == eff.get("execution_id")]
    assert inv_for_exec, f"Expected matching invoked event sharing execution_id for {organ_id}"
    inv = inv_for_exec[-1]

    _assert_contract_and_effect_valid(inv, expected_state="INVOKED", expected_credit=0.0)
    _assert_contract_and_effect_valid(eff, expected_state="EFFECTIVE", expected_credit=1.0)
    return inv, eff


def _assert_invoked_only_emitter_event(
    records: list[dict[str, Any]],
    *,
    organ_id: str,
    surface: str,
    event: str,
    action: str | None = None,
) -> dict[str, Any]:
    matched = [
        r
        for r in records
        if r.get("organ_id") == organ_id
        and (r.get("detail") or {}).get("surface") == surface
        and (r.get("detail") or {}).get("event") == event
        and (action is None or (r.get("detail") or {}).get("action") == action)
    ]
    invoked = [r for r in matched if r.get("event_type") == "invoked"]
    effective = [r for r in matched if r.get("event_type") == "effective"]
    assert invoked, f"Expected invoked-only event for {organ_id} ({surface}:{event})"
    assert not effective, f"Expected zero effective events for {organ_id} ({surface}:{event})"

    inv = invoked[-1]
    _assert_contract_and_effect_valid(inv, expected_state="INVOKED", expected_credit=0.0)
    return inv


def _init_git_repo(repo_dir: Path, files: dict[str, str] | None = None) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {"src/app.py": "def value() -> int:\n    return 1\n"}).items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _git(*args: str) -> None:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"

    _git("init", "-b", "main")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    _git("add", ".")
    _git("commit", "-m", "initial")


def _make_sample_friction(
    friction_id: str = "fric-001",
    file_scope: tuple[str, ...] = ("fractalpus/sample_mod.py",),
) -> VerifiedFriction:
    return VerifiedFriction(
        friction_id=friction_id,
        source="friction_candidate",
        title="Sample verified defect",
        symptom="Observed deterministic failure in sample_mod",
        file_scope=file_scope,
        severity="high",
        receipt_sha256="a" * 64,
        evidence_path=".ops/friction_candidates.jsonl",
        recurrence_count=1,
        tags=("regression",),
    )


def _make_sample_receipt(
    *,
    bug_id: str = "9001",
    target_files: tuple[str, ...] = ("src/app.py",),
    repro_commands: tuple[str, ...] = (),
) -> FrictionReceipt:
    return FrictionReceipt(
        bug_id=bug_id,
        source_kind="github_issue",
        title="Sample wiring receipt",
        severity="P1",
        body="Sample body for wiring test",
        target_files=target_files,
        repro_commands=repro_commands,
        expected_behavior="Command exits zero",
        observed_evidence="Command exited non-zero",
        raw_sha256="b" * 64,
    )


# 1. fractalpus/immune/immune_loop.py
def test_immune_loop_emits_paired_decision_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_dir = tmp_path / "repo"
    ops_dir = work_dir / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    report = run_immune_cycle(work_dir, ops_dir=ops_dir, run_shield=False)
    assert Path(report["output_path"]).is_file()

    shield_res = run_continuous_immune_shield_gate(work_dir, ops_dir=ops_dir)
    assert Path(shield_res["receipt_path"]).is_file()

    records = _read_jsonl(resolve_ledger_path())
    _assert_paired_emitter_events(
        records,
        organ_id="fractalpus.immune.immune_loop",
        surface="cli_status",
        event="immune_loop.cycle_completed",
        action="run_immune_cycle",
    )
    _assert_paired_emitter_events(
        records,
        organ_id="fractalpus.immune.immune_loop",
        surface="cli_status",
        event="immune_loop.cycle_completed",
        action="run_continuous_immune_shield_gate",
    )


# 2. fractalpus/immune/pipeline_core.py
def test_pipeline_core_ingestion_and_orchestration_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_dir = tmp_path / "repo"
    ops_dir = work_dir / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    issue_receipt = ingest_github_issue(
        {
            "number": 101,
            "title": "Fix parser crash in src/parser.py",
            "body": "## Expected Fix\nHandle empty input.\n",
            "labels": [{"name": "priority:P1"}],
        }
    )
    scar_receipt = ingest_graveyard_scar(
        {
            "scar_id": "scar-42",
            "title": "Timeout in worker loop",
            "files_touched": ["src/worker.py"],
            "severity": "P2",
        }
    )
    cand_receipt = ingest_friction_candidate(
        {
            "candidate_id": "cand-77",
            "title": "Flaky cache invalidation",
            "file_scope": ["src/cache.py"],
            "severity": "high",
        }
    )
    assert issue_receipt.bug_id == "101"
    assert scar_receipt.bug_id == "scar-42"
    assert cand_receipt.bug_id == "cand-77"

    exit_code, payload = run_friction_to_pr(
        FrictionRunConfig(repo_root=work_dir),
        receipt=_make_sample_receipt(target_files=("hooks/guard_universal_safety.py",)),
        repo_root=work_dir,
    )
    assert exit_code == EXIT_IMMUTABLE_RAIL
    assert payload["status"] == "BLOCKED_IMMUTABLE_RAIL"

    records = _read_jsonl(resolve_ledger_path())
    for action in (
        "ingest_github_issue",
        "ingest_graveyard_scar",
        "ingest_friction_candidate",
        "run_friction_to_pr",
    ):
        _assert_paired_emitter_events(
            records,
            organ_id="fractalpus.immune.pipeline_core",
            surface="session_start",
            event="friction_pipeline_core_ingestion_normalized",
            action=action,
        )


# 3. fractalpus/immune/rail_gate.py
def test_rail_gate_fail_closed_and_paired_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_dir = tmp_path / "repo"
    ops_dir = work_dir / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    for blocked_path in ("hooks/guard_universal_safety.py", ".github/workflows/ci.yml"):
        res = check_immutable_rails_fail_closed(
            SimpleNamespace(target_files=(blocked_path,)),
            repo_root=work_dir,
        )
        assert res.allowed is False
        assert res.exit_code == EXIT_IMMUTABLE_RAIL

        ok, violations = validate_targets_immutable_rails(
            [blocked_path],
            repo_root=work_dir,
            ops_dir=ops_dir,
        )
        assert ok is False
        assert violations

    safe_res = check_immutable_rails_fail_closed(
        SimpleNamespace(target_files=("src/app.py",)),
        repo_root=work_dir,
    )
    assert safe_res.allowed is True
    assert safe_res.exit_code == EXIT_OK

    safe_ok, safe_violations = validate_targets_immutable_rails(
        ["src/app.py"],
        repo_root=work_dir,
        ops_dir=ops_dir,
    )
    assert safe_ok is True
    assert not safe_violations

    records = _read_jsonl(resolve_ledger_path())
    _assert_paired_emitter_events(
        records,
        organ_id="fractalpus.immune.rail_gate",
        surface="pre_tool_use",
        event="immune.rail_gate.immutable_rail_validation",
        action="check_immutable_rails_fail_closed",
    )
    _assert_paired_emitter_events(
        records,
        organ_id="fractalpus.immune.rail_gate",
        surface="pre_tool_use",
        event="immune.rail_gate.immutable_rail_validation",
        action="validate_targets_immutable_rails",
    )


# 4. fractalpus/immune/friction_harvester.py
def test_friction_harvester_honest_invoked_only_and_paired_effective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_work = tmp_path / "empty_repo"
    empty_ops = empty_work / ".ops"
    empty_ops.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(empty_ops))

    empty_harvest = harvest_verified_friction(empty_work, ops_dir=empty_ops)
    assert not empty_harvest.active_frictions

    empty_records = _read_jsonl(resolve_ledger_path())
    _assert_invoked_only_emitter_event(
        empty_records,
        organ_id="fractalpus.immune.friction_harvester",
        surface="immune_harvest",
        event="immune.friction_harvester.harvest_completed",
        action="harvest_verified_friction",
    )

    real_work = tmp_path / "real_repo"
    real_ops = real_work / ".ops"
    real_ops.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(real_ops))

    candidate = {
        "candidate_id": "cand-real-01",
        "title": "Real verified failure in parser",
        "symptom": "ValueError on malformed record",
        "file_scope": ["src/parser.py"],
        "severity": "high",
        "receipt_sha256": "c" * 64,
        "verified": True,
    }
    (real_ops / "friction_candidates.jsonl").write_text(
        json.dumps(candidate) + "\n",
        encoding="utf-8",
    )

    real_harvest = harvest_verified_friction(real_work, ops_dir=real_ops)
    assert any(f.friction_id == "cand-real-01" for f in real_harvest.active_frictions)

    real_records = _read_jsonl(resolve_ledger_path())
    _assert_paired_emitter_events(
        real_records,
        organ_id="fractalpus.immune.friction_harvester",
        surface="immune_harvest",
        event="immune.friction_harvester.harvest_completed",
        action="harvest_verified_friction",
    )


# 5. fractalpus/immune/challenger_synthesizer.py
def test_challenger_synthesizer_config_scoping_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_ledger_dir = tmp_path / "ledger_ops"
    ops_ledger_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_ledger_dir))

    twelve_files = tuple(f"pkg/mod_{i}.py" for i in range(12))
    friction_12 = _make_sample_friction("fric-12", file_scope=twelve_files)

    # Case A: Isolated work_dir with NO config falls back to default 10 -> launch-one
    no_cfg_dir = tmp_path / "no_cfg"
    (no_cfg_dir / ".ops").mkdir(parents=True)
    pkt_default = synthesize_challenger_packet(
        friction_12,
        work_dir=no_cfg_dir,
        ops_dir=no_cfg_dir / ".ops",
    )
    assert pkt_default.box_a.launch_mode == "launch-one"
    assert pkt_default.box_z.launch_mode == "launch-one"

    # Case B: work_dir/fractalpus.config.json sets sniper_max_files = 20 -> launch-sniper
    cfg_20_dir = tmp_path / "cfg_20"
    (cfg_20_dir / ".ops").mkdir(parents=True)
    (cfg_20_dir / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 20}}),
        encoding="utf-8",
    )
    pkt_cfg_20 = synthesize_challenger_packet(
        friction_12,
        work_dir=cfg_20_dir,
        ops_dir=cfg_20_dir / ".ops",
    )
    assert pkt_cfg_20.box_a.launch_mode == "launch-sniper"
    assert pkt_cfg_20.box_z.launch_mode == "launch-sniper"

    # Case C: work_dir/.ops/fractalpus.json overrides fractalpus.config.json
    override_dir = tmp_path / "cfg_override"
    (override_dir / ".ops").mkdir(parents=True)
    (override_dir / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 20}}),
        encoding="utf-8",
    )
    (override_dir / ".ops" / "fractalpus.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 5}}),
        encoding="utf-8",
    )
    pkt_override = synthesize_challenger_packet(
        friction_12,
        work_dir=override_dir,
        ops_dir=override_dir / ".ops",
    )
    assert pkt_override.box_a.launch_mode == "launch-one"
    assert pkt_override.box_z.launch_mode == "launch-one"

    records = _read_jsonl(resolve_ledger_path())
    _assert_paired_emitter_events(
        records,
        organ_id="fractalpus.immune.challenger_synthesizer",
        surface="immune_synth",
        event="immune.challenger_synthesizer.packet_synthesized",
        action="packet_synthesized",
    )


# 6. fractalpus/immune/arena_runner.py
def test_arena_runner_repro_manifest_and_evaluate_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    # A. Repro without commands is honestly invoked-only
    empty_repo = tmp_path / "empty_git"
    _init_git_repo(empty_repo)
    no_cmd_repro = confirm_failing_repro(
        _make_sample_receipt(repro_commands=()),
        empty_repo,
    )
    assert no_cmd_repro.repro_confirmed is False
    _assert_invoked_only_emitter_event(
        _read_jsonl(resolve_ledger_path()),
        organ_id="fractalpus.immune.arena_runner",
        surface="immune_arena",
        event="immune.arena_runner.stage_completed",
        action="confirm_failing_repro",
    )

    # B. Real repro in isolated git sandbox emits paired invoked + effective
    real_repro = confirm_failing_repro(
        _make_sample_receipt(repro_commands=()),
        empty_repo,
        repro_override=(sys.executable, "-c", "import sys; sys.exit(1)"),
    )
    assert real_repro.repro_confirmed is True
    assert real_repro.status == "REPRO_CONFIRMED"

    # C. Manifest generation emits paired telemetry
    manifest_res = generate_challenger_manifest(
        _make_sample_receipt(),
        real_repro,
        output_dir=tmp_path / "manifest_out",
    )
    assert Path(manifest_res["manifest_path"]).is_file()

    # D. evaluate_challenger_arms in isolated git sandbox emits paired telemetry
    arm_a = tmp_path / "arm_box_a"
    _init_git_repo(arm_a, {"src/app.py": "def value() -> int:\n    return 2\n"})
    verdict = evaluate_challenger_arms(
        _make_sample_receipt(),
        (sys.executable, "-c", "print('fixed')"),
        {"box_a": arm_a},
        test_cmd=(sys.executable, "-c", "print('ok')"),
        repo_root=empty_repo,
    )
    assert verdict.winner_arm == "box_a"
    assert verdict.decision == "SELECT_BOX_A"

    records = _read_jsonl(resolve_ledger_path())
    for action in (
        "confirm_failing_repro",
        "generate_challenger_manifest",
        "evaluate_challenger_arms",
    ):
        _assert_paired_emitter_events(
            records,
            organ_id="fractalpus.immune.arena_runner",
            surface="immune_arena",
            event="immune.arena_runner.stage_completed",
            action=action,
        )


# 7. fractalpus/octopus_reflexes/ledger.py
def test_octopus_reflexes_ledger_four_gates_and_pillar4(tmp_path: Path) -> None:
    ledger_path = tmp_path / "capability_ledger.jsonl"

    # Effective with valid 4 gates -> credit 1.0
    eff_res = emit_organ_receipt(
        ledger_path,
        organ="oss_shield",
        execution_id="exec-eff",
        elapsed_ms=1.5,
        effective=True,
        tokens_saved_est=40,
        consumer_id="consumer.oss_shield",
        activation_mechanism="pre_tool_use:test",
        behavioral_delta={"changed": True, "receipt_id": "exec-eff:oss_shield"},
    )
    assert eff_res["ok"] is True
    eff_events = [e for e in eff_res["events"] if e["state"] == "effective"]
    assert eff_events
    assert eff_events[0]["detail"]["decision_effect_state"] == "EFFECTIVE"
    assert eff_events[0]["detail"]["operational_credit"] == 1.0

    # Invoked-only -> credit 0.0
    inv_res = emit_organ_receipt(
        ledger_path,
        organ="elegance_gate",
        execution_id="exec-inv",
        elapsed_ms=0.8,
        effective=False,
    )
    assert inv_res["ok"] is True
    assert not [e for e in inv_res["events"] if e["state"] == "effective"]
    assert inv_res["events"][0]["detail"]["decision_effect_state"] == "INVOKED"
    assert inv_res["events"][0]["detail"]["operational_credit"] == 0.0

    # Self-certified (consumer_id == organ) -> downgraded, credit 0.0
    self_res = emit_organ_receipt(
        ledger_path,
        organ="self_org",
        execution_id="exec-self",
        elapsed_ms=1.0,
        effective=True,
        consumer_id="self_org",
        behavioral_delta={"changed": True, "receipt_id": "exec-self:self_org"},
    )
    self_eff = [e for e in self_res["events"] if e["state"] == "effective"][0]
    assert self_eff["detail"]["decision_effect_state"] != "EFFECTIVE"
    assert self_eff["detail"]["operational_credit"] == 0.0

    # Non-live (dry_run) -> downgraded, credit 0.0
    dry_res = emit_organ_receipt(
        ledger_path,
        organ="dry_org",
        execution_id="exec-dry",
        elapsed_ms=1.0,
        effective=True,
        consumer_id="consumer.dry_org",
        detail={"dry_run": True},
        behavioral_delta={"changed": True, "receipt_id": "exec-dry:dry_org"},
    )
    dry_eff = [e for e in dry_res["events"] if e["state"] == "effective"][0]
    assert dry_eff["detail"]["decision_effect_state"] != "EFFECTIVE"
    assert dry_eff["detail"]["operational_credit"] == 0.0

    summary = summarize_organ_ledger(ledger_path)
    assert summary["oss_shield"]["invoked"] >= 1
    assert summary["oss_shield"]["effective"] >= 1
    assert summary["elegance_gate"]["invoked"] >= 1
    assert summary["elegance_gate"]["effective"] == 0

    pillar4 = classify_organ_utilization(invoked=0, effective=0)
    assert pillar4["status"] == "UNREALIZED_POTENTIAL"
    assert pillar4["compost_eligible"] is False


# 8. fractalpus/octopus_reflexes/fast_reflex.py
def test_fast_reflex_four_gates_and_scaling_tokens_saved(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    small_ledger = repo / ".ops" / "small_fast.jsonl"
    large_ledger = repo / ".ops" / "large_fast.jsonl"

    small_code = "def f() -> int:\n    return 1\n"
    large_code = "\n".join(
        f"def func_{i}(x: int) -> int:\n    return x + {i}" for i in range(40)
    )

    small_res = run_fast_edit_reflex(
        repo_root=repo,
        file_contents={"src/mod.py": small_code},
        ledger_path=small_ledger,
    )
    large_res = run_fast_edit_reflex(
        repo_root=repo,
        file_contents={"src/mod.py": large_code},
        ledger_path=large_ledger,
    )
    assert small_res.passed is True
    assert large_res.passed is True

    small_by_organ = {
        e["capability_id"]: e["detail"]
        for e in small_res.ledger_events
        if e["state"] == "invoked"
    }
    large_by_organ = {
        e["capability_id"]: e["detail"]
        for e in large_res.ledger_events
        if e["state"] == "invoked"
    }
    for organ in ("oss_shield", "elegance_gate", "anti_sandbag_auditor"):
        assert organ in small_by_organ
        assert organ in large_by_organ
        assert large_by_organ[organ]["tokens_saved_est"] > small_by_organ[organ]["tokens_saved_est"]
        contract = large_by_organ[organ]["decision_contract"]
        assert contract["schema_version"] == "DecisionContractV1"
        assert contract["default_on"] is True
        assert contract["identified_consumer"] != contract["producer_id"]
        assert large_by_organ[organ]["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # Trigger a real Bucket-A block on forbidden path and verify paired EFFECTIVE receipt
    blocked_res = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=[".env"],
        ledger_path=repo / ".ops" / "blocked_fast.jsonl",
        pre_tool_use=True,
    )
    assert blocked_res.blocked is True
    eff_block = [
        e
        for e in blocked_res.ledger_events
        if e["capability_id"] == "oss_shield" and e["state"] == "effective"
    ]
    assert eff_block
    assert eff_block[0]["detail"]["decision_effect_state"] == "EFFECTIVE"
    assert eff_block[0]["detail"]["operational_credit"] == 1.0


# 9. fractalpus/octopus_reflexes/immune_reflex.py
def test_immune_reflex_causal_replay_bounds_and_tokens_scaling(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    changed = [f"src/file_{i}.py" for i in range(5)]
    traces = [
        {"name": f"step_{i}", "status": "failed", "error": f"boom_{i}"}
        for i in range(4)
    ]
    small_stderr = "ValueError: short failure\n"
    large_stderr = "\n".join(
        f"RuntimeError: detailed diagnostic frame {i} " + ("x" * 60)
        for i in range(25)
    )

    low_res = run_failure_immune_reflex(
        repo_root=repo,
        failure_source="pytest",
        exit_code=1,
        stderr=small_stderr,
        changed_files=changed,
        trace_events=traces,
        ledger_path=repo / ".ops" / "low_immune.jsonl",
        replay_out_dir=repo / ".ops" / "replays_low",
        max_file_nodes=1,
        max_trace_nodes=1,
        max_signal_nodes=1,
    )
    high_res = run_failure_immune_reflex(
        repo_root=repo,
        failure_source="pytest",
        exit_code=1,
        stderr=large_stderr,
        changed_files=changed,
        trace_events=traces,
        ledger_path=repo / ".ops" / "high_immune.jsonl",
        replay_out_dir=repo / ".ops" / "replays_high",
        max_file_nodes=5,
        max_trace_nodes=4,
        max_signal_nodes=4,
    )

    low_nodes = low_res.causal_replay["dag"]["nodes"]
    high_nodes = high_res.causal_replay["dag"]["nodes"]
    low_files = [k for k in low_nodes if k.startswith("change_")]
    high_files = [k for k in high_nodes if k.startswith("change_")]
    low_traces = [k for k in low_nodes if k.startswith("trace_")]
    high_traces = [k for k in high_nodes if k.startswith("trace_")]
    assert len(high_files) > len(low_files)
    assert len(high_traces) > len(low_traces)

    low_eff = [e for e in low_res.ledger_events if e["state"] == "effective"][0]
    high_eff = [e for e in high_res.ledger_events if e["state"] == "effective"][0]
    assert high_eff["capability_id"] == "causal_replay"
    assert high_eff["detail"]["decision_effect_state"] == "EFFECTIVE"
    assert high_eff["detail"]["operational_credit"] == 1.0
    assert high_eff["detail"]["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert high_eff["detail"]["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert high_eff["detail"]["tokens_saved_est"] > low_eff["detail"]["tokens_saved_est"]


# 10. fractalpus/octopus_reflexes/proof_reflex.py
def test_proof_reflex_four_gates_and_honest_measured_tokens(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    small_diff = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
    large_diff = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,50 +1,50 @@\n" + "\n".join(
        f"+line_{i} = '{'v' * 50}'" for i in range(50)
    )
    small_claims = [{"claim_id": "c1", "verified": True}]
    large_claims = [
        {"claim_id": f"c_{i}", "verified": True, "note": "n" * 120}
        for i in range(15)
    ]

    small_res = run_pre_pr_proof_reflex(
        repo_root=repo,
        changed_files=["src/a.py"],
        diff_text=small_diff,
        claims=small_claims,
        ledger_path=repo / ".ops" / "proof_small.jsonl",
        capsule_out_dir=repo / ".ops" / "capsules_small",
        use_native_quality_gates=False,
    )
    large_res = run_pre_pr_proof_reflex(
        repo_root=repo,
        changed_files=["src/a.py"],
        diff_text=large_diff,
        claims=large_claims,
        ledger_path=repo / ".ops" / "proof_large.jsonl",
        capsule_out_dir=repo / ".ops" / "capsules_large",
        use_native_quality_gates=False,
    )

    small_eff = {
        e["capability_id"]: e["detail"]
        for e in small_res.ledger_events
        if e["state"] == "effective"
    }
    large_eff = {
        e["capability_id"]: e["detail"]
        for e in large_res.ledger_events
        if e["state"] == "effective"
    }
    expected_organs = {
        "conformal_gate",
        "holdout_gate",
        "eval_firewall",
        "proof_verifier",
        "proof_carrying_capsules",
    }
    assert expected_organs.issubset(set(large_eff.keys()))
    for organ in expected_organs:
        detail = large_eff[organ]
        assert detail["decision_contract"]["schema_version"] == "DecisionContractV1"
        assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
        assert detail["decision_effect_state"] == "EFFECTIVE"
        assert detail["operational_credit"] == 1.0

    for scaling_organ in ("conformal_gate", "holdout_gate", "eval_firewall", "proof_verifier"):
        assert (
            large_eff[scaling_organ]["tokens_saved_est"]
            > small_eff[scaling_organ]["tokens_saved_est"]
        )


# 11. fractalpus/octopus_reflexes/runner.py
def test_octopus_reflex_runner_full_suite_telemetry(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = OctopusReflexRunner(repo, ledger_path=repo / ".ops" / "suite_ledger.jsonl")

    suite = runner.run_full_suite(
        changed_files=["src/app.py"],
        file_contents={"src/app.py": "def run() -> int:\n    return 42\n"},
        failure_source="pytest",
        failure_stderr="AssertionError: expected 42\n",
    )
    assert suite["passed"] is True
    assert "fractalpus.octopus_reflexes.runner" in suite["ledger_summary"]
    assert "fractalpus.octopus_reflexes.runner" in suite["organs_active"]

    records = _read_jsonl(Path(suite["ledger_path"]))
    runner_events = [
        r
        for r in records
        if r.get("capability_id") == "fractalpus.octopus_reflexes.runner"
    ]
    invoked = [r for r in runner_events if r.get("state") == "invoked"]
    effective = [r for r in runner_events if r.get("state") == "effective"]
    assert invoked
    assert effective
    _assert_contract_and_effect_valid(invoked[-1], expected_state="INVOKED", expected_credit=0.0)
    _assert_contract_and_effect_valid(effective[-1], expected_state="EFFECTIVE", expected_credit=1.0)
