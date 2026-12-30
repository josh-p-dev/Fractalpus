"""Behavioral tests for ``fractalpus.smartscripts.cross_app_composer``."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.universal_apps import DiscoveredApp, DiscoveryReceipt
from fractalpus.smartscripts.cross_app_composer import (
    DEFAULT_S2_PLANNER_MODEL,
    TIER_B_BOUNDARY_KEYWORDS,
    CompositionReceipt,
    CrossAppSmartScriptComposer,
    ExecutionLane,
    ProofGate,
    TierBGate,
    compose_cross_app_smartscript,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagPlan,
    canonical_hash,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_BYPASS_FLAG_RE = re.compile(
    r"(bypass_captcha|solve_captcha|auto_login|bypass_mfa|skip_mfa|auto_pay|bypass_payment)",
    re.IGNORECASE,
)


def _node_by_id(plan: DagPlan) -> dict[str, Any]:
    return {node.id: node for node in plan.nodes}


def _assert_valid_sealed_dag(receipt: CompositionReceipt) -> DagPlan:
    assert isinstance(receipt, CompositionReceipt)
    assert receipt.plan.schema_version == PLAN_SCHEMA_VERSION == "smartscript.v2"
    assert isinstance(receipt.dag_sha256, str)
    assert _SHA256_HEX_RE.match(receipt.dag_sha256), receipt.dag_sha256

    roundtripped = DagPlan.from_dict(receipt.plan.to_dict())
    assert roundtripped.canonical_hash() == receipt.dag_sha256
    assert canonical_hash(receipt.plan.to_dict()) == receipt.dag_sha256
    assert len(roundtripped.topo_order) == len(roundtripped.nodes)
    return roundtripped


def _assert_disjoint_lanes(lanes: list[ExecutionLane] | tuple[ExecutionLane, ...]) -> None:
    assert len(lanes) >= 2
    desktop_names: set[str] = set()
    profile_dirs: set[str] = set()
    for lane in lanes:
        assert isinstance(lane, ExecutionLane)
        if lane.desktop_name:
            assert lane.desktop_name.startswith("Fractalpus_GH_"), lane.desktop_name
            assert lane.desktop_name not in desktop_names, f"duplicate desktop: {lane.desktop_name}"
            desktop_names.add(lane.desktop_name)
        if lane.profile_dir:
            assert lane.profile_dir not in profile_dirs, (
                f"duplicate browser profile: {lane.profile_dir}"
            )
            profile_dirs.add(lane.profile_dir)
    assert desktop_names or profile_dirs


def _assert_jev_proof_gates(plan: DagPlan, proof_gates: list[ProofGate] | tuple[ProofGate, ...]) -> None:
    nodes = _node_by_id(plan)
    act_nodes = [n for n in plan.nodes if n.kind == "ghost_hands_act"]
    jev_nodes = [n for n in plan.nodes if n.kind == "jev_s1"]
    assert act_nodes, "expected at least one ghost_hands_act node"
    assert jev_nodes, "expected at least one jev_s1 proof gate node"
    assert len(proof_gates) >= len(act_nodes)

    for gate in proof_gates:
        assert isinstance(gate, ProofGate)
        assert gate.model_slug == MODEL_SLUG_JEV_1_16_0
        assert gate.reject_bare_ok_json is True
        assert gate.node_id in nodes
        gate_node = nodes[gate.node_id]
        assert gate_node.kind == "jev_s1"
        assert gate_node.spec.get("reject_bare_ok_json") is True
        assert gate_node.spec.get("require_media_evidence") is True


def _assert_uncapped_parallel_nodes(plan: DagPlan) -> None:
    parallel_nodes = [n for n in plan.nodes if n.kind == "parallel"]
    assert parallel_nodes, "expected at least one parallel node"
    for pnode in parallel_nodes:
        assert pnode.spec.get("max_concurrency") is None


def test_creative_3d_daw_browser_workflow() -> None:
    registry = DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="blender",
                display_name="Blender",
                executable_path=r"C:\Apps\Blender\blender.exe",
                domain="3d_render",
                channels=["uia", "isolated_hdesk", "wgc_dxgi_vision", "cli_scripting", "python_api"],
            ),
            DiscoveredApp(
                app_id="reaper",
                display_name="REAPER",
                executable_path=r"C:\Apps\REAPER\reaper.exe",
                domain="daw_audio",
                channels=["uia", "isolated_hdesk", "wgc_dxgi_vision", "cli_scripting", "osc", "ipc"],
            ),
            DiscoveredApp(
                app_id="chrome",
                display_name="Google Chrome",
                executable_path=r"C:\Apps\Chrome\chrome.exe",
                domain="browser_cdp",
                channels=["cdp", "uia", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
        ],
        platform_os="windows",
    )

    goal = (
        "Render a 3D cinematic scene in Blender, compose a synchronized soundtrack in REAPER, "
        "and fetch CC0 texture assets in Chrome in parallel."
    )
    receipt = compose_cross_app_smartscript(goal, registry=registry, plan_id="creative-3d-daw-browser")
    plan = _assert_valid_sealed_dag(receipt)
    _assert_disjoint_lanes(receipt.lanes)
    _assert_jev_proof_gates(plan, receipt.proof_gates)
    _assert_uncapped_parallel_nodes(plan)


def test_engineering_ide_browser_terminal_workflow() -> None:
    registry = DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="vscode",
                display_name="Visual Studio Code",
                executable_path=r"C:\Apps\VSCode\Code.exe",
                domain="ide_code",
                channels=["uia", "isolated_hdesk", "cli_scripting", "ipc"],
            ),
            DiscoveredApp(
                app_id="chromium",
                display_name="Chromium",
                executable_path=r"C:\Apps\Chromium\chrome.exe",
                domain="browser_cdp",
                channels=["cdp", "uia", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
            DiscoveredApp(
                app_id="wt",
                display_name="Windows Terminal",
                executable_path=r"C:\Apps\WT\wt.exe",
                domain="terminal",
                channels=["cli_scripting", "uia", "isolated_hdesk"],
            ),
        ],
        platform_os="windows",
    )

    goal = (
        "Edit the API module in Visual Studio Code, verify the UI preview in Chromium, "
        "and run pytest verification in Windows Terminal."
    )
    receipt = compose_cross_app_smartscript(goal, registry=registry, plan_id="eng-ide-browser-term")
    plan = _assert_valid_sealed_dag(receipt)
    _assert_disjoint_lanes(receipt.lanes)
    _assert_jev_proof_gates(plan, receipt.proof_gates)
    _assert_uncapped_parallel_nodes(plan)


def test_synthetic_novel_apps_zero_overfitting() -> None:
    registry = DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="quasarcad_9000",
                display_name="QuasarCAD-9000",
                executable_path=r"C:\Synthetic\QuasarCAD\quasarcad.exe",
                domain="quantum_cad",
                channels=["cli_scripting", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
            DiscoveredApp(
                app_id="nebulasynth_x",
                display_name="NebulaSynth-X",
                executable_path=r"C:\Synthetic\NebulaSynth\nebulasynth.exe",
                domain="spatial_audio",
                channels=["osc", "uia", "isolated_hdesk"],
            ),
            DiscoveredApp(
                app_id="chronobrowser",
                display_name="ChronoBrowser",
                executable_path=r"C:\Synthetic\ChronoBrowser\chrono.exe",
                domain="browser_cdp",
                channels=["cdp", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
        ],
        platform_os="windows",
    )

    goal = (
        "Synthesize a lattice model in QuasarCAD-9000, render spatial stems in NebulaSynth-X, "
        "and archive the reference sheet using ChronoBrowser."
    )
    composer = CrossAppSmartScriptComposer(registry=registry)
    receipt = composer.compose(goal, plan_id="synthetic-novel-apps")
    plan = _assert_valid_sealed_dag(receipt)
    _assert_disjoint_lanes(receipt.lanes)
    _assert_jev_proof_gates(plan, receipt.proof_gates)

    selected_app_ids = {lane.app_id for lane in receipt.lanes}
    assert selected_app_ids == {"quasarcad_9000", "nebulasynth_x", "chronobrowser"}


def test_tier_b_human_safety_gates() -> None:
    assert isinstance(TIER_B_BOUNDARY_KEYWORDS, (frozenset, set, tuple))
    registry = DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="chrome",
                display_name="Google Chrome",
                executable_path=r"C:\Apps\Chrome\chrome.exe",
                domain="browser_cdp",
                channels=["cdp", "uia", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
        ],
        platform_os="windows",
    )

    goal = (
        "Open Chrome, complete login and MFA, clear the CAPTCHA check, "
        "and submit the payment checkout order."
    )
    receipt = compose_cross_app_smartscript(goal, registry=registry, plan_id="tier-b-safety-check")
    plan = _assert_valid_sealed_dag(receipt)
    assert receipt.tier_b_gates, "expected Tier-B human confirmation gates"

    nodes = _node_by_id(plan)
    topo = plan.topo_order
    topo_idx = {nid: idx for idx, nid in enumerate(topo)}

    act_nodes = [n for n in plan.nodes if n.kind == "ghost_hands_act"]
    assert act_nodes, "expected at least one ghost_hands_act node"

    for tgate in receipt.tier_b_gates:
        assert isinstance(tgate, TierBGate)
        assert tgate.gate_id in nodes
        assert tgate.requires_human_confirmation is True
        assert tgate.bypass_allowed is False
        gate_node = nodes[tgate.gate_id]
        assert gate_node.spec.get("tier_b_pause") is True
        assert gate_node.spec.get("requires_human_confirmation") is True
        assert gate_node.spec.get("bypass_allowed") is False

        for target_node in act_nodes:
            assert tgate.gate_id in target_node.depends_on
            assert topo_idx[tgate.gate_id] < topo_idx[target_node.id]

    serialized = json.dumps(plan.to_dict())
    assert not _BYPASS_FLAG_RE.search(serialized), f"unexpected bypass flag in DAG: {serialized}"


def test_custom_s2_planner_hook_and_uncapped_deepseek_v4_1() -> None:
    registry = DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="blender",
                display_name="Blender",
                executable_path=r"C:\Apps\Blender\blender.exe",
                domain="3d_render",
                channels=["uia", "isolated_hdesk", "cli_scripting"],
            ),
            DiscoveredApp(
                app_id="chrome",
                display_name="Google Chrome",
                executable_path=r"C:\Apps\Chrome\chrome.exe",
                domain="browser_cdp",
                channels=["cdp", "isolated_hdesk"],
            ),
        ],
        platform_os="windows",
    )

    calls: list[tuple[str, list[dict[str, Any]]]] = []

    def fake_s2_planner(goal: str, app_summaries: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append((goal, app_summaries))
        return {
            "app_order": ["blender", "chrome"],
            "parallel_groups": [["blender", "chrome"]],
            "notes": "custom s2 plan",
        }

    receipt = compose_cross_app_smartscript(
        "Render a turret in Blender and search textures in Chrome.",
        registry=registry,
        plan_id="custom-s2-hook",
        allow_live_s2=True,
        s2_planner_fn=fake_s2_planner,
    )
    plan = _assert_valid_sealed_dag(receipt)
    assert calls, "expected s2_planner_fn to be invoked"
    assert receipt.planner_mode == "injected_s2_planner"
    assert receipt.planner_model == DEFAULT_S2_PLANNER_MODEL == "deepseek/deepseek-v4.1-flash-1214:floor"

    dag_json = json.dumps(plan.to_dict())
    assert "max_tokens" not in dag_json

    composer_src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "smartscripts"
        / "cross_app_composer.py"
    ).read_text(encoding="utf-8")
    assert "max_tokens" not in composer_src
