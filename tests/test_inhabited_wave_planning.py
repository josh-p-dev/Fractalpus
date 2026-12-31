"""Behavioral tests for Stage-2 Lane S2-2: Blood-first ExecutionDAG, T6 VoI cure,
pre-dispatch binding, L0 char-0 /goal + L0StartupReceipt, and inhabited shatter.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect import wave_compiler
from fractalpus.bus import launch as bus_launch
from fractalpus.bus import shatter as bus_shatter
from fractalpus.bus_cells import _shared, manifest_launch_cell
from fractalpus.native_cutover.manifest import SHA256SUMS_FILENAME
from fractalpus.native_cutover.oracle_gate import CutoverGateSummary, OracleCutoverGate

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402


@contextlib.contextmanager
def _bind_org_bus() -> Iterator[None]:
    prev = _shared.get_org_bus()
    _shared.set_org_bus_module(org_bus)
    try:
        yield
    finally:
        _shared.set_org_bus_module(prev)


@pytest.fixture(autouse=True)
def _org_bus_fixture() -> Iterator[None]:
    with _bind_org_bus():
        yield


def _setup_repo(tmp_path: Path, *, l0_goal: bool = True) -> Path:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "antigravity_project_id": "proj-s2-2",
                "models": {
                    "l0": "gemini-4-carbon-high",
                    "l1": "gemini-4-neon-high",
                    "l2": "gemini-4-neon-medium",
                    "l3": "gemini-4-neon-low",
                    "worker": "gemini-helium-medium",
                },
                "github": {"repo": "acme/s2-2", "enforce_issue_binding": False},
            }
        ),
        encoding="utf-8",
    )
    if l0_goal:
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "project": "Fractalpus",
                    "scope_repo": "acme/s2-2",
                    "status": "active",
                    "revision": 64,
                    "superseded_by": None,
                    "goal_mode": True,
                    "l0_invoke_slash_goal_on_start": True,
                    "carry_goal_across_l0_shifts": True,
                    "stop_condition": "Continue Rev 64 until Founder stops.",
                }
            ),
            encoding="utf-8",
        )
    return repo


def _seed_overlay(repo: Path, overlay_id: str, instructions: str, role: str = "coordinator") -> None:
    ov_dir = repo / ".ops" / "specialization"
    ov_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "overlay_id": overlay_id,
        "state": "ACTIVE",
        "role": role,
        "base_role_affinity": role,
        "instructions": instructions,
    }
    (ov_dir / "overlays.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")


def _seed_capsule(repo: Path, scope_id: str, invariant_text: str) -> None:
    cap = org_bus.build_shift_capsule(
        scope_id=scope_id,
        wave_id="rev64-s2",
        git_head_sha="HEAD",
        covered_files=[],
        base_dir=repo,
        verified_receipts=[],
        invariants=[{"text": invariant_text, "depends_on": []}],
        blackboard_pointers=[],
    )
    verified = org_bus.verify_shift_capsule(cap, base_dir=repo)
    cap_dir = repo / ".ops" / "capsules"
    cap_dir.mkdir(parents=True, exist_ok=True)
    org_bus.save_shift_capsule(cap_dir / f"{scope_id}.json", verified)


def _seed_memory_claim(repo: Path, path_glob: str, summary: str) -> None:
    mem_dir = repo / ".ops" / "research"
    mem_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "record_id": "rec-s2-2-cone",
        "kind": "finding",
        "summary": summary,
        "t_valid": "2026-01-01T00:00:00Z",
        "payload": {"owned_globs": [path_glob]},
        "entities": [path_glob],
        "tags": ["s2-2"],
    }
    (mem_dir / "prior_art_pyramid.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")


def _stage_verified_native_binary(repo: Path) -> str:
    """Stage a SHA-256-verified stub native binary under .ops/native_bin (OS-portable)."""
    native_dir = repo / ".ops" / "native_bin"
    native_dir.mkdir(parents=True, exist_ok=True)
    name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    exe = native_dir / name
    payload = b"fractalpus-native-test-stub\n"
    exe.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (native_dir / SHA256SUMS_FILENAME).write_text(f"{digest}  {name}\n", encoding="utf-8")
    return digest


def _clear_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_DISABLE_NATIVE_BLOOD",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_OPS_RUNTIME_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_POOL", "1")


def test_execution_dag_prefers_native_blood_and_falls_back_on_parity_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "mini"
    repo.mkdir()
    (repo / "alpha.py").write_text("def a(): return 1\n", encoding="utf-8")
    (repo / "beta.py").write_text("def b(): return 2\n", encoding="utf-8")
    _stage_verified_native_binary(repo)

    scan_payload = {
        "files_scanned": 2,
        "git_available": False,
        "swarm_parallelism_score": 88,
        "amdahl_serial_fraction_est": 0.12,
        "parallelism_band": "healthy",
        "top_locks": [
            {"path": "alpha.py", "contention_score": 5.0, "coupling_edges": []},
            {"path": "beta.py", "contention_score": 4.0, "coupling_edges": []},
        ],
    }
    good_wave = {
        "disjoint_verified": True,
        "stage0_strangler_splits": [],
        "lanes": [
            {"lane_id": "lane_001", "files": ["alpha.py"], "owned_globs": ["alpha.py"]},
            {"lane_id": "lane_002", "files": ["beta.py"], "owned_globs": ["beta.py"]},
        ],
    }
    bad_wave = {
        "disjoint_verified": True,
        "stage0_strangler_splits": [],
        "lanes": [
            {"lane_id": "lane_001", "files": ["alpha.py"], "owned_globs": ["alpha.py"]},
        ],
    }
    active_wave: dict[str, Any] = good_wave

    real_run = subprocess.run

    def _fake_subprocess_run(argv: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        sub = list(argv) if isinstance(argv, (list, tuple)) else []
        if not sub or "fractalpus-native" not in str(sub[0]).lower():
            return real_run(argv, *args, **kwargs)
        if "scan" in sub:
            out = json.dumps(scan_payload).encode("utf-8")
        else:
            out = json.dumps(active_wave).encode("utf-8")
        return subprocess.CompletedProcess(args=sub, returncode=0, stdout=out, stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)

    # Path 1: native Blood path passes SHA-256 + parity checks -> disjoint ExecutionDAG
    dag = wave_compiler.build_execution_dag(repo)
    assert dag.used_native is True
    assert dag.engine == "native_blood"
    assert dag.disjoint_verified is True
    assert dag.overlap_count == 0
    assert dag.contention_risk["swarm_parallelism_score"] == 88
    assert len(dag.lanes) == 2

    # Path 2: native fails coverage parity -> circuit breaker falls back cleanly to Python
    active_wave = bad_wave
    dag_fb = wave_compiler.build_execution_dag(repo)
    assert dag_fb.used_native is False
    assert dag_fb.engine == "python_fallback"
    assert dag_fb.fallback_reason == "native_wave_parity_coverage_mismatch"
    assert dag_fb.disjoint_verified is True
    assert len(dag_fb.lanes) == 2

    # Live compile_parallel_wave reports honest provenance for Python-partitioned lanes
    report = wave_compiler.compile_parallel_wave(repo, dry_run=True, emit_ledger=False)
    assert report["execution_dag"]["disjoint_verified"] is True
    assert report["bus_launch_manifest"]["metadata"]["execution_dag_engine"] == "python_fallback"


def test_voi_scout_admission_drops_skipped_scouts_and_logs_reasons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lanes: list[dict[str, Any]] = [
        {
            "pcp_role": "scout",
            "tags": ["recon"],
            "reservation_token": "tok-low",
            "entry": {
                "slot": "scout_low_voi",
                "title": "Low value scout",
                "owned_globs": ["docs/low.md"],
                "prior_risk_prob": 0.05,
                "impact_weight": 0.5,
                "estimated_tokens": 8000,
                "estimated_seconds": 30.0,
            },
        },
        {
            "pcp_role": "builder",
            "tags": ["impl"],
            "reservation_token": "tok-build",
            "entry": {
                "slot": "builder_lane",
                "title": "Builder lane",
                "owned_globs": ["src/builder.py"],
            },
        },
        {
            "pcp_role": "scout",
            "tags": ["recon"],
            "reservation_token": "tok-high",
            "entry": {
                "slot": "scout_high_voi",
                "title": "High uncertainty scout",
                "owned_globs": ["src/auth.py"],
                "prior_risk_prob": 0.50,
                "impact_weight": 5.0,
                "estimated_tokens": 500,
                "estimated_seconds": 2.0,
            },
        },
    ]

    summary = manifest_launch_cell._apply_voi_scout_allocation(
        lanes, repo_root=tmp_path, ops_dir=tmp_path / ".ops"
    )
    err = capsys.readouterr().err
    assert isinstance(summary, dict)
    assert summary["selected_targets"] == ["scout_high_voi"]
    assert summary["skipped_targets"] == ["scout_low_voi"]
    assert summary["skipped_scouts"][0]["reason"] == "negative_net_voi"
    assert "skipped scout scout_low_voi" in err
    assert "negative_net_voi" in err
    # T6 cured: skipped scout MUST NOT be concatenated back into launched lanes!
    remaining_slots = [lane["entry"]["slot"] for lane in lanes]
    assert remaining_slots == ["scout_high_voi", "builder_lane"]
    assert "scout_low_voi" not in remaining_slots

    # Zero-overlap assertion remains fail-closed
    overlapping = [
        {"pcp_role": "builder", "tags": [], "entry": {"slot": "a", "owned_globs": ["src/x.py"]}},
        {"pcp_role": "builder", "tags": [], "entry": {"slot": "b", "owned_globs": ["src/x.py"]}},
    ]
    with pytest.raises(ValueError):
        manifest_launch_cell._apply_voi_scout_allocation(
            [{"pcp_role": "scout", "tags": [], "entry": {"slot": "s", "owned_globs": ["src/x.py"], "prior_risk_prob": 0.5, "impact_weight": 5.0, "estimated_tokens": 500}}, *overlapping],
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
        )


def test_cmd_launch_skips_voi_rejected_scout_and_binds_pre_dispatch_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_env(monkeypatch, tmp_path)
    repo = _setup_repo(tmp_path, l0_goal=True)
    _seed_overlay(repo, "ov-rev64", "ALWAYS verify pre-dispatch overlay token OV64.")
    _seed_capsule(repo, "l0_shift_64", "CAPSULE_INVARIANT_REV64")
    _seed_memory_claim(repo, "src/l0.py", "MEM_CONE_HINT_ALPHA")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "l0.py").write_text("X = 1\n", encoding="utf-8")
    # Large zero-branch comment file so real _scan_repo_targets scores net_voi < 0
    (repo / "src" / "low.py").write_text("# low risk filler\n" * 4000, encoding="utf-8")

    l0_brief = tmp_path / "l0.md"
    l0_brief.write_text("# L0 Shift 64\nCoordinate wave.\n", encoding="utf-8")
    low_brief = tmp_path / "low.md"
    low_brief.write_text("# Low VoI Scout\nShould never launch.\n", encoding="utf-8")

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-s2-2",
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l0_shift_64",
                        "title": "[L0] Shift 64",
                        "level": "L0",
                        "role": "coordinator",
                        "owned_globs": ["src/l0.py"],
                        "brief_file": str(l0_brief),
                        "output_dir": str(tmp_path / "out_l0"),
                    },
                    {
                        "slot": "scout_skip_me",
                        "title": "Low VoI Scout",
                        "level": "L3",
                        "role": "scout",
                        "tags": ["recon"],
                        "owned_globs": ["src/low.py"],
                        "prior_risk_prob": 0.02,
                        "impact_weight": 0.2,
                        "estimated_tokens": 9000,
                        "estimated_seconds": 30.0,
                        "brief_file": str(low_brief),
                        "output_dir": str(tmp_path / "out_low"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    captured_rpc: list[dict[str, Any]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured_rpc.append(payload)
        return {"conversation": {"id": "cid-l0-64", "model": payload["model"], "state": {"runState": "RUNNING"}}}

    monkeypatch.setattr(org_bus, "call_cs", _fake_cs)

    ns = type(
        "Args",
        (),
        {
            "manifest": str(manifest_path),
            "registry_out": "",
            "slot": "",
            "project_id": "proj-s2-2",
            "repo_root": str(repo),
            "shifts_dir": str(tmp_path / "shifts"),
            "no_central_index": True,
            "parent_cid": "",
            "allow_unverified_parent": True,
            "force_relaunch": False,
            "no_gh_issue": True,
            "allow_peer_takeover": False,
            "allow_glob_overlap": False,
            "strict_topology": False,
            "no_jev": True,
            "no_auto_overlay": False,
            "disk_warn_gb": None,
            "disk_block_gb": None,
            "ignore_disk_guard": True,
            "no_worktree_pool": True,
        },
    )()

    from datetime import datetime, timedelta, timezone
    from fractalpus.planner_council.contract import default_contract_path, seal_plan_contract

    _contract = seal_plan_contract(
        work_id="manifest",
        repo="josh-p-dev/Fractalpus",
        base_sha="e5814998",
        owned_globs=["src/l0.py", "src/low.py"],
        intent="test voi scout skip and pre-dispatch binding",
        alternatives_rejected=["skip"],
        invariants=["goal at char zero"],
        verification=["pytest"],
        consumer_wiring_proof={"producer_paths": ["src/l0.py"], "runtime_callers": ["cmd_launch"], "autonomic_trigger": "bus launch"},
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    _cpath = default_contract_path(repo, "manifest")
    _cpath.parent.mkdir(parents=True, exist_ok=True)
    _cpath.write_text(json.dumps(_contract.to_dict()), encoding="utf-8")

    rc = bus_launch.cmd_launch(ns, org_bus_mod=org_bus)
    assert rc == 0
    # ONLY L0 launched; skipped scout NEVER dispatched!
    assert len(captured_rpc) == 1
    assert captured_rpc[0]["title"] == "[L0] Shift 64"

    prompt = captured_rpc[0]["prompt"][0]["text"]
    # Char index 0 MUST remain canonical "[goal](slashCommand;goal) "
    assert prompt.index("[goal](slashCommand;goal) ") == 0
    # All 5 pre-dispatch signals altered the dispatched prompt BEFORE RPC send
    assert "OV64" in prompt
    assert "AST Conflict Cones" in prompt
    assert "CAPSULE_INVARIANT_REV64" in prompt
    assert "memory_cone_digest=" in prompt
    assert "MEM_CONE_HINT_ALPHA" in prompt
    assert "Stigmergic Pre-Dispatch Route" in prompt
    assert "claim_key=l0_shift_64" in prompt
    assert "topology=" in prompt

    # Durable L0StartupReceipt emitted
    receipt_path = tmp_path / "out_l0" / "L0StartupReceipt.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["receipt_type"] == "L0StartupReceipt"
    assert receipt["conversation_id"] == "cid-l0-64"
    assert receipt["goal_at_char_zero"] is True
    assert receipt["capsule_injected"] is True
    assert receipt["bridge_claim_key"] == "l0_shift_64"
    assert receipt["memory_cone_digest"]

    # Ledger JSONL also appended
    assert (repo / ".ops" / "l0_startup_receipts.jsonl").is_file()

    # Manifest reservation for skipped scout was released
    manifest_after = json.loads(manifest_path.read_text(encoding="utf-8"))
    low_entries = [c for c in manifest_after["conversations"] if c.get("slot") == "scout_skip_me"]
    assert not any(c.get("status") == "reserving" for c in low_entries)

    # Summary JSON reports skipped_voi honestly
    out_lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip().startswith("{")]
    summary = json.loads(out_lines[-1])
    assert any(s.get("slot") == "scout_skip_me" and s.get("status") == "skipped_voi" for s in summary["skipped"])


def test_shatter_wires_wave_compiler_default_on_and_fails_closed_on_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "shatter_repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("B = 2\n", encoding="utf-8")

    ok_report = bus_shatter.shatter_wave(repo, dry_run=True, emit_ledger=False)
    assert ok_report["ok"] is True
    meta = ok_report["bus_launch_manifest"]["metadata"]
    assert meta["cone_partitioning_mode"] == "wave_compiler_default_on"
    assert "execution_dag_engine" in meta

    # Inject overlapping owned_globs -> shatter MUST fail closed & withhold outputs
    manifest_out = tmp_path / "m.json"
    board_out = tmp_path / "b.json"

    def _overlapping_compile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "disjoint_verified": True,
            "overlap_count": 0,
            "lane_count": 2,
            "file_count": 2,
            "stage0_strangler_lanes": [],
            "micro_lanes": [
                {"slot": "lane-1", "files": ["a.py"], "owned_globs": ["src/*.py"], "depends_on": []},
                {"slot": "lane-2", "files": ["b.py"], "owned_globs": ["src/a.py"], "depends_on": []},
            ],
            "stage2_contention": {"ast_edge_count": 0},
            "stage2_cone_audit": {"safe_for_parallel_dispatch": True, "high_risk_pairs": []},
            "bus_launch_manifest": {
                "conversations": [
                    {"slot": "lane-1", "files": ["a.py"], "owned_globs": ["src/*.py"], "depends_on": []},
                    {"slot": "lane-2", "files": ["b.py"], "owned_globs": ["src/a.py"], "depends_on": []},
                ],
                "metadata": {},
            },
            "board_apply_plan": {"epics": []},
            "written_artifacts": {"briefs": []},
        }

    monkeypatch.setattr(wave_compiler, "compile_parallel_wave", _overlapping_compile)
    bad = bus_shatter.shatter_wave(
        repo, out_manifest=manifest_out, board_plan_out=board_out, dry_run=False, emit_ledger=False
    )
    assert bad["ok"] is False
    assert "Overlapping owned_globs" in bad["error"]
    assert not manifest_out.exists()
    assert not board_out.exists()


def test_voi_protects_non_scout_roles_and_defers_blocked_dependents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lanes: list[dict[str, Any]] = [
        {
            "pcp_role": "coordinator",
            "pcp_level": "L0",
            "tags": ["research"],
            "entry": {
                "slot": "l0_coord",
                "title": "L0 Coordinator",
                "level": "L0",
                "role": "coordinator",
                "owned_globs": ["docs/l0.md"],
                "prior_risk_prob": 0.01,
                "impact_weight": 0.1,
                "estimated_tokens": 9999,
            },
        },
        {
            "pcp_role": "builder",
            "pcp_level": "L2",
            "tags": ["research"],
            "entry": {
                "slot": "builder_research_tag",
                "title": "Builder tagged research",
                "level": "L2",
                "role": "builder",
                "owned_globs": ["src/b.py"],
                "prior_risk_prob": 0.01,
                "impact_weight": 0.1,
                "estimated_tokens": 9999,
            },
        },
        {
            "pcp_role": "scout",
            "pcp_level": "L3",
            "tags": ["recon"],
            "entry": {
                "slot": "scout_drop",
                "title": "Low VoI Scout",
                "level": "L3",
                "role": "scout",
                "owned_globs": ["docs/low.md"],
                "prior_risk_prob": 0.02,
                "impact_weight": 0.1,
                "estimated_tokens": 9000,
                "estimated_seconds": 30.0,
            },
        },
        {
            "pcp_role": "builder",
            "pcp_level": "L2",
            "tags": ["impl"],
            "entry": {
                "slot": "builder_dep",
                "title": "Dependent builder",
                "level": "L2",
                "role": "builder",
                "depends_on": ["scout_drop"],
                "owned_globs": ["src/dep.py"],
            },
        },
    ]
    summary = manifest_launch_cell._apply_voi_scout_allocation(
        lanes, repo_root=tmp_path, ops_dir=tmp_path / ".ops"
    )
    capsys.readouterr()
    assert isinstance(summary, dict)
    remaining = [ln["entry"]["slot"] for ln in lanes]
    assert remaining == ["l0_coord", "builder_research_tag"]
    statuses = {r["slot"]: r["status"] for r in summary["skipped_scouts"]}
    assert statuses["scout_drop"] == "skipped_voi"
    assert statuses["builder_dep"] == "deferred_voi_dependency"


def test_pre_dispatch_overlay_firewall_and_l0_receipt_honesty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    _clear_env(monkeypatch, tmp_path)
    repo = _setup_repo(tmp_path, l0_goal=True)
    # Oversized overlay (>1200 chars) must be rejected by RoleBoundaryFirewall
    _seed_overlay(repo, "ov-too-big", "X" * 1300, role="coordinator")
    brief = tmp_path / "l0_rot.md"
    brief.write_text("# L0 Rotation\nRotate cleanly.\n", encoding="utf-8")

    captured: list[dict[str, Any]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured.append(payload)
        return {"conversation": {"id": "cid-l0-new", "model": payload["model"], "state": {"runState": "RUNNING"}}}

    def _fail_retire(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("archive_failed")

    monkeypatch.setattr(org_bus, "call_cs", _fake_cs)
    monkeypatch.setattr(org_bus, "retire_conversation_tree", _fail_retire)

    ns = type(
        "Args",
        (),
        {
            "slot": "l0_rot_65",
            "title": "[L0] Shift 65",
            "model": "",
            "tags": "l0",
            "brief_file": str(brief),
            "output_dir": str(tmp_path / "out_rot"),
            "registry_json": "",
            "project_id": "proj-s2-2",
            "level": "L0",
            "role": "coordinator",
            "parent_cid": "",
            "allow_unverified_parent": True,
            "child_manifest": "",
            "handoff_file": "",
            "epic": "",
            "issue": "",
            "standalone_issue": "",
            "parent_issue": "",
            "pcp_pin": [],
            "custom_layer": [],
            "repo_root": str(repo),
            "shifts_dir": str(tmp_path / "shifts_rot"),
            "no_central_index": True,
            "owned_glob": [],
            "allow_glob_overlap": False,
            "auto_role_layer": False,
            "sniper": False,
            "sniper_file": [],
            "allow_l0_model": True,
            "goal": "EXPLICIT_GOAL_OVERRIDE_65",
            "retire_old_cid": "cid-old-l0",
            "no_gh_issue": True,
            "allow_peer_takeover": False,
            "no_jev": True,
            "no_auto_overlay": False,
            "disk_warn_gb": None,
            "disk_block_gb": None,
            "ignore_disk_guard": True,
            "no_worktree_pool": True,
            "wave_id": "",
        },
    )()

    rc = bus_launch.cmd_launch_one(ns, org_bus_mod=org_bus)
    assert rc == 0
    assert len(captured) == 1
    rpc_prompt = captured[0]["prompt"][0]["text"]
    assert rpc_prompt.startswith("[goal](slashCommand;goal) EXPLICIT_GOAL_OVERRIDE_65")
    assert "X" * 100 not in rpc_prompt

    receipt = json.loads((tmp_path / "out_rot" / "L0StartupReceipt.json").read_text(encoding="utf-8"))
    # Prompt SHA-256 matches exact final RPC payload byte-for-byte
    assert receipt["prompt_sha256"] == hashlib.sha256(rpc_prompt.encode("utf-8")).hexdigest()
    assert receipt["l0_goal_line_1"] == "[goal](slashCommand;goal) EXPLICIT_GOAL_OVERRIDE_65"
    # Predecessor retirement failure is reported honestly (never claimed retired)
    assert receipt["retired_old_cid"] == ""
    assert receipt["predecessor_retirement"]["ok"] is False
    assert receipt["predecessor_retirement"]["status"] == "failed"


def test_shatter_rebuilds_scoped_execution_dag_and_wave_compiler_honest_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "scoped_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "one.py").write_text("ONE = 1\n", encoding="utf-8")
    (repo / "pkg" / "two.py").write_text("TWO = 2\n", encoding="utf-8")

    # Single-file scope: DAG owned_globs MUST match narrowed manifest ownership
    report = bus_shatter.shatter_wave(repo, scope=["pkg/one.py"], dry_run=True, emit_ledger=False)
    assert report["ok"] is True
    manifest_globs = [c["owned_globs"] for c in report["bus_launch_manifest"]["conversations"]]
    dag_globs = [ln["owned_globs"] for ln in report["execution_dag"]["lanes"]]
    assert manifest_globs == [["pkg/one.py"]]
    assert dag_globs == manifest_globs

    # Rejected oracle verdict receipt on disk MUST block native architect commands
    sha = _stage_verified_native_binary(repo)
    gate = OracleCutoverGate(repo)
    rejected = CutoverGateSummary(
        schema_version="1.0",
        release_tag="test-reject",
        commit_sha="deadbeef",
        evaluated_utc="2026-12-26T00:00:00Z",
        promoted=False,
        e_value_threshold=20.0,
        reasons=("architect_rejected",),
        targets={},
        binary_hashes={"architect": sha},
    )
    gate.write_verdict_receipt(rejected, repo / ".ops" / "native_cutover_verdict.json")
    res = wave_compiler._try_native_architect_compile(
        repo,
        files=["pkg/one.py", "pkg/two.py"],
        include_tests=False,
        hot_lock_loc_threshold=1500,
        hot_lock_fan_in_churn_threshold=12,
        target_files=None,
    )
    assert res["used_native"] is False
    assert res["fallback_reason"] == "oracle_verdict_not_promoted"

