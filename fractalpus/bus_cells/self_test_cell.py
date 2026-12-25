from __future__ import annotations

import json
import os
import pathlib
import tempfile

from ._shared import get_org_bus


def _run_self_test() -> int:
    ob = get_org_bus()
    _iso_keys = (
        "FRACTALPUS_USER_CONFIG",
        "HOME",
        "USERPROFILE",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
    )
    _saved_env = {k: os.environ.get(k) for k in _iso_keys}
    _iso_td = tempfile.TemporaryDirectory()
    try:
        _iso_root = pathlib.Path(_iso_td.name)
        _iso_user_cfg = _iso_root / "user_config.json"
        _iso_user_cfg.write_text("{}", encoding="utf-8")
        os.environ["FRACTALPUS_USER_CONFIG"] = str(_iso_user_cfg)
        os.environ["HOME"] = str(_iso_root)
        os.environ["USERPROFILE"] = str(_iso_root)
        for _k in (
            "FRACTALPUS_CONFIG",
            "FRACTALPUS_BANNED_MODELS",
            "FRACTALPUS_BANNED_MODELS_MODE",
            "FRACTALPUS_UNBAN_MODELS",
        ):
            os.environ.pop(_k, None)
        return ob._run_self_test_body()
    finally:
        for _k, _v in _saved_env.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        _iso_td.cleanup()


def _run_self_test_body() -> int:
    ob = get_org_bus()
    # 1. Model policy enforcement & level defaults (isolated from ambient .ops/fractalpus.json)
    with tempfile.TemporaryDirectory() as _model_td:
        _canonical_cwd = pathlib.Path(_model_td) / "canonical"
        _canonical_cwd.mkdir(parents=True)
        ob.validate_child_model("gemini-4-carbon-high", allow_l0=True, cwd=_canonical_cwd)
        ob.validate_child_model("gemini-4-neon-xhigh", allow_l0=True, cwd=_canonical_cwd)
        ob.validate_child_model("gemini-4-neon-high", allow_l0=True, cwd=_canonical_cwd)
        ob.validate_child_model("gemini-4-neon-high", cwd=_canonical_cwd)
        ob.validate_child_model("gemini-4-neon-medium", cwd=_canonical_cwd)
        ob.validate_child_model("gemini-helium-high", cwd=_canonical_cwd)
        ob.validate_child_model("gemini-helium-medium", cwd=_canonical_cwd)
        for bad in ("gemini-4-carbon-high", "gemini-4-neon-xhigh", "flash_lite", "claude-opus-4"):
            try:
                ob.validate_child_model(bad, cwd=_canonical_cwd)
                raise AssertionError(f"Expected child rejection for {bad}")
            except ValueError:
                pass
        for bad_l0 in ("flash_lite", "claude-opus-4"):
            try:
                ob.validate_child_model(bad_l0, allow_l0=True, cwd=_canonical_cwd)
                raise AssertionError(f"Expected L0 rejection for {bad_l0}")
            except ValueError:
                pass
    # 2. Project ID & default model resolution from legacy .ops/ORG_CONFIG.json + peer-swarm anti-hogging gate
    with tempfile.TemporaryDirectory() as td:
        empty_dir = pathlib.Path(td) / "empty"
        empty_dir.mkdir(parents=True)
        assert ob.resolve_default_model("L0", cwd=empty_dir) == "gemini-4-neon-high"
        assert ob.resolve_default_model("L1", cwd=empty_dir) == "gemini-helium-high"
        assert ob.resolve_default_model("L2", cwd=empty_dir) == "gemini-helium-medium"
        assert ob.resolve_default_model("L3", cwd=empty_dir) == "gemini-helium-medium"
        assert ob.resolve_default_model("worker", cwd=empty_dir) == "gemini-helium-low"
        peers = [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2, "relay_issue": 1}]
        starved = [{"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]}]
        try:
            ob.check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=starved)
            raise AssertionError("Expected anti-hogging rejection when peer has <2 first-class feature tickets")
        except ValueError as exc:
            assert "Anti-hogging gate blocked" in str(exc)
        healthy = starved + [
            {"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]},
            {"number": 40, "title": "Auth Refresh", "labels": [{"name": "owner:core-swarm"}, {"name": "feature"}]},
        ]
        ob.check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=healthy)
        try:
            ob.check_peer_swarm_fairness_from_issues(slot="l2_poach", level="L2", ticket_issue="11", peer_swarms=peers, open_issues=healthy)
            raise AssertionError("Expected anti-poaching rejection on owner:partner-swarm ticket")
        except ValueError as exc:
            assert "Refusing to poach peer-swarm ticket #11" in str(exc)
        root = pathlib.Path(td) / "proj"
        (root / ".ops").mkdir(parents=True)
        (root / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({"antigravity_project_id": "proj-uuid-test-123"}), encoding="utf-8"
        )
        old_env = os.environ.pop("ANTIGRAVITY_PROJECT_ID", None)
        try:
            assert ob.resolve_project_id("", cwd=root) == "proj-uuid-test-123"
            # 3. Handoff validator: accepts 3-move handoff, rejects 1-move handoff (Astra P2 #19!)
            hf = root / "SHIFT_HANDOFF.json"
            good_hf = {
                "schema_version": "1.0", "shift_id": "l1-core-shift-1", "role_level": "L1",
                "conversation_id": "cid-1", "parent_conversation_id": "cid-0",
                "handoff_utc": "2026-12-17T22:00:00Z", "trigger_level": "yellow",
                "trigger_reasons": ["phase_boundary"], "original_intent_verbatim": "Ship v1",
                "verified_receipts": [], "active_state": {}, "rejected_paths": [],
                "unresolved_tensions": ["Verify cache TTL"],
                "first_three_moves": ["Verify git status", "Run checkride", "Run Astra red-team"],
            }
            hf.write_text(json.dumps(good_hf), encoding="utf-8")
            assert ob.validate_json_packet(hf, "handoff") == [], ob.validate_json_packet(hf, "handoff")
            hf.write_text(json.dumps(dict(good_hf, first_three_moves=["Only one move"])), encoding="utf-8")
            assert len(ob.validate_json_packet(hf, "handoff")) >= 1

            # 4. DONE validator & stale-DONE guard (Astra P0 #2!)
            deliv = root / "out" / "deliverable.md"
            deliv.parent.mkdir(parents=True, exist_ok=True)
            deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
            dn = root / "out" / "DONE.json"
            # All-null DONE MUST fail!
            dn.write_text(json.dumps({"slot": None, "status": None, "conversation_id": None, "deliverable_path": None, "completed_utc": None}), encoding="utf-8")
            assert len(ob.validate_json_packet(dn, "done")) >= 4
            # Valid DONE for old cid-old MUST report STALE_DONE for replacement cid-new!
            dn.write_text(json.dumps({
                "slot": "l2_a", "status": "completed", "conversation_id": "cid-old",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            ok_old, st_old = ob._check_matching_done_sentinel(dn, expected_cid="cid-old", expected_slot="l2_a")
            ok_new, st_new = ob._check_matching_done_sentinel(dn, expected_cid="cid-new", expected_slot="l2_a")
            assert ok_old is True and st_old == "DONE"
            assert ok_new is False and st_new == "STALE_DONE"

            # 5. Auto-PCP shift card mint + lookup by conversation_id
            card, written = ob.pcp_engine.mint_shift_card(
                conversation_id="cid-auto-pcp",
                level="L1",
                role="coordinator",
                slot="l1_demo",
                parent_conversation_id="cid-l0",
                workspace_root=root,
                brief_file=str(root / "brief.md"),
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                custom_pins=["Verify auto-minted shift card"],
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            assert len(written) == 2 and (root / ".ops" / "shifts" / "cid-auto-pcp.json").is_file(), written
            resolved, src, _ = ob.pcp_engine.resolve_shift_card(conversation_id="cid-auto-pcp", cwd=root)
            assert src == "repo_ops_shift_index" and resolved["level"] == "L1" and resolved["custom_pins"] == ["Verify auto-minted shift card"]

            # 6. Mechanical GitHub Issue binding & DONE.json gh_issue_updated + PR/SHA gate
            (root / ".ops" / "ORG_CONFIG.json").write_text(
                json.dumps({"antigravity_project_id": "proj-uuid-test-123", "github_repo": "owner/repo"}),
                encoding="utf-8",
            )
            try:
                ob._enforce_gh_issue_binding(slot="l1_untracked", level="L1", epic_issue="", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L1 without GitHub issue on github.repo project")
            except ValueError:
                pass
            try:
                ob._enforce_gh_issue_binding(slot="l2_no_sub", level="L2", epic_issue="17", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L2 with --epic only and missing --issue")
            except ValueError:
                pass
            ob._enforce_gh_issue_binding(slot="l1_tracked", level="L1", epic_issue="17", ticket_issue="40", cwd=root)
            ob._enforce_gh_issue_binding(slot="l0_shift4", level="L0", epic_issue="", ticket_issue="", cwd=root)

            ob.pcp_engine.mint_shift_card(
                conversation_id="cid-gh-bound",
                level="L2",
                role="builder",
                slot="l2_gh",
                workspace_root=root,
                epic_issue="17",
                ticket_issue="40",
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            gh_errs = ob.validate_json_packet(dn, "done")
            assert any(e.startswith("missing_gh_issue_sync:") for e in gh_errs), gh_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
            }), encoding="utf-8")
            sha_errs = ob.validate_json_packet(dn, "done")
            assert any(e.startswith("missing_pr_sha_citation:") for e in sha_errs), sha_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
                "head_sha": "abc1234",
            }), encoding="utf-8")
            assert ob.validate_json_packet(dn, "done") == [], ob.validate_json_packet(dn, "done")
        finally:
            if old_env is not None:
                os.environ["ANTIGRAVITY_PROJECT_ID"] = old_env
    # 7. Disk-guard wiring & synthetic warn/block threshold assertions
    assert ob._disk_guard is not None, "fractalpus.disk_guard must be importable"
    _rec_target = ob._disk_guard.resolve_shared_cargo_target_dir()
    assert isinstance(_rec_target, dict) and _rec_target.get("path"), _rec_target
    assert _rec_target.get("env_var") == "CARGO_TARGET_DIR", _rec_target
    _dg_tmp = tempfile.gettempdir()
    _dg_ok = ob._disk_guard.check_disk_space(_dg_tmp, warn_gb=0.0, block_gb=0.0, env={})
    assert _dg_ok["status"] == "ok", _dg_ok
    _dg_warn = ob._disk_guard.check_disk_space(_dg_tmp, warn_gb=1e9, block_gb=0.0, env={})
    assert _dg_warn["status"] == "warn", _dg_warn
    _dg_block = ob._disk_guard.check_disk_space(_dg_tmp, warn_gb=1e9, block_gb=1e9, env={})
    assert _dg_block["status"] == "block", _dg_block
    _dg_bypass = ob._disk_guard.check_disk_space(
        _dg_tmp,
        warn_gb=1e9,
        block_gb=1e9,
        env={"FRACTALPUS_DISABLE_DISK_GUARD": "1"},
    )
    assert _dg_bypass["status"] == "warn" and _dg_bypass.get("bypassed") is True, _dg_bypass
    print("PASS: portable org_bus self-test verified (model policy, project_id lookup, strict handoff/DONE & stale-DONE guard, auto-PCP shift card).")
    return 0
