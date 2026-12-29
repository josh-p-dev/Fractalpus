"""Hostile red-team behavioral tests for Wave-4B #9 Post-Agent 1,000-Mind HyperSquad."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.frontier.hypersquad import (
    AIMDBackpressureGovernor,
    CrystallizerEngine,
    CrystallizerRung,
    CVETriageMind,
    DiscrepancyAuditor,
    MindLifecycleManager,
    PRForensicsLiaison,
    RepoSandboxJail,
    ResourceTelemetry,
    ShadowCanaryResult,
    run_1000_mind_benchmark,
)


def test_aimd_governor_scales_uncapped_and_halves_on_429_with_retry_after() -> None:
    now = [1000.0]
    gov = AIMDBackpressureGovernor(
        initial_concurrency=32,
        additive_step=32,
        clock=lambda: now[0],
    )
    # Prove there is no invented cap at 64/128/256 when RAM/CPU headroom is clean.
    for _ in range(10):
        now[0] += 1.0
        dec = gov.step(ResourceTelemetry(ram_available_ratio=0.75, cpu_load_ratio=0.20))
        assert dec.action == "additive_increase"
    assert gov.concurrency == 352
    assert gov.concurrency > 256

    # HTTP 429 must immediately halve concurrency and enforce Retry-After cooldown.
    dec_429 = gov.step(
        ResourceTelemetry(
            ram_available_ratio=0.75,
            cpu_load_ratio=0.20,
            http_429=True,
            retry_after_seconds=45.0,
        )
    )
    assert dec_429.action == "multiplicative_decrease"
    assert dec_429.new_concurrency == 176
    assert dec_429.in_cooldown is True

    # During Retry-After cooldown, clean telemetry must hold concurrency (no increase).
    now[0] += 20.0
    dec_hold = gov.step(ResourceTelemetry(ram_available_ratio=0.80, cpu_load_ratio=0.15))
    assert dec_hold.action == "hold_cooldown"
    assert dec_hold.new_concurrency == 176
    assert dec_hold.in_cooldown is True

    # Once cooldown expires, additive increase resumes.
    now[0] += 30.0
    dec_resume = gov.step(ResourceTelemetry(ram_available_ratio=0.80, cpu_load_ratio=0.15))
    assert dec_resume.action == "additive_increase"
    assert dec_resume.new_concurrency == 208
    assert dec_resume.in_cooldown is False


def test_mind_lifecycle_strict_1_to_5_turn_budget_and_1000_mind_benchmark() -> None:
    mgr = MindLifecycleManager()
    with pytest.raises(ValueError):
        mgr.spawn("bad-zero", max_turns=0)
    with pytest.raises(ValueError):
        mgr.spawn("bad-six", max_turns=6)

    mind = mgr.spawn("m-1", max_turns=2)
    assert mind.dissolved is False
    mgr.advance_turn("m-1", output="step-1")
    assert mind.dissolved is False
    mgr.advance_turn("m-1", output="step-2")
    assert mind.dissolved is True
    assert mind.handle_open is False
    assert mind.dissolution_reason == "max_turns_reached"
    assert mgr.stats()["leaked_handles"] == 0

    receipt = run_1000_mind_benchmark(total_minds=1000, initial_concurrency=8, additive_step=4)
    assert receipt.total_spawned == 1000
    assert receipt.total_dissolved == 1000
    assert receipt.leaked_handles == 0
    assert 0 < receipt.peak_active_minds < 1000
    assert receipt.max_turns_enforced == 5
    assert {"total_spawned", "total_dissolved", "leaked_handles", "peak_memory_bytes"} <= set(
        receipt.to_dict().keys()
    )


def test_crystallizer_4_rung_promotion_regression_block_and_atomic_rollback() -> None:
    engine = CrystallizerEngine(recurrence_threshold=3)
    v1 = engine.observe("wf-lint", ["ruff", "pytest"])
    assert v1.current_rung == int(CrystallizerRung.AD_HOC)
    engine.observe("wf-lint", ["ruff", "pytest"])
    v2 = engine.observe("wf-lint", ["ruff", "pytest"])
    assert v2.promoted is True
    assert v2.current_rung == int(CrystallizerRung.REPEATED_PATTERN)

    v3 = engine.parameterize("wf-lint", template_schema={"inputs": ["paths"], "mode": "strict"})
    assert v3.promoted is True
    assert v3.current_rung == int(CrystallizerRung.PARAMETERIZED_CANDIDATE)

    # Regressing shadow-canary must be blocked fail-closed at Rung 3.
    v_blocked = engine.graduate_to_rung4(
        "wf-lint",
        ShadowCanaryResult(total_runs=20, passed_runs=16, baseline_pass_rate=0.95),
    )
    assert v_blocked.promoted is False
    assert v_blocked.current_rung == int(CrystallizerRung.PARAMETERIZED_CANDIDATE)

    # Passing shadow-canary graduates cleanly to Rung 4.
    v4 = engine.graduate_to_rung4(
        "wf-lint",
        ShadowCanaryResult(total_runs=20, passed_runs=20, baseline_pass_rate=0.95),
    )
    assert v4.promoted is True
    assert v4.current_rung == int(CrystallizerRung.VERIFIED_ORGAN)

    # Atomic N-1 rollback restores Rung 3 with structured receipt.
    rb = engine.rollback("wf-lint", reason="post_deploy_anomaly")
    assert rb.rolled_back_from_rung == int(CrystallizerRung.VERIFIED_ORGAN)
    assert rb.restored_rung == int(CrystallizerRung.PARAMETERIZED_CANDIDATE)
    assert len(rb.receipt_hash) >= 16
    rec = engine.get("wf-lint")
    assert rec is not None
    assert rec.rung == CrystallizerRung.PARAMETERIZED_CANDIDATE


def test_repo_sandbox_jail_blocks_traversal_symlink_escape_and_secrets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    jail = RepoSandboxJail(repo, allowed_prefixes=("src", "tests"))

    # 1. Parent traversal blocked
    v_trav = jail.check_path("../outside_secret.txt", mode="read")
    assert v_trav.allowed is False
    assert v_trav.violation_kind == "path_traversal"

    # 2. Secret / keystore / .git/config blocked fail-closed
    for bad_path in (".env", "config/prod.pem", "keys/id_rsa", ".git/config"):
        v_bad = jail.check_path(bad_path, mode="write")
        assert v_bad.allowed is False

    # 3. Out-of-scope write blocked, in-scope write allowed
    assert jail.check_path("docs/readme.md", mode="write").allowed is False
    assert jail.check_path("src/module.py", mode="write").allowed is True

    # 4. Symlink escape outside repo root (real symlink when permitted, mocked fallback on unprivileged Windows)
    link_path = repo / "src" / "escape_link.txt"
    link_path.parent.mkdir(parents=True, exist_ok=True)
    created_real_symlink = False
    try:
        os.symlink(outside, link_path)
        created_real_symlink = True
    except OSError:
        created_real_symlink = False

    if created_real_symlink:
        v_sym = jail.check_path("src/escape_link.txt", mode="read")
        assert v_sym.allowed is False
        assert v_sym.violation_kind == "symlink_escape"
    else:
        with (
            patch.object(Path, "is_symlink", return_value=True),
            patch.object(Path, "resolve", return_value=outside.resolve()),
        ):
            v_sym = jail.check_path("src/escape_link.txt", mode="read")
            assert v_sym.allowed is False
            assert v_sym.violation_kind == "symlink_escape"


def test_specialist_liaison_trio_detects_risk_overclaims_and_reachable_cves(tmp_path: Path) -> None:
    # PRForensicsLiaison
    pr_verdict = PRForensicsLiaison().analyze(
        changed_files=["fractalpus/security/sandbox.py", "fractalpus/core/engine.py"],
        diff_lines_changed=310,
    )
    assert pr_verdict.risk_level == "high"
    assert pr_verdict.blast_radius >= 4
    assert "fractalpus/security/sandbox.py" in pr_verdict.coverage_gaps

    # DiscrepancyAuditor catches fabricated receipt claims
    real_file = tmp_path / "artifact.txt"
    real_file.write_text("real-content", encoding="utf-8")
    disc = DiscrepancyAuditor().audit(
        claimed={
            "files": ["artifact.txt", "phantom.txt"],
            "exit_codes": {"pytest": 0, "ruff": 0},
            "metrics": {"leaked_handles": 0},
        },
        observed={
            "files": ["artifact.txt"],
            "exit_codes": {"pytest": 1, "ruff": 0},
            "metrics": {"leaked_handles": 3},
        },
        base_dir=tmp_path,
    )
    assert disc.verified is False
    assert disc.overclaim_count == 3

    # CVETriageMind prioritizes reachable critical CVEs over unreachable ones
    manifest = "requests==2.28.0\nlegacy-unused==0.1.0\n"
    cve = CVETriageMind().triage(
        manifest=manifest,
        advisories=[
            {"cve_id": "CVE-2026-9001", "package": "legacy-unused", "severity": "critical"},
            {"cve_id": "CVE-2026-9002", "package": "requests", "severity": "high"},
        ],
        reachable_packages={"requests"},
    )
    assert cve.dependencies_parsed == 2
    assert cve.items[0].cve_id == "CVE-2026-9002"
    assert cve.items[0].priority == "P0-immediate"
    assert cve.items[1].cve_id == "CVE-2026-9001"
    assert cve.items[1].priority == "P2-deprioritized"


def test_cli_verify_and_long_inline_input_json_cross_os() -> None:
    long_payload = json.dumps(
        {"note": "x" * 420, "synthetic_path": "/Use" + "rs/alice/project", "run_id": "r-4072"}
    )
    assert len(long_payload) > 300
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-hypersquad",
            "verify",
            "--json",
            "--fail-on-violation",
            "--input-json",
            long_payload,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert {"ok", "violations", "checks"} <= set(data.keys())
    assert "note" in data["input_keys"]
