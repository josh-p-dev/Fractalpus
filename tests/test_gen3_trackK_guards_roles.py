"""Behavioral tests for Track K3 (#3937): external PR guard parity, 1-hop snipers, dynamic roles."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hooks import guard_universal_safety as gus
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation
from scripts import role_overlay

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout.strip()


def _init_external_repo(
    tmp_path: Path, *, origin_url: str = "https://github.com/acme/widget.git"
) -> tuple[Path, str]:
    repo = tmp_path / "ext_repo"
    repo.mkdir()
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial")
    _run_git(repo, "remote", "add", "origin", origin_url)
    _run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _run_git(repo, "checkout", "-b", "feat/demo")
    (repo / "README.md").write_text("hello world\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "feat: update readme")
    head_sha = _run_git(repo, "rev-parse", "HEAD")
    return repo, head_sha


def _write_ops_config(repo: Path, cfg: dict[str, Any]) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")


def _write_receipt(repo: Path, head_sha: str, payload: dict[str, Any] | str) -> Path:
    rec_dir = repo / ".ops" / "pre_pr_receipts"
    rec_dir.mkdir(parents=True, exist_ok=True)
    rec_path = rec_dir / f"{head_sha}.json"
    text = payload if isinstance(payload, str) else json.dumps(payload)
    rec_path.write_text(text, encoding="utf-8")
    return rec_path


def _check_pr_create(repo: Path, command: str) -> str | None:
    return gus._check_pre_pr_receipt_guard(command, str(repo), {}, {})


# ---------------------------------------------------------------------------
# 1. External-repo Python PR guard parity (#3859 / #3937)
# ---------------------------------------------------------------------------


def test_external_repo_pr_create_without_opt_in_allowed(tmp_path: Path) -> None:
    repo, _ = _init_external_repo(tmp_path)
    assert _check_pr_create(repo, 'gh pr create --title "t" --body "b"') is None
    assert _check_pr_create(repo, 'gh pr create -R acme/widget --title "t" --body "b"') is None
    assert _check_pr_create(repo, 'gh pr create -R other/repo --title "t" --body "b"') is None


def test_external_repo_pr_create_malformed_repo_flag_and_mismatched_gh_repo_blocked(
    tmp_path: Path,
) -> None:
    repo, _ = _init_external_repo(tmp_path)
    malformed = _check_pr_create(repo, 'gh pr create -R not-a-repo --title "t" --body "b"')
    assert malformed is not None and "Blocked" in malformed

    mismatched_env = _check_pr_create(
        repo, 'GH_REPO=other/repo gh pr create --title "t" --body "b"'
    )
    assert mismatched_env is not None and "Blocked" in mismatched_env


def test_external_repo_pr_create_corrupt_existing_receipt_blocked_without_opt_in(
    tmp_path: Path,
) -> None:
    repo, head_sha = _init_external_repo(tmp_path)
    _write_receipt(repo, head_sha, "{not valid json")
    reason = _check_pr_create(repo, 'gh pr create --title "t" --body "b"')
    assert reason is not None and "Blocked" in reason


def test_external_repo_pr_create_explicit_opt_in_requires_valid_receipt(tmp_path: Path) -> None:
    repo, head_sha = _init_external_repo(tmp_path)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": True}})

    missing = _check_pr_create(repo, 'gh pr create --title "t" --body "b"')
    assert missing is not None and "Blocked" in missing

    _write_receipt(
        repo,
        head_sha,
        {
            "head_sha": head_sha,
            "all_passed": True,
            "executed_checks": 1,
            "timestamp_utc": "2026-12-28T00:00:00Z",
        },
    )
    assert _check_pr_create(repo, 'gh pr create --title "t" --body "b"') is None


# ---------------------------------------------------------------------------
# 2. Kill #3: True 1-Hop Snipers (hooks/guards/l2_delegation.py)
# ---------------------------------------------------------------------------


def _make_l2_ctx(
    ws_root: Path,
    target_path: str,
    *,
    sniper: bool = False,
    sniper_files: list[str] | None = None,
    forbid_edit_levels: set[str] | None = None,
    l2_mode: str = "strict",
    soft_limit: int = 0,
    sniper_max_files: int = 3,
    cid: str = "l2-sniper-test-cid",
) -> GuardContext:
    payload: dict[str, Any] = {
        "conversation_id": cid,
        "workspace_paths": [str(ws_root)],
        "tool_name": "edit_file",
        "tool_input": {"Path": target_path},
        "sniper": sniper,
    }
    if sniper_files is not None:
        payload["sniper_files"] = sniper_files
    forbid = set(forbid_edit_levels or ())
    return GuardContext(
        payload=payload,
        ws_root=ws_root,
        topo={
            "l2_enforce_mode": l2_mode,
            "l2_direct_edit_soft_limit": soft_limit,
            "allowed_coordinator_edit_globs": [],
            "forbid_edit_levels": sorted(forbid),
        },
        tool_name="edit_file",
        args={"Path": target_path},
        harness="antigravity",
        level="L2",
        velocity_tier="M",
        forbid_edit_levels=forbid,
        law_val="strict",
        l2_mode=l2_mode,
        sniper_max_files=sniper_max_files,
        is_direct_edit=True,
        extracted_targets=[target_path],
    )


def _is_allowed(result: dict[str, Any] | None) -> bool:
    if result is None:
        return False
    return str(result.get("decision") or "").lower() == "allow"


def _is_denied(result: dict[str, Any] | None) -> bool:
    if result is None:
        return False
    return str(result.get("decision") or "").lower() == "deny"


@pytest.mark.parametrize("forbid_levels", [set(), {"L2"}])
def test_sniper_l2_allowed_on_declared_file_and_denied_outside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbid_levels: set[str],
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    allowed_file = ws / "src" / "target.py"
    allowed_file.parent.mkdir(parents=True)
    allowed_file.write_text("x = 1\n", encoding="utf-8")
    other_file = ws / "src" / "other.py"
    other_file.write_text("y = 2\n", encoding="utf-8")
    outside_file = tmp_path / "outside.py"
    outside_file.write_text("z = 3\n", encoding="utf-8")

    # Isolate per-conversation L2 state file under tmp_path.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    cid = f"sniper-cid-{len(forbid_levels)}"
    ctx_ok = _make_l2_ctx(
        ws,
        str(allowed_file),
        sniper=True,
        sniper_files=["src/target.py"],
        forbid_edit_levels=forbid_levels,
        cid=cid,
    )
    assert _is_allowed(check_edits_swarm_and_l2_delegation(ctx_ok))

    # Case-variant on Windows should also resolve canonically to the same declared file.
    if os.name == "nt":
        ctx_case = _make_l2_ctx(
            ws,
            str(allowed_file).upper(),
            sniper=True,
            sniper_files=["src/target.py"],
            forbid_edit_levels=forbid_levels,
            cid=cid,
        )
        assert _is_allowed(check_edits_swarm_and_l2_delegation(ctx_case))

    # File outside sniper_files must be strictly denied.
    ctx_other = _make_l2_ctx(
        ws,
        str(other_file),
        sniper=True,
        sniper_files=["src/target.py"],
        forbid_edit_levels=forbid_levels,
        cid=cid,
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_other))

    # Path traversal outside worktree must be strictly denied even if listed.
    ctx_escape = _make_l2_ctx(
        ws,
        str(ws / ".." / "outside.py"),
        sniper=True,
        sniper_files=["../outside.py", "src/target.py"],
        forbid_edit_levels=forbid_levels,
        cid=cid,
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_escape))

    # Sniper with empty sniper_files must fail closed.
    ctx_empty = _make_l2_ctx(
        ws,
        str(allowed_file),
        sniper=True,
        sniper_files=[],
        forbid_edit_levels=forbid_levels,
        cid=cid,
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_empty))

    # Non-sniper L2 must be strictly denied.
    ctx_non_sniper = _make_l2_ctx(
        ws,
        str(allowed_file),
        sniper=False,
        sniper_files=None,
        forbid_edit_levels=forbid_levels,
        cid=f"{cid}-non-sniper",
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_non_sniper))


# ---------------------------------------------------------------------------
# 3. Kill #4: Dynamic Role Discovery (scripts/role_overlay.py)
# ---------------------------------------------------------------------------


def test_dynamic_role_discovery_includes_blood_worker_and_drop_in_role(tmp_path: Path) -> None:
    roles_dir = REPO_ROOT / "pcp" / "roles"
    assert roles_dir.is_dir()

    reg = role_overlay.OverlayRegistry(tmp_path / "overlay_registry.json")
    discovered = role_overlay.discover_roles()
    assert "blood_worker" in discovered
    assert "blood_worker" in role_overlay.discover_roles_set()
    assert "blood_worker" in role_overlay._CORE_ROLES
    assert "blood_worker" in role_overlay._CORE_ROLES_SET
    assert "blood_worker" in reg._CORE_ROLES
    assert "registry" not in discovered

    custom_role = "tmp_pytest_dynamic_role_3937"
    custom_file = roles_dir / f"{custom_role}.md"
    assert not custom_file.exists()
    try:
        custom_file.write_text("# Temporary test role\n", encoding="utf-8")
        assert custom_role in role_overlay.discover_roles()
        assert custom_role in role_overlay.discover_roles_set()
        assert custom_role in role_overlay._CORE_ROLES
        assert custom_role in role_overlay._CORE_ROLES_SET
        assert custom_role in reg._CORE_ROLES

        fw = role_overlay.RoleBoundaryFirewall()
        assert fw.check({"role": custom_role, "instructions": "Follow scope"}).allowed is True
        unknown_verdict = fw.check(
            {"role": "definitely_nonexistent_role_xyz", "instructions": "Follow scope"}
        )
        assert unknown_verdict.allowed is False
    finally:
        if custom_file.exists():
            custom_file.unlink()

    assert custom_role not in role_overlay.discover_roles()
