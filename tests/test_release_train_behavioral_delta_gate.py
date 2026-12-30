"""Behavioral tests for the release_train behavioral-delta verification gate."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

from fractalpus.release_train import (
    REASON_BEHAVIORAL_DELTA_FAILED,
    CIStatus,
    ReleaseTrainPolicy,
    build_structured_changelog,
    load_latest_behavioral_delta_receipt,
    load_policy,
    parse_conventional_commit,
    render_markdown_changelog,
    render_verified_live_delta_markdown,
    run_behavioral_delta_gate,
    run_release,
    sanitize_release_notes_text,
    write_behavioral_delta_receipt,
)


def _init_git_repo(tmp_path: Path, commit_msg: str = "feat: add release gate") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=repo, check=True, capture_output=True)
    return repo


def _green_ci(_repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(green=True, state="success", head_sha=head_sha, source="test", detail="ok")


def test_sanitize_release_notes_text_scrubs_bare_handles_and_preserves_emails() -> None:
    raw = (
        "## v1.2.3\n\n"
        "- Fixed race condition reported by @worker and verified by @skeptic\n"
        "- Contact maintainer@example.com for details (@l3-impl, @verifier)\n"
    )
    cleaned = sanitize_release_notes_text(raw)
    assert "@worker" not in cleaned
    assert "@skeptic" not in cleaned
    assert "@l3-impl" not in cleaned
    assert "@verifier" not in cleaned
    assert "maintainer@example.com" in cleaned
    assert "## v1.2.3" in cleaned


def test_behavioral_delta_gate_fail_closed_on_capabilities_regression(tmp_path: Path) -> None:
    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return (
                1,
                json.dumps({"ok": False, "status": "regression", "regressions": ["cap_x"]}),
                "capability regression detected",
            )
        if "arch-map" in cmd:
            return 0, json.dumps({"ok": True, "status": "ok"}), ""
        return 0, json.dumps({"total_cost_usd": 0.12}), ""

    result = run_behavioral_delta_gate(
        tmp_path,
        version="v1.0.1",
        runner=runner,
        write_receipt_file=True,
    )
    assert result.ok is False
    assert any("capabilities --verify-live failed" in r for r in result.failure_reasons)
    assert "### Verified Live Delta" in result.verified_live_delta_markdown
    assert "- **Gate Status:** FAIL" in result.verified_live_delta_markdown
    assert Path(result.receipt_path).is_file()


def test_behavioral_delta_gate_fail_closed_on_arch_map_stale(tmp_path: Path) -> None:
    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 0, json.dumps({"ok": True, "summary": {"total": 10, "passed": 10}}), ""
        if "arch-map" in cmd:
            return 1, json.dumps({"ok": False, "status": "stale"}), "map is stale"
        return 0, json.dumps({"total_cost_usd": 0.05}), ""

    result = run_behavioral_delta_gate(
        tmp_path,
        version="v1.0.2",
        runner=runner,
        write_receipt_file=False,
    )
    assert result.ok is False
    assert any("arch-map --check failed" in r for r in result.failure_reasons)
    assert "- **Architecture Map (`arch-map --check`):** FAIL" in result.verified_live_delta_markdown


def test_behavioral_delta_gate_computes_organ_delta_from_baseline(tmp_path: Path) -> None:
    baseline = {
        "timestamp": "2026-12-01T00:00:00+00:00",
        "capabilities": {"ok": True, "payload": {"summary": {"total": 8, "passed": 8}}},
        "arch_map": {"ok": True, "payload": {}},
    }
    write_behavioral_delta_receipt(tmp_path, baseline)
    loaded = load_latest_behavioral_delta_receipt(tmp_path)
    assert loaded is not None

    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 0, json.dumps({"ok": True, "summary": {"total": 10, "passed": 10}}), ""
        if "arch-map" in cmd:
            return 0, json.dumps({"ok": True}), ""
        return 0, json.dumps({"total_cost_usd": 0.25}), ""

    result = run_behavioral_delta_gate(tmp_path, version="v1.1.0", runner=runner)
    assert result.ok is True
    assert result.organ_delta["baseline_found"] is True
    assert result.organ_delta["capabilities_delta"] == {"passed": 2, "total": 2}
    assert "total: +2" in result.verified_live_delta_markdown


def test_changelog_sanitizes_handles_and_appends_verified_live_delta() -> None:
    commit = parse_conventional_commit(
        "abcdef1234567890",
        "feat(release): ship gate @worker @coordinator",
    )
    structured = build_structured_changelog([commit], version="v2.0.0")
    delta_md = render_verified_live_delta_markdown(
        {
            "ok": True,
            "capabilities": {"ok": True, "returncode": 0},
            "arch_map": {"ok": True, "returncode": 0},
            "cost": {"returncode": 0, "payload": {"total_cost_usd": 0.0}},
            "organ_delta": {"baseline_found": False},
            "failure_reasons": [],
        }
    )
    md = render_markdown_changelog(structured, verified_live_delta_markdown=delta_md)
    assert "@worker" not in md
    assert "@coordinator" not in md
    assert "### Verified Live Delta" in md
    assert "- **Gate Status:** PASS" in md


def test_runner_blocks_tag_creation_on_behavioral_delta_failure(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "feat: add change @worker")
    policy = ReleaseTrainPolicy(
        enabled=True,
        require_ci_green=True,
        require_parity=False,
        require_behavioral_delta_gate=True,
    )

    def failing_runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 1, json.dumps({"ok": False, "status": "fail"}), "probe failed"
        if "arch-map" in cmd:
            return 0, json.dumps({"ok": True}), ""
        return 0, json.dumps({"total_cost_usd": 0.0}), ""

    receipt = run_release(
        repo,
        execute=True,
        policy=policy,
        ci_provider=_green_ci,
        run_parity=False,
        behavioral_delta_runner=failing_runner,
    )
    assert receipt["ready"] is False
    assert receipt["reason"] == REASON_BEHAVIORAL_DELTA_FAILED
    assert receipt["tag_created"] is False
    assert receipt["behavioral_delta"]["ok"] is False
    assert "@worker" not in receipt["changelog_markdown"]
    assert "### Verified Live Delta" in receipt["changelog_markdown"]


def test_policy_defaults_require_behavioral_delta_gate_true(tmp_path: Path) -> None:
    policy = load_policy(tmp_path)
    assert policy.require_behavioral_delta_gate is True


def test_live_behavioral_delta_gate_execution_on_worktree(tmp_path: Path) -> None:
    worktree_root = Path(__file__).resolve().parents[1]
    result = run_behavioral_delta_gate(
        worktree_root,
        version="v0.0.0-verify",
        receipt_dir=str(tmp_path / "receipts"),
        write_receipt_file=True,
    )
    assert isinstance(result.ok, bool)
    assert "### Verified Live Delta" in result.verified_live_delta_markdown
    assert Path(result.receipt_path).is_file()
    saved = json.loads(Path(result.receipt_path).read_text(encoding="utf-8"))
    assert "capabilities" in saved
    assert "arch_map" in saved
    assert "cost" in saved
    assert "organ_delta" in saved
