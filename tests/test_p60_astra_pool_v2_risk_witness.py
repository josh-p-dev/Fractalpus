"""Tests for Astra Peer Sniper Pool v2 risk-tier routing, 1-pass ledger, and witness verdict."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from fractalpus.astra_pool_v2.pool import (
    AstraPoolV2,
    OnePassLedger,
    run_peer_sniper_audit,
)
from fractalpus.astra_pool_v2.risk import (
    DiffRiskAssessment,
    classify_diff_risk,
    resolve_risk_tier_policy,
)
from fractalpus.astra_pool_v2.witness import (
    WitnessVerificationResult,
    aggregate_witness_verdict,
    verify_astra_findings,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Astra Test")
    target = repo / "fractalpus" / "routing" / "router.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def route(x: str) -> str:\n    return x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    target.write_text(
        "def route(x: str) -> str:\n    return x.strip().lower()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "normalize route input")
    return repo


def test_risk_tier_policy_doc_and_comment_only_skip() -> None:
    doc_assessment = classify_diff_risk(
        ["docs/guide.md", "README.md"],
        diff_text="+++ b/docs/guide.md\n+Updated documentation line.\n",
        use_jev=False,
    )
    doc_policy = resolve_risk_tier_policy(doc_assessment)
    assert doc_policy.tier == "skip"
    assert doc_policy.should_audit is False
    assert doc_policy.max_passes == 0
    assert doc_policy.effort == "low"
    assert doc_policy.require_witness_arbitration is False
    assert doc_policy.block_on_verified_p0_p1 is False

    comment_assessment = classify_diff_risk(
        ["app/service.py"],
        diff_text="+++ b/app/service.py\n+# clarified comment only\n",
        use_jev=False,
    )
    comment_policy = resolve_risk_tier_policy(comment_assessment)
    assert comment_policy.tier == "skip"
    assert comment_policy.should_audit is False
    assert comment_policy.max_passes == 0
    assert comment_policy.effort == "low"
    assert comment_policy.require_witness_arbitration is False
    assert comment_policy.block_on_verified_p0_p1 is False

    low_assessment = DiffRiskAssessment(
        score=0.20,
        band="low",
        should_audit=False,
        reasons=["low_risk"],
    )
    low_policy = resolve_risk_tier_policy(low_assessment)
    assert low_policy.tier == "skip"
    assert low_policy.should_audit is False
    assert low_policy.max_passes == 0
    assert low_policy.effort == "low"


def test_risk_tier_policy_medium_standard() -> None:
    assessment = classify_diff_risk(
        ["fractalpus/routing/router.py"],
        diff_text="+++ b/fractalpus/routing/router.py\n+return x.strip().lower()\n",
        use_jev=False,
    )
    assert assessment.band == "medium"
    policy = resolve_risk_tier_policy(assessment)
    assert policy.tier == "standard"
    assert policy.should_audit is True
    assert policy.max_passes == 1
    assert policy.effort == "medium"
    assert policy.require_witness_arbitration is True
    assert policy.block_on_verified_p0_p1 is True
    serialized = policy.to_dict()
    assert serialized["tier"] == "standard"
    assert serialized["risk_band"] == "medium"


def test_risk_tier_policy_high_and_critical_security() -> None:
    assessment = classify_diff_risk(
        ["fractalpus/auth/token.py", "hooks/guard.py"],
        diff_text=(
            "+++ b/hooks/guard.py\n"
            "+subprocess.run(['git', 'status'], check=False)\n"
        ),
        use_jev=False,
    )
    assert assessment.band in ("high", "critical")
    policy = resolve_risk_tier_policy(assessment)
    assert policy.tier in ("elevated", "strict")
    assert policy.should_audit is True
    assert policy.max_passes == 1
    assert policy.effort == "high"
    assert policy.require_witness_arbitration is True
    assert policy.block_on_verified_p0_p1 is True


def test_one_pass_ledger_enforces_cap_and_force_override(tmp_path: Path) -> None:
    ledger_path = tmp_path / "one_pass_ledger.json"
    calls: list[dict[str, Any]] = []

    def fake_runner(
        *,
        codex_exe: Path,
        repo_root: Path,
        model: str,
        prompt: str,
        effort: str = "medium",
    ) -> list[dict[str, Any]]:
        calls.append(
            {
                "codex_exe": codex_exe,
                "repo_root": repo_root,
                "model": model,
                "effort": effort,
                "prompt": prompt,
            }
        )
        return []

    pool = AstraPoolV2(
        tmp_path,
        ledger_path=ledger_path,
        model="gpt-6.3-astra",
        codex_discover=lambda: tmp_path / "codex",
        codex_runner=fake_runner,
    )

    first = pool.audit_pr(
        pr_id="#42",
        files=["fractalpus/routing/router.py"],
        diff_text="+++ b/fractalpus/routing/router.py\n+return x.strip()\n",
        use_jev=False,
    )
    assert first.status == "audited"
    assert first.pass_count == 1
    assert len(calls) == 1
    assert calls[0]["effort"] == "medium"

    second = pool.audit_pr(
        pr_id="#42",
        files=["fractalpus/routing/router.py"],
        diff_text="+++ b/fractalpus/routing/router.py\n+return x.strip()\n",
        use_jev=False,
    )
    assert second.status == "skipped_one_pass_cap"
    assert second.pass_count == 1
    assert len(calls) == 1

    forced = pool.audit_pr(
        pr_id="#42",
        files=["fractalpus/routing/router.py"],
        diff_text="+++ b/fractalpus/routing/router.py\n+return x.strip()\n",
        force=True,
        use_jev=False,
    )
    assert forced.status == "audited"
    assert forced.pass_count == 2
    assert len(calls) == 2

    reloaded = OnePassLedger(ledger_path)
    assert reloaded.has_completed_pass("#42") is True
    entry = reloaded.get_entry("#42")
    assert entry is not None
    assert entry["pass_count"] == 2


def test_witness_verdict_verified_scar_blocks_merge(tmp_path: Path) -> None:
    src = tmp_path / "module.py"
    src.write_text("def check(v):\n    return v is not None\n", encoding="utf-8")

    verification = verify_astra_findings(
        [
            {
                "severity": "P1",
                "title": "Confirmed invariant check",
                "file": "module.py",
                "line": 2,
                "verify_command": 'python -c "assert True"',
            }
        ],
        repo_root=tmp_path,
    )
    assert len(verification.verified_scars) == 1
    scar = verification.verified_scars[0]

    verdict = aggregate_witness_verdict(verification, risk_band="medium")
    assert verdict.decision == "block_verified_scar"
    assert verdict.blocks_merge is True
    assert scar.scar_id in verdict.blocking_scar_ids
    assert verdict.verified_scar_count == 1
    assert verdict.unverified_finding_count == 0
    assert verdict.verdict_sha256


def test_witness_verdict_unverified_is_advisory_only(tmp_path: Path) -> None:
    src = tmp_path / "module.py"
    src.write_text("def check(v):\n    return v is not None\n", encoding="utf-8")

    missing_cmd = verify_astra_findings(
        [
            {
                "severity": "P0",
                "title": "Missing verify command",
                "file": "module.py",
                "line": 1,
            }
        ],
        repo_root=tmp_path,
    )
    verdict_missing = aggregate_witness_verdict(missing_cmd, risk_band="high")
    assert verdict_missing.decision == "advisory_unverified"
    assert verdict_missing.blocks_merge is False
    assert verdict_missing.unverified_finding_count == 1

    failing_cmd = verify_astra_findings(
        [
            {
                "severity": "P1",
                "title": "Failing verify command",
                "file": "module.py",
                "line": 1,
                "verify_command": 'python -c "import sys; sys.exit(1)"',
            }
        ],
        repo_root=tmp_path,
    )
    verdict_failing = aggregate_witness_verdict(failing_cmd, risk_band="high")
    assert verdict_failing.decision == "advisory_unverified"
    assert verdict_failing.blocks_merge is False
    assert verdict_failing.unverified_finding_count == 1


def test_witness_verdict_clean_and_degraded() -> None:
    clean = aggregate_witness_verdict(WitnessVerificationResult(), risk_band="medium")
    assert clean.decision == "approve"
    assert clean.blocks_merge is False
    assert clean.verdict_sha256

    degraded = aggregate_witness_verdict(
        WitnessVerificationResult(),
        risk_band="high",
        degraded_reason="codex offline",
    )
    assert degraded.decision == "degraded_pass"
    assert degraded.blocks_merge is False
    assert degraded.degraded_reason == "codex offline"
    assert degraded.verdict_sha256


def test_pool_degrades_gracefully_when_codex_offline(tmp_path: Path) -> None:
    pool = AstraPoolV2(
        tmp_path,
        ledger_path=tmp_path / "ledger.json",
        model="gpt-6.3-astra",
        codex_discover=lambda: None,
    )
    receipt = pool.audit_pr(
        pr_id="#77",
        files=["fractalpus/auth/token.py"],
        diff_text="+++ b/fractalpus/auth/token.py\n+subprocess.run(['id'], check=False)\n",
        use_jev=False,
    )
    assert receipt.status == "degraded_codex_unavailable"
    assert receipt.witness_verdict is not None
    assert receipt.witness_verdict.decision == "degraded_pass"
    assert receipt.witness_verdict.blocks_merge is False
    assert receipt.risk_policy is not None
    assert receipt.risk_policy.should_audit is True


def test_run_peer_sniper_audit_dry_run_on_temp_git_repo(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ledger_path = tmp_path / "ledger.json"

    receipt = run_peer_sniper_audit(
        repo,
        pr_id="#99",
        diff_ref="HEAD~1..HEAD",
        dry_run=True,
        ledger_path=ledger_path,
    )
    assert receipt.pr_id == "#99"
    assert receipt.dry_run is True
    assert receipt.head_sha
    assert "fractalpus/routing/router.py" in receipt.diff_risk.changed_files
    assert receipt.risk_policy is not None
    assert receipt.risk_policy.tier == "standard"
    assert receipt.witness_verdict is not None
    assert receipt.witness_verdict.decision == "approve"
    assert receipt.witness_verdict.blocks_merge is False

    payload = receipt.to_dict()
    assert payload["pr_id"] == "#99"
    assert payload["risk_policy"]["tier"] == "standard"
    assert payload["witness_verdict"]["decision"] == "approve"
    assert ledger_path.exists() is False
