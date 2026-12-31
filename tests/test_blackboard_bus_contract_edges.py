"""Behavioral edge tests for fail-closed validation in blackboard_g1 and bus_contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.blackboard_g1 import (
    BlackboardEntry,
    CausalScar,
    CivicReputationEvent,
    DeliveryRecord,
    DeltaCRDTState,
    ExecutionReceipt,
    LWWRegister,
    ORSet,
    PeerAuditRecord,
    PNCounter,
    StigmergicBlackboard,
    publish_civic_event_to_blackboard,
)
from fractalpus.bus_contract import OrgPhysicsContract, OrgRuntimeBounds


class TestBlackboardG1FailClosed:
    def test_lww_register_from_dict_rejects_bad_types_and_non_finite(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            LWWRegister.from_dict("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="timestamp"):
            LWWRegister.from_dict({"value": 1, "timestamp": True, "node_id": "a"})
        with pytest.raises(ValueError, match="timestamp"):
            LWWRegister.from_dict({"value": 1, "timestamp": float("nan"), "node_id": "a"})
        with pytest.raises(ValueError, match="node_id"):
            LWWRegister.from_dict({"value": 1, "timestamp": 1.0, "node_id": 123})
        reg = LWWRegister.from_dict({"value": "ok", "timestamp": 1.5, "node_id": "n1"})
        assert reg.value == "ok"
        assert reg.timestamp == 1.5
        assert reg.node_id == "n1"

    def test_orset_from_dict_rejects_malformed_shapes(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            ORSet.from_dict([])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="tombstones"):
            ORSet.from_dict({"tombstones": "bad"})
        with pytest.raises(ValueError, match="2-element"):
            ORSet.from_dict({"tombstones": [["only_one"]]})
        with pytest.raises(ValueError, match="clocks"):
            ORSet.from_dict({"clocks": []})
        with pytest.raises(ValueError, match="entries"):
            ORSet.from_dict({"entries": {}})
        with pytest.raises(ValueError, match="elem"):
            ORSet.from_dict({"entries": [{"tags": [["a", 1]]}]})
        with pytest.raises(ValueError, match="tags"):
            ORSet.from_dict({"entries": [{"elem": "x", "tags": "bad"}]})
        orset = ORSet.from_dict(
            {
                "entries": [{"elem": "x", "tags": [["n1", 1]]}],
                "tombstones": [],
                "clocks": {"n1": 1},
            }
        )
        assert orset.elements() == {"x"}

    def test_pncounter_from_dict_rejects_malformed_shapes(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            PNCounter.from_dict(None)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="pos and neg"):
            PNCounter.from_dict({"pos": [], "neg": {}})
        with pytest.raises(ValueError, match="node_id"):
            PNCounter.from_dict({"pos": {"": 1}, "neg": {}})
        with pytest.raises(ValueError, match="non-negative"):
            PNCounter.from_dict({"pos": {"n1": -1}, "neg": {}})
        ctr = PNCounter.from_dict({"pos": {"n1": 5}, "neg": {"n1": 2}})
        assert ctr.value == 3

    def test_delta_crdt_state_from_dict_rejects_malformed_shapes(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            DeltaCRDTState.from_dict("nope")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="must be dicts"):
            DeltaCRDTState.from_dict({"registers": [], "sets": {}, "counters": {}})

    def test_entry_delivery_scar_receipt_audit_from_dict_reject_non_dict(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            BlackboardEntry.from_dict("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="payload"):
            BlackboardEntry.from_dict(
                {
                    "artifact_id": "a1",
                    "kind": "hypothesis",
                    "author_id": "u1",
                    "summary": "s",
                    "salience": 0.5,
                    "created_at": 1.0,
                    "ttl_seconds": 10.0,
                    "payload": [],
                }
            )
        with pytest.raises(ValueError, match="dict"):
            DeliveryRecord.from_dict([])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="dict"):
            CausalScar.from_dict(123)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="summary"):
            CausalScar.from_dict(
                {"scar_id": "s1", "signature": "sig", "summary": 42, "valid_at": 1.0}
            )
        with pytest.raises(ValueError, match="dict"):
            ExecutionReceipt.from_dict("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="dict"):
            PeerAuditRecord.from_dict("bad")  # type: ignore[arg-type]

    def test_civic_event_validation_and_publish(self) -> None:
        with pytest.raises(ValueError, match="dict"):
            CivicReputationEvent.from_dict("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="metadata"):
            CivicReputationEvent.from_dict(
                {
                    "event_id": "e1",
                    "actor_id": "a1",
                    "event_type": "pass",
                    "delta": 0.1,
                    "timestamp": "2026-01-01T00:00:00Z",
                    "metadata": [],
                }
            )
        with pytest.raises(ValueError, match="delta"):
            CivicReputationEvent.from_dict(
                {
                    "event_id": "e1",
                    "actor_id": "a1",
                    "event_type": "pass",
                    "delta": True,
                    "timestamp": "2026-01-01T00:00:00Z",
                }
            )
        board = StigmergicBlackboard()
        event = CivicReputationEvent(
            event_id="e1",
            actor_id="a1",
            event_type="pass",
            delta=0.25,
            timestamp="2026-01-01T00:00:00Z",
        )
        with pytest.raises(ValueError, match="StigmergicBlackboard"):
            publish_civic_event_to_blackboard("not_a_board", event)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="CivicReputationEvent"):
            publish_civic_event_to_blackboard(board, "not_an_event")  # type: ignore[arg-type]
        entry = publish_civic_event_to_blackboard(board, event)
        assert entry.artifact_id == "civic:e1"


class TestBusContractFailClosed:
    def test_validate_layout_rejects_blank_or_invalid_root(self, tmp_path: Path) -> None:
        contract = OrgPhysicsContract()
        with pytest.raises(ValueError, match="non-empty"):
            contract.validate_layout("")
        with pytest.raises(ValueError, match="non-empty"):
            contract.validate_layout("   ")
        with pytest.raises(ValueError, match="Path or non-empty string"):
            contract.validate_layout(123)  # type: ignore[arg-type]
        missing = contract.validate_layout(tmp_path)
        assert missing == [".ops", "fractalpus", "tests", "docs"]

    def test_runtime_bounds_rejects_bool_unknown_and_out_of_range(self) -> None:
        bounds = OrgRuntimeBounds()
        with pytest.raises(ValueError, match="max_inflight_tasks"):
            bounds.max_inflight_tasks = True  # type: ignore[assignment]
        with pytest.raises(ValueError, match="Unknown runtime bound"):
            bounds.apply_updates(nonexistent=5)
        with pytest.raises(ValueError, match="Unknown runtime bound"):
            OrgRuntimeBounds.from_dict({"nonexistent": 5})
        assert bounds.apply_diff({"max_inflight_tasks": 32}) == {
            "max_inflight_tasks": (16, 32)
        }
