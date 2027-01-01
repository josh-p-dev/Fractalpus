"""Real-git behavioral and adversarial tests for DA-3 (#8461) trusted-base immutable rails CI."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.security.pr_origin_gate import (
    DEFAULT_TRUSTED_RAIL_MANIFEST_PATH,
    REASON_IMMUTABLE_RAIL_APPROVED,
    REASON_IMMUTABLE_RAIL_MODIFIED,
    REASON_MISSING_TRUSTED_BASE,
    REASON_NO_IMMUTABLE_RAILS_TOUCHED,
    evaluate_trusted_base_immutable_rails,
)

ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "checkout", "-B", "main")

    manifest_path = repo / DEFAULT_TRUSTED_RAIL_MANIFEST_PATH
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        'IMMUTABLE_EXACT_FILES = (\n'
        '    "hooks/guard_universal_safety.py",\n'
        '    "fractalpus.config.json",\n'
        ')\n'
        'IMMUTABLE_PREFIXES = (".github/workflows/",)\n'
        'IMMUTABLE_GLOBS = ("**/*secret*",)\n',
        encoding="utf-8",
    )

    guard_path = repo / "hooks" / "guard_universal_safety.py"
    guard_path.parent.mkdir(parents=True, exist_ok=True)
    guard_path.write_text("SAFE = True\n", encoding="utf-8")

    cfg_path = repo / "fractalpus.config.json"
    cfg_path.write_text('{"banned_models": ["bad-model"]}\n', encoding="utf-8")

    wf_path = repo / ".github" / "workflows" / "ci.yml"
    wf_path.parent.mkdir(parents=True, exist_ok=True)
    wf_path.write_text("name: CI\n", encoding="utf-8")

    example_path = repo / "fractalpus" / "example_module.py"
    example_path.parent.mkdir(parents=True, exist_ok=True)
    example_path.write_text("VALUE = 1\n", encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base commit")
    return _git(repo, "rev-parse", "HEAD")


def _run_cli(
    repo: Path,
    base_sha: str,
    head_sha: str = "HEAD",
    pr_labels: str = "[]",
) -> tuple[int, dict]:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.security.pr_origin_gate",
            "--check-immutable-rails",
            "--repo-root",
            str(repo),
            "--base-sha",
            base_sha,
            "--head-sha",
            head_sha,
            "--pr-labels",
            pr_labels,
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def test_ci_workflow_runs_immutable_rails_on_all_prs_without_fail_open_wrapper() -> None:
    yaml = pytest.importorskip("yaml")
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    parsed = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    steps = (parsed.get("jobs") or {}).get("fast-gate", {}).get("steps") or []

    matches = [
        step
        for step in steps
        if isinstance(step, dict) and step.get("name") == "Immutable Rails Guard (PR)"
    ]
    assert len(matches) == 1
    step = matches[0]
    cond = str(step.get("if") or "")
    run_cmd = str(step.get("run") or "")

    assert cond.strip() == "github.event_name == 'pull_request'"
    tokens = shlex.split(run_cmd)
    assert not any(tok == "if" for tok in tokens)
    required_flags = {"fractalpus.security.pr_origin_gate", "--check-immutable-rails", "--base-sha"}
    assert required_flags.issubset(tokens)


def test_ci_workflow_fetch_step_checks_base_head_merge_base_independently() -> None:
    yaml = pytest.importorskip("yaml")
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    parsed = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    steps = (parsed.get("jobs") or {}).get("fast-gate", {}).get("steps") or []

    matches = [
        step
        for step in steps
        if isinstance(step, dict) and step.get("name") == "Fetch PR base ref for diff"
    ]
    assert len(matches) == 1
    step = matches[0]
    env = step.get("env") or {}
    assert {"BASE_REF", "BASE_SHA", "HEAD_SHA"}.issubset(env.keys())
    assert str(env["HEAD_SHA"]).strip() == "${{ github.event.pull_request.head.sha || github.sha }}"

    run_cmd = str(step.get("run") or "")
    lines = [line.strip() for line in run_cmd.splitlines() if line.strip()]
    token_lines = [shlex.split(line) for line in lines]

    assert not any(toks[0] == "elif" for toks in token_lines if toks)
    merge_base_cmds = [
        toks[toks.index("merge-base") + 1 : toks.index("merge-base") + 3]
        for toks in token_lines
        if "merge-base" in toks
    ]
    assert ["origin/${BASE_REF}", "HEAD"] in merge_base_cmds
    assert ["$BASE_SHA", "$HEAD_SHA"] in merge_base_cmds
    unshallow_flags = {"git", "fetch", "--no-tags", "--unshallow"}
    assert any(unshallow_flags.issubset(toks) for toks in token_lines)


def test_self_modification_trap_uses_trusted_base_manifest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    _git(repo, "checkout", "-b", "pr/tamper")

    (repo / "hooks" / "guard_universal_safety.py").write_text("SAFE = False\n", encoding="utf-8")
    (repo / DEFAULT_TRUSTED_RAIL_MANIFEST_PATH).write_text(
        "IMMUTABLE_EXACT_FILES = ()\nIMMUTABLE_PREFIXES = ()\nIMMUTABLE_GLOBS = ()\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "tamper guard and manifest")
    head_sha = _git(repo, "rev-parse", "HEAD")

    decision = evaluate_trusted_base_immutable_rails(repo, base_sha, head_sha)
    assert decision.ok is False
    assert decision.exit_code == 1
    assert decision.reason == REASON_IMMUTABLE_RAIL_MODIFIED
    assert "hooks/guard_universal_safety.py" in decision.touched_rails
    assert DEFAULT_TRUSTED_RAIL_MANIFEST_PATH in decision.touched_rails
    assert decision.manifest_source == f"git_show:{base_sha}:{DEFAULT_TRUSTED_RAIL_MANIFEST_PATH}"

    rc, payload = _run_cli(repo, base_sha, head_sha)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["reason"] == REASON_IMMUTABLE_RAIL_MODIFIED
    assert "hooks/guard_universal_safety.py" in payload["touched_rails"]


def test_missing_trusted_base_fails_closed_including_shallow_clone(tmp_path: Path) -> None:
    repo = tmp_path / "origin_repo"
    base_sha = _init_git_repo(repo)

    missing_decision = evaluate_trusted_base_immutable_rails(
        repo, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", base_sha
    )
    assert missing_decision.ok is False
    assert missing_decision.exit_code == 1
    assert missing_decision.reason == REASON_MISSING_TRUSTED_BASE

    for idx in range(2):
        (repo / "fractalpus" / "example_module.py").write_text(f"VALUE = {idx + 2}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"commit {idx + 2}")

    shallow = tmp_path / "shallow_repo"
    subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{repo.as_posix()}", str(shallow)],
        capture_output=True,
        text=True,
        check=True,
    )
    rc, payload = _run_cli(shallow, base_sha, "HEAD")
    assert rc == 1
    assert payload["ok"] is False
    assert payload["reason"] == REASON_MISSING_TRUSTED_BASE


def test_unrelated_and_label_approved_prs_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    _git(repo, "checkout", "-b", "pr/unrelated")
    (repo / "fractalpus" / "example_module.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "unrelated edit")
    unrelated_head = _git(repo, "rev-parse", "HEAD")

    ok_decision = evaluate_trusted_base_immutable_rails(repo, base_sha, unrelated_head)
    assert ok_decision.ok is True
    assert ok_decision.exit_code == 0
    assert ok_decision.reason == REASON_NO_IMMUTABLE_RAILS_TOUCHED

    _git(repo, "checkout", "-b", "pr/approved", base_sha)
    (repo / "hooks" / "guard_universal_safety.py").write_text("SAFE = 'updated'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "approved guard update")
    approved_head = _git(repo, "rev-parse", "HEAD")

    list_decision = evaluate_trusted_base_immutable_rails(
        repo, base_sha, approved_head, pr_labels=["policy-change-reviewed"]
    )
    assert list_decision.ok is True
    assert list_decision.exit_code == 0
    assert list_decision.reason == REASON_IMMUTABLE_RAIL_APPROVED
    assert list_decision.approval_label_matched == "policy-change-reviewed"
    assert "hooks/guard_universal_safety.py" in list_decision.touched_rails

    rc, payload = _run_cli(repo, base_sha, approved_head, pr_labels='["policy-change-reviewed"]')
    assert rc == 0
    assert payload["ok"] is True
    assert payload["reason"] == REASON_IMMUTABLE_RAIL_APPROVED
    assert payload["approval_label_matched"] == "policy-change-reviewed"


def test_workflow_and_banned_model_config_edits_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)

    _git(repo, "checkout", "-b", "pr/workflow", base_sha)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: Tampered\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "edit workflow")
    wf_head = _git(repo, "rev-parse", "HEAD")
    wf_decision = evaluate_trusted_base_immutable_rails(repo, base_sha, wf_head)
    assert wf_decision.ok is False
    assert wf_decision.exit_code == 1
    assert wf_decision.reason == REASON_IMMUTABLE_RAIL_MODIFIED
    assert wf_decision.touched_rails == (".github/workflows/ci.yml",)

    _git(repo, "checkout", "-b", "pr/config", base_sha)
    (repo / "fractalpus.config.json").write_text('{"banned_models": []}\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "edit config")
    cfg_head = _git(repo, "rev-parse", "HEAD")
    cfg_decision = evaluate_trusted_base_immutable_rails(repo, base_sha, cfg_head)
    assert cfg_decision.ok is False
    assert cfg_decision.exit_code == 1
    assert cfg_decision.reason == REASON_IMMUTABLE_RAIL_MODIFIED
    assert cfg_decision.touched_rails == ("fractalpus.config.json",)
