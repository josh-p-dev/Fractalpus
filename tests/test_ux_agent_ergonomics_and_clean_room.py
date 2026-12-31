"""Behavioral tests for UX-4 Agent Ergonomics & Clean-Room Dogfood Crucible (#5577)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import pathlib
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.bus._title_guard import (
    format_sidebar_title,
    sanitize_conversation_title,
)
from fractalpus.bus.launch_cells import cli as launch_cli
from fractalpus.bus.launch_cells import single_prepare
from fractalpus.bus.launch_cells.context_binding import (
    compact_capability_hints_header,
    is_ephemeral_smartscript_name,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    enrich_lane_with_ghost_hands_context,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOGFOOD_SCRIPT = REPO_ROOT / "scripts" / "dogfood_clean_room_onboarding_ux.py"


def _load_dogfood_module() -> Any:
    spec = importlib.util.spec_from_file_location("dogfood_clean_room_onboarding_ux", DOGFOOD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Ghost Hands false-positive elimination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "prompt_text"),
    [
        (
            "Update CLI docs",
            "Document --no-browser flag and onboarding CLI help text for terminal users.",
        ),
        (
            "Refactor backend router",
            "DO NOT TOUCH fractalpus/ghost_hands/* or any browser/desktop/window/screen modules.",
        ),
        (
            "Fix frontend docs",
            "Add architecture notes mentioning browser, desktop, window, screen, frontend, and onboarding in markdown.",
        ),
        (
            "Unit tests for CLI",
            (
                "Headless only CLI-only test suite; no browser and no desktop automation needed. "
                "Check `fractalpus/ghost_hands/runner.py` path reference in code block:\n"
                "```python\n# open chrome and click button\n```"
            ),
        ),
        (
            "Strict owned files",
            (
                "Hard boundaries: do not touch browser automation or desktop window handlers. "
                "Edit docs/onboarding.md only."
            ),
        ),
    ],
)
def test_ghost_hands_false_positives_suppressed(title: str, prompt_text: str) -> None:
    section, gh_meta = enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title=title,
        tags=["l2", "docs"],
        slot="docs_lane",
    )
    assert section == ""
    assert gh_meta == {}
    assert not gh_meta.get("ghost_hands_auto_routed")


@pytest.mark.parametrize(
    ("title", "prompt_text"),
    [
        (
            "Checkout E2E",
            "Open Chrome and click through the checkout form to verify payment submission.",
        ),
        (
            "3D Viewport Render",
            "Launch Blender and render the viewport for the hero scene.",
        ),
        (
            "Automated Login",
            "Use ghost hands to automate browser login on https://staging.example.com.",
        ),
    ],
)
def test_ghost_hands_true_positives_auto_routed(title: str, prompt_text: str) -> None:
    section, gh_meta = enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title=title,
        tags=["l2", "qa"],
        slot="gui_lane",
    )
    assert section.strip() != ""
    assert "Ghost Hands" in section
    assert gh_meta.get("ghost_hands_auto_routed") is True
    assert str(gh_meta.get("ghost_hands_lease_id", "")).startswith("gh-")
    assert str(gh_meta.get("hdesk_name", "")).startswith("Fractalpus_GH_")
    assert str(gh_meta.get("tab_group_id", "")).startswith("gh-tab-")


# ---------------------------------------------------------------------------
# 2. Pre-dispatch context binding & capability hints compaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "pytest-q-tests-foo-dc1781708f6b",
        "ruff-check-d-fractalpus-worktrees-bar-4542e49a90de",
        "active_do.pin",
        "canary_queue",
        "registry",
        "foo.smartscript",
        "",
        "   ",
    ],
)
def test_is_ephemeral_smartscript_name_flags_ephemeral(name: str) -> None:
    assert is_ephemeral_smartscript_name(name) is True


@pytest.mark.parametrize("name", ["ship_pr", "verify_fast", "board_sync"])
def test_is_ephemeral_smartscript_name_allows_core(name: str) -> None:
    assert is_ephemeral_smartscript_name(name) is False


def test_compact_capability_hints_header_filters_preserves_order_and_caps() -> None:
    header = (
        "## Capability Hints\n"
        "- Repo: Fractalpus\n"
        "- SmartScripts active (8 total): "
        "pytest-q-tests-foo-dc1781708f6b, ship_pr, active_do.pin, verify_fast, "
        "ruff-check-d-fractalpus-worktrees-bar-4542e49a90de, board_sync, "
        "canary_queue, deploy_check, lint_all\n"
        "- Footer: keep me\n"
    )
    compacted = compact_capability_hints_header(header, max_smartscripts=3)
    assert "dc1781708f6b" not in compacted
    assert "4542e49a90de" not in compacted
    assert "active_do.pin" not in compacted
    assert "canary_queue" not in compacted
    assert "- Repo: Fractalpus" in compacted
    assert "- Footer: keep me" in compacted
    assert "- SmartScripts active (5 core): ship_pr, verify_fast, board_sync (+2 more)" in compacted


def test_compact_capability_hints_header_omits_line_when_zero_core_remain() -> None:
    header = (
        "## Capability Hints\n"
        "- Repo: Fractalpus\n"
        "- SmartScripts active (3 total): "
        "pytest-q-tests-foo-dc1781708f6b, active_do.pin, registry, foo.smartscript\n"
        "- Footer: keep me\n"
    )
    compacted = compact_capability_hints_header(header)
    assert "SmartScripts active" not in compacted
    assert "## Capability Hints" in compacted
    assert "- Repo: Fractalpus" in compacted
    assert "- Footer: keep me" in compacted


# ---------------------------------------------------------------------------
# 3. Intuitive launch-sniper --issue <M> without --epic & crisp errors
# ---------------------------------------------------------------------------


class _StubBusUserError(ValueError):
    def __init__(self, msg: str, *, hint: str = "") -> None:
        super().__init__(msg)
        self.hint = hint


def _make_stub_ob(out_dir: pathlib.Path) -> Any:
    """Lightweight stub org_bus for exercising prepare_launch_one_context without RPC/network."""
    return SimpleNamespace(
        COMPOSABLE_ROLES=("coordinator", "researcher", "builder", "skeptic"),
        BusUserError=_StubBusUserError,
        pcp_engine=SimpleNamespace(
            VALID_ROLES=("coordinator", "researcher", "builder", "skeptic"),
            resolve_shifts_dir=lambda **kwargs: out_dir / "shifts",
        ),
        _infer_level_and_role=lambda slot="", tags=(), title="": ("L2", "builder"),
        normalize_bus_level=lambda lvl: str(lvl or "l2").strip().lower(),
        _format_level_display=lambda lvl: str(lvl or "L2").strip().upper(),
        normalize_composable_role=lambda role: str(role or "builder").strip().lower(),
        _map_role_for_pcp_engine=lambda role: str(role or "builder").strip().lower(),
        resolve_project_id=lambda pid, cwd=None: pid or "proj_test",
        _validate_and_resolve_output_dir=lambda raw_out, **kwargs: (
            pathlib.Path(raw_out) if raw_out else out_dir,
            str((pathlib.Path(raw_out) if raw_out else out_dir) / "DONE.json"),
        ),
        _resolve_env_parent_cid=lambda: "",
        normalize_owned_glob=lambda g: str(g).strip().replace("\\", "/"),
        validate_sniper_scope=lambda files, cwd=None: list(files),
        build_dry_role_prompt=lambda text, **kwargs: text,
        _format_capability_hints_header=lambda cwd, task_context="": "",
        format_scars_for_launch=lambda cwd, **kwargs: "",
        _load_verified_capsule_injection=lambda **kwargs: "",
        _enrich_brief_with_rsi=lambda **kwargs: kwargs["brief_text"],
        _enforce_gh_issue_binding=lambda **kwargs: None,
        _enforce_peer_swarm_fairness=lambda **kwargs: None,
    )


def _parse_launch_argv(argv: list[str], ob: Any) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fractalpus-bus")
    subparsers = parser.add_subparsers(dest="command")
    launch_cli.register_launch_commands(subparsers, org_bus_mod=ob)
    return parser.parse_args(argv)


@pytest.mark.parametrize("issue_flag", ["--issue", "--standalone-issue"])
def test_launch_sniper_issue_without_epic_sets_epic_and_raw_issue(
    tmp_path: pathlib.Path,
    issue_flag: str,
) -> None:
    target_file = tmp_path / "sample.py"
    target_file.write_text("x = 1\n", encoding="utf-8")
    brief_file = tmp_path / "brief.md"
    brief_file.write_text("# Sniper Brief\nFix bug.\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    ob = _make_stub_ob(out_dir)

    args = _parse_launch_argv(
        [
            "launch-sniper",
            "--slot",
            "sniper_5577",
            "--title",
            "Fix ergonomics",
            "--brief-file",
            str(brief_file),
            issue_flag,
            "5577",
            "--sniper-file",
            "sample.py",
            "--no-worktree",
            "--repo-root",
            str(tmp_path),
            "--output-dir",
            str(out_dir),
        ],
        ob,
    )

    lf_real = single_prepare._lf()
    with (
        patch.object(lf_real, "_resolve_lane_worktree_pool", return_value=None),
        patch.object(lf_real, "_enforce_prelaunch_disk_guard", return_value=(True, {})),
        patch.object(lf_real, "_provision_sniper_worktree", return_value=None),
        patch.object(lf_real, "_route_launch_model", return_value=("gemini-4-neon-medium", {})),
    ):
        ctx = single_prepare.prepare_launch_one_context(args, ob=ob)

    assert "exit_code" not in ctx
    assert ctx["epic_val"] == "5577"
    assert ctx["raw_issue"] == "5577"
    assert ctx["is_sniper"] is True


@pytest.mark.parametrize(
    ("extra_argv", "expected_substring"),
    [
        (["--level", "L2", "--title", "My Task"], "Missing --slot"),
        (["--level", "L2", "--slot", "l2_task"], "Missing --title"),
        (["--level", "L2", "--slot", "l2_task", "--title", "My Task"], "Missing brief input"),
        (
            ["--level", "L2", "--slot", "l2_task", "--title", "My Task", "--allow-l0-model"],
            "Invalid --allow-l0-model",
        ),
        (
            ["--level", "L2", "--slot", "l2_task", "--title", "My Task", "--goal", "ship it"],
            "Invalid --goal",
        ),
    ],
)
def test_launch_one_crisp_actionable_errors(
    tmp_path: pathlib.Path,
    extra_argv: list[str],
    expected_substring: str,
) -> None:
    out_dir = tmp_path / "out"
    ob = _make_stub_ob(out_dir)
    argv = ["launch-one", "--repo-root", str(tmp_path), "--output-dir", str(out_dir), *extra_argv]
    if "--allow-l0-model" in extra_argv or "--goal" in extra_argv:
        brief_file = tmp_path / "brief.md"
        brief_file.write_text("Brief body\n", encoding="utf-8")
        argv.extend(["--brief-file", str(brief_file)])

    args = _parse_launch_argv(argv, ob)
    lf_real = single_prepare._lf()
    with (
        patch.object(lf_real, "_resolve_lane_worktree_pool", return_value=None),
        patch.object(lf_real, "_enforce_prelaunch_disk_guard", return_value=(True, {})),
        pytest.raises(ValueError) as exc_info,
    ):
        single_prepare.prepare_launch_one_context(args, ob=ob)

    msg = str(exc_info.value)
    assert expected_substring in msg
    assert "\n" not in msg


# ---------------------------------------------------------------------------
# 4. Sidebar title guard
# ---------------------------------------------------------------------------


def test_sidebar_title_guard_collapses_duplicate_prefixes() -> None:
    assert sanitize_conversation_title("[L2][builder] [L2][builder] Fix auth") == "[L2][builder] Fix auth"
    assert (
        format_sidebar_title("[L2][builder] [L2][builder] Fix auth", level="L2", role="builder")
        == "[L2][builder] Fix auth"
    )


def test_sidebar_title_guard_strips_leaked_slot_prefixes() -> None:
    assert sanitize_conversation_title("v570_l1_ux_onboarding_overhau_5573: UX Overhaul") == "UX Overhaul"
    assert sanitize_conversation_title("slot=l2_ux4_5577 - Agent Ergonomics") == "Agent Ergonomics"


def test_sidebar_title_guard_humanizes_raw_slot_slugs() -> None:
    humanized = sanitize_conversation_title("v570_l1_ux_onboarding_overhaul_5573")
    assert "UX Onboarding Overhaul (#5573)" in humanized
    assert "_" not in humanized


def test_sidebar_title_guard_preserves_normal_human_titles() -> None:
    normal = "Fix OAuth2 callback & retry #123"
    assert sanitize_conversation_title(normal) == normal
    assert format_sidebar_title(normal, prepend_level=False) == normal


# ---------------------------------------------------------------------------
# 5. Clean-room dogfood crucible
# ---------------------------------------------------------------------------


def test_dogfood_clean_room_scope_live() -> None:
    proc = subprocess.run(
        [sys.executable, str(DOGFOOD_SCRIPT), "--scope", "clean-room", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"clean-room failed: stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    names = {c["name"] for c in payload["checks"]}
    assert {"greenfield_clean_room", "brownfield_clean_room"} <= names


def test_dogfood_ergonomics_scope_live() -> None:
    proc = subprocess.run(
        [sys.executable, str(DOGFOOD_SCRIPT), "--scope", "ergonomics", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"ergonomics failed: stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    names = {c["name"] for c in payload["checks"]}
    assert "agent_ergonomics" in names


def test_dogfood_check_readme_dual_surface_clean_and_broken(tmp_path: pathlib.Path) -> None:
    dogfood = _load_dogfood_module()

    clean_readme = tmp_path / "README_clean.md"
    clean_readme.write_text(
        "# Fractalpus\n\n"
        "Run `/init` to get started.\n\n"
        "```text\n"
        "Short prompt line well under 86 columns.\n"
        "```\n",
        encoding="utf-8",
    )
    clean_res = dogfood.check_readme_dual_surface(REPO_ROOT, readme_path=clean_readme)
    assert clean_res["name"] == "readme_dual_surface"
    assert clean_res["ok"] is True

    broken_link_readme = tmp_path / "README_broken_link.md"
    broken_link_readme.write_text(
        "# Fractalpus\n\nUse [init](slashCommand;init) here.\n",
        encoding="utf-8",
    )
    link_res = dogfood.check_readme_dual_surface(REPO_ROOT, readme_path=broken_link_readme)
    assert link_res["ok"] is False
    assert "slashCommand" in link_res["detail"]

    long_prompt_readme = tmp_path / "README_long_prompt.md"
    long_prompt_readme.write_text(
        "# Fractalpus\n\n```text\n" + ("x" * 95) + "\n```\n",
        encoding="utf-8",
    )
    long_res = dogfood.check_readme_dual_surface(REPO_ROOT, readme_path=long_prompt_readme)
    assert long_res["ok"] is False
    assert "86" in long_res["detail"]


def test_dogfood_check_pp_auto_invoke_well_formed() -> None:
    dogfood = _load_dogfood_module()
    assert callable(dogfood.check_pp_auto_invoke)
    res = dogfood.check_pp_auto_invoke(REPO_ROOT)
    assert isinstance(res, dict)
    assert res.get("name") == "pp_auto_invoke"
    assert isinstance(res.get("ok"), bool)
    assert isinstance(res.get("detail"), str) and res["detail"].strip() != ""
