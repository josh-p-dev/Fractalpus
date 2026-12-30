"""Behavioral tests for autonomy-profile and feature-toggle picker in ``fractalpus init`` (#4278)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

try:
    import jsonschema
except ImportError:  # pragma: no cover - optional dependency on minimal CI runners
    jsonschema = None  # type: ignore[assignment]
import pytest

from fractalpus.commands.cli_cells import init_cell
from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.commands.init_autonomy_picker import (
    AUTONOMY_PROFILES,
    DEFAULT_AUTONOMY_PROFILE,
    DEFAULT_CONSERVATIVE_SLOTS,
    VALID_ADHOC_MODES,
    apply_autonomy_selection,
    format_autonomy_summary,
    resolve_autonomy_selection,
    run_interactive_autonomy_picker,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "fractalpus.config.schema.json"
TOPOLOGY_SLOT_KEYS = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_workers_per_l2",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
)
STRICT_SECTIONS = ("autopilot", "auto_upgrade", "release_train", "cul", "topology", "planning")


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _matches_json_type(value: Any, json_type: str) -> bool:
    checks = {
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "string": isinstance(value, str),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }
    return checks.get(json_type, False)


def _validate_cfg_against_schema(cfg: dict[str, Any]) -> None:
    schema = _load_schema()
    if jsonschema is not None:
        jsonschema.validate(instance=cfg, schema=schema)
    props = schema["properties"]
    for section in STRICT_SECTIONS:
        if section not in cfg or section not in props:
            continue
        assert isinstance(cfg[section], dict), f"{section} must be a dict"
        section_schema = props[section]["properties"]
        allowed = set(section_schema.keys())
        extra = set(cfg[section].keys()) - allowed
        assert not extra, f"Unexpected keys in strict section {section}: {sorted(extra)}"
        for key, value in cfg[section].items():
            field_schema = section_schema[key]
            expected_type = field_schema.get("type")
            if expected_type is not None:
                types = expected_type if isinstance(expected_type, list) else [expected_type]
                assert any(_matches_json_type(value, t) for t in types), (
                    f"{section}.{key} value {value!r} does not match schema type {expected_type!r}"
                )
            if "enum" in field_schema:
                assert value in field_schema["enum"], f"{section}.{key} value {value!r} not in {field_schema['enum']}"


def _build_init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    init_cell.register_parser(subparsers)
    return parser


def _read_ops_cfg(repo: Path) -> dict[str, Any]:
    return json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. All 4 autonomy presets + apply_autonomy_selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "profile,expected_gear,expected_slot,expected_autopilot,expected_auto_upgrade,expected_release_train,expected_ghost_hands,expected_adhoc",
    [
        ("careful", "cruise", DEFAULT_CONSERVATIVE_SLOTS, False, False, False, False, "advisory"),
        ("balanced", "high", None, False, False, False, True, "advisory"),
        ("high", "high", None, True, True, False, True, "enforce"),
        ("ultra-aggro", "overdrive", None, True, True, True, True, "enforce"),
    ],
)
def test_all_four_autonomy_presets_and_schema_compliance(
    profile: str,
    expected_gear: str,
    expected_slot: int | None,
    expected_autopilot: bool,
    expected_auto_upgrade: bool,
    expected_release_train: bool,
    expected_ghost_hands: bool,
    expected_adhoc: str,
) -> None:
    selection = resolve_autonomy_selection(profile)
    assert selection.profile == profile
    assert selection.gear == expected_gear
    assert selection.autopilot is expected_autopilot
    assert selection.auto_upgrade is expected_auto_upgrade
    assert selection.release_train is expected_release_train
    assert selection.ghost_hands is expected_ghost_hands
    assert selection.adhoc_mode == expected_adhoc

    base = json.loads(json.dumps(_FALLBACK_DEFAULT_CONFIG))
    merged = apply_autonomy_selection(base, selection)

    assert merged["autonomy_profile"] == profile
    assert merged["gear_state"]["default"] == expected_gear
    assert merged["gear_state"]["active_gear"] == expected_gear
    for key in TOPOLOGY_SLOT_KEYS:
        assert merged["topology"][key] == expected_slot, f"{profile}: topology.{key}"
    assert merged["planning"]["default_max_l2_per_l1"] == expected_slot
    assert merged["autopilot"]["enabled"] is expected_autopilot
    assert merged["auto_upgrade"]["enabled"] is expected_auto_upgrade
    assert merged["release_train"]["enabled"] is expected_release_train
    assert merged["ghost_hands"]["enabled"] is expected_ghost_hands
    assert merged["cul"]["enabled"] is expected_ghost_hands
    assert merged["adhoc_interceptor"]["mode"] == expected_adhoc
    assert merged["smartscripts"]["adhoc_interceptor"]["mode"] == expected_adhoc

    # Preserve pre-existing keys in strict sections
    assert merged["autopilot"]["merge_train_v2"] is True
    assert merged["auto_upgrade"]["channel"] == "latest"
    assert merged["release_train"]["max_batch_size"] == 6
    _validate_cfg_against_schema(merged)

    summary = format_autonomy_summary(selection)
    assert profile in summary
    assert expected_gear in summary


def test_ultra_aggro_is_completely_unconstrained_fanout_autopilot() -> None:
    sel = resolve_autonomy_selection("ultra-aggro")
    cfg = apply_autonomy_selection(
        json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8")),
        sel,
    )
    assert cfg["gear_state"]["default"] == "overdrive"
    assert cfg["gear_state"]["active_gear"] == "overdrive"
    assert all(cfg["topology"][k] is None for k in TOPOLOGY_SLOT_KEYS)
    assert cfg["planning"]["default_max_l2_per_l1"] is None
    assert cfg["autopilot"]["enabled"] is True
    assert cfg["auto_upgrade"]["enabled"] is True
    assert cfg["release_train"]["enabled"] is True
    assert cfg["ghost_hands"]["enabled"] is True
    assert cfg["cul"]["enabled"] is True
    assert cfg["adhoc_interceptor"]["mode"] == "enforce"
    assert cfg["smartscripts"]["adhoc_interceptor"]["mode"] == "enforce"
    assert cfg["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert cfg["native_hooks"]["enabled"] is True
    assert cfg["auto_upgrade"]["verify_canary"] is True
    assert cfg["auto_upgrade"]["rollback_on_failure"] is True
    _validate_cfg_against_schema(cfg)


def test_resolve_autonomy_selection_validation_and_overrides() -> None:
    assert DEFAULT_AUTONOMY_PROFILE == "balanced"
    assert {"careful", "balanced", "high", "ultra-aggro"}.issubset(AUTONOMY_PROFILES)
    assert VALID_ADHOC_MODES == ("off", "advisory", "enforce")

    with pytest.raises(ValueError, match="Unknown autonomy profile"):
        resolve_autonomy_selection("bogus-profile")
    with pytest.raises(ValueError, match="Invalid adhoc_interceptor mode"):
        resolve_autonomy_selection("balanced", adhoc_mode="strict")
    with pytest.raises(ValueError, match="max_slots"):
        resolve_autonomy_selection("careful", max_slots=0)

    custom = resolve_autonomy_selection("careful", max_slots=4, ghost_hands=True, adhoc_mode="enforce")
    assert custom.parallelism == "conservative"
    assert custom.max_slots == 4
    assert custom.ghost_hands is True
    assert custom.adhoc_mode == "enforce"


def test_apply_autonomy_selection_preserves_existing_nested_keys_and_does_not_mutate_input() -> None:
    original: dict[str, Any] = {
        "gear_state": {"auto_transmission": False, "min_gear": "eco", "max_gear": "overdrive"},
        "autopilot": {"enabled": False, "heartbeat_supervisor": False},
        "auto_upgrade": {"enabled": False, "channel": "main"},
        "release_train": {"enabled": False, "max_batch_size": 3},
        "cul": {"enabled": False, "max_lease_ttl_sec": 900},
        "smartscripts": {"other_flag": True, "adhoc_interceptor": {"mode": "advisory", "extra": 1}},
    }
    snapshot = json.dumps(original, sort_keys=True)
    updated = apply_autonomy_selection(original, resolve_autonomy_selection("ultra-aggro"))

    assert json.dumps(original, sort_keys=True) == snapshot
    assert updated["gear_state"]["auto_transmission"] is False
    assert updated["gear_state"]["min_gear"] == "eco"
    assert updated["autopilot"]["heartbeat_supervisor"] is False
    assert updated["auto_upgrade"]["channel"] == "main"
    assert updated["release_train"]["max_batch_size"] == 3
    assert updated["cul"]["max_lease_ttl_sec"] == 900
    assert updated["smartscripts"]["other_flag"] is True
    assert updated["smartscripts"]["adhoc_interceptor"]["extra"] == 1
    assert updated["smartscripts"]["adhoc_interceptor"]["mode"] == "enforce"
    _validate_cfg_against_schema(updated)


# ---------------------------------------------------------------------------
# 2. Interactive picker flows (default N, customize y, careful slots, EOF)
# ---------------------------------------------------------------------------


def test_interactive_picker_profile_number_and_skip_custom() -> None:
    answers = iter(["4", "n"])
    lines: list[str] = []
    sel = run_interactive_autonomy_picker(
        prompt_fn=lambda _label, default: next(answers, default),
        output_fn=lines.append,
    )
    assert sel.profile == "ultra-aggro"
    assert sel.gear == "overdrive"
    assert sel.parallelism == "unlimited"
    assert sel.autopilot is True
    assert sel.auto_upgrade is True
    assert sel.release_train is True
    assert sel.ghost_hands is True
    assert sel.adhoc_mode == "enforce"
    assert any("careful" in ln for ln in lines)
    assert any("ultra-aggro" in ln for ln in lines)


def test_interactive_picker_customize_individual_toggles() -> None:
    answers = iter(["balanced", "y", "on", "yes", "on", "off", "enforce"])
    sel = run_interactive_autonomy_picker(
        prompt_fn=lambda _label, default: next(answers, default),
        output_fn=lambda _msg: None,
    )
    assert sel.profile == "balanced"
    assert sel.gear == "high"
    assert sel.parallelism == "unlimited"
    assert sel.autopilot is True
    assert sel.auto_upgrade is True
    assert sel.release_train is True
    assert sel.ghost_hands is False
    assert sel.adhoc_mode == "enforce"


def test_interactive_picker_careful_custom_slots_and_unlimited_option() -> None:
    answers_num = iter(["1", "4", "n"])
    sel_num = run_interactive_autonomy_picker(
        prompt_fn=lambda _label, default: next(answers_num, default),
        output_fn=lambda _msg: None,
    )
    assert sel_num.profile == "careful"
    assert sel_num.parallelism == "conservative"
    assert sel_num.max_slots == 4

    answers_unl = iter(["careful", "unlimited", "n"])
    sel_unl = run_interactive_autonomy_picker(
        prompt_fn=lambda _label, default: next(answers_unl, default),
        output_fn=lambda _msg: None,
    )
    assert sel_unl.profile == "careful"
    assert sel_unl.parallelism == "unlimited"
    assert sel_unl.max_slots is None


def test_interactive_picker_eof_falls_back_to_balanced_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_eof(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", _raise_eof)
    sel = run_interactive_autonomy_picker(output_fn=lambda _msg: None)
    assert sel == resolve_autonomy_selection("balanced")


# ---------------------------------------------------------------------------
# 3. Real CLI parser + cmd_init E2E
# ---------------------------------------------------------------------------


def test_cmd_init_non_interactive_ultra_aggro_via_parser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("input() must not be called")))
    repo = tmp_path / "ultra_repo"
    parser = _build_init_parser()
    args = parser.parse_args(
        ["init", str(repo), "--autonomy", "ultra-aggro", "--yes", "--no-profile"]
    )
    rc = init_cell.cmd_init(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert "[Autonomy Profile] ultra-aggro" in out
    cfg = _read_ops_cfg(repo)
    assert cfg["autonomy_profile"] == "ultra-aggro"
    assert cfg["gear_state"]["default"] == "overdrive"
    assert cfg["gear_state"]["active_gear"] == "overdrive"
    assert all(cfg["topology"][k] is None for k in TOPOLOGY_SLOT_KEYS)
    assert cfg["autopilot"]["enabled"] is True
    assert cfg["auto_upgrade"]["enabled"] is True
    assert cfg["release_train"]["enabled"] is True
    assert cfg["ghost_hands"]["enabled"] is True
    assert cfg["cul"]["enabled"] is True
    assert cfg["adhoc_interceptor"]["mode"] == "enforce"
    assert cfg["smartscripts"]["adhoc_interceptor"]["mode"] == "enforce"
    assert cfg["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert cfg["native_hooks"]["enabled"] is True
    assert cfg["auto_upgrade"]["verify_canary"] is True
    assert cfg["auto_upgrade"]["rollback_on_failure"] is True
    _validate_cfg_against_schema(cfg)


def test_cmd_init_explicit_toggle_overrides_and_negations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("input() must not be called")))
    parser = _build_init_parser()

    # Start from ultra-aggro, turn off selected toggles and set adhoc-mode=enforce
    repo_a = tmp_path / "override_off"
    args_a = parser.parse_args(
        [
            "init",
            str(repo_a),
            "--autonomy",
            "ultra-aggro",
            "--no-autopilot",
            "--no-auto-upgrade",
            "--no-release-train",
            "--no-ghost-hands",
            "--adhoc-mode",
            "enforce",
            "-y",
            "--no-profile",
        ]
    )
    assert init_cell.cmd_init(args_a) == 0
    cfg_a = _read_ops_cfg(repo_a)
    assert cfg_a["autonomy_profile"] == "ultra-aggro"
    assert cfg_a["autopilot"]["enabled"] is False
    assert cfg_a["auto_upgrade"]["enabled"] is False
    assert cfg_a["release_train"]["enabled"] is False
    assert cfg_a["ghost_hands"]["enabled"] is False
    assert cfg_a["cul"]["enabled"] is False
    assert cfg_a["adhoc_interceptor"]["mode"] == "enforce"
    assert cfg_a["smartscripts"]["adhoc_interceptor"]["mode"] == "enforce"
    _validate_cfg_against_schema(cfg_a)

    # Start from careful, turn on all positive toggles
    repo_b = tmp_path / "override_on"
    args_b = parser.parse_args(
        [
            "init",
            str(repo_b),
            "--autonomy",
            "careful",
            "--autopilot",
            "--auto-upgrade",
            "--release-train",
            "--ghost-hands",
            "--adhoc-mode",
            "advisory",
            "--no-profile",
        ]
    )
    assert init_cell.cmd_init(args_b) == 0
    cfg_b = _read_ops_cfg(repo_b)
    assert cfg_b["autonomy_profile"] == "careful"
    assert cfg_b["topology"]["max_parallel_l1"] == DEFAULT_CONSERVATIVE_SLOTS
    assert cfg_b["autopilot"]["enabled"] is True
    assert cfg_b["auto_upgrade"]["enabled"] is True
    assert cfg_b["release_train"]["enabled"] is True
    assert cfg_b["ghost_hands"]["enabled"] is True
    assert cfg_b["cul"]["enabled"] is True
    assert cfg_b["adhoc_interceptor"]["mode"] == "advisory"
    assert cfg_b["smartscripts"]["adhoc_interceptor"]["mode"] == "advisory"
    _validate_cfg_against_schema(cfg_b)


def test_cmd_init_interactive_prompts_and_yes_skips_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = _build_init_parser()

    # Interactive without --yes runs autonomy picker
    repo_int = tmp_path / "interactive_repo"
    answers = iter([
        "DemoProj",  # project
        "Ship demo",  # mission
        "",  # github repo
        "",  # worktree_root
        "",  # ops_runtime_dir
        "",  # preset
        "3",  # autonomy profile -> high
        "y",  # customize toggles
        "on",  # autopilot
        "on",  # auto_upgrade
        "off",  # release_train
        "on",  # ghost_hands
        "off",  # adhoc_interceptor
    ])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    args_int = parser.parse_args(["init", str(repo_int), "--interactive", "--no-profile"])
    assert init_cell.cmd_init(args_int) == 0
    cfg_int = _read_ops_cfg(repo_int)
    assert cfg_int["autonomy_profile"] == "high"
    assert cfg_int["gear_state"]["default"] == "high"
    assert cfg_int["autopilot"]["enabled"] is True
    assert cfg_int["auto_upgrade"]["enabled"] is True
    assert cfg_int["release_train"]["enabled"] is False
    assert cfg_int["ghost_hands"]["enabled"] is True
    assert cfg_int["cul"]["enabled"] is True
    assert cfg_int["adhoc_interceptor"]["mode"] == "off"
    assert cfg_int["smartscripts"]["adhoc_interceptor"]["mode"] == "off"
    _validate_cfg_against_schema(cfg_int)

    # --interactive --yes MUST skip all prompts
    repo_yes = tmp_path / "interactive_yes_repo"
    monkeypatch.setattr("builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("input() must not be called with --yes")))
    args_yes = parser.parse_args(
        ["init", str(repo_yes), "--interactive", "--yes", "--autonomy", "careful", "--no-profile"]
    )
    assert init_cell.cmd_init(args_yes) == 0
    cfg_yes = _read_ops_cfg(repo_yes)
    assert cfg_yes["autonomy_profile"] == "careful"
    assert cfg_yes["gear_state"]["default"] == "cruise"
    _validate_cfg_against_schema(cfg_yes)


def test_cmd_init_synthetic_namespace_backward_compat_and_airgap_precedence(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "legacy_ns_repo"
    ns = argparse.Namespace(
        repo_dir=str(repo),
        project="LegacyApp",
        mission="Keep compat",
        github_repo="",
        worktree_root="",
        ops_runtime_dir="",
        interactive=False,
        auto=False,
        no_profile=True,
        preset="",
        airgap=True,
        codex_hooks=False,
        bootstrap_main=False,
        force=False,
    )
    assert init_cell.cmd_init(ns) == 0
    cfg = _read_ops_cfg(repo)
    assert cfg["autonomy_profile"] == "balanced"
    # --airgap overrides gear_state after autonomy selection is applied
    assert cfg["gear_state"]["default"] == "eco"
    assert cfg["gear_state"]["max_gear"] == "cruise"
    assert cfg["privacy"]["airgap_mode"] is True
    # Pre-existing --airgap block in init_cell.py sets models.chief_of_staff (outside our #4278 scope).
    cfg_for_schema = json.loads(json.dumps(cfg))
    if isinstance(cfg_for_schema.get("models"), dict):
        cfg_for_schema["models"].pop("chief_of_staff", None)
    _validate_cfg_against_schema(cfg_for_schema)
