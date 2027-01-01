"""Real-behavior tests for DP-1 (#5631): Plan-Gate honesty and pre-boilerplate Ghost Hands precision."""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from fractalpus.bus.launch_cells import batch_reserve, gates, worktree_and_gh
from fractalpus.do_cells.ghost_hands_reflex_cell import classify_ghost_hands_intent
from scripts import org_bus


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
        "no_gh_issue": False,
        "no_worktree": True,
        "no_jev": False,
        "use_jev": False,
        "force_jev": False,
        "no_auto_overlay": True,
        "no_central_index": True,
        "ignore_disk_guard": True,
        "disk_warn_gb": None,
        "disk_block_gb": None,
        "project_id": "proj-dp1",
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


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _build_verified_preflight(
    entries: list[dict[str, Any]],
    *,
    tmp_path: pathlib.Path,
    no_gh: bool = False,
) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for entry in entries:
        slot = str(entry["slot"])
        pcp_level = str(entry.get("level") or "L3")
        pcp_role = str(entry.get("role") or "builder")
        out_dir = tmp_path / "out" / slot
        out_dir.mkdir(parents=True, exist_ok=True)
        brief_path = pathlib.Path(str(entry["brief_path"]))
        epic_val = str(entry.get("epic_issue") or entry.get("parent_issue") or "")
        ticket_val = str(entry.get("ticket_issue") or "")
        parent_issue_val = str(entry.get("parent_issue") or "")
        eff_no_gh = bool(no_gh or entry.get("no_gh_issue"))
        verified[slot] = {
            "gh_key": (pcp_level, epic_val, ticket_val, parent_issue_val, eff_no_gh, False),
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
            "parent_issue_val": parent_issue_val,
            "epic_val": epic_val,
            "ticket_val": ticket_val,
            "no_gh": eff_no_gh,
            "resolved_model": "test-worker-model",
        }
    return verified


def _make_lane(
    tmp_path: pathlib.Path,
    *,
    slot: str,
    role: str = "researcher",
    level: str = "L3",
    owned_globs: list[str] | None = None,
    no_gh_issue: bool = False,
) -> dict[str, Any]:
    brief_path = tmp_path / "briefs" / f"{slot}.md"
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    brief_path.write_text(f"Execute task for {slot}.\n", encoding="utf-8")
    lane: dict[str, Any] = {
        "slot": slot,
        "title": f"{role} lane {slot}",
        "level": level,
        "role": role,
        "brief_path": str(brief_path),
        "owned_globs": owned_globs if owned_globs is not None else [],
    }
    if no_gh_issue:
        lane["no_gh_issue"] = True
    return lane


# ---------------------------------------------------------------------------
# 1. Plan-Gate Honesty (gates.py + batch_reserve.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config_rel",
    [".ops/fractalpus.json", "fractalpus.config.json"],
)
@pytest.mark.parametrize("lane_count", [1, 2])
def test_plan_gate_disabled_in_config_skips_researcher_gate(
    tmp_path: pathlib.Path,
    config_rel: str,
    lane_count: int,
) -> None:
    _write_json(
        tmp_path / config_rel,
        {"planning": {"enforce_plan_contract_gate": False}},
    )
    res = gates._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        work_id="dp1-disabled",
        target_paths=["src/a.py", "src/b.py"] if lane_count > 1 else ["src/a.py"],
        planned_globs=["src/**"],
        lane_count=lane_count,
        role="researcher",
        no_gh_issue=False,
        all_scout_roles=True,
    )
    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["reason"] == "plan_contract_gate_disabled"


@pytest.mark.parametrize(
    "config_rel",
    [".ops/fractalpus.json", "fractalpus.config.json"],
)
@pytest.mark.parametrize("lane_count", [1, 2])
def test_batch_reserve_allows_researcher_manifest_when_gate_disabled(
    tmp_path: pathlib.Path,
    config_rel: str,
    lane_count: int,
) -> None:
    _write_json(
        tmp_path / config_rel,
        {"planning": {"enforce_plan_contract_gate": False}},
    )
    entries = [
        _make_lane(tmp_path, slot=f"res-{i}", role="researcher", level="L3", no_gh_issue=False)
        for i in range(lane_count)
    ]
    spec_path = tmp_path / "manifest.json"
    _write_json(spec_path, {"project_id": "proj-dp1", "conversations": entries})

    verified = _build_verified_preflight(entries, tmp_path=tmp_path, no_gh=False)
    reserved = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(repo_root=str(tmp_path), no_gh_issue=False),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-dp1",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    assert reserved["status"] == "reserved"
    assert len(reserved["prepared_lanes"]) == lane_count


def test_plan_gate_config_precedence_ops_overrides_root_config(tmp_path: pathlib.Path) -> None:
    # .ops/fractalpus.json=false overrides fractalpus.config.json=true
    _write_json(
        tmp_path / "fractalpus.config.json",
        {"planning": {"enforce_plan_contract_gate": True}},
    )
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"planning": {"enforce_plan_contract_gate": False}},
    )
    assert gates._is_plan_contract_gate_enabled(tmp_path, tmp_path / ".ops") is False
    res_false = gates._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        work_id="dp1-prec-false",
        target_paths=["src/a.py", "lib/b.py"],
        planned_globs=["src/**", "lib/**"],
        lane_count=2,
        role="builder",
    )
    assert res_false == {"ok": True, "skipped": True, "reason": "plan_contract_gate_disabled"}

    # Flip: .ops/fractalpus.json=true overrides fractalpus.config.json=false
    _write_json(
        tmp_path / "fractalpus.config.json",
        {"planning": {"enforce_plan_contract_gate": False}},
    )
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"planning": {"enforce_plan_contract_gate": True}},
    )
    assert gates._is_plan_contract_gate_enabled(tmp_path, tmp_path / ".ops") is True
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        gates._enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            work_id="dp1-prec-true",
            target_paths=["src/a.py", "lib/b.py"],
            planned_globs=["src/**", "lib/**"],
            lane_count=2,
            role="builder",
        )

    # Explicit override kwarg beats both config files
    assert (
        gates._is_plan_contract_gate_enabled(
            tmp_path, tmp_path / ".ops", explicit_override=False
        )
        is False
    )

    # Custom ops_dir/fractalpus.json overrides <repo_root>/.ops/fractalpus.json
    custom_ops = tmp_path / "custom_ops"
    _write_json(
        custom_ops / "fractalpus.json",
        {"planning": {"enforce_plan_contract_gate": False}},
    )
    assert gates._is_plan_contract_gate_enabled(tmp_path, custom_ops) is False


@pytest.mark.parametrize("lane_count", [1, 2])
def test_researcher_manifest_with_no_gh_issue_passes_even_when_gate_enabled(
    tmp_path: pathlib.Path,
    lane_count: int,
) -> None:
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"planning": {"enforce_plan_contract_gate": True}},
    )
    # Direct gate check
    gate_res = gates._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        work_id=f"dp1-res-nogh-{lane_count}",
        target_paths=[],
        planned_globs=[],
        lane_count=lane_count,
        role="researcher",
        no_gh_issue=True,
        all_scout_roles=True,
    )
    assert gate_res["ok"] is True
    assert gate_res["skipped"] is True
    assert gate_res["reason"] == "read_only_scout"

    # End-to-end batch_reserve check (with per-lane no_gh_issue=True)
    entries = [
        _make_lane(tmp_path, slot=f"scout-{i}", role="researcher", level="L3", no_gh_issue=True)
        for i in range(lane_count)
    ]
    spec_path = tmp_path / "manifest.json"
    _write_json(spec_path, {"project_id": "proj-dp1", "conversations": entries})

    verified = _build_verified_preflight(entries, tmp_path=tmp_path, no_gh=True)
    reserved = batch_reserve.reserve_manifest_lanes_locked(
        _make_launch_args(repo_root=str(tmp_path), no_gh_issue=True),
        ob=org_bus,
        spec_path=spec_path,
        resolved_cwd=tmp_path,
        snap_proj_id="proj-dp1",
        cli_parent_cid="",
        allow_overlap=False,
        force_relaunch=False,
        strict_topology=False,
        verified_preflight=verified,
    )
    assert reserved["status"] == "reserved"
    assert len(reserved["prepared_lanes"]) == lane_count


@pytest.mark.parametrize("write_enabled_config", [True, False])
def test_mutating_multi_lane_builder_without_contract_still_fails_closed(
    tmp_path: pathlib.Path,
    write_enabled_config: bool,
) -> None:
    if write_enabled_config:
        _write_json(
            tmp_path / ".ops" / "fractalpus.json",
            {"planning": {"enforce_plan_contract_gate": True}},
        )

    entries = [
        _make_lane(
            tmp_path,
            slot="bld-a",
            role="builder",
            level="L3",
            owned_globs=["src/alpha.py"],
            no_gh_issue=True,
        ),
        _make_lane(
            tmp_path,
            slot="bld-b",
            role="builder",
            level="L3",
            owned_globs=["src/beta.py"],
            no_gh_issue=True,
        ),
    ]
    spec_path = tmp_path / "manifest.json"
    _write_json(spec_path, {"project_id": "proj-dp1", "conversations": entries})

    verified = _build_verified_preflight(entries, tmp_path=tmp_path, no_gh=True)
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        batch_reserve.reserve_manifest_lanes_locked(
            _make_launch_args(repo_root=str(tmp_path), no_gh_issue=True),
            ob=org_bus,
            spec_path=spec_path,
            resolved_cwd=tmp_path,
            snap_proj_id="proj-dp1",
            cli_parent_cid="",
            allow_overlap=False,
            force_relaunch=False,
            strict_topology=False,
            verified_preflight=verified,
        )


# ---------------------------------------------------------------------------
# 2. Pre-Boilerplate Ghost Hands Intent Precision
# ---------------------------------------------------------------------------

_INJECTED_BOILERPLATE = (
    "<!-- FRACTALPUS:MANAGED:START -->\n"
    "Organs by Reflex: use Ghost Hands for real desktop apps and browser research.\n"
    "3-Gear SmartScripts: real-computer-parallel-browser-research\n"
    "<!-- FRACTALPUS:MANAGED:END -->\n\n"
    "## Pre-Dispatch Binding\n"
    "Injected binding metadata referencing browser automation, visual QA, and desktop apps.\n"
    "3-Gear SmartScripts: real-computer-parallel-browser-research\n"
    "Ensure you inspect the browser research card and open the tab group if applicable.\n\n"
    "## Situational Capability Hints\n"
    "If you need to browse live documentation, open browser tabs or click checkout flows.\n"
    "Cheat card: real-computer-parallel-browser-research — parallel browser research lane.\n"
    "Extra padding to push real user prompt well past 800 characters: "
    + ("context-pad " * 35)
    + "\n\n"
    "## Level Contract\n"
    "Maintain strict disjoint ownership across all lanes. Never bypass plan gates.\n"
    "Reference: Ghost Hands supports browser and desktop app automation.\n\n"
    "## Role Lens\n"
    "Operate with honesty ladder receipts and cite real command output.\n"
)


@pytest.mark.parametrize(
    ("role", "slot", "title", "user_task"),
    [
        (
            "chief_of_staff",
            "cos-main",
            "Chief of Staff wave orchestration",
            "Summarize wave status across open PRs and dispatch follow-up CLI lanes.",
        ),
        (
            "researcher",
            "res-arch",
            "Researcher architecture audit",
            "Read gates.py and batch_reserve.py to explain how config precedence works.",
        ),
        (
            "builder",
            "cli-backend",
            "CLI backend parser refactor",
            "Refactor CLI argument parsing in fractalpus/cli.py and run pytest.",
        ),
    ],
)
def test_injected_boilerplate_above_800_chars_does_not_auto_route_ghost_hands(
    role: str,
    slot: str,
    title: str,
    user_task: str,
) -> None:
    assert len(_INJECTED_BOILERPLATE) > 800
    prompt_text = f"{_INJECTED_BOILERPLATE}\n\n## Task\n{user_task}\n"
    section, meta = worktree_and_gh.enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title=title,
        tags=[role, "dp1"],
        slot=slot,
        lane_id="lane-bp-1",
        role=role,
    )
    assert section == ""
    assert meta == {}
    assert meta.get("ghost_hands_auto_routed", False) is False


@pytest.mark.parametrize(
    "prompt",
    [
        "verify the browser flag in the CLI parser",
        "inspect browser configuration documentation",
        "test browser environment variable handling",
        "check browser docs for timeout defaults",
    ],
)
def test_generic_verb_plus_incidental_browser_does_not_route(prompt: str) -> None:
    reflex = classify_ghost_hands_intent(prompt, use_s1=False)
    assert reflex["matched"] is False, f"Unexpected match for {prompt!r}: {reflex}"

    section, meta = worktree_and_gh.enrich_lane_with_ghost_hands_context(
        prompt_text=prompt,
        title="CLI doc check",
        tags=["cli"],
        slot="lane-incidental",
        lane_id="lane-inc-1",
        role="builder",
    )
    assert section == ""
    assert meta == {}
    assert meta.get("ghost_hands_auto_routed", False) is False


@pytest.mark.parametrize(
    "prompt",
    [
        "open the config file. The browser docs mention flags.",
        "launch the test runner; browser support is noted in README.",
        "capture the exit code from pytest.\nThe browser flag is deprecated.",
    ],
)
def test_cross_clause_separation_does_not_auto_route_ghost_hands(prompt: str) -> None:
    section, meta = worktree_and_gh.enrich_lane_with_ghost_hands_context(
        prompt_text=prompt,
        title="Backend maintenance",
        tags=["backend"],
        slot="lane-cross",
        lane_id="lane-cross-1",
        role="builder",
    )
    assert section == ""
    assert meta == {}
    assert meta.get("ghost_hands_auto_routed", False) is False


@pytest.mark.parametrize(
    ("task_text", "expected_surfaces"),
    [
        ("open browser and click checkout", {"browser", "hybrid"}),
        ("launch blender and render viewport", {"desktop", "hybrid"}),
        ("navigate to https://example.com and fill the form", {"browser", "hybrid"}),
    ],
)
def test_genuine_actuation_briefs_auto_route_with_isolated_lease_even_after_boilerplate(
    task_text: str,
    expected_surfaces: set[str],
) -> None:
    prompt_text = f"{_INJECTED_BOILERPLATE}\n\n## Task\n{task_text}\n"
    section, meta = worktree_and_gh.enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title="Interactive QA lane",
        tags=["qa"],
        slot="qa-live",
        lane_id="lane-real-1",
        role="builder",
    )
    assert meta.get("ghost_hands_auto_routed") is True, f"Expected auto-route for {task_text!r}, got {meta}"
    assert meta.get("ghost_hands_surface") in expected_surfaces
    assert str(meta.get("ghost_hands_lease_id", "")).startswith("gh-")
    assert str(meta.get("hdesk_name", "")).startswith("Fractalpus_GH_")
    assert str(meta.get("tab_group_id", "")).startswith("gh-tab-")
    assert "### Ghost Hands Auto-Route & Isolated Lane Lease" in section
    assert meta["ghost_hands_lease_id"] in section
    assert meta["hdesk_name"] in section
    assert meta["tab_group_id"] in section
