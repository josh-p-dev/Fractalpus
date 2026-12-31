"""Behavioral tests for Octopus Mesh neural routing and wire mesh validation."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.octopus_mesh import neural_routing, wire_mesh


class TestValidateMeshRoutingTable:
    """Tests for ``neural_routing.validate_mesh_routing_table``."""

    def test_valid_dag_with_numeric_weights(self) -> None:
        table: dict[str, dict[str, float]] = {
            "alpha": {"beta": 0.75, "gamma": 1.25},
            "beta": {"gamma": 0.5},
            "gamma": {},
        }
        result = neural_routing.validate_mesh_routing_table(table)
        assert result["valid"] is True
        assert result["peer_count"] == 3
        assert result["edge_count"] == 3
        assert isinstance(result["normalized_routes"], dict)
        assert {"alpha", "beta", "gamma"} <= set(result["normalized_routes"])

    @pytest.mark.parametrize("bad_table", [{}, [], None, "invalid", 123])
    def test_rejects_empty_or_non_mapping(self, bad_table: Any) -> None:
        with pytest.raises((ValueError, TypeError)):
            neural_routing.validate_mesh_routing_table(bad_table)

    def test_rejects_self_loop_cycle(self) -> None:
        with pytest.raises(ValueError):
            neural_routing.validate_mesh_routing_table({"A": {"A": 1.0}})

    def test_rejects_two_node_cycle(self) -> None:
        with pytest.raises(ValueError):
            neural_routing.validate_mesh_routing_table(
                {"A": {"B": 1.0}, "B": {"A": 1.0}}
            )

    def test_rejects_three_node_cycle(self) -> None:
        with pytest.raises(ValueError):
            neural_routing.validate_mesh_routing_table(
                {"A": {"B": 1.0}, "B": {"C": 1.0}, "C": {"A": 1.0}}
            )

    def test_rejects_orphan_peer_reference(self) -> None:
        with pytest.raises(ValueError):
            neural_routing.validate_mesh_routing_table({"A": {"missing": 1.0}})

    @pytest.mark.parametrize(
        "bad_weight",
        [
            "",
            "1.0",
            True,
            False,
            -0.1,
            -1,
            float("nan"),
            float("inf"),
            float("-inf"),
            None,
        ],
    )
    def test_rejects_invalid_weights(self, bad_weight: Any) -> None:
        with pytest.raises(ValueError):
            neural_routing.validate_mesh_routing_table(
                {"A": {"B": bad_weight}, "B": {}}
            )


class TestSelectAdaptiveTopology:
    """Tests for ``neural_routing.select_adaptive_topology``."""

    @pytest.mark.parametrize("bad_score", [math.nan, math.inf, -math.inf])
    def test_rejects_non_finite_coupling_score(self, bad_score: float) -> None:
        with pytest.raises(ValueError):
            neural_routing.select_adaptive_topology(
                {"coupling_score": bad_score},
                topo_features={"coupling_score": 0.0},
                risk_tier="low",
            )

    def test_large_file_count_low_coupling_remains_sniper_eligible(self) -> None:
        result = neural_routing.select_adaptive_topology(
            {"coupling_score": 0.1, "file_count": 200},
            topo_features={"coupling_score": 0.1, "file_count": 200.0},
            risk_tier="low",
        )
        assert result["sniper_eligible"] is True
        assert result["file_count_cutoff_used"] is False
        assert result["topology_choice"] == "sniper_1hop"


class TestValidatePeerWireRoutes:
    """Tests for ``wire_mesh.validate_peer_wire_routes``."""

    def test_valid_dag_returns_normalized_routes(self) -> None:
        routes: dict[str, dict[str, float]] = {
            "peer_a": {"peer_b": 0.5, "peer_c": 1.0},
            "peer_b": {"peer_c": 0.25},
            "peer_c": {},
        }
        result = wire_mesh.validate_peer_wire_routes(routes)
        assert result["valid"] is True
        assert result["peer_count"] == 3
        assert result["edge_count"] == 3
        assert isinstance(result["normalized_routes"], dict)

    def test_rejects_cycle(self) -> None:
        with pytest.raises(ValueError):
            wire_mesh.validate_peer_wire_routes(
                {"A": {"B": 1.0}, "B": {"A": 1.0}}
            )

    def test_rejects_orphan_peer(self) -> None:
        with pytest.raises(ValueError):
            wire_mesh.validate_peer_wire_routes({"A": {"ghost": 1.0}})

    @pytest.mark.parametrize(
        "bad_weight",
        [float("nan"), float("inf"), float("-inf"), -0.5, True, False, "bad"],
    )
    def test_rejects_invalid_weights(self, bad_weight: Any) -> None:
        with pytest.raises(ValueError):
            wire_mesh.validate_peer_wire_routes(
                {"A": {"B": bad_weight}, "B": {}}
            )


class TestWireFrameRoundtripAndDispatch:
    """Tests for ``wire_mesh.roundtrip_wire_frame`` and ``dispatch_wire_frame``."""

    def test_roundtrip_wire_frame_succeeds(self) -> None:
        payload = {
            "msg_type": "WIRE_EVENT",
            "entity_id": "mesh:test_entity",
            "state_delta": {"status": "ok", "seq": 1},
        }
        result = wire_mesh.roundtrip_wire_frame(payload, repo_root=None)
        assert result["ok"] is True
        assert result["roundtrip_verified"] is True
        assert result["errors"] == []

    def test_dispatch_wire_frame_succeeds_with_repo_root_none(self) -> None:
        event_spec = {
            "msg_type": "WIRE_EVENT",
            "entity_id": "mesh:dispatch_ok",
            "state_delta": {"status": "ready"},
        }
        result = wire_mesh.dispatch_wire_frame(event_spec, repo_root=None)
        assert result["ok"] is True
        assert result["roundtrip_verified"] is True
        assert result["errors"] == []

    def test_dispatch_wire_frame_rejects_cyclic_peer_routes(self) -> None:
        event_spec = {
            "msg_type": "WIRE_EVENT",
            "entity_id": "mesh:dispatch_cycle",
            "state_delta": {"status": "ready"},
            "peer_routes": {"A": {"B": 1.0}, "B": {"A": 1.0}},
        }
        result = wire_mesh.dispatch_wire_frame(event_spec, repo_root=None)
        assert result["ok"] is False
        assert len(result["errors"]) > 0

    def test_dispatch_wire_frame_rejects_orphan_peer_routes(self) -> None:
        event_spec = {
            "msg_type": "WIRE_EVENT",
            "entity_id": "mesh:dispatch_orphan",
            "state_delta": {"status": "ready"},
            "peer_routes": {"A": {"unknown_peer": 1.0}},
        }
        result = wire_mesh.dispatch_wire_frame(event_spec, repo_root=None)
        assert result["ok"] is False
        assert len(result["errors"]) > 0


class TestNoArtificialConcurrencyCaps:
    """Ensure no invented concurrency caps exist in routing or wire modules."""

    _FORBIDDEN_RE = re.compile(
        r"HARD_CAP_|MAX_WORKERS|MAX_TABS|clamp_.*_concurrency"
    )

    @pytest.mark.parametrize(
        "module_path",
        [
            Path(neural_routing.__file__).resolve(),
            Path(wire_mesh.__file__).resolve(),
        ],
    )
    def test_module_has_no_invented_caps(self, module_path: Path) -> None:
        text = module_path.read_text(encoding="utf-8")
        matches = self._FORBIDDEN_RE.findall(text)
        assert matches == [], f"Forbidden cap pattern(s) in {module_path.name}: {matches}"
