"""Tests for the optional smartscript_depot v0.3.0+ optimizer/replay bridge and ``fractalpus replay`` CLI."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

FRONTIER_CAPABILITIES = ("optimizer", "verification", "ledger", "causal")


def _frontier_available() -> bool:
    """Return True when all four smartscript_depot frontier submodules are importable."""
    try:
        from fractalpus.bridges.ssdepot_v030_optimizer import (
            probe_optimizer_replay_capabilities,
        )

        probe = probe_optimizer_replay_capabilities()
        return bool(probe.get("available"))
    except Exception:
        return False


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_json_serializable(payload: Any) -> dict[str, Any]:
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert isinstance(decoded, dict)
    return decoded


def _assert_fail_open(payload: dict[str, Any], *, installed: bool) -> None:
    data = _assert_json_serializable(payload)
    assert data.get("installed") is installed
    assert data.get("available") is False
    assert data.get("ok") is False
    hint = data.get("missing_hint")
    assert isinstance(hint, str) and hint.strip()


def _sample_manifest() -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v1",
        "name": "trackn-optimizer-sample",
        "steps": [
            {
                "id": "fetch",
                "op": "read_file",
                "inputs": {"path": "docs/input.txt"},
                "outputs": ["raw"],
            },
            {
                "id": "normalize_a",
                "op": "add",
                "inputs": {"x": 0, "y": "raw"},
                "outputs": ["norm"],
            },
            {
                "id": "emit",
                "op": "return",
                "inputs": {"value": "norm"},
                "outputs": ["result"],
            },
        ],
    }


def _sample_observation() -> dict[str, Any]:
    return {
        "dag_id": "trackn-causal-dag",
        "run_id": "run-fail-001",
        "steps": [
            {
                "step_id": "load_cfg",
                "depends_on": [],
                "outcome": "ok",
                "duration_ms": 12.0,
            },
            {
                "step_id": "fetch_data",
                "depends_on": ["load_cfg"],
                "outcome": "ok",
                "duration_ms": 34.0,
            },
            {
                "step_id": "parse_payload",
                "depends_on": ["fetch_data"],
                "outcome": "error",
                "error": "ValueError: malformed payload",
                "duration_ms": 8.0,
            },
            {
                "step_id": "publish",
                "depends_on": ["parse_payload"],
                "outcome": "skipped",
                "duration_ms": 0.0,
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Lazy-import guarantees (fresh subprocess)
# ---------------------------------------------------------------------------


def test_bridge_import_is_lazy() -> None:
    code = (
        "import sys; "
        "import fractalpus.bridges.ssdepot_v030_optimizer as m; "
        "assert 'smartscript_depot' not in sys.modules, 'smartscript_depot eagerly imported'; "
        "assert not any(k.startswith('smartscript_depot.') for k in sys.modules); "
        "print('ok')"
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
    assert "ok" in proc.stdout


def test_replay_cmd_import_is_lazy() -> None:
    code = (
        "import sys; "
        "import fractalpus.commands.replay_cmd as m; "
        "assert 'smartscript_depot' not in sys.modules, 'smartscript_depot eagerly imported'; "
        "assert not any(k.startswith('smartscript_depot.') for k in sys.modules); "
        "assert 'fractalpus.bridges.ssdepot_v030_optimizer' not in sys.modules, "
        "'bridge eagerly imported'; "
        "print('ok')"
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
    assert "ok" in proc.stdout


# ---------------------------------------------------------------------------
# 2. Isolated wheel / <0.3 graceful fallback
# ---------------------------------------------------------------------------


def test_missing_smartscript_depot_fails_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fractalpus.bridges import ssdepot_v030_optimizer as bridge

    real_import_module = importlib.import_module

    def _raise_import_error(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot" or name.startswith("smartscript_depot."):
            raise ImportError(f"simulated missing module: {name}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _raise_import_error)

    _assert_fail_open(bridge.probe_optimizer_replay_capabilities(), installed=False)
    _assert_fail_open(bridge.optimize_and_verify_dag(_sample_manifest()), installed=False)
    _assert_fail_open(bridge.inspect_ledger(tmp_path / "missing.db"), installed=False)
    _assert_fail_open(
        bridge.diff_ledger_runs(tmp_path / "missing.db", "run_a", "run_b"),
        installed=False,
    )
    _assert_fail_open(
        bridge.run_counterfactual_blame(observation_source=_sample_observation()),
        installed=False,
    )


def test_partial_smartscript_depot_without_frontier_submodules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.bridges import ssdepot_v030_optimizer as bridge

    fake_pkg = types.ModuleType("smartscript_depot")
    fake_pkg.__version__ = "0.2.3"
    real_import_module = importlib.import_module

    def _fake_import_module(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot":
            return fake_pkg
        if name.startswith("smartscript_depot."):
            raise ImportError(f"simulated missing frontier submodule: {name}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import_module)

    probe = bridge.probe_optimizer_replay_capabilities()
    _assert_fail_open(probe, installed=True)
    caps = probe.get("capabilities")
    assert isinstance(caps, dict)
    for key in FRONTIER_CAPABILITIES:
        assert key in caps
        assert caps[key].get("available") is False


def test_dynamic_probing_does_not_gate_on_version_023(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.bridges import ssdepot_v030_optimizer as bridge

    fake_root = types.ModuleType("smartscript_depot")
    fake_root.__version__ = "0.2.3"

    submodules: dict[str, types.ModuleType] = {}
    for _key, (mod_name, symbols) in bridge.FRONTIER_CAPABILITY_PROBES.items():
        mod = types.ModuleType(mod_name)
        for sym in symbols:
            setattr(mod, sym, object())
        submodules[mod_name] = mod

    real_import_module = importlib.import_module

    def _fake_import_module(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot":
            return fake_root
        if name in submodules:
            return submodules[name]
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import_module)

    probe = bridge.probe_optimizer_replay_capabilities()
    assert probe.get("installed") is True
    assert probe.get("available") is True
    assert probe.get("ok") is True
    assert probe.get("version") == "0.2.3"
    caps = probe.get("capabilities")
    assert isinstance(caps, dict)
    for key in FRONTIER_CAPABILITIES:
        assert caps[key].get("available") is True


# ---------------------------------------------------------------------------
# 3. CLI discovery & error handling
# ---------------------------------------------------------------------------


def test_replay_command_is_registered() -> None:
    from fractalpus.commands import discover_commands

    registry = discover_commands()
    assert "replay" in registry


def test_cli_replay_status_json() -> None:
    proc = _run_cli("replay", "status", "--json")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "Traceback" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert "installed" in payload
    assert "available" in payload
    assert "ok" in payload


def test_cli_replay_inspect_nonexistent_db_fails_cleanly(tmp_path: Path) -> None:
    missing_db = tmp_path / "does_not_exist.db"
    proc = _run_cli("replay", "inspect", "--db", str(missing_db), "--json")
    assert proc.returncode == 1, proc.stdout + "\n" + proc.stderr
    assert "Traceback" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert payload.get("ok") is False
    assert not missing_db.exists()


# ---------------------------------------------------------------------------
# 4. Live unmocked E2E tests (skipped only when frontier modules unavailable)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules (optimizer/verification/ledger/causal) unavailable",
)
def test_live_optimize_and_verify_dag_and_cli(tmp_path: Path) -> None:
    from fractalpus.bridges.ssdepot_v030_optimizer import optimize_and_verify_dag

    manifest = _sample_manifest()
    result = optimize_and_verify_dag(manifest, cost_profile="balanced")
    _assert_json_serializable(result)
    assert result.get("ok") is True, result

    opt_receipt = result.get("optimization_receipt")
    assert isinstance(opt_receipt, dict)
    assert opt_receipt.get("schema_version") == "optimization_receipt.v1"
    assert isinstance(opt_receipt.get("sha256_digest"), str) and opt_receipt["sha256_digest"]

    cert = result.get("proof_certificate")
    assert isinstance(cert, dict)
    assert cert.get("schema_version") == "static_proof_certificate.v1"
    assert result.get("certificate_verified") is True

    dag_file = tmp_path / "dag.json"
    dag_file.write_text(json.dumps(manifest), encoding="utf-8")
    proc = _run_cli("replay", "optimize", str(dag_file), "--json")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    cli_payload = json.loads(proc.stdout)
    assert cli_payload.get("ok") is True
    assert cli_payload.get("certificate_verified") is True


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules (optimizer/verification/ledger/causal) unavailable",
)
def test_live_merkle_ledger_inspect_tamper_diff_and_cli(tmp_path: Path) -> None:
    from fractalpus.bridges.ssdepot_v030_optimizer import (
        diff_ledger_runs,
        inspect_ledger,
    )
    from smartscript_depot.ledger import (
        MerkleLedgerStore,
        ReplayStepSpec,
        TimeTravelReplayEngine,
    )

    db_path = tmp_path / "merkle_ledger.db"
    store = MerkleLedgerStore(db_path)
    try:
        engine = TimeTravelReplayEngine(store)
        run_a = engine.record_run(
            [
                ReplayStepSpec(step_id="s1", fn=lambda x: {"v": int(x["v"]) + 1}, op_id="read"),
                ReplayStepSpec(
                    step_id="s2",
                    fn=lambda x: {"v": int(x["v"]) * 2},
                    op_id="transform",
                    depends_on=("s1",),
                ),
            ],
            {"v": 1},
            script_id="trackn_demo",
            run_id="run-trackn-a",
        )
        run_b = engine.record_run(
            [
                ReplayStepSpec(step_id="s1", fn=lambda x: {"v": int(x["v"]) + 1}, op_id="read"),
                ReplayStepSpec(
                    step_id="s2",
                    fn=lambda x: {"v": int(x["v"]) * 10},
                    op_id="transform",
                    depends_on=("s1",),
                ),
            ],
            {"v": 1},
            script_id="trackn_demo",
            run_id="run-trackn-b",
        )
        run_a_id = getattr(run_a, "run_id", "run-trackn-a")
        run_b_id = getattr(run_b, "run_id", "run-trackn-b")
    finally:
        store.close()

    # List runs & check WAL mode
    listing = inspect_ledger(db_path)
    _assert_json_serializable(listing)
    assert listing.get("ok") is True, listing
    assert listing.get("journal_mode") == "wal"
    listed_ids = {
        r.get("run_id") if isinstance(r, dict) else r for r in listing.get("runs", [])
    }
    assert run_a_id in listed_ids
    assert run_b_id in listed_ids

    # Inspect run_a with Merkle inclusion proofs
    inspected = inspect_ledger(db_path, run_id=run_a_id, verify_proofs=True)
    _assert_json_serializable(inspected)
    assert inspected.get("ok") is True, inspected
    assert inspected.get("proofs_verified") is True
    assert inspected.get("inclusion_proofs_checked", 0) >= 1

    # Diff run_a vs run_b
    diffed = diff_ledger_runs(db_path, run_a_id, run_b_id)
    _assert_json_serializable(diffed)
    assert diffed.get("ok") is True, diffed
    assert isinstance(diffed.get("diff_receipt"), dict)

    # CLI inspect & diff
    proc_inspect = _run_cli(
        "replay", "inspect", "--db", str(db_path), "--run-id", run_a_id, "--json"
    )
    assert proc_inspect.returncode == 0, proc_inspect.stderr or proc_inspect.stdout
    assert json.loads(proc_inspect.stdout).get("ok") is True

    proc_diff = _run_cli(
        "replay", "diff", run_a_id, run_b_id, "--db", str(db_path), "--json"
    )
    assert proc_diff.returncode == 0, proc_diff.stderr or proc_diff.stdout
    assert json.loads(proc_diff.stdout).get("ok") is True

    # Tamper test on a copy so original DB remains clean
    tampered_db = tmp_path / "merkle_ledger_tampered.db"
    shutil.copy2(db_path, tampered_db)
    conn = sqlite3.connect(str(tampered_db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        tampered = False
        for table in tables:
            cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            for candidate in ("payload_json", "output_json", "data_json", "leaf_hash", "merkle_root"):
                if candidate in cols:
                    row = conn.execute(f"SELECT rowid FROM {table} LIMIT 1").fetchone()
                    if row is not None:
                        conn.execute(
                            f"UPDATE {table} SET {candidate} = 'TAMPERED' WHERE rowid = ?",
                            (row[0],),
                        )
                        conn.commit()
                        tampered = True
                        break
            if tampered:
                break
        assert tampered, f"Could not find a tamperable row in tables: {tables}"
    finally:
        conn.close()

    tamper_check = inspect_ledger(tampered_db, run_id=run_a_id, verify_proofs=True)
    _assert_json_serializable(tamper_check)
    assert tamper_check.get("ok") is False
    assert tamper_check.get("tamper_detected") is True


@pytest.mark.skipif(
    not _frontier_available(),
    reason="smartscript_depot frontier submodules (optimizer/verification/ledger/causal) unavailable",
)
def test_live_causal_blame_and_cli(tmp_path: Path) -> None:
    from fractalpus.bridges.ssdepot_v030_optimizer import run_counterfactual_blame

    obs = _sample_observation()
    result = run_counterfactual_blame(observation_source=obs)
    _assert_json_serializable(result)
    assert result.get("ok") is True, result

    receipt = result.get("causal_receipt")
    assert isinstance(receipt, dict)
    assert receipt.get("schema_version") == "causal_blame_receipt.v1"
    assert receipt.get("ranked_attributions")
    assert receipt.get("minimal_failing_subset")

    obs_file = tmp_path / "observation.json"
    obs_file.write_text(json.dumps(obs), encoding="utf-8")
    proc = _run_cli(
        "replay", "counterfactual", "--observation", str(obs_file), "--json"
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    cli_payload = json.loads(proc.stdout)
    assert cli_payload.get("ok") is True
    assert cli_payload.get("causal_receipt", {}).get("schema_version") == "causal_blame_receipt.v1"
