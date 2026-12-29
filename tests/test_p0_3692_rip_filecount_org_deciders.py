"""Regression tests for P0 #3692: Programs vs Intelligence (no file-count org deciders).

Founder invariant: NEVER amputate the discovery space.
Programs (System-0) own facts, path hygiene, safety, and disjoint locks —
never integer file-count cutoffs (len(files) > 5 or len(files) > 20).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.autopilot.ci_triage_v2 import (
    _sanitize_sniper_files,
    build_ci_triage_sniper_cmd,
    extract_suspect_files,
)
from fractalpus.bus import resolve_org_bus
from fractalpus.bus.launch import _enforce_plan_contract_gate
from fractalpus.bus_cells.role_routing_cell import _dispatch_wire_mesh_route
from fractalpus.wire_mesh_portal import route_task_python


def test_validate_sniper_scope_allows_200_disjoint_files_and_blocks_unsafe_paths() -> None:
    org_bus = resolve_org_bus()
    files = [f"fractalpus/bus/mod_{i:03d}.py" for i in range(200)]
    # Even if a legacy caller passes max_files=20, Programs never amputates valid disjoint snipers.
    result = org_bus.validate_sniper_scope(files + [files[0]], max_files=20)
    assert result == files
    assert result[0] == "fractalpus/bus/mod_000.py"
    assert result[-1] == "fractalpus/bus/mod_199.py"

    # Factual safety invariants still fail closed.
    with pytest.raises(ValueError, match="at least 1 target file"):
        org_bus.validate_sniper_scope([])

    with pytest.raises(ValueError):
        org_bus.validate_sniper_scope(["../escape/secret.py"])


def test_enforce_plan_contract_gate_does_not_block_on_file_count(tmp_path: Path) -> None:
    files = [f"fractalpus/bus/mod_{i:03d}.py" for i in range(200)]
    res = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        work_id="p0-3692-200-files",
        target_paths=files,
        planned_globs=files,
        lane_count=1,
        role="builder",
        touches_architecture=False,
    )
    assert res["ok"] is True
    assert res["skipped"] is True


def test_mesh_routes_by_subsystem_coupling_instead_of_file_count() -> None:
    isolated = route_task_python(tier="L3", gear="cruise", files=200, subsystems=1)
    assert isolated["topology"] == "SingleAgent"
    assert isolated["use_sniper_fast_lane"] is True

    coupled = route_task_python(tier="L3", gear="cruise", files=2, subsystems=2)
    assert coupled["topology"] == "Heterogeneous4Tier"
    assert coupled["use_sniper_fast_lane"] is False


def test_role_routing_wire_mesh_fallback_does_not_force_4tier_on_file_count() -> None:
    files = [f"fractalpus/bus/mod_{i:03d}.py" for i in range(200)]
    routed = _dispatch_wire_mesh_route(
        norm_lvl="l2",
        model="gemini-helium-high",
        gear="cruise",
        owned_globs=files,
        risk_high=False,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=None,
        validate_fn=lambda m: m,
        emit_ledger=False,
    )
    assert routed["topology"] == "TwoTierLean"


def test_ci_triage_v2_preserves_all_200_suspect_files_without_truncation(tmp_path: Path) -> None:
    files = [f"fractalpus/bus/mod_{i:03d}.py" for i in range(200)]
    log_text = "\n".join(f'File "{p}", line 10, in test_fn' for p in files)

    extracted, truncated = extract_suspect_files(log_text)
    assert extracted == files
    assert truncated == 0

    sanitized = _sanitize_sniper_files(files)
    assert sanitized == files

    cmd = build_ci_triage_sniper_cmd(
        pr_number=3692,
        head_sha="abcdef123456",
        check_name="pytest",
        brief_md_path=tmp_path / "brief.md",
        repo_root=tmp_path,
        suspect_files=files,
    )
    assert cmd.count("--sniper-file") == 200
