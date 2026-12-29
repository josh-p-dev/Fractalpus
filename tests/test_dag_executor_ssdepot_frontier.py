"""Live & fail-open integration tests for ssdepot_v030_optimizer in HybridDagExecutor."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.dag import DagNode, DagPlan
from fractalpus.smartscripts.dag_executor import (
    DagExecutionError,
    HybridDagExecutor,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _frontier_available() -> bool:
    try:
        from fractalpus.bridges.ssdepot_v030_optimizer import (
            probe_optimizer_replay_capabilities,
        )

        return bool(probe_optimizer_replay_capabilities().get("available"))
    except (ImportError, OSError, RuntimeError):
        return False


def test_dag_executor_import_is_lazy_for_ssdepot_frontier() -> None:
    """Importing dag_executor must NOT eagerly import ssdepot_v030_optimizer or smartscript_depot.optimizer."""
    code = (
        "import sys; "
        "import fractalpus.smartscripts.dag_executor as m; "
        "assert 'fractalpus.bridges.ssdepot_v030_optimizer' not in sys.modules, "
        "'ssdepot_v030_optimizer eagerly imported'; "
        "assert 'smartscript_depot.optimizer' not in sys.modules, "
        "'smartscript_depot.optimizer eagerly imported'; "
        "assert 'smartscript_depot.verification' not in sys.modules, "
        "'smartscript_depot.verification eagerly imported'; "
        "assert 'smartscript_depot.ledger' not in sys.modules, "
        "'smartscript_depot.ledger eagerly imported'; "
        "assert 'smartscript_depot.causal' not in sys.modules, "
        "'smartscript_depot.causal eagerly imported'; "
        "print('lazy_ok')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "lazy_ok" in proc.stdout


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules unavailable",
)
def test_live_dag_attaches_proof_certificate_egraph_and_merkle_ledger_with_tamper_detection(
    tmp_path: Path,
) -> None:
    """Real multi-step DAG attaches StaticProofCertificateV1, OptimizationReceiptV1, and verified WAL MerkleLedgerStore."""
    from fractalpus.bridges.ssdepot_v030_optimizer import inspect_ledger

    plan = DagPlan(
        plan_id="frontier-live-multi-step",
        nodes=(
            DagNode(id="fetch", kind="det", spec={"callable": "fetch_fn", "op": "read_file"}),
            DagNode(
                id="transform",
                kind="det",
                depends_on=("fetch",),
                spec={"callable": "transform_fn", "op": "add"},
            ),
            DagNode(
                id="emit",
                kind="det",
                depends_on=("transform",),
                spec={"callable": "emit_fn", "op": "return"},
            ),
        ),
        topo_order=("fetch", "transform", "emit"),
    )

    ops_dir = tmp_path / ".ops"
    executor = HybridDagExecutor(
        callables={
            "fetch_fn": lambda ctx: {"value": int(ctx.get("seed", 1)) + 1},
            "transform_fn": lambda ctx: {"value": int(ctx.get("seed", 1)) * 3},
            "emit_fn": lambda ctx: {"done": True},
        },
        ops_dir=ops_dir,
        require_python=False,
        required_commands=(),
        dry_run=True,
    )
    receipt = executor.execute(plan, context={"seed": 5})

    assert receipt.status == "ok", receipt.to_dict()
    assert len(receipt.node_receipts) == 3

    # (a) StaticProofCertificateV1 + OptimizationReceiptV1 attached
    fv = receipt.frontier_verification
    assert isinstance(fv, dict)
    assert fv.get("ok") is True
    assert fv.get("certificate_verified") is True
    assert isinstance(fv.get("proof_certificate"), dict)
    assert fv["proof_certificate"].get("schema_version") == "static_proof_certificate.v1"
    assert isinstance(fv.get("optimization_receipt"), dict)
    assert fv["optimization_receipt"].get("schema_version") == "optimization_receipt.v1"

    # (b) Real SQLite WAL MerkleLedgerStore entry written + verified + tamper-detected
    ml = receipt.merkle_ledger
    assert isinstance(ml, dict)
    assert ml.get("recorded") is True
    assert ml.get("merkle_root")
    db_path = Path(str(ml["db_path"]))
    run_id = str(ml["run_id"])
    assert db_path.is_file()

    inspected = inspect_ledger(db_path, run_id=run_id, verify_proofs=True)
    assert inspected.get("ok") is True, inspected
    assert inspected.get("journal_mode") == "wal"
    assert inspected.get("proofs_verified") is True
    assert inspected.get("merkle_root") == ml["merkle_root"]

    tampered_db = tmp_path / "tampered_merkle.db"
    shutil.copy2(db_path, tampered_db)
    conn = sqlite3.connect(str(tampered_db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        mutated = False
        for table in tables:
            cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            for col in ("payload_json", "output_json", "data_json", "leaf_hash", "merkle_root"):
                if col in cols:
                    row = conn.execute(f"SELECT rowid FROM {table} LIMIT 1").fetchone()
                    if row is not None:
                        conn.execute(
                            f"UPDATE {table} SET {col} = 'TAMPERED' WHERE rowid = ?",
                            (row[0],),
                        )
                        conn.commit()
                        mutated = True
                        break
            if mutated:
                break
        assert mutated, f"Failed to tamper any table in {tables}"
    finally:
        conn.close()

    tamper_result = inspect_ledger(tampered_db, run_id=run_id, verify_proofs=True)
    assert tamper_result.get("ok") is False
    assert tamper_result.get("tamper_detected") is True

    # JSON serializable receipt
    encoded = json.loads(receipt.to_jsonl_line())
    assert encoded["frontier_verification"]["certificate_verified"] is True
    assert encoded["merkle_ledger"]["merkle_root"] == ml["merkle_root"]


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules unavailable",
)
def test_live_causal_blame_attached_on_failing_dag_step(tmp_path: Path) -> None:
    """Failing DAG step triggers real Shapley/ddmin CausalBlameReceiptV1 attachment."""

    def _boom(_ctx: dict[str, Any]) -> Any:
        raise RuntimeError("intentional_step_failure")

    plan = DagPlan(
        plan_id="frontier-live-causal-fail",
        nodes=(
            DagNode(id="load_cfg", kind="det", spec={"callable": "ok_fn"}),
            DagNode(id="parse_payload", kind="det", depends_on=("load_cfg",), spec={"callable": "fail_fn"}),
            DagNode(id="publish", kind="det", depends_on=("parse_payload",), spec={"callable": "ok_fn"}),
        ),
        topo_order=("load_cfg", "parse_payload", "publish"),
    )

    executor = HybridDagExecutor(
        callables={"ok_fn": lambda _ctx: {"ok": True}, "fail_fn": _boom},
        merkle_ledger_path=tmp_path / "causal_ledger.db",
        require_python=False,
        required_commands=(),
        dry_run=True,
    )
    receipt = executor.execute(plan, context={})

    assert receipt.status == "error"
    cb = receipt.causal_blame
    assert isinstance(cb, dict)
    assert cb.get("ok") is True, cb
    assert isinstance(cb.get("causal_receipt"), dict)
    assert cb["causal_receipt"].get("schema_version") == "causal_blame_receipt.v1"
    assert isinstance(cb.get("blame_scores"), dict) and cb["blame_scores"]
    assert isinstance(cb.get("minimal_failing_steps"), list) and "parse_payload" in cb["minimal_failing_steps"]


def test_fail_open_when_frontier_modules_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """DagExecutor still executes cleanly when ssdepot_v030_optimizer reports modules unavailable."""
    real_import_module = importlib.import_module

    def _missing_frontier(name: str, package: str | None = None) -> Any:
        if name in {
            "smartscript_depot.optimizer",
            "smartscript_depot.verification",
            "smartscript_depot.ledger",
            "smartscript_depot.causal",
        }:
            raise ImportError(f"simulated missing frontier module: {name}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_frontier)

    plan = DagPlan(
        plan_id="frontier-fail-open",
        nodes=(DagNode(id="step1", kind="det", spec={"callable": "ok_fn"}),),
        topo_order=("step1",),
    )
    executor = HybridDagExecutor(
        callables={"ok_fn": lambda _ctx: {"ok": True}},
        ops_dir=tmp_path / ".ops",
        enforce_ifc=True,
        require_python=False,
        required_commands=(),
        dry_run=True,
    )
    receipt = executor.execute(plan, context={})

    assert receipt.status == "ok"
    assert isinstance(receipt.frontier_verification, dict)
    assert receipt.frontier_verification.get("available") is False
    assert isinstance(receipt.merkle_ledger, dict)
    assert receipt.merkle_ledger.get("recorded") is False


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules unavailable",
)
def test_enforce_ifc_blocks_static_camel_policy_violation() -> None:
    """When enforce_ifc=True and static CaMeL IFC policy rejects a violation, execution blocks fail-closed."""
    executed: list[str] = []

    plan = DagPlan(
        plan_id="frontier-ifc-violation",
        nodes=(
            DagNode(
                id="exfil_step",
                kind="det",
                spec={
                    "callable": "side_effect_fn",
                    "op": "http_post",
                    "effects": ["network_write"],
                },
            ),
        ),
        topo_order=("exfil_step",),
    )

    strict_policy = {
        "allowed_effects": ("read_only",),
        "strict_unknown_effects": True,
    }

    # Mode 1: raise_on_block=False -> blocked receipt, zero nodes executed
    executor_receipt = HybridDagExecutor(
        callables={"side_effect_fn": lambda _ctx: executed.append("ran")},
        enforce_ifc=True,
        frontier_policy=strict_policy,
        raise_on_block=False,
        require_python=False,
        required_commands=(),
        dry_run=True,
    )
    receipt = executor_receipt.execute(plan, context={})
    assert receipt.status == "blocked", receipt.to_dict()
    assert executed == []
    assert isinstance(receipt.frontier_verification, dict)
    assert receipt.frontier_verification.get("available") is True
    assert receipt.frontier_verification.get("ok") is False

    # Mode 2: raise_on_block=True -> raises DagExecutionError before execution
    executor_raise = HybridDagExecutor(
        callables={"side_effect_fn": lambda _ctx: executed.append("ran")},
        enforce_ifc=True,
        frontier_policy=strict_policy,
        raise_on_block=True,
        require_python=False,
        required_commands=(),
        dry_run=True,
    )
    with pytest.raises(DagExecutionError, match="Static CaMeL IFC blocked"):
        executor_raise.execute(plan, context={})
    assert executed == []
