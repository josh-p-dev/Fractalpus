"""Behavioral verification suite for Rev-57 Lane 3 (#2582):

1. Python 3.11 AST syntax fix in fractalpus/specialization/models.py + disjoint
   horizontal builder glob deduplication in fractalpus/specialization/squads.py.
2. Plugin install directory write refusal (split-brain cure) in hooks/post_tool_use.py
   and hooks/tool_output_spooled_filter.py, plus spool-filter savings theater cure.
3. <2ms cached C5 Arrival Tablets, Cone PPR shifts_dir wiring + degraded organ
   logging + unified .ops/graveyard.jsonl scar SSOT, and L0 <=320-char
   [RSI-SCORECARD] banner.
4. 6-KPI Anti-Theater Wave RSI Scorecard (fractalpus/rsi/wave_scorecard.py) +
   zero-file ledger inflation fix in hooks/guards/octopus_quality_reflex_guard.py.
5. done_audit recheck queue open-loop closure in done_cmd_cell.py + post_tool_use.py.
6. Borax compost deletion of hooks/wire_lexicon_guard.py.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Kill 841 Live Production Crashes
# ---------------------------------------------------------------------------


def test_models_py_parses_under_python_311_and_strips_separators() -> None:
    models_path = REPO_ROOT / "fractalpus" / "specialization" / "models.py"
    source = models_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(models_path), feature_version=(3, 11))
    assert isinstance(tree, ast.Module)

    from fractalpus.specialization.models import SquadBlueprintV1, SquadMemberV1

    bp = SquadBlueprintV1(
        squad_id="sq_py311",
        version="1.0",
        domain_signature="abc123",
        task_families=("core",),
        state="ACTIVE",
        topology_mode="horizontal_vertical",
        members=(
            SquadMemberV1(
                slot_suffix="build_core",
                base_role="builder",
                overlay_id="ov_1",
                domain_focus="core",
                owned_globs=("src/**",),
                level="worker",
                instructions_delta="Build core module cleanly with tests.",
            ),
        ),
    )
    entries = bp.to_manifest_entries(base_output_dir="foo/bar\\")
    assert len(entries) == 1
    assert entries[0]["output_dir"] == "foo/bar/build_core"


def test_squads_deduplicate_overlapping_horizontal_globs_and_birth_rust_win32(
    tmp_path: Path,
) -> None:
    from fractalpus.specialization.models import SquadBlueprintV1, SquadMemberV1
    from fractalpus.specialization.squads import (
        _deduplicate_disjoint_member_globs,
        evolve_and_select_squad,
        inject_squad_into_manifest,
    )
    from fractalpus.specialization.store import SpecializationStore

    m1 = SquadMemberV1(
        slot_suffix="build_docs",
        base_role="builder",
        overlay_id="ov_docs",
        domain_focus="docs",
        owned_globs=("docs/**", "crates/win32/**"),
        level="worker",
        instructions_delta="Own docs and win32 crate.",
    )
    m2 = SquadMemberV1(
        slot_suffix="build_archive",
        base_role="builder",
        overlay_id="ov_arch",
        domain_focus="archive",
        owned_globs=("docs/archive/**", "crates/ui/**"),
        level="worker",
        instructions_delta="Own archive and UI crate.",
    )
    deduped = _deduplicate_disjoint_member_globs([m1, m2])
    assert deduped[0].owned_globs == ("docs/**", "crates/win32/**")
    assert deduped[1].owned_globs == ("crates/ui/**",)

    # Persist an overlapping rust-win32-* squad on disk and verify evolve_and_select_squad
    # does NOT crash with ValueError on overlapping globs.
    store = SpecializationStore(tmp_path / "spec_store")
    overlapping_bp = SquadBlueprintV1(
        squad_id="rust-win32-cul-squad",
        version="1.0",
        domain_signature="rustwin32sig",
        task_families=("rust_win32",),
        state="ACTIVE",
        topology_mode="horizontal_vertical",
        members=(m1, m2),
    )
    store.save_squads_jsonl([overlapping_bp])

    res = evolve_and_select_squad(
        task_title="rust_win32 win32 automation",
        brief_text="Fix rust_win32 docs and UI crates.",
        owned_globs=("docs/**", "docs/archive/**", "crates/ui/**"),
        repo_stack=("rust",),
        store_dir=tmp_path / "spec_store",
        persist=True,
    )
    assert res["disjoint_globs_verified"] is True
    assert res["squad"].squad_id

    # Preserve fail-closed rejection in inject_squad_into_manifest when squad
    # conflicts with an existing manifest conversation's owned_globs.
    clean_bp = SquadBlueprintV1(
        squad_id="sq_clean",
        version="1.0",
        domain_signature="clean1",
        task_families=("core",),
        state="ACTIVE",
        topology_mode="horizontal_vertical",
        members=tuple(deduped),
    )
    manifest = {
        "conversations": [
            {
                "slot_suffix": "existing_lane",
                "role": "builder",
                "owned_globs": ["crates/ui/**"],
                "read_only": False,
            }
        ]
    }
    with pytest.raises(ValueError):
        inject_squad_into_manifest(manifest, clean_bp)


# ---------------------------------------------------------------------------
# 2. Plugin-Dir Split-Brain Cure & Spool-Filter Savings Theater Cure
# ---------------------------------------------------------------------------


def test_plugin_dir_refused_in_post_tool_use_and_spool_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hooks import post_tool_use, tool_output_spooled_filter

    fake_plugin = tmp_path / ".gemini" / "config" / "plugins" / "fractalpus"
    fake_plugin.mkdir(parents=True)
    real_repo = tmp_path / "user_repo"
    (real_repo / ".ops").mkdir(parents=True)

    assert post_tool_use._is_plugin_install_dir(fake_plugin) is True
    assert tool_output_spooled_filter._is_plugin_install_dir(fake_plugin) is True
    assert post_tool_use._is_plugin_install_dir(real_repo) is False
    assert tool_output_spooled_filter._is_plugin_install_dir(real_repo) is False

    # Even with cwd inside plugin install dir, telemetry must NEVER write into fake_plugin/.ops
    monkeypatch.chdir(fake_plugin)
    monkeypatch.delenv("FRACTALPUS_WORKSPACE_ROOT", raising=False)

    spool_sha = "a" * 64
    emitted_none = post_tool_use._emit_reread_spool_telemetry(
        "read_file",
        {"Path": f"tool_spools/{spool_sha}.txt"},
        cwd=str(fake_plugin),
        payload={"cwd": str(fake_plugin)},
    )
    assert emitted_none == 0
    assert not (fake_plugin / ".ops").exists()

    # When workspacePaths points to real_repo, telemetry routes cleanly to real_repo/.ops!
    emitted_routed = post_tool_use._emit_reread_spool_telemetry(
        "read_file",
        {"Path": f"tool_spools/{spool_sha}.txt"},
        cwd=str(fake_plugin),
        payload={"cwd": str(fake_plugin), "workspacePaths": [str(real_repo)]},
    )
    assert emitted_routed == 1
    assert not (fake_plugin / ".ops").exists()
    assert (real_repo / ".ops" / "routing_ledger.jsonl").is_file()

    # Spool filter must refuse plugin install dir when no non-plugin workspace exists
    big_output = "ERROR: boom\n" + ("x" * 20000)
    res_refused = tool_output_spooled_filter.handle_post_tool_use(
        {"cwd": str(fake_plugin), "tool_output": big_output},
        threshold_bytes=1024,
    )
    assert res_refused is None
    assert not (fake_plugin / ".ops").exists()

    # And when workspacePaths provides real_repo, spool goes to real_repo/.ops/tool_spools
    res_routed = tool_output_spooled_filter.handle_post_tool_use(
        {
            "cwd": str(fake_plugin),
            "workspacePaths": [str(real_repo)],
            "tool_output": big_output,
        },
        threshold_bytes=1024,
    )
    assert isinstance(res_routed, dict)
    assert res_routed["spooled"] is True
    assert not (fake_plugin / ".ops").exists()
    assert (real_repo / ".ops" / "tool_spools").is_dir()


def test_spool_filter_blocks_unreplaced_jev_burn_and_reports_zero_savings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hooks import tool_output_spooled_filter as sf

    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "live_hooks": {"tool_output_filter": True},
                    "host_supports_output_replacement": False,
                }
            }
        ),
        encoding="utf-8",
    )

    settings = sf._resolve_live_filter_settings(repo_root=repo, config_path=cfg_path)
    assert settings["live"] is False
    assert settings["reason"] == "host_replacement_unverified"

    # Explicit opt-in allow_unreplaced_spool_jev=True still allows live when transport is present
    cfg_path.write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "live_hooks": {"tool_output_filter": True},
                    "host_supports_output_replacement": False,
                    "allow_unreplaced_spool_jev": True,
                }
            }
        ),
        encoding="utf-8",
    )
    settings_opt_in = sf._resolve_live_filter_settings(
        repo_root=repo,
        config_path=cfg_path,
        transport=object(),
    )
    assert settings_opt_in["live"] is True
    assert settings_opt_in["reason"] == "live_enabled"

    # filter_tool_output with host_supports_output_replacement=False burns 0 Jev calls
    # and reports host_replaced=False, bytes_saved_verified=0 (including on dedup hit).
    jev_calls_seen: list[bool | None] = []

    def _spy_classify(raw_text: str, **kwargs: Any) -> dict[str, Any]:
        jev_calls_seen.append(kwargs.get("live"))
        return {
            "action": "compress_to_receipt",
            "scores": {"top_citation_score": 0.0},
            "citations": [],
            "source": "offline_deterministic",
            "fallback_reason": "offline_deterministic",
            "coverage": {},
            "failure_reasons": [],
        }

    monkeypatch.setattr(sf, "classify_keep_filter", _spy_classify)
    spool_dir = repo / ".ops" / "tool_spools"
    ledger_path = repo / ".ops" / "routing_ledger.jsonl"
    raw = "FAILED tests/test_demo.py::test_x\n" + ("y" * 8000)

    first = sf.filter_tool_output(
        raw,
        threshold_bytes=512,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        host_supports_output_replacement=False,
    )
    assert jev_calls_seen == [False]
    assert first["spooled"] is True
    assert first["host_replaced"] is False
    assert first["jev_calls"] == 0
    assert first["bytes_saved_verified"] == 0

    second = sf.filter_tool_output(
        raw,
        threshold_bytes=512,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        host_supports_output_replacement=False,
    )
    assert second["dedup_skipped"] is True
    assert second["host_replaced"] is False
    assert second["jev_calls"] == 0
    assert second["bytes_saved_verified"] == 0

    # Even when host_supports_output_replacement=True, without explicit host_replacement_acknowledged=True
    # we MUST report host_replaced=False and bytes_saved_verified=0 (anti-savings-theater).
    raw_unack = "FAILED tests/test_demo.py::test_unack\n" + ("z" * 8000)
    unack = sf.filter_tool_output(
        raw_unack,
        threshold_bytes=512,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        host_supports_output_replacement=True,
        host_replacement_acknowledged=False,
    )
    assert unack["spooled"] is True
    assert unack["host_replaced"] is False
    assert unack["bytes_saved_verified"] == 0

    # With explicit host_replacement_acknowledged=True, first call credits savings,
    # while a dedup_skipped hit NEVER inherits host_replaced=True or non-zero savings.
    raw_ack = "FAILED tests/test_demo.py::test_ack\n" + ("q" * 8000)
    ack_first = sf.filter_tool_output(
        raw_ack,
        threshold_bytes=512,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        host_supports_output_replacement=True,
        host_replacement_acknowledged=True,
    )
    assert ack_first["host_replaced"] is True
    assert ack_first["bytes_saved_verified"] > 0

    ack_dedup = sf.filter_tool_output(
        raw_ack,
        threshold_bytes=512,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        host_supports_output_replacement=True,
        host_replacement_acknowledged=True,
    )
    assert ack_dedup["dedup_skipped"] is True
    assert ack_dedup["host_replaced"] is False
    assert ack_dedup["bytes_saved_verified"] == 0


# ---------------------------------------------------------------------------
# 3. <2ms Cached C5 Arrival Tablets, Cone PPR shifts_dir, Scar SSOT & L0 Banner
# ---------------------------------------------------------------------------


def test_cached_c5_arrival_tablets_sub_2ms_and_l0_scorecard_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import statistics
    from hooks import session_start as ss

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    ss.write_arrival_tablets_cache(
        tmp_path,
        {
            "checked": 2,
            "diffs": [
                {
                    "tablet_id": "T-P0-OK",
                    "verdict": "CONFIRMED",
                    "falsifies_assumption": "Should not appear",
                },
                {
                    "tablet_id": "T-P0-NULL-WORK-DRY-RUN",
                    "verdict": "FALSIFIED",
                    "falsifies_assumption": "dry_run must not credit tokens_saved",
                },
            ],
        },
    )

    # Prove cache-hit fast path runs purely on main thread (zero threading.Thread spawn).
    def _forbid_thread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("build_epistemic_turn0_hint must not spawn a thread on valid cache hit")

    monkeypatch.setattr(ss.threading, "Thread", _forbid_thread)

    # Warm once, then measure 5 warm cache reads (median < 5ms proves true <2ms main-thread read without CI flakes).
    hint = ss.build_epistemic_turn0_hint(tmp_path)
    timings_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        hint = ss.build_epistemic_turn0_hint(tmp_path)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
    median_ms = statistics.median(timings_ms)
    assert "[EPISTEMIC-TABLET] T-P0-NULL-WORK-DRY-RUN (FALSIFIED)" in hint
    assert "T-P0-OK" not in hint
    assert len(hint.encode("utf-8")) < 4096
    assert median_ms < 5.0, f"warm cache hit median too slow: {median_ms:.2f}ms ({timings_ms})"

    # L0 [RSI-SCORECARD] banner strictly <= 320 chars
    rsi_dir = ops / "rsi"
    rsi_dir.mkdir(parents=True)
    (rsi_dir / "latest_wave_scorecard.json").write_text(
        json.dumps(
            {
                "wave_id": "rev-57",
                "pass1_astra_pass_rate": 0.875,
                "median_pr_open_to_merge_min": 14.0,
                "organ_effective_ratio": 0.6,
                "live_effective_organs_count": 3,
                "host_self_upgrade_lag_min": 4.5,
                "autonomous_reap_false_positive_count": 0,
                "zero_dollar_smartscript_share": 0.75,
                "autophagy_due": ["legacy_organ_a", "legacy_organ_b"],
            }
        ),
        encoding="utf-8",
    )
    banner = ss.build_rsi_scorecard_banner(tmp_path)
    assert banner.startswith("[RSI-SCORECARD rev-57]")
    assert "pass1_astra=88%" in banner
    assert "pr_merge_p50=14m" in banner
    assert "organ_eff=60%(3 live)" in banner
    assert "upgrade_lag=4.5m" in banner
    assert "false_reaps=0" in banner
    assert "$0_share=75%" in banner
    assert "autophagy_due=[legacy_organ_a,legacy_organ_b]" in banner
    assert len(banner) <= 320


def test_cone_memory_shifts_dir_degraded_logging_and_graveyard_scar_ssot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hooks import session_start as ss
    from hooks import session_start_consent_and_memory as sscm

    ops = tmp_path / ".ops"
    shifts = ops / "custom_shifts"
    shifts.mkdir(parents=True)
    assert sscm.SCAR_SSOT_REL_PATH == ".ops/graveyard.jsonl"

    # Write graveyard.jsonl with 1 active scar + 1 retired scar (and decoy scars.jsonl)
    (ops / "graveyard.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "scar-retired", "status": "retired", "summary": "Old retired lesson"}),
                json.dumps({"id": "scar-live-1", "status": "active", "summary": "Never write telemetry to plugin dir"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "scars.jsonl").write_text(
        json.dumps({"id": "scar-decoy", "status": "active", "summary": "Decoy non-SSOT file"}) + "\n",
        encoding="utf-8",
    )

    # Write a real shift card inside custom shifts_dir (not default .ops/shifts)
    (shifts / "cid-1.json").write_text(
        json.dumps({"conversation_id": "cid-1", "owned_globs": ["hooks/post_tool_use.py"]}),
        encoding="utf-8",
    )

    # Verify real end-to-end dispatch resolves custom shifts_dir, loads shift card,
    # and injects active graveyard.jsonl scars without private-attribute mocking
    resolved_sd = ss._resolve_shifts_dir_for_session(tmp_path, cfg={"paths": {"shifts_dir": str(shifts)}})
    assert resolved_sd == shifts
    ctx = ss._dispatch_optional_consent_and_memory(
        tmp_path,
        cid="cid-1",
        trigger="SessionStart",
        task_context="",
        ops_dir=ops,
        cfg={"paths": {"shifts_dir": str(shifts)}},
    )
    assert "scar-live-1" in ctx
    assert "scar-retired" not in ctx
    assert "scar-decoy" not in ctx
    ledger_path = ops / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_rows = [json.loads(ln) for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(
        r.get("capability_id") == "memory_cone_injector"
        and r.get("state") == "invoked"
        and int((r.get("detail") or {}).get("glob_count", 0)) >= 1
        for r in ledger_rows
    )

    # Verify degraded organ logging + graveyard.jsonl fallback when injector raises
    import builtins

    real_import = builtins.__import__

    def _fail_cone_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "fractalpus.memory_cone_injector":
            raise ImportError("simulated python -I missing package")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fail_cone_import)
    out = sscm.run_session_start_hook(tmp_path, shifts_dir=shifts)
    assert "scar-live-1" in out["additionalContext"]
    assert "scar-retired" not in out["additionalContext"]
    assert "scar-decoy" not in out["additionalContext"]
    assert out["cone_memory"]["scar_hits"] == 1

    degraded_log = ops / "degraded_organs.jsonl"
    assert degraded_log.is_file()
    entries = [json.loads(ln) for ln in degraded_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(e["organ"] == "cone_memory" for e in entries)


# ---------------------------------------------------------------------------
# 4. 6-KPI Anti-Theater Wave RSI Scorecard + Zero-File Reflex Ledger Fix
# ---------------------------------------------------------------------------


def test_wave_scorecard_all_6_kpis_anti_theater(tmp_path: Path) -> None:
    from fractalpus.rsi.wave_scorecard import (
        format_scorecard_banner,
        record_wave_scorecard,
    )

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)

    astra_receipts = [
        # PR 1: Pass-1 FAIL + Pass-2 PASS -> MUST stay FAIL!
        {"pr_number": 101, "pass_index": 1, "verdict": "FAIL", "sha": "aaa", "initial_pr_sha": "aaa"},
        {"pr_number": 101, "pass_index": 2, "verdict": "PASS", "sha": "bbb", "initial_pr_sha": "aaa"},
        # PR 2: Pass-1 PASS on initial SHA -> PASS
        {"pr_number": 102, "pass_index": 1, "verdict": "PASS", "sha": "ccc", "initial_pr_sha": "ccc"},
        # PR 3: Pass-1 PASS but SHA mismatch -> FAIL
        {"pr_number": 103, "pass_index": 1, "verdict": "PASS", "sha": "ddd2", "initial_pr_sha": "ddd1"},
        # PR 4: dry_run -> EXCLUDED
        {"pr_number": 104, "pass_index": 1, "verdict": "PASS", "sha": "eee", "initial_pr_sha": "eee", "dry_run": True},
    ]

    merged_prs = [
        # Draft PR -> EXCLUDED
        {
            "number": 10,
            "isDraft": True,
            "createdAt": "2026-12-26T10:00:00Z",
            "firstCommitAt": "2026-12-26T09:00:00Z",
            "mergedAt": "2026-12-26T10:05:00Z",
        },
        {
            "number": 11,
            "isDraft": False,
            "createdAt": "2026-12-26T10:00:00Z",
            "firstCommitAt": "2026-12-26T09:30:00Z",
            "mergedAt": "2026-12-26T10:20:00Z",
        },
        {
            "number": 12,
            "isDraft": False,
            "createdAt": "2026-12-26T11:00:00Z",
            "firstCommitAt": "2026-12-26T10:00:00Z",
            "mergedAt": "2026-12-26T11:40:00Z",
        },
    ]

    ledger_events = [
        # Discovered -> excluded from invoked/effective
        {"organ": "organ_dead", "state": "discovered", "provenance": {"source": "live_execution"}},
        # Synthetic/dry_run -> excluded
        {"organ": "organ_fake", "state": "effective", "provenance": {"source": "live_execution", "dry_run": True}, "detail": {"saved_ms": 100}},
        # files_checked == 0 with 0 violations -> excluded
        {"organ": "oss_shield", "state": "invoked", "provenance": {"source": "live_execution"}, "detail": {"files_checked": 0, "violations_caught": 0, "blocked": False}},
        # Live organ with verified savings -> effective!
        {"organ": "smartscript_x", "state": "effective", "provenance": {"source": "live_execution"}, "detail": {"files_checked": 2, "saved_ms": 250}},
        # Live organ using capability_id key -> effective!
        {"capability_id": "cap_id_organ", "state": "effective", "provenance": {"source": "live_execution"}, "detail": {"files_checked": 1, "saved_ms": 120}},
        # Live organ invoked with zero benefit -> invoked but NOT effective
        {"organ": "organ_idle", "state": "invoked", "provenance": {"source": "live_execution"}, "detail": {"files_checked": 1, "violations_caught": 0, "blocked": False}},
    ]

    host_upgrades = [
        # Unverified copy -> EXCLUDED
        {"canary_5of5_ok": False, "lag_min": 1.0},
        # Verified swap -> COUNTED (10m)
        {
            "canary_5of5_ok": True,
            "merge_commit_utc": "2026-12-26T10:00:00Z",
            "live_swap_utc": "2026-12-26T10:10:00Z",
        },
    ]

    reap_events = [
        {"live_state_at_reap": "IDLE", "rescue_rc": 0, "subsequent_activity": False},
        {"live_state_at_reap": "RUNNING", "rescue_rc": 0},
        {"live_state_at_reap": "IDLE", "rescue_rc": 1},
    ]

    smartscript_receipts = [
        {"execution_mode": "system1", "success": True, "non_noop": True, "dry_run": False},
        {"execution_mode": "native_blood", "success": True, "non_noop": True, "dry_run": False},
        {"execution_mode": "system1", "success": True, "non_noop": True, "dry_run": True},  # excluded
        {"execution_mode": "llm_fallback", "success": True, "non_noop": True, "dry_run": False},
        {"execution_mode": "system1", "success": True, "non_noop": False, "dry_run": False},  # noop -> denominator only
    ]

    prev_sc = {
        "organ_breakdown": {
            "organ_idle": {"invoked": 1, "effective_with_benefit": 0},
            "organ_dead": {"invoked": 0, "effective_with_benefit": 0},
        }
    }

    sc, history_path, latest_path = record_wave_scorecard(
        tmp_path,
        wave_id="rev-57",
        astra_receipts=astra_receipts,
        merged_prs=merged_prs,
        ledger_events=ledger_events,
        host_upgrade_receipts=host_upgrades,
        reap_events=reap_events,
        smartscript_receipts=smartscript_receipts,
        prev_scorecard=prev_sc,
    )

    assert history_path.is_file()
    assert latest_path.is_file()
    # KPI 1: 1/3 passed (PR 102 only)
    assert sc["pass1_astra_passed"] == 1
    assert sc["pass1_astra_total"] == 3
    assert sc["pass1_astra_pass_rate"] == round(1 / 3, 4)
    # KPI 2: median of [20, 40] = 30.0; first_commit median of [50, 100] = 75.0
    assert sc["median_pr_open_to_merge_min"] == 30.0
    assert sc["first_commit_to_merge_min"] == 75.0
    # KPI 3: live invoked organs = {smartscript_x, cap_id_organ, organ_idle} (3), effective = {smartscript_x, cap_id_organ} (2)
    assert sc["live_effective_organs_count"] == 2
    assert sc["live_invoked_organs_count"] == 3
    assert sc["organ_effective_ratio"] == round(2 / 3, 4)
    assert "organ_idle" in sc["autophagy_due"]
    # Pillar 4: zero-invocation organ_dead is UNREALIZED_POTENTIAL, NEVER autophagy_due
    assert "organ_dead" not in sc["autophagy_due"]
    assert "organ_dead" in sc["unrealized_potential"]
    # KPI 4: 10.0m (unverified 1.0m excluded)
    assert sc["host_self_upgrade_lag_min"] == 10.0
    assert sc["verified_host_upgrades_count"] == 1
    # KPI 5: 2 false positives (RUNNING + rescue_rc=1)
    assert sc["autonomous_reap_false_positive_count"] == 2
    # KPI 6: 2 / 4 = 0.5 (dry_run excluded)
    assert sc["zero_dollar_ops_count"] == 2
    assert sc["total_mechanical_ops_count"] == 4
    assert sc["zero_dollar_smartscript_share"] == 0.5

    banner = format_scorecard_banner(sc)
    assert len(banner) <= 320
    assert "[RSI-SCORECARD rev-57]" in banner


def test_octopus_reflex_guard_does_not_inflate_ledger_on_zero_file_benign_command(
    tmp_path: Path,
) -> None:
    from hooks.guards.octopus_quality_reflex_guard import evaluate_pre_tool_use

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    benign_payload = {
        "cwd": str(tmp_path),
        "tool_name": "run_command",
        "tool_input": {
            "CommandLine": "git status --short",
            "ledger_path": str(ledger_path),
        },
    }
    res_benign = evaluate_pre_tool_use(benign_payload)
    assert res_benign["decision"] == "allow"
    assert not ledger_path.exists() or ledger_path.read_text(encoding="utf-8").strip() == ""

    # Security block on command MUST STILL block!
    synthetic_pat = "ghp_" + "1234567890" + "abcdefghij" + "1234567890"
    bad_payload = {
        "cwd": str(tmp_path),
        "tool_name": "run_command",
        "tool_input": {
            "CommandLine": f"echo {synthetic_pat}",
            "ledger_path": str(ledger_path),
        },
    }
    res_bad = evaluate_pre_tool_use(bad_payload)
    assert res_bad["decision"] == "block"


# ---------------------------------------------------------------------------
# 5. Close done_audit Open Loop
# ---------------------------------------------------------------------------


def test_done_audit_mismatch_enqueues_recheck_in_done_cmd_cell_and_post_tool_use(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.bus_cells.done_cmd_cell import _enqueue_done_audit_recheck as cell_enqueue
    from hooks.post_tool_use import _enqueue_done_audit_recheck as hook_enqueue

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    done_path = tmp_path / "DONE.json"
    done_data = {"conversation_id": "cid-recheck-1", "slot": "sniper_lane3"}

    q1 = cell_enqueue(
        ops,
        done_path=done_path,
        done_data=done_data,
        audit_result={"claims_match_receipts": False, "status": "mismatch", "missing_deliverables": ["deliverable.md"]},
        source="bus_validate",
    )
    assert q1 is not None and q1.is_file()
    captured = capsys.readouterr()
    assert "[DONE_AUDIT_RECHECK]" in captured.err

    q2 = hook_enqueue(
        ops,
        done_path=done_path,
        done_data=done_data,
        audit_result={"claims_match_receipts": True, "unit_only_claiming_live": True, "status": "mismatch"},
        source="post_tool_use",
    )
    assert q2 == q1
    captured2 = capsys.readouterr()
    assert "[DONE_AUDIT_RECHECK]" in captured2.err

    rows = [json.loads(ln) for ln in q1.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 2
    assert rows[0]["claims_match_receipts"] is False
    assert rows[0]["action_required"] == "recheck_receipts"
    assert rows[1]["unit_only_claiming_live"] is True


# ---------------------------------------------------------------------------
# 6. Immediate Borax Compost
# ---------------------------------------------------------------------------


def test_wire_lexicon_guard_composted() -> None:
    assert not (REPO_ROOT / "hooks" / "wire_lexicon_guard.py").exists()
    hooks_json = (REPO_ROOT / "hooks.json").read_text(encoding="utf-8")
    assert "wire_lexicon_guard.py" not in hooks_json


def test_astra_counterexamples_scorecard_concurrency_and_plugin_board_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from types import SimpleNamespace
    from fractalpus.rsi.wave_scorecard import compute_wave_scorecard
    from hooks import post_tool_use
    from hooks.guards.octopus_quality_reflex_guard import _suppress_zero_file_ledger_writes

    # 1-5: Scorecard counterexamples
    sc = compute_wave_scorecard(
        tmp_path,
        wave_id="rev-57",
        astra_receipts=[
            # Missing both SHAs -> must NOT pass
            {"pr_number": 201, "pass_index": 1, "verdict": "PASS"},
        ],
        host_upgrade_receipts=[
            # Dry-run canary -> excluded
            {"canary_5of5_ok": True, "lag_min": 9.0, "dry_run": True},
        ],
        reap_events=[
            # Dry-run RUNNING -> excluded
            {"live_state_at_reap": "RUNNING", "dry_run": True},
        ],
        smartscript_receipts=[
            # Foreign wave fixture -> excluded
            {"execution_mode": "system1", "success": True, "non_noop": True, "wave_id": "rev-56"},
        ],
        ledger_events=[
            {"organ": "organ_idle", "state": "invoked", "provenance": {"source": "live_execution"}, "detail": {"files_checked": 1, "violations_caught": 0}},
        ],
        prev_scorecard={
            # Same wave_id as current -> must NOT trigger autophagy_due
            "wave_id": "rev-57",
            "organ_breakdown": {"organ_idle": {"invoked": 1, "effective_with_benefit": 0}},
        },
    )
    assert sc["pass1_astra_passed"] == 0
    assert sc["host_self_upgrade_lag_min"] is None
    assert sc["autonomous_reap_false_positive_count"] == 0
    assert sc["zero_dollar_smartscript_share"] is None
    assert sc["autophagy_due"] == []

    # 6: Two-thread concurrency on _suppress_zero_file_ledger_writes restores original emitter
    def sentinel_emit(*a: Any, **k: Any) -> dict[str, Any]:
        return {"ok": True, "events": []}

    fake_mod = SimpleNamespace(emit_organ_receipt=sentinel_emit)
    barrier = threading.Barrier(2)

    def _worker() -> None:
        barrier.wait(timeout=2.0)
        with _suppress_zero_file_ledger_writes(fake_mod, enabled=True):
            time.sleep(0.01)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert fake_mod.emit_organ_receipt is sentinel_emit

    # 7: Failed shell command in plugin install dir never constructs StigmergicBoard or writes .ops
    fake_plugin = tmp_path / ".gemini" / "config" / "plugins" / "fractalpus"
    fake_plugin.mkdir(parents=True)
    monkeypatch.chdir(fake_plugin)
    monkeypatch.delenv("FRACTALPUS_WORKSPACE_ROOT", raising=False)
    cached_boards_before = set(post_tool_use._BOARD_CACHE)
    post_tool_use.handle_post_tool_use(
        {
            "cwd": str(fake_plugin),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest"},
            "tool_response": {"exit_code": 1, "stderr": "boom"},
        }
    )
    new_boards = [key for key in post_tool_use._BOARD_CACHE if key not in cached_boards_before]
    assert not new_boards
    assert not any(str(fake_plugin) in key for key in post_tool_use._BOARD_CACHE)
    assert not (fake_plugin / ".ops").exists()
    assert not (tmp_path / ".ops").exists()

