"""End-to-end behavioral tests for `fractalpus sovereign` CLI cell & arbitrage failover."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from fractalpus.commands import discover_commands
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageTaskSignal,
    SubscriptionArbitrageRouter,
    SubstrateCapacitySignal,
)
from fractalpus.sovereign.harness_adapter import ExecutiveDispatchRequest
from fractalpus.sovereign.harness_telemetry import HarnessTelemetryLogger
from fractalpus.sovereign.mission_handoff import (
    build_checksummed_handoff,
    check_cross_harness_equivalence,
    verify_handoff_checksum,
)
from fractalpus.sovereign.substrate_runtime import (
    AntigravityBusSubstrate,
    CircuitBreakerPolicy,
    OpenRouterFloorSubstrate,
    SovereignExecutiveRuntime,
    SovereignStandaloneSubstrate,
    SubstrateExecutionResult,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_REPO_ROOT}{os.pathsep}{existing}" if existing else str(_REPO_ROOT)
    return env


def _run_cli(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *args],
        cwd=str(cwd),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_lazy_import_smoke_does_not_eagerly_import_sovereign_or_routing() -> None:
    script = (
        "import sys; "
        "import fractalpus.commands.sovereign_runtime_cmd as mod; "
        "assert mod.COMMAND_SPEC.name == 'sovereign'; "
        "assert 'fractalpus.sovereign.substrate_runtime' not in sys.modules; "
        "assert 'fractalpus.routing.subscription_arbitrage' not in sys.modules; "
        "print('LAZY_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "LAZY_OK" in proc.stdout


def test_discover_commands_registers_sovereign_cell_cleanly() -> None:
    registry = discover_commands()
    assert "sovereign" in registry
    spec = registry["sovereign"]
    assert spec.name == "sovereign"
    assert "sovereign-runtime" in spec.aliases
    assert spec.register_parser is not None
    assert spec.handler is not None


def test_cli_subcommands_end_to_end_json(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".ops").mkdir()
    (repo_root / ".ops" / "MISSION.json").write_text(
        json.dumps(
            {
                "project": "Fractalpus-E2E",
                "revision": 7,
                "goal_mode": True,
                "stop_condition": "all checks green",
            }
        ),
        encoding="utf-8",
    )

    # 1. status --json
    proc_status = _run_cli(
        ["sovereign", "status", "--repo-root", str(repo_root), "--json"],
        cwd=repo_root,
    )
    assert proc_status.returncode == 0, proc_status.stderr
    status_data = json.loads(proc_status.stdout)
    assert status_data["ok"] is True
    assert "sovereign_standalone" in status_data["substrates"]
    assert status_data["substrates"]["sovereign_standalone"]["healthy"] is True
    assert status_data["arbitrage_router"]["daily_budget_usd"] is None
    assert status_data["arbitrage_router"]["openrouter_provider_sort"] == "price"

    # 2. adapters --json
    proc_adapters = _run_cli(
        ["sovereign", "adapters", "--repo-root", str(repo_root), "--json"],
        cwd=repo_root,
    )
    assert proc_adapters.returncode == 0, proc_adapters.stderr
    adapters_data = json.loads(proc_adapters.stdout)
    assert adapters_data["ok"] is True
    adapter_ids = {row["substrate_id"] for row in adapters_data["adapters"]}
    assert {
        "antigravity_bus",
        "codex_cli",
        "claude_code",
        "openrouter_floor",
        "sovereign_standalone",
    }.issubset(adapter_ids)

    # 3. route --json
    proc_route = _run_cli(
        [
            "sovereign",
            "route",
            "--task-id",
            "e2e-route-1",
            "--semantic-class",
            "micro_mind_fanout",
            "--micro-minds",
            "--repo-root",
            str(repo_root),
            "--json",
        ],
        cwd=repo_root,
    )
    assert proc_route.returncode == 0, proc_route.stderr
    route_data = json.loads(proc_route.stdout)
    assert route_data["ok"] is True
    assert route_data["decision"]["daily_budget_usd"] is None
    assert route_data["decision"]["openrouter_provider_sort"] == "price"
    assert len(route_data["decision"]["fallback_chain"]) >= 5

    # 4. dispatch --dry-run --json
    proc_dispatch = _run_cli(
        [
            "sovereign",
            "dispatch",
            "--role",
            "builder",
            "--prompt",
            "verify sovereign cli dispatch",
            "--dry-run",
            "--repo-root",
            str(repo_root),
            "--json",
        ],
        cwd=repo_root,
    )
    assert proc_dispatch.returncode == 0, proc_dispatch.stderr
    dispatch_data = json.loads(proc_dispatch.stdout)
    assert dispatch_data["ok"] is True
    assert dispatch_data["execution"]["ok"] is True
    assert dispatch_data["execution"]["dispatch_receipt"] is not None

    # 5. handoff --out + handoff --verify
    handoff_file = tmp_path / "handoff.json"
    proc_handoff = _run_cli(
        [
            "sovereign",
            "handoff",
            "--source",
            "antigravity_bus",
            "--target",
            "openrouter_floor",
            "--epic",
            "4079",
            "--issue",
            "4132",
            "--branch",
            "feat/4079-cli-e2e",
            "--out",
            str(handoff_file),
            "--repo-root",
            str(repo_root),
            "--json",
        ],
        cwd=repo_root,
    )
    assert proc_handoff.returncode == 0, proc_handoff.stderr
    handoff_data = json.loads(proc_handoff.stdout)
    assert handoff_data["ok"] is True
    assert handoff_file.is_file()

    proc_verify = _run_cli(
        [
            "sovereign",
            "handoff",
            "--verify",
            str(handoff_file),
            "--repo-root",
            str(repo_root),
            "--json",
        ],
        cwd=repo_root,
    )
    assert proc_verify.returncode == 0, proc_verify.stderr
    verify_data = json.loads(proc_verify.stdout)
    assert verify_data["ok"] is True
    assert verify_data["reason"] == "ok"

    # 6. telemetry --json
    proc_telemetry = _run_cli(
        ["sovereign", "telemetry", "--limit", "5", "--repo-root", str(repo_root), "--json"],
        cwd=repo_root,
    )
    assert proc_telemetry.returncode == 0, proc_telemetry.stderr
    telemetry_data = json.loads(proc_telemetry.stdout)
    assert telemetry_data["ok"] is True
    assert telemetry_data["summary"]["total_events"] >= 1
    assert len(telemetry_data["events"]) <= 5


def test_end_to_end_arbitrage_to_runtime_failover_and_handoff_equivalence(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "failover_repo"
    repo_root.mkdir()
    (repo_root / ".ops").mkdir()
    (repo_root / ".ops" / "MISSION.json").write_text(
        json.dumps(
            {
                "project": "Fractalpus-Failover",
                "revision": 3,
                "goal_mode": True,
                "stop_condition": "failover verified",
            }
        ),
        encoding="utf-8",
    )

    synthetic_bearer = "Bearer " + "SyntheticRedactionSentinel9876543210"

    def _rate_limited_executor(request, receipt, dry_run, env) -> SubstrateExecutionResult:
        return SubstrateExecutionResult(
            ok=False,
            substrate_id="antigravity_bus",
            attempted_substrates=("antigravity_bus",),
            failover_events=(),
            dispatch_receipt=receipt,
            output={},
            latency_ms=12.5,
            error=f"HTTP 429 rate limit exceeded ({synthetic_bearer})",
            status_code=429,
            retry_after_seconds=45.0,
        )

    telemetry = HarnessTelemetryLogger(repo_root=repo_root)
    runtime = SovereignExecutiveRuntime(
        adapters=(
            AntigravityBusSubstrate(
                prober=lambda r, e, t: (True, "antigravity_ready", {}),
                executor=_rate_limited_executor,
            ),
            OpenRouterFloorSubstrate(
                prober=lambda r, e, t: (True, "openrouter_ready", {"provider_sort": "price"}),
            ),
            SovereignStandaloneSubstrate(),
        ),
        policy=CircuitBreakerPolicy(failure_threshold=2, cooldown_seconds=30.0, trip_on_429=True),
        telemetry=telemetry,
        repo_root=repo_root,
    )

    router = SubscriptionArbitrageRouter()
    capacities = [
        SubstrateCapacitySignal(
            substrate_id="antigravity_bus",
            pricing_tier="subscription_zero_marginal",
            healthy=True,
            quota_headroom_ratio=0.95,
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_floor",
            pricing_tier="openrouter_floor_s2",
            healthy=True,
            marginal_cost_per_1m_in_usd=0.02,
            marginal_cost_per_1m_out_usd=0.10,
            provider_sort="price",
        ),
        SubstrateCapacitySignal(
            substrate_id="sovereign_standalone",
            pricing_tier="local_standalone",
            healthy=True,
        ),
    ]
    task = ArbitrageTaskSignal(
        task_id="e2e-failover-4079",
        semantic_class="general_engineering",
        requires_deep_agentic_session=True,
    )
    decision = router.route(task, capacities)
    assert decision.selected_substrate == "antigravity_bus"
    assert decision.openrouter_provider_sort == "price"
    assert decision.daily_budget_usd is None
    assert "openrouter_floor" in decision.fallback_chain

    req = ExecutiveDispatchRequest(
        role="builder",
        prompt="execute failover test",
        repo_root=str(repo_root),
    )
    result = runtime.dispatch_with_failover(
        req,
        preferred_order=decision.fallback_chain,
        dry_run=True,
    )
    assert result.ok is True
    assert result.substrate_id == "openrouter_floor"
    assert result.attempted_substrates == ("antigravity_bus", "openrouter_floor")
    assert len(result.failover_events) >= 1
    assert runtime.get_circuit_state("antigravity_bus") == "open"

    # Verify telemetry was recorded and bearer token was redacted
    raw_telemetry = telemetry.path.read_text(encoding="utf-8")
    assert "SyntheticRedactionSentinel9876543210" not in raw_telemetry
    summary = telemetry.summarize()
    assert summary["failover_count"] >= 1
    assert summary["circuit_trips"] >= 1

    # Verify cross-harness equivalence on ChecksummedMissionHandoff
    pkt_primary = build_checksummed_handoff(
        repo_root=repo_root,
        source_substrate="antigravity_bus",
        target_substrate="openrouter_floor",
        active_epic=4079,
        active_issue=4132,
        branch="feat/4079-cli-e2e",
        owned_globs=("fractalpus/commands/sovereign_runtime_cmd.py",),
    )
    pkt_failover = build_checksummed_handoff(
        repo_root=repo_root,
        source_substrate="openrouter_floor",
        target_substrate="sovereign_standalone",
        active_epic=4079,
        active_issue=4132,
        branch="feat/4079-cli-e2e",
        owned_globs=("fractalpus/commands/sovereign_runtime_cmd.py",),
    )
    assert verify_handoff_checksum(pkt_primary)[0] is True
    assert verify_handoff_checksum(pkt_failover)[0] is True
    eq_ok, diffs = check_cross_harness_equivalence(pkt_primary, pkt_failover)
    assert eq_ok is True, diffs
