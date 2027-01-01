"""Verify wheel-packaged fractalpus modules import fractalpus.config_loader without scripts."""
from __future__ import annotations

import importlib
import sys

import pytest

_MODULES_TO_IMPORT = (
    "fractalpus.commands.scorecard_cmd",
    "fractalpus.telemetry.usage_harvester",
    "fractalpus.memory.cone_compactor",
    "fractalpus.smartscripts.ops_pack",
    "fractalpus.smartscripts.four_gear_real_computer_runner",
    "fractalpus.smartscripts.model_autoroute_pack",
    "fractalpus.smartscripts.skill_ops_packs",
    "fractalpus.smartscripts.stack_packs",
    "fractalpus.smartscripts.taste_sauce_compiler",
    "fractalpus.smartscripts.substrate_manifest",
    "fractalpus.world_fabric.freshness_decay",
    "fractalpus.cost.roi",
    "fractalpus.cost.swarm_roi_forensics",
    "fractalpus.ghost_hands.perception",
    "fractalpus.bus.fast_spawn",
    "fractalpus.bus.launch_cells.batch_preflight",
    "fractalpus.bus.launch_cells.disk_floor_gate",
    "fractalpus.bus.launch_cells.single_prepare",
    "fractalpus.autopilot.heartbeat_cells.disk_hygiene_cell",
    "fractalpus.arena_v2.cross_family_pareto_arena",
    "fractalpus.eval.standalone_ergonomics",
    "fractalpus.eval.prior_art_gate",
    "fractalpus.board_cells.intake_guard",
    "fractalpus.capability_discovery",
    "fractalpus.consolidation.full_session_handoff_organ",
    "fractalpus.status_reader",
)


def _block_scripts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block `scripts` and `scripts.config_loader` to simulate an installed wheel."""
    for name in list(sys.modules):
        if name == "scripts" or name.startswith("scripts."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "scripts", None)
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)


def test_wheel_imports_without_scripts_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """All updated modules and scorecard_cmd import cleanly when scripts.* is unavailable."""
    _block_scripts(monkeypatch)
    for mod_name in _MODULES_TO_IMPORT:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)

    cfg = importlib.import_module("fractalpus.config_loader")
    assert hasattr(cfg, "load_config")
    assert hasattr(cfg, "resolve_ops_root")

    for mod_name in _MODULES_TO_IMPORT:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name == "smartscript_depot" or (exc.name or "").startswith("smartscript_depot."):
                continue
            raise
        assert mod is not None, f"Failed to import {mod_name} without scripts package"
