"""End-to-end closed-loop wiring tests for WN1-03 RSI modules.

Every test runs isolated under ``tmp_path`` with ``FRACTALPUS_OPS_DIR`` set to a
temporary ops directory, zero monkeypatching of private helpers, and verifies
real paired ``invoked`` + ``effective`` rows emitted to ``capability_ledger.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from benchmarks.rsi.coevolution_forge import (
    AnchoredCoevolutionForge,
    AnchorOracleSpec,
    ForgeConfig,
)
from fractalpus.eval_firewall import sha256_canonical
from fractalpus.octopus_ledger.emitter import read_ledger_events, record_organ_activation
from fractalpus.stigmergic_bus_bridge import CalibratedMegaMReport
from fractalpus.rsi import (
    _io,
    adapter,
    anomaly_and_synthesis,
    autopr,
    capability_proof,
    causal_memory,
    cli,
    consult,
    daemon,
    ephemeral_promoter,
    events as rsi_events,
    experiment,
    harvest,
    immutable_rails,
    lineage,
    loop,
    pareto_evolver,
    policy_mutator,
    reflective_mutator,
    retire,
    scar_compiler,
    telemetry_miner,
    wave_scorecard,
)


def _setup_ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    return ops_dir


def _matching_pairs(
    ledger_events: list[dict[str, Any]],
    *,
    organ: str,
    surface: str | None = None,
    event_name: str | None = None,
    provenance: str | None = "live_execution",
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return ``(invoked, effective)`` row pairs sharing ``execution_id``."""
    by_exec: dict[str, list[dict[str, Any]]] = {}
    for row in ledger_events:
        if row.get("organ_id") != organ:
            continue
        if provenance is not None and row.get("provenance") != provenance:
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        contract = (
            detail.get("decision_contract")
            if isinstance(detail.get("decision_contract"), dict)
            else {}
        )
        if surface is not None:
            row_surface = contract.get("surface") or detail.get("surface")
            if row_surface != surface:
                continue
        if event_name is not None:
            row_event = contract.get("event") or detail.get("event")
            if row_event != event_name:
                continue
        exec_id = row.get("execution_id")
        if not exec_id:
            continue
        by_exec.setdefault(str(exec_id), []).append(row)

    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for rows in by_exec.values():
        inv_rows = [r for r in rows if (r.get("event_type") or r.get("state")) == "invoked"]
        eff_rows = [r for r in rows if (r.get("event_type") or r.get("state")) == "effective"]
        if inv_rows and eff_rows:
            pairs.append((inv_rows[0], eff_rows[0]))
    return pairs


def _assert_paired_effective(
    ledger_events: list[dict[str, Any]],
    *,
    organ: str,
    surface: str,
    event_name: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Assert at least one real paired invoked+effective DecisionContractV1/EffectV1 emission."""
    pairs = _matching_pairs(
        ledger_events,
        organ=organ,
        surface=surface,
        event_name=event_name,
        provenance="live_execution",
    )
    assert pairs, (
        f"Expected paired live_execution invoked+effective rows for "
        f"organ={organ!r} surface={surface!r} event={event_name!r}; "
        f"got organs={[r.get('organ_id') for r in ledger_events]}"
    )
    inv_row, eff_row = pairs[-1]
    assert inv_row["execution_id"] == eff_row["execution_id"]
    assert eff_row["provenance"] == "live_execution"

    detail = eff_row.get("detail")
    assert isinstance(detail, dict)
    contract = detail.get("decision_contract")
    assert isinstance(contract, dict)
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("default_on") is True
    assert contract.get("surface") == surface
    assert contract.get("event") == event_name

    effect = detail.get("decision_effect")
    assert isinstance(effect, dict)
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert detail.get("decision_effect_state") == "EFFECTIVE"
    assert detail.get("operational_credit", 0) > 0
    return inv_row, eff_row


def _assert_has_invoked(
    ledger_events: list[dict[str, Any]],
    *,
    organ: str,
    surface: str | None = None,
    event_name: str | None = None,
    provenance: str | None = None,
) -> dict[str, Any]:
    """Assert at least one invoked row matching the filters exists."""
    matches: list[dict[str, Any]] = []
    for row in ledger_events:
        if row.get("organ_id") != organ:
            continue
        if (row.get("event_type") or row.get("state")) != "invoked":
            continue
        if provenance is not None and row.get("provenance") != provenance:
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        contract = (
            detail.get("decision_contract")
            if isinstance(detail.get("decision_contract"), dict)
            else {}
        )
        if surface is not None and (contract.get("surface") or detail.get("surface")) != surface:
            continue
        if event_name is not None and (contract.get("event") or detail.get("event")) != event_name:
            continue
        matches.append(row)
    assert matches, (
        f"Expected invoked row for organ={organ!r} surface={surface!r} "
        f"event={event_name!r} provenance={provenance!r}"
    )
    return matches[-1]


# ---------------------------------------------------------------------------
# 1. Sovereign SquadProcess Blueprints (DecisionContractV1)
# ---------------------------------------------------------------------------


def test_io_helpers_emit_and_no_ledger_recursion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    _io.emit_io_helpers_ready(ops_dir=ops_dir, detail={"source": "unit_test"})
    target = tmp_path / "sample.txt"
    _io.atomic_write_text(target, "hello-rsi\n")
    assert target.read_text(encoding="utf-8") == "hello-rsi\n"

    jsonl_path = tmp_path / "items.jsonl"
    assert _io.append_jsonl_locked(jsonl_path, {"k": "v1"}, idempotency_key="k1") is True
    assert _io.append_jsonl_locked(jsonl_path, {"k": "v1"}, idempotency_key="k1") is False

    # Writing to capability_ledger.jsonl directly must not recurse or crash.
    ledger_path = ops_dir / "capability_ledger.jsonl"
    before_count = len(read_ledger_events(ops_dir=ops_dir))
    assert _io.append_jsonl_locked(ledger_path, {"note": "direct-append"}) is True
    after_lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(after_lines) == before_count + 1

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi._io",
        surface="session_start",
        event_name="rsi_io_helpers_ready",
    )


def test_adapter_launch_brief_and_retire_closeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "routing_ledger.jsonl").write_text(
        json.dumps({"route": "l2", "ok": True}) + "\n", encoding="utf-8"
    )

    enriched = adapter.on_launch_brief(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="w1",
        level="L2",
        role="coord",
        owned_globs=["fractalpus/rsi/*.py"],
        tags=["rsi"],
        brief_text="Coordinate RSI wiring.",
        wave_id="wn1-03",
    )
    assert "Coordinate RSI wiring." in enriched

    closeout = adapter.on_retire_closeout(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wn1-03",
        retire_every_n=1,
        emit_patches=False,
    )
    assert closeout["ok"] is True

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.adapter",
        surface="session_start",
        event_name="rsi.adapter.launch_brief_emitted",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.adapter",
        surface="stop",
        event_name="rsi.adapter.retire_closeout_completed",
    )


def test_anomaly_and_synthesis_emits_paired_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    clock_now = [1_000.0]
    detector = anomaly_and_synthesis.AdaptiveAnomalyDetector(
        min_count_floor=3,
        fallback_rate_threshold=3,
        window_seconds=60.0,
        cooldown_seconds=30.0,
        clock=lambda: clock_now[0],
        ops_dir=ops_dir,
    )
    detected = None
    for i in range(3):
        clock_now[0] = 1_000.0 + i
        detected = detector.observe("retry_spike")
    assert detected is not None

    synthesizer = anomaly_and_synthesis.ProposalSynthesizer(tmp_path, ops_dir=ops_dir)
    proposal_path = synthesizer.synthesize(
        "retry_spike",
        detected,
        recommendation="Add bounded backoff for retry_spike.",
    )
    assert proposal_path.is_file()
    proposal_data = json.loads(proposal_path.read_text(encoding="utf-8"))
    assert proposal_data["advisory_only"] is True
    assert proposal_data["auto_commit"] is False

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.anomaly_and_synthesis",
        surface="post_tool_use",
        event_name="rsi.anomaly_synthesis.proposal_emitted",
    )


def test_autopr_gate_overlay_and_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    gate = autopr.evaluate_tier2_autopr_gate(
        ["fractalpus/rsi/sample_helper.py"],
        diff_text="+def helper():\n+    return 1\n",
        ci_passed=True,
        eval_firewall_passed=True,
        mutation_id="mut-wn1-03",
        repo_root=tmp_path,
        ops_dir=ops_dir,
    )
    assert isinstance(gate, dict)
    assert "allowed" in gate

    overlay = autopr.activate_tier1_overlay(
        ops_dir,
        "ov-wn1-03",
        "prompt_tuning",
        {"hint": "be concise"},
        repo_root=tmp_path,
        target_paths=["fractalpus/rsi/sample_helper.py"],
    )
    assert overlay["mutation_id"] == "ov-wn1-03"

    packet = autopr.prepare_tier2_autopr_packet(
        "mut-wn1-03",
        ["fractalpus/rsi/sample_helper.py"],
        diff_text="+def helper():\n+    return 1\n",
        gate_result=gate,
    )
    assert packet["mutation_id"] == "mut-wn1-03"

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.autopr",
        surface="pre_tool_use",
        event_name="rsi.autopr.tier2_gate_evaluated",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.autopr",
        surface="pre_tool_use",
        event_name="rsi.autopr.tier1_overlay_activated",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.autopr",
        surface="pre_tool_use",
        event_name="rsi.autopr.tier2_packet_prepared",
    )


def test_capability_proof_issue_and_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    source = (
        "# EVOLVE-BLOCK-START\n"
        "def compute_score(x: float) -> float:\n"
        "    return max(0.0, min(1.0, x))\n"
        "# EVOLVE-BLOCK-END\n"
    )
    cert = capability_proof.issue_capability_certificate(source, target="policy_score")
    assert cert.verified is True

    ok, verified_cert, reasons = capability_proof.verify_capability_certificate(
        source, cert, target="policy_score"
    )
    assert ok is True
    assert verified_cert.verified is True
    assert reasons == []

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.capability_proof",
        surface="pre_tool_use",
        event_name="capability_certificate_verified",
    )


def test_causal_memory_compaction_and_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    old_node = causal_memory.CausalNode(
        node_id="scar-old",
        kind="scar",
        claim="old expired failure",
        file_scope=("fractalpus/rsi/*.py",),
        valid_from_utc="2020-01-01T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2020-01-01T00:00:00Z",
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=7,
        recurrence_count=1,
        causal_parent_ids=(),
        receipt_sha256="abc123",
    )
    fresh_node = causal_memory.CausalNode(
        node_id="scar-fresh",
        kind="scar",
        claim="active rsi failure",
        file_scope=("fractalpus/rsi/*.py",),
        valid_from_utc="2026-12-20T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-12-20T00:00:00Z",
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=30,
        recurrence_count=1,
        causal_parent_ids=(),
        receipt_sha256="def456",
    )
    mem_path = ops_dir / "causal_memory.jsonl"
    mem_path.write_text(
        json.dumps(old_node.to_dict()) + "\n" + json.dumps(fresh_node.to_dict()) + "\n",
        encoding="utf-8",
    )
    graph = causal_memory.BiTemporalCausalGraph(ops_dir)
    report = graph.compact_active_forgetting(as_of_utc="2026-12-27T00:00:00Z")
    assert report.expired_pruned >= 1
    assert report.active_after >= 1

    active = causal_memory.query_active_scars(
        ops_dir,
        file_globs=["fractalpus/rsi/loop.py"],
        as_of_valid="2026-12-27T00:00:00Z",
    )
    assert any(n.node_id == "scar-fresh" for n in active)

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.causal_memory",
        surface="session_start",
        event_name="causal_memory.autophagy_compaction_applied",
    )


# ---------------------------------------------------------------------------
# 2. Closed-Loop Operational RSI Consumers
# ---------------------------------------------------------------------------


def test_events_fresh_effective_and_duplicate_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    first = rsi_events.emit_event(
        ops_dir,
        "rsi.test.event",
        source="unit_test",
        payload={"ok": True},
        idempotency_key="idem-001",
    )
    second = rsi_events.emit_event(
        ops_dir,
        "rsi.test.event",
        source="unit_test",
        payload={"ok": True},
        idempotency_key="idem-001",
    )
    assert first["event_id"] == second["event_id"]
    stored = rsi_events.read_events(ops_dir, event_filter="rsi.test.event")
    assert len(stored) == 1

    events = read_ledger_events(ops_dir=ops_dir)
    pairs = _matching_pairs(
        events,
        organ="fractalpus.rsi.events",
        surface="post_tool_use",
        event_name="rsi.events.structured_event_emitted",
    )
    assert len(pairs) == 1
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.events",
        surface="post_tool_use",
        event_name="rsi.events.structured_event_emitted",
    )


def test_consult_context_and_enrich_launch_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "graveyard.jsonl").write_text(
        json.dumps(
            {
                "id": "scar-1",
                "status": "active",
                "globs": ["fractalpus/rsi/*.py"],
                "summary": "Avoid bare except blocks in RSI.",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ctx = consult.consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="w2",
        level="L2",
        role="coord",
        owned_globs=["fractalpus/rsi/*.py"],
        tags=["rsi"],
        brief_text="Fix RSI wiring",
        wave_id="wn1-03",
        use_cache=False,
    )
    assert isinstance(ctx, dict)

    enriched = consult.enrich_launch_brief(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="w2",
        level="L2",
        role="coord",
        owned_globs=["fractalpus/rsi/*.py"],
        tags=["rsi"],
        brief_text="Fix RSI wiring",
        wave_id="wn1-03",
    )
    assert "Fix RSI wiring" in enriched

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.consult",
        surface="session_start",
        event_name="rsi.consult.context_enriched",
    )


def test_harvest_wave_live_effective_and_dry_run_no_live_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "routing_ledger.jsonl").write_text(
        json.dumps({"route": "l2", "status": "ok"}) + "\n", encoding="utf-8"
    )

    dry_snap = harvest.harvest_wave(ops_dir, wave_id="wn1-03-dry", dry_run=True)
    assert dry_snap["dry_run"] is True
    assert dry_snap["deltas"]["total_new_lines"] >= 1
    assert read_ledger_events(ops_dir=ops_dir) == []

    live_snap = harvest.harvest_wave(ops_dir, wave_id="wn1-03-live", dry_run=False)
    assert live_snap["deltas"]["total_new_lines"] >= 1

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.harvest",
        surface="stop",
        event_name="rsi.harvest.wave_snapshot_harvested",
    )


def test_telemetry_miner_mines_populated_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    run_dir = tmp_path / "runs" / "run-001"
    run_dir.mkdir(parents=True)
    (run_dir / "DONE.json").write_text(
        json.dumps(
            {
                "run_id": "run-001",
                "task_id": "task-1",
                "status": "done",
                "retries": 2,
                "steps": 12,
                "ci_status": "passed",
            }
        ),
        encoding="utf-8",
    )

    miner = telemetry_miner.TelemetryMiner(repo_root=tmp_path)
    bundle = miner.mine_run_dirs([run_dir])
    assert len(bundle.records) >= 1

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.telemetry_miner",
        surface="stop",
        event_name="rsi.telemetry_miner.bottlenecks_mined",
    )


def test_scar_compiler_compile_and_evaluate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    rules_path = ops_dir / "rsi" / "compiled_scar_rules.json"
    graveyard_path = ops_dir / "graveyard.jsonl"
    tablets_path = ops_dir / "rsi" / "compiled_arrival_tablets.json"

    findings = [
        {
            "severity": "P1",
            "title": "Avoid subprocess shell=True",
            "reason": "Calling subprocess.run with shell=True risks command injection.",
            "counterexample": "subprocess.run('echo hi', shell=True)",
            "affected_paths": ["scripts/sample.py"],
            "language": "python",
            "source_pr": "#101",
        }
    ]
    compiled = scar_compiler.compile_scars_from_findings(
        findings,
        repo_root=tmp_path,
        source_pr="#101",
        wave_id="wn1-03",
        rules_path=rules_path,
        graveyard_path=graveyard_path,
        tablets_path=tablets_path,
    )
    assert isinstance(compiled, dict)

    eval_res = scar_compiler.evaluate_compiled_scar_rules(
        ["scripts/sample.py"],
        repo_root=tmp_path,
        rules_path=rules_path,
        diff_texts={"scripts/sample.py": "import subprocess\nsubprocess.run('ls', shell=True)\n"},
    )
    assert isinstance(eval_res, dict)

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.scar_compiler",
        surface="post_tool_use",
        event_name="rsi.scar_compiler.scars_compiled",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.scar_compiler",
        surface="post_tool_use",
        event_name="rsi.scar_compiler.rules_evaluated",
    )


def test_wave_scorecard_compute_and_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    ledger_sample = [
        {
            "capability_id": "sample.organ",
            "event_type": "invoked",
            "state": "invoked",
            "provenance": "live_execution",
            "wave_id": "w-current",
        },
        {
            "capability_id": "sample.organ",
            "event_type": "effective",
            "state": "effective",
            "provenance": "live_execution",
            "wave_id": "w-current",
            "detail": {"saved_ms": 25.0},
        },
    ]

    computed = wave_scorecard.compute_wave_scorecard(
        tmp_path,
        wave_id="w-current",
        ops_dir=ops_dir,
        ledger_events=ledger_sample,
        emit_ledger=True,
    )
    assert computed["live_effective_organs_count"] >= 1

    recorded, hist_path, latest_path = wave_scorecard.record_wave_scorecard(
        tmp_path,
        wave_id="w-current",
        ops_dir=ops_dir,
        ledger_events=ledger_sample,
    )
    assert recorded["wave_id"] == "w-current"
    assert hist_path.is_file()
    assert latest_path.is_file()

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.wave_scorecard",
        surface="stop",
        event_name="rsi.wave_scorecard.recorded",
    )


def test_retire_audit_live_effective_and_dry_run_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "graveyard.jsonl").write_text(
        json.dumps({"id": "gy-expired", "status": "active", "expiry": "2020-01-01"}) + "\n",
        encoding="utf-8",
    )

    dry_res = retire.audit_retirements(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        dry_run=True,
        now_utc="2026-12-27T00:00:00Z",
    )
    assert dry_res["dry_run"] is True
    dry_events = read_ledger_events(ops_dir=ops_dir)
    _assert_has_invoked(
        dry_events,
        organ="fractalpus.rsi.retire",
        surface="stop",
        event_name="rsi.retire.audit_completed",
        provenance="dry_run",
    )
    assert not _matching_pairs(
        dry_events,
        organ="fractalpus.rsi.retire",
        surface="stop",
        event_name="rsi.retire.audit_completed",
        provenance="live_execution",
    )

    live_res = retire.audit_retirements(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        dry_run=False,
        now_utc="2026-12-27T00:00:00Z",
    )
    assert live_res["expired_count"] >= 1
    assert len(live_res["candidates"]) >= 1
    all_events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        all_events,
        organ="fractalpus.rsi.retire",
        surface="stop",
        event_name="rsi.retire.audit_completed",
    )


def test_immutable_rails_assert_and_self_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    immutable_rails.assert_mutation_allowed(
        ["scripts/benign_helper.py"],
        diff_text="+x = 1\n",
        repo_root=tmp_path,
        ops_dir=ops_dir,
    )
    self_check = immutable_rails.run_self_check()
    assert self_check.get("ok") is True

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.immutable_rails",
        surface="pre_tool_use",
        event_name="rsi.immutable_rails.guard_evaluated",
    )


def test_lineage_record_and_auto_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    entry = lineage.record_lineage_entry(
        ops_dir,
        {
            "mutation_id": "mut-wn1-03",
            "parent_id": None,
            "surface": "routing",
            "status": "evaluated",
        },
    )
    assert entry["mutation_id"] == "mut-wn1-03"
    assert (ops_dir / "rsi" / "lineage.jsonl").is_file()

    prune_res = lineage.run_auto_prune(
        {
            "rule-expired": {
                "rule_id": "rule-expired",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "invoked": 3,
                "reason": "old rule",
            },
            "rule-fresh": {
                "rule_id": "rule-fresh",
                "expiry_utc": "2030-01-01T00:00:00Z",
                "invoked": 2,
                "reason": "active rule",
            },
        },
        now_utc="2026-12-27T00:00:00Z",
        state_dir=ops_dir / "rsi",
    )
    assert "rule-fresh" in prune_res["kept"]

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.lineage",
        surface="stop",
        event_name="rsi.lineage.state_updated",
    )


def test_ephemeral_promoter_detect_and_propose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    helper_content = "def normalize_name(name: str) -> str:\n    return name.strip().lower()\n"
    content_sha = hashlib.sha256(helper_content.encode("utf-8")).hexdigest()

    for idx in (1, 2):
        ephemeral_promoter.record_helper_receipt(
            ops_dir,
            ephemeral_promoter.EphemeralHelperReceipt(
                helper_path="scratch/normalize_name.py",
                content_sha256=content_sha,
                task_id=f"task-{idx}",
                repo_id="repo-a",
                exit_code=0,
                stdout_digest=f"out-{idx}",
                ts_utc="2026-12-27T00:00:00Z",
            ),
        )

    detected = ephemeral_promoter.detect_promotable_helpers(ops_dir, min_disjoint_tasks=2)
    assert len(detected) == 1

    proposed = ephemeral_promoter.propose_helper_promotion(
        ops_dir,
        content_sha,
        helper_content=helper_content,
        repo_root=tmp_path,
        min_disjoint_tasks=2,
    )
    assert proposed["eligible"] is True
    assert proposed["proposed"] is True

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.ephemeral_promoter",
        surface="stop",
        event_name="rsi.ephemeral_promoter.promotion_evaluated",
    )


def test_reflective_mutator_gepa_reflect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    base = reflective_mutator.ReflectiveCandidate(
        candidate_id="base-1",
        parent_ids=(),
        target_path="pcp/roles/worker.md",
        content="# Worker Role\nComplete assigned tasks accurately.\n",
        metrics={"verified_pass_rate": 0.5, "coordinator_steps": 10.0},
        diff_text="",
        rationale="baseline",
        mast_codes=(),
    )
    reflected = reflective_mutator.gepa_reflect(
        [{"mast_code": "wasted_retry", "summary": "Retried identical failing command."}],
        base,
        no_jev=True,
        ops_dir=ops_dir,
        repo_root=tmp_path,
    )
    assert reflected.candidate_id != base.candidate_id

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.reflective_mutator",
        surface="post_tool_use",
        event_name="rsi.reflective_mutator.candidate_synthesized",
    )


def test_experiment_anytime_and_paired_blind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    state_dir = ops_dir / "rsi"

    anytime = experiment.AnytimeScientist(
        config=experiment.AnytimeConfig(alpha=0.05, min_ess=10.0, value_bounds=(-2.0, 2.0)),
        state_dir=state_dir,
    )
    stream_receipt = anytime.evaluate_stream(
        "hyp-stream-1",
        [1.0] * 30,
        ess=50.0,
        clipping_rate=0.0,
        dry_run=False,
    )
    assert stream_receipt.steps_executed >= 1

    sci = experiment.ExperimentScientist(
        anytime_config=experiment.AnytimeConfig(alpha=0.05, min_ess=10.0, value_bounds=(-2.0, 2.0)),
        state_dir=state_dir,
    )
    hyp = experiment.PreRegisteredHypothesis(
        hypothesis_id="hyp-paired-1",
        title="Candidate improves task score",
        null_hypothesis="Candidate does not improve score over baseline.",
        alternative_hypothesis="Candidate improves score over baseline.",
        alpha=0.05,
    )
    paired_receipt = sci.evaluate_paired_blind(
        hyp,
        baseline=[0.1] * 20,
        candidate=[0.9] * 20,
        scorer=lambda x: float(x),
    )
    assert paired_receipt.num_pairs == 20

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.experiment",
        surface="stop",
        event_name="rsi.experiment.hypothesis_evaluated",
    )


def test_policy_mutator_mutate_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    mutator = policy_mutator.PolicyMutator()
    baseline = mutator.default_baselines()[policy_mutator.PolicySurface.WATCH_BACKOFF]
    mutants = mutator.mutate(baseline, seed=7, step=1)
    assert len(mutants) >= 1

    trace = {
        "context": {"elapsed_s": 10.0, "stall_count": 2, "attempt": 1},
        "action": "wait",
        "reward": 0.8,
        "propensity": 0.5,
    }
    outcome = policy_mutator.replay_policy_on_trace(mutants[0], trace, ops_dir=ops_dir)
    assert outcome is not None

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.policy_mutator",
        surface="post_tool_use",
        event_name="rsi.policy_mutator.policy_evaluated",
    )


def test_pareto_evolver_harvest_and_firewall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "cognitive_traces.jsonl").write_text(
        json.dumps({"trace_id": "t-1", "status": "ok"}) + "\n", encoding="utf-8"
    )
    bundle = pareto_evolver.harvest_execution_traces(tmp_path, ops_dir=ops_dir)
    assert bundle.trace_count >= 1

    fw = pareto_evolver.enforce_mutation_firewall(
        "pcp/roles/worker.md",
        before_text="# Worker\nOld guidance.\n",
        after_text="# Worker\nClear concise guidance.\n",
        repo_root=tmp_path,
        ops_dir=ops_dir,
    )
    assert fw.allowed is True

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.pareto_evolver",
        surface="stop",
        event_name="rsi.pareto_evolver.proposal_evaluated",
    )


def test_loop_meta_rsi_run_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    cfg = loop.MetaRSIConfig(
        cycle_id="cycle-wn1-03",
        alpha=0.05,
        min_ess=5.0,
        value_bounds=(-2.0, 2.0),
        forge_generations=1,
        forge_population_size=2,
        no_jev=True,
    )
    rsi_loop = loop.MetaRSILoop(
        baseline_policy={"retry_limit": 2, "backoff_s": 5.0},
        config=cfg,
        ops_dir=ops_dir,
    )
    report = rsi_loop.run_cycle(
        telemetry_records=[
            {"trace_id": "t1", "status": "ok", "retries": 2, "duration_s": 3.0},
            {"trace_id": "t2", "status": "ok", "retries": 1, "duration_s": 2.0},
        ],
        baseline_score=0.5,
        observations=[1.0] * 25,
        target_paths=["fractalpus/rsi/sample_policy.py"],
        diff_text="+retry_limit = 3\n",
        dry_run=False,
    )
    assert report.cycle_id == "cycle-wn1-03"

    events = read_ledger_events(ops_dir=ops_dir)
    inv_row = _assert_has_invoked(
        events,
        organ="fractalpus.rsi.loop",
        surface="stop",
        event_name="rsi.loop.cycle_completed",
        provenance="live_execution",
    )
    assert report.lane_a_backend == "AnchoredCoevolutionForge"
    assert report.lane_b_backend == "run_calibrated_mega_m_benchmark"
    assert report.lane_b_score > 0.0
    assert report.rollback_trigger is False
    expected_oracle_sha = sha256_canonical(
        {"oracle_id": "cycle-wn1-03-anchor", "seed": cfg.seed}
    )
    assert report.oracle_sha256 == expected_oracle_sha
    assert report.oracle_sha256 != report.baseline_sha256
    assert report.oracle_sha256 != report.candidate_sha256
    # Because scientist_verdict is INCONCLUSIVE, loop.run_cycle truthfully
    # records INVOKED rather than inflating credit to EFFECTIVE.
    assert report.scientist_verdict == "INCONCLUSIVE"
    assert inv_row["detail"]["decision_effect_state"] == "INVOKED"
    assert not _matching_pairs(
        events,
        organ="fractalpus.rsi.loop",
        surface="stop",
        event_name="rsi.loop.cycle_completed",
        provenance="live_execution",
    )


def test_loop_no_jev_default_false_and_real_harvested_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    assert loop.MetaRSIConfig().no_jev is False

    (ops_dir / "routing_ledger.jsonl").write_text(
        json.dumps({"route": "l2", "status": "ok"}) + "\n", encoding="utf-8"
    )
    (ops_dir / "cognitive_traces.jsonl").write_text(
        json.dumps({"trace_id": "t-err-1", "status": "error", "error": "timeout"}) + "\n",
        encoding="utf-8",
    )

    res = loop.run_cycle(ops_dir=ops_dir, repo_root=tmp_path, wave_id="w1-06-harvest")
    assert res["report"]["mined_signal_count"] >= 1
    assert res["lane_a_backend"] == "AnchoredCoevolutionForge"
    assert res["lane_b_backend"] == "run_calibrated_mega_m_benchmark"
    assert res["report"]["lane_b_score"] > 0.0
    assert res["degraded"] is False
    assert res["report"]["oracle_sha256"] != res["report"]["baseline_sha256"]


def test_loop_distinct_policies_and_oracle_digest_separation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    forge_cfg = ForgeConfig(generations=1, population_size=4, seed=42)
    pol_lo = {"max_depth": 1, "max_iterations": 1}
    pol_hi = {"max_depth": 5, "max_iterations": 96}

    # Oracle digest cannot be forged with a policy digest.
    forged_spec = AnchorOracleSpec(
        oracle_id="forge-anchor-check",
        sha256_digest=loop.compute_policy_sha256(pol_hi),
    )
    with pytest.raises(ValueError, match="sha256_digest mismatch"):
        AnchoredCoevolutionForge(forge_cfg, oracle_spec=forged_spec, policy=pol_hi)

    # Distinct policies share identical oracle_sha256, record distinct policy_sha256,
    # and produce genuinely distinguishable holdout pass rates on depth-2 tasks.
    f_lo = AnchoredCoevolutionForge(forge_cfg, policy=pol_lo)
    f_hi = AnchoredCoevolutionForge(forge_cfg, policy=pol_hi)
    assert f_lo.oracle_spec.sha256_digest == f_hi.oracle_spec.sha256_digest
    assert f_lo.policy_sha256 != f_hi.policy_sha256

    f_lo._forge._difficulty = 2
    f_hi._forge._difficulty = 2
    tasks = f_lo._forge._build_tasks(100, 12, record_seen=False)
    out_lo = f_lo.evaluate_holdout(tasks)
    out_hi = f_hi.evaluate_holdout(tasks)
    assert sum(out_hi) > sum(out_lo)

    # Two MetaRSILoop runs with distinct baseline_policy dicts produce distinct
    # baseline/candidate/provenance digests while sharing the exact same oracle_sha256.
    cfg = loop.MetaRSIConfig(
        cycle_id="cycle-policy-sep",
        forge_generations=1,
        forge_population_size=2,
        seed=42,
    )
    loop_a = loop.MetaRSILoop(baseline_policy=pol_lo, config=cfg, ops_dir=ops_dir)
    loop_b = loop.MetaRSILoop(baseline_policy=pol_hi, config=cfg, ops_dir=ops_dir)
    rep_a = loop_a.run_cycle(telemetry_records=[], dry_run=True)
    rep_b = loop_b.run_cycle(telemetry_records=[], dry_run=True)

    assert rep_a.oracle_sha256 == rep_b.oracle_sha256
    assert rep_a.baseline_sha256 != rep_b.baseline_sha256
    assert rep_a.candidate_sha256 != rep_b.candidate_sha256
    assert rep_a.provenance_sha256 != rep_b.provenance_sha256


def test_loop_lane_b_aligns_with_calibrated_mega_m_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    fake_report = CalibratedMegaMReport(
        mode="deterministic_calibrated",
        honesty_label="unit_verified",
        n_tasks=40,
        baseline_solve_rate=0.5,
        stigmergic_solve_rate=0.725,
        calibration_in_band=True,
        baseline_mean_cost=500.0,
        stigmergic_mean_cost=425.0,
        cost_reduction=0.15,
        cost_p_value=0.01,
        mcnemar_accuracy_p=0.5,
        accuracy_preserved=True,
        verdict="MEASURED_BENEFIT",
        trace_jit_hits=10,
        profiler_budget_blocks=2,
    )
    monkeypatch.setattr(loop, "run_calibrated_mega_m_benchmark", lambda _cfg: fake_report)

    rsi_loop = loop.MetaRSILoop(config=loop.MetaRSIConfig(cycle_id="lane-b-align"), ops_dir=ops_dir)
    assert rsi_loop._run_lane_b({}) == (
        "run_calibrated_mega_m_benchmark",
        0.725,
        "MEASURED_BENEFIT",
        True,
    )


def test_loop_run_cycle_reports_degraded_backend_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(loop, "AnchoredCoevolutionForge", _boom)

    res = loop.run_cycle(ops_dir=ops_dir, repo_root=tmp_path, wave_id="w1-06-err")
    assert res["degraded"] is True
    assert res["lane_a_backend"] == "AnchoredCoevolutionForgeError"
    assert res["status"] == "degraded_backend_error"

    events = read_ledger_events(ops_dir=ops_dir)
    inv_row = _assert_has_invoked(
        events,
        organ="fractalpus.rsi.loop",
        surface="stop",
        event_name="rsi.loop.cycle_completed",
        provenance="live_execution",
    )
    assert inv_row["detail"]["decision_effect_state"] == "INVOKED"
    assert not _matching_pairs(
        events,
        organ="fractalpus.rsi.loop",
        surface="stop",
        event_name="rsi.loop.cycle_completed",
        provenance="live_execution",
    )


def test_daemon_shadow_rsi_run_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    records = [
        telemetry_miner.SanitizedTraceRecord(
            trace_id=f"run-{i:02d}",
            wave="wn1-03",
            level="L2",
            role="worker",
            model_tier="worker",
            steps=5 + i,
            ops_steps=2,
            strategy_steps=3,
            compactions=0,
            ci_passed=1,
            ci_failed=0,
            duration_s=10.0 + i,
            status="done",
            pr_merged=True,
            mast_tags=(telemetry_miner.MASTTag.WASTED_RETRY,),
            stall_seconds=1.0,
            retry_count=1 + (i % 3),
            gear="standard",
            budget_utilization=0.4,
        )
        for i in range(10)
    ]
    bundle = telemetry_miner.TraceBundle(
        bundle_id="bundle-wn1-03",
        source_run_ids=tuple(r.trace_id for r in records),
        records=tuple(records),
        bottlenecks=(),
        created_utc="2026-12-27T00:00:00Z",
    )
    shadow = daemon.ShadowRSIDaemon(repo_root=tmp_path)
    report = shadow.run_cycle(
        bundle,
        generations=1,
        seed=42,
        output_dir=ops_dir / "rsi" / "shadow_out",
        archive_path=ops_dir / "rsi" / "map_elites.json",
        dry_run=False,
    )
    assert report.record_count >= 1

    events = read_ledger_events(ops_dir=ops_dir)
    inv_row = _assert_has_invoked(
        events,
        organ="fractalpus.rsi.daemon",
        surface="stop",
        event_name="rsi.daemon.shadow_cycle_completed",
        provenance="live_execution",
    )
    # The 10-trace single-generation fixture yields inconclusive e-values
    # (promoted_count == 0 and rejected_count == 0), so daemon.run_cycle
    # truthfully emits INVOKED without claiming EFFECTIVE credit.
    assert report.promoted_count == 0
    assert report.rejected_count == 0
    assert report.inconclusive_count >= 1
    assert inv_row["detail"]["decision_effect_state"] == "INVOKED"
    assert not _matching_pairs(
        events,
        organ="fractalpus.rsi.daemon",
        surface="stop",
        event_name="rsi.daemon.shadow_cycle_completed",
        provenance="live_execution",
    )


def test_cli_organs_and_harvest_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    (ops_dir / "routing_ledger.jsonl").write_text(
        json.dumps({"route": "l2", "ok": True}) + "\n", encoding="utf-8"
    )

    rc_organs = cli.main(
        ["organs", "--ops-dir", str(ops_dir), "--repo-root", str(tmp_path), "--json"]
    )
    assert rc_organs == 0
    organs_out = json.loads(capsys.readouterr().out)
    assert isinstance(organs_out, dict)

    rc_harvest = cli.main(
        ["harvest", "--ops-dir", str(ops_dir), "--wave-id", "wn1-03-cli"]
    )
    assert rc_harvest == 0

    events = read_ledger_events(ops_dir=ops_dir)
    _assert_has_invoked(
        events,
        organ="fractalpus.rsi.cli",
        surface="cli",
        event_name="rsi.cli.command_executed",
        provenance="live_execution",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.cli",
        surface="cli",
        event_name="rsi.cli.command_executed",
    )
    _assert_paired_effective(
        events,
        organ="fractalpus.rsi.harvest",
        surface="stop",
        event_name="rsi.harvest.wave_snapshot_harvested",
    )


# ---------------------------------------------------------------------------
# 3. Pillar-4 Invariant: invoked == 0 -> UNREALIZED_POTENTIAL (never pruned)
# ---------------------------------------------------------------------------


def test_pillar4_unrealized_potential_never_autophagy_due_or_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)

    record_organ_activation(
        "organ.dormant.potential",
        phase="discovery",
        event_type="available",
        invoked=False,
        effective=False,
        provenance="live_execution",
        ops_dir=ops_dir,
    )
    ledger_rows = read_ledger_events(ops_dir=ops_dir)
    prev_scorecard = {
        "wave_id": "wave-prev",
        "live_effective_organs_count": 0,
        "unrealized_potential": ["organ.dormant.potential"],
    }
    scorecard = wave_scorecard.compute_wave_scorecard(
        tmp_path,
        wave_id="wave-next",
        ops_dir=ops_dir,
        ledger_events=ledger_rows,
        prev_scorecard=prev_scorecard,
    )
    assert "organ.dormant.potential" in scorecard["unrealized_potential"]
    assert "organ.dormant.potential" not in scorecard["autophagy_due"]

    prune_res = lineage.run_auto_prune(
        {
            "rule-dormant": {
                "rule_id": "rule-dormant",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "invoked": 0,
                "reason": "never invoked yet",
            }
        },
        now_utc="2026-12-27T00:00:00Z",
        state_dir=ops_dir / "rsi",
    )
    assert "rule-dormant" in prune_res["kept"]
    assert any(
        item.get("rule_id") == "rule-dormant"
        and item.get("classification") == "UNREALIZED_POTENTIAL"
        for item in prune_res.get("unrealized_potential", [])
    )


# ---------------------------------------------------------------------------
# 4. Astra Pass-1 P1 Regression Tests
# ---------------------------------------------------------------------------


def test_p1_1_loop_run_cycle_dry_run_emits_zero_ledger_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    result = loop.run_cycle(ops_dir=ops_dir, repo_root=tmp_path, wave_id="w-p1-1", dry_run=True)
    assert isinstance(result, dict)
    assert result.get("status") == "dry_run"
    assert read_ledger_events(ops_dir=ops_dir) == []


def test_p1_2_daemon_shadow_run_cycle_dry_run_emits_zero_ledger_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    records = [
        telemetry_miner.SanitizedTraceRecord(
            trace_id=f"dry-run-{i:02d}",
            wave="wn1-03",
            level="L2",
            role="worker",
            model_tier="worker",
            steps=4 + i,
            ops_steps=1,
            strategy_steps=3,
            compactions=0,
            ci_passed=1,
            ci_failed=0,
            duration_s=5.0 + i,
            status="done",
            pr_merged=True,
            mast_tags=(telemetry_miner.MASTTag.WASTED_RETRY,),
            stall_seconds=0.5,
            retry_count=1,
            gear="standard",
            budget_utilization=0.2,
        )
        for i in range(6)
    ]
    bundle = telemetry_miner.TraceBundle(
        bundle_id="bundle-p1-2-dry",
        source_run_ids=tuple(r.trace_id for r in records),
        records=tuple(records),
        bottlenecks=(),
        created_utc="2026-12-27T00:00:00Z",
    )
    out_dir = ops_dir / "rsi" / "shadow_dry_out"
    shadow = daemon.ShadowRSIDaemon(repo_root=tmp_path)
    report = shadow.run_cycle(
        bundle,
        generations=1,
        seed=42,
        output_dir=out_dir,
        archive_path=ops_dir / "rsi" / "map_elites_dry.json",
        dry_run=True,
    )
    assert report.record_count == len(records)
    assert read_ledger_events(ops_dir=ops_dir) == []
    assert read_ledger_events(ops_dir=out_dir) == []


def test_p1_3_cli_organs_emits_zero_nested_ledger_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    rc = cli.main(
        ["organs", "--ops-dir", str(ops_dir), "--repo-root", str(tmp_path), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)

    events = read_ledger_events(ops_dir=ops_dir)
    nested_organs = {
        row.get("organ_id")
        for row in events
        if row.get("organ_id") != "fractalpus.rsi.cli"
    }
    assert nested_organs == set(), f"Unexpected nested ledger rows: {sorted(nested_organs)}"


def test_p1_4_explicit_ops_dir_beats_env_in_harvest_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_a = tmp_path / "ops_a"
    ops_b = tmp_path / "ops_b"
    ops_a.mkdir(parents=True, exist_ok=True)
    ops_b.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_a))

    (ops_b / "routing_ledger.jsonl").write_text(
        json.dumps({"route": "l2", "status": "ok"}) + "\n", encoding="utf-8"
    )
    snap = harvest.harvest_wave(ops_b, wave_id="w-p1-4", dry_run=False)
    assert snap["deltas"]["total_new_lines"] >= 1

    assert read_ledger_events(ops_dir=ops_a) == []
    events_b = read_ledger_events(ops_dir=ops_b)
    _assert_paired_effective(
        events_b,
        organ="fractalpus.rsi.harvest",
        surface="stop",
        event_name="rsi.harvest.wave_snapshot_harvested",
    )


def test_p1_5_lineage_auto_prune_dry_run_and_zero_pruned_crash_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    state_dir = ops_dir / "rsi"

    dry_res = lineage.run_auto_prune({}, dry_run=True, state_dir=state_dir)
    assert dry_res["dry_run"] is True
    assert dry_res["receipt_count"] == 0
    assert read_ledger_events(ops_dir=ops_dir) == []

    live_res = lineage.run_auto_prune({}, dry_run=False, state_dir=state_dir)
    assert live_res["receipt_count"] == 0
    events = read_ledger_events(ops_dir=ops_dir)
    inv_row = _assert_has_invoked(
        events,
        organ="fractalpus.rsi.lineage",
        surface="stop",
        event_name="rsi.lineage.state_updated",
        provenance="live_execution",
    )
    assert inv_row["detail"]["decision_effect"]["crash_count"] == 0
    assert inv_row["detail"]["decision_effect_state"] == "INVOKED"
    assert not _matching_pairs(
        events,
        organ="fractalpus.rsi.lineage",
        surface="stop",
        event_name="rsi.lineage.state_updated",
        provenance="live_execution",
    )


def test_p1_6_compute_wave_scorecard_empty_wave_is_side_effect_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = _setup_ops(tmp_path, monkeypatch)
    first = wave_scorecard.compute_wave_scorecard(
        tmp_path, wave_id="w-p1-6-empty", ops_dir=ops_dir
    )
    second = wave_scorecard.compute_wave_scorecard(
        tmp_path, wave_id="w-p1-6-empty", ops_dir=ops_dir
    )
    assert first["live_invoked_organs_count"] == 0
    assert second["live_invoked_organs_count"] == 0
    assert read_ledger_events(ops_dir=ops_dir) == []
