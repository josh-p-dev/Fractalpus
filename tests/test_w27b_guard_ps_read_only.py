"""Wave 27-B tests: PowerShell here-strings & read-only temp redirects in topology guard."""
from __future__ import annotations

from pathlib import Path

import pytest

try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module

_HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "fractal_topology_guard.py"


def _load_guard():
    return load_sibling_module(
        "fractal_topology_guard",
        base_dir=_HOOK_PATH.parent,
        cache_name="fractal_topology_guard_w27b",
    )


@pytest.fixture()
def guard():
    mod = _load_guard()
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()
    yield mod
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()


# ---------------------------------------------------------------------------
# Allowed at L0/L1 via _detect_shell_file_write_bypass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        '$body = @"\nRelease notes:\n- a > b\n- x -> y\n- k => v\n- flag=true\n"@; gh issue comment 616 --body $body',
        "$body = @'\nSingle-quoted body:\n- a > b\n- x -> y\n- k => v\n- flag=true\n'@; gh issue comment 616 --body $body",
        r"gh issue list --repo org/repo --json number > $env:TEMP\issues.json",
        r"gh issue view 616 --json body > $env:TMP\issue.json",
        "gh pr list --json number > /tmp/prs.json",
        "gh pr view 709 --json title > /tmp/pr.json",
        r"git log -n 5 --oneline > $env:TEMP\git.log",
        "git status -sb > /tmp/status.txt",
        r"git diff > $env:TEMP\diff.patch",
        "git show HEAD --stat > /tmp/show.txt",
    ],
)
def test_allowed_ps_herestring_and_readonly_temp_redirects(guard, tmp_path: Path, cmd: str) -> None:
    result = guard._detect_shell_file_write_bypass(cmd, [], tmp_path)
    assert result is None, f"Expected allowed command, got blocked target: {result!r}"


# ---------------------------------------------------------------------------
# Still Blocked at L0/L1 via _detect_shell_file_write_bypass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        'Set-Content scripts/org_bus.py "x"',
        "Out-File -FilePath scripts/org_bus.py",
        'echo "x" > scripts/org_bus.py',
        r'echo "x" > $env:TEMP\note.txt',
        "gh issue list --json number > scripts/org_bus.py",
        r"gh issue list --json number > $env:TEMP\..\scripts\org_bus.py",
        "gh issue list --json number > /tmp/../scripts/org_bus.py",
        '$body = @"\nhello\n"@; Set-Content scripts/org_bus.py $body',
    ],
)
def test_blocked_writes_and_traversal_redirects(guard, tmp_path: Path, cmd: str) -> None:
    result = guard._detect_shell_file_write_bypass(cmd, [], tmp_path)
    assert result is not None, f"Expected command to be blocked, but it was allowed: {cmd!r}"


def test_git_commit_still_blocked_for_l0_l1(guard) -> None:
    l0_commit = dict(guard._L0_OPS_PATTERNS)["git commit"]
    l1_commit = dict(guard._L1_EXECUTION_PATTERNS)["git commit"]
    assert l0_commit.search('git commit -m "bad"')
    assert l1_commit.search('git commit -m "bad"')
    assert not l0_commit.search("git status -sb")
    assert not l1_commit.search("git status -sb")
