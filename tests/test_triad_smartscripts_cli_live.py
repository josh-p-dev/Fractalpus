"""Acceptance tests for ``fractalpus triad-demo`` / ``fractalpus smartscripts triad-demo``.

Covers:
1. Zero-registry dynamic auto-discovery of ``*.smartscript.json`` triad packs
   (including 0 packs, nonexistent dir, malformed JSON, and newly dropped packs).
2. CLI / command-cell dispatch for both ``smartscripts triad-demo`` and
   top-level ``triad-demo`` with ``--json --offline --packs-dir``.
3. Honest offline/live mode reporting, per-tier S0/S1/S2 latency & savings receipts.
4. Active scar compliance: ``MODEL_SLUG_JEV_1_16_0`` imported from
   ``scripts.config_loader``, no raw ``"jev-1.16.0"`` literal, zero banned models,
   zero ``max_tokens`` caps, and zero hardcoded pack registries.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import _REGISTRY, smartscripts_cmd, triad_smartscripts_cmd
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "commands"
    / "triad_smartscripts_cmd.py"
)

_BANNED_MODELS = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)


def _write_probe_pack(packs_dir: Path) -> Path:
    pack: dict[str, Any] = {
        "skill_id": "custom-triad-probe",
        "workflow_name": "Custom Triad Probe Workflow",
        "description": "Synthetic triad pack dropped at runtime to prove zero-registry discovery.",
        "category": "triad",
        "triad_meta": {
            "is_triad_meta_pack": True,
            "cascade_order": ["S0", "S1", "S2"],
            "early_exit_enabled": True,
            "s1_model": MODEL_SLUG_JEV_1_16_0,
            "s2_model": "deepseek/deepseek-v4.1-flash-1214:floor",
        },
        "steps": [
            {
                "step_id": "s0_fast_check",
                "tier": "S0",
                "step_kind": "sub_smartscript",
                "sub_smartscript": "probe-child-s0-lint",
            },
            {
                "step_id": "s1_jev_gate",
                "tier": "S1",
                "step_kind": "jev_s1_gate",
                "sub_smartscript": "probe-child-s1-triage",
            },
            {
                "step_id": "s2_deep_escalate",
                "tier": "S2",
                "step_kind": "s2_deepseek_floor",
                "sub_smartscript": "probe-child-s2-review",
            },
        ],
    }
    target = packs_dir / "custom-triad-probe.smartscript.json"
    target.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return target


def test_dynamic_auto_discovery_picks_up_new_pack_without_registry_edits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packs_dir = tmp_path / "triad"
    packs_dir.mkdir(parents=True)
    _write_probe_pack(packs_dir)

    discovered = triad_smartscripts_cmd.discover_triad_packs(packs_dir=packs_dir)
    assert len(discovered) == 1
    pack = discovered[0]
    assert pack["ok"] is True
    assert pack["skill_id"] == "custom-triad-probe"
    assert pack["child_smartscripts"] == [
        "probe-child-s0-lint",
        "probe-child-s1-triage",
        "probe-child-s2-review",
    ]
    assert [step["tier"] for step in pack["steps"]] == ["S0", "S1", "S2"]

    tree = triad_smartscripts_cmd.render_dependency_tree(discovered, packs_dir=packs_dir)
    assert "custom-triad-probe" in tree
    assert "probe-child-s0-lint" in tree
    assert "probe-child-s1-triage" in tree
    assert "probe-child-s2-review" in tree
    assert "S0 (deterministic)" in tree
    assert f"S1 ({MODEL_SLUG_JEV_1_16_0})" in tree
    assert "S2 (deepseek/deepseek-v4.1-flash-1214:floor)" in tree

    rc = triad_smartscripts_cmd._dispatch_triad_demo_cli(
        ["--packs-dir", str(packs_dir), "--tree-only", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pack_count"] == 1
    assert payload["mode"] == "tree_only"
    assert payload["cascade_proof"] is None
    assert payload["packs"][0]["skill_id"] == "custom-triad-probe"


def test_dynamic_auto_discovery_handles_zero_packs_gracefully(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty_dir = tmp_path / "empty_triad"
    empty_dir.mkdir(parents=True)
    missing_dir = tmp_path / "does_not_exist"

    assert triad_smartscripts_cmd.discover_triad_packs(packs_dir=empty_dir) == []
    assert triad_smartscripts_cmd.discover_triad_packs(packs_dir=missing_dir) == []

    tree = triad_smartscripts_cmd.render_dependency_tree([], packs_dir=empty_dir)
    assert "0 discovered" in tree

    rc = triad_smartscripts_cmd._dispatch_triad_demo_cli(
        ["--packs-dir", str(empty_dir), "--offline", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["pack_count"] == 0
    assert payload["packs"] == []
    assert payload["mode"] == "offline"


def test_dynamic_auto_discovery_handles_malformed_json(tmp_path: Path) -> None:
    packs_dir = tmp_path / "broken_triad"
    packs_dir.mkdir(parents=True)
    (packs_dir / "broken.smartscript.json").write_text("{not valid json", encoding="utf-8")

    discovered = triad_smartscripts_cmd.discover_triad_packs(packs_dir=packs_dir)
    assert len(discovered) == 1
    assert discovered[0]["ok"] is False
    assert discovered[0]["skill_id"] == "broken"
    tree = triad_smartscripts_cmd.render_dependency_tree(discovered, packs_dir=packs_dir)
    assert "invalid JSON" in tree


@pytest.mark.parametrize("route", ["top_level", "smartscripts_subcommand"])
def test_cli_dispatch_json_offline_emits_honest_receipts(
    route: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packs_dir = tmp_path / "triad"
    packs_dir.mkdir(parents=True)
    _write_probe_pack(packs_dir)

    if route == "top_level":
        rc = triad_smartscripts_cmd.COMMAND_SPEC.dispatch(
            ["--packs-dir", str(packs_dir), "--offline", "--json"]
        )
    else:
        rc = smartscripts_cmd.COMMAND_SPEC.dispatch(
            ["triad-demo", "--packs-dir", str(packs_dir), "--offline", "--json"]
        )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "offline"
    assert payload["pack_count"] == 1
    assert payload["packs"][0]["skill_id"] == "custom-triad-probe"

    proof = payload["cascade_proof"]
    assert proof is not None
    assert proof["mode"] == "offline"
    assert proof["offline_requested"] is True
    assert proof["models"]["s1"] == MODEL_SLUG_JEV_1_16_0

    stages = proof["stages"]
    assert [s["tier"] for s in stages] == ["S0", "S1", "S2"]
    for stage in stages:
        assert isinstance(stage["latency_ms"], (int, float))
        assert stage["latency_ms"] >= 0.0
        assert stage["mode"] != "live"

    summary = proof["summary"]
    assert "total_latency_ms" in summary
    assert "speedup_vs_s2_all_x" in summary
    assert "cost_savings_vs_s2_all_pct" in summary
    assert summary["speedup_vs_s2_all_x"] > 0


def test_smartscripts_hook_is_idempotent() -> None:
    triad_smartscripts_cmd._install_smartscripts_subcommand_hook()
    first = smartscripts_cmd._dispatch_smartscripts_cli
    triad_smartscripts_cmd._install_smartscripts_subcommand_hook()
    second = smartscripts_cmd._dispatch_smartscripts_cli
    assert first is second
    assert getattr(first, triad_smartscripts_cmd._HOOK_MARKER, False) is True
    if "smartscripts" in _REGISTRY:
        assert _REGISTRY["smartscripts"].dispatch is second


def test_scar_compliance_of_triad_smartscripts_cmd() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_MODULE_PATH))

    # 1. Must import MODEL_SLUG_JEV_1_16_0 from scripts.config_loader
    imported_jev = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "scripts.config_loader"
        and any(alias.name == "MODEL_SLUG_JEV_1_16_0" for alias in node.names)
        for node in ast.walk(tree)
    )
    assert imported_jev, "MODEL_SLUG_JEV_1_16_0 must be imported from scripts.config_loader"

    # 2. Must not duplicate raw "jev-1.16.0" string literal
    assert '"jev-1.16.0"' not in source
    assert "'jev-1.16.0'" not in source

    # 3. Zero banned models anywhere in source
    lowered = source.lower()
    for banned in _BANNED_MODELS:
        assert banned not in lowered, f"Banned model reference found: {banned}"

    # 4. Zero max_tokens caps
    assert "max_tokens" not in source

    # 5. Zero hardcoded pack registry constants ending in .smartscript.json
    string_literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    hardcoded_packs = [
        lit
        for lit in string_literals
        if lit.endswith(".smartscript.json") and lit not in {"*.smartscript.json", ".smartscript.json"}
    ]
    assert hardcoded_packs == [], f"Hardcoded pack filenames found: {hardcoded_packs}"
