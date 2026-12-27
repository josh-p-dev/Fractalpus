"""Tests for WN6-02: Native Blood SmartScripts portal bridge, schema coercion & Bucket-A parity."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from fractalpus.smartscripts.dag import DagNode
from fractalpus.smartscripts.native_portal_bridge import (
    ParityReceipt,
    PortalStepReceipt,
    check_bucket_a_step,
    coerce_typed_inputs,
    execute_s0_step,
    execute_v2_s0_node,
    verify_differential_parity,
)


def test_bridge_file_under_250_loc() -> None:
    bridge_path = Path("fractalpus/smartscripts/native_portal_bridge.py")
    lines = bridge_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 250, f"native_portal_bridge.py has {len(lines)} lines (> 250)"


def test_schema_coercion_all_six_types_valid() -> None:
    schema = [
        {"name": "run_id", "param_type": "string", "required": True},
        {"name": "count", "param_type": "int", "required": True},
        {"name": "ratio", "param_type": "float", "required": True},
        {"name": "dry_run", "param_type": "bool", "required": True},
        {"name": "payload", "param_type": "json", "required": True},
        {"name": "target", "param_type": "path", "required": True},
    ]
    coerced = coerce_typed_inputs(
        {
            "run_id": "0042",
            "count": "42",
            "ratio": "3.25",
            "dry_run": "yes",
            "payload": '{"ok": true, "n": 1}',
            "target": "src/keyword.blood",
        },
        schema,
    )
    assert coerced["run_id"] == "0042"
    assert isinstance(coerced["run_id"], str)
    assert coerced["count"] == 42
    assert coerced["ratio"] == pytest.approx(3.25)
    assert coerced["dry_run"] is True
    assert json.loads(coerced["payload"]) == {"ok": True, "n": 1}
    assert coerced["target"] == "src/keyword.blood"


@pytest.mark.parametrize(
    ("param_type", "bad_val"),
    [
        ("string", "abc\x00def"),
        ("int", "1.5"),
        ("int", "12abc"),
        ("int", True),
        ("float", "NaN"),
        ("float", "Infinity"),
        ("float", "-inf"),
        ("float", "not-a-float"),
        ("bool", "maybe"),
        ("json", "{bad json"),
        ("json", ""),
        ("path", "../escape.txt"),
        ("path", "config/.env"),
        ("path", "certs/tls.key"),
        ("path", "certs/server.pem"),
    ],
)
def test_schema_coercion_malformed_rejected(param_type: str, bad_val: object) -> None:
    schema = [{"name": "x", "param_type": param_type, "required": True}]
    with pytest.raises(ValueError):
        coerce_typed_inputs({"x": bad_val}, schema)


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["cat", ".env"],
        ["cat", "certs/tls.key"],
        ["cat", "certs/server.pem"],
        ["cat", "keys/.ssh/id_rsa"],
        ["cat", "app/keystore/store"],
        ["rm", "-rf", "/tmp/worktree"],
        ["rm", "-r", "-f", "/tmp/worktree"],
        ["git", "commit", "--no-verify", "-m", "msg"],
        ["git", "commit", "-n", "-m", "msg"],
        ["git", "commit", "-an", "-m", "msg"],
        ["git", "push", "--force", "origin", "main"],
        ["git", "push", "-f", "origin", "main"],
        ["git", "push", "--force-with-lease", "origin", "main"],
        ["git", "push", "origin", "+main"],
        ["bash", "-c", "echo hi"],
    ],
)
def test_bucket_a_fail_closed_never_executes_or_falls_back(bad_argv: list[str]) -> None:
    with pytest.raises(ValueError, match="bucket_a_blocked"):
        check_bucket_a_step(argv=bad_argv)

    receipt = execute_s0_step(
        {"argv": bad_argv},
        prefer_native=True,
        native_bin="/nonexistent/fractalpus-native",
    )
    assert isinstance(receipt, PortalStepReceipt)
    assert receipt.ok is False
    assert receipt.bucket_a_blocked is True
    assert receipt.fallback_used is False
    assert receipt.engine == "guard"


def test_bucket_a_allows_benign_commands_and_paths() -> None:
    check_bucket_a_step(argv=["git", "status"])
    check_bucket_a_step(argv=["git", "commit", "-m", "feat: clean"])
    check_bucket_a_step(argv=["git", "push", "origin", "feat/wn6-02"])
    check_bucket_a_step(path="src/keyword.blood")


def test_v2_dag_node_python_fallback_when_native_missing() -> None:
    node = DagNode(
        id="n_det_py",
        kind="det",
        spec={"command": [sys.executable, "-c", "print('hello-portal')"]},
    )
    receipt = execute_v2_s0_node(
        node,
        prefer_native=True,
        native_bin="/nonexistent/fractalpus-native-missing",
    )
    assert isinstance(receipt, PortalStepReceipt)
    assert receipt.ok is True
    assert receipt.exit_code == 0
    assert receipt.engine == "python"
    assert receipt.fallback_used is True
    assert receipt.fallback_reason == "native_binary_unavailable"
    assert "hello-portal" in receipt.stdout


def test_differential_parity_dry_run_and_live() -> None:
    node = DagNode(
        id="n_det_parity",
        kind="det",
        spec={
            "command": [sys.executable, "-c", "print('parity-ok')"],
            "input_schema": [{"name": "count", "param_type": "int", "required": True}],
        },
    )
    parity = verify_differential_parity(node, {"count": "7"}, dry_run=True)
    assert isinstance(parity, ParityReceipt)
    assert parity.differential_match is True
    assert parity.native.ok is True
    assert parity.python.ok is True
    assert parity.native.coerced_inputs == {"count": 7}
    assert parity.python.coerced_inputs == {"count": 7}
    d = parity.to_dict()
    assert d["differential_match"] is True
