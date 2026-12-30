"""Behavioral tests for Ghost Hands <-> Pure-Blood S0 fabric runtime wiring."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.gh_fabric_wire_cmd import (
    COMMAND_SPEC,
    cmd_gh_fabric_wire,
    register_parser,
)
from fractalpus.ghost_hands.fabric_runtime_wiring import (
    DirtyTileRingAdapter,
    GhostHandsFabricRuntime,
    benchmark_fabric_wiring,
    derive_dynamic_seat_concurrency,
    fabric_status,
    run_fabric_cycle,
    verify_fabric_wiring,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FABRIC_MODULE_PATH = REPO_ROOT / "fractalpus" / "ghost_hands" / "fabric_runtime_wiring.py"
CLI_MODULE_PATH = REPO_ROOT / "fractalpus" / "commands" / "gh_fabric_wire_cmd.py"
VALID_BACKENDS = {"blood_s0", "python_fallback"}
BANNED_CAP_TOKENS = ("MAX_SEATS", "MAX_WORKERS", "HARD_CAP_", "clamp_")


def _collect_imported_roots(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _make_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    return parser


def _run_cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    parser = _make_cli_parser()
    args = parser.parse_args(argv)
    rc = cmd_gh_fabric_wire(args)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return rc, payload


def test_end_to_end_cycle_and_conflict_enforcement() -> None:
    with GhostHandsFabricRuntime(force_fallback=True) as runtime:
        acq = runtime.acquire_seat(
            agent_id="agent-alpha",
            seat_id="seat-1",
            hwnd="0xA1B2",
            profile_dir="profile-alpha",
        )
        assert acq["ok"] is True
        lease_token = str(acq["lease"]["lease_token"])
        assert lease_token

        # Duplicate seat_id conflict
        dup_seat = runtime.acquire_seat(
            agent_id="agent-beta",
            seat_id="seat-1",
            hwnd="0xC3D4",
            profile_dir="profile-beta",
        )
        assert dup_seat["ok"] is False
        assert dup_seat["status"] == "LEASE_CONFLICT"

        # Duplicate hwnd conflict
        dup_hwnd = runtime.acquire_seat(
            agent_id="agent-beta",
            seat_id="seat-2",
            hwnd="0xA1B2",
            profile_dir="profile-beta",
        )
        assert dup_hwnd["ok"] is False
        assert dup_hwnd["status"] == "LEASE_CONFLICT"

        # Duplicate profile_dir conflict
        dup_profile = runtime.acquire_seat(
            agent_id="agent-beta",
            seat_id="seat-2",
            hwnd="0xC3D4",
            profile_dir="profile-alpha",
        )
        assert dup_profile["ok"] is False
        assert dup_profile["status"] == "LEASE_CONFLICT"

        # Push & consume dirty tiles via DirtyTileRingAdapter
        ring = DirtyTileRingAdapter(force_fallback=True)
        push_a = ring.push(
            "seat-1",
            {"t0": "aaa111", "t1": "bbb222"},
            uia_hash="uia-1",
            vision_hash="vis-1",
            timestamp_ms=1000,
        )
        assert push_a["ok"] is True
        assert isinstance(push_a["digest"], str)
        assert len(push_a["digest"]) == 16

        # Deterministic digest for identical sequence & payload
        ring.reset()
        push_b = ring.push(
            "seat-1",
            {"t0": "aaa111", "t1": "bbb222"},
            uia_hash="uia-1",
            vision_hash="vis-1",
            timestamp_ms=1000,
        )
        assert push_b["digest"] == push_a["digest"]

        hit = ring.consume(seat_id="seat-1", limit=1)
        assert hit["ok"] is True
        assert hit["hit"] is True
        assert hit["count"] == 1

        miss = ring.consume(seat_id="seat-1", limit=1)
        assert miss["ok"] is True
        assert miss["hit"] is False
        assert miss["count"] == 0

        stats = ring.stats()
        assert stats["hits"] == 1
        assert stats["misses"] == 1

        # Commit Merkle delta & verify deterministic root change
        m1 = runtime.commit_merkle_delta(
            "seat-1",
            {"t0": "aaa111", "t1": "bbb222"},
            uia_hash="uia-1",
            vision_hash="vis-1",
        )
        assert m1["ok"] is True
        assert len(m1["root_hash"]) == 16
        int(m1["root_hash"], 16)
        assert m1["proof_verified"] is True

        m2 = runtime.commit_merkle_delta(
            "seat-1",
            {"t0": "aaa111", "t1": "ccc333"},
            uia_hash="uia-1",
            vision_hash="vis-2",
        )
        assert m2["ok"] is True
        assert len(m2["root_hash"]) == 16
        assert m2["proof_verified"] is True
        assert m2["root_hash"] != m1["root_hash"]

        # Renew, release, and re-acquire after release
        renewed = runtime.renew_seat(lease_token=lease_token, agent_id="agent-alpha")
        assert renewed["ok"] is True

        released = runtime.release_seat(lease_token=lease_token, agent_id="agent-alpha")
        assert released["ok"] is True

        reacq = runtime.acquire_seat(
            agent_id="agent-beta",
            seat_id="seat-1",
            hwnd="0xA1B2",
            profile_dir="profile-alpha",
        )
        assert reacq["ok"] is True
        reacq_token = str(reacq["lease"]["lease_token"])
        assert runtime.release_seat(lease_token=reacq_token, agent_id="agent-beta")["ok"] is True


def test_run_perception_cycle_and_receipt_jsonl(tmp_path: Path) -> None:
    receipt_file = tmp_path / "receipts.jsonl"
    result = run_fabric_cycle(
        agent_id="agent-receipt",
        seat_id="seat-receipt",
        tiles={"t0": "deadbeef", "t1": "cafebabe"},
        hwnd="0xR001",
        profile_dir="profile-receipt",
        force_fallback=True,
        receipt_path=receipt_file,
    )
    assert result["ok"] is True
    assert result["elapsed_ms"] >= 0
    assert len(result["merkle_root"]) == 16
    int(result["merkle_root"], 16)
    assert result["proof_verified"] is True
    assert result["ring_hit"] is True
    assert result["receipt_written"] is True

    bridges = result["bridges"]
    for key in ("seat_lease", "world_merkle", "world_ring_shm"):
        assert key in bridges
        assert bridges[key] in VALID_BACKENDS

    assert receipt_file.is_file()
    lines = [ln for ln in receipt_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    persisted = json.loads(lines[0])
    assert persisted["merkle_root"] == result["merkle_root"]
    assert persisted["proof_verified"] is True


def test_dynamic_os_headroom_and_zero_invented_caps() -> None:
    headroom = derive_dynamic_seat_concurrency()
    assert headroom["recommended_seats"] >= 1
    assert headroom["derivation"] == "os_headroom"
    assert headroom["invented_cap"] is False
    assert headroom["cpu_cores"] >= 1
    assert headroom["available_ram_mb"] > 0

    source = FABRIC_MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(FABRIC_MODULE_PATH))
    defined_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined_names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined_names.add(node.id)

    for name in defined_names:
        for banned in BANNED_CAP_TOKENS:
            assert banned not in name, f"Found invented cap identifier {name!r} matching {banned!r}"


def test_cli_command_spec_and_subcommands(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    assert COMMAND_SPEC.name == "gh-fabric-wire"
    assert COMMAND_SPEC.handler is cmd_gh_fabric_wire

    receipt_file = tmp_path / "cli_receipts.jsonl"

    rc_status, status_payload = _run_cli_json(
        ["gh-fabric-wire", "status", "--force-fallback", "--json"],
        capsys,
    )
    assert rc_status == 0
    assert status_payload["ok"] is True

    rc_verify, verify_payload = _run_cli_json(
        ["gh-fabric-wire", "verify", "--force-fallback", "--json"],
        capsys,
    )
    assert rc_verify == 0
    assert verify_payload["ok"] is True

    rc_bench, bench_payload = _run_cli_json(
        [
            "gh-fabric-wire",
            "benchmark",
            "--iterations",
            "5",
            "--tiles-per-cycle",
            "2",
            "--force-fallback",
            "--json",
        ],
        capsys,
    )
    assert rc_bench == 0
    assert bench_payload["ok"] is True
    assert bench_payload["iterations"] == 5

    rc_cycle, cycle_payload = _run_cli_json(
        [
            "gh-fabric-wire",
            "cycle",
            "--agent-id",
            "cli-agent",
            "--seat-id",
            "cli-seat",
            "--tile",
            "t0=abc123",
            "--receipt-path",
            str(receipt_file),
            "--force-fallback",
            "--json",
        ],
        capsys,
    )
    assert rc_cycle == 0
    assert cycle_payload["ok"] is True


def test_cli_subprocess_verify_json() -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, "scripts/fractalpus_cli.py", "gh-fabric-wire", "verify", "--json"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True


def test_module_helpers_smoke() -> None:
    status = fabric_status(force_fallback=True)
    assert status["ok"] is True
    verify = verify_fabric_wiring(force_fallback=True)
    assert verify["ok"] is True
    bench = benchmark_fabric_wiring(iterations=5, tiles_per_cycle=2, force_fallback=True)
    assert bench["ok"] is True


def test_live_commands_registry_discovers_and_dispatches_gh_fabric_wire(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import (
        discover_commands,
        get_command_spec,
        register_all_commands,
    )

    discovered = discover_commands()
    assert "gh-fabric-wire" in discovered
    spec = get_command_spec("gh-fabric-wire")
    assert spec is not None
    assert spec.name == "gh-fabric-wire"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_commands(subparsers)

    args = parser.parse_args(["gh-fabric-wire", "verify", "--force-fallback", "--json"])
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert "bridges" in payload
    for key in ("seat_lease", "world_merkle", "world_ring_shm"):
        assert key in payload["bridges"]
        assert payload["bridges"][key] in VALID_BACKENDS


def test_clean_wheel_imports_no_scripts() -> None:
    for path in (FABRIC_MODULE_PATH, CLI_MODULE_PATH):
        roots = _collect_imported_roots(path)
        assert "scripts" not in roots, f"{path.name} must not import scripts: {sorted(roots)}"
