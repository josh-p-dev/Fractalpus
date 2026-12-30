"""Behavioral tests for SmartScript circuit breakers, canary drift probing, and agentic engine integration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.intel.openrouter_client import IntelResult
from fractalpus.smartscripts.agentic.engine import (
    AgenticEngineHooks,
    SmartScriptAgenticEngine,
)
from fractalpus.smartscripts.agentic.toolsets import Toolset, ToolSpec
from fractalpus.smartscripts.breakers import (
    BREAKER_STATES,
    CircuitBreakerPolicy,
    CircuitBreakerRegistry,
    SmartScriptCircuitBreaker,
    check_g1_preflight,
    check_g4_author_loop,
    check_g6_payload_merge_gate,
    fingerprint_diff,
)
from fractalpus.smartscripts.canary import (
    CanaryDriftReceipt,
    SmartScriptCanary,
    emit_drift_receipt,
    probe_runtime_drift,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
)


class _StubOpenRouterClient:
    """Deterministic stub OpenRouter client returning scripted assistant turns."""

    def __init__(self, turns: list[dict[str, Any]]) -> None:
        self._turns = list(turns)
        self.calls: list[list[dict[str, Any]]] = []

    def has_api_key(self) -> bool:
        return True

    def _execute_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str = "stub-model",
        temperature: float = 0.0,
        tools: list[dict[str, Any]] | None = None,
        provider: dict[str, Any] | None = None,
        use_cache: bool = False,
    ) -> tuple[IntelResult, dict[str, Any]]:
        self.calls.append([dict(m) for m in messages])
        if not self._turns:
            msg: dict[str, Any] = {"role": "assistant", "content": "done"}
        else:
            msg = self._turns.pop(0)
        raw_resp = {"model": model, "choices": [{"message": msg}]}
        res = IntelResult(
            ok=True,
            text=str(msg.get("content") or ""),
            model=model,
            input_tokens=10,
            output_tokens=5,
            cache_hit=False,
        )
        return res, raw_resp


def _tool_call_turn(call_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }


def _final_answer_turn(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


# ---------------------------------------------------------------------------
# 1. Circuit-breaker state machine & backward compatibility
# ---------------------------------------------------------------------------


def test_breaker_closed_open_half_open_closed_recovery_cycle() -> None:
    assert "closed" in BREAKER_STATES
    assert "open" in BREAKER_STATES
    assert "half_open" in BREAKER_STATES
    assert "demoted" in BREAKER_STATES

    policy = CircuitBreakerPolicy(
        failure_threshold=2,
        cooldown_s=30.0,
        half_open_success_threshold=1,
        demotion_open_cycles=3,
    )
    breaker = SmartScriptCircuitBreaker("skill-recover", policy=policy)

    allowed, reason = breaker.allow_execution(now_s=100.0)
    assert allowed is True
    assert reason == "closed"

    # First failure below threshold keeps breaker closed.
    t1 = breaker.record_failure("transient_err_1", now_s=101.0)
    assert t1 is None
    assert breaker.state == "closed"

    # Second failure trips closed -> open.
    t2 = breaker.record_failure("transient_err_2", now_s=102.0)
    assert t2 is not None
    assert t2.from_state == "closed"
    assert t2.to_state == "open"
    assert breaker.state == "open"

    # During cooldown, execution is blocked.
    allowed, reason = breaker.allow_execution(now_s=120.0)
    assert allowed is False
    assert reason == "open_cooldown"

    # After cooldown elapses, execution transitions open -> half_open.
    allowed, reason = breaker.allow_execution(now_s=132.0)
    assert allowed is True
    assert reason == "half_open_probe"
    assert breaker.state == "half_open"

    # Successful half-open probe recovers half_open -> closed.
    t3 = breaker.record_success(now_s=133.0)
    assert t3 is not None
    assert t3.from_state == "half_open"
    assert t3.to_state == "closed"
    assert breaker.state == "closed"
    assert breaker.consecutive_failures == 0
    assert breaker.open_cycles == 0


def test_breaker_automatic_demotion_after_repeated_open_cycles() -> None:
    policy = CircuitBreakerPolicy(
        failure_threshold=1,
        cooldown_s=10.0,
        half_open_success_threshold=1,
        demotion_open_cycles=2,
    )
    breaker = SmartScriptCircuitBreaker("skill-flaky", policy=policy)

    # Cycle 1: closed -> open
    t_open = breaker.record_failure("timeout_1", now_s=1000.0)
    assert t_open is not None
    assert t_open.to_state == "open"
    assert breaker.open_cycles == 1

    # Cooldown elapses -> half_open
    allowed, _ = breaker.allow_execution(now_s=1015.0)
    assert allowed is True
    assert breaker.state == "half_open"

    # Failing the half_open probe hits demotion_open_cycles=2 -> demoted.
    t_demote = breaker.record_failure("timeout_2", now_s=1016.0)
    assert t_demote is not None
    assert t_demote.from_state == "half_open"
    assert t_demote.to_state == "demoted"
    assert breaker.state == "demoted"

    # Once demoted, execution is permanently blocked until manual reset.
    allowed, reason = breaker.allow_execution(now_s=5000.0)
    assert allowed is False
    assert reason == "demoted"


def test_breaker_structural_drift_immediate_demotion() -> None:
    policy = CircuitBreakerPolicy(
        failure_threshold=5,
        cooldown_s=60.0,
        demotion_open_cycles=1,
        demote_on_structural_drift=True,
    )
    breaker = SmartScriptCircuitBreaker("skill-drifted", policy=policy)

    trans = breaker.record_failure(
        "cli_drift_detected: unknown flag --legacy",
        structural_drift=True,
        now_s=2000.0,
    )
    assert trans is not None
    assert trans.from_state == "closed"
    assert trans.to_state == "demoted"
    assert trans.drift_detected is True
    assert breaker.state == "demoted"

    allowed, reason = breaker.allow_execution(now_s=2001.0)
    assert allowed is False
    assert reason == "demoted"


def test_breaker_demote_reset_snapshot_and_registry_isolation() -> None:
    registry = CircuitBreakerRegistry(
        default_policy=CircuitBreakerPolicy(failure_threshold=2, cooldown_s=15.0)
    )
    alpha = registry.get("skill-alpha")
    beta = registry.get("skill-beta")

    t_demote = alpha.demote("manual_quarantine", now_s=500.0)
    assert t_demote.to_state == "demoted"
    assert alpha.state == "demoted"
    assert beta.state == "closed"

    snap = registry.snapshot()
    assert snap["skill-alpha"]["state"] == "demoted"
    assert snap["skill-beta"]["state"] == "closed"
    assert len(snap["skill-alpha"]["transitions"]) == 1

    t_reset = alpha.reset("recompiled_v2", now_s=600.0)
    assert t_reset.from_state == "demoted"
    assert t_reset.to_state == "closed"
    assert alpha.state == "closed"
    assert alpha.consecutive_failures == 0
    assert alpha.last_failure_reason is None


def test_legacy_g1_g4_g6_breakers_backward_compatible(tmp_path: Path) -> None:
    g1_ok = check_g1_preflight(worktree_path=tmp_path)
    assert g1_ok.status == "PASS"
    assert g1_ok.exit_code == 0

    g1_missing = check_g1_preflight(worktree_path=tmp_path / "nonexistent_dir")
    assert g1_missing.status == "TRIP"
    assert g1_missing.code == "G1_MISSING_WORKTREE"
    assert g1_missing.exit_code != 0

    g4_noop = check_g4_author_loop(already_satisfied=True)
    assert g4_noop.status == "VERIFIED_NOOP"
    assert g4_noop.exit_code == 0

    h = fingerprint_diff("diff --git a/a.py b/a.py\n+x = 1\n")
    g4_trip = check_g4_author_loop(diff_hashes=(h, h), max_repeats=2)
    assert g4_trip.status == "TRIP"
    assert g4_trip.code == "G4_AUTHOR_LOOP_TRIP"

    g6_ok = check_g6_payload_merge_gate(
        raw_payload={"status": "ok"},
        required_keys=("status",),
        branch_name="feat/p47-test",
    )
    assert g6_ok.status == "PASS"

    g6_main = check_g6_payload_merge_gate(branch_name="main")
    assert g6_main.status == "TRIP"
    assert g6_main.code == "G6_MERGE_GATE_BLOCKED"


# ---------------------------------------------------------------------------
# 2. Continuous canary drift probing & structured drift receipt emission
# ---------------------------------------------------------------------------


def test_probe_runtime_drift_emits_and_persists_all_kinds(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"

    # Healthy / no drift does not persist a drift receipt file.
    r_none = probe_runtime_drift("skill-clean", store_dir=store_dir)
    assert isinstance(r_none, CanaryDriftReceipt)
    assert r_none.drifted is False
    assert r_none.drift_kind == "none"
    assert r_none.recommended_action == "none"
    assert not (store_dir / "drift_receipts" / "skill-clean.drift.json").exists()

    cases = [
        ("skill-demoted", {"breaker_state": "demoted"}, "circuit_demoted", "critical"),
        ("skill-open", {"breaker_state": "open"}, "circuit_open", "warning"),
        ("skill-cli", {"cli_schema_ok": False, "error": "unknown subcmd"}, "cli_schema_drift", "critical"),
        ("skill-dry", {"dry_run_ok": False, "error": "dry_run_err"}, "dry_run_failure", "warning"),
        ("skill-deg", {"error": "runtime timeout"}, "runtime_degradation", "warning"),
    ]
    for skill_id, kwargs, expected_kind, expected_sev in cases:
        receipt = probe_runtime_drift(skill_id, store_dir=store_dir, **kwargs)
        assert receipt.drifted is True
        assert receipt.drift_kind == expected_kind
        assert receipt.severity == expected_sev
        assert receipt.recommended_action == "recompile"
        persisted = store_dir / "drift_receipts" / f"{skill_id}.drift.json"
        assert persisted.is_file()
        loaded = json.loads(persisted.read_text(encoding="utf-8"))
        assert loaded["skill_id"] == skill_id
        assert loaded["drift_kind"] == expected_kind
        assert loaded["drifted"] is True

    # Direct emit_drift_receipt also persists atomically.
    manual = CanaryDriftReceipt(
        skill_id="skill-manual",
        drifted=True,
        drift_kind="runtime_degradation",
        severity="warning",
        recommended_action="recompile",
        reason="manual_emit",
    )
    out_path = emit_drift_receipt(manual, store_dir=store_dir)
    assert out_path is not None and out_path.is_file()


def test_canary_probe_skill_drift_on_disk_missing_and_cli_schema_drift(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    canary = SmartScriptCanary(repo_root=tmp_path, store_dir=store_dir)

    # Missing manifest -> integrity_failure + persisted receipt.
    missing_receipt = canary.probe_skill_drift("nonexistent-skill", emit_receipt=True)
    assert missing_receipt.drifted is True
    assert missing_receipt.drift_kind == "integrity_failure"
    assert missing_receipt.recommended_action == "recompile"
    assert (store_dir / "drift_receipts" / "nonexistent-skill.drift.json").is_file()

    # Mint a real sealed on-disk skill invoking an unknown fractalpus subcommand.
    base_manifest = SmartScriptManifest(
        skill_id="drifted-cli-skill",
        workflow_name="drifted_cli_skill",
        version=0,
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="run_command",
                params={"argv": ["fractalpus", "nonexistent_subcmd_xyz"]},
            )
        ],
    )
    mint_patched_version(
        base_manifest,
        base_manifest.steps,
        out_dir=store_dir,
        heal_reason="initial_test_mint",
        heal_patch={},
    )

    drift_receipt = canary.probe_skill_drift(
        "drifted-cli-skill",
        emit_receipt=True,
        known_subcommands={"status", "doctor", "train"},
    )
    assert drift_receipt.drifted is True
    assert drift_receipt.drift_kind == "cli_schema_drift"
    assert drift_receipt.recommended_action == "recompile"
    assert (store_dir / "drift_receipts" / "drifted-cli-skill.drift.json").is_file()


# ---------------------------------------------------------------------------
# 3. SmartScriptAgenticEngine integration
# ---------------------------------------------------------------------------


def test_engine_trips_breaker_emits_drift_and_completes_via_fallback(tmp_path: Path) -> None:
    drift_store = tmp_path / "drift_store"
    tool_calls_seen = 0

    def flaky_tool(**_kwargs: Any) -> dict[str, Any]:
        nonlocal tool_calls_seen
        tool_calls_seen += 1
        return {"ok": False, "error": "upstream_service_timeout"}

    toolset = Toolset(
        [
            ToolSpec(
                name="flaky_probe",
                description="Flaky tool that always fails",
                parameters={"type": "object", "properties": {}},
                handler=flaky_tool,
            )
        ]
    )

    seen_receipts: list[CanaryDriftReceipt] = []
    seen_transitions: list[Any] = []
    fallback_calls: list[tuple[str, str]] = []

    def custom_fallback(skill_id: str, _args: Any, reason: str) -> dict[str, Any]:
        fallback_calls.append((skill_id, reason))
        return {"ok": True, "fallback": True, "degraded_skill": skill_id, "note": "graceful_continuity"}

    client = _StubOpenRouterClient(
        [
            _tool_call_turn("c1", "flaky_probe", {}),
            _tool_call_turn("c2", "flaky_probe", {}),
            _tool_call_turn("c3", "flaky_probe", {}),
            _final_answer_turn("Wave completed gracefully via fallback continuity."),
        ]
    )

    engine = SmartScriptAgenticEngine(
        repo_root=tmp_path,
        toolset=toolset,
        openrouter_client=client,
        use_cache=False,
        breaker_policy=CircuitBreakerPolicy(failure_threshold=2, cooldown_s=60.0),
        drift_store_dir=drift_store,
        fallback_handler=custom_fallback,
        hooks=AgenticEngineHooks(
            on_drift_receipt=lambda r: seen_receipts.append(r),
            on_breaker_transition=lambda t: seen_transitions.append(t),
        ),
    )

    receipt = engine.run("Execute flaky_probe and report wave completion.")
    assert receipt.status == "ok"
    assert "fallback continuity" in receipt.answer
    # Calls 1 & 2 hit the tool (tripping closed -> open on call 2); call 3 is short-circuited by open breaker.
    assert tool_calls_seen == 2
    assert len(receipt.breaker_transitions) == 1
    assert receipt.breaker_transitions[0]["from_state"] == "closed"
    assert receipt.breaker_transitions[0]["to_state"] == "open"
    assert len(receipt.drift_receipts) >= 2
    assert len(receipt.fallback_events) >= 2
    assert len(fallback_calls) >= 2
    assert len(seen_receipts) == len(receipt.drift_receipts)
    assert len(seen_transitions) == 1

    # Snapshot & probe_skill_canary work end-to-end.
    snap = engine.get_breaker_snapshot()
    assert snap["flaky_probe"]["state"] == "open"

    canary_receipt = engine.probe_skill_canary("flaky_probe", emit_receipt=True)
    assert canary_receipt.drifted is True
    assert canary_receipt.drift_kind == "circuit_open"
    assert (drift_store / "drift_receipts" / "flaky_probe.drift.json").is_file()


def test_engine_structural_drift_auto_demotes_and_persists_receipt(tmp_path: Path) -> None:
    drift_store = tmp_path / "drift_store"

    def drifted_tool(**_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "error": "cli_drift_detected: flag --old-flag removed"}

    toolset = Toolset(
        [
            ToolSpec(
                name="drifted_skill_tool",
                description="Tool returning structural CLI drift error",
                parameters={"type": "object", "properties": {}},
                handler=drifted_tool,
            )
        ]
    )

    client = _StubOpenRouterClient(
        [
            _tool_call_turn("c1", "drifted_skill_tool", {}),
            _final_answer_turn("Detected structural drift and continued."),
        ]
    )

    engine = SmartScriptAgenticEngine(
        repo_root=tmp_path,
        toolset=toolset,
        openrouter_client=client,
        use_cache=False,
        breaker_policy=CircuitBreakerPolicy(
            failure_threshold=5,
            demotion_open_cycles=1,
            demote_on_structural_drift=True,
        ),
        drift_store_dir=drift_store,
    )

    receipt = engine.run("Invoke drifted_skill_tool.")
    assert receipt.status == "ok"
    assert len(receipt.breaker_transitions) == 1
    assert receipt.breaker_transitions[0]["to_state"] == "demoted"
    assert receipt.breaker_transitions[0]["drift_detected"] is True
    assert len(receipt.fallback_events) == 1
    assert receipt.fallback_events[0]["breaker_state"] == "demoted"

    persisted = drift_store / "drift_receipts" / "drifted_skill_tool.drift.json"
    assert persisted.is_file()
    loaded = json.loads(persisted.read_text(encoding="utf-8"))
    assert loaded["drifted"] is True
    assert loaded["drift_kind"] == "circuit_demoted"
    assert loaded["recommended_action"] == "recompile"
    assert engine.get_breaker_snapshot()["drifted_skill_tool"]["state"] == "demoted"
