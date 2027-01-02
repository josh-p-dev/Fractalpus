"""Behavioral & adversarial tests for RSI-8C (#9708): outcome_hooks import resilience & launch-one speed."""
from __future__ import annotations

import argparse
import io
import json
import pathlib
import sys
import time
import types
from contextlib import redirect_stderr
from unittest.mock import patch

import pytest

import fractalpus.bus.launch_cells.single_prepare as sp
import fractalpus.org_bus as ob
from fractalpus import routing_economy
from fractalpus.bus.retire_cells import outcome_hooks


def test_routing_economy_exports_record_outcome_in_all() -> None:
    assert "record_routing_economy_outcome" in routing_economy.__all__
    assert callable(routing_economy.record_routing_economy_outcome)


def test_outcome_hooks_ci_bounce_writes_and_ingests_negative_ledger(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    stderr_buf = io.StringIO()

    with redirect_stderr(stderr_buf):
        res = outcome_hooks._record_active_bai_and_specialist_memory_on_retire(
            target_ops=ops_dir,
            cid="cid-rsi8c-bounce",
            role_val="builder",
            gear_val="sniper",
            task_family="coding",
            overlay_ids=[],
            squad_id="polyglot-swe-squad",
            hat_ids=[],
            specialist_id="builder",
            evidence={
                "ci_bounced": True,
                "done_sentinel_found": True,
                "done_sentinel_data": {
                    "model": "test-model",
                    "candidate_sha": "deadbeef0123",
                    "verifier_verdict": "ci_bounce",
                },
                "outcome_verified": True,
                "first_pass_ci": False,
            },
            five_state="VERIFIED_FAIL",
        )

    stderr_text = stderr_buf.getvalue()
    assert "ImportError" not in stderr_text
    assert "degraded-organ" not in stderr_text
    assert res["ci_bounced"] is True
    assert res["negative_ledger_ingested"] >= 1

    neg_path = ops_dir / "routing_negative_ledger.jsonl"
    assert neg_path.is_file()
    rows = [json.loads(line) for line in neg_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "cid-rsi8c-bounce"
    assert rows[0]["candidate_sha"] == "deadbeef0123"


def test_outcome_hooks_recovers_when_stale_routing_economy_shadows_sys_modules(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    stale_mod = types.ModuleType("fractalpus.routing_economy")
    stderr_buf = io.StringIO()

    with patch.dict(sys.modules, {"fractalpus.routing_economy": stale_mod}), redirect_stderr(stderr_buf):
        res = outcome_hooks._record_active_bai_and_specialist_memory_on_retire(
            target_ops=ops_dir,
            cid="cid-rsi8c-stale-shadow",
            role_val="builder",
            gear_val="sniper",
            task_family="coding",
            overlay_ids=[],
            squad_id="polyglot-swe-squad",
            hat_ids=[],
            specialist_id="builder",
            evidence={
                "ci_bounced": True,
                "done_sentinel_found": True,
                "done_sentinel_data": {
                    "model": "test-model",
                    "candidate_sha": "cafe1234",
                    "ci_bounced": True,
                },
                "outcome_verified": True,
                "first_pass_ci": False,
            },
            five_state="VERIFIED_FAIL",
        )

    stderr_text = stderr_buf.getvalue()
    assert "ImportError" not in stderr_text
    assert "degraded-organ" not in stderr_text
    assert res["negative_ledger_ingested"] >= 1
    assert (ops_dir / "routing_negative_ledger.jsonl").is_file()


def test_single_prepare_fast_guards_reject_unsafe_paths(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="brain"):
        sp._resolve_output_dir_fast(
            "prefix" + "/brain/abc-123/scratch/out",
            slot="rsi8c_guard",
            repo_root=tmp_path,
            shifts_dir="",
            ob=ob,
        )

    with pytest.raises(ValueError, match="repo-relative"):
        sp._normalize_owned_glob_fast("/etc/passwd", ob)

    with pytest.raises(ValueError, match=r"\.\."):
        sp._normalize_owned_glob_fast("a/../../b.py", ob)

    with pytest.raises(ValueError, match="traverse"):
        sp._validate_sniper_paths_allow_new(["../escape.py"], tmp_path)

    assert sp._normalize_owned_glob_fast("./src\\sub/file.py", ob) == "src/sub/file.py"
    assert sp._normalize_composable_role_fast("Chief-of Staff", ob) == "chief_of_staff"


def test_prepare_launch_one_dry_run_real_org_bus_reports_fast_phase_timings(
    tmp_path: pathlib.Path,
) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("# RSI-8C Probe\nprobe\n", encoding="utf-8")
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(
        slot="rsi8c_probe",
        title="probe",
        model="",
        tags="l2,builder",
        brief_file=str(brief),
        handoff_from_cid="",
        output_dir=str(shifts / "rsi8c_probe"),
        registry_json="",
        project_id="test-proj",
        level="L2",
        role="builder",
        parent_cid="human",
        allow_unverified_parent=True,
        child_manifest="",
        handoff_file="",
        epic="9705",
        issue="9708",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        shifts_dir=str(shifts),
        no_central_index=True,
        owned_glob=["fractalpus/bus/launch_cells/single_prepare.py"],
        allow_glob_overlap=True,
        auto_role_layer=False,
        sniper=False,
        sniper_file=[],
        allow_l0_model=False,
        goal=None,
        retire_old_cid="",
        no_gh_issue=False,
        allow_peer_takeover=False,
        no_jev=False,
        no_auto_overlay=False,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=False,
        no_worktree_pool=False,
        no_worktree=False,
        wave_id="",
        hotfix=False,
        dry_run=True,
    )

    t0 = time.perf_counter()
    ctx = sp.prepare_launch_one_context(args, ob=ob)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert "exit_code" not in ctx
    timings = ctx["phase_timings_ms"]
    assert timings["worktree_pool_ms"] == 0.0
    assert timings["scars_ms"] == 0.0
    assert timings["capsule_ms"] == 0.0
    assert timings["cap_header_ms"] == 0.0
    assert timings["prepare_total_ms"] >= 0.0
    assert elapsed_ms < 4500.0, f"prepare_launch_one_context took {elapsed_ms:.1f}ms (>= 4500ms)"
