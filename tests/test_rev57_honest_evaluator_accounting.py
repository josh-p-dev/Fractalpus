"""Behavioral acceptance tests for Rev 57 P0 Honest Reward Evaluator,
Capability Ledger & 2-Wave Autophagy SSOT (#2580).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import types
from typing import Any

import pytest

from fractalpus.autophagy.runtime import score_organ_roi_from_ledger
from fractalpus.bus import launch as bus_launch
from fractalpus.bus import retire as bus_retire
from fractalpus.bus_cells import manifest_launch_cell, role_routing_cell, routing_telemetry_cell
from fractalpus.consolidation.autophagy import (
    detect_borax_shelfware_organs,
    extract_wave_id,
    has_canary_verification,
    has_observed_benefit,
    is_prevention_guard,
)
from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex
from fractalpus.octopus_reflexes.ledger import summarize_organ_ledger
from fractalpus.routing.thompson_bandit import ContextualThompsonBandit


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw:
            out.append(json.loads(raw))
    return out


def _fake_github_token() -> str:
    return "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1l2M3n4O5p6Q7r8"


# ---------------------------------------------------------------------------
# 1. Unverified / Failed Train Task Retirement (NO --rollback-budget)
# ---------------------------------------------------------------------------


def test_unverified_retire_without_rollback_never_fabricates_pass_or_inflates_bandit(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    _write_json(
        ops_dir / "MISSION.json",
        {
            "status": "active",
            "superseded_by": None,
            "revision": 57,
            "active_wave": {"wave": "rev57-wave-1"},
        },
    )

    cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    shifts_dir = ops_dir / "shifts"
    created = (datetime.now(timezone.utc) - timedelta(seconds=42)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "level": "L2",
            "role": "builder",
            "model": "gemini-helium-high",
            "active_gear": "high",
            "created_utc": created,
        },
    )

    # Deliberately retire a failed, unmerged Train task WITHOUT rollback_budget=True
    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[cid],
        slot="train_failed_unmerged",
        context={
            "shifts_dir": str(shifts_dir),
            "rollback_budget": False,
        },
    )

    assert res["tier_outcomes_emitted"] == 1
    assert res["role_outcomes_emitted"] == 0
    assert res["thompson_updates"] == 0
    assert res["pareto_bandit_updates"] == 0

    # Unverified administrative retirements MUST NOT pollute tier_outcomes.jsonl
    # (prevents sleep_engine / pareto_radar / thompson_bandit calibration poisoning).
    tier_rows = _read_jsonl(ops_dir / "tier_outcomes.jsonl")
    assert tier_rows == []

    audit_rows = _read_jsonl(ops_dir / "retirement_audit.jsonl")
    assert len(audit_rows) == 1
    row = audit_rows[0]
    assert row["reward_scalar"] == 0.0
    assert row["outcome_verified"] is False
    assert row["retirement_only"] is True
    assert row["wave_id"] == "rev57-wave-1"
    assert row["active_gear"] == "high"
    assert row["wall_seconds"] > 0.0

    # Administrative retirement MUST NOT feed or penalize SpecializationStore
    role_rows = _read_jsonl(ops_dir / "specialization" / "role_outcomes.jsonl")
    assert role_rows == []
    assert (
        routing_telemetry_cell._record_role_outcome_event(
            ops_dir=ops_dir,
            conversation_id=cid,
            role_id="builder",
            outcome_verified=False,
        )
        is False
    )

    # Thompson bandit posterior MUST NOT increase from unverified retirement
    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit._total_observations == 0


# ---------------------------------------------------------------------------
# 2. Verified Success Attribution & No Flag Cross-Copying
# ---------------------------------------------------------------------------


def test_verified_success_attribution_and_bandit_update(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    shifts_dir = ops_dir / "shifts"
    created = (datetime.now(timezone.utc) - timedelta(seconds=95)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "level": "L2",
            "role": "builder",
            "model": "gemini-4-neon-medium",
            "active_gear": "overdrive",
            "created_utc": created,
            "owned_globs": ["fractalpus/bus/retire.py"],
        },
    )

    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-wave-2",
        retired_cids=[cid],
        slot="verified_pr_lane",
        context={
            "shifts_dir": str(shifts_dir),
            "actual_usd": 0.12,
            "outcome_evidence": {
                "pr_number": 2580,
                "candidate_sha": "deadbeef12345678",
                "ci_passed": True,
                "merged": True,
                "verifier_verdict": "PASS",
            },
        },
    )

    assert res["thompson_updates"] == 1
    assert res["pareto_bandit_updates"] == 1

    tier_rows = _read_jsonl(ops_dir / "tier_outcomes.jsonl")
    assert len(tier_rows) == 1
    row = tier_rows[0]
    assert row["outcome_verified"] is True
    assert row["retirement_only"] is False
    assert row["pr_number"] == 2580
    assert row["commit_sha"] == "deadbeef12345678"
    assert row["candidate_sha"] == "deadbeef12345678"
    assert row["first_pass_ci"] is True
    assert row["merged"] is True
    assert row["independent_verifier_passed"] is True
    assert row["verifier_verdict"] == "PASS"
    assert row["reward_scalar"] == 1.0
    assert row["active_gear"] == "overdrive"
    assert row["wave_id"] == "rev57-wave-2"

    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit._total_observations == 1
    sel = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="critical",
        repo_stack="python",
        seed=1,
    )
    assert sel.has_empirical_evidence is True
    assert sel.gear_posteriors["overdrive"]["observations"] == 1
    state_payload = json.loads((ops_dir / "routing" / "thompson_state.json").read_text(encoding="utf-8"))
    assert state_payload["total_bandit_observations"] == 1


def test_verified_partial_failure_does_not_cross_copy_booleans(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-wave-2",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "pr_number": 2581,
            "candidate_sha": "abcdef0123456789",
            "ci_passed": True,
            "merged": False,
            "verifier_verdict": "FAIL",
        },
    )
    row = _read_jsonl(ops_dir / "tier_outcomes.jsonl")[0]
    assert row["outcome_verified"] is True
    assert row["first_pass_ci"] is True
    assert row["merged"] is False
    assert row["independent_verifier_passed"] is False
    assert row["reward_scalar"] == 0.0


# ---------------------------------------------------------------------------
# 3. Zero Gear Miscredit (high / overdrive -> NEVER "cruise")
# ---------------------------------------------------------------------------


def test_gear_recovery_from_routing_ledger_and_unknown_never_falsifies_cruise(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    shifts_dir = ops_dir / "shifts"

    for gear_name, cid in (
        ("high", "11111111-2222-4333-8444-555555555551"),
        ("overdrive", "11111111-2222-4333-8444-555555555552"),
    ):
        rdr = routing_telemetry_cell._emit_launch_routing_receipt(
            ops_dir=ops_dir,
            conversation_id=cid,
            slot=f"slot_{gear_name}",
            level="L2",
            role="builder",
            model="gemini-4-neon-medium",
            dispatch_policy={"thompson_bandit": {"selected_gear": gear_name}},
        )
        assert isinstance(rdr, dict)
        assert rdr["active_gear"] == gear_name

        # Card intentionally lacks active_gear; retire MUST recover it from routing_ledger.jsonl
        _write_json(
            shifts_dir / f"{cid}.json",
            {
                "conversation_id": cid,
                "routing_receipt_id": rdr["receipt_id"],
                "level": "L2",
                "role": "builder",
                "model": "gemini-4-neon-medium",
            },
        )
        bus_retire._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="rev57-gear-check",
            retired_cids=[cid],
            context={"shifts_dir": str(shifts_dir)},
        )

    # Truly unknown gear must emit "unknown", NEVER "cruise"
    unknown_cid = "11111111-2222-4333-8444-555555555553"
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-gear-check",
        retired_cids=[unknown_cid],
        context={"shifts_dir": str(shifts_dir)},
    )

    rows = _read_jsonl(ops_dir / "retirement_audit.jsonl")
    by_cid = {r["conversation_id"]: r["active_gear"] for r in rows}
    assert by_cid["11111111-2222-4333-8444-555555555551"] == "high"
    assert by_cid["11111111-2222-4333-8444-555555555552"] == "overdrive"
    assert by_cid[unknown_cid] == "unknown"


def test_launch_one_persists_active_gear_onto_shift_card(tmp_path: Path) -> None:
    brief_path = tmp_path / "brief.md"
    brief_path.write_text("# Task\nCheck active_gear persistence.\n", encoding="utf-8")
    patched_extras: list[dict[str, Any]] = []

    def _mint_shift_card(**kwargs: Any) -> tuple[dict[str, Any], list[Path]]:
        out_card = Path(kwargs["output_card"])
        card = {"conversation_id": kwargs["conversation_id"], "level": kwargs["level"], "role": kwargs["role"]}
        _write_json(out_card, card)
        return card, [out_card]

    stub = types.SimpleNamespace(
        _disk_guard=None,
        _disk_root_dedup_key=manifest_launch_cell._disk_root_dedup_key,
        resolve_sniper_max_files=lambda cwd=None: 20,
        resolve_project_id=lambda pid, manifest=None, cwd=None: pid or "test-proj",
        _validate_explicit_parent_cid=lambda *a, **k: (True, ""),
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
        route_model_for_role=lambda *a, **k: "gemini-helium-high",
        get_last_dispatch_policy=lambda: {"thompson_bandit": {"selected_gear": "high"}},
        _make_stigmergic_bridge=lambda *a, **k: None,
        _is_budget_or_leakage_error=lambda exc: False,
        get_budget_ledger=lambda *a, **k: None,
        budget_reserve_launch=lambda *a, **k: (None, None),
        budget_finalize_launch=lambda *a, **k: None,
        create_full_conversation=lambda **k: (
            {"id": "99999999-9999-4999-8999-999999999999", "state": {"runState": "RUN_STATE_RUNNING"}},
            "gemini-helium-high",
        ),
        _resolve_env_parent_cid=lambda: "",
        pcp_engine=types.SimpleNamespace(
            VALID_ROLES=("coordinator", "researcher", "builder", "skeptic"),
            resolve_shifts_dir=lambda ws_root=None, explicit_shifts_dir=None: Path(explicit_shifts_dir),
            mint_shift_card=_mint_shift_card,
            normalize_level=lambda lvl: str(lvl or "L2").strip().lower(),
        ),
        _index_shift_card_to_central_dir=lambda card, written, **k: written,
        normalize_task_family=lambda val, default="general": str(val or default),
        _resolve_auto_specialist_overlay=lambda **k: (None, ""),
        _render_launch_pcp_hashes=lambda **k: {},
        _record_launch_specialization=lambda **k: {},
        _emit_launch_routing_receipt=lambda **k: {"receipt_id": "rdr-high-1", "active_gear": "high"},
        _patch_written_shift_cards=lambda written, extra: patched_extras.append(dict(extra)),
        BusUserError=ValueError,
    )

    args = argparse.Namespace(
        slot="lane_high_gear",
        title="High Gear Card Persistence",
        model="",
        tags="l2,builder",
        brief_file=str(brief_path),
        output_dir=str(tmp_path / "out_high"),
        registry_json="",
        project_id="proj-test",
        level="L2",
        role="builder",
        parent_cid="0e76a2b6-6f27-4df9-a7d3-54aeae7bb1f8",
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
        no_worktree_pool=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
    )
    rc = bus_launch.cmd_launch_one(args, org_bus_mod=stub)
    assert rc == 0
    assert patched_extras
    assert patched_extras[-1]["routing_receipt_id"] == "rdr-high-1"
    assert patched_extras[-1]["active_gear"] == "high"


# ---------------------------------------------------------------------------
# 4. Live Routing Config Telemetry (routing_telemetry_cell.py)
# ---------------------------------------------------------------------------


def test_launch_routing_receipt_reads_live_policy_mode_and_peer_sniper_config(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    _write_json(
        ops_dir / "fractalpus.json",
        {
            "adaptive_routing": {"enabled": True, "policy_mode": "active"},
            "models": {"peer_sniper_enabled": True},
        },
    )

    rdr = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops_dir,
        conversation_id="44444444-4444-4444-8444-444444444444",
        slot="live_cfg_slot",
        level="L2",
        role="builder",
        model="gemini-helium-high",
        dispatch_policy={"thompson_bandit": {"selected_gear": "high"}},
    )
    assert isinstance(rdr, dict)
    assert rdr["policy_mode"] == "active"
    assert rdr["peer_sniper_enabled"] is True
    assert rdr["selected"]["external_peer_sniper"] is True
    assert rdr["active_gear"] == "high"

    # Without any gear specified, never default to "cruise"
    rdr_unknown = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops_dir,
        conversation_id="44444444-4444-4444-8444-444444444445",
        slot="no_gear_slot",
        level="L2",
        role="builder",
        model="gemini-helium-high",
    )
    assert isinstance(rdr_unknown, dict)
    assert rdr_unknown["active_gear"] == "unknown"


# ---------------------------------------------------------------------------
# 5. Quarantine Legacy Synthetic Poison Rows (thompson_bandit.py)
# ---------------------------------------------------------------------------


def test_thompson_bandit_quarantines_legacy_synthetic_rows_and_ingests_verified(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # 20 legacy synthetic poison rows: reward=1.0, merged=True, NO PR/SHA, NO outcome_verified
    poison_rows = [
        {
            "active_gear": "cruise",
            "level": "L2",
            "role": "builder",
            "first_pass_ci": True,
            "merged": True,
            "reward_scalar": 1.0,
            "pr_number": None,
            "commit_sha": "",
            "wall_seconds": 0.0,
            "actual_usd": 0.0,
        }
        for _ in range(20)
    ]
    _write_jsonl(ops_dir / "tier_outcomes.jsonl", poison_rows)

    bandit_poison_only = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit_poison_only.quarantined_unverified_rows == 20
    assert bandit_poison_only._total_observations == 0

    # Append 2 verified rows alongside the 20 poison rows
    verified_rows = [
        {
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "first_pass_ci": True,
            "merged": True,
            "reward_scalar": 1.0,
            "outcome_verified": True,
            "pr_number": 2580,
            "commit_sha": "1234abcd",
            "wall_seconds": 45.0,
            "actual_usd": 0.10,
            "repo_stack": "python",
        },
        {
            "active_gear": "unknown",
            "level": "L2",
            "role": "builder",
            "first_pass_ci": True,
            "merged": True,
            "reward_scalar": 1.0,
            "outcome_verified": True,
            "pr_number": 2581,
            "commit_sha": "5678efgh",
        },
    ]
    _write_jsonl(ops_dir / "tier_outcomes.jsonl", poison_rows + verified_rows)

    bandit_mixed = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit_mixed.quarantined_unverified_rows == 20
    # Only the verified row with a valid gear ("high") is ingested; "unknown" gear is rejected
    assert bandit_mixed._total_observations == 1


# ---------------------------------------------------------------------------
# 6. Honest Capability Ledger (fast_reflex.py & bus/launch.py)
# ---------------------------------------------------------------------------


def test_fast_reflex_zero_finding_is_invoked_only_and_real_catch_is_effective(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    _write_json(
        repo / ".ops" / "MISSION.json",
        {"status": "active", "superseded_by": None, "active_wave": {"wave": "rev57-wave-reflex"}},
    )
    ledger = repo / ".ops" / "capability_ledger.jsonl"

    # Clean code: zero findings -> invoked=1, effective=0, wave_id stamped
    clean_src = '"""Clean math helpers."""\n\ndef add(x: int, y: int) -> int:\n    """Return the sum of two integers."""\n    return x + y\n'
    clean_res = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=["src/clean_mod.py"],
        file_contents={"src/clean_mod.py": clean_src},
        ledger_path=ledger,
        execution_id="exec-clean",
    )
    assert clean_res.passed is True
    summary_clean = summarize_organ_ledger(ledger)
    for organ in ("oss_shield", "anti_sandbag_auditor", "elegance_gate"):
        assert summary_clean[organ]["invoked"] == 1
        assert summary_clean[organ]["effective"] == 0

    rows_clean = _read_jsonl(ledger)
    assert all(r["detail"].get("wave_id") == "rev57-wave-reflex" for r in rows_clean)

    # Real secret catch in oss_shield + real hard-cap catch in anti_sandbag_auditor
    dirty_code = f'TOKEN = "{_fake_github_token()}"\nHARD_CAP_WORKERS = 4\n'
    dirty_res = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=["src/dirty_mod.py"],
        file_contents={"src/dirty_mod.py": dirty_code},
        ledger_path=ledger,
        execution_id="exec-dirty",
    )
    assert dirty_res.blocked is True
    summary_after = summarize_organ_ledger(ledger)
    assert summary_after["oss_shield"]["effective"] == 1
    assert summary_after["anti_sandbag_auditor"]["effective"] == 1

    eff_rows = [r for r in _read_jsonl(ledger) if r["state"] == "effective"]
    assert len(eff_rows) >= 2
    for er in eff_rows:
        assert er["detail"].get("wave_id") == "rev57-wave-reflex"
        mb = er["detail"].get("measured_benefit")
        assert isinstance(mb, dict)
        assert mb.get("blocked") is True or mb.get("findings_count", 0) > 0 or mb.get("violations_caught", 0) > 0


def test_launch_capability_events_honest_effective_for_worktree_pool_and_architect_cones(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    _write_json(
        repo / ".ops" / "MISSION.json",
        {"status": "active", "superseded_by": None, "active_wave": {"wave": "rev57-wave-launch"}},
    )

    # worktree_pool without reuse/saved_ms -> invoked only
    assert bus_launch._record_launch_capability_events(
        repo,
        capability_id="worktree_pool",
        execution_id="launch:cold-pool",
        provenance={"reused_pool": False, "saved_ms": 0.0},
        effective=False,
    )
    # worktree_pool with reuse + positive saved_ms -> invoked + effective with measured_benefit
    assert bus_launch._record_launch_capability_events(
        repo,
        capability_id="worktree_pool",
        execution_id="launch:warm-pool",
        provenance={"reused_pool": True, "saved_ms": 120.0},
        effective=True,
        measured_benefit={"saved_ms": 120.0},
    )
    # architect_cones with 0 overlaps -> invoked only
    assert bus_launch._record_launch_capability_events(
        repo,
        capability_id="architect_cones",
        execution_id="launch:clean-cones",
        provenance={"lanes_analyzed": 2, "direct_glob_overlaps": [], "safe_for_parallel_dispatch": True},
        effective=False,
    )
    # architect_cones preventing glob overlap -> invoked + effective
    assert bus_launch._record_launch_capability_events(
        repo,
        capability_id="architect_cones",
        execution_id="launch:overlap-cones",
        provenance={
            "lanes_analyzed": 2,
            "direct_glob_overlaps": ["fractalpus/bus/retire.py"],
            "safe_for_parallel_dispatch": False,
        },
        effective=True,
        measured_benefit={"collisions_prevented": 1},
    )

    rows = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    wp_inv = [r for r in rows if r["capability_id"] == "worktree_pool" and r["state"] == "invoked"]
    wp_eff = [r for r in rows if r["capability_id"] == "worktree_pool" and r["state"] == "effective"]
    ac_inv = [r for r in rows if r["capability_id"] == "architect_cones" and r["state"] == "invoked"]
    ac_eff = [r for r in rows if r["capability_id"] == "architect_cones" and r["state"] == "effective"]

    def _event_measured_benefit(row: dict[str, Any]) -> dict[str, Any]:
        for container in (row.get("detail"), row.get("provenance"), row):
            if isinstance(container, dict) and isinstance(container.get("measured_benefit"), dict):
                return container["measured_benefit"]
        return {}

    assert len(wp_inv) == 2
    assert len(wp_eff) == 1
    assert extract_wave_id(wp_eff[0]) == "rev57-wave-launch"
    wp_prov = wp_eff[0].get("provenance")
    assert wp_prov == "live_execution" or (isinstance(wp_prov, dict) and wp_prov.get("source") == "live_execution")
    assert _event_measured_benefit(wp_eff[0]).get("saved_ms") == 120.0

    assert len(ac_inv) == 2
    assert len(ac_eff) == 1
    assert extract_wave_id(ac_eff[0]) == "rev57-wave-launch"
    ac_prov = ac_eff[0].get("provenance")
    assert ac_prov == "live_execution" or (isinstance(ac_prov, dict) and ac_prov.get("source") == "live_execution")
    assert _event_measured_benefit(ac_eff[0]).get("collisions_prevented") == 1


# ---------------------------------------------------------------------------
# 7. Unified 2-Wave Autophagy SSOT & Bucket-A Guard Exemption
# ---------------------------------------------------------------------------


def test_autophagy_ten_executions_in_one_wave_counts_as_one_wave_in_both_engines(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        {
            "schema_version": "1.0",
            "execution_id": f"exec-{i}",
            "capability_id": "dummy_productivity_organ",
            "kind": "octopus_reflex",
            "state": "invoked",
            "provenance": "live_execution",
            "detail": {"wave_id": "wave-single-1", "organ_role": "productivity_organ"},
        }
        for i in range(10)
    ]
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)

    # Shared SSOT extractor
    assert extract_wave_id(rows[0]) == "wave-single-1"

    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    assert rt["observation_waves_seen"] == 1
    assert rt["eligible_for_pruning"] is False
    assert rt["organ_scores"]["dummy_productivity_organ"]["observation_waves"] == 1
    assert rt["compost_recommendations"] == []

    cons = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["dummy_productivity_organ"],
    )
    assert cons["waves_observed"] == ["wave-single-1"]
    assert cons["compost_ids"] == []

    from fractalpus.octopus_brain import run_self_tooling_cycle, summarize_organ_ledger

    organ = "dummy_productivity_organ"
    assert summarize_organ_ledger(tmp_path)[organ]["observation_waves"] == 1
    report = run_self_tooling_cycle(tmp_path, wave_id="wave-single-1", min_observation_waves=2)
    roi = report["organs"]["autophagy"]
    assert roi["observation_waves_seen"] == 1
    assert roi["organ_scores"][organ]["observation_waves"] == 1
    assert report["ledger_summary"][organ]["observation_waves"] == 1


def test_autophagy_exempts_bucket_a_prevention_guard_while_composting_productivity_organ(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    assert is_prevention_guard("oss_shield") is True
    assert is_prevention_guard("elegance_gate") is False

    rows: list[dict[str, Any]] = []
    for wave in ("rev57-w1", "rev57-w2"):
        for run_idx in (1, 2):
            rows.append(
                {
                    "schema_version": "1.0",
                    "execution_id": f"exec-oss-{wave}-{run_idx}",
                    "capability_id": "oss_shield",
                    "kind": "octopus_reflex",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {"wave_id": wave, "organ_role": "prevention_guard", "bucket": "A"},
                }
            )
            rows.append(
                {
                    "schema_version": "1.0",
                    "execution_id": f"exec-elegance-{wave}-{run_idx}",
                    "capability_id": "elegance_gate",
                    "kind": "octopus_reflex",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {
                        "wave_id": wave,
                        "organ_role": "productivity_organ",
                        "comparative_evaluation": {
                            "evaluated": True,
                            "marginal_utility": -0.2,
                            "redundant": True,
                        },
                    },
                }
            )
        rows.append(
            {
                "schema_version": "1.0",
                "execution_id": f"exec-unused-{wave}",
                "capability_id": "unused_productivity_organ",
                "kind": "octopus_reflex",
                "state": "available",
                "provenance": "live_execution",
                "detail": {"wave_id": wave, "organ_role": "productivity_organ"},
            }
        )
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)

    # Runtime autophagy: Bucket-A guard protected, invoked==0 is integration_gap (never composted),
    # fairly integrated + comparatively redundant productivity organ -> review_for_compost.
    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    assert rt["observation_waves_seen"] == 2
    assert rt["eligible_for_pruning"] is True
    compost_ids_rt = {c["capability_id"] for c in rt["compost_recommendations"]}
    assert "oss_shield" not in compost_ids_rt
    assert "unused_productivity_organ" not in compost_ids_rt
    assert "elegance_gate" in compost_ids_rt
    assert rt["organ_scores"]["unused_productivity_organ"]["status"] == "integration_gap"
    assert rt["organ_scores"]["unused_productivity_organ"]["compost_candidate"] is False
    assert rt["organ_scores"]["unused_productivity_organ"]["recommended_action"] == "diagnose_and_integrate"
    assert rt["organ_scores"]["oss_shield"]["organ_class"] == "prevention_guard"
    assert rt["organ_scores"]["oss_shield"]["status"] == "protected_prevention_guard"
    assert rt["organ_scores"]["oss_shield"]["compost_candidate"] is False
    assert rt["organ_scores"]["oss_shield"]["eligible_exposure_count"] == 4
    assert "oss_shield" in rt["protected_prevention_guards"]

    # Consolidation autophagy
    cons = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["oss_shield", "elegance_gate", "unused_productivity_organ"],
    )
    assert "oss_shield" not in cons["compost_ids"]
    assert "unused_productivity_organ" not in cons["compost_ids"]
    assert "unused_productivity_organ" in cons["integration_gap_ids"]
    assert "elegance_gate" in cons["compost_ids"]
    protected = {p["organ_id"]: p for p in cons["protected_prevention_guards"]}
    assert "oss_shield" in protected
    assert protected["oss_shield"]["status"] == "protected_prevention_guard"
    assert protected["oss_shield"]["compost_candidate"] is False


# ---------------------------------------------------------------------------
# 8. Shift-Left Astra Regression Suite (P1 #1-#7, P2 #8-#9)
# ---------------------------------------------------------------------------


def test_thompson_replay_preserves_verified_reward_direction_and_deduplicates(
    tmp_path: Path,
) -> None:
    # Case A: Rolled-back successful merge -> reward_scalar=0.0 -> replayed as EXACTLY 1 failure
    ops_rb = tmp_path / "ops_rb"
    ops_rb.mkdir(parents=True)
    cid_rb = "dddddddd-1111-4111-8111-111111111111"
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_rb,
        wave_id="rev57-rb",
        retired_cids=[cid_rb],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "rollback_budget": True,
            "pr_number": 3001,
            "candidate_sha": "aaa1111",
            "ci_passed": True,
            "merged": True,
            "verifier_verdict": "PASS",
        },
    )
    bandit_rb = ContextualThompsonBandit.from_ops_dir(ops_rb)
    assert bandit_rb._total_observations == 1
    post_rb = bandit_rb.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    assert post_rb["observations"] == 1
    assert post_rb["beta"] == bandit_rb.prior_beta + 1.0
    assert post_rb["alpha"] == bandit_rb.prior_alpha

    # Case B: Verified non-PR PASS -> reward_scalar=1.0 -> replayed as EXACTLY 1 success
    ops_nonpr = tmp_path / "ops_nonpr"
    ops_nonpr.mkdir(parents=True)
    cid_nonpr = "dddddddd-2222-4222-8222-222222222222"
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_nonpr,
        wave_id="rev57-nonpr",
        retired_cids=[cid_nonpr],
        context={
            "active_gear": "overdrive",
            "level": "L2",
            "role": "builder",
            "verified_non_pr_outcome": {"verdict": "PASS", "receipt_id": "rcpt-1"},
            "merged": False,
        },
    )
    bandit_nonpr = ContextualThompsonBandit.from_ops_dir(ops_nonpr)
    assert bandit_nonpr._total_observations == 1
    post_nonpr = bandit_nonpr.select(
        level="L2", role="builder", complexity_bucket="critical", repo_stack="unknown", seed=1
    ).gear_posteriors["overdrive"]
    assert post_nonpr["observations"] == 1
    assert post_nonpr["alpha"] == bandit_nonpr.prior_alpha + 1.0
    assert post_nonpr["beta"] == bandit_nonpr.prior_beta

    # Case C: Successful retry (first_pass_ci=False, merged=True, reward_scalar=1.0) -> 1 success
    ops_retry = tmp_path / "ops_retry"
    ops_retry.mkdir(parents=True)
    cid_retry = "dddddddd-3333-4333-8333-333333333333"
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_retry,
        wave_id="rev57-retry",
        retired_cids=[cid_retry],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "pr_number": 3002,
            "candidate_sha": "bbb2222",
            "ci_passed": False,
            "merged": True,
        },
    )
    bandit_retry = ContextualThompsonBandit.from_ops_dir(ops_retry)
    assert bandit_retry._total_observations == 1
    post_retry = bandit_retry.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    assert post_retry["observations"] == 1
    assert post_retry["alpha"] == bandit_retry.prior_alpha + 1.0


def test_quarantine_cannot_be_bypassed_by_matching_conversation_id(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "eeeeeeee-1111-4111-8111-111111111111"
    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            {
                "conversation_id": cid,
                "active_gear": "high",
                "level": "L2",
                "role": "builder",
                "outcome_verified": True,
                "pr_number": 3010,
                "commit_sha": "dead1111",
                "merged": False,
                "first_pass_ci": False,
                "reward_scalar": 0.0,
            }
        ],
    )
    _write_jsonl(
        ops_dir / "specialization" / "role_outcomes.jsonl",
        [
            {
                "conversation_id": cid,
                "role_id": "builder",
                "verified_pass": True,
                "first_pass_merge": True,
                "ci_passed": True,
                "outcome_verified": False,
            }
        ],
    )

    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit.quarantined_unverified_rows == 1
    assert bandit._total_observations == 1
    post = bandit.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    assert post["alpha"] == bandit.prior_alpha
    assert post["beta"] == bandit.prior_beta + 1.0


def test_pending_non_pr_verdict_is_rejected_as_unverified(tmp_path: Path) -> None:
    ev = bus_retire._extract_verified_outcome_evidence(
        {},
        {"verified_non_pr_outcome": {"verdict": "PENDING"}, "merged": False},
        False,
    )
    assert ev["outcome_verified"] is False
    assert ev["verified_pass"] is False
    assert ev["reward_scalar"] == 0.0


def test_launch_receipts_produce_identical_keep_and_ms_saved_across_both_autophagy_engines(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)

    for wave in ("rev57-launch-w1", "rev57-launch-w2"):
        assert bus_launch._record_launch_capability_events(
            repo,
            capability_id="worktree_pool",
            execution_id=f"launch:{wave}",
            provenance={"reused_pool": True, "saved_ms": 120.0},
            effective=True,
            wave_id=wave,
            measured_benefit={"saved_ms": 120.0},
        )

    rt = score_organ_roi_from_ledger(repo, min_observation_waves=2, emit_ledger=False)
    assert rt["organ_scores"]["worktree_pool"]["status"] == "keep"
    assert rt["organ_scores"]["worktree_pool"]["effective"] == 2
    assert rt["organ_scores"]["worktree_pool"]["ms_saved"] == 240.0
    assert rt["compost_recommendations"] == []

    cons = detect_borax_shelfware_organs(
        ops_dir, min_zero_effective_waves=2, organ_ids=["worktree_pool"]
    )
    assert cons["compost_ids"] == []
    assert cons["waves_observed"] == ["rev57-launch-w1", "rev57-launch-w2"]


def test_has_observed_benefit_rejects_estimated_and_dogfood_without_measured_benefit() -> None:
    assert has_observed_benefit({"saved_ms": 150.0, "estimated": True}) is False
    assert has_observed_benefit({"detail": {"saved_ms": 150.0, "is_estimate": True}}) is False
    assert has_observed_benefit({"provenance": {"measured_benefit": {"saved_ms": 150.0, "estimated": True}}}) is False
    assert has_observed_benefit({"detail": {"saved_ms": 150.0, "dogfood": True}}) is False
    assert has_observed_benefit({"detail": {"dogfood": True, "measured_benefit": {"saved_ms": 150.0}}}) is True


def test_worktree_pool_meta_keys_preserve_reused_pool_and_saved_ms() -> None:
    plan = {
        "selected_volume": "C:",
        "spilled_over": True,
        "worktree_path": "C:/pool/wt1",
        "reused_pool": True,
        "saved_ms": 88.5,
        "extra_ignored": "nope",
    }
    meta = bus_launch._extract_worktree_pool_metadata(plan)
    assert meta is not None
    assert meta["reused_pool"] is True
    assert meta["saved_ms"] == 88.5
    assert "extra_ignored" not in meta


def test_prevention_guard_canary_verified_requires_explicit_canary_not_live_catch(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        {
            "schema_version": "1.0",
            "execution_id": "exec-live-catch",
            "capability_id": "oss_shield",
            "state": "invoked",
            "provenance": "live_execution",
            "detail": {"wave_id": "rev57-c1", "organ_role": "prevention_guard"},
        },
        {
            "schema_version": "1.0",
            "execution_id": "exec-live-catch",
            "capability_id": "oss_shield",
            "state": "effective",
            "provenance": "live_execution",
            "detail": {
                "wave_id": "rev57-c1",
                "organ_role": "prevention_guard",
                "measured_benefit": {"blocked": True, "findings_count": 1},
            },
        },
    ]
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)
    assert has_canary_verification(rows[1]) is False

    rt_live = score_organ_roi_from_ledger(tmp_path, min_observation_waves=1, emit_ledger=False)
    cons_live = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=1, organ_ids=["oss_shield"])
    assert rt_live["organ_scores"]["oss_shield"]["canary_verified"] is False
    assert cons_live["protected_prevention_guards"][0]["canary_verified"] is False

    # Now append an explicit synthetic canary verification record
    rows.append(
        {
            "schema_version": "1.0",
            "execution_id": "exec-canary",
            "capability_id": "oss_shield",
            "state": "effective",
            "provenance": "live_execution",
            "detail": {
                "wave_id": "rev57-c2",
                "organ_role": "prevention_guard",
                "synthetic_canary_passed": True,
                "measured_benefit": {"blocked": True, "findings_count": 1},
            },
        }
    )
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)
    assert has_canary_verification(rows[-1]) is True

    rt_canary = score_organ_roi_from_ledger(tmp_path, min_observation_waves=1, emit_ledger=False)
    cons_canary = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=1, organ_ids=["oss_shield"])
    assert rt_canary["organ_scores"]["oss_shield"]["canary_verified"] is True
    assert cons_canary["protected_prevention_guards"][0]["canary_verified"] is True


# ---------------------------------------------------------------------------
# 9. Astra Round-2 Regression Suite (Cross-PR, Corrections, Context, Parity)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("veto", "verified"),
    [
        ({"outcome_verified": False}, False),
        ({"retirement_only": True}, False),
        ({"verifier_verdict": " fail "}, True),
        ({"independent_verifier_passed": False}, True),
        ({"verified_pass": False}, True),
        ({"verified_non_pr_outcome": {"verdict": "FAIL"}}, True),
    ],
)
def test_compatible_veto_overrides_nested_verified_merge(veto: dict[str, Any], verified: bool) -> None:
    win = {
        "outcome_verified": True, "merged": True, "verifier_verdict": "PASS",
        "independent_verifier_passed": True, "verified_pass": True,
    }
    ctx = {"pr_number": 42, "outcome_evidence": win}
    for card, evidence in (
        ({}, {**ctx, **veto}),
        ({}, {**ctx, "verified_outcome": veto}),
        ({"pr_number": 42, **veto}, ctx),
    ):
        result = bus_retire._extract_verified_outcome_evidence(card, evidence, False)
        assert result["outcome_verified"] is verified
        assert result["retirement_only"] is not verified
        assert result["verified_pass"] is False
        assert result["reward_scalar"] == 0.0

    unrelated = bus_retire._extract_verified_outcome_evidence({"pr_number": 43, **veto}, ctx, False)
    assert unrelated["reward_scalar"] == 1.0


def test_cross_pr_contamination_and_explicit_outcome_verified_false_veto() -> None:
    card = {"pr_number": 1, "merged": True, "ci_passed": True, "verifier_verdict": "PASS"}
    ctx = {"pr_number": 2, "verifier_verdict": "FAIL"}
    ev = bus_retire._extract_verified_outcome_evidence(card, ctx, False)
    assert ev["pr_number"] == 2
    assert ev["merged"] is False
    assert ev["verified_pass"] is False
    assert ev["reward_scalar"] == 0.0

    # Explicit outcome_verified=False MUST hard-veto even with merged PR fields
    ev_veto = bus_retire._extract_verified_outcome_evidence(
        card, {"outcome_verified": False, "pr_number": 1}, False
    )
    assert ev_veto["outcome_verified"] is False
    assert ev_veto["verified_pass"] is False
    assert ev_veto["reward_scalar"] == 0.0

    # First-pass CI/merge failures preserved independently when eventual retry passes
    ev_retry = bus_retire._extract_verified_outcome_evidence(
        {},
        {
            "pr_number": 10,
            "candidate_sha": "abc999",
            "first_pass_ci": False,
            "ci_passed": True,
            "first_pass_merge": False,
            "merged": True,
        },
        False,
    )
    assert ev_retry["ci_passed"] is True
    assert ev_retry["first_pass_ci"] is False
    assert ev_retry["merged"] is True
    assert ev_retry["first_pass_merge"] is False
    assert ev_retry["reward_scalar"] == 1.0


def test_corrected_rollback_supersedes_earlier_success_and_preserves_context(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "ffffffff-1111-4111-8111-111111111111"

    # Initial verified merge on low-complexity python task dispatched on high
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-corr-1",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "complexity_bucket": "low",
            "owned_globs": ["fractalpus/bus/retire.py"],
            "pr_number": 4001,
            "candidate_sha": "sha4001",
            "ci_passed": True,
            "merged": True,
        },
    )
    tier_rows = _read_jsonl(ops_dir / "tier_outcomes.jsonl")
    assert tier_rows[0]["complexity_bucket"] == "low"
    assert tier_rows[0]["repo_stack"] == "python"

    # Later verified rollback for the same conversation MUST supersede the earlier success
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-corr-2",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "complexity_bucket": "low",
            "owned_globs": ["fractalpus/bus/retire.py"],
            "rollback_budget": True,
            "pr_number": 4001,
            "candidate_sha": "sha4001",
            "ci_passed": True,
            "merged": True,
        },
    )

    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit._total_observations == 1
    sel = bandit.select(
        level="L2", role="builder", complexity_bucket="low", repo_stack="python", seed=1
    )
    assert sel.resolved_backoff_key == "l2|builder|low|python"
    post = sel.gear_posteriors["high"]
    assert post["observations"] == 1
    assert post["alpha"] == bandit.prior_alpha
    assert post["beta"] == bandit.prior_beta + 1.0


@pytest.mark.parametrize("extra", [{}, {"kind": "organ"}, {"kind": "organ", "provenance": {}}])
def test_autophagy_rejects_missing_provenance_and_invalid_savings_identically(
    tmp_path: Path, extra: dict[str, Any],
) -> None:
    # Missing provenance -> BOTH runtime and consolidation reject effective credit
    ops_dir = tmp_path / ".ops"
    rows = []
    for w in ("w1", "w2"):
        rows.append(
            {
                "execution_id": f"e-{w}",
                "capability_id": "no_prov_organ",
                "state": "invoked",
                **extra,
                "detail": {"wave_id": w},
            }
        )
        rows.append(
            {
                "execution_id": f"e-{w}",
                "capability_id": "no_prov_organ",
                "state": "effective",
                **extra,
                "detail": {"wave_id": w, "measured_benefit": {"saved_ms": 100.0}},
            }
        )
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)
    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    cons = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=2, organ_ids=["no_prov_organ"])
    assert rt["organ_scores"]["no_prov_organ"]["effective"] == 0
    assert rt["organ_scores"]["no_prov_organ"]["ms_saved"] == 0.0
    assert rt["organ_scores"]["no_prov_organ"]["status"] == "active_low_effect"
    assert rt["organ_scores"]["no_prov_organ"]["compost_candidate"] is False
    assert "no_prov_organ" not in cons["compost_ids"]
    assert "no_prov_organ" in cons["active_low_effect_ids"]

    # Fractional tokens, estimate-only tokens, and measured_benefit=None with outer savings MUST be rejected
    assert has_observed_benefit({"detail": {"tokens_saved": 1.5}}) is False
    assert has_observed_benefit({"detail": {"tokens_saved_est": 500}}) is False
    assert has_observed_benefit({"detail": {"measured_benefit": None, "saved_ms": 100.0}}) is False


def test_thompson_rejects_pending_verdict_with_receipt_id_and_handles_huge_reward_int(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            {
                "active_gear": "high",
                "outcome_verified": True,
                "verified_non_pr_outcome": True,
                "verifier_verdict": "PENDING",
                "receipt_id": "rdr-launch-123",
                "passed": True,
                "reward_scalar": 1.0,
            },
            {
                "active_gear": "high",
                "outcome_verified": True,
                "pr_number": 5001,
                "commit_sha": "abc5001",
                "reward_scalar": int("9" * 501),
            },
        ],
    )
    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit._total_observations == 0
    assert bandit.quarantined_unverified_rows == 1


# ---------------------------------------------------------------------------
# 10. Astra Round-3 Regression Suite (Stale DONE, Pareto Dedup, Provenance, Config)
# ---------------------------------------------------------------------------


def test_stale_done_sentinel_from_different_conversation_is_rejected(tmp_path: Path) -> None:
    stale_done = tmp_path / "DONE.json"
    _write_json(
        stale_done,
        {
            "conversation_id": "old-conv-99",
            "pr_number": 99,
            "merged": True,
            "ci_passed": True,
            "verifier_verdict": "PASS",
        },
    )
    ev = bus_retire._extract_verified_outcome_evidence(
        {"conversation_id": "new-conv-123", "done_sentinel": str(stale_done), "pr_number": 123},
        {},
        False,
        conversation_id="new-conv-123",
    )
    assert ev["outcome_verified"] is False
    assert ev["reward_scalar"] == 0.0


def test_pareto_bandit_rollback_deduplicates_pulls_and_spend(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "12121212-1212-4121-8121-121212121212"

    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-p1",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "model": "gemini-helium-high",
            "actual_usd": 0.15,
            "pr_number": 6001,
            "candidate_sha": "sha6001",
            "ci_passed": True,
            "merged": True,
        },
    )
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-p2",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "model": "gemini-helium-high",
            "actual_usd": 0.15,
            "rollback_budget": True,
            "pr_number": 6001,
            "candidate_sha": "sha6001",
            "ci_passed": True,
            "merged": True,
        },
    )
    pb_state = json.loads((ops_dir / "routing" / "pareto_bandit_state.json").read_text(encoding="utf-8"))
    arm = pb_state["arms"]["gemini-helium-high"]
    assert arm["n_pulls"] == 1
    assert pb_state["total_spend_usd"] == 0.15
    assert arm["direct_mean"] == 0.0


@pytest.mark.parametrize("fail_append", [False, True])
def test_rollback_preserves_spend_and_reward_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_append: bool,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cid = "12121212-1212-4121-8121-121212121213"

    def retire(**evidence: Any) -> dict[str, Any]:
        return bus_retire._run_post_retire_hooks(
            repo_root=tmp_path, ops_dir=ops, retired_cids=[cid], wave_id="wave-1",
            context={
                "level": "L2", "role": "builder", "model": "model-a", "active_gear": "high",
                "complexity_bucket": "low", "repo_stack": "python", "pr_number": 6002,
                **evidence,
            },
        )

    def fail_write(*args: Any, **kwargs: Any) -> None:
        raise OSError("tier append unavailable")

    assert retire(merged=True, actual_usd=0.15)["tier_outcomes_emitted"] == 1
    with monkeypatch.context() as patch:
        if fail_append:
            patch.setattr(bus_retire.resolve_org_bus(), "emit_tier_outcome_entry", fail_write)
        result = retire(rolled_back=True)
    assert result["tier_outcomes_emitted"] == int(not fail_append)
    assert result["role_outcomes_emitted"] == 1
    rows = _read_jsonl(ops / "tier_outcomes.jsonl")
    assert len(rows) == (1 if fail_append else 2)
    assert rows[-1]["actual_usd"] == pytest.approx(0.15)
    assert rows[-1]["reward_scalar"] == float(fail_append)

    state = json.loads((ops / "routing" / "thompson_state.json").read_text(encoding="utf-8"))
    assert state["observation_count"] == 1
    post = state["posteriors"]["l2|builder|low|python"]["high"]
    assert (post["alpha"], post["beta"], post["observations"]) == (2, 2, 1)
    assert post["mean_cost_usd"] == pytest.approx(0.15)
    fresh = ContextualThompsonBandit.from_ops_dir(ops)
    assert fresh._total_observations == 1
    assert fresh._ingested_conv_obs[cid].pass_at_1 is False
    assert fresh._ingested_conv_obs[cid].cost_usd == pytest.approx(0.15)
    pareto = json.loads((ops / "routing" / "pareto_bandit_state.json").read_text(encoding="utf-8"))
    assert pareto["total_spend_usd"] == pytest.approx(0.15)
    arm = pareto["arms"]["model-a"]
    assert (arm["n_pulls"], arm["direct_mean"]) == (1, 0)
    role, = _read_jsonl(ops / "specialization" / "role_outcomes.jsonl")
    assert role["verified_pass"] is False and role["rolled_back"] is True
    assert role["token_cost_usd"] == pytest.approx(0.15)

    # A new durable outcome must retire any pending correction.
    assert retire(merged=True, cost_usd=0.0)["tier_outcomes_emitted"] == 1
    recovered = ContextualThompsonBandit.from_ops_dir(ops)
    assert recovered._total_observations == 1
    assert recovered._ingested_conv_obs[cid].pass_at_1 is True
    assert recovered._ingested_conv_obs[cid].cost_usd == 0.0


@pytest.mark.parametrize("ledger", [
    "tier_outcomes.jsonl", "specialization/role_outcomes.jsonl", "role_outcomes.jsonl", "routing_ledger.jsonl",
])
def test_thompson_replay_read_error_preserves_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: str,
) -> None:
    state = _write_json(tmp_path / "routing" / "thompson_state.json", {"observation_count": 12})
    original = state.read_bytes()
    broken = _write_jsonl(tmp_path / ledger, [_verified_win()])
    real_open = Path.open

    def open_ledger(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == broken:
            raise PermissionError("transient read failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_ledger)
    assert bus_retire._update_thompson_bandit_on_retire(
        target_ops=tmp_path, repo_root=tmp_path,
        shift_records=[{**_verified_win(), "active_gear": "high"}],
    ) == 0
    assert state.read_bytes() == original
    diagnostic, = _read_jsonl(tmp_path / "degraded_organs.jsonl")
    assert diagnostic["organ"] == "thompson_replay"
    assert diagnostic["error_type"] == "PermissionError"


@pytest.mark.parametrize("ledger", [
    "tier_outcomes.jsonl", "specialization/role_outcomes.jsonl", "role_outcomes.jsonl", "routing_ledger.jsonl",
])
def test_thompson_unkeyed_incremental_ingest_is_idempotent(tmp_path: Path, ledger: str) -> None:
    event = _verified_win()
    del event["conversation_id"]
    path = _write_jsonl(tmp_path / ledger, [event])
    bandit = ContextualThompsonBandit()
    assert [bandit.ingest_ops_dir(tmp_path) for _ in range(3)] == [1, 0, 0]
    assert bandit._total_observations == 1
    _write_jsonl(path, [dict(reversed(event.items())), {**event, "pr_number": 2}])
    assert bandit.ingest_ops_dir(tmp_path) == 1
    assert bandit._total_observations == 2
    assert bandit._posteriors == ContextualThompsonBandit.from_ops_dir(tmp_path)._posteriors


@pytest.mark.parametrize("ledger", [
    "tier_outcomes.jsonl", "specialization/role_outcomes.jsonl", "role_outcomes.jsonl", "routing_ledger.jsonl",
])
def test_omitted_correction_cost_inherits_prior_measurement(tmp_path: Path, ledger: str) -> None:
    win = {**_verified_win(), "model": "model-a", "cost_usd": 0.15}
    rollback = {**_verified_win(), "model": "model-a", "rolled_back": True}
    _write_jsonl(tmp_path / ledger, [win, rollback])
    fresh = ContextualThompsonBandit.from_ops_dir(tmp_path)
    assert fresh._total_observations == 1
    assert fresh._ingested_conv_obs["corrected"].cost_usd == pytest.approx(0.15)
    if ledger == "tier_outcomes.jsonl":
        bus_retire._update_pareto_bandit_on_retire(target_ops=tmp_path, shift_records=[rollback])
        path = tmp_path / "routing" / "pareto_bandit_state.json"
        assert json.loads(path.read_text(encoding="utf-8"))["total_spend_usd"] == pytest.approx(0.15)


def test_thompson_strict_routing_feedback_and_unknown_gear_rollback(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "34343434-3434-4343-8343-343434343434"
    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            {
                "conversation_id": cid,
                "active_gear": "high",
                "level": "L2",
                "role": "builder",
                "outcome_verified": True,
                "pr_number": 7001,
                "commit_sha": "sha7001",
                "merged": True,
                "reward_scalar": 1.0,
            },
            {
                "conversation_id": cid,
                "active_gear": "unknown",
                "level": "L2",
                "role": "builder",
                "outcome_verified": True,
                "pr_number": 7001,
                "commit_sha": "sha7001",
                "rolled_back": True,
                "reward_scalar": 0.0,
            },
        ],
    )
    _write_jsonl(
        ops_dir / "routing_ledger.jsonl",
        [
            {
                "schema": "routing_outcome_v1",
                "gear": "high",
                "passed": True,
                "outcome_verified": "false",
            }
        ],
    )
    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    assert bandit.quarantined_unverified_rows == 1
    assert bandit._total_observations == 1
    post = bandit.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    assert post["alpha"] == bandit.prior_alpha
    assert post["beta"] == bandit.prior_beta + 1.0


def test_autophagy_accepts_live_organ_provenance_skips_smartscripts_and_uses_observed_savings(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        {
            "execution_id": "e1",
            "capability_id": "brain_organ",
            "kind": "organ",
            "state": "invoked",
            "provenance": "live",
            "detail": {"wave_id": "w1"},
        },
        {
            "execution_id": "e1",
            "capability_id": "brain_organ",
            "kind": "organ",
            "state": "effective",
            "provenance": "live",
            "detail": {
                "wave_id": "w1",
                "saved_ms": 9999.0,
                "measured_benefit": {"tokens_saved": 3},
            },
        },
        {
            "execution_id": "s1",
            "capability_id": "my_smartscript",
            "kind": "smartscript",
            "state": "invoked",
            "provenance": "live_execution",
            "detail": {"wave_id": "w1"},
        },
        {
            "execution_id": "s2",
            "capability_id": "my_smartscript",
            "kind": "smartscript",
            "state": "invoked",
            "provenance": "live_execution",
            "detail": {"wave_id": "w2"},
        },
    ]
    _write_jsonl(ops_dir / "capability_ledger.jsonl", rows)
    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    assert rt["organ_scores"]["brain_organ"]["effective"] == 1
    assert rt["organ_scores"]["brain_organ"]["tokens_saved_est"] == 3
    assert rt["organ_scores"]["brain_organ"]["ms_saved"] == 0.0
    assert "my_smartscript" not in rt["organ_scores"]

    cons = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=2, organ_ids=["brain_organ"])
    assert cons["compost_ids"] == []


def test_routing_telemetry_reads_adaptive_routing_mode_key() -> None:
    assert (
        routing_telemetry_cell._resolve_live_policy_mode(
            None, None, {"adaptive_routing": {"mode": "active"}}
        )
        == "active"
    )


# ---------------------------------------------------------------------------
# 9. Shift-Left Astra Round-4 Regression Suite (All 5 P1 + 4 P2)
# ---------------------------------------------------------------------------


def test_disjoint_artifact_identities_cannot_combine_and_incompatible_veto_ignored() -> None:
    # P1 #1a: ctx has candidate_sha="other", card has pr_number=123, merged=True -> NO shared identity.
    ev = bus_retire._extract_verified_outcome_evidence(
        {"pr_number": 123, "merged": True},
        {"candidate_sha": "other"},
        False,
    )
    assert ev["outcome_verified"] is False
    assert ev["reward_scalar"] == 0.0

    # P1 #1b: incompatible card source with outcome_verified=False must not veto primary ctx artifact.
    ev_veto = bus_retire._extract_verified_outcome_evidence(
        {"pr_number": 999, "outcome_verified": False},
        {"pr_number": 123, "candidate_sha": "sha123", "merged": True, "ci_passed": True},
        False,
    )
    assert ev_veto["outcome_verified"] is True
    assert ev_veto["verified_pass"] is True
    assert ev_veto["reward_scalar"] == 1.0


def test_engineering_rollback_without_budget_rollback_zeros_reward_and_emits_true(
    tmp_path: Path,
) -> None:
    # P1 #2: card has commit_sha="abc", merged=True, rolled_back=True with rollback_budget=False.
    ev = bus_retire._extract_verified_outcome_evidence(
        {"commit_sha": "abc", "merged": True, "rolled_back": True},
        {},
        False,
    )
    assert ev["outcome_verified"] is True
    assert ev["rolled_back"] is True
    assert ev["verified_pass"] is False
    assert ev["reward_scalar"] == 0.0

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "99999999-1111-4111-8111-111111111111"
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="rev57-eng-rb",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "commit_sha": "abc",
            "merged": True,
            "rolled_back": True,
            "rollback_budget": False,
        },
    )
    rows = _read_jsonl(ops_dir / "tier_outcomes.jsonl")
    assert len(rows) == 1
    assert rows[0]["rolled_back"] is True
    assert rows[0]["reward_scalar"] == 0.0
    assert rows[0]["outcome_verified"] is True


def test_thompson_strict_routing_outcome_v1_quarantined_without_opt_in(tmp_path: Path) -> None:
    # P1 #3: bare routing_outcome_v1 with gear=high, passed=True must be quarantined by default.
    ledger = tmp_path / "routing_ledger.jsonl"
    _write_jsonl(
        ledger,
        [{"schema": "routing_outcome_v1", "gear": "high", "passed": True}],
    )
    strict_bandit = ContextualThompsonBandit()
    assert strict_bandit.ingest_routing_ledger(ledger) == 0
    assert strict_bandit.quarantined_unverified_rows == 1
    assert strict_bandit._total_observations == 0

    legacy_bandit = ContextualThompsonBandit()
    assert legacy_bandit.ingest_routing_ledger(ledger, require_verified=False) == 1
    assert legacy_bandit._total_observations == 1


def test_exact_receipt_id_gear_match_does_not_fallback_to_earlier_dispatch(
    tmp_path: Path,
) -> None:
    # P1 #4: (r1, high) followed by (r2, unknown) for same conversation_id resolves r2 -> unknown.
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "routing_ledger.jsonl",
        [
            {"receipt_id": "r1", "conversation_id": "conv-same", "active_gear": "high"},
            {"receipt_id": "r2", "conversation_id": "conv-same", "active_gear": "unknown"},
        ],
    )
    gear_r2 = bus_retire._resolve_active_gear(
        "conv-same",
        {"routing_receipt_id": "r2"},
        {},
        ops_dir,
    )
    assert gear_r2 == "unknown"
    gear_r1 = bus_retire._resolve_active_gear(
        "conv-same",
        {"routing_receipt_id": "r1"},
        {},
        ops_dir,
    )
    assert gear_r1 == "high"


def test_real_record_organ_result_parity_across_both_autophagy_engines_without_allowlist(
    tmp_path: Path,
) -> None:
    # P1 #5 + P2 #9: real record_organ_result + smartscript + fixture-only organ ->
    # BOTH score_organ_roi_from_ledger and detect_borax_shelfware_organs agree WITHOUT organ_ids!
    from fractalpus.octopus_brain.ledger import record_organ_result

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"status": "active", "wave_id": "rev57-wave-1"}),
        encoding="utf-8",
    )
    record_organ_result(
        tmp_path,
        capability_id="real_brain_organ",
        execution_id="cycle-1",
        effective=True,
        tokens_saved_est=100,
        ms_saved=45.0,
        detail={"measured_benefit": {"saved_ms": 45.0}},
    )
    record_organ_result(
        tmp_path,
        capability_id="real_brain_organ",
        execution_id="cycle-2",
        effective=True,
        tokens_saved_est=120,
        ms_saved=55.0,
        detail={"measured_benefit": {"saved_ms": 55.0}},
        wave_id="rev57-wave-2",
    )
    # Append a smartscript and a fixture-only organ across 2 waves (0 effective)
    with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
        for w in ("rev57-wave-1", "rev57-wave-2"):
            fh.write(
                json.dumps(
                    {
                        "capability_id": "some_smartscript",
                        "kind": "smartscript",
                        "state": "invoked",
                        "provenance": "live_execution",
                        "detail": {"wave_id": w},
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "capability_id": "fixture_only_organ",
                        "kind": "organ",
                        "state": "invoked",
                        "fixture": True,
                        "detail": {"wave_id": w},
                    }
                )
                + "\n"
            )

    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    assert rt["untagged_records_skipped"] == 0
    assert "real_brain_organ" in rt["keep_organs"]
    assert rt["organ_scores"]["real_brain_organ"]["ms_saved"] == pytest.approx(100.0)
    assert "some_smartscript" not in rt["organ_scores"]
    assert "fixture_only_organ" not in rt["organ_scores"]

    cons = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=2)
    assert "real_brain_organ" not in cons["compost_ids"]
    assert "some_smartscript" not in cons["compost_ids"]
    assert "fixture_only_organ" not in cons["compost_ids"]


def test_thompson_incremental_correction_matches_fresh_replay_and_all_ledgers(
    tmp_path: Path,
) -> None:
    # P2 #6 + P2 #7: incremental $10/10s success -> $2/2s rollback matches fresh replay bit-for-bit,
    # and corrections work consistently across routing_ledger, role_outcomes, and specialization/role_outcomes.
    ops_dir = tmp_path / "ops_inc"
    ops_dir.mkdir(parents=True)
    cid = "aaaaaaaa-7777-4777-8777-777777777777"
    tier_path = ops_dir / "tier_outcomes.jsonl"
    _write_jsonl(
        tier_path,
        [
            {
                "conversation_id": cid,
                "active_gear": "high",
                "level": "L2",
                "role": "builder",
                "outcome_verified": True,
                "pr_number": 8801,
                "candidate_sha": "sha8801",
                "merged": True,
                "reward_scalar": 1.0,
                "actual_usd": 10.0,
                "wall_seconds": 10.0,
            }
        ],
    )
    inc = ContextualThompsonBandit()
    inc.ingest_ops_dir(ops_dir)

    # Append rollback correction ($2 / 2s) and re-ingest incrementally.
    with tier_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "conversation_id": cid,
                    "active_gear": "high",
                    "level": "L2",
                    "role": "builder",
                    "outcome_verified": True,
                    "pr_number": 8801,
                    "candidate_sha": "sha8801",
                    "merged": True,
                    "rolled_back": True,
                    "reward_scalar": 0.0,
                    "actual_usd": 2.0,
                    "wall_seconds": 2.0,
                }
            )
            + "\n"
        )
    inc.ingest_ops_dir(ops_dir)
    fresh = ContextualThompsonBandit.from_ops_dir(ops_dir)

    inc_post = inc.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    fresh_post = fresh.select(
        level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
    ).gear_posteriors["high"]
    assert inc_post["observations"] == 1
    assert inc_post["alpha"] == fresh_post["alpha"]
    assert inc_post["beta"] == fresh_post["beta"]
    assert inc_post["mean_cost_usd"] == pytest.approx(2.0)
    assert inc_post["mean_latency_s"] == pytest.approx(2.0)
    assert inc_post == fresh_post

    # Also verify specialization + role_outcomes + routing_ledger apply latest-per-conv correction.
    for subdir, filename, rows in (
        (
            "ops_role",
            "role_outcomes.jsonl",
            [
                {
                    "conversation_id": "c-role",
                    "gear": "high",
                    "level": "L2",
                    "role": "builder",
                    "outcome_verified": True,
                    "pr_number": 8802,
                    "verified_pass": True,
                    "cost_usd": 10.0,
                    "wall_seconds": 10.0,
                },
                {
                    "conversation_id": "c-role",
                    "gear": "high",
                    "level": "L2",
                    "role": "builder",
                    "outcome_verified": True,
                    "pr_number": 8802,
                    "rolled_back": True,
                    "verified_pass": False,
                    "cost_usd": 2.0,
                    "wall_seconds": 2.0,
                },
            ],
        ),
        (
            "ops_routing",
            "routing_ledger.jsonl",
            [
                {
                    "schema": "routing_outcome_v1",
                    "conversation_id": "c-rt",
                    "gear": "high",
                    "level": "L2",
                    "role": "builder",
                    "outcome_verified": True,
                    "pr_number": 8803,
                    "passed": True,
                    "actual_usd": 10.0,
                    "latency_s": 10.0,
                },
                {
                    "schema": "routing_outcome_v1",
                    "conversation_id": "c-rt",
                    "gear": "high",
                    "level": "L2",
                    "role": "builder",
                    "outcome_verified": True,
                    "pr_number": 8803,
                    "rolled_back": True,
                    "passed": False,
                    "actual_usd": 2.0,
                    "latency_s": 2.0,
                },
            ],
        ),
    ):
        d = tmp_path / subdir
        _write_jsonl(d / filename, rows)
        b = ContextualThompsonBandit.from_ops_dir(d)
        assert b._total_observations == 1
        p = b.select(
            level="L2", role="builder", complexity_bucket="high", repo_stack="unknown", seed=1
        ).gear_posteriors["high"]
        assert p["alpha"] == b.prior_alpha
        assert p["beta"] == b.prior_beta + 1.0
        assert p["mean_cost_usd"] == pytest.approx(2.0)

    # Verify _record_role_outcome_event supersedes prior attempt for same conversation_id.
    spec_ops = tmp_path / "ops_spec"
    spec_ops.mkdir(parents=True)
    assert routing_telemetry_cell._record_role_outcome_event(
        ops_dir=spec_ops,
        conversation_id="c-spec-1",
        role_id="builder",
        task_family="general",
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        outcome_verified=True,
    )
    assert routing_telemetry_cell._record_role_outcome_event(
        ops_dir=spec_ops,
        conversation_id="c-spec-1",
        role_id="builder",
        task_family="general",
        verified_pass=False,
        first_pass_merge=False,
        ci_passed=False,
        outcome_verified=True,
    )
    from fractalpus.specialization.store import SpecializationStore

    store = SpecializationStore(spec_ops / "specialization", resolve_worktree=False, auto_evolve=False)
    cards = store.load_scorecards()
    card = cards[("builder", "", "general")]
    assert card.n_attempts == 1
    assert card.n_verified == 0


@pytest.mark.parametrize("field", ["outcome_evidence", "verified_outcome"])
@pytest.mark.parametrize("child", [{"pr_number": 1}, {"candidate_sha": "other"}, {"commit_sha": "other"}])
def test_nested_evidence_cannot_inherit_across_artifacts(field: str, child: dict[str, Any]) -> None:
    parent = {"pr_number": 2, "candidate_sha": "head"}
    ev = bus_retire._extract_verified_outcome_evidence({}, {**parent, field: {**child, "merged": True}}, False)
    assert (ev["pr_number"], ev["candidate_sha"]) == (2, "head")
    assert ev["outcome_verified"] is False
    assert ev["reward_scalar"] == 0.0
    valid = bus_retire._extract_verified_outcome_evidence({}, {**parent, field: {"merged": True}}, False)
    assert valid["reward_scalar"] == 1.0


def _done_packet(tmp_path: Path) -> dict[str, Any]:
    deliverable = tmp_path / "deliverable.md"
    deliverable.write_text("Verified output", encoding="utf-8")
    return {
        "conversation_id": "conv", "slot": "lane", "status": "done",
        "deliverable_path": str(deliverable), "completed_utc": "2026-01-01T00:00:00Z",
        "pr_number": 1, "merged": True,
    }


@pytest.mark.parametrize("invalid", [
    {}, {"slot": None}, {"slot": "wrong"}, {"status": "bogus"}, {"completed_utc": "invalid"},
    {"conversation_id": "stale"}, {"deliverable_path": ""}, {"activated_live": 1},
])
def test_only_canonical_done_packet_can_earn_reward(tmp_path: Path, invalid: dict[str, Any]) -> None:
    packet = {**_done_packet(tmp_path), **invalid}
    if packet["slot"] is None:
        del packet["slot"]
    path = _write_json(tmp_path / "DONE.json", packet)
    ev = bus_retire._extract_verified_outcome_evidence(
        {}, {"done_sentinel": str(path)}, False, conversation_id="conv", slot="lane"
    )
    assert ev["outcome_verified"] is (not invalid)
    assert ev["reward_scalar"] == (0.0 if invalid else 1.0)


@pytest.mark.parametrize("inaccessible", ["DONE.json", "deliverable.md"])
def test_sentinel_stat_failure_does_not_interrupt_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inaccessible: str,
) -> None:
    done = _write_json(tmp_path / "DONE.json", _done_packet(tmp_path))
    original = Path.is_file

    def denied(path: Path) -> bool:
        if path == tmp_path / inaccessible:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(Path, "is_file", denied)
    ev = bus_retire._extract_verified_outcome_evidence(
        {}, {"done_sentinel": done}, False, conversation_id="conv", slot="lane"
    )
    assert ev["outcome_verified"] is False
    assert ev["reward_scalar"] == 0.0


@pytest.mark.parametrize("artifact", [{"pr_number": 1}, {"candidate_sha": "head"}])
def test_engineering_rollback_is_sufficient_without_repeating_merge(artifact: dict[str, Any]) -> None:
    ev = bus_retire._extract_verified_outcome_evidence(
        {}, {**artifact, "outcome_verified": True, "rolled_back": True}, False
    )
    assert ev["outcome_verified"] and ev["rolled_back"] and not ev["retirement_only"]
    assert ev["reward_scalar"] == 0.0
    assert not bus_retire._extract_verified_outcome_evidence({}, artifact, True)["outcome_verified"]
    assert not bus_retire._extract_verified_outcome_evidence({}, {"rolled_back": True}, False)["outcome_verified"]


def _verified_win() -> dict[str, Any]:
    return {
        "conversation_id": "corrected", "outcome_verified": True, "pr_number": 1,
        "gear": "high", "level": "L2", "role": "builder", "verified_pass": True,
        "merged": True, "passed": True, "schema": "routing_outcome_v1",
    }


@pytest.mark.parametrize("ledger", ["routing_ledger.jsonl", "role_outcomes.jsonl", "specialization/role_outcomes.jsonl"])
def test_tier_retraction_blocks_lower_priority_resurrection(tmp_path: Path, ledger: str) -> None:
    win = _verified_win()
    _write_jsonl(tmp_path / ledger, [win])
    incremental = ContextualThompsonBandit.from_ops_dir(tmp_path)
    assert incremental._total_observations == 1
    rollback = {**win, "gear": "unknown", "rolled_back": True}
    _write_jsonl(tmp_path / "tier_outcomes.jsonl", [rollback])
    incremental.ingest_ops_dir(tmp_path)
    for bandit in (incremental, ContextualThompsonBandit.from_ops_dir(tmp_path)):
        bandit.ingest_ops_dir(tmp_path)
        assert bandit._total_observations == 0
        assert bandit.routing_ledger_samples == 0
        assert bandit._ingested_conv_source["corrected"] == "tier_outcomes"


def test_equal_tier_observation_promotes_source_before_routing_rollback(tmp_path: Path) -> None:
    win = _verified_win()
    routing = _write_jsonl(tmp_path / "routing_ledger.jsonl", [win])
    incremental = ContextualThompsonBandit.from_ops_dir(tmp_path)
    assert incremental.routing_ledger_samples == 1
    _write_jsonl(tmp_path / "tier_outcomes.jsonl", [win])
    _write_jsonl(routing, [win, {**win, "rolled_back": True, "passed": False}])
    incremental.ingest_ops_dir(tmp_path)
    fresh = ContextualThompsonBandit.from_ops_dir(tmp_path)
    assert incremental._posteriors == fresh._posteriors
    assert incremental.routing_ledger_samples == fresh.routing_ledger_samples == 0
    assert incremental._ingested_conv_obs["corrected"].pass_at_1 is True


@pytest.mark.parametrize("retain_previous_gear", [False, True])
def test_unknown_gear_rollback_persists_replayed_state(tmp_path: Path, retain_previous_gear: bool) -> None:
    win = _verified_win()
    path = _write_jsonl(tmp_path / "tier_outcomes.jsonl", [win])
    state = tmp_path / "routing" / "thompson_state.json"

    def persist(gear: str) -> dict[str, Any]:
        bus_retire._update_thompson_bandit_on_retire(
            target_ops=tmp_path, repo_root=tmp_path, shift_records=[{**win, "active_gear": gear}]
        )
        return json.loads(state.read_text(encoding="utf-8"))

    before = persist("high")
    assert before["observation_count"] == 1
    rollback = {**win, "gear": "unknown", "rolled_back": True}
    _write_jsonl(path, [win, rollback] if retain_previous_gear else [rollback])
    after = persist("unknown")
    assert after["observation_count"] == int(retain_previous_gear)
    assert before["posteriors"] != after["posteriors"]
    fresh = ContextualThompsonBandit.from_ops_dir(tmp_path)
    assert after["posteriors"] == {
        key.as_str(): {gear: post.to_dict() for gear, post in bucket.items()}
        for key, bucket in fresh._posteriors.items()
    }


def _record_role(ops: Path, cid: str, family: str = "w1", passed: bool = True) -> bool:
    return routing_telemetry_cell._record_role_outcome_event(
        ops_dir=ops, conversation_id=cid, role_id="builder", task_family=family,
        outcome_verified=True, pr_number=1, verified_pass=passed, active_gear="high",
    )


def test_role_correction_excludes_concurrent_append_until_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fractalpus import storage_io

    assert _record_role(tmp_path, "corrected")
    path = tmp_path / "specialization" / "role_outcomes.jsonl"
    other = {**_read_jsonl(path)[0], "conversation_id": "unrelated", "event_id": "unrelated"}
    blocked = Event()
    original_read = Path.read_bytes

    def append() -> None:
        try:
            storage_io.locked_append_jsonl(path, other, timeout_s=0)
        except TimeoutError:
            blocked.set()
            storage_io.locked_append_jsonl(path, other)

    with ThreadPoolExecutor(max_workers=1) as pool:
        def read_during_append(target: Path) -> bytes:
            data = original_read(target)
            if target == path:
                pool.submit(append)
                assert blocked.wait(timeout=5)
            return data

        monkeypatch.setattr(Path, "read_bytes", read_during_append)
        assert _record_role(tmp_path, "corrected", passed=False)

    rows = _read_jsonl(path)
    assert [(r["conversation_id"], r["verified_pass"]) for r in rows] == [
        ("corrected", False), ("unrelated", True)
    ]


@pytest.mark.parametrize("failed_write", ["role_outcomes.jsonl", "role_scorecards.jsonl"])
def test_failed_role_replacement_keeps_original_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_write: str,
) -> None:
    from fractalpus import storage_io

    assert _record_role(tmp_path, "original")
    spec = tmp_path / "specialization"
    snapshots = {path: path.read_bytes() for path in spec.glob("role_*.jsonl")}
    write = storage_io.atomic_write_text

    def fail(path: Path, text: str, encoding: str = "utf-8") -> None:
        if path.name == failed_write:
            raise OSError("simulated write failure")
        write(path, text, encoding)

    monkeypatch.setattr(storage_io, "atomic_write_text", fail)
    assert not _record_role(tmp_path, "original", "w2", False)
    assert len(snapshots) == 2
    for path, original in snapshots.items():
        assert path.read_bytes() == original


def test_role_correction_recomputes_and_prunes_old_keys(tmp_path: Path) -> None:
    from fractalpus.specialization.store import SpecializationStore

    store = SpecializationStore(tmp_path / "specialization", resolve_worktree=False, auto_evolve=False)
    assert _record_role(tmp_path, "move")
    assert _record_role(tmp_path, "stay")
    assert _record_role(tmp_path, "move", "w2", False)
    cards = store.load_scorecards()
    old = cards["builder", "", "w1"]
    new = cards["builder", "", "w2"]
    assert (old.n_attempts, old.n_verified) == (1, 1)
    assert (new.n_attempts, new.n_verified) == (1, 0)
    assert _record_role(tmp_path, "stay", "w2")
    cards = store.load_scorecards()
    assert set(cards) == {("builder", "", "w2")}
    remaining = cards["builder", "", "w2"]
    assert (remaining.n_attempts, remaining.n_verified) == (2, 1)


def test_role_event_round_trips_verified_binding_without_tier_ledger(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cid = "aaaaaaaa-4444-4444-8444-444444444444"
    evidence = {
        "outcome_verified": True, "pr_number": 1, "candidate_sha": "head",
        "wave_id": "w2", "verifier_verdict": "FAIL", "rolled_back": True, "active_gear": "high",
    }
    result = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path, ops_dir=ops, retired_cids=[cid], context=evidence,
    )
    assert result["role_outcomes_emitted"] == 1
    rows = _read_jsonl(ops / "specialization" / "role_outcomes.jsonl")
    assert len(rows) == 1
    assert evidence.items() <= rows[0].items()
    role_only = tmp_path / "role-only"
    _write_jsonl(role_only / "specialization" / "role_outcomes.jsonl", rows)
    replay = ContextualThompsonBandit.from_ops_dir(role_only)
    assert replay.quarantined_unverified_rows == 0
    assert replay._total_observations == 1
    assert replay._ingested_conv_obs[cid].pass_at_1 is False


@pytest.mark.parametrize("organ", ["invention_synthesizer", "cognitive_profiler"])
def test_formula_milliseconds_never_become_measured_savings(tmp_path: Path, organ: str) -> None:
    from fractalpus.effective_work import observed_savings
    from fractalpus.octopus_brain.ledger import emit_organ_event

    event = emit_organ_event(
        tmp_path, capability_id=organ, state="effective", ms_saved=456.0, wave_id="w1",
    )
    assert "saved_ms" not in event["detail"]
    assert observed_savings(event) == {}
    assert not has_observed_benefit(event)
    # Existing ledgers may already contain the old copy of a formula estimate.
    event["detail"]["saved_ms"] = 456.0
    assert observed_savings(event) == {}
    event["detail"]["measured_benefit"] = {"saved_ms": 12.0}
    assert observed_savings(event) == {"saved_ms": 12.0}
    for flag in ("estimated", "projected", "is_projected"):
        assert observed_savings({**event, flag: True}) == {}
        assert observed_savings({"measured_benefit": {flag: True, "saved_ms": 12.0}}) == {}


@pytest.mark.parametrize("key", ["wave", "wave_id"])
def test_brain_and_reflex_use_only_active_mission_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str,
) -> None:
    from fractalpus.octopus_brain.ledger import _resolve_active_wave_id
    from fractalpus.octopus_reflexes.fast_reflex import _resolve_wave_id

    monkeypatch.delenv("FRACTALPUS_WAVE_ID", raising=False)
    path = tmp_path / ".ops" / "MISSION.json"
    mission = {"status": "active", "wave_id": "old", "active_wave": {key: "current"}}
    _write_json(path, mission)
    assert _resolve_active_wave_id(tmp_path) == _resolve_wave_id(tmp_path) == "current"
    for change in ({"status": "inactive"}, {"superseded_by": "new"}):
        _write_json(path, {**mission, **change})
        assert _resolve_active_wave_id(tmp_path) == ""
        assert _resolve_wave_id(tmp_path) not in ("current", "old")


def test_launch_preflight_preserves_reported_mitigations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.architect import ast_conflict_cones

    lanes = [{"slot": role, "owned_globs": [f"{role}.py"]} for role in ("builder", "skeptic")]
    report = {"safe_for_parallel_dispatch": False, "direct_glob_overlaps": ["shared.py"]}
    monkeypatch.setattr(ast_conflict_cones, "analyze_conflict_cones", lambda *a, **kw: report)
    mitigations = {
        "lanes_reordered": 2, "lanes_shattered": 1,
        "collisions_mitigated": 4, "dispatch_blocked": True,
    }
    risk_only = bus_launch._run_preflight_architect_cones(tmp_path, lanes)
    assert risk_only and not any(risk_only.get(key) for key in mitigations)
    report.update(mitigations)
    result = bus_launch._run_preflight_architect_cones(tmp_path, lanes)
    assert result and mitigations.items() <= result.items()


def test_role_override_never_inherits_previous_lane_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_awakening_a1_dispatch_spine import _make_fake_org_bus_for_launch

    model = "gemini-helium-high"
    stub = _make_fake_org_bus_for_launch(captured_prompts=[], allowed_model=model)
    stub.route_model_for_role = role_routing_cell.route_model_for_role
    stub.get_last_dispatch_policy = role_routing_cell.get_last_dispatch_policy
    stub.select_transmission_gear_and_model = lambda **kw: {
        "selected_model": model, "gear": "high", "context_key": "l2|builder|low|python",
    }
    stub.validate_child_model = lambda *a, **kw: None
    stub._emit_launch_routing_receipt = routing_telemetry_cell._emit_launch_routing_receipt
    patches: list[dict[str, Any]] = []
    stub._patch_written_shift_cards = lambda written, extra: patches.append(extra)
    monkeypatch.setattr(role_routing_cell, "get_org_bus", lambda: stub)
    role_routing_cell.reset_dispatch_policy_state()
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda *a, **kw: {
        "models": {"role_overrides": {"skeptic": model}},
    })
    (tmp_path / ".ops").mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("Review dispatch attribution", encoding="utf-8")
    lanes = [
        {
            "slot": role, "role": role, "title": role, "brief_file": str(brief),
            "output_dir": str(tmp_path / role), "owned_globs": [f"{role}.py"],
            "dispatch_policy": {"thompson_bandit": {"selected_gear": "overdrive"}},
        }
        for role in ("builder", "skeptic")
    ]
    manifest = _write_json(tmp_path / "manifest.json", {
        "parent_conversation_id": "0e76a2b6-6f27-4df9-a7d3-54aeae7bb1f8", "conversations": lanes,
    })
    args = argparse.Namespace(
        manifest=str(manifest), registry_out="", slot="", project_id="test", repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"), no_central_index=True, parent_cid="", allow_unverified_parent=True,
        force_relaunch=True, no_gh_issue=True, allow_peer_takeover=False, allow_glob_overlap=False,
        strict_topology=False, no_jev=True, no_auto_overlay=True, disk_warn_gb=None, disk_block_gb=None,
        ignore_disk_guard=True, no_worktree_pool=True,
    )
    from datetime import datetime, timedelta, timezone
    from fractalpus.planner_council.contract import default_contract_path, seal_plan_contract

    _contract = seal_plan_contract(
        work_id="manifest",
        repo="josh-p-dev/Fractalpus",
        base_sha="e5814998",
        owned_globs=["builder.py", "skeptic.py"],
        intent="test role override policy isolation",
        alternatives_rejected=["skip"],
        invariants=["no stale policy"],
        verification=["pytest"],
        consumer_wiring_proof={"producer_paths": ["builder.py"], "runtime_callers": ["cmd_launch"], "autonomic_trigger": "bus launch"},
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    _cpath = default_contract_path(tmp_path, "manifest")
    _cpath.parent.mkdir(parents=True, exist_ok=True)
    _cpath.write_text(json.dumps(_contract.to_dict()), encoding="utf-8")
    assert bus_launch.cmd_launch(args, org_bus_mod=stub) == 0
    builder, skeptic = _read_jsonl(tmp_path / ".ops" / "routing_ledger.jsonl")
    assert builder["active_gear"] == "high" and patches[0]["repo_stack"] == "python"
    assert skeptic["active_gear"] == "unknown"
    assert "thompson_bandit" not in skeptic["jev_signals"]
    assert not {"active_gear", "complexity_bucket", "repo_stack"}.intersection(patches[1])


def test_pinned_manifest_relaunch_clears_stale_policy(tmp_path: Path) -> None:
    from test_awakening_a1_dispatch_spine import _make_fake_org_bus_for_launch

    model = "gemini-helium-high"
    stub = _make_fake_org_bus_for_launch(captured_prompts=[], allowed_model=model)
    policies: list[Any] = []
    patches: list[dict[str, Any]] = []
    stub._emit_launch_routing_receipt = lambda **kw: policies.append(kw["dispatch_policy"])
    stub._patch_written_shift_cards = lambda written, extra: patches.append(extra)
    brief = tmp_path / "brief.md"
    brief.write_text("Relaunch pinned model", encoding="utf-8")
    lane = {
        "slot": "pinned", "title": "Pinned relaunch", "model": model, "brief_file": str(brief),
        "output_dir": str(tmp_path / "out"), "owned_globs": ["fractalpus/bus/launch.py"],
        "dispatch_policy": {"thompson_bandit": {"selected_gear": "high", "context_key": "l2|builder|low|python"}},
    }
    manifest = _write_json(tmp_path / "manifest.json", {
        "parent_conversation_id": "0e76a2b6-6f27-4df9-a7d3-54aeae7bb1f8", "conversations": [lane],
    })
    args = argparse.Namespace(
        manifest=str(manifest), registry_out="", slot="", project_id="test", repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"), no_central_index=True, parent_cid="", allow_unverified_parent=True,
        force_relaunch=True, no_gh_issue=True, allow_peer_takeover=False, allow_glob_overlap=False,
        strict_topology=False, no_jev=True, no_auto_overlay=True, disk_warn_gb=None, disk_block_gb=None,
        ignore_disk_guard=True, no_worktree_pool=True,
    )
    assert bus_launch.cmd_launch(args, org_bus_mod=stub) == 0
    assert policies == [None]
    assert patches and not {"active_gear", "complexity_bucket", "repo_stack"}.intersection(patches[-1])


def test_default_evolution_id_matches_persisted_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.effective_work import observed_savings
    from fractalpus.evolution import evolve_repo_strategies

    monkeypatch.setenv("FRACTALPUS_WAVE_ID", "wave-evolution")
    result = evolve_repo_strategies(
        tmp_path, outcomes=[{"candidate_id": "winner", "fitness": 0.95, "e_value": 1000, "ok": True}],
    )
    assert result["promoted_strategies"]
    invoked, effective = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    assert invoked["execution_id"] == effective["execution_id"] != ""
    assert effective["parent_event_id"] == invoked["event_id"]
    assert effective["detail"]["strategy_updates"] == 1
    assert observed_savings(effective) == {}
    roi = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    assert roi["organ_scores"]["evolution"]["status"] == "keep"


def test_legacy_estimates_never_create_live_observations(tmp_path: Path) -> None:
    _write_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl", [
        {"capability_id": "library_compressor", "execution_id": "once", "state": state,
         "detail": {"tokens_saved_est": 19, "ms_saved": 6.5}}
        for state in ("invoked", "effective")
    ])
    roi = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    assert (roi["tokens_saved_est"], roi["ms_saved"]) == (19, 6.5)
    assert roi["observation_waves_seen"] == 0
    assert roi["organ_scores"] == {}
    assert not roi["effective"] and not roi["eligible_for_pruning"]


def test_organ_updates_need_persisted_results_and_never_credit_raw_time(tmp_path: Path) -> None:
    from fractalpus.effective_work import observed_savings
    from fractalpus.octopus_brain.ledger import record_organ_result

    ops = tmp_path / ".ops"
    _write_json(ops / "map_elites_archive.json", {"cells": {}})
    receipt = {
        "execution_id": "previous", "effective": True,
        "promoted_strategies": [{"candidate_id": "one"}],
    }
    _write_json(ops / "evolution_strategies.json", receipt)
    for organ in ("map_elites", "evolution"):
        record_organ_result(tmp_path, capability_id=organ, execution_id="current", effective=True, ms_saved=456)
        event = _read_jsonl(ops / "capability_ledger.jsonl")[-1]
        assert not has_observed_benefit(event)
    _write_json(ops / "evolution_strategies.json", {**receipt, "execution_id": "current"})
    record_organ_result(tmp_path, capability_id="evolution", execution_id="current", effective=True, ms_saved=456)
    event = _read_jsonl(ops / "capability_ledger.jsonl")[-1]
    assert has_observed_benefit(event)
    assert observed_savings(event) == {}


def test_pareto_rebuild_preserves_state_on_oserror_and_quarantines_overflow_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P2 #8: OSError reading tier_outcomes.jsonl preserves existing pareto_bandit_state.json;
    # 501-digit reward_scalar is quarantined individually without aborting rebuild.
    ops_dir = tmp_path / ".ops"
    (ops_dir / "routing").mkdir(parents=True)
    tier_path = ops_dir / "tier_outcomes.jsonl"
    _write_jsonl(
        tier_path,
        [
            {
                "conversation_id": "conv-hist-ok",
                "model": "gemini-helium-high",
                "outcome_verified": True,
                "reward_scalar": 1.0,
                "actual_usd": 1.50,
            },
            {
                "conversation_id": "conv-hist-overflow",
                "model": "gemini-helium-high",
                "outcome_verified": True,
                "reward_scalar": int("9" * 501),
                "actual_usd": 0.10,
            },
        ],
    )
    # Normal rebuild quarantines the 501-digit row and succeeds with $1.50 + $0.25 = $1.75.
    updates = bus_retire._update_pareto_bandit_on_retire(
        target_ops=ops_dir,
        shift_records=[
            {
                "conversation_id": "conv-new",
                "model": "gemini-helium-high",
                "outcome_verified": True,
                "reward_scalar": 1.0,
                "actual_usd": 0.25,
            }
        ],
    )
    assert updates == 1
    pb_path = ops_dir / "routing" / "pareto_bandit_state.json"
    state_ok = json.loads(pb_path.read_text(encoding="utf-8"))
    assert state_ok["total_spend_usd"] == pytest.approx(1.75)

    # Simulate OSError reading tier_outcomes.jsonl -> existing state ($1.75) MUST be preserved!
    orig_read_text = Path.read_text

    def _boom_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "tier_outcomes.jsonl":
            raise OSError("simulated disk read failure")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _boom_read_text)
    updates_err = bus_retire._update_pareto_bandit_on_retire(
        target_ops=ops_dir,
        shift_records=[
            {
                "conversation_id": "conv-after-err",
                "model": "gemini-helium-high",
                "outcome_verified": True,
                "reward_scalar": 1.0,
                "actual_usd": 0.25,
            }
        ],
    )
    assert updates_err == 0
    monkeypatch.undo()
    state_after = json.loads(pb_path.read_text(encoding="utf-8"))
    assert state_after["total_spend_usd"] == pytest.approx(1.75)

