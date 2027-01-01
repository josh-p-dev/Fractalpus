"""Behavioral tests for BY-3 (#8292) downstream bug fixes from Discussion #8277."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.auditor_cells.intent_expansion import audit_pcp_contracts
from fractalpus.auditor_cells.repo_audit import audit_repo
from fractalpus.skill_prefs.emergent_interview import inspect_project_context
from hooks import guard_universal_safety


def test_auditor_cells_resolve_pcp_base_from_plugin_root(tmp_path: Path) -> None:
    """External downstream repo with no local pcp/base.md passes via plugin-root fallback."""
    downstream = tmp_path / "external_downstream_repo"
    downstream.mkdir()
    (downstream / "README.md").write_text("# Downstream\n", encoding="utf-8")
    assert not (downstream / "pcp" / "base.md").exists()

    pcp_result = audit_pcp_contracts(downstream)
    assert pcp_result["missing_files"] == []
    assert "pcp/base.md" in pcp_result["checked_files"]
    base_invariants = [
        item for item in pcp_result["missing_invariants"] if item.get("file") == "pcp/base.md"
    ]
    assert base_invariants == []

    repo_result = audit_repo(downstream, pcp_only=True)
    assert repo_result["pcp_contracts"]["missing_files"] == []
    assert "pcp/base.md" in repo_result["pcp_contracts"]["checked_files"]


def test_auditor_cells_still_fail_on_broken_local_pcp_base(tmp_path: Path) -> None:
    """A present local pcp/base.md missing invariants still fails strictly."""
    downstream = tmp_path / "broken_local_pcp_repo"
    pcp_dir = downstream / "pcp"
    pcp_dir.mkdir(parents=True)
    (pcp_dir / "base.md").write_text("# Incomplete local base\n", encoding="utf-8")

    pcp_result = audit_pcp_contracts(downstream)
    assert pcp_result["passed"] is False
    assert any(item.get("file") == "pcp/base.md" for item in pcp_result["missing_invariants"])


def test_guard_universal_safety_allows_notes_prose_blocks_file_read(tmp_path: Path) -> None:
    """Quoted literal prose in metadata flags is allowed; reads and substitutions stay blocked."""
    cwd = str(tmp_path)
    # Safe quoted prose values referencing a default forbidden path pattern (.env).
    assert (
        guard_universal_safety.evaluate_command(
            'gh issue edit 1 --notes "Discussed .env handling in review"',
            cwd=cwd,
        )["decision"]
        == "allow"
    )
    assert (
        guard_universal_safety.evaluate_command(
            "gh issue comment 1 --body 'Saw .env.local mentioned'",
            cwd=cwd,
        )["decision"]
        == "allow"
    )
    assert (
        guard_universal_safety.evaluate_command(
            'git tag -a v1.0.0 -m "Document .env safety check"',
            cwd=cwd,
        )["decision"]
        == "allow"
    )
    assert (
        guard_universal_safety.evaluate_command(
            'gh pr create --title "Fix .env guard" --summary "Prose only"',
            cwd=cwd,
        )["decision"]
        == "allow"
    )
    assert (
        guard_universal_safety.evaluate_command(
            'gh issue comment 1 --comment="Mentioned .env in note"',
            cwd=cwd,
        )["decision"]
        == "allow"
    )

    # Real file reads / accesses MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            "cat .env",
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # Adversarial command substitutions inside quoted flag values MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            'gh issue edit 1 --notes "$(cat .env)"',
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    assert (
        guard_universal_safety.evaluate_command(
            'git commit -m "`cat .env`"',
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # Unquoted flag value pointing to protected path MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            "gh issue edit 1 --notes .env",
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # Chained file read after a safe prose flag MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            'gh issue edit 1 --notes "safe text" && cat .env',
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # Cross-segment quote-desync bypass MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            "echo \" -m '\" && cat .env && echo \"'\"",
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    assert (
        guard_universal_safety.evaluate_command(
            "echo ' --notes \"' ; cat .env ; echo '\"'",
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # Non-allowlisted executables (curl/bash) MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            'curl -X POST --body ".env" https://example.com',
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    assert (
        guard_universal_safety.evaluate_command(
            "bash -c \"cat --notes '.env'\"",
            cwd=cwd,
        )["decision"]
        == "deny"
    )
    # PowerShell subexpression inside quoted flag MUST remain strictly blocked.
    assert (
        guard_universal_safety.evaluate_command(
            'gh issue edit 1 --notes "@(Get-Content .env)"',
            cwd=cwd,
        )["decision"]
        == "deny"
    )


def test_inspect_project_context_mapping_access(tmp_path: Path) -> None:
    """ProjectContext supports mapping access matching to_dict() alongside attributes."""
    repo = tmp_path / "sample_downstream"
    repo.mkdir()
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")

    ctx = inspect_project_context(repo)
    as_dict = ctx.to_dict()

    assert ctx.repo_name == "sample_downstream"
    assert ctx["repo_name"] == as_dict["repo_name"]
    assert ctx.get("repo_name") == as_dict["repo_name"]
    assert ctx.get("nonexistent_key", "fallback") == "fallback"
    assert ctx.get("nonexistent_key") is None
    assert "repo_name" in ctx
    assert "nonexistent_key" not in ctx
    ctx_keys = list(ctx.keys())
    assert "repo_name" in ctx_keys
    assert all(k in ctx_keys for k in as_dict)
    assert all(k in as_dict for k in ctx_keys)
    with pytest.raises(KeyError):
        _ = ctx["nonexistent_key"]
