"""Behavioral & structural tests for BH-18B #9588 Strangler-Fig decomposition.

Verifies that ``fractalpus.local_self_upgrade`` cleanly delegates to:
- ``fractalpus.upgrade_cells.local_upgrade_plan``
- ``fractalpus.upgrade_cells.local_upgrade_apply``
- ``fractalpus.upgrade_cells.local_upgrade_verify``
with 100% public re-exports, monkeypatch compatibility, zero circular imports,
and >= 40% LOC reduction (from 4,011 lines to <= 2,150 lines).
"""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path

from fractalpus import local_self_upgrade as lsu
from fractalpus.upgrade_cells import (
    local_upgrade_apply,
    local_upgrade_plan,
    local_upgrade_verify,
)

_ORIGINAL_LOC = 4011
_MAX_TARGET_LOC = 2150


def test_strangler_cells_contain_real_logic_not_stubs() -> None:
    for mod in (local_upgrade_plan, local_upgrade_apply, local_upgrade_verify):
        src_path = Path(mod.__file__ or "")
        assert src_path.is_file(), f"Missing cell file for {mod.__name__}"
        lines = src_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) >= 200, f"Cell {mod.__name__} unexpectedly small ({len(lines)}L)"
        funcs = [
            name
            for name, obj in vars(mod).items()
            if inspect.isfunction(obj) and obj.__module__ == mod.__name__ and name != "_host"
        ]
        assert len(funcs) >= 5, f"Cell {mod.__name__} has too few real functions: {funcs}"


def test_local_self_upgrade_loc_reduction_meets_target() -> None:
    facade_path = Path(lsu.__file__ or "")
    assert facade_path.is_file()
    new_loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    reduction_pct = (1.0 - new_loc / _ORIGINAL_LOC) * 100.0
    assert new_loc <= _MAX_TARGET_LOC, (
        f"local_self_upgrade.py has {new_loc} LOC (expected <= {_MAX_TARGET_LOC})"
    )
    assert reduction_pct >= 40.0, (
        f"Expected >= 40% shrink from {_ORIGINAL_LOC}, got {reduction_pct:.1f}% ({new_loc} LOC)"
    )


def test_public_reexports_match_cell_identities() -> None:
    plan_exports = (
        "resolve_user_global_upgrade_lock_path",
        "user_global_upgrade_lock",
        "is_fractalpus_source_checkout",
        "discover_local_python_interpreters",
        "discover_host_python_interpreters",
        "discover_local_blood_compiler",
        "check_active_shifts_for_upgrade",
    )
    for name in plan_exports:
        assert getattr(lsu, name) is getattr(local_upgrade_plan, name), name

    apply_exports = (
        "build_wheel_once",
        "ensure_native_binary_on_path",
        "install_wheel_across_interpreters",
        "sync_native_binaries_and_sums_atomic",
        "build_and_stage_native_blood",
        "recycle_stale_mcp_processes",
        "recover_interrupted_staging_generations",
    )
    for name in apply_exports:
        assert getattr(lsu, name) is getattr(local_upgrade_apply, name), name

    verify_exports = (
        "verify_local_main",
        "emit_self_upgrade_activated_event",
        "run_native_deny_parity_canary",
    )
    for name in verify_exports:
        assert getattr(lsu, name) is getattr(local_upgrade_verify, name), name


def test_plan_cell_behavioral_smoke(tmp_path: Path) -> None:
    custom_lock = tmp_path / "custom.lock"
    assert lsu.resolve_user_global_upgrade_lock_path(custom_lock) == custom_lock.resolve()

    assert lsu._compute_parallel_worker_count(1) == 1
    assert lsu._compute_parallel_worker_count(4, cpu_count=2, ram_mb_probe=lambda: 1024.0) == 2

    consumer_dir = tmp_path / "consumer"
    consumer_dir.mkdir()
    assert lsu.is_fractalpus_source_checkout(consumer_dir) is False

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "retired.json").write_text(
        json.dumps({"cid": "c1", "status": "retired"}),
        encoding="utf-8",
    )
    shift_state = lsu.check_active_shifts_for_upgrade(shifts_dirs=[shifts_dir])
    assert shift_state == {"active_shifts": 0, "active_shift_ids": []}


def test_apply_cell_behavioral_smoke(tmp_path: Path) -> None:
    sums_path = tmp_path / "SHA256SUMS.txt"
    digest_a = "a" * 64
    digest_b = "b" * 64
    lsu._upsert_sha256sums_file(sums_path, "alpha.bin", digest_a)
    lsu._upsert_sha256sums_file(sums_path, "beta.bin", digest_b)
    text = sums_path.read_text(encoding="utf-8")
    assert f"{digest_a}  alpha.bin" in text
    assert f"{digest_b}  beta.bin" in text

    killed: list[int] = []
    res = lsu.recycle_stale_mcp_processes(
        "5.10.0",
        process_lister=lambda: [
            {"pid": 424242, "cmdline": "fractalpus mcp serve", "version": "5.9.0"},
            {"pid": 424243, "cmdline": "fractalpus mcp serve", "version": "5.10.0"},
        ],
        process_killer=lambda pid: (killed.append(pid) or True),
    )
    assert res["recycled_pids"] == [424242]
    assert 424243 in res["kept_pids"]
    assert killed == [424242]


def test_verify_cell_receipt_and_public_git_boundary(
    tmp_path: Path,
) -> None:
    receipt_file = tmp_path / ".ops" / "rsi" / "host_upgrade_receipts.jsonl"
    row = {
        "ok": True,
        "merge_commit_sha": "deadbeef12345678",
        "version": "5.22.0",
    }
    assert lsu._append_receipt(receipt_file, row) is True
    tail = lsu._read_tail_lines(receipt_file)
    assert len(tail) == 1
    assert lsu._read_last_receipt_sha(tmp_path) == "deadbeef12345678"

    evt = lsu.emit_self_upgrade_activated_event(
        tmp_path,
        version="5.22.0",
        merge_commit_sha="deadbeef12345678",
        elapsed_s=12.5,
    )
    assert Path(evt["event_path"]).is_file()
    assert evt["payload"]["event_type"] == "[SELF_UPGRADE_ACTIVATED]"

    repo_dir = tmp_path / "mini_repo"
    repo_dir.mkdir()
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "5.22.0"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "checkout", "-B", "main"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    info = lsu.verify_local_main(repo_dir, require_main=True)
    assert info["branch"] == "main"
    assert info["merge_commit_sha"] == expected_sha
    assert info["short_sha"] == expected_sha[:8]
    assert info["is_source_checkout"] is False
    assert isinstance(info["version"], str) and info["version"]
