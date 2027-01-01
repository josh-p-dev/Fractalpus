"""Behavioral tests for bus launch / fast-spawn flag parity & omitted-model fallback (#7345)."""
from __future__ import annotations

import argparse
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.bus.fast_spawn import (
    FastSpawnReceipt,
    handle_launch_one_fast_spawn,
)
from fractalpus.bus.launch_cells.cli import register_launch_commands
from scripts.config_loader import (
    MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    load_config,
    resolve_model,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus-bus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fake_org_bus = SimpleNamespace(COMPOSABLE_ROLES=("builder", "researcher", "skeptic", "coordinator"))
    register_launch_commands(subparsers, org_bus_mod=fake_org_bus)
    return parser


def _make_receipt(slot: str = "wz1-test") -> FastSpawnReceipt:
    return FastSpawnReceipt(
        cold_start_ms=0.0,
        daemon_hit=False,
        worktree_pool_hit=False,
        session_shell_hit=False,
        pool_claim_ms=0.0,
        dispatch_ms=1.0,
        rpc_ms=1.0,
        total_wall_ms=2.0,
        async_enrichment_queued=False,
        conversation_id="11111111-2222-4333-8444-555555555555",
        worktree_path=".",
        slot=slot,
    )


def test_cli_launch_subcommands_accept_auto_role_layer_and_fast_spawn_flags() -> None:
    parser = _build_parser()

    ns_batch = parser.parse_args(["launch", "--manifest", "m.json", "--auto-role-layer"])
    assert ns_batch.auto_role_layer is True

    ns_one = parser.parse_args([
        "launch-one",
        "--slot", "s1",
        "--title", "T1",
        "--brief-file", "b.md",
        "--auto-role-layer",
        "--fast-spawn",
    ])
    assert ns_one.auto_role_layer is True
    assert ns_one.fast_spawn is True
    assert ns_one.no_fast_spawn is False

    ns_one_no = parser.parse_args([
        "launch-one",
        "--slot", "s1",
        "--title", "T1",
        "--brief-file", "b.md",
        "--no-fast-spawn",
    ])
    assert ns_one_no.no_fast_spawn is True

    ns_sniper = parser.parse_args([
        "launch-sniper",
        "--slot", "sn1",
        "--title", "Sniper",
        "--brief-file", "b.md",
        "--sniper-file", "fractalpus/bus/fast_spawn.py",
        "--auto-role-layer",
        "--fast-spawn",
    ])
    assert ns_sniper.auto_role_layer is True
    assert ns_sniper.fast_spawn is True
    assert ns_sniper.no_fast_spawn is False


def test_handle_launch_one_fast_spawn_honors_auto_role_layer(tmp_path: pathlib.Path) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("Original mission body", encoding="utf-8")

    captured: dict[str, object] = {}

    def _fake_fast_spawn(**kwargs: object) -> FastSpawnReceipt:
        captured.update(kwargs)
        return _make_receipt(str(kwargs.get("slot") or "s1"))

    fake_ob = SimpleNamespace(
        _infer_level_and_role=lambda slot, tags, title: ("L3", "builder"),
        normalize_bus_level=lambda lvl: lvl.lower(),
        _format_level_display=lambda lvl: lvl.upper(),
        normalize_composable_role=lambda r: r.lower(),
        build_dry_role_prompt=lambda text, level, role: f"[{level}:{role}]\n{text}",
        route_model_for_role=lambda level, role, explicit="", cwd=None: explicit or MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    )

    args = SimpleNamespace(
        slot="wz1-role",
        title="Role layer test",
        repo_root=str(tmp_path),
        brief_file=str(brief),
        level="L3",
        role="builder",
        tags="l3,builder",
        sniper=False,
        auto_role_layer=True,
        branch_name="",
        daemon_state="",
        rpc_url="",
        model="",
        project_id="",
        allow_synthetic=True,
        dry_run=True,
    )

    with patch("fractalpus.bus.fast_spawn.fast_spawn", side_effect=_fake_fast_spawn):
        rc = handle_launch_one_fast_spawn(args, ob=fake_ob)

    assert rc == 0
    assert str(captured["prompt"]).startswith("[L3:builder]\nOriginal mission body")
    assert captured["model"] == MODEL_SLUG_GEMINI_HELIUM_MEDIUM


@pytest.mark.parametrize("omitted_model", ["", None])
def test_handle_launch_one_fast_spawn_resolves_configured_tier_default_when_model_omitted(
    tmp_path: pathlib.Path,
    omitted_model: str | None,
) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("Mission body", encoding="utf-8")
    expected_default = str(resolve_model("l3", cfg=load_config(tmp_path)) or "").strip()
    assert expected_default, "Expected configured default l3 model from config_loader"

    captured: dict[str, object] = {}

    def _fake_fast_spawn(**kwargs: object) -> FastSpawnReceipt:
        captured.update(kwargs)
        return _make_receipt(str(kwargs.get("slot") or "s1"))

    args = SimpleNamespace(
        slot="wz1-model",
        title="Default model test",
        repo_root=str(tmp_path),
        brief_file=str(brief),
        level="L3",
        role="builder",
        tags="",
        sniper=False,
        auto_role_layer=False,
        branch_name="",
        daemon_state="",
        rpc_url="",
        model=omitted_model,
        project_id="",
        allow_synthetic=True,
        dry_run=True,
    )

    with patch("fractalpus.bus.fast_spawn.fast_spawn", side_effect=_fake_fast_spawn):
        rc = handle_launch_one_fast_spawn(args, ob=None)

    assert rc == 0
    assert captured["model"] == expected_default
    assert str(captured["model"]).strip() != ""
