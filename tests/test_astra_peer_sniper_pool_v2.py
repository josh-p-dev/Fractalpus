"""Behavioral & live-diff tests for Cross-Harness Astra Peer Sniper Pool v2."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.astra_pool_v2 import (
    AstraPoolV2,
    classify_diff_risk,
    verify_astra_findings,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def test_doc_only_and_comment_only_diffs_skip_astra(tmp_path: Path) -> None:
    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(kwargs)
        return []

    pool = AstraPoolV2(
        tmp_path,
        ledger_path=tmp_path / "ledger.json",
        codex_discover=lambda: Path("/fake/codex"),
        codex_runner=fake_runner,
    )

    doc_receipt = pool.audit_pr(
        pr_id="#101",
        files=["README.md", "docs/guide.md"],
        diff_text="+Updated documentation\n",
        use_jev=False,
    )
    assert doc_receipt.status == "skipped_low_risk"
    assert doc_receipt.diff_risk.band == "skip"
    assert doc_receipt.diff_risk.should_audit is False
    assert doc_receipt.pass_count == 0
    assert len(calls) == 0

    comment_receipt = pool.audit_pr(
        pr_id="#102",
        files=["src/helper.py"],
        diff_text="+# Just a clarifying comment\n+   \n",
        use_jev=False,
    )
    assert comment_receipt.status == "skipped_low_risk"
    assert comment_receipt.diff_risk.should_audit is False
    assert len(calls) == 0


def test_high_risk_semantic_diffs_trigger_audit_with_json_receipt(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus" / "bus" / "auth_guard.py"
    target.parent.mkdir(parents=True)
    target.write_text("import subprocess\n\ndef run(cmd):\n    return subprocess.run(cmd)\n", encoding="utf-8")

    def fake_runner(**kwargs):
        return [
            {
                "severity": "P0",
                "title": "Unvalidated command execution",
                "file": "fractalpus/bus/auth_guard.py",
                "line": 4,
                "verify_command": "python -c \"assert True\"",
            }
        ]

    pool = AstraPoolV2(
        tmp_path,
        ledger_path=tmp_path / "ledger.json",
        codex_discover=lambda: Path("/fake/codex"),
        codex_runner=fake_runner,
    )
    receipt = pool.audit_pr(
        pr_id="#4483",
        head_sha="a" * 40,
        files=["fractalpus/bus/auth_guard.py"],
        diff_text="+    return subprocess.run(cmd)\n",
        use_jev=False,
    )
    payload = receipt.to_dict()
    assert payload["status"] == "audited"
    assert payload["pass_count"] == 1
    assert payload["diff_risk"]["should_audit"] is True
    assert payload["diff_risk"]["band"] in ("high", "critical")
    assert "fractalpus/bus/auth_guard.py" in payload["diff_risk"]["high_risk_paths"]
    assert payload["verified_scar_count"] == 1
    assert payload["unverified_finding_count"] == 0
    assert payload["verified_scars"][0]["location"] == "fractalpus/bus/auth_guard.py:4"
    assert payload["verified_scars"][0]["command_receipt"]["verified"] is True


def test_strict_one_pass_per_pr_cap_blocks_second_pass(tmp_path: Path) -> None:
    calls = 0

    def fake_runner(**kwargs):
        nonlocal calls
        calls += 1
        return []

    ledger = tmp_path / "ledger.json"
    pool = AstraPoolV2(
        tmp_path,
        ledger_path=ledger,
        codex_discover=lambda: Path("/fake/codex"),
        codex_runner=fake_runner,
    )

    first = pool.audit_pr(
        pr_id="#5001",
        files=["hooks/security_gate.py"],
        diff_text="+os.environ['TOKEN'] = 'x'\n",
        use_jev=False,
    )
    assert first.status == "audited"
    assert first.pass_count == 1
    assert calls == 1

    # Second pass on same PR must be blocked by 1-pass cap (0 additional calls)
    second = pool.audit_pr(
        pr_id="#5001",
        files=["hooks/security_gate.py"],
        diff_text="+os.environ['TOKEN'] = 'y'\n",
        use_jev=False,
    )
    assert second.status == "skipped_one_pass_cap"
    assert second.pass_count == 1
    assert calls == 1


def test_graceful_degradation_when_codex_unavailable(tmp_path: Path) -> None:
    pool = AstraPoolV2(
        tmp_path,
        ledger_path=tmp_path / "ledger.json",
        codex_discover=lambda: None,
    )
    receipt = pool.audit_pr(
        pr_id="#5002",
        files=["fractalpus-native/src/lib.rs"],
        diff_text="+pub fn main() {}\n",
        use_jev=False,
    )
    assert receipt.status == "degraded_codex_unavailable"
    assert receipt.pass_count == 0
    assert "codex" in receipt.degraded_reason.lower()


def test_witness_scar_verification_separates_verified_and_unverified(tmp_path: Path) -> None:
    src = tmp_path / "mod.py"
    src.write_text("x = 1\ny = 2\nz = x + y\n", encoding="utf-8")

    findings = [
        # Valid file:line + passing safe command -> verified_scar
        {
            "severity": "P0",
            "title": "Verified invariant breach",
            "file": "mod.py",
            "line": 3,
            "verify_command": "python -c \"print('witness-ok')\"",
        },
        # Missing file -> unverified_finding
        {
            "severity": "P1",
            "title": "Hallucinated file",
            "file": "does_not_exist.py",
            "line": 10,
            "verify_command": "python -c \"print('ok')\"",
        },
        # Missing verification command -> unverified_finding
        {
            "severity": "P1",
            "title": "Prose-only finding",
            "file": "mod.py",
            "line": 1,
        },
        # Failing verification command -> unverified_finding
        {
            "severity": "P0",
            "title": "Failing witness check",
            "file": "mod.py",
            "line": 2,
            "verify_command": "python -c \"raise SystemExit(1)\"",
        },
        # Shell injection attempt -> rejected as unverified_finding
        {
            "severity": "P0",
            "title": "Unsafe shell command",
            "file": "mod.py",
            "line": 2,
            "verify_command": "python -c 'print(1)' && echo pwned",
        },
    ]

    result = verify_astra_findings(findings, repo_root=tmp_path)
    assert len(result.verified_scars) == 1
    assert len(result.unverified_findings) == 4
    scar = result.verified_scars[0]
    assert scar.status == "verified_scar"
    assert scar.file_path == "mod.py"
    assert scar.line == 3
    assert "3: z = x + y" in scar.snippet
    assert scar.command_receipt is not None
    assert scar.command_receipt.verified is True

    reasons = {u.title: u.failure_reason for u in result.unverified_findings}
    assert reasons["Hallucinated file"].startswith("file_not_found:")
    assert reasons["Prose-only finding"] == "missing_verification_command"
    assert reasons["Failing witness check"].startswith("verification_command_failed:")
    assert reasons["Unsafe shell command"] == "unsafe_shell_metacharacters_in_command"


def test_jev_system1_scorer_integration_and_no_file_count_cap(tmp_path: Path) -> None:
    # Many doc files must STILL skip (no arbitrary file-count cap!)
    many_docs = [f"docs/page_{i}.md" for i in range(250)]
    doc_assessment = classify_diff_risk(many_docs, use_jev=False)
    assert doc_assessment.should_audit is False
    assert doc_assessment.band == "skip"

    # Injected Jev S1 scorer sets engine="jev_s1"
    jev_assessment = classify_diff_risk(
        ["app/service.py"],
        diff_text="+def handle(): return 1\n",
        jev_scorer=lambda files, diff: {"score": 0.72, "reasons": ["jev_s1:state_mutation"]},
    )
    assert jev_assessment.engine == "jev_s1"
    assert jev_assessment.should_audit is True
    assert jev_assessment.band == "high"


def test_cli_cell_dry_run_and_real_diff_end_to_end(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    sec_file = repo / "hooks" / "auth_policy.py"
    sec_file.parent.mkdir(parents=True)
    sec_file.write_text("import subprocess\n\ndef check():\n    subprocess.run(['echo', 'ok'])\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add auth policy hook")

    # 1. Classify real git diff via live CLI entrypoint
    classify_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "astra-pool",
            "classify",
            "--repo",
            str(repo),
            "--diff-ref",
            "HEAD~1..HEAD",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    classify_data = json.loads(classify_proc.stdout)
    assert classify_data["ok"] is True
    assert classify_data["should_audit"] is True
    assert classify_data["band"] in ("high", "critical")

    # 2. Dry-run audit on real git diff via live CLI entrypoint
    audit_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "astra-pool",
            "audit",
            "--repo",
            str(repo),
            "--pr",
            "#4483",
            "--diff-ref",
            "HEAD~1..HEAD",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    audit_data = json.loads(audit_proc.stdout)
    assert audit_data["ok"] is True
    assert audit_data["dry_run"] is True
    assert audit_data["status"] == "audited"
    assert audit_data["pr_id"] == "#4483"


def test_invoke_astra_portable_omitting_model_never_uses_gemini_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus._paths import load_plugin_script

    portable = load_plugin_script("invoke_astra_portable")

    # Even if resolve_model returns a Gemini slug (e.g. from model lock),
    # _resolve_target_model_and_effort must guard and resolve peer_sniper / gpt-6.3-astra.
    monkeypatch.delenv("FRACTALPUS_MODEL_PEER_SNIPER", raising=False)
    monkeypatch.setattr(
        portable.config_loader,
        "resolve_model",
        lambda role, cwd=None: "gemini-4-neon-medium",
    )
    resolved_model, _effort = portable._resolve_target_model_and_effort(
        tmp_path, portable._DEFAULT_POLICY_ROOT
    )
    assert not resolved_model.lower().startswith("gemini")
    assert resolved_model in portable.APPROVED_MODELS

    # build_codex_argv must also fail-closed if a gemini* slug is passed directly.
    with pytest.raises(ValueError, match="Gemini model"):
        portable.build_codex_argv(
            codex_exe=Path("codex"),
            mode="audit",
            cwd=tmp_path,
            model="gemini-4-neon-medium",
            effort="medium",
            output_path=tmp_path / "out.md",
            images=[],
            strict_config=False,
            ephemeral=False,
            review_base=None,
            review_commit=None,
            review_uncommitted=False,
            review_title=None,
            has_prompt=True,
        )

