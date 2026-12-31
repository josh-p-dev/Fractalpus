"""Behavioral contract tests for direct L3 sniper routing, glob fencing, and A2-3 concurrency.

Covers:
(a) Disjoint 150-file single-subsystem codemod routes direct_l3_sniper (L3, is_sniper=True,
    role="builder", use_jev=False, 1 boot, 0 L2/L3 file-count guard blocks) and
    sniper_max_files=None in fractal_topology_guard.handle_payload does not raise TypeError.
(b) 2-file cross-subsystem coupled diff routes four_tier.
(c) Overlapping glob fails closed in blood_dispatch_bridge and batch_reserve.
(d) Stalled RPC timeout (Future.cancel() == False) + immediate retry on same glob admits <= 1
    writer (reservation held in reconciling with monotonic fencing_token; settles cleanly on
    no-CID failure or reconciles to launched on late CID).
(e) A2-3: batch_dispatch._resolve_rpc_concurrency has no 2*cpu_count cap and per-lane
    deadlines start at lane admission, not batch start.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import threading
import time
import types
from typing import Any

import pytest

from fractalpus.bus import blood_dispatch_bridge
from fractalpus.bus.launch_cells import (
    batch_dispatch,
    batch_preflight,
    batch_reserve,
    single_dispatch,
    single_prepare,
)
from hooks import fractal_topology_guard
from scripts import org_bus

_TEST_WORKER_MODEL = "test-worker-model"


def _wait_for(predicate, *, timeout_s: float = 3.0, interval_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return bool(predicate())


def _make_launch_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "slot": "",
        "title": "",
        "level": "",
        "role": "",
        "tags": "",
        "model": "",
        "epic": "",
        "issue": "",
        "parent_issue": "",
        "standalone_issue": "",
        "parent_cid": "",
        "allow_unverified_parent": False,
        "allow_peer_takeover": False,
        "allow_l0_model": False,
        "no_gh_issue": True,
        "no_worktree": True,
        "no_jev": False,
        "use_jev": False,
        "force_jev": False,
        "no_auto_overlay": True,
        "no_central_index": True,
        "ignore_disk_guard": True,
        "disk_warn_gb": None,
        "disk_block_gb": None,
        "project_id": "proj-test",
        "repo_root": "",
        "output_dir": "",
        "shifts_dir": "",
        "brief_file": "",
        "handoff_from_cid": "",
        "handoff_file": "",
        "owned_glob": [],
        "sniper": False,
        "sniper_file": [],
        "wave_id": "",
        "goal": False,
        "retire_old_cid": "",
        "auto_role_layer": False,
        "overlay": None,
        "squad_id": "",
        "hat_ids": (),
        "specialist_id": "",
        "max_concurrent_rpcs": None,
        "plan_contract": None,
        "red_handoff": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _write_manifest(path: pathlib.Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _read_manifest(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _build_minimal_verified_preflight(
    entry: dict[str, Any],
    *,
    out_dir: pathlib.Path,
    brief_path: pathlib.Path,
    pcp_level: str = "L3",
    pcp_role: str = "builder",
) -> dict[str, dict[str, Any]]:
    slot = str(entry["slot"])
    return {
        slot: {
            "gh_key": (pcp_level, "", "", "", True, False),
            "goal_key": (entry.get("goal_directive"), entry.get("goal"), entry.get("goal_mode")),
            "lane_contract_key": (
                entry.get("role"),
                tuple(entry.get("owned_globs") or ()),
                entry.get("read_only"),
                tuple(entry.get("tags") or ()),
                entry.get("touches_architecture"),
            ),
            "entry": dict(entry),
            "out_dir": out_dir,
            "brief_path": str(brief_path),
            "brief_text": brief_path.read_text(encoding="utf-8"),
            "pool_plan": None,
            "tags": list(entry.get("tags") or []),
            "norm_bus_lvl": pcp_level.lower(),
            "pcp_level": pcp_level,
            "pcp_role": pcp_role,
            "pcp_engine_role": pcp_role,
            "parent_issue_val": "",
            "epic_val": "",
            "ticket_val": "",
            "no_gh": True,
            "resolved_model": _TEST_WORKER_MODEL,
            "manifest_parent_cid": "",
        }
    }


# ---------------------------------------------------------------------------
# Contract (a): 150-file single-subsystem codemod -> direct_l3_sniper
# ---------------------------------------------------------------------------


def test_contract_a_150_file_single_subsystem_routes_direct_l3_sniper() -> None:
    globs = [f"fractalpus/bus/mod_{i:03d}.py" for i in range(150)]
    res = blood_dispatch_bridge.route_sniper_or_four_tier(
        "sniper-codemod-150",
        owned_globs=globs,
    )
    assert res["ok"] is True
    assert res["allowed"] is True
    assert res["route"] == "direct_l3_sniper"
    assert res["level"] == "L3"
    assert res["is_sniper"] is True
    assert res["role"] == "builder"
    assert res["glob_count"] == 150
    assert res["distinct_subsystems"] == ["fractalpus"]
    assert res["conflicts"] == []


def test_contract_a_topology_guard_null_sniper_max_files_and_150_l3_sniper_edits(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sniper_max_files=None does not raise TypeError and allows 150 declared L3 sniper edits."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {
                    "enforce_topology_hook": True,
                    "sniper_max_files": None,
                    "l2_enforce_mode": "strict",
                }
            }
        ),
        encoding="utf-8",
    )

    l3_cid = "cid-l3-sniper-150"
    (shifts_dir / f"{l3_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": l3_cid,
                "level": "L3",
                "sniper": True,
                "owned_globs": ["fractalpus/bus/**"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    # Cache static config reads and pure path-key normalization across the 155-call loop
    # so we test all 150 edits through the real handle_payload path without O(N^2) Win32
    # Path.resolve() syscalls or 900+ deepcopy config merges.
    from hooks.guards import l2_delegation
    from scripts import config_loader, pcp_engine

    _real_load_config = config_loader.load_config
    _cfg_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _cached_load_config(*a: Any, **kw: Any) -> dict[str, Any]:
        key = (a, tuple(sorted(kw.items())))
        if key not in _cfg_cache:
            _cfg_cache[key] = _real_load_config(*a, **kw)
        return _cfg_cache[key]

    monkeypatch.setattr(config_loader, "load_config", _cached_load_config)

    _real_load_org_config = pcp_engine.load_org_config
    _org_cfg_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _cached_load_org_config(*a: Any, **kw: Any) -> dict[str, Any]:
        key = (a, tuple(sorted(kw.items())))
        if key not in _org_cfg_cache:
            _org_cfg_cache[key] = _real_load_org_config(*a, **kw)
        return _org_cfg_cache[key]

    monkeypatch.setattr(pcp_engine, "load_org_config", _cached_load_org_config)

    _real_tracking_key = l2_delegation._sniper_edit_tracking_key
    _key_cache: dict[tuple[Any, ...], Any] = {}

    def _cached_tracking_key(raw_path: Any, ws_root: Any, payload: dict[str, Any]) -> Any:
        key = (str(raw_path), str(ws_root), payload.get("conversation_id"), payload.get("cwd"))
        if key not in _key_cache:
            _key_cache[key] = _real_tracking_key(raw_path, ws_root, payload)
        return _key_cache[key]

    monkeypatch.setattr(l2_delegation, "_sniper_edit_tracking_key", _cached_tracking_key)

    # 150 distinct product files under fractalpus/bus/** must all be allowed with 0 blocks.
    for i in range(150):
        target = str(tmp_path / "fractalpus" / "bus" / f"mod_{i:03d}.py")
        resp = fractal_topology_guard.handle_payload(
            {
                "conversation_id": l3_cid,
                "cwd": str(tmp_path),
                "tool_name": "Edit",
                "tool_input": {"file_path": target},
            }
        )
        decision = (
            resp.get("hookSpecificOutput", {}).get("permissionDecision")
            or resp.get("decision")
            or "allow"
        )
        assert decision == "allow", f"Unexpected block at file {i}: {resp}"

    # Negative check: editing outside declared owned_globs must still be denied.
    outside_resp = fractal_topology_guard.handle_payload(
        {
            "conversation_id": l3_cid,
            "cwd": str(tmp_path),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(tmp_path / "hooks" / "other.py")},
        }
    )
    outside_decision = (
        outside_resp.get("hookSpecificOutput", {}).get("permissionDecision")
        or outside_resp.get("decision")
    )
    assert outside_decision == "deny"

    # L2 sniper with sniper_max_files=None also must not raise TypeError across >2 files.
    l2_cid = "cid-l2-sniper-null-cap"
    l2_files = [f"fractalpus/bus/l2_f{i}.py" for i in range(4)]
    (shifts_dir / f"{l2_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": l2_cid,
                "level": "L2",
                "sniper": True,
                "sniper_files": l2_files,
            }
        ),
        encoding="utf-8",
    )
    for rel in l2_files:
        resp_l2 = fractal_topology_guard.handle_payload(
            {
                "conversation_id": l2_cid,
                "cwd": str(tmp_path),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(tmp_path / rel)},
            }
        )
        dec_l2 = (
            resp_l2.get("hookSpecificOutput", {}).get("permissionDecision")
            or resp_l2.get("decision")
            or "allow"
        )
        assert dec_l2 == "allow", f"Unexpected L2 block for {rel}: {resp_l2}"


def test_contract_a_single_prepare_and_dispatch_sniper_defaults_and_jev_bypass(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """single_prepare defaults sniper to L3/builder; single_dispatch bypasses Jev and boots once."""
    target_file = tmp_path / "fractalpus" / "bus" / "sample.py"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("x = 1\n", encoding="utf-8")
    brief_file = tmp_path / "brief.md"
    brief_file.write_text("Fix sample.py\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    args = _make_launch_args(
        slot="sniper-1",
        title="Sniper fix",
        repo_root=str(tmp_path),
        output_dir=str(out_dir),
        brief_file=str(brief_file),
        sniper=True,
        sniper_file=["fractalpus/bus/sample.py"],
        no_worktree=True,
        no_gh_issue=True,
    )

    lf = single_prepare._lf()
    monkeypatch.setattr(lf, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(lf, "_resolve_lane_worktree_pool", lambda *a, **kw: None)
    monkeypatch.setattr(lf, "_route_launch_model", lambda *a, **kw: (_TEST_WORKER_MODEL, {}))
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda *a, **kw: None)

    ctx = single_prepare.prepare_launch_one_context(args, ob=org_bus)
    assert ctx["is_sniper"] is True
    assert ctx["norm_bus_lvl"] == "l3"
    assert ctx["pcp_level"] == "L3"
    assert ctx["pcp_role"] == "builder"

    bridge_use_jev_calls: list[bool] = []
    spec_use_jev_calls: list[Any] = []
    dispatch_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        org_bus,
        "_make_stigmergic_bridge",
        lambda *a, **kw: (bridge_use_jev_calls.append(bool(kw.get("use_jev"))), None)[1],
    )
    monkeypatch.setattr(
        org_bus,
        "_record_launch_specialization",
        lambda *a, **kw: (spec_use_jev_calls.append(kw.get("use_jev")), {})[1],
    )
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "budget_reserve_launch", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        lf,
        "_dispatch_lane",
        lambda *a, **kw: (
            dispatch_calls.append({"level": kw.get("level"), "is_sniper": kw.get("is_sniper")}),
            ({"id": "cid-sniper-boot-1"}, _TEST_WORKER_MODEL),
        )[1],
    )

    result = single_dispatch.dispatch_launch_one_lane(
        args,
        ob=org_bus,
        ctx=ctx,
        reg_path=None,
        reservation_token="",
        effective_repo_root_one=tmp_path,
        budget_ops_dir=tmp_path / ".ops",
    )
    assert result["cid"] == "cid-sniper-boot-1"
    assert len(dispatch_calls) == 1
    assert dispatch_calls[0] == {"level": "L3", "is_sniper": True}
    assert bridge_use_jev_calls == [False]
    assert spec_use_jev_calls == [False]


def test_contract_a_batch_preflight_and_resolve_lane_use_jev(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """batch_preflight defaults sniper entries to L3/builder and _resolve_lane_use_jev bypasses Jev."""
    target = tmp_path / "fractalpus" / "bus" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_text("a = 1\n", encoding="utf-8")
    brief = tmp_path / "brief.md"
    brief.write_text("Edit a.py\n", encoding="utf-8")

    # _resolve_lane_use_jev behavioral checks
    assert batch_dispatch._resolve_lane_use_jev({"sniper": True}, _make_launch_args()) is False
    assert batch_dispatch._resolve_lane_use_jev({"sniper": True, "use_jev": True}, _make_launch_args()) is True
    assert batch_dispatch._resolve_lane_use_jev({"sniper": True}, _make_launch_args(use_jev=True)) is True
    assert batch_dispatch._resolve_lane_use_jev({"sniper": False}, _make_launch_args()) is True
    assert batch_dispatch._resolve_lane_use_jev({"sniper": False}, _make_launch_args(no_jev=True)) is False

    # batch_preflight.prepare_manifest_lanes_outside_lock
    lf = batch_preflight._lf()
    monkeypatch.setattr(lf, "_resolve_lane_worktree_pool", lambda *a, **kw: None)
    monkeypatch.setattr(lf, "_route_launch_model", lambda *a, **kw: (_TEST_WORKER_MODEL, {}))
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda *a, **kw: None)

    entry = {
        "slot": "sniper-batch-1",
        "title": "Batch sniper",
        "sniper": True,
        "sniper_files": ["fractalpus/bus/a.py"],
        "brief_path": str(brief),
        "output_dir": str(tmp_path / "out"),
        "no_gh_issue": True,
    }
    verified: dict[str, dict[str, Any]] = {}
    rc = batch_preflight.prepare_manifest_lanes_outside_lock(
        _make_launch_args(repo_root=str(tmp_path), no_gh_issue=True),
        ob=org_bus,
        snap_manifest={"conversations": [entry]},
        snap_pruned=[entry],
        snap_target_indices=[0],
        resolved_cwd=tmp_path,
        cli_parent_cid="",
        pool_disabled=True,
        verified_preflight=verified,
    )
    assert rc is None
    assert verified["sniper-batch-1"]["pcp_level"] == "L3"
    assert verified["sniper-batch-1"]["pcp_role"] == "builder"


# ---------------------------------------------------------------------------
# Contract (b): 2-file cross-subsystem coupled diff -> four_tier
# ---------------------------------------------------------------------------


def test_contract_b_two_file_cross_subsystem_routes_four_tier() -> None:
    res = blood_dispatch_bridge.route_sniper_or_four_tier(
        "coupled-2-file",
        owned_globs=["fractalpus/bus/a.py", "hooks/guards/b.py"],
    )
    assert res["ok"] is True
    assert res["allowed"] is True
    assert res["route"] == "four_tier"
    assert res["is_sniper"] is False
    assert res["level"] == "L1"
    assert res["role"] == "coordinator"
    assert res["distinct_subsystems"] == ["fractalpus", "hooks"]

    # Explicit coupled=True also forces four_tier even within a single subsystem.
    res_coupled = blood_dispatch_bridge.route_sniper_or_four_tier(
        "coupled-flag",
        owned_globs=["fractalpus/bus/a.py", "fractalpus/bus/b.py"],
        coupled=True,
    )
    assert res_coupled["route"] == "four_tier"
    assert res_coupled["is_sniper"] is False


# ---------------------------------------------------------------------------
# Contract (c): Overlapping glob fails closed
# ---------------------------------------------------------------------------


def test_contract_c_overlapping_glob_fails_closed_in_bridge() -> None:
    res = blood_dispatch_bridge.route_sniper_or_four_tier(
        "sniper-overlap",
        owned_globs=["fractalpus/bus/launch_cells/batch_dispatch.py"],
        active_reservations=[
            {"slot": "active-writer", "owned_globs": ["fractalpus/bus/**"]}
        ],
    )
    assert res["ok"] is False
    assert res["allowed"] is False
    assert res["route"] == "blocked_glob_overlap"
    assert len(res["conflicts"]) >= 1
    assert res["conflicts"][0]["conflict_kind"] == "glob_overlap"


def test_contract_c_overlapping_glob_fails_closed_in_batch_reserve(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec_path = tmp_path / "manifest.json"
    brief = tmp_path / "brief.md"
    brief.write_text("Write batch_dispatch.py\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    pending_entry = {
        "slot": "lane-b",
        "title": "Overlapping writer",
        "level": "L3",
        "role": "builder",
        "owned_globs": ["fractalpus/bus/launch_cells/batch_dispatch.py"],
        "brief_path": str(brief),
        "output_dir": str(out_dir),
        "no_gh_issue": True,
    }
    manifest = {
        "project_id": "proj-test",
        "conversations": [
            {
                "slot": "lane-a",
                "title": "Active writer",
                "status": "launched",
                "conversation_id": "cid-active-a",
                "level": "L3",
                "role": "builder",
                "owned_globs": ["fractalpus/bus/**"],
            },
            pending_entry,
        ],
    }
    _write_manifest(spec_path, manifest)

    lf = batch_reserve._lf()
    monkeypatch.setattr(lf, "_enforce_plan_contract_gate", lambda *a, **kw: None)

    verified = _build_minimal_verified_preflight(pending_entry, out_dir=out_dir, brief_path=brief)
    with pytest.raises(ValueError, match="overlap|conflict"):
        batch_reserve.reserve_manifest_lanes_locked(
            _make_launch_args(slot="lane-b", repo_root=str(tmp_path)),
            ob=org_bus,
            spec_path=spec_path,
            resolved_cwd=tmp_path,
            snap_proj_id="proj-test",
            cli_parent_cid="",
            allow_overlap=False,
            force_relaunch=False,
            strict_topology=False,
            verified_preflight=verified,
        )

    # Manifest must remain untouched (no second writer reserved).
    after = _read_manifest(spec_path)
    lane_b = next(c for c in after["conversations"] if c.get("slot") == "lane-b")
    assert lane_b.get("status") not in ("reserving", "launched")


# ---------------------------------------------------------------------------
# Contract (d): Stalled RPC timeout + fencing_token + reconciling settlement
# ---------------------------------------------------------------------------


def test_contract_d_stalled_rpc_timeout_fencing_and_clean_release(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timed-out in-flight RPC holds reconciling fence, blocks retries, and clears on no-CID failure."""
    spec_path = tmp_path / "manifest.json"
    brief = tmp_path / "brief.md"
    brief.write_text("Edit mod.py\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    entry = {
        "slot": "lane-fence",
        "title": "Fenced lane",
        "level": "L3",
        "role": "builder",
        "sniper": True,
        "owned_globs": ["fractalpus/bus/mod.py"],
        "brief_path": str(brief),
        "output_dir": str(out_dir),
        "no_gh_issue": True,
    }
    _write_manifest(spec_path, {"project_id": "proj-test", "conversations": [entry]})

    lf_res = batch_reserve._lf()
    monkeypatch.setattr(lf_res, "_enforce_plan_contract_gate", lambda *a, **kw: None)
    verified = _build_minimal_verified_preflight(entry, out_dir=out_dir, brief_path=brief)

    reserved = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(slot="lane-fence", repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-test",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    assert reserved["status"] == "reserved"
    prepared_lanes = reserved["prepared_lanes"]
    assert prepared_lanes[0]["fencing_token"] == 1

    rpc_started = threading.Event()
    release_rpc = threading.Event()

    lf_disp = batch_dispatch._lf()
    monkeypatch.setattr(lf_disp, "_resolve_batch_launch_timeout_s", lambda: 0.15)
    monkeypatch.setattr(org_bus, "_make_stigmergic_bridge", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "_record_launch_specialization", lambda *a, **kw: {})
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "budget_reserve_launch", lambda *a, **kw: (None, None))
    monkeypatch.setattr(org_bus, "budget_finalize_launch", lambda *a, **kw: None)
    monkeypatch.setattr(
        lf_disp,
        "_bind_pre_dispatch_context",
        lambda *a, **kw: (kw["prompt_text"], {}, None, ""),
    )

    def _stalled_dispatch(*a: Any, **kw: Any) -> tuple[dict[str, Any], str]:
        rpc_started.set()
        release_rpc.wait(timeout=5.0)
        raise RuntimeError("stalled_rpc_failed_no_cid")

    monkeypatch.setattr(lf_disp, "_dispatch_lane", _stalled_dispatch)

    succeeded, failures = batch_dispatch.execute_batch_rpcs(
        prepared_lanes,
        args=_make_launch_args(repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        proj_id="proj-test",
        resolved_cwd=tmp_path,
        effective_repo_root=tmp_path,
        budget_ops_dir=tmp_path / ".ops",
        cli_parent_cid="",
        architect_cones_summary=None,
    )
    assert rpc_started.is_set()
    assert succeeded == []
    assert len(failures) == 1
    assert isinstance(failures[0][2], TimeoutError)

    # Reservation must be held in `reconciling` with fencing_token=1.
    mid = _read_manifest(spec_path)
    rec_mid = mid["conversations"][0]
    assert rec_mid["status"] == "reconciling"
    assert rec_mid["fencing_token"] == 1

    # Immediate retry on the same slot must be blocked (strictly <= 1 writer).
    with pytest.raises(ValueError, match="reconciling"):
        batch_reserve.reserve_manifest_lanes_locked(
            _make_launch_args(slot="lane-fence", repo_root=str(tmp_path)),
            ob=org_bus,
            spec_path=spec_path,
            resolved_cwd=tmp_path,
            snap_proj_id="proj-test",
            cli_parent_cid="",
            allow_overlap=False,
            force_relaunch=False,
            strict_topology=False,
            verified_preflight=verified,
        )

    # Release the stalled RPC (fails with no CID) -> reconciling reservation clears cleanly.
    release_rpc.set()
    cleared = _wait_for(
        lambda: _read_manifest(spec_path)["conversations"][0].get("status") != "reconciling"
    )
    assert cleared is True

    # Next reservation now succeeds with monotonic fencing_token=2.
    reserved_2 = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(slot="lane-fence", repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-test",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    assert reserved_2["status"] == "reserved"
    assert reserved_2["prepared_lanes"][0]["fencing_token"] == 2


def test_contract_d_stalled_rpc_late_cid_reconciles_to_launched(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a timed-out in-flight RPC later returns a CID, the reconciling record reconciles to launched."""
    spec_path = tmp_path / "manifest_late_cid.json"
    brief = tmp_path / "brief.md"
    brief.write_text("Edit mod2.py\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    entry = {
        "slot": "lane-late-cid",
        "title": "Late CID lane",
        "level": "L3",
        "role": "builder",
        "sniper": True,
        "owned_globs": ["fractalpus/bus/mod2.py"],
        "brief_path": str(brief),
        "output_dir": str(out_dir),
        "no_gh_issue": True,
    }
    _write_manifest(spec_path, {"project_id": "proj-test", "conversations": [entry]})

    lf_res = batch_reserve._lf()
    monkeypatch.setattr(lf_res, "_enforce_plan_contract_gate", lambda *a, **kw: None)
    verified = _build_minimal_verified_preflight(entry, out_dir=out_dir, brief_path=brief)

    reserved = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(slot="lane-late-cid", repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-test",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    prepared_lanes = reserved["prepared_lanes"]
    release_rpc = threading.Event()

    lf_disp = batch_dispatch._lf()
    monkeypatch.setattr(lf_disp, "_resolve_batch_launch_timeout_s", lambda: 0.15)
    monkeypatch.setattr(org_bus, "_make_stigmergic_bridge", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "_record_launch_specialization", lambda *a, **kw: {})
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "budget_reserve_launch", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        lf_disp,
        "_bind_pre_dispatch_context",
        lambda *a, **kw: (kw["prompt_text"], {}, None, ""),
    )

    def _late_cid_dispatch(*a: Any, **kw: Any) -> tuple[dict[str, Any], str]:
        release_rpc.wait(timeout=5.0)
        return {"id": "cid-late-reconciled-99"}, _TEST_WORKER_MODEL

    monkeypatch.setattr(lf_disp, "_dispatch_lane", _late_cid_dispatch)

    succeeded, failures = batch_dispatch.execute_batch_rpcs(
        prepared_lanes,
        args=_make_launch_args(repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        proj_id="proj-test",
        resolved_cwd=tmp_path,
        effective_repo_root=tmp_path,
        budget_ops_dir=tmp_path / ".ops",
        cli_parent_cid="",
        architect_cones_summary=None,
    )
    assert succeeded == []
    assert len(failures) == 1
    assert _read_manifest(spec_path)["conversations"][0]["status"] == "reconciling"

    release_rpc.set()
    settled = _wait_for(
        lambda: _read_manifest(spec_path)["conversations"][0].get("status") == "launched"
    )
    assert settled is True
    final_rec = _read_manifest(spec_path)["conversations"][0]
    assert final_rec["conversation_id"] == "cid-late-reconciled-99"
    assert final_rec["fencing_token"] == 1


# ---------------------------------------------------------------------------
# Contract (e): A2-3 — no 2*cpu_count cap & per-lane admission deadlines
# ---------------------------------------------------------------------------


def test_contract_e_rpc_concurrency_has_no_2x_cpu_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cpu = os.cpu_count() or 4
    large_lane_count = cpu * 5

    # Stub healthy OS headroom so backpressure does not halve the pool.
    import fractalpus.runtime.host_smoothness_governor as hsg

    monkeypatch.setattr(
        hsg,
        "sample_os_headroom",
        lambda **kw: types.SimpleNamespace(ram_pct=40.0, cpu_pct=20.0),
    )

    resolved = batch_dispatch._resolve_rpc_concurrency(
        large_lane_count,
        _make_launch_args(max_concurrent_rpcs=None),
    )
    assert resolved == large_lane_count
    assert resolved > 2 * cpu

    # Explicit max_concurrent_rpcs is still respected.
    capped = batch_dispatch._resolve_rpc_concurrency(
        large_lane_count,
        _make_launch_args(max_concurrent_rpcs=3),
    )
    assert capped == 3


def test_contract_e_per_lane_deadline_starts_at_admission_not_batch_start(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With max_concurrent_rpcs=1, lane 2 gets its full timeout from admission, not batch start."""
    spec_path = tmp_path / "manifest_admission.json"
    brief = tmp_path / "brief.md"
    brief.write_text("Admission deadline test\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    entries = [
        {
            "slot": "lane-1",
            "title": "Lane 1",
            "level": "L3",
            "role": "builder",
            "owned_globs": ["fractalpus/bus/f1.py"],
            "brief_path": str(brief),
            "output_dir": str(out_dir / "l1"),
            "no_gh_issue": True,
        },
        {
            "slot": "lane-2",
            "title": "Lane 2",
            "level": "L3",
            "role": "builder",
            "owned_globs": ["fractalpus/bus/f2.py"],
            "brief_path": str(brief),
            "output_dir": str(out_dir / "l2"),
            "no_gh_issue": True,
        },
    ]
    for e in entries:
        pathlib.Path(e["output_dir"]).mkdir(parents=True, exist_ok=True)
    _write_manifest(spec_path, {"project_id": "proj-test", "conversations": entries})

    lf_res = batch_reserve._lf()
    monkeypatch.setattr(lf_res, "_enforce_plan_contract_gate", lambda *a, **kw: None)
    verified: dict[str, dict[str, Any]] = {}
    for e in entries:
        verified.update(
            _build_minimal_verified_preflight(
                e,
                out_dir=pathlib.Path(e["output_dir"]),
                brief_path=brief,
            )
        )

    reserved = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(slot="", repo_root=str(tmp_path)),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-test",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    prepared_lanes = reserved["prepared_lanes"]
    assert len(prepared_lanes) == 2

    lf_disp = batch_dispatch._lf()
    # Batch timeout is 0.40s; lane-1 takes 0.25s, lane-2 takes 0.25s -> total 0.50s > 0.40s.
    # Because lane-2's deadline starts at admission, both lanes must succeed.
    monkeypatch.setattr(lf_disp, "_resolve_batch_launch_timeout_s", lambda: 0.40)
    monkeypatch.setattr(org_bus, "_make_stigmergic_bridge", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "_record_launch_specialization", lambda *a, **kw: {})
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda *a, **kw: None)
    monkeypatch.setattr(org_bus, "budget_reserve_launch", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        lf_disp,
        "_bind_pre_dispatch_context",
        lambda *a, **kw: (kw["prompt_text"], {}, None, ""),
    )

    def _slow_per_lane_dispatch(*a: Any, **kw: Any) -> tuple[dict[str, Any], str]:
        slot = kw["cold_start_card"]["slot"]
        time.sleep(0.25)
        return {"id": f"cid-{slot}"}, _TEST_WORKER_MODEL

    monkeypatch.setattr(lf_disp, "_dispatch_lane", _slow_per_lane_dispatch)

    t0 = time.monotonic()
    succeeded, failures = batch_dispatch.execute_batch_rpcs(
        prepared_lanes,
        args=_make_launch_args(repo_root=str(tmp_path), max_concurrent_rpcs=1),
        ob=org_bus,
        spec_path=spec_path,
        proj_id="proj-test",
        resolved_cwd=tmp_path,
        effective_repo_root=tmp_path,
        budget_ops_dir=tmp_path / ".ops",
        cli_parent_cid="",
        architect_cones_summary=None,
    )
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.45
    assert failures == []
    assert len(succeeded) == 2
    assert {s[1]["id"] for s in succeeded} == {"cid-lane-1", "cid-lane-2"}
