"""Behavioral tests for fractalpus.do_router, do_cells, and `fractalpus do` CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.do_cmd import cmd_do, register_parser
from fractalpus.do_cells import discover_cells
from fractalpus.do_cells.pin_rollback import PinRollbackManager
from fractalpus.do_cells.s0_precision_leaf import (
    EscapeLeaseManager,
    is_precision_read_only,
    try_s0_fast_path,
)
from fractalpus.do_cells.s1_router_cell import get_depot_runtime
from fractalpus.do_router import dispatch_do

try:
    from smartscript_depot.constitution.kernel import verify_receipt
except ImportError:
    verify_receipt = None

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_do_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    return parser.parse_args(argv)


def test_do_router_loc_gate() -> None:
    router_path = REPO_ROOT / "fractalpus" / "do_router.py"
    lines = router_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 250, f"do_router.py exceeded 250 LOC gate: {len(lines)}"


def test_discover_cells_ordering_and_optional_tolerance(tmp_path: Path) -> None:
    cells = discover_cells()
    names = [c["name"] for c in cells]
    assert "s0_precision_leaf" in names
    assert "s1_router_cell" in names
    assert "pin_rollback" in names
    keys = [(c["priority"], c["name"]) for c in cells]
    assert keys == sorted(keys)

    # Custom directory with one broken optional cell and one valid cell
    (tmp_path / "broken_cell.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    (tmp_path / "valid_cell.py").write_text(
        'CELL_META = {"name": "valid_cell", "phase": "guard", "priority": 5}\n'
        'def handle(ctx):\n'
        '    return {"ok": True}\n',
        encoding="utf-8",
    )
    errors: list[dict[str, str]] = []
    custom = discover_cells(cells_dir=tmp_path, record_errors=errors)
    assert [c["name"] for c in custom] == ["valid_cell"]
    assert len(errors) == 1
    assert errors[0]["module"] == "broken_cell"
    assert "boom" in errors[0]["error"]


def test_s0_precision_leaf_100_call_p95_benchmark() -> None:
    intent = "git status"
    cache_key = hashlib.sha256(f"{intent}||False".encode()).hexdigest()
    cache = {cache_key: {"cached": True}}
    latencies_ms: list[float] = []
    for _ in range(100):
        t0 = time.perf_counter()
        res = try_s0_fast_path({"intent": intent, "scope": {"target_paths": []}, "constraints": {"dry_run": False}}, cache=cache)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res is not None
        assert res["route"] == "S0_FAST_PATH"
        assert res["llm_calls"] == 0
    latencies_ms.sort()
    p95 = latencies_ms[94]
    print(f"\nS0 precision leaf 100-call p95: {p95:.4f} ms")
    assert p95 < 5.0


def test_s0_precision_leaf_rejects_mutating_and_chained() -> None:
    for ok_cmd in (
        "git status",
        "git diff",
        "git log",
        "read_file foo.py",
        "pytest -k test_x",
        "blood check",
        "Get-Process",
    ):
        assert is_precision_read_only(ok_cmd) is True, f"Expected allowed: {ok_cmd}"

    for bad_cmd in (
        "git status && rm -rf /",
        "git status; del foo",
        "git push origin main",
        "git reset --hard",
        "git checkout -- .",
        "echo hi > x",
    ):
        assert is_precision_read_only(bad_cmd) is False, f"Expected rejected: {bad_cmd}"


def test_escape_lease_manager_mints_on_second_no_match(tmp_path: Path) -> None:
    mgr = EscapeLeaseManager(tmp_path)
    first = mgr.record_no_match("NO_MATCHING_CAPABILITY", "do exotic thing", ["src/a.py"])
    assert first["lease_minted"] is False
    assert first["consecutive_count"] == 1
    assert first["lease"] is None

    second = mgr.record_no_match("NO_MATCHING_CAPABILITY", "do exotic thing", ["src/a.py"])
    assert second["lease_minted"] is True
    assert second["consecutive_count"] == 2
    lease = second["lease"]
    assert lease is not None
    assert lease["turns"] == 1
    assert lease["error_sig"] == "NO_MATCHING_CAPABILITY"

    gaps_file = tmp_path / "capability_gaps.jsonl"
    assert gaps_file.is_file()
    lines = [json.loads(line) for line in gaps_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["event"] == "capability_gap"
    assert lines[0]["error_sig"] == "NO_MATCHING_CAPABILITY"


def test_pin_rollback_and_circuit_breaker(tmp_path: Path) -> None:
    pin_path = tmp_path / "smartscripts" / "active_do.pin.json"
    pin_mgr = PinRollbackManager(pin_path=pin_path)
    pin_mgr.pin_version("sha_v1")
    pin_mgr.pin_version("sha_v2")
    assert pin_mgr.load_pin()["previous_sha256"] == "sha_v1"

    def _boom(_state: Any, _questions: Any) -> Any:
        raise RuntimeError("s1 crash")

    r1 = dispatch_do("refactor module safely", ops_dir=tmp_path, pin_manager=pin_mgr, ask_fn=_boom, receipt_secret="k")
    assert r1["status"] == "error"
    assert r1["rolled_back"] is False

    r2 = dispatch_do("refactor module safely", ops_dir=tmp_path, pin_manager=pin_mgr, ask_fn=_boom, receipt_secret="k")
    assert r2["status"] == "error"
    assert r2["rolled_back"] is True
    assert r2["circuit_open"] is True
    assert r2["stage_fallback"] == 1
    assert pin_mgr.load_pin()["active_sha256"] == "sha_v1"

    r3 = dispatch_do("refactor module safely", ops_dir=tmp_path, pin_manager=pin_mgr, ask_fn=_boom, receipt_secret="k")
    assert r3["status"] == "ok"
    assert r3["route"] == "STAGE1_PASSTHROUGH"
    assert r3["circuit_open"] is True


def test_offline_missing_keys_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Warm cell discovery once so CI measures steady-state S0 dispatch latency, not cold module imports.
    dispatch_do("git status", ops_dir=tmp_path, receipt_secret="k")

    t0 = time.perf_counter()
    s0 = dispatch_do("git status", ops_dir=tmp_path, receipt_secret="k")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert s0["route"] == "S0_FAST_PATH"
    assert elapsed_ms < 10.0

    s1 = dispatch_do("deploy service with complex migration", ops_dir=tmp_path, receipt_secret="k")
    assert s1["status"] == "INTELLIGENCE_UNAVAILABLE"
    assert s1["route"] == "INTELLIGENCE_UNAVAILABLE"


def test_s1_routing_calibrated_decisions(tmp_path: Path) -> None:
    cases = [
        (
            {
                "route_action": "ROUTE_TO_EXISTING",
                "existing_fit_confidence": 0.92,
                "composition_tractable": 0.8,
                "authority_fence_clear": 0.95,
                "non_convergence_risk": 0.1,
                "friction_fuel_worth_harvesting": 0.2,
            },
            "ROUTE_TO_EXISTING",
            "ok",
        ),
        (
            {
                "route_action": "AUTO_COMPOSE_NOW",
                "existing_fit_confidence": 0.60,
                "composition_tractable": 0.85,
                "authority_fence_clear": 0.90,
                "non_convergence_risk": 0.2,
                "friction_fuel_worth_harvesting": 0.7,
            },
            "AUTO_COMPOSE_NOW",
            "ok",
        ),
        (
            {
                "route_action": "PASS_THROUGH",
                "existing_fit_confidence": 0.30,
                "composition_tractable": 0.30,
                "authority_fence_clear": 0.90,
                "non_convergence_risk": 0.2,
                "friction_fuel_worth_harvesting": 0.9,
            },
            "PASS_THROUGH",
            "ok",
        ),
        (
            {
                "route_action": "ROUTE_TO_EXISTING",
                "existing_fit_confidence": 0.95,
                "composition_tractable": 0.90,
                "authority_fence_clear": 0.20,
                "non_convergence_risk": 0.90,
                "friction_fuel_worth_harvesting": 0.1,
            },
            "HOLD",
            "hold",
        ),
    ]
    for answers, expected_route, expected_status in cases:
        res = dispatch_do(
            "run calibrated workflow",
            ops_dir=tmp_path,
            ask_fn=lambda _s, _q, ans=answers: ans,
            receipt_secret="k",
        )
        assert res["route"] == expected_route
        assert res["status"] == expected_status


def test_get_depot_runtime() -> None:
    if verify_receipt is None:
        pytest.skip("smartscript_depot not installed")
    rt = get_depot_runtime()
    assert rt["DagExecutor"] is not None
    assert rt["PackRegistry"] is not None
    assert rt["ConstitutionKernel"] is not None
    assert isinstance(rt["has_algebra"], bool)


def test_receipt_hmac_verification_and_tamper_detection(tmp_path: Path) -> None:
    if verify_receipt is None:
        pytest.skip("smartscript_depot not installed")
    receipt = dispatch_do("git status", ops_dir=tmp_path, receipt_secret="test-key-123")
    assert verify_receipt(receipt, "test-key-123") is True

    tampered = dict(receipt)
    tampered["route"] = "TAMPERED_ROUTE"
    assert verify_receipt(tampered, "test-key-123") is False


def test_dispatch_do_nested_scope_and_dry_run_cache_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Mutating/chained target_paths inside nested do.request.v1 scope must NOT hit S0_FAST_PATH
    unsafe = dispatch_do(
        "git status",
        target_paths=["a; rm -rf /"],
        ops_dir=tmp_path,
        receipt_secret="k",
    )
    assert unsafe["route"] != "S0_FAST_PATH"

    # dry_run=True vs dry_run=False inside nested constraints must yield distinct cache keys
    r_dry = dispatch_do("git status", dry_run=True, ops_dir=tmp_path, receipt_secret="k")
    r_live = dispatch_do("git status", dry_run=False, ops_dir=tmp_path, receipt_secret="k")
    assert r_dry["cache_key"] != r_live["cache_key"]


def test_s1_missing_authority_fence_fails_closed_hold(tmp_path: Path) -> None:
    res = dispatch_do(
        "run workflow without authority_fence_clear",
        ops_dir=tmp_path,
        ask_fn=lambda _s, _q: {
            "route_action": "ROUTE_TO_EXISTING",
            "existing_fit_confidence": 0.99,
            "composition_tractable": 0.99,
            "non_convergence_risk": 0.01,
            "friction_fuel_worth_harvesting": 0.1,
        },
        receipt_secret="k",
    )
    assert res["route"] == "HOLD"
    assert res["status"] == "hold"


def test_cli_do_and_stage_demote(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # 1. do "git status" --json
    args_ok = _parse_do_args(["do", "git status", "--ops-dir", str(tmp_path), "--json"])
    assert cmd_do(args_ok) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["route"] == "S0_FAST_PATH"

    # 2. do "complex mutating request" --json with keys unset
    args_unavail = _parse_do_args(["do", "complex mutating request", "--ops-dir", str(tmp_path), "--json"])
    rc_unavail = cmd_do(args_unavail)
    assert rc_unavail != 0
    out_unavail = json.loads(capsys.readouterr().out)
    assert out_unavail["status"] == "INTELLIGENCE_UNAVAILABLE"

    # 3. do stage --status --ops-dir <tmp> --json
    args_status = _parse_do_args(["do", "stage", "--status", "--ops-dir", str(tmp_path), "--json"])
    assert cmd_do(args_status) == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["status"] == "ok"

    # 4. do stage --demote --to 0 --reason "test" --ops-dir <tmp> --json
    args_demote = _parse_do_args(["do", "stage", "--demote", "--to", "0", "--reason", "test", "--ops-dir", str(tmp_path), "--json"])
    t0 = time.perf_counter()
    assert cmd_do(args_demote) == 0
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    out_demote = json.loads(capsys.readouterr().out)
    assert out_demote["stage"] == 0
    assert elapsed_ms < 100.0

    # Verify persisted stage == 0
    stage_file = tmp_path / "smartscripts" / "capability_stages.json"
    assert stage_file.is_file()
    persisted = json.loads(stage_file.read_text(encoding="utf-8"))
    assert persisted["stage"] == 0
