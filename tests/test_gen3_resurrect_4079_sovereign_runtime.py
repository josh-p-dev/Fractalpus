"""Behavioral tests for Sovereign Executive Runtime, Circuit-Breaker Failover,
Checksummed Mission Handoff, and Secret-Redacted Harness Telemetry (#4079 / #4124).
"""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.sovereign import (
    AntigravityBusSubstrate,
    ChecksummedMissionHandoff,
    CircuitBreakerPolicy,
    ClaudeCodeSubstrate,
    CodexCliSubstrate,
    ExecutiveDispatchReceipt,
    ExecutiveDispatchRequest,
    HarnessTelemetryEvent,
    HarnessTelemetryLogger,
    OpenRouterFloorSubstrate,
    REDACTED_SECRET_TOKEN,
    SovereignExecutiveRuntime,
    SovereignStandaloneSubstrate,
    SubstrateExecutionResult,
    SubstrateRuntimeAdapter,
    build_checksummed_handoff,
    check_cross_harness_equivalence,
    read_and_verify_handoff,
    verify_handoff_checksum,
    write_handoff_packet,
)


def _make_request(repo_root: Path) -> ExecutiveDispatchRequest:
    return ExecutiveDispatchRequest(
        role="L2-builder",
        prompt="Verify sovereign executive dispatch",
        repo_root=str(repo_root),
        worktree_path=str(repo_root),
        goal_mode=True,
    )


def _write_sample_mission(repo_root: Path) -> Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    mission_path = ops_dir / "MISSION.json"
    mission_path.write_text(
        json.dumps(
            {
                "project": "Fractalpus",
                "revision": 42,
                "goal_mode": True,
                "stop_condition": "All sovereign runtime PRs green and merged",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return mission_path


def test_all_five_adapters_conform_to_protocol_and_produce_receipts(tmp_path: Path) -> None:
    req = _make_request(tmp_path)
    adapters: list[SubstrateRuntimeAdapter] = [
        AntigravityBusSubstrate(),
        CodexCliSubstrate(),
        OpenRouterFloorSubstrate(key_file=tmp_path / "missing_key"),
        ClaudeCodeSubstrate(),
        SovereignStandaloneSubstrate(),
    ]

    for adapter in adapters:
        assert isinstance(adapter, SubstrateRuntimeAdapter)
        health = adapter.probe_health(repo_root=tmp_path, env={})
        assert health.substrate_id == adapter.substrate_id
        assert health.pricing_tier == adapter.pricing_tier
        assert health.checked_at_utc

        res = adapter.execute(req, dry_run=True, env={})
        assert res.ok is True
        assert res.substrate_id == adapter.substrate_id
        assert isinstance(res.dispatch_receipt, ExecutiveDispatchReceipt)
        assert len(res.dispatch_receipt.argv) > 0
        assert res.dispatch_receipt.mission_handoff_path.endswith("MISSION.json")


def test_default_runtime_probe_and_snapshot_status(tmp_path: Path) -> None:
    telemetry_path = tmp_path / ".ops" / "runtime" / "harness_telemetry.jsonl"
    runtime = SovereignExecutiveRuntime.default_runtime(
        repo_root=tmp_path,
        telemetry_path=telemetry_path,
    )
    snapshot = runtime.snapshot_status(repo_root=tmp_path, env={})

    required_substrates = {
        "antigravity_bus",
        "codex_cli",
        "claude_code",
        "openrouter_floor",
        "sovereign_standalone",
    }
    assert required_substrates.issubset(snapshot["substrates"])
    assert snapshot["substrates"]["sovereign_standalone"]["healthy"] is True
    assert required_substrates.issubset(snapshot["circuit_breakers"])
    assert snapshot["telemetry"]["total_events"] >= 5
    assert telemetry_path.is_file()


def test_zero_downtime_failover_cascade_on_429_and_errors(tmp_path: Path) -> None:
    now = [100.0]
    telemetry_path = tmp_path / ".ops" / "runtime" / "harness_telemetry.jsonl"

    def fail_429(req, receipt, dry_run, env) -> SubstrateExecutionResult:
        return SubstrateExecutionResult(
            ok=False,
            substrate_id="antigravity_bus",
            attempted_substrates=("antigravity_bus",),
            failover_events=(),
            dispatch_receipt=receipt,
            output={},
            latency_ms=4.2,
            error="rate_limited_429",
            status_code=429,
            retry_after_seconds=45.0,
        )

    def fail_codex(req, receipt, dry_run, env) -> SubstrateExecutionResult:
        return SubstrateExecutionResult(
            ok=False,
            substrate_id="codex_cli",
            attempted_substrates=("codex_cli",),
            failover_events=(),
            dispatch_receipt=receipt,
            output={},
            latency_ms=2.1,
            error="codex_cli_offline",
            status_code=503,
        )

    runtime = SovereignExecutiveRuntime(
        adapters=(
            AntigravityBusSubstrate(executor=fail_429),
            CodexCliSubstrate(executor=fail_codex),
            OpenRouterFloorSubstrate(),
            SovereignStandaloneSubstrate(),
        ),
        policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_seconds=30.0),
        telemetry=HarnessTelemetryLogger(path=telemetry_path),
        repo_root=tmp_path,
        clock=lambda: now[0],
    )

    result = runtime.dispatch_with_failover(
        _make_request(tmp_path),
        preferred_order=("antigravity_bus", "codex_cli", "openrouter_floor", "sovereign_standalone"),
        dry_run=True,
        env={},
    )

    assert result.ok is True
    assert result.substrate_id == "openrouter_floor"
    assert result.attempted_substrates == ("antigravity_bus", "codex_cli", "openrouter_floor")
    assert len(result.failover_events) == 2
    assert result.failover_events[0]["status_code"] == 429
    assert result.failover_events[0]["retry_after_seconds"] == 45.0
    assert runtime.get_circuit_state("antigravity_bus") == "open"
    assert runtime.get_circuit_state("codex_cli") == "open"

    summary = runtime.telemetry.summarize()
    assert summary["failover_count"] == 2
    assert summary["circuit_trips"] == 2


def test_half_open_recovery_with_injectable_clock(tmp_path: Path) -> None:
    now = [1000.0]
    should_fail = [True]

    def toggle_executor(req, receipt, dry_run, env) -> SubstrateExecutionResult:
        if should_fail[0]:
            return SubstrateExecutionResult(
                ok=False,
                substrate_id="antigravity_bus",
                attempted_substrates=("antigravity_bus",),
                failover_events=(),
                dispatch_receipt=receipt,
                output={},
                latency_ms=1.5,
                error="rate_limited",
                status_code=429,
                retry_after_seconds=20.0,
            )
        return SubstrateExecutionResult(
            ok=True,
            substrate_id="antigravity_bus",
            attempted_substrates=("antigravity_bus",),
            failover_events=(),
            dispatch_receipt=receipt,
            output={"recovered": True},
            latency_ms=1.2,
        )

    runtime = SovereignExecutiveRuntime(
        adapters=(
            AntigravityBusSubstrate(executor=toggle_executor),
            SovereignStandaloneSubstrate(),
        ),
        policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_seconds=10.0),
        telemetry=HarnessTelemetryLogger(path=tmp_path / "telemetry.jsonl"),
        repo_root=tmp_path,
        clock=lambda: now[0],
    )

    # First dispatch trips antigravity_bus via 429 Retry-After=20s and falls back to standalone.
    r1 = runtime.dispatch_with_failover(_make_request(tmp_path), dry_run=True)
    assert r1.ok is True
    assert r1.substrate_id == "sovereign_standalone"
    assert runtime.get_circuit_state("antigravity_bus") == "open"

    # At +15s (< 20s Retry-After), circuit is still open and skipped immediately.
    now[0] += 15.0
    r2 = runtime.dispatch_with_failover(_make_request(tmp_path), dry_run=True)
    assert r2.ok is True
    assert r2.substrate_id == "sovereign_standalone"
    assert r2.attempted_substrates == ("sovereign_standalone",)

    # At +21s (>= 20s Retry-After), circuit transitions to half_open and recovers to closed.
    now[0] += 6.0
    assert runtime.get_circuit_state("antigravity_bus") == "half_open"
    should_fail[0] = False
    r3 = runtime.dispatch_with_failover(_make_request(tmp_path), dry_run=True)
    assert r3.ok is True
    assert r3.substrate_id == "antigravity_bus"
    assert runtime.get_circuit_state("antigravity_bus") == "closed"


def test_openrouter_floor_enforces_price_sort_and_zero_invented_caps(tmp_path: Path) -> None:
    adapter = OpenRouterFloorSubstrate(key_file=tmp_path / "no_key_file")
    assert adapter.provider_sort == "price"
    assert not hasattr(adapter, "max_tokens")
    assert not hasattr(adapter, "max_budget_usd")

    probe_missing = adapter.probe_health(repo_root=tmp_path, env={})
    assert probe_missing.healthy is False
    assert probe_missing.metadata["provider_sort"] == "price"
    assert probe_missing.metadata["uncapped"] is True

    synthetic_env_key = "test-placeholder-key-value"
    probe_env = adapter.probe_health(
        repo_root=tmp_path,
        env={"OPENROUTER_API_KEY": synthetic_env_key},
    )
    assert probe_env.healthy is True

    res = adapter.execute(_make_request(tmp_path), dry_run=False, env={})
    assert res.ok is True
    assert res.output["provider_sort"] == "price"
    assert res.output["runner_bridge"] == "HyperSquadRunner"
    assert res.dispatch_receipt is not None
    assert res.dispatch_receipt.env_overrides["FRACTALPUS_OPENROUTER_PROVIDER_SORT"] == "price"


def test_checksummed_mission_handoff_roundtrip_tamper_and_equivalence(tmp_path: Path) -> None:
    _write_sample_mission(tmp_path)

    pkt_ag = build_checksummed_handoff(
        tmp_path,
        source_substrate="antigravity_bus",
        target_substrate="codex_cli",
        active_epic=4079,
        active_issue=4124,
        branch="feat/4079-sovereign-runtime",
        owned_globs=("fractalpus/sovereign/substrate_runtime.py",),
        context_digest="abc123def456",
    )
    ok, reason = verify_handoff_checksum(pkt_ag)
    assert ok is True
    assert reason == "ok"

    handoff_file = write_handoff_packet(pkt_ag, tmp_path / ".ops" / "handoff.json")
    loaded, loaded_ok, loaded_reason = read_and_verify_handoff(handoff_file)
    assert loaded_ok is True
    assert loaded_reason == "ok"
    assert loaded == pkt_ag

    # Tampering with a single field must fail checksum verification.
    tampered_dict = loaded.to_dict()
    tampered_dict["active_issue"] = 9999
    tampered_pkt = ChecksummedMissionHandoff.from_dict(tampered_dict)
    t_ok, t_reason = verify_handoff_checksum(tampered_pkt)
    assert t_ok is False
    assert "mismatch" in t_reason

    # Cross-harness equivalence ignores substrate labels and timestamps.
    pkt_or = build_checksummed_handoff(
        tmp_path,
        source_substrate="codex_cli",
        target_substrate="openrouter_floor",
        active_epic=4079,
        active_issue=4124,
        branch="feat/4079-sovereign-runtime",
        owned_globs=("fractalpus/sovereign/substrate_runtime.py",),
        context_digest="abc123def456",
    )
    equiv, diffs = check_cross_harness_equivalence(pkt_ag, pkt_or)
    assert equiv is True
    assert diffs == []


def test_telemetry_logger_redacts_secrets_before_writing(tmp_path: Path) -> None:
    log_path = tmp_path / ".ops" / "runtime" / "harness_telemetry.jsonl"
    logger = HarnessTelemetryLogger(path=log_path)

    synthetic_or = "sk-" + "or-v1-" + "1234567890abcdef123456"
    synthetic_bearer = "Bearer " + "SyntheticTokenValue123456"
    logger.record(
        HarnessTelemetryEvent(
            event_type="dispatch_failure",
            substrate_id="openrouter_floor",
            timestamp_utc="2026-12-28T00:00:00+00:00",
            latency_ms=12.5,
            ok=False,
            reason=f"auth failed for {synthetic_or}",
            metadata={
                "api_key": "should-never-appear-raw",
                "note": f"header={synthetic_bearer}",
            },
        )
    )

    raw_disk = log_path.read_text(encoding="utf-8")
    assert synthetic_or not in raw_disk
    assert synthetic_bearer not in raw_disk
    assert "should-never-appear-raw" not in raw_disk
    assert REDACTED_SECRET_TOKEN in raw_disk

    events = logger.read_events()
    assert len(events) == 1
    assert events[0].metadata["api_key"] == REDACTED_SECRET_TOKEN
