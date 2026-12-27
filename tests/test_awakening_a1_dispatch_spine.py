"""Behavioral integration tests for Awakening A1 dispatch & memory nervous spine.

Covers:
0. Founder PUSH-DON'T-POLL closeout mandate in fractalpus/bus/launch.py.
1. Closed-loop Contextual Thompson Auto-Transmission v2 + ParetoBandit + CAGE-Cal.
2. Conflict-Cone AST Auction Scheduler lane ordering & overlap warnings.
3. HippoRAG-2 PPR bi-temporal memory consult, shift recall, and SessionStart hints.
4. Verified Domain Cartridges & autonomous Squad Speciation injection + retire evolution.
5. Active-Inference VoI Scout Allocator for research/scout manifests.
6. sk_09 readonly_exempt_roles defaults and config override merging.
7. sk_13 Degraded-Organ Recorder in bus_cells/_deps.py and hooks/session_start.py.
8. Permanent Sidebar-Archive & Orphan-Reaper cure (reap_orphans, retire, status helpers).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fractalpus.bus import launch as bus_launch
from fractalpus.bus import reap_orphans
from fractalpus.bus import resolve_org_bus
from fractalpus.bus import retire as bus_retire
from fractalpus.bus_cells import _deps as bus_deps
from fractalpus.bus_cells import blackboard_cell
from fractalpus.bus_cells import manifest_launch_cell
from fractalpus.bus_cells import role_routing_cell
from fractalpus.bus_cells import routing_telemetry_cell
from fractalpus.bus_cells import specialist_capsule_cell
from fractalpus.bus_cells import status_retire_helpers_cell
from fractalpus.cartridges.composer import CARTRIDGE_FILE_SUFFIX, CartridgeV1
from fractalpus.rsi import consult as rsi_consult
from fractalpus.squads.speciation_engine import SquadBlueprintV1, SquadMemberV1

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_hooks_modules() -> tuple[Any, Any]:
    """Load hooks.session_start and hooks.guards._topology without mutating sys.path."""
    hooks_dir = REPO_ROOT / "hooks"
    guards_dir = hooks_dir / "guards"

    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(hooks_dir)]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg

    session_start_mod = sys.modules.get("hooks.session_start")
    if session_start_mod is None:
        ss_path = hooks_dir / "session_start.py"
        spec = importlib.util.spec_from_file_location("hooks.session_start", str(ss_path))
        assert spec is not None and spec.loader is not None, f"Cannot load {ss_path}"
        session_start_mod = importlib.util.module_from_spec(spec)
        sys.modules["hooks.session_start"] = session_start_mod
        setattr(sys.modules["hooks"], "session_start", session_start_mod)
        spec.loader.exec_module(session_start_mod)

    guards_mod = sys.modules.get("hooks.guards")
    if guards_mod is None:
        spec = importlib.util.spec_from_file_location(
            "hooks.guards",
            str(guards_dir / "__init__.py"),
            submodule_search_locations=[str(guards_dir)],
        )
        assert spec is not None and spec.loader is not None, f"Cannot load {guards_dir}"
        guards_mod = importlib.util.module_from_spec(spec)
        sys.modules["hooks.guards"] = guards_mod
        setattr(sys.modules["hooks"], "guards", guards_mod)
        spec.loader.exec_module(guards_mod)

    topology_mod = sys.modules.get("hooks.guards._topology")
    if topology_mod is None:
        topology_mod = importlib.import_module("hooks.guards._topology")

    return session_start_mod, topology_mod


session_start, guard_topology = _load_hooks_modules()

config_loader = bus_deps.config_loader
org_bus = resolve_org_bus()


def _iso_offset(*, hours: float = 0.0, minutes: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(hours=hours, minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: pathlib.Path, data: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _make_fake_org_bus_for_launch(
    *,
    captured_prompts: list[str],
    allowed_model: str,
) -> Any:
    """Build a minimal stub org_bus that captures create_full_conversation prompts."""
    counter = {"n": 0}

    def _create_full_conversation(**kwargs: Any) -> tuple[dict[str, Any], str]:
        counter["n"] += 1
        captured_prompts.append(str(kwargs.get("prompt_text") or ""))
        cid = f"11111111-1111-4111-8111-11111111111{counter['n']}"
        return {"id": cid, "state": {"runState": "RUN_STATE_RUNNING"}}, allowed_model

    def _mint_shift_card(**kwargs: Any) -> tuple[dict[str, Any], list[pathlib.Path]]:
        out_card = pathlib.Path(kwargs["output_card"])
        card = {
            "conversation_id": kwargs["conversation_id"],
            "level": kwargs["level"],
            "role": kwargs["role"],
            "slot": kwargs["slot"],
            "title": kwargs["title"],
            "parent_conversation_id": kwargs.get("parent_conversation_id", ""),
        }
        _write_json(out_card, card)
        return card, [out_card]

    stub = types.SimpleNamespace(
        _disk_guard=None,
        _disk_root_dedup_key=manifest_launch_cell._disk_root_dedup_key,
        resolve_sniper_max_files=lambda cwd=None: 20,
        resolve_project_id=lambda pid, manifest=None, cwd=None: pid or "test-proj",
        _validate_explicit_parent_cid=lambda *a, **k: (True, ""),
        _validate_launch_manifest_schema=manifest_launch_cell._validate_launch_manifest_schema,
        _safe_list=lambda x: list(x) if isinstance(x, list) else [],
        _safe_dict=lambda x: dict(x) if isinstance(x, dict) else {},
        _prune_expired_reservations=lambda convs, now=None: list(convs),
        _scan_manifest_entries=lambda convs, target_slot="", force_relaunch=False: (
            [],
            [],
            list(range(len(convs))),
        ),
        _validate_reservation_conflicts=lambda *a, **k: None,
        evaluate_manifest_topology=lambda *a, **k: [],
        _validate_and_resolve_output_dir=manifest_launch_cell._validate_and_resolve_output_dir,
        _infer_level_and_role=lambda slot="", tags=None, title="": ("L2", "builder"),
        normalize_bus_level=lambda lvl: str(lvl or "L2").strip().lower(),
        _format_level_display=lambda lvl: str(lvl or "L2").strip().upper(),
        normalize_composable_role=role_routing_cell.normalize_composable_role,
        _map_role_for_pcp_engine=role_routing_cell._map_role_for_pcp_engine,
        normalize_owned_glob=lambda g: str(g).replace("\\", "/").strip(),
        validate_sniper_scope=lambda files, max_files=20: list(files),
        _enforce_gh_issue_binding=lambda **k: None,
        _enforce_peer_swarm_fairness=lambda **k: None,
        build_dry_role_prompt=lambda text, level="L2", role="builder": text,
        _format_capability_hints_header=lambda *a, **k: "",
        format_scars_for_launch=lambda *a, **k: "",
        _load_verified_capsule_injection=lambda **k: "",
        _enrich_brief_with_rsi=lambda **k: k["brief_text"],
        route_model_for_role=lambda *a, **k: allowed_model,
        get_last_dispatch_policy=lambda: {},
        _manifest_file_lock=org_bus._manifest_file_lock,
        _make_reservation_record=lambda **k: {
            "slot": k["slot"],
            "status": "reserving",
            "reservation_token": f"tok-{k['slot']}",
            "owned_globs": list(k.get("owned_globs") or []),
            "done_sentinel": k.get("done_sentinel", ""),
            "output_dir": k.get("output_dir", ""),
        },
        _atomic_write_json=org_bus._atomic_write_json,
        _plan_manifest_launch_order_with_auction=lambda lanes, **k: (list(lanes), []),
        _apply_voi_scout_allocation=lambda lanes, **k: None,
        _make_stigmergic_bridge=lambda *a, **k: None,
        _is_budget_or_leakage_error=lambda exc: False,
        get_budget_ledger=lambda *a, **k: None,
        budget_reserve_launch=lambda *a, **k: (None, None),
        budget_finalize_launch=lambda *a, **k: None,
        create_full_conversation=_create_full_conversation,
        _strip_reservation_metadata=lambda e: {
            k: v for k, v in e.items() if not k.startswith("reservation_")
        },
        _resolve_env_parent_cid=lambda: "",
        _commit_reservation_record_locked=lambda *a, **k: None,
        _remove_reservation_by_token_locked=lambda *a, **k: None,
        _update_manifest_record_locked=lambda *a, **k: None,
        pcp_engine=types.SimpleNamespace(
            VALID_ROLES=("coordinator", "researcher", "builder", "skeptic"),
            resolve_shifts_dir=lambda ws_root=None, explicit_shifts_dir=None: (
                pathlib.Path(explicit_shifts_dir)
                if explicit_shifts_dir
                else ((ws_root or pathlib.Path.cwd()) / ".ops" / "shifts")
            ),
            mint_shift_card=_mint_shift_card,
            normalize_level=lambda lvl: str(lvl or "L2").strip().lower(),
        ),
        _index_shift_card_to_central_dir=lambda card, written, **k: written,
        normalize_task_family=lambda val, default="general": str(val or default),
        _resolve_auto_specialist_overlay=lambda **k: (None, ""),
        _render_launch_pcp_hashes=lambda **k: {},
        _record_launch_specialization=lambda **k: {},
        _emit_launch_routing_receipt=lambda **k: None,
        _patch_written_shift_cards=lambda *a, **k: None,
        BusUserError=ValueError,
    )
    return stub


# ---------------------------------------------------------------------------
# 0. PUSH-DON'T-POLL Mandate in fractalpus/bus/launch.py
# ---------------------------------------------------------------------------


def test_launch_injects_push_dont_poll_mandate_for_single_and_manifest(tmp_path: pathlib.Path) -> None:
    allowed_model = sorted(config_loader.resolve_allowed_models(allow_l0=False))[0]
    parent_cid = "0e76a2b6-6f27-4df9-a7d3-54aeae7bb1f8"
    brief_path = tmp_path / "brief.md"
    brief_path.write_text("# Task Brief\nDeliver clean changes.\n", encoding="utf-8")

    captured: list[str] = []
    stub_ob = _make_fake_org_bus_for_launch(captured_prompts=captured, allowed_model=allowed_model)

    # 1. cmd_launch_one injects PUSH-DON'T-POLL with concrete parent_cid
    args_one = argparse.Namespace(
        slot="lane_push_one",
        title="Push Mandate Single",
        model="",
        tags="l2,builder",
        brief_file=str(brief_path),
        output_dir=str(tmp_path / "out_one"),
        registry_json="",
        project_id="proj-test",
        level="L2",
        role="builder",
        parent_cid=parent_cid,
        allow_unverified_parent=True,
        child_manifest="",
        handoff_file="",
        epic="",
        issue="",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        no_worktree_pool=True,  # Prompt fixture has no Git checkout to provision.
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        owned_glob=["fractalpus/bus/launch.py"],
        allow_glob_overlap=False,
        auto_role_layer=False,
        sniper=True,
        sniper_file=["fractalpus/bus/launch.py"],
        allow_l0_model=False,
        retire_old_cid="",
        no_gh_issue=True,
        allow_peer_takeover=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
    )
    rc_one = bus_launch.cmd_launch_one(args_one, org_bus_mod=stub_ob)
    assert rc_one == 0
    assert len(captured) == 1
    assert f'send_message(Recipient="{parent_cid}"' in captured[0]
    assert "NEVER run polling `fractalpus bus watch` loops" in captured[0]
    assert "wake reactively on `send_message`" in captured[0]

    # 2. Idempotency: appending twice does not duplicate section
    once = bus_launch._append_push_closeout_mandate("hello", parent_cid=parent_cid)
    twice = bus_launch._append_push_closeout_mandate(once, parent_cid=parent_cid)
    assert once == twice

    # 3. cmd_launch (manifest) also injects PUSH-DON'T-POLL
    manifest_path = _write_json(
        tmp_path / "manifest.json",
        {
            "parent_conversation_id": parent_cid,
            "conversations": [
                {
                    "slot": "lane_push_manifest",
                    "title": "Push Mandate Manifest",
                    "brief_file": str(brief_path),
                    "output_dir": str(tmp_path / "out_manifest"),
                    "owned_globs": ["fractalpus/bus/launch.py"],
                    "no_gh_issue": True,
                }
            ],
        },
    )
    args_manifest = argparse.Namespace(
        manifest=str(manifest_path),
        registry_out="",
        slot="",
        project_id="proj-test",
        repo_root=str(tmp_path),
        no_worktree_pool=True,  # Prompt fixture has no Git checkout to provision.
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        parent_cid="",
        allow_unverified_parent=True,
        force_relaunch=False,
        no_gh_issue=True,
        allow_peer_takeover=False,
        allow_glob_overlap=False,
        strict_topology=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
    )
    rc_m = bus_launch.cmd_launch(args_manifest, org_bus_mod=stub_ob)
    assert rc_m == 0
    assert len(captured) == 2
    assert f'send_message(Recipient="{parent_cid}"' in captured[1]
    assert "NEVER run polling `fractalpus bus watch` loops" in captured[1]


# ---------------------------------------------------------------------------
# 1. Closed-Loop Thompson Auto-Transmission v2 + ParetoBandit + CAGE-Cal
# ---------------------------------------------------------------------------


def test_closed_loop_thompson_pareto_and_cage_cal_launch_to_retire(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    role_routing_cell.reset_dispatch_policy_state()

    allowed = config_loader.resolve_allowed_models(allow_l0=False, cwd=tmp_path)
    selected_model = role_routing_cell.route_model_for_role(
        "L2",
        "builder",
        cwd=tmp_path,
        title="Wire dispatch telemetry",
        brief_text="Implement closed-loop bandit updates on retire.",
        owned_globs=["fractalpus/bus/retire.py"],
        slot="lane_closed_loop",
        use_jev=False,
        emit_ledger=False,
    )
    assert selected_model in allowed

    policy = role_routing_cell.get_last_dispatch_policy()
    assert isinstance(policy.get("thompson_bandit"), dict)
    assert policy["thompson_bandit"].get("selected_model") == selected_model
    assert isinstance(policy.get("pareto_bandit"), dict)
    assert policy["pareto_bandit"].get("selected_arm") in allowed

    # Launch routing receipt carries both thompson_bandit & pareto_bandit
    rdr = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops_dir,
        conversation_id="22222222-2222-4222-8222-222222222222",
        slot="lane_closed_loop",
        level="L2",
        role="builder",
        model=selected_model,
        dispatch_policy=policy,
    )
    assert isinstance(rdr, dict)
    ledger_lines = (ops_dir / "routing_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 1
    parsed_rdr = json.loads(ledger_lines[0])
    assert "thompson_bandit" in parsed_rdr.get("jev_signals", {})
    assert "pareto_bandit" in parsed_rdr.get("jev_signals", {})

    # Post-retire hooks update thompson_state.json (+1), pareto_bandit_state.json, and cage_cal_ledger.jsonl
    cid = "22222222-2222-4222-8222-222222222222"
    voters = [
        {"voter_id": "v1", "pre_vote": "pass", "post_vote": "pass", "pre_confidence": 0.85, "post_confidence": 0.9},
        {"voter_id": "v2", "pre_vote": "fail", "post_vote": "pass", "pre_confidence": 0.7, "post_confidence": 0.8},
    ]
    edges = [{"speaker": "v1", "listener": "v2", "influence_weight": 0.9}]

    res1 = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wave-a1",
        retired_cids=[cid],
        slot="lane_closed_loop",
        context={
            "level": "L2",
            "role": "builder",
            "model": selected_model,
            "active_gear": "cruise",
            "actual_usd": 0.04,
            "wall_seconds": 12.5,
            "pr_number": 9001,
            "candidate_sha": "sha9001",
            "ci_passed": True,
            "merged": True,
            "voter_records": voters,
            "communication_edges": edges,
        },
    )
    assert res1["thompson_updates"] == 1
    assert res1["pareto_bandit_updates"] == 1
    assert res1["cage_cal_entries"] == 1

    ts_path = ops_dir / "routing" / "thompson_state.json"
    pb_path = ops_dir / "routing" / "pareto_bandit_state.json"
    cc_path = ops_dir / "routing" / "cage_cal_ledger.jsonl"
    assert ts_path.is_file()
    assert pb_path.is_file()
    assert cc_path.is_file()

    ts1 = json.loads(ts_path.read_text(encoding="utf-8"))
    obs1 = ts1["observation_count"]
    assert obs1 >= 1

    # Second retire increments observation_count by +1
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wave-a1",
        retired_cids=["33333333-3333-4333-8333-333333333333"],
        slot="lane_closed_loop_2",
        context={
            "level": "L2",
            "role": "builder",
            "model": selected_model,
            "active_gear": "cruise",
            "actual_usd": 0.03,
            "pr_number": 9002,
            "candidate_sha": "sha9002",
            "ci_passed": True,
            "merged": True,
        },
    )
    ts2 = json.loads(ts_path.read_text(encoding="utf-8"))
    assert ts2["observation_count"] == obs1 + 1

    pb_state = json.loads(pb_path.read_text(encoding="utf-8"))
    assert pb_state["total_steps"] >= 2
    assert selected_model in pb_state["arms"]
    assert pb_state["arms"][selected_model]["n_pulls"] >= 2

    cc_rows = [json.loads(ln) for ln in cc_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(cc_rows) >= 1
    assert cc_rows[0]["conversation_id"] == cid
    assert cc_rows[0]["voter_count"] == 2

    # Direct CAGE-Cal quorum telemetry helper also persists APSM audit details
    q_rec = routing_telemetry_cell.record_cage_cal_quorum_telemetry(
        ops_dir=ops_dir,
        voters=voters,
        edges=edges,
        outcome_choice="pass",
        conversation_id=cid,
        slot="lane_closed_loop",
    )
    assert isinstance(q_rec, dict)
    assert "apsm" in q_rec
    assert q_rec["apsm"]["audited_outcome"] == "pass"


# ---------------------------------------------------------------------------
# 2. Conflict-Cone AST Auction Scheduler
# ---------------------------------------------------------------------------


def test_conflict_cone_auction_orders_by_value_and_surfaces_symbol_overlap(tmp_path: pathlib.Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text("def compute_price(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    (pkg / "consumer.py").write_text(
        "from pkg.core import compute_price\n\ndef run_order(x: int) -> int:\n    return compute_price(x) + 1\n",
        encoding="utf-8",
    )
    (pkg / "isolated.py").write_text("def healthcheck() -> bool:\n    return True\n", encoding="utf-8")

    lanes = [
        {
            "entry": {
                "slot": "low_val_coupled",
                "owned_globs": ["pkg/consumer.py"],
                "expected_value": 1.0,
                "estimated_cost_usd": 0.20,
            }
        },
        {
            "entry": {
                "slot": "core_provider",
                "owned_globs": ["pkg/core.py"],
                "expected_value": 2.0,
                "estimated_cost_usd": 0.10,
            }
        },
        {
            "entry": {
                "slot": "high_val_isolated",
                "owned_globs": ["pkg/isolated.py"],
                "expected_value": 5.0,
                "estimated_cost_usd": 0.05,
            }
        },
    ]

    ranked, warnings = manifest_launch_cell._plan_manifest_launch_order_with_auction(
        lanes,
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
    )
    # Zero dropped lanes
    assert len(ranked) == 3
    ranked_slots = [lane["entry"]["slot"] for lane in ranked]
    assert set(ranked_slots) == {"low_val_coupled", "core_provider", "high_val_isolated"}
    # Highest value-per-dollar isolated lane ranks first
    assert ranked_slots[0] == "high_val_isolated"
    # Every lane has auction_score attached
    for lane in ranked:
        assert isinstance(lane["entry"].get("auction_score"), dict)
        assert isinstance(lane["entry"].get("dispatch_policy", {}).get("auction_score"), dict)
    # Symbol-level overlap between pkg/core.py and pkg/consumer.py surfaces warning
    assert len(warnings) >= 1
    assert any(w["lane"] in {"core_provider", "low_val_coupled"} for w in warnings)


# ---------------------------------------------------------------------------
# 3. HippoRAG-2 PPR Bi-Temporal Memory + SessionStart Hints & Latency Budgets
# ---------------------------------------------------------------------------


def test_hipporag_consult_recall_and_session_start_hints_within_budget(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # Seed active and superseded bi-temporal scars in causal_memory.jsonl
    now_iso = _iso_offset(minutes=-10)
    past_iso = _iso_offset(hours=-2)
    causal_rows = [
        {
            "schema_version": "1.0",
            "node_id": "scar-active-dispatch",
            "kind": "scar",
            "claim": "Always validate dispatch spine routing receipts before retiring shifts",
            "file_scope": ["fractalpus/bus/retire.py"],
            "valid_from_utc": past_iso,
            "valid_until_utc": None,
            "recorded_utc": now_iso,
            "superseded_by": None,
            "causal_parent_ids": [],
            "metadata": {"tags": ["dispatch", "retire"]},
        },
        {
            "schema_version": "1.0",
            "node_id": "scar-superseded-old",
            "kind": "scar",
            "claim": "Legacy polling watch loop advice that has been superseded",
            "file_scope": ["fractalpus/bus/retire.py"],
            "valid_from_utc": past_iso,
            "valid_until_utc": now_iso,
            "recorded_utc": past_iso,
            "superseded_by": "scar-active-dispatch",
            "causal_parent_ids": [],
            "metadata": {"tags": ["dispatch"]},
        },
    ]
    (ops_dir / "causal_memory.jsonl").write_text(
        "\n".join(json.dumps(r) for r in causal_rows) + "\n",
        encoding="utf-8",
    )

    # Seed Pareto radar telemetry & autopilot daemon status
    (ops_dir / "routing_ledger.jsonl").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "receipt_id": "rdr-1",
                "active_gear": "cruise",
                "selected": {"model": "m1"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_json(
        ops_dir / "autopilot_daemon.json",
        {"status": "running", "pid": 4242, "mode": "cruise", "wave_id": "a1"},
    )

    # 1. rsi/consult.py retrieves active bi-temporal scar within <200ms
    t0 = time.perf_counter()
    consult_res = rsi_consult.consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="lane_retire",
        owned_globs=["fractalpus/bus/retire.py"],
        brief_text="Validate dispatch spine routing receipts on retire",
        use_cache=False,
    )
    consult_ms = (time.perf_counter() - t0) * 1000.0
    assert consult_ms < 200.0
    scars_section = consult_res["sections"]["scars"]
    assert "scar-active-dispatch" in scars_section
    assert "scar-superseded-old" not in scars_section

    # 2. blackboard_cell.recall_shift_memory returns HippoRAG-2 bi-temporal entries
    recalled = blackboard_cell.recall_shift_memory(
        "lane_retire",
        "dispatch routing receipts",
        base_dir=ops_dir / "memory_rollups",
    )
    assert any(item.get("id") == "scar-active-dispatch" for item in recalled)
    assert not any(item.get("id") == "scar-superseded-old" for item in recalled)

    # 3. hooks/session_start.py emits [HIPPORAG-2 SCARS], [PARETO-RADAR], and [AUTOPILOT]
    t_scar = time.perf_counter()
    hippo_hint = session_start.build_hipporag_preflight_hint(
        tmp_path,
        task_context="dispatch routing receipts retire",
    )
    assert (time.perf_counter() - t_scar) * 1000.0 < 200.0
    assert hippo_hint.startswith("[HIPPORAG-2 SCARS]")
    assert "scar-active-dispatch" in hippo_hint

    pareto_hint = session_start.build_pareto_radar_hint(tmp_path)
    assert pareto_hint.startswith("[PARETO-RADAR]")
    assert "routing=1" in pareto_hint

    autopilot_hint = session_start.build_autopilot_readiness_hint(tmp_path)
    assert autopilot_hint.startswith("[AUTOPILOT]")
    assert "status=running" in autopilot_hint
    assert "pid=4242" in autopilot_hint

    # 4. Full SessionStart build stays <400ms and includes all 3 hints
    _write_json(
        ops_dir / "MISSION.json",
        {
            "schema_version": "1.0",
            "status": "active",
            "scope_repo": str(tmp_path.resolve()),
            "superseded_by": None,
            "mission": "Awakening A1 test",
        },
    )
    (ops_dir / "CURRENT.md").write_text(
        "# Live Board\nFocus: dispatch routing receipts retire.\n",
        encoding="utf-8",
    )
    # Warm up one-time module imports, then assert steady-state SessionStart < 400ms
    session_start._build_session_injection_with_pending(
        {"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)]}
    )
    t_full = time.perf_counter()
    resp, _pending = session_start._build_session_injection_with_pending(
        {"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)]}
    )
    full_ms = (time.perf_counter() - t_full) * 1000.0
    assert full_ms < 400.0
    msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[HIPPORAG-2 SCARS]" in msg
    assert "[PARETO-RADAR]" in msg
    assert "[AUTOPILOT]" in msg


# ---------------------------------------------------------------------------
# 4. Domain Cartridges & Autonomous Squad Speciation
# ---------------------------------------------------------------------------


def test_verified_cartridge_and_evolved_squad_auto_inject_and_retire_evolution(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    cart_dir = ops_dir / "cartridges"
    spec_dir = ops_dir / "specialization"
    cart_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)

    # Create a real, cryptographically verified Domain Cartridge
    cart = CartridgeV1(
        cartridge_id="python-dispatch-v1",
        name="Python Dispatch Cartridge",
        version="1.0.0",
        created_utc=_iso_offset(),
        source_stack=("python",),
        domain_tags=("dispatch", "python"),
        overlays=(
            {
                "overlay_id": "ov-dispatch-builder",
                "base_role_affinity": "builder",
                "instructions": "Prefer atomic cellular handlers and emit structured receipts.",
                "tags": ["dispatch"],
            },
        ),
    )
    cart_dict = cart.to_dict()
    cart_dict["bundle_sha256"] = cart.compute_bundle_sha256()
    cart_path = cart_dir / f"python_dispatch{CARTRIDGE_FILE_SUFFIX}"
    _write_json(cart_path, cart_dict)

    # Also write a TAMPERED cartridge that must be ignored by verifier
    tampered_dict = dict(cart_dict)
    tampered_dict["cartridge_id"] = "tampered-bad"
    tampered_dict["bundle_sha256"] = "0" * 64
    _write_json(cart_dir / f"00_tampered{CARTRIDGE_FILE_SUFFIX}", tampered_dict)

    # Seed an evolved SquadBlueprintV1 in squads.jsonl
    member_delta = "Coordinate dispatch spine verification with strict disjoint file ownership."
    member = SquadMemberV1(
        slot_suffix="builder",
        base_role="builder",
        overlay_id="ov-dispatch-builder",
        domain_focus="dispatch",
        owned_globs=("fractalpus/bus/**",),
        level="L2",
        instructions_delta=member_delta,
        instructions_sha256=hashlib.sha256(member_delta.encode("utf-8")).hexdigest(),
    )
    blueprint = SquadBlueprintV1(
        squad_id="squad-dispatch-spine",
        version="1.0.0",
        domain_signature="dispatch:python",
        task_families=("dispatch",),
        state="ACTIVE",
        topology_mode="4tier",
        members=(member,),
        parent_squad_sha256="",
        causal_synergy_score=0.25,
        solo_baseline_pass_rate=0.70,
        squad_pass_rate=0.95,
        evidence_count=8,
        firewall_receipt_sha256="a" * 64,
        reason="Evolved for dispatch spine",
        expiry_utc=_iso_offset(hours=48),
        blueprint_sha256="b" * 64,
        created_utc=_iso_offset(hours=-1),
        updated_utc=_iso_offset(),
    )
    (spec_dir / "squads.jsonl").write_text(
        json.dumps(blueprint.to_dict()) + "\n",
        encoding="utf-8",
    )

    overlay, overlay_id = specialist_capsule_cell._resolve_auto_specialist_overlay(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        role="builder",
        task_title="dispatch spine integration",
        task_family="dispatch",
        owned_globs=["fractalpus/bus/launch.py"],
        tags=["dispatch"],
    )
    assert isinstance(overlay, dict)
    assert "Prefer atomic cellular handlers" in overlay["instructions"]
    assert "Coordinate dispatch spine verification" in overlay["instructions"]
    assert overlay.get("cartridge_overlay", {}).get("cartridge_id") == "python-dispatch-v1"
    assert overlay.get("squad_overlay", {}).get("squad_id") == "squad-dispatch-spine"
    assert "cartridge:python-dispatch-v1" in overlay_id

    # Retire hook triggers bounded/amortized speciation_engine & stamps amortization state
    r1 = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["44444444-4444-4444-8444-444444444444"],
        context={"level": "L2", "role": "builder"},
    )
    assert r1["speciation_ran"] is True
    stamp_path = spec_dir / ".speciation_amortize.json"
    assert stamp_path.is_file()

    # Immediate second retire respects amortization interval (does not re-run immediately)
    r2 = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["55555555-5555-4555-8555-555555555555"],
        context={"level": "L2", "role": "builder"},
    )
    assert r2["speciation_ran"] is False


# ---------------------------------------------------------------------------
# 5. Active-Inference VoI Scout Allocator
# ---------------------------------------------------------------------------


def test_voi_scout_allocator_ranks_research_lanes_without_dropping(tmp_path: pathlib.Path) -> None:
    lanes = [
        {
            "pcp_role": "researcher",
            "tags": ["research"],
            "entry": {
                "slot": "scout_low_voi",
                "title": "Low uncertainty doc scan",
                "prior_risk_prob": 0.05,
                "impact_weight": 0.5,
                "estimated_tokens": 8000,
                "estimated_seconds": 30.0,
            },
        },
        {
            "pcp_role": "builder",
            "tags": ["impl"],
            "entry": {
                "slot": "builder_non_scout",
                "title": "Regular builder lane",
            },
        },
        {
            "pcp_role": "scout",
            "tags": ["recon"],
            "entry": {
                "slot": "scout_high_voi",
                "title": "High uncertainty auth boundary recon",
                "prior_risk_prob": 0.50,
                "impact_weight": 5.0,
                "estimated_tokens": 500,
                "estimated_seconds": 2.0,
            },
        },
    ]

    summary = manifest_launch_cell._apply_voi_scout_allocation(
        lanes,
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
    )
    assert isinstance(summary, dict)
    assert summary["scout_lane_count"] == 2
    assert len(lanes) == 2
    # High-VoI scout admitted ahead of non-scout; negative-VoI scout skipped cleanly (T6 cure)
    assert lanes[0]["entry"]["slot"] == "scout_high_voi"
    assert lanes[1]["entry"]["slot"] == "builder_non_scout"
    assert lanes[0]["entry"]["voi_allocation"]["rank"] == 1
    assert summary["selected_targets"] == ["scout_high_voi"]
    assert summary["skipped_targets"] == ["scout_low_voi"]
    assert summary["skipped_scouts"][0]["reason"] == "negative_net_voi"


# ---------------------------------------------------------------------------
# 6. sk_09 readonly_exempt_roles defaults & config override merging
# ---------------------------------------------------------------------------


def test_topology_readonly_exempt_roles_defaults_and_config_merge(tmp_path: pathlib.Path) -> None:
    for role in ("architect", "reviewer", "planner"):
        assert role in guard_topology._DEFAULT_TOPOLOGY["readonly_exempt_roles"]

    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {
            "topology": {
                "readonly_exempt_roles": ["auditor", "Architect", "custom_recon"],
            }
        },
    )
    guard_topology._TOPOLOGY_CACHE.clear()
    topo = guard_topology._load_topology(tmp_path)
    exempt = topo["readonly_exempt_roles"]
    for expected in ("architect", "reviewer", "planner", "auditor", "custom_recon"):
        assert expected in exempt
    # Deduplicated case-insensitively
    assert exempt.count("architect") == 1


# ---------------------------------------------------------------------------
# 7. sk_13 Degraded-Organ Recorder (bus_cells/_deps.py + hooks/session_start.py)
# ---------------------------------------------------------------------------


def test_degraded_organ_recorder_in_deps_and_session_start(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_QUIET_DEGRADED_ORGANS", raising=False)
    bus_deps.reset_degraded_organs()

    # Does NOT create stray .ops/ when ops_dir does not exist
    missing_ops = tmp_path / "no_ops_yet" / ".ops"
    row_no_dir = bus_deps.record_degraded_organ(
        "synthetic_organ",
        RuntimeError("boom-1"),
        context="unit_test",
        ops_dir=missing_ops,
    )
    assert not missing_ops.exists()
    assert row_no_dir["count"] == 1

    # When .ops/ exists, appends JSONL + increments counter + emits stderr
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    row2 = bus_deps.record_degraded_organ(
        "synthetic_organ",
        RuntimeError("boom-2"),
        context="unit_test",
        ops_dir=ops_dir,
    )
    assert row2["count"] == 2
    err_out = capsys.readouterr().err
    assert "[degraded-organ] synthetic_organ" in err_out

    jsonl_rows = bus_deps.get_degraded_organs(ops_dir=ops_dir)
    assert len(jsonl_rows) == 1
    assert jsonl_rows[0]["organ"] == "synthetic_organ"
    assert jsonl_rows[0]["count"] == 2

    # hooks/session_start.py records corrupt optional files to degraded_organs.jsonl + stderr
    # while staying fail-open and keeping stdout pure JSON
    (ops_dir / "autopilot_daemon.json").write_text("{corrupt json", encoding="utf-8")
    (ops_dir / "board_audit_cache.json").write_text("{also corrupt", encoding="utf-8")
    _write_json(
        ops_dir / "MISSION.json",
        {
            "schema_version": "1.0",
            "status": "active",
            "scope_repo": str(tmp_path.resolve()),
            "superseded_by": None,
        },
    )
    (ops_dir / "CURRENT.md").write_text("# Board\nAll good.\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-B", str(pathlib.Path(session_start.__file__).resolve())],
        input=json.dumps({"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)]}),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0
    # stdout MUST remain strictly valid JSON
    parsed_stdout = json.loads(proc.stdout)
    assert "injectSteps" in parsed_stdout
    assert "[degraded-organ]" in proc.stderr
    recorded = bus_deps.get_degraded_organs(ops_dir=ops_dir)
    recorded_organs = {r.get("organ") for r in recorded}
    assert "autopilot_daemon" in recorded_organs
    assert "board_audit_cache" in recorded_organs


# ---------------------------------------------------------------------------
# 8. Permanent Sidebar-Archive & Orphan-Reaper Cure
# ---------------------------------------------------------------------------


def test_reap_orphans_done_sentinel_superseded_zombies_and_workspace_sweep(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    other_ws = tmp_path.parent / "other_workspace_isolated"

    # done_sentinel must check actual file existence, NOT non-empty string
    missing_done = tmp_path / "missing_DONE.json"
    real_done = _write_json(tmp_path / "real_DONE.json", {"status": "done"})
    assert reap_orphans._done_sentinel_exists({"done_sentinel": str(missing_done)}) is False
    assert reap_orphans._done_sentinel_exists({"done_sentinel": str(real_done)}) is True
    _write_json(real_done, {"conversation_id": "l2-done", "slot": "l2_done", "status": "done"})

    # Shift cards:
    # - l0-new: RUNNING (active L0)
    # - l0-old: IDLE (superseded L0 -> must be reaped + stamped)
    # - l1-old: IDLE, child of l0-old (superseded L1 -> must be reaped + stamped)
    # - l2-running: RUNNING, no DONE.json -> MUST BE PRESERVED
    # - l2-zombie: IDLE past the two-hour coordinator grace, missing DONE.json
    # - l2-done: IDLE, real DONE.json -> must be reaped + stamped
    cards = [
        {
            "conversation_id": "l0-new",
            "level": "L0",
            "slot": "l0_new",
            "launch_utc": _iso_offset(minutes=-5),
        },
        {
            "conversation_id": "l0-old",
            "level": "L0",
            "slot": "l0_old",
            "launch_utc": _iso_offset(hours=-3),
        },
        {
            "conversation_id": "l1-old",
            "level": "L1",
            "slot": "l1_old",
            "parent_conversation_id": "l0-old",
            "launch_utc": _iso_offset(hours=-2),
        },
        {
            "conversation_id": "l2-running",
            "level": "L2",
            "slot": "l2_running",
            "parent_conversation_id": "l0-new",
            "done_sentinel": str(missing_done),
            "launch_utc": _iso_offset(hours=-2),
        },
        {
            "conversation_id": "l2-zombie",
            "level": "L2",
            "slot": "l2_zombie",
            "parent_conversation_id": "l0-new",
            "done_sentinel": str(missing_done),
            "launch_utc": _iso_offset(minutes=-121),
        },
        {
            "conversation_id": "l2-done",
            "level": "L2",
            "slot": "l2_done",
            "parent_conversation_id": "l0-new",
            "done_sentinel": str(real_done),
            "launch_utc": _iso_offset(minutes=-5),
        },
    ]
    for c in cards:
        _write_json(shifts_dir / f"{c['conversation_id']}.json", c)

    live_states = {
        "l0-new": "RUNNING",
        "l0-old": "IDLE",
        "l1-old": "IDLE",
        "l2-running": "RUNNING",
        "l2-zombie": "IDLE",
        "l2-done": "IDLE",
        "ws-orphan-idle": "IDLE",
        "ws-orphan-running": "RUNNING",
    }
    pin_calls: list[tuple[str, bool, bool]] = []

    def _fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "GetConversation":
            cid = payload["conversationId"]
            return {
                "conversation": {
                    "id": cid,
                    "annotations": {"pinned": False},
                    "state": {"runState": "RUN_STATE_" + live_states[cid]},
                }
            }
        if method == "ListConversations":
            return {
                "conversations": [
                    # Orphan in THIS workspace with [Sniper] marker & IDLE -> MUST BE REAPED
                    {
                        "conversationId": "ws-orphan-idle",
                        "updateTime": _iso_offset(hours=-3),
                        "workspaceRoot": str(tmp_path),
                        "annotations": {"title": "[Sniper] old crashed run", "archived": False},
                        "state": {"runState": "RUN_STATE_IDLE"},
                    },
                    # Orphan in THIS workspace but RUNNING -> MUST BE PRESERVED
                    {
                        "conversationId": "ws-orphan-running",
                        "workspaceRoot": str(tmp_path),
                        "annotations": {"title": "## Level Contract — `L2` live", "archived": False},
                        "state": {"runState": "RUN_STATE_RUNNING"},
                    },
                    # Orphan in OTHER workspace -> MUST NEVER BE TOUCHED
                    {
                        "conversationId": "other-ws-orphan",
                        "workspaceRoot": str(other_ws),
                        "annotations": {"title": "[Sniper] other repo", "archived": False},
                        "state": {"runState": "RUN_STATE_IDLE"},
                    },
                ]
            }
        return {}

    fake_ob = types.SimpleNamespace(
        get_conv_state=lambda cid: live_states.get(cid, "UNKNOWN"),
        call_cs=_fake_call_cs,
        _apply_conversation_pin=lambda cid, pinned=False, archived=True, **k: pin_calls.append(
            (cid, bool(pinned), bool(archived))
        ),
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=False,
        stale_zombie_minutes=30.0,
        shift_rotation_grace_seconds=0.0,
        include_workspace_sweep=True,
        org_bus_mod=fake_ob,
    )
    assert res["ok"] is True
    reaped_cids = {r["conversation_id"] for r in res["reaped"]}
    assert {"l0-old", "l1-old", "l2-zombie", "l2-done", "ws-orphan-idle"} == reaped_cids
    # Live RUNNING chats and other-workspace chats are strictly preserved
    assert "l0-new" not in reaped_cids
    assert "l2-running" not in reaped_cids
    assert "ws-orphan-running" not in reaped_cids
    assert "other-ws-orphan" not in reaped_cids
    assert "l2-running" in res["skipped_running"]
    assert "ws-orphan-running" in res["skipped_running"]

    # Every reaped CID was unpinned (pinned=False) and archived (archived=True)
    for cid, pinned, archived in pin_calls:
        assert pinned is False
        assert archived is True

    # Disk cards for reaped shifts are stamped retired=True, archived=True, active=False
    for stamped_cid in ("l0-old", "l1-old", "l2-zombie", "l2-done"):
        card_data = json.loads((shifts_dir / f"{stamped_cid}.json").read_text(encoding="utf-8"))
        assert card_data["retired"] is True
        assert card_data["archived"] is True
        assert card_data["active"] is False
        assert card_data["status"] == "retired"
        assert card_data.get("archived_utc")


def test_retire_tree_protects_running_rebound_excluded_children_and_auto_reaps(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    _write_json(
        shifts_dir / "parent-old.json",
        {"conversation_id": "parent-old", "level": "L1", "slot": "l1_old", "title": "Old L1"},
    )
    _write_json(
        shifts_dir / "child-running.json",
        {
            "conversation_id": "child-running",
            "parent_conversation_id": "parent-old",
            "level": "L2",
            "slot": "l2_live",
            "done_sentinel": str(tmp_path / "not_done.json"),
        },
    )
    _write_json(
        shifts_dir / "child-rebound.json",
        {
            "conversation_id": "child-rebound",
            "parent_conversation_id": "parent-new",
            "previous_parent_cid": "parent-old",
            "level": "L2",
            "slot": "l2_rebound",
        },
    )
    _write_json(
        shifts_dir / "child-excluded.json",
        {
            "conversation_id": "child-excluded",
            "parent_conversation_id": "parent-old",
            "level": "L2",
            "slot": "l2_excl",
        },
    )
    _write_json(
        shifts_dir / "child-idle-done.json",
        {
            "conversation_id": "child-idle-done",
            "parent_conversation_id": "parent-old",
            "level": "L2",
            "slot": "l2_done",
            "title": "[SHIFT-ENDED] Done",
        },
    )

    cs_updates: dict[str, dict[str, Any]] = {}

    def _fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        cid = str(payload.get("conversationId") or "")
        if method == "GetConversation":
            state_map = {
                "parent-old": "RUN_STATE_IDLE",
                "child-running": "RUN_STATE_RUNNING",
                "child-rebound": "RUN_STATE_IDLE",
                "child-excluded": "RUN_STATE_IDLE",
                "child-idle-done": "RUN_STATE_IDLE",
            }
            return {
                "conversation": {
                    "id": cid,
                    "annotations": {"title": cid, "pinned": cid == "parent-old", "archived": False},
                    "state": {"runState": state_map.get(cid, "RUN_STATE_IDLE")},
                }
            }
        if method == "UpdateConversation":
            cs_updates[cid] = dict(payload.get("annotations") or {})
            return {"ok": True}
        return {}

    monkeypatch.setattr(org_bus, "call_cs", _fake_call_cs)

    # Default retire (cascade_active=False) protects RUNNING, rebound, and excluded children
    res = status_retire_helpers_cell.retire_conversation_tree(
        "parent-old",
        archive=True,
        recursive=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        cascade_active=False,
        exclude_cids=["child-excluded"],
    )
    assert cs_updates["parent-old"].get("pinned") is False
    assert cs_updates["parent-old"].get("archived") is True
    assert "child-idle-done" in cs_updates
    assert "child-running" not in cs_updates
    assert "child-rebound" not in cs_updates
    assert "child-excluded" not in cs_updates
    assert "child-running" in res.get("skipped_active_children", [])
    assert "child-rebound" in res.get("skipped_rebound_children", [])
    assert "child-excluded" in res.get("skipped_excluded_children", [])

    # Explicit cascade_active=True DOES retire child-running
    cs_updates.clear()
    status_retire_helpers_cell.retire_conversation_tree(
        "parent-old",
        archive=True,
        recursive=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        cascade_active=True,
    )
    assert "child-running" in cs_updates

    # cmd_retire triggers fail-open auto-reap on closeout (reaping an idle zombie card on disk)
    _write_json(
        shifts_dir / "auto-reap-zombie.json",
        {
            "conversation_id": "auto-reap-zombie",
            "level": "L2",
            "slot": "l2_auto_zombie",
            "launch_utc": _iso_offset(hours=-3),
        },
    )
    cs_updates.clear()
    monkeypatch.delenv("FRACTALPUS_SKIP_AUTO_REAP", raising=False)

    retire_args = argparse.Namespace(
        conversation_id="parent-old",
        slot="",
        all_completed=False,
        manifest="",
        archive=True,
        recursive=False,
        cascade_active=False,
        exclude_cid=[],
        reap_orphans=True,
        prefix="[SHIFT-ENDED]",
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        dry_run=False,
        budget_reservation_id="",
        actual_usd=None,
        rollback_budget=False,
        ops_dir=str(tmp_path / ".ops"),
        no_jev=True,
    )
    assert bus_retire.cmd_retire(retire_args) == 0
    zombie_after = json.loads((shifts_dir / "auto-reap-zombie.json").read_text(encoding="utf-8"))
    assert zombie_after["retired"] is True
    assert zombie_after["archived"] is True
