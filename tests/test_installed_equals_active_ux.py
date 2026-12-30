"""Behavioral tests for #4546: Installed=Active profile activation, one-screen plain-English
boot dashboard, auto-memory ingestion on retire/closeout, and human-first L0 communication.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.bus.retire_cells.outcome_hooks import (
    _emit_retire_ss31_reopen_witness_hooks,
)
from fractalpus.commands.init_autonomy_picker import (
    apply_autonomy_selection,
    resolve_autonomy_selection,
)
from fractalpus.onboarding_cells.boot_dashboard import (
    collect_boot_dashboard_state,
    render_boot_dashboard,
)
from fractalpus.onboarding_cells.profile_activation import (
    activate_profile_capabilities,
    run_non_destructive_capability_migration,
)
from fractalpus.reopen_radar import ReopenRadarRegistry, auto_ingest_closeout_memory

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_session_start_module() -> Any:
    path = REPO_ROOT / "hooks" / "session_start.py"
    spec = importlib.util.spec_from_file_location("hooks_session_start_4546", str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks_session_start_4546"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Deliverable 1: Profile means real activation & non-destructive upgrade adoption
# ---------------------------------------------------------------------------


def test_balanced_high_ultra_aggro_activate_full_capability_bundles(tmp_path: Path) -> None:
    user_cfg = tmp_path / "user_cfg.json"

    bal = apply_autonomy_selection({}, resolve_autonomy_selection("balanced"), user_config_path=user_cfg)
    assert bal["adhoc_interceptor"]["mode"] == "advisory"
    assert bal["smartscripts"]["adhoc_interceptor"]["mode"] == "advisory"
    assert bal["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert bal["native_hooks"]["enabled"] is True
    assert bal["auto_upgrade"]["enabled"] is False  # opted-in per consent switchboard
    assert bal["auto_upgrade"]["verify_canary"] is True
    assert bal["auto_upgrade"]["rollback_on_failure"] is True

    for profile in ("high", "ultra-aggro"):
        cfg = apply_autonomy_selection({}, resolve_autonomy_selection(profile), user_config_path=user_cfg)
        assert cfg["adhoc_interceptor"]["mode"] == "enforce"
        assert cfg["smartscripts"]["adhoc_interceptor"]["mode"] == "enforce"
        assert cfg["smartscripts"]["worktree_sharing"]["enabled"] is True
        assert cfg["native_hooks"]["enabled"] is True
        assert cfg["auto_upgrade"]["enabled"] is True
        assert cfg["auto_upgrade"]["verify_canary"] is True
        assert cfg["auto_upgrade"]["rollback_on_failure"] is True


def test_profile_activation_respects_explicit_user_deny_opt_out(tmp_path: Path) -> None:
    user_cfg = tmp_path / "user_cfg.json"
    user_cfg.write_text(
        json.dumps(
            {
                "consent_onboarding": {
                    "auto_upgrade_decided": True,
                    "auto_upgrade_enabled": False,
                    "decisions": {
                        "native_blood_hooks": {"state": "declined"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = apply_autonomy_selection(
        {"user_opt_outs": {"adhoc_interceptor": "deny"}},
        resolve_autonomy_selection("ultra-aggro"),
        user_config_path=user_cfg,
    )
    assert cfg["auto_upgrade"]["enabled"] is False
    assert cfg.get("native_hooks", {}).get("enabled") is not True


def test_non_destructive_upgrade_migration_from_v562_legacy_snapshot(tmp_path: Path) -> None:
    repo = tmp_path / "downstream_v562"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user_cfg.json"
    legacy_cfg = {
        "autonomy_profile": "ultra-aggro",
        "adhoc_interceptor": {"mode": "off"},
        "auto_upgrade": {"enabled": False, "channel": "latest"},
        "custom_user_key": "preserve-me",
    }
    (ops / "fractalpus.json").write_text(json.dumps(legacy_cfg), encoding="utf-8")

    # Dry-run previews without writing
    dry = run_non_destructive_capability_migration(repo, dry_run=True, user_config_path=user_cfg)
    assert dry["ok"] is True
    assert dry["changed"] is True
    assert len(dry["activated"]) >= 3
    assert "[dry-run]" in dry["summary"]
    assert json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))["adhoc_interceptor"]["mode"] == "off"

    # Real run activates dormant flagship features non-destructively
    live = run_non_destructive_capability_migration(repo, dry_run=False, user_config_path=user_cfg)
    assert live["ok"] is True
    assert live["changed"] is True
    migrated = json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))
    assert migrated["custom_user_key"] == "preserve-me"
    assert migrated["adhoc_interceptor"]["mode"] == "enforce"
    assert migrated["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert migrated["native_hooks"]["enabled"] is True
    assert migrated["auto_upgrade"]["enabled"] is True
    assert migrated["auto_upgrade"]["verify_canary"] is True
    assert migrated["auto_upgrade"]["rollback_on_failure"] is True
    assert "Profile capabilities activated (ultra-aggro):" in live["summary"]

    # Second run is idempotent (no further changes)
    again = run_non_destructive_capability_migration(repo, dry_run=False, user_config_path=user_cfg)
    assert again["changed"] is False


def test_activate_profile_capabilities_balanced_shows_opt_in_hint(tmp_path: Path) -> None:
    repo = tmp_path / "balanced_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user_cfg.json"
    (ops / "fractalpus.json").write_text(
        json.dumps({"autonomy_profile": "balanced", "adhoc_interceptor": {"mode": "off"}}),
        encoding="utf-8",
    )

    rep = run_non_destructive_capability_migration(repo, dry_run=False, user_config_path=user_cfg)
    assert rep["changed"] is True
    assert any(item["capability"] == "auto_upgrade" for item in rep["needs_opt_in"])
    assert "fractalpus upgrade --auto-upgrade" in rep["summary"]

    updated, _ = activate_profile_capabilities({"autonomy_profile": "balanced"}, user_config_path=user_cfg)
    assert updated["adhoc_interceptor"]["mode"] == "advisory"
    assert updated["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert updated["native_hooks"]["enabled"] is True


# ---------------------------------------------------------------------------
# Deliverable 2: One-screen plain-English boot dashboard (<50ms, SessionStart + status)
# ---------------------------------------------------------------------------


def test_boot_dashboard_renders_five_plain_english_lines_with_fixes(tmp_path: Path) -> None:
    repo = tmp_path / "dash_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user_cfg.json"
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "autonomy_profile": "balanced",
                "native_hooks": {"enabled": True},
                "smartscripts": {"worktree_sharing": {"enabled": True}},
                "ghost_hands": {"enabled": True},
                "auto_upgrade": {"enabled": False},
                "autopilot": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    state = collect_boot_dashboard_state(repo, user_config_path=user_cfg)
    rendered = render_boot_dashboard(repo, user_config_path=user_cfg)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0, f"Boot dashboard too slow: {elapsed_ms:.1f}ms"
    lines = rendered.splitlines()
    assert len(lines) == 5
    assert "Fractalpus Health Strip (profile: balanced)" in lines[0]
    assert "Native Hooks" in state["active"]
    assert "SmartScripts" in state["active"]
    assert "Ghost Hands" in state["active"]
    dormant_names = {d["name"] for d in state["dormant"]}
    assert {"Auto-Upgrade", "Autopilot", "Memory"}.issubset(dormant_names)
    assert "Fix" in lines[3]
    assert "fractalpus upgrade --auto-upgrade" in rendered


def test_session_start_surfaces_boot_dashboard_fast(tmp_path: Path) -> None:
    repo = tmp_path / "ss_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "autonomy_profile": "ultra-aggro",
                "native_hooks": {"enabled": True},
                "smartscripts": {"worktree_sharing": {"enabled": True}},
                "auto_upgrade": {"enabled": True},
                "ghost_hands": {"enabled": True},
                "autopilot": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )

    ss_mod = _load_session_start_module()
    t0 = time.perf_counter()
    strip = ss_mod.build_boot_dashboard_strip(repo)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0
    assert len(strip.splitlines()) == 5
    assert "Fractalpus Health Strip (profile: ultra-aggro)" in strip


def test_fractalpus_status_cli_prints_boot_dashboard_strip(
    tmp_path: Path,
    capsys: Any,
) -> None:
    from scripts import fractalpus_cli

    repo = tmp_path / "status_cli_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "autonomy_profile": "balanced",
                "native_hooks": {"enabled": True},
                "smartscripts": {"worktree_sharing": {"enabled": True}},
                "ghost_hands": {"enabled": True},
                "auto_upgrade": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )

    rc = fractalpus_cli.main(["status", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Fractalpus Health Strip (profile: balanced)" in out
    assert "Native Hooks" in out
    assert "SmartScripts" in out
    assert "fractalpus upgrade --auto-upgrade" in out


# ---------------------------------------------------------------------------
# Deliverable 3: Auto-populate reopen-radar & .ops/ epistemic memory on retire/closeout
# ---------------------------------------------------------------------------


def test_auto_ingest_closeout_memory_populates_all_three_stores(tmp_path: Path) -> None:
    repo = tmp_path / "mem_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    deliverable = repo / "deliverable.md"
    deliverable.write_text(
        "# Shipped Unified Profile Activation\n\n"
        "- Held finding: verify downstream Windows junction fallback on next wave.\n"
        "- Falsified hypothesis: assuming ultra-aggro auto-enabled adhoc guard.\n",
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    res = auto_ingest_closeout_memory(
        repo_root=repo,
        ops_dir=ops,
        cid="cid-shift-4546",
        done_data={
            "pr_number": 4555,
            "candidate_sha": "abc1234",
            "merged": True,
            "summary": "Shipped Installed=Active UX pack",
            "deliverable_path": str(deliverable),
        },
        five_state="VERIFIED_PASS",
        task_family="onboarding_ux",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0  # generous CI headroom while staying lightweight
    assert res["ok"] is True
    assert res["epistemic_memory_appended"] is True
    assert res["graveyard_appended"] >= 1
    assert res["reopen_radar_registered"] >= 1

    # Verify all three .ops/ memory stores are populated (not total=0!)
    ep_file = ops / "epistemic_memory" / "closeout_events.jsonl"
    assert ep_file.is_file()
    ep_rows = [json.loads(ln) for ln in ep_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(ep_rows) == 1
    assert ep_rows[0]["pr_number"] == 4555

    gy_file = ops / "graveyard.jsonl"
    assert gy_file.is_file()
    gy_rows = [json.loads(ln) for ln in gy_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(gy_rows) >= 1

    reg = ReopenRadarRegistry(repo_root=repo)
    assert len(reg.list_all()) >= 1

    # Boot dashboard now detects Memory as ON!
    dash = collect_boot_dashboard_state(repo, user_config_path=tmp_path / "u.json")
    assert "Memory" in dash["active"]
    assert dash["memory_counts"]["total"] >= 3


def test_retire_outcome_hook_auto_ingests_merged_pr_without_explicit_candidates(tmp_path: Path) -> None:
    repo = tmp_path / "retire_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    summary = _emit_retire_ss31_reopen_witness_hooks(
        target_ops=ops,
        repo_root=repo,
        cid="12345678-aaaa-bbbb-cccc-1234567890ab",
        five_state="VERIFIED_PASS",
        task_family="ux",
        card={"slot": "w8-l1-4546", "title": "Merged UX wave"},
        ctx={"pr_number": 4560, "merged": True},
        evidence={"pr_number": 4560, "candidate_sha": "deadbeef", "merged": True, "verified_pass": True},
    )
    assert summary["auto_memory_ingest"]["epistemic_memory_appended"] is True
    assert summary["auto_memory_ingest"]["graveyard_appended"] >= 1
    assert summary["reopen_radar_registered"] >= 1
    reg = ReopenRadarRegistry(repo_root=repo)
    assert reg.get("closeout-pr-4560") is not None


# ---------------------------------------------------------------------------
# Deliverable 4: Human-first communication default at L0
# ---------------------------------------------------------------------------


def test_l0_pcp_mandates_human_first_plain_english_communication() -> None:
    l0_text = (REPO_ROOT / "pcp" / "levels" / "l0.md").read_text(encoding="utf-8")
    assert "Human-First Communication" in l0_text
    assert "plain-English" in l0_text
    assert "Goose" in l0_text
    assert "internal agent-to-agent bus" in l0_text
