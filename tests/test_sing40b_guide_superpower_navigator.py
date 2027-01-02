"""Tests for SING-40B #9996: /guide Superpower Navigator Live Action Engine."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.capability_discovery import build_surface_catalog
from fractalpus.capability_discovery_cells.guide_navigator import (
    build_guide_recommendations,
    humanize_summary,
    is_internal_plumbing,
    verify_launch_command,
)
from fractalpus.capability_discovery_cells.surface_catalog import (
    build_recommended_untapped,
)

_SAMPLE_SKILLS = [
    {"name": "guide", "description": "Inspect your repo and recommend the best next workflow."},
    {"name": "plan", "description": "Build a roadmap (L0 -> L1 -> L2) Mode A."},
    {"name": "megaswarm", "description": "Run parallel teams with disjoint ownership."},
    {"name": "anti-monkey-paw", "description": "Red-team code for silent fallbacks."},
    {"name": "brainstorm", "description": "Divergent brainstorming with S0 Blood checks."},
    {"name": "ship", "description": "Verify, PR, CI, and merge cleanly."},
    {"name": "ghost-hands", "description": "Automate desktop apps and browsers safely."},
    {"name": "bus", "description": "Internal plumbing message bus."},
    {"name": "pcp-hook", "description": "Internal hook dispatcher."},
    {"name": "l0", "description": "Executive orchestrator L0 -> L1."},
    {"name": "l1", "description": "Domain coordinator."},
]

_SAMPLE_SMARTSCRIPTS = [
    "pre-pr-verify",
    "py-test",
    "py-lint",
    "pulse",
    "heartbeat-worker",
    "prior-art-gate",
    "fleet_recompile_guard",
]

_SAMPLE_CLI_COMMANDS = [
    "doctor",
    "status",
    "discover",
    "quickstart",
    "bus",
    "heartbeat",
    "pcp-hook",
    "shelfware-gate",
    "orphan-sweep",
    "supervisor-daemon",
]


def test_internal_plumbing_is_excluded() -> None:
    for blocked in (
        "bus",
        "heartbeat",
        "pcp-hook",
        "l0",
        "l1",
        "l2",
        "l3",
        "prior-art-gate",
        "shelfware-gate",
        "orphan-sweep",
        "supervisor-daemon",
        "fleet_recompile_guard",
        "heartbeat-worker",
    ):
        assert is_internal_plumbing(blocked) is True, f"Expected plumbing exclusion for {blocked}"

    assert is_internal_plumbing("custom-tool", "Internal plumbing helper for tests") is True

    for user_facing in ("guide", "plan", "megaswarm", "ship", "doctor", "pre-pr-verify", "py-test"):
        assert is_internal_plumbing(user_facing) is False, f"Unexpected exclusion for {user_facing}"


def test_verify_launch_command_fail_closed() -> None:
    skills = {"guide", "megaswarm"}
    smartscripts = {"pre-pr-verify", "py-test"}
    cli_cmds = {"doctor", "status"}

    assert verify_launch_command(
        "[guide](slashCommand;guide)",
        surface="skill",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert not verify_launch_command(
        "[ghost](slashCommand;ghost)",
        surface="skill",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert verify_launch_command(
        "fractalpus smartscripts run pre-pr-verify",
        surface="smartscript",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert not verify_launch_command(
        "fractalpus smartscripts run nonexistent-pack",
        surface="smartscript",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert verify_launch_command(
        "fractalpus doctor",
        surface="cli",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert not verify_launch_command(
        "fractalpus imaginary-cmd",
        surface="cli",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )
    assert not verify_launch_command(
        "rm -rf /",
        surface="cli",
        skill_names=skills,
        smartscript_ids=smartscripts,
        cli_commands=cli_cmds,
    )


def test_humanize_summary_strips_jargon() -> None:
    raw = "Coordinate L0 -> L1 -> L2 Mode A with S0 Blood and MAST-tagged [swarm](slashCommand;swarm) (Fractalpus)"
    summary = humanize_summary("custom-workflow", raw, surface="skill", lang_label="python")
    assert "L0 ->" not in summary
    assert "Mode A" not in summary
    assert "S0 Blood" not in summary
    assert "MAST-tagged" not in summary
    assert "slashCommand;" not in summary
    assert summary.endswith(".")


def test_dynamic_scoring_respects_autonomy_profile_and_ledger() -> None:
    repo_ctx = {
        "languages": ["python"],
        "github_actions": True,
        "has_ops_config": True,
    }
    ledger = {
        "present": True,
        "total_events": 4,
        "invoked": ["brainstorm", "cli:discover"],
        "counts": {"brainstorm": 2, "cli:discover": 2},
    }

    careful_recs = build_recommended_untapped(
        repo_ctx,
        skills=_SAMPLE_SKILLS,
        prompt_presets=[],
        ledger=ledger,
        smartscripts=_SAMPLE_SMARTSCRIPTS,
        cli_commands=_SAMPLE_CLI_COMMANDS,
        skill_prefs={"skills": {"init-org": {"onboarded": True, "config": {"autonomy_profile": "careful"}}}},
    )
    high_recs = build_recommended_untapped(
        repo_ctx,
        skills=_SAMPLE_SKILLS,
        prompt_presets=[],
        ledger=ledger,
        smartscripts=_SAMPLE_SMARTSCRIPTS,
        cli_commands=_SAMPLE_CLI_COMMANDS,
        skill_prefs={
            "skills": {
                "init-org": {
                    "onboarded": True,
                    "config": {
                        "autonomy_profile": "ultra-aggro",
                        "enabled_features": ["ghost_hands"],
                    },
                }
            }
        },
    )

    careful_ids = [r["id"] for r in careful_recs]
    high_ids = [r["id"] for r in high_recs]

    # Already invoked capabilities must be excluded
    assert "brainstorm" not in careful_ids
    assert "discover" not in careful_ids

    # Plumbing must never leak
    for recs in (careful_recs, high_recs):
        ids = {r["id"] for r in recs}
        assert not (ids & {"bus", "heartbeat", "pcp-hook", "l0", "l1", "prior-art-gate", "shelfware-gate", "orphan-sweep"})
        for r in recs:
            assert r["command_verified"] is True
            assert r["summary"]
            assert r["rank_rationale"]
            assert r["launch_command"]

    # Careful ranks planning/safety ahead of megaswarm; ultra-aggro ranks megaswarm/ship first
    assert careful_ids.index("anti-monkey-paw") < careful_ids.index("megaswarm")
    assert high_ids.index("megaswarm") < high_ids.index("plan")

    # Feature alignment boost shows up in rationale
    ghost = next(r for r in high_recs if r["id"] == "ghost-hands")
    assert "ghost hands" in ghost["rank_rationale"].lower()


def test_build_guide_recommendations_reads_ops_skill_prefs_file(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    prefs = {
        "schema_version": "1.0",
        "skills": {
            "init-org": {
                "onboarded": True,
                "config": {
                    "autonomy_profile": "high",
                    "enabled_features": ["release_train"],
                },
            }
        },
    }
    (ops_dir / "skill_prefs.json").write_text(json.dumps(prefs), encoding="utf-8")

    recs = build_guide_recommendations(
        {"languages": ["python"], "github_actions": True, "has_ops_config": True},
        skills=_SAMPLE_SKILLS,
        smartscripts=_SAMPLE_SMARTSCRIPTS,
        cli_commands=_SAMPLE_CLI_COMMANDS,
        ledger={"present": True, "total_events": 1, "invoked": ["guide"], "counts": {"guide": 1}},
        repo_root=tmp_path,
    )
    by_id = {r["id"]: r for r in recs}
    assert "guide" not in by_id
    assert "ship" in by_id
    assert "high autonomy profile" in by_id["ship"]["rank_rationale"].lower()
    assert "release train" in by_id["ship"]["rank_rationale"].lower()
    assert by_id["pre-pr-verify"]["command_verified"] is True
    assert by_id["pre-pr-verify"]["launch_command"] == "fractalpus smartscripts run pre-pr-verify"


def test_live_surface_catalog_end_to_end() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    catalog = build_surface_catalog(repo_root)
    recs = catalog["recommended_untapped"]
    assert recs, "Expected non-empty dynamically ranked recommendations"
    forbidden = {"bus", "heartbeat", "pcp-hook", "l0", "l1", "l2", "l3", "prior-art-gate", "shelfware-gate", "orphan-sweep"}
    for rec in recs:
        assert rec["command_verified"] is True
        assert rec["id"] not in forbidden
        assert rec["surface"] in {"skill", "smartscript", "cli"}
        assert rec["summary"]
        assert rec["rank_rationale"]
        assert rec["launch_command"]
    # Strictly sorted descending by score, then ascending by id
    keys = [(-float(r["score"]), str(r["id"])) for r in recs]
    assert keys == sorted(keys)
