"""Behavioral tests for SmartScript v2 runtime resilience (VB-3, #6938)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from fractalpus.smartscripts import agentic_engine
from fractalpus.smartscripts.composer_runtime import (
    ComposerError,
    NodeTimeoutError,
    UnknownPackError,
    execute_composition,
    validate_port_bindings,
)


def test_timeout_raises_fail_closed_by_default() -> None:
    def _slow_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.25)
        return {"value": inputs.get("value", 1)}

    with pytest.raises(NodeTimeoutError, match="timed out"):
        execute_composition(
            {"uses": "slow.pack", "id": "slow_node", "timeout_s": 0.05},
            pack_registry={"slow.pack": _slow_pack},
            catalog=(),
        )


def test_timeout_emits_structured_receipt_when_continue_on_error() -> None:
    def _slow_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.25)
        return {"value": inputs.get("value", 1)}

    receipt = execute_composition(
        {"uses": "slow.pack", "id": "slow_node", "timeout_s": 0.05},
        pack_registry={"slow.pack": _slow_pack},
        catalog=(),
        continue_on_error=True,
    )
    assert receipt.ok is False
    assert len(receipt.node_receipts) == 1
    node_r = receipt.node_receipts[0]
    assert node_r.status == "timeout"
    assert node_r.error_type == "NodeTimeoutError"
    assert node_r.attempts == 1
    assert node_r.error is not None
    assert "timed out" in node_r.error
    assert receipt.errors == [node_r.error]
    as_dict = receipt.to_dict()
    assert as_dict["node_receipts"][0]["error_type"] == "NodeTimeoutError"
    assert as_dict["node_receipts"][0]["attempts"] == 1


def test_retry_succeeds_after_transient_failures_and_records_attempts() -> None:
    calls = {"count": 0}

    def _flaky_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        calls["count"] += 1
        if calls["count"] < 3:
            raise RuntimeError(f"transient failure #{calls['count']}")
        return {"answer": inputs.get("seed", 0) + 42}

    receipt = execute_composition(
        {"uses": "flaky.pack", "id": "flaky_node"},
        initial_inputs={"seed": 8},
        pack_registry={"flaky.pack": _flaky_pack},
        catalog=(),
        max_retries=2,
        retry_backoff_s=0.005,
    )
    assert receipt.ok is True
    assert calls["count"] == 3
    assert receipt.final_outputs == {"answer": 50}
    node_r = receipt.node_receipts[0]
    assert node_r.status == "ok"
    assert node_r.attempts == 3
    assert node_r.error is None
    assert node_r.error_type is None
    assert node_r.latency_ms >= 0.0


def test_retry_exhaustion_emits_structured_error_receipt() -> None:
    calls = {"count": 0}

    def _always_fail(inputs: dict[str, Any]) -> dict[str, Any]:
        calls["count"] += 1
        raise ValueError("permanent boom")

    receipt = execute_composition(
        {"uses": "fail.pack", "id": "fail_node"},
        pack_registry={"fail.pack": _always_fail},
        catalog=(),
        max_retries=2,
        retry_backoff_s=0.0,
        continue_on_error=True,
    )
    assert receipt.ok is False
    assert calls["count"] == 3
    node_r = receipt.node_receipts[0]
    assert node_r.status == "error"
    assert node_r.error_type == "ValueError"
    assert node_r.attempts == 3
    assert node_r.error == "permanent boom"
    assert receipt.errors == ["permanent boom"]


def test_fail_closed_rejects_unknown_pack() -> None:
    with pytest.raises(UnknownPackError, match="missing.pack"):
        execute_composition(
            {"uses": "missing.pack"},
            pack_registry={},
            catalog=(),
        )


def test_fail_closed_rejects_unknown_layer_node_id() -> None:
    def _ok_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    with pytest.raises(ComposerError, match="unknown node id"):
        execute_composition(
            {
                "nodes": [{"id": "n1", "pack_id": "ok.pack"}],
                "layers": [["n1"], ["ghost_node"]],
            },
            pack_registry={"ok.pack": _ok_pack},
            catalog=(),
        )


def test_fail_closed_rejects_dangling_edge_endpoints() -> None:
    node_map = {
        "n1": {"consumes": [{"port": "x", "schema_type": "str"}], "produces": []},
    }
    with pytest.raises(ComposerError, match="unknown consumer node"):
        validate_port_bindings(
            [{"from_node": "n1", "from_port": "x", "to_node": "missing_dst", "to_port": "y"}],
            node_map,
        )
    with pytest.raises(ComposerError, match="unknown producer node"):
        validate_port_bindings(
            [{"from_node": "missing_src", "from_port": "x", "to_node": "n1", "to_port": "x"}],
            node_map,
        )


def test_fail_closed_rejects_invalid_resilience_params() -> None:
    def _ok_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    with pytest.raises(ComposerError, match="timeout_s must be positive"):
        execute_composition(
            {"uses": "ok.pack", "timeout_s": 0},
            pack_registry={"ok.pack": _ok_pack},
            catalog=(),
        )
    with pytest.raises(ComposerError, match="max_retries must be >= 0"):
        execute_composition(
            {"uses": "ok.pack", "max_retries": -1},
            pack_registry={"ok.pack": _ok_pack},
            catalog=(),
        )


def test_catalog_load_failure_emits_warning_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.smartscripts import composer_runtime

    def _boom() -> list[Any]:
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(composer_runtime, "load_port_catalog", _boom)

    receipt = execute_composition(
        {"uses": "ok.pack"},
        pack_registry={"ok.pack": lambda inputs: {"ok": True}},
        catalog=None,
    )
    assert receipt.ok is True
    assert len(receipt.warnings) == 1
    assert "load_port_catalog failed" in receipt.warnings[0]
    assert "catalog unavailable" in receipt.warnings[0]
    assert receipt.to_dict()["warnings"] == receipt.warnings


def test_agentic_engine_facade_exposes_runtime_symbols() -> None:
    assert hasattr(agentic_engine, "SmartScriptAgenticEngine")
    assert hasattr(agentic_engine, "AgenticEngineReceipt")
    assert hasattr(agentic_engine, "AgenticEngineHooks")
