"""Stigmergic Bus Bridge: LinUCB topology routing, F-gate FSM bypass, and pheromone blackboard."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from fractalpus.budget.ledger import InsufficientBudgetError
from fractalpus.stigmergy_compiler import (
    CompiledFSMWorkflow,
    FSMExecutionResult,
    LeakageError,
    PheromoneBlackboard,
    PheromoneSignal,
    execute_fsm,
    try_compile_fsm_smartscript,
)
from fractalpus.topology_router import (
    LinUCBBandit,
    TopologyDecision,
    get_default_state_path,
    route_topology,
    update_bandit,
)

__all__ = [
    "BridgeLaunchResult",
    "StigmergicBusBridge",
    "main",
]

_DEFAULT_FREEDOM_THRESHOLD = 0.35


@dataclass
class BridgeLaunchResult:
    """Result of pre-launch routing, F-gate FSM check, and pheromone claim."""

    decision: TopologyDecision | None
    fsm_bypassed: bool
    fsm_result: FSMExecutionResult | None
    claim_key: str | None
    pheromone_signal: PheromoneSignal | None
    bandit_state_path: Path


def _resolve_bandit_path(ops_dir: Path, bandit_state_path: str | Path | None) -> Path:
    if bandit_state_path is not None:
        return Path(bandit_state_path)
    repo_root = ops_dir.parent if ops_dir.name == ".ops" else ops_dir
    return get_default_state_path(repo_root)


def _compute_reward(
    *,
    passed: bool,
    tokens_used: int,
    latency_s: float,
    token_budget: int = 100_000,
    latency_budget_s: float = 300.0,
) -> float:
    base = 1.0 if passed else -0.5
    tok_penalty = 0.25 * min(1.0, max(0.0, float(tokens_used)) / max(1, token_budget))
    lat_penalty = 0.15 * min(1.0, max(0.0, float(latency_s)) / max(1.0, latency_budget_s))
    return round(base - tok_penalty - lat_penalty, 6)


class StigmergicBusBridge:
    """Coordinates LinUCB routing, deterministic FSM bypass, and pheromone signals."""

    def __init__(
        self,
        ops_dir: str | Path,
        repo_id: str = "fractalpus",
        enabled: bool = True,
        use_jev: bool = False,
        telemetry_path: str | Path | None = None,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.repo_id = repo_id
        self.enabled = bool(enabled)
        self.use_jev = bool(use_jev)
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else None
        self.blackboard = PheromoneBlackboard(self.ops_dir / "pheromones", repo_id=self.repo_id)

    def _load_bandit_fail_open(self, state_path: Path) -> LinUCBBandit:
        try:
            return LinUCBBandit.load(state_path)
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            return LinUCBBandit()

    def _append_telemetry(self, event: dict[str, Any]) -> None:
        if self.telemetry_path is None:
            return
        try:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(event, sort_keys=True) + "\n"
            with self.telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except (OSError, TimeoutError):
            pass

    def pre_launch_route_and_claim(
        self,
        task_spec: Any,
        *,
        agent_id: str = "coordinator",
        task_key: str | None = None,
        traces: Sequence[Any] | None = None,
        fsm_workflow: CompiledFSMWorkflow | None = None,
        fsm_inputs: Mapping[str, Any] | None = None,
        tool_handlers: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None,
        max_freedom: float = _DEFAULT_FREEDOM_THRESHOLD,
        bandit_state_path: str | Path | None = None,
        claim_ttl_s: float = 60.0,
    ) -> BridgeLaunchResult:
        """Route topology, attempt F-gate zero-token FSM bypass, and claim task."""
        state_path = _resolve_bandit_path(self.ops_dir, bandit_state_path)
        if not self.enabled:
            return BridgeLaunchResult(
                decision=None,
                fsm_bypassed=False,
                fsm_result=None,
                claim_key=None,
                pheromone_signal=None,
                bandit_state_path=state_path,
            )

        bandit = self._load_bandit_fail_open(state_path)
        decision = route_topology(task_spec, bandit_state=bandit, use_jev=self.use_jev)

        key = task_key or (
            str(task_spec.get("task_id") or task_spec.get("id") or "default_task")
            if isinstance(task_spec, Mapping)
            else "default_task"
        )

        pheromone_signal: PheromoneSignal | None = None
        try:
            pheromone_signal = self.blackboard.sense(key)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError):
            pheromone_signal = None

        fsm_bypassed = False
        fsm_result: FSMExecutionResult | None = None
        workflow = fsm_workflow
        if workflow is None and traces:
            try:
                workflow, _ = try_compile_fsm_smartscript(traces, max_freedom=max_freedom)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                workflow = None

        if workflow is not None and tool_handlers is not None:
            try:
                fsm_result = execute_fsm(workflow, fsm_inputs or {}, tool_handlers)
                if fsm_result.success and not fsm_result.escalate_to_llm:
                    fsm_bypassed = True
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                fsm_result = None
                fsm_bypassed = False

        claim_key: str | None = None
        if not fsm_bypassed:
            try:
                claim_key = self.blackboard.claim_task(agent_id, [key], ttl_s=claim_ttl_s)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                claim_key = None

        return BridgeLaunchResult(
            decision=decision,
            fsm_bypassed=fsm_bypassed,
            fsm_result=fsm_result,
            claim_key=claim_key,
            pheromone_signal=pheromone_signal,
            bandit_state_path=state_path,
        )

    def on_watch_tick(
        self,
        keys: Sequence[str],
        *,
        now: float | None = None,
    ) -> dict[str, PheromoneSignal]:
        """Sense pheromone state across watched keys on a watch tick."""
        signals: dict[str, PheromoneSignal] = {}
        if not self.enabled:
            return signals
        for key in keys:
            try:
                signals[key] = self.blackboard.sense(key, now=now)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                continue
        return signals

    def post_retire_settle(
        self,
        task_spec: Any,
        chosen_arm: str,
        *,
        passed: bool,
        tokens_used: int = 0,
        latency_s: float = 0.0,
        agent_id: str = "coordinator",
        task_key: str | None = None,
        claim_key: str | None = None,
        bandit_state_path: str | Path | None = None,
    ) -> float:
        """Settle outcome into LinUCBBandit, update pheromones, and log telemetry."""
        reward = _compute_reward(passed=passed, tokens_used=tokens_used, latency_s=latency_s)
        if not self.enabled:
            return reward

        state_path = _resolve_bandit_path(self.ops_dir, bandit_state_path)
        bandit = self._load_bandit_fail_open(state_path)
        try:
            update_bandit(bandit, task_spec, chosen_arm, reward, state_path=state_path)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            pass

        key = task_key or claim_key or (
            str(task_spec.get("task_id") or task_spec.get("id") or "default_task")
            if isinstance(task_spec, Mapping)
            else "default_task"
        )

        try:
            if passed:
                self.blackboard.deposit(key, 1.0, kind="attract", agent_id=agent_id, reason="passed")
            else:
                self.blackboard.deposit_repulsion(key, 1.0, agent_id=agent_id, reason="failed")
            if claim_key is not None:
                self.blackboard.release_claim(agent_id, claim_key)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError):
            pass

        self._append_telemetry(
            {
                "ts": time.time(),
                "repo_id": self.repo_id,
                "task_key": key,
                "chosen_arm": chosen_arm,
                "passed": passed,
                "tokens_used": tokens_used,
                "latency_s": latency_s,
                "reward": reward,
            }
        )
        return reward


def _run_self_test() -> int:
    """Run deterministic self-tests for StigmergicBusBridge."""
    with tempfile.TemporaryDirectory() as tmp:
        ops_dir = Path(tmp) / ".ops"
        telemetry = ops_dir / "telemetry.jsonl"
        bridge = StigmergicBusBridge(ops_dir, repo_id="test_repo", telemetry_path=telemetry)

        # 1. Routing + claim + settle roundtrip
        task = {
            "task_id": "t1",
            "nodes": ["a", "b", "c"],
            "edges": [["a", "b"], ["a", "c"]],
            "file_count": 3,
        }
        res = bridge.pre_launch_route_and_claim(task, agent_id="worker-1", task_key="task_alpha")
        assert res.decision is not None
        assert res.claim_key == "task_alpha"
        assert not res.fsm_bypassed

        watched = bridge.on_watch_tick(["task_alpha"])
        assert "task_alpha" in watched
        assert watched["task_alpha"].is_claimed

        reward = bridge.post_retire_settle(
            task,
            res.decision.arm_id,
            passed=True,
            tokens_used=1500,
            latency_s=2.5,
            agent_id="worker-1",
            task_key="task_alpha",
            claim_key=res.claim_key,
        )
        assert reward > 0.0
        assert res.bandit_state_path.is_file()
        assert telemetry.is_file()

        # 2. FSM bypass (F <= 0.35)
        traces = [
            {
                "workflow_name": "lint_check",
                "steps": [
                    {"action": "lint", "params": {"target": "{target}"}},
                ],
            },
            {
                "workflow_name": "lint_check",
                "steps": [
                    {"action": "lint", "params": {"target": "{target}"}},
                ],
            },
        ]
        bypass_res = bridge.pre_launch_route_and_claim(
            task,
            task_key="task_fsm",
            traces=traces,
            fsm_inputs={"target": "main.py"},
            tool_handlers={"lint": lambda params: {"ok": True, "target": params["target"]}},
        )
        assert bypass_res.fsm_bypassed is True
        assert bypass_res.fsm_result is not None
        assert bypass_res.fsm_result.tokens_used == 0

        # 3. Fail-open on corrupt bandit state JSON
        res.bandit_state_path.write_text("{corrupt json", encoding="utf-8")
        fail_open_res = bridge.pre_launch_route_and_claim(task, task_key="task_corrupt")
        assert fail_open_res.decision is not None

        # 4. Fail-closed on LeakageError
        try:
            bridge.pre_launch_route_and_claim(task, task_key="sk" + "-secret-1234567890abcdef")
            raise AssertionError("Expected LeakageError")
        except LeakageError:
            pass

        # 5. Fail-closed on InsufficientBudgetError
        orig_sense = bridge.blackboard.sense

        def _budget_boom(*_args: Any, **_kwargs: Any) -> Any:
            raise InsufficientBudgetError("budget exhausted")

        bridge.blackboard.sense = _budget_boom  # type: ignore[method-assign]
        try:
            bridge.pre_launch_route_and_claim(task, task_key="task_budget")
            raise AssertionError("Expected InsufficientBudgetError")
        except InsufficientBudgetError:
            pass
        finally:
            bridge.blackboard.sense = orig_sense  # type: ignore[method-assign]

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stigmergic Bus Bridge CLI")
    parser.add_argument("--self-test", action="store_true", help="Run self-tests")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    return 0


if __name__ == "__main__":
    sys.exit(main())
