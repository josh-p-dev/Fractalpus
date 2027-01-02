"""Tests for SS-REAL-3 (#9963): daily-driver SmartScripts in PCP roles and sniper briefs."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pcp_engine

from fractalpus.bus.launch_cells.context_binding import _bind_pre_dispatch_context
from fractalpus.bus.sniper_launch import (
    DEFAULT_SMARTSCRIPT_HEADER,
    build_sniper_smartscript_defaults,
    inject_sniper_smartscript_defaults,
    resolve_daily_driver_smartscripts,
)

_WINDOWS_DRIVE_RE = re.compile(r"[A-Za-z]:" + r"\\")
_UNIX_HOME_TOKENS = ("/" + "Users/", "/" + "home/")
_REPO_HARDCODE_TOKENS = ("josh" + "-p-dev", "Fractalpus" + "-wt-")


def _render_role(role: str) -> dict[str, object]:
    return pcp_engine.render_pcp(
        card={
            "level": "L3",
            "role": role,
            "slot": f"ss-real3-{role}",
            "parent_cid": "parent-000",
            "brief": "Execute slice.",
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
    )


def test_pcp_builder_defaults_to_pre_pr_verify() -> None:
    rendered = _render_role("builder")
    txt = str(rendered["text"])
    assert rendered["truncated"] is False
    assert int(rendered["chars"]) < pcp_engine.MAX_PCP_CHARS
    assert "fractalpus smartscripts run pre-pr-verify" in txt
    assert "only on SmartScript tool error" in txt


def test_pcp_chief_of_staff_defaults_to_ops_smartscripts() -> None:
    rendered = _render_role("chief_of_staff")
    txt = str(rendered["text"])
    assert rendered["truncated"] is False
    assert int(rendered["chars"]) < pcp_engine.MAX_PCP_CHARS
    assert "fractalpus smartscripts run merge-closeout" in txt
    assert "fractalpus smartscripts run ci-unblock" in txt
    assert "fractalpus smartscripts run release-verify-upgrade" in txt


def test_pcp_architect_defaults_to_issue_and_link() -> None:
    rendered = _render_role("architect")
    txt = str(rendered["text"])
    assert rendered["truncated"] is False
    assert int(rendered["chars"]) < pcp_engine.MAX_PCP_CHARS
    assert "fractalpus smartscripts run issue-and-link" in txt


def test_sniper_launch_defaults_are_concise_and_role_scoped() -> None:
    assert resolve_daily_driver_smartscripts("builder") == ("pre-pr-verify",)
    assert resolve_daily_driver_smartscripts("chief-of-staff") == (
        "merge-closeout",
        "ci-unblock",
        "release-verify-upgrade",
    )
    assert resolve_daily_driver_smartscripts("architect") == ("issue-and-link",)
    assert resolve_daily_driver_smartscripts("unknown_role") == ("pre-pr-verify",)

    for role in ("builder", "chief_of_staff", "architect", "unknown_role"):
        block = build_sniper_smartscript_defaults(role)
        assert block.startswith(DEFAULT_SMARTSCRIPT_HEADER)
        assert len(block) < 320, f"{role} block too long: {len(block)}"
        for skill in resolve_daily_driver_smartscripts(role):
            assert f"fractalpus smartscripts run {skill}" in block


def test_sniper_launch_injection_is_idempotent_and_preserves_slash_command() -> None:
    base_brief = "# Sniper Mission\n\nImplement the change."
    once = inject_sniper_smartscript_defaults(base_brief, role="builder")
    twice = inject_sniper_smartscript_defaults(once, role="builder")
    assert once.startswith(DEFAULT_SMARTSCRIPT_HEADER)
    assert "fractalpus smartscripts run pre-pr-verify" in once
    assert base_brief in once
    assert twice == once

    goal_brief = "/goal Ship the fix\n\nDetails here."
    injected_goal = inject_sniper_smartscript_defaults(goal_brief, role="builder")
    assert injected_goal.splitlines()[0] == "/goal Ship the fix"
    assert DEFAULT_SMARTSCRIPT_HEADER in injected_goal
    assert "Details here." in injected_goal

    already_wired = "Run `fractalpus smartscripts run issue-and-link` first."
    assert inject_sniper_smartscript_defaults(already_wired, role="architect") == already_wired

    assert inject_sniper_smartscript_defaults("", role="builder") == build_sniper_smartscript_defaults(
        "builder"
    )


def test_context_binding_emits_role_scoped_daily_driver_smartscripts_idempotently(
    tmp_path: Path,
) -> None:
    base_brief = "/goal Wire sniper launch defaults\n\n# Mission\n\nImplement the slice."
    bound_once, meta_once, _, _ = _bind_pre_dispatch_context(
        object(),
        prompt_text=base_brief,
        slot="ss-real3-bind-test",
        level="L3",
        role="chief_of_staff",
        norm_bus_lvl="l3",
        task_family="ops",
        tags=["ops"],
        title="Verify daily-driver binding",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=None,
        dry_run=True,
    )
    assert bound_once.splitlines()[0] == "/goal Wire sniper launch defaults"
    assert DEFAULT_SMARTSCRIPT_HEADER in bound_once
    assert "fractalpus smartscripts run merge-closeout" in bound_once
    assert "fractalpus smartscripts run ci-unblock" in bound_once
    assert "fractalpus smartscripts run release-verify-upgrade" in bound_once
    assert meta_once["daily_driver_smartscripts"] == [
        "merge-closeout",
        "ci-unblock",
        "release-verify-upgrade",
    ]
    assert meta_once["daily_driver_smartscripts_injected"] is True

    bound_twice, meta_twice, _, _ = _bind_pre_dispatch_context(
        object(),
        prompt_text=bound_once,
        slot="ss-real3-bind-test",
        level="L3",
        role="chief_of_staff",
        norm_bus_lvl="l3",
        task_family="ops",
        tags=["ops"],
        title="Verify daily-driver binding",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=None,
        dry_run=True,
    )
    assert bound_twice.count(DEFAULT_SMARTSCRIPT_HEADER) == 1
    assert meta_twice["daily_driver_smartscripts_injected"] is False


def test_updated_pcp_roles_and_sniper_defaults_are_bucket_a_clean() -> None:
    targets = (
        REPO_ROOT / "pcp" / "roles" / "builder.md",
        REPO_ROOT / "pcp" / "roles" / "chief_of_staff.md",
        REPO_ROOT / "pcp" / "roles" / "architect.md",
        REPO_ROOT / "fractalpus" / "bus" / "sniper_launch.py",
        REPO_ROOT / "fractalpus" / "bus" / "launch_cells" / "context_binding.py",
    )
    for path in targets:
        content = path.read_text(encoding="utf-8")
        assert _WINDOWS_DRIVE_RE.search(content) is None, f"Windows path leak in {path.name}"
        for tok in _UNIX_HOME_TOKENS:
            assert tok not in content, f"Home path leak ({tok}) in {path.name}"
        for tok in _REPO_HARDCODE_TOKENS:
            assert tok not in content, f"Repo-specific string ({tok}) in {path.name}"
