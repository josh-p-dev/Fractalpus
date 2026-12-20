"""Unit and CLI tests for fractalpus.topology_router."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from fractalpus.topology_router import (
    LinUCBBandit,
    TopologyDecision,
    route_topology,
    update_bandit,
)


@dataclass
class SampleTaskSpec:
    """Dataclass task_spec fixture for testing object-based inputs."""

    dag_shape: str = "parallel"
    subtask_count: int = 4
    depth: int = 1
    fanout: int = 4
    coupling: float = 0.2
    estimated_tokens: int = 4000
    risk_level: str = "low"


class TestTopologyDecision:
    """Tests for the TopologyDecision dataclass and serialization."""

    def test_fields_and_to_dict(self) -> None:
        decision = TopologyDecision(
            topology="2tier_lean",
            arm_id="arm_2tier",
            confidence=0.82,
            ucb_scores={"arm_1tier": 0.4, "arm_2tier": 0.82, "arm_4tier": 0.61},
            dag_shape="parallel",
            density_penalty=0.15,
            jev_used=False,
            fallback_reason="offline",
            features={"subtask_count": 4.0, "coupling": 0.2},
        )

        assert decision.topology == "2tier_lean"
        assert decision.arm_id == "arm_2tier"
        assert decision.confidence == pytest.approx(0.82)
        assert decision.ucb_scores["arm_2tier"] == pytest.approx(0.82)
        assert decision.dag_shape == "parallel"
        assert decision.density_penalty == pytest.approx(0.15)
        assert decision.jev_used is False
        assert decision.fallback_reason == "offline"
        assert decision.features["subtask_count"] == pytest.approx(4.0)

        as_dict = decision.to_dict()
        assert isinstance(as_dict, dict)
        assert as_dict["topology"] == "2tier_lean"
        assert as_dict["arm_id"] == "arm_2tier"
        assert as_dict["confidence"] == pytest.approx(0.82)
        assert as_dict["ucb_scores"] == decision.ucb_scores
        assert as_dict["dag_shape"] == "parallel"
        assert as_dict["density_penalty"] == pytest.approx(0.15)
        assert as_dict["jev_used"] is False
        assert as_dict["fallback_reason"] == "offline"
        assert as_dict["features"] == decision.features
        # Ensure JSON-serializable
        json.dumps(as_dict)


class TestRouteTopology:
    """Tests for route_topology() across input types, DAG shapes, density, and JEV."""

    def test_dict_and_dataclass_task_spec(self) -> None:
        dict_spec = {
            "dag_shape": "parallel",
            "subtask_count": 4,
            "depth": 1,
            "fanout": 4,
            "coupling": 0.2,
            "estimated_tokens": 4000,
            "risk_level": "low",
        }
        obj_spec = SampleTaskSpec()

        d_dict = route_topology(dict_spec, use_jev=False)
        d_obj = route_topology(obj_spec, use_jev=False)

        assert isinstance(d_dict, TopologyDecision)
        assert isinstance(d_obj, TopologyDecision)
        assert d_dict.topology == d_obj.topology
        assert d_dict.arm_id == d_obj.arm_id
        assert d_dict.dag_shape == "parallel"
        assert d_obj.dag_shape == "parallel"

    @pytest.mark.parametrize(
        ("dag_shape", "nodes", "edges"),
        [
            ("parallel", ["a", "b", "c"], []),
            ("sequential", ["a", "b", "c"], [("a", "b"), ("b", "c")]),
            (
                "hierarchical",
                ["root", "c1", "c2", "g1"],
                [("root", "c1"), ("root", "c2"), ("c1", "g1")],
            ),
            (
                "hybrid",
                ["a", "b", "c", "d"],
                [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
            ),
        ],
    )
    def test_all_four_dag_shapes(
        self, dag_shape: str, nodes: list[str], edges: list[tuple[str, str]]
    ) -> None:
        spec = {
            "nodes": nodes,
            "edges": edges,
            "subtask_count": 6,
            "depth": 2,
            "fanout": 3,
            "coupling": 0.3,
        }
        decision = route_topology(spec, use_jev=False)
        assert isinstance(decision, TopologyDecision)
        assert decision.dag_shape == dag_shape
        assert decision.topology
        assert decision.arm_id
        assert isinstance(decision.ucb_scores, dict)
        assert len(decision.ucb_scores) >= 1

    def test_density_penalty_avoids_4tier_bloat_on_small_coupled_tasks(self) -> None:
        small_coupled = {
            "dag_shape": "sequential",
            "subtask_count": 2,
            "depth": 1,
            "fanout": 1,
            "coupling": 0.9,
            "estimated_tokens": 800,
            "risk_level": "low",
        }
        decision = route_topology(small_coupled, use_jev=False)
        assert decision.density_penalty >= 0.0
        assert decision.topology != "heterogeneous_4tier"

    def test_large_deep_fanout_task_selects_lean_or_4tier(self) -> None:
        large_fanout = {
            "nodes": ["r", "a", "b", "c", "a1", "b1"],
            "edges": [("r", "a"), ("r", "b"), ("r", "c"), ("a", "a1"), ("b", "b1")],
            "file_count": 24,
            "coupling_score": 0.15,
            "cognitive_depth": 0.9,
            "dependency_fanout": 5.0,
        }
        decision = route_topology(large_fanout, use_jev=False)
        assert decision.topology in {"2tier_lean", "heterogeneous_4tier"}

    def test_use_jev_offline_fallback(self) -> None:
        spec = {"dag_shape": "parallel", "subtask_count": 5, "fanout": 5}
        with patch.dict(sys.modules, {"fractalpus.jev_adapter": None}):
            decision = route_topology(spec, use_jev=True)
        assert decision.jev_used is False
        assert isinstance(decision.fallback_reason, str)
        assert len(decision.fallback_reason.strip()) > 0

    def test_use_jev_mocked_live_adapter(self) -> None:
        spec = {
            "nodes": ["a", "b", "c", "d"],
            "edges": [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
            "file_count": 8,
            "cognitive_depth": 0.8,
            "dependency_fanout": 4.0,
        }
        mock_adapter = MagicMock()
        mock_adapter.is_configured.return_value = True
        mock_adapter.extract_topology_features.return_value = {
            "file_count": 0.4,
            "coupling_score": 0.2,
            "cognitive_depth": 0.8,
            "dependency_fanout": 0.6,
        }

        with patch(
            "fractalpus._paths.load_plugin_script", return_value=mock_adapter
        ):
            decision = route_topology(spec, use_jev=True)

        assert decision.jev_used is True
        assert decision.fallback_reason is None


class TestLinUCBBandit:
    """Tests for LinUCBBandit, update_bandit(), and JSON state persistence."""

    def test_online_reward_updates_shift_ucb_scores(self) -> None:
        bandit = LinUCBBandit()
        spec = {
            "dag_shape": "parallel",
            "subtask_count": 6,
            "depth": 2,
            "fanout": 3,
            "coupling": 0.25,
        }
        before = route_topology(spec, bandit_state=bandit, use_jev=False)
        target_arm = before.arm_id

        for _ in range(5):
            update_bandit(bandit, spec, target_arm, reward=1.0)

        after = route_topology(spec, bandit_state=bandit, use_jev=False)
        assert after.ucb_scores[target_arm] != pytest.approx(
            before.ucb_scores[target_arm]
        )

    def test_persistence_round_trip_via_tmp_path(self, tmp_path: Path) -> None:
        state_file = tmp_path / "bandit_state.json"
        bandit = LinUCBBandit()
        spec = {
            "dag_shape": "hierarchical",
            "subtask_count": 10,
            "depth": 3,
            "fanout": 4,
            "coupling": 0.2,
        }
        initial = route_topology(spec, bandit_state=bandit, use_jev=False)
        update_bandit(
            bandit,
            spec,
            initial.arm_id,
            reward=0.9,
            state_path=state_file,
        )

        assert state_file.exists()
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)

        reloaded = LinUCBBandit.from_dict(raw) if hasattr(LinUCBBandit, "from_dict") else LinUCBBandit.load(state_file)
        after_reload = route_topology(spec, bandit_state=reloaded, use_jev=False)
        assert after_reload.ucb_scores == pytest.approx(
            route_topology(spec, bandit_state=bandit, use_jev=False).ucb_scores
        )


class TestTopologyRouterCLI:
    """Subprocess CLI tests for python -m fractalpus.topology_router."""

    def test_cli_self_test(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.topology_router", "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}"

    def test_cli_task_json_and_state_path(self, tmp_path: Path) -> None:
        state_file = tmp_path / "cli_bandit_state.json"
        task_payload = json.dumps(
            {
                "dag_shape": "parallel",
                "subtask_count": 6,
                "depth": 2,
                "fanout": 3,
                "coupling": 0.2,
            }
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.topology_router",
                "--task-json",
                task_payload,
                "--state-path",
                str(state_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}"
        output = json.loads(proc.stdout)
        assert "topology" in output
        assert "arm_id" in output
        assert "ucb_scores" in output
