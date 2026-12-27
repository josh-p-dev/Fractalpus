"""Real git-worktree behavioral tests for MG05 AST merge train wiring.

Covers the frozen cross-lane contract across Lanes A, B, and C:
  (a) 10+ concurrent branches with a real textual git merge conflict on
      disjoint Python symbols resolved semantically via Phase-4 AST merge.
  (b) 10+ concurrent branches with 1 true overlapping semantic conflict plus
      a disjoint AST conflict -> fail closed -> binary culprit bisection
      isolates ONLY the conflicting culprit and preserves semantic resolutions
      from the passing clean subset.
  (c) Jev 1.16 semantic drift gate (`off`, `advisory`, `gate` fail-closed).
  (d) `execute_merge_train_batch`, `dispatch_merge_train_cli`,
      `_format_compact_summary`, `_format_human_summary`, and `build_parser`.
  (e) `resolve_merge_conflicts_with_phase4_gate` and
      `run_phase4_semantic_gate(..., auto_resolve_conflicts=True)`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells.cli import build_parser
from fractalpus.merge_train_cells.formatting import (
    _format_compact_summary,
    _format_human_summary,
)
from fractalpus.merge_train_cells.git_exec import _cmd_from_argv
from fractalpus.merge_train_cells.train_runner import run_merge_train


_BASE_SHARED_PY = (
    "import math\n\n\n"
    "def base_helper(x: int) -> int:\n"
    "    return int(math.fabs(x))\n"
)

_ALPHA_SHARED_PY = (
    "import math\n"
    "import os\n\n\n"
    "def base_helper(x: int) -> int:\n"
    "    return int(math.fabs(x))\n\n\n"
    "def alpha_fn(name: str) -> str:\n"
    "    return os.path.basename(name)\n"
)

_BETA_SHARED_PY = (
    "import math\n"
    "import json\n\n\n"
    "def base_helper(x: int) -> int:\n"
    "    return int(math.fabs(x))\n\n\n"
    "def beta_fn(val: int) -> str:\n"
    '    return json.dumps({"v": val})\n'
)

_CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "MG05 Test")
    _git(repo, "config", "user.email", "mg05-test@fractalpus.invalid")


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", rel_path)
    _git(repo, "commit", "-m", message)


def _create_concurrent_disjoint_conflict_repo(
    repo: Path,
    *,
    extra_module_count: int = 8,
    include_core_py: bool = False,
) -> tuple[list[str], str]:
    """Create a real git repo with 2+extra_module_count branches.

    `feat/shared_alpha` and `feat/shared_beta` touch the exact same hunk
    locations in `pkg/shared.py` (imports and end-of-file function append) so
    a standard textual `git merge` genuinely conflicts while 3-way AST merge
    cleanly preserves both imports and both disjoint functions.
    """
    _init_repo(repo)
    _commit_file(repo, "pkg/__init__.py", "", "init package")
    _commit_file(repo, "pkg/shared.py", _BASE_SHARED_PY, "add base shared module")
    if include_core_py:
        _commit_file(
            repo,
            "pkg/core.py",
            "def compute(x: int) -> int:\n    return x + 1\n",
            "add core module",
        )
    initial_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    branches: list[str] = []

    _git(repo, "checkout", "-b", "feat/shared_alpha", initial_sha)
    _commit_file(repo, "pkg/shared.py", _ALPHA_SHARED_PY, "add alpha_fn")
    branches.append("feat/shared_alpha")

    _git(repo, "checkout", "-b", "feat/shared_beta", initial_sha)
    _commit_file(repo, "pkg/shared.py", _BETA_SHARED_PY, "add beta_fn")
    branches.append("feat/shared_beta")

    for i in range(extra_module_count):
        br = f"feat/mod_{i}"
        _git(repo, "checkout", "-b", br, initial_sha)
        _commit_file(
            repo,
            f"pkg/mod_{i}.py",
            f"def compute_{i}(x: int) -> int:\n    return x + {i}\n",
            f"add mod_{i}",
        )
        branches.append(br)

    _git(repo, "checkout", "main")
    return branches, initial_sha


def _force_jev_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear Jev credentials and ensure `is_configured()` returns False."""
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)

    from fractalpus.merge_train_cells._common import (
        _load_sibling_module,
        _resolve_scripts_dir,
    )

    try:
        scripts_jev = __import__("scripts.jev_adapter", fromlist=["is_configured"])
        monkeypatch.setattr(scripts_jev, "is_configured", lambda: False, raising=False)
    except Exception:
        pass

    try:
        sibling_jev = _load_sibling_module("jev_adapter", base_dir=_resolve_scripts_dir())
        monkeypatch.setattr(sibling_jev, "is_configured", lambda: False, raising=False)
    except Exception:
        pass


def _assert_no_conflict_markers(text: str) -> None:
    for marker in _CONFLICT_MARKERS:
        assert marker not in text, f"unexpected conflict marker {marker!r} found"


# ---------------------------------------------------------------------------
# (a) 10+ concurrent branches with disjoint Python textual conflict -> AST pass
#     and semantic_conflict_resolution=False fails closed
# ---------------------------------------------------------------------------


def test_ten_branch_concurrent_disjoint_conflict_resolves_semantically(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    extra_count = 8
    branches, _ = _create_concurrent_disjoint_conflict_repo(
        repo,
        extra_module_count=extra_count,
    )
    assert len(branches) >= 10

    verify_script = tmp_path / "verify_merged.py"
    lines = [
        "import importlib",
        "import os",
        "import sys",
        "sys.path.insert(0, os.getcwd())",
        "shared = importlib.import_module('pkg.shared')",
        "assert shared.base_helper(-5) == 5",
        "assert shared.alpha_fn('dir/file.txt') == 'file.txt'",
        "assert shared.beta_fn(7) == '{\"v\": 7}'",
    ]
    for i in range(extra_count):
        lines.append(
            f"assert importlib.import_module('pkg.mod_{i}').compute_{i}(10) == {10 + i}"
        )
    verify_script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    test_cmd = _cmd_from_argv([sys.executable, "-B", str(verify_script)])

    receipt = run_merge_train(
        branches=branches,
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd=test_cmd,
        dry_run=False,
        crosscheck=False,
        semantic_conflict_resolution=True,
        ast_merge_driver="builtin_ast",
        jev_drift_policy="off",
    )

    assert receipt["status"] == "pass", receipt.get("error_summary")
    assert receipt["failure_stage"] is None
    assert len(receipt["clean_branches"]) == len(branches)
    assert len(receipt["clean_branches"]) >= 10
    assert receipt["culprit_branches"] == []
    assert receipt["test_returncode"] == 0
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0

    sem_res = receipt["semantic_resolutions"]
    assert isinstance(sem_res, list) and len(sem_res) >= 1
    beta_entries = [entry for entry in sem_res if entry.get("branch") == "feat/shared_beta"]
    assert beta_entries, f"expected semantic resolution for feat/shared_beta, got {sem_res}"
    entry = beta_entries[0]
    assert entry["driver_used"] == "builtin_ast"
    assert "pkg/shared.py" in entry["merged_files"]
    assert entry["verdict"] == "MERGED_VERIFIED"

    # Confirm disabling semantic conflict resolution rejects the exact same textual conflict.
    disabled_receipt = run_merge_train(
        branches=branches,
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        semantic_conflict_resolution=False,
        jev_drift_policy="off",
    )

    assert disabled_receipt["status"] == "fail"
    assert disabled_receipt["failure_stage"] == "merge_conflict"
    assert "pkg/shared.py" in disabled_receipt["conflict_files"]
    assert disabled_receipt["semantic_resolutions"] == []
    assert disabled_receipt["leaked_worktrees"] == 0
    assert disabled_receipt["leaked_refs"] == 0


# ---------------------------------------------------------------------------
# (b) 10+ concurrent branches with 1 true overlapping semantic conflict +
#     disjoint AST conflict -> fail closed + exact 1-culprit isolation
# ---------------------------------------------------------------------------


def test_overlapping_conflict_with_disjoint_ast_merge_isolates_single_culprit(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    extra_count = 8
    clean_branches, initial_sha = _create_concurrent_disjoint_conflict_repo(
        repo,
        extra_module_count=extra_count,
        include_core_py=True,
    )
    expected_clean = [
        "feat/shared_alpha",
        "feat/shared_beta",
        *[f"feat/mod_{i}" for i in range(extra_count)],
    ]
    assert set(clean_branches) == set(expected_clean)

    culprit = "feat/culprit_compute"
    _git(repo, "checkout", "-b", culprit, initial_sha)
    _commit_file(
        repo,
        "pkg/core.py",
        "def compute(x: int) -> int:\n    return x * 999\n",
        "culprit incompatible edit to compute",
    )

    # Advance main with an incompatible edit to the same function body so ONLY
    # `feat/culprit_compute` conflicts with `main`.
    _git(repo, "checkout", "main")
    _commit_file(
        repo,
        "pkg/core.py",
        "def compute(x: int) -> int:\n    return x + 42\n",
        "main incompatible edit to compute",
    )

    all_branches = [*clean_branches[:2], culprit, *clean_branches[2:]]
    assert set(all_branches) == set(expected_clean) | {culprit}

    receipt = run_merge_train(
        branches=all_branches,
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        semantic_conflict_resolution=True,
        ast_merge_driver="builtin_ast",
        jev_drift_policy="off",
    )

    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "merge_conflict"
    assert isinstance(receipt["semantic_merge_repair_packet"], dict)
    assert receipt["semantic_merge_repair_packet"]
    assert "pkg/core.py" in receipt["conflict_files"]
    assert receipt["culprit_branches"] == [culprit]
    assert receipt["clean_branches"] == clean_branches
    assert receipt["bisect_steps"] >= 1
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0

    sem_res = receipt["semantic_resolutions"]
    assert isinstance(sem_res, list) and len(sem_res) >= 1
    assert any(
        entry.get("branch") == "feat/shared_beta"
        and "pkg/shared.py" in (entry.get("merged_files") or [])
        and entry.get("verdict") == "MERGED_VERIFIED"
        for entry in sem_res
    )


# ---------------------------------------------------------------------------
# (c) Jev 1.16 semantic drift gate (`off`, `advisory`, `gate` fail-closed)
# ---------------------------------------------------------------------------


def test_jev_semantic_drift_gate_policies_direct(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.merge_train_cells.astra_and_jev import (
        evaluate_jev_semantic_drift_gate,
    )

    _force_jev_unconfigured(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo)
    ops_cfg = repo / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(
        json.dumps({"jev": {"enabled": True, "live_hooks": {"semantic_drift": True}}}),
        encoding="utf-8",
    )
    _commit_file(repo, "mod.py", "def f() -> int:\n    return 1\n", "init")

    off_res = evaluate_jev_semantic_drift_gate(
        repo_root=repo,
        base="main",
        branches=["feat/a"],
        touched_files=["mod.py"],
        ast_findings=[],
        diff_text="",
        policy="off",
    )
    assert off_res["enabled"] is False
    assert off_res["policy"] == "off"
    assert off_res["verdict"] == "skipped"
    assert off_res["blocked"] is False

    adv_res = evaluate_jev_semantic_drift_gate(
        repo_root=repo,
        base="main",
        branches=["feat/a"],
        touched_files=["mod.py"],
        ast_findings=[],
        diff_text="+def g(): return 2\n",
        policy="advisory",
    )
    assert adv_res["enabled"] is True
    assert adv_res["policy"] == "advisory"
    assert adv_res["verdict"] == "unconfigured"
    assert adv_res["blocked"] is False

    gate_res = evaluate_jev_semantic_drift_gate(
        repo_root=repo,
        base="main",
        branches=["feat/a"],
        touched_files=["mod.py"],
        ast_findings=[],
        diff_text="+def g(): return 2\n",
        policy="gate",
    )
    assert gate_res["enabled"] is True
    assert gate_res["policy"] == "gate"
    assert gate_res["verdict"] == "unconfigured"
    assert gate_res["blocked"] is True


def test_run_merge_train_jev_drift_gate_fails_closed_when_unconfigured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_jev_unconfigured(monkeypatch)
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    _init_repo(repo)
    ops_cfg = repo / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(
        json.dumps({"jev": {"enabled": True, "live_hooks": {"semantic_drift": True}}}),
        encoding="utf-8",
    )
    _commit_file(repo, "pkg/__init__.py", "", "init")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-b", "feat/clean", base_sha)
    _commit_file(repo, "pkg/clean.py", "def clean() -> int:\n    return 1\n", "add clean")
    _git(repo, "checkout", "main")

    gate_receipt = run_merge_train(
        branches=["feat/clean"],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        jev_drift_policy="gate",
    )
    assert gate_receipt["status"] == "fail"
    assert gate_receipt["failure_stage"] == "jev_semantic_drift"
    assert isinstance(gate_receipt["jev_drift_result"], dict)
    assert gate_receipt["jev_drift_result"]["blocked"] is True
    assert gate_receipt["jev_drift_result"]["policy"] == "gate"
    assert gate_receipt["jev_drift_result"]["verdict"] == "unconfigured"
    assert gate_receipt["leaked_worktrees"] == 0
    assert gate_receipt["leaked_refs"] == 0

    adv_receipt = run_merge_train(
        branches=["feat/clean"],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        jev_drift_policy="advisory",
    )
    assert adv_receipt["status"] == "pass"
    assert isinstance(adv_receipt["jev_drift_result"], dict)
    assert adv_receipt["jev_drift_result"]["verdict"] == "unconfigured"
    assert adv_receipt["jev_drift_result"]["blocked"] is False


# ---------------------------------------------------------------------------
# (d) execute_merge_train_batch, dispatch_merge_train_cli, summaries, parser
# ---------------------------------------------------------------------------


def test_execute_merge_train_batch_and_summaries_live(tmp_path: Path) -> None:
    from fractalpus.merge_train_cells.risk_and_tests import execute_merge_train_batch

    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    branches, _ = _create_concurrent_disjoint_conflict_repo(
        repo,
        extra_module_count=2,
    )

    out = execute_merge_train_batch(
        branches=branches,
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        semantic_conflict_resolution=True,
        ast_merge_driver="builtin_ast",
        jev_drift_policy="off",
    )

    assert out["status"] == "pass"
    receipt = out["receipt"]
    assert receipt["status"] == "pass"
    assert len(receipt["semantic_resolutions"]) >= 1
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0

    compact = out["compact_summary"]
    assert compact == _format_compact_summary(receipt)
    assert compact["semantic_resolutions_count"] >= 1
    assert compact["jev_drift_verdict"] == "skipped"
    assert len(json.dumps(compact).encode("utf-8")) < 2048

    human = out["human_summary"]
    assert human == _format_human_summary(receipt)
    assert f"semantic_resolutions={len(receipt['semantic_resolutions'])}" in human
    assert "jev_drift_verdict=skipped" in human


def test_dispatch_merge_train_cli_json_and_parser_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.merge_train_cells.risk_and_tests import dispatch_merge_train_cli

    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    branches, _ = _create_concurrent_disjoint_conflict_repo(
        repo,
        extra_module_count=2,
    )

    rc = dispatch_merge_train_cli([
        "run",
        "--branches",
        *branches,
        "--base",
        "main",
        "--repo-root",
        str(repo),
        "--worktree-root",
        str(wt_root),
        "--test-cmd",
        "",
        "--no-crosscheck",
        "--ast-merge-driver",
        "auto",
        "--jev-drift-policy",
        "off",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "pass"
    assert "semantic_resolutions" in payload
    assert "semantic_merge_repair_packet" in payload
    assert "jev_drift_result" in payload
    assert payload["jev_drift_result"]["verdict"] == "skipped"
    assert len(payload["semantic_resolutions"]) >= 1

    # Parser flag coverage
    parser = build_parser()
    defaults = parser.parse_args(["run", "--branches", "feat/a"])
    assert defaults.semantic_conflict_resolution is True
    assert defaults.ast_merge_driver == "auto"
    assert defaults.jev_drift_policy == "advisory"

    disabled = parser.parse_args(
        ["run", "--branches", "feat/a", "--no-semantic-conflict-resolution"]
    )
    assert disabled.semantic_conflict_resolution is False

    for drv in ("auto", "builtin_ast", "mergiraf", "weave"):
        parsed = parser.parse_args(
            ["run", "--branches", "feat/a", "--ast-merge-driver", drv]
        )
        assert parsed.ast_merge_driver == drv
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--branches", "feat/a", "--ast-merge-driver", "invalid"])

    for pol in ("off", "advisory", "gate"):
        parsed = parser.parse_args(
            ["run", "--branches", "feat/a", "--jev-drift-policy", pol]
        )
        assert parsed.jev_drift_policy == pol
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--branches", "feat/a", "--jev-drift-policy", "invalid"])

    with pytest.raises(SystemExit) as exc_info:
        dispatch_merge_train_cli(["--help"])
    assert exc_info.value.code == 0


# ---------------------------------------------------------------------------
# (e) resolve_merge_conflicts_with_phase4_gate &
#     run_phase4_semantic_gate(..., auto_resolve_conflicts=True)
# ---------------------------------------------------------------------------


def _setup_in_progress_disjoint_conflict(repo: Path) -> str:
    """Leave `repo` in an in-progress git merge conflict on disjoint functions."""
    _init_repo(repo)
    _commit_file(repo, "pkg/__init__.py", "", "init")
    _commit_file(repo, "pkg/shared.py", _BASE_SHARED_PY, "base shared")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-b", "feat/beta", base_sha)
    _commit_file(repo, "pkg/shared.py", _BETA_SHARED_PY, "add beta_fn")

    _git(repo, "checkout", "main")
    _commit_file(repo, "pkg/shared.py", _ALPHA_SHARED_PY, "add alpha_fn")

    merge_proc = _git(repo, "merge", "--no-ff", "--no-edit", "feat/beta", check=False)
    assert merge_proc.returncode != 0, "expected real textual git merge conflict"
    unmerged = _git(repo, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
    assert "pkg/shared.py" in unmerged
    return "pkg/shared.py"


def _setup_in_progress_overlapping_conflict(repo: Path) -> str:
    """Leave `repo` in an in-progress git merge conflict on the same function body."""
    _init_repo(repo)
    _commit_file(repo, "pkg/__init__.py", "", "init")
    _commit_file(
        repo,
        "pkg/core.py",
        "def compute(x: int) -> int:\n    return x + 1\n",
        "base core",
    )
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-b", "feat/theirs", base_sha)
    _commit_file(
        repo,
        "pkg/core.py",
        "def compute(x: int) -> int:\n    return x * 10\n",
        "theirs incompatible edit",
    )

    _git(repo, "checkout", "main")
    _commit_file(
        repo,
        "pkg/core.py",
        "def compute(x: int) -> int:\n    return x + 100\n",
        "ours incompatible edit",
    )

    merge_proc = _git(repo, "merge", "--no-ff", "--no-edit", "feat/theirs", check=False)
    assert merge_proc.returncode != 0, "expected real overlapping git merge conflict"
    unmerged = _git(repo, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
    assert "pkg/core.py" in unmerged
    return "pkg/core.py"


def test_resolve_merge_conflicts_with_phase4_gate_disjoint_and_overlapping(
    tmp_path: Path,
) -> None:
    from fractalpus.autopilot.phase4_cells.gate_runner import (
        resolve_merge_conflicts_with_phase4_gate,
    )

    disjoint_repo = tmp_path / "disjoint_repo"
    rel_path = _setup_in_progress_disjoint_conflict(disjoint_repo)

    res = resolve_merge_conflicts_with_phase4_gate(
        disjoint_repo,
        driver="builtin_ast",
        stage_resolved=True,
        run_cone_tests=False,
    )
    assert res.ok is True
    assert res.verdict == "MERGED_VERIFIED"
    assert rel_path in res.merged_files
    merged_text = (disjoint_repo / rel_path).read_text(encoding="utf-8")
    _assert_no_conflict_markers(merged_text)
    assert "def alpha_fn(" in merged_text
    assert "def beta_fn(" in merged_text
    assert _git(disjoint_repo, "diff", "--name-only", "--diff-filter=U").stdout.strip() == ""
    staged = _git(disjoint_repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert rel_path in staged

    overlap_repo = tmp_path / "overlap_repo"
    _setup_in_progress_overlapping_conflict(overlap_repo)

    bad_res = resolve_merge_conflicts_with_phase4_gate(
        overlap_repo,
        driver="builtin_ast",
        stage_resolved=True,
        run_cone_tests=False,
    )
    assert bad_res.ok is False
    assert isinstance(bad_res.repair_packet, dict)
    assert bad_res.repair_packet


def test_run_phase4_semantic_gate_auto_resolve_conflicts(tmp_path: Path) -> None:
    from fractalpus.autopilot.phase4_cells.gate_runner import run_phase4_semantic_gate

    disjoint_repo = tmp_path / "disjoint_repo"
    rel_path = _setup_in_progress_disjoint_conflict(disjoint_repo)

    gate_res = run_phase4_semantic_gate(
        disjoint_repo,
        [rel_path],
        auto_resolve_conflicts=True,
        ast_merge_driver="builtin_ast",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert gate_res.passed is True
    assert gate_res.verdict == "PASS"
    merged_text = (disjoint_repo / rel_path).read_text(encoding="utf-8")
    _assert_no_conflict_markers(merged_text)
    assert "def alpha_fn(" in merged_text
    assert "def beta_fn(" in merged_text
    assert _git(disjoint_repo, "diff", "--name-only", "--diff-filter=U").stdout.strip() == ""

    overlap_repo = tmp_path / "overlap_repo"
    overlap_path = _setup_in_progress_overlapping_conflict(overlap_repo)

    bad_gate = run_phase4_semantic_gate(
        overlap_repo,
        [overlap_path],
        auto_resolve_conflicts=True,
        ast_merge_driver="builtin_ast",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert bad_gate.passed is False
    assert isinstance(bad_gate.repair_packet, dict)
    assert bad_gate.repair_packet


# ---------------------------------------------------------------------------
# (f) Fail-closed behavioral regressions (divergent imports, git discovery,
#     malformed Jev response, dry-run / operator-disabled Jev skip)
# ---------------------------------------------------------------------------


def test_divergent_import_binding_fails_closed(tmp_path: Path) -> None:
    from fractalpus.autopilot.phase4_cells.git_conflict_resolver import (
        resolve_git_conflicts_semantically,
    )

    base_src = "import math as helper\n\n\ndef compute(x: int) -> int:\n    return x + 1\n"
    os_src = "import os as helper\n\n\ndef compute(x: int) -> int:\n    return x + 1\n"
    json_src = "import json as helper\n\n\ndef compute(x: int) -> int:\n    return x + 1\n"

    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    _init_repo(repo)
    _commit_file(repo, "pkg/__init__.py", "", "init package")
    _commit_file(repo, "pkg/shared.py", base_src, "add base shared module")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-b", "feat/imp_os", base_sha)
    _commit_file(repo, "pkg/shared.py", os_src, "bind helper to os")

    _git(repo, "checkout", "-b", "feat/imp_json", base_sha)
    _commit_file(repo, "pkg/shared.py", json_src, "bind helper to json")

    _git(repo, "checkout", "main")

    receipt = run_merge_train(
        branches=["feat/imp_os", "feat/imp_json"],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
        semantic_conflict_resolution=True,
        ast_merge_driver="builtin_ast",
        jev_drift_policy="off",
    )

    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "merge_conflict"
    assert receipt["semantic_resolutions"] == []
    assert "pkg/shared.py" in receipt["conflict_files"]
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0

    # Direct in-progress git merge conflict check.
    conflict_repo = tmp_path / "conflict_repo"
    _init_repo(conflict_repo)
    _commit_file(conflict_repo, "pkg/__init__.py", "", "init package")
    _commit_file(conflict_repo, "pkg/shared.py", base_src, "add base shared module")
    c_base_sha = _git(conflict_repo, "rev-parse", "HEAD").stdout.strip()

    _git(conflict_repo, "checkout", "-b", "feat/imp_os", c_base_sha)
    _commit_file(conflict_repo, "pkg/shared.py", os_src, "bind helper to os")

    _git(conflict_repo, "checkout", "-b", "feat/imp_json", c_base_sha)
    _commit_file(conflict_repo, "pkg/shared.py", json_src, "bind helper to json")

    _git(conflict_repo, "checkout", "main")
    _git(conflict_repo, "merge", "--no-ff", "--no-edit", "feat/imp_os")
    merge_proc = _git(
        conflict_repo,
        "merge",
        "--no-ff",
        "--no-edit",
        "feat/imp_json",
        check=False,
    )
    assert merge_proc.returncode != 0
    unmerged = _git(conflict_repo, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
    assert "pkg/shared.py" in unmerged

    res = resolve_git_conflicts_semantically(
        conflict_repo,
        driver="builtin_ast",
        stage_resolved=True,
        run_cone_tests=False,
    )
    assert res.ok is False
    assert res.verdict != "MERGED_VERIFIED"


def test_git_discovery_failure_fails_closed(tmp_path: Path) -> None:
    from fractalpus.autopilot.phase4_cells.gate_runner import run_phase4_semantic_gate
    from fractalpus.autopilot.phase4_cells.git_conflict_resolver import (
        resolve_git_conflicts_semantically,
    )

    missing = tmp_path / "does_not_exist"
    assert not missing.exists()

    gate_res = run_phase4_semantic_gate(
        missing,
        [],
        auto_resolve_conflicts=True,
        ast_merge_driver="builtin_ast",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert gate_res.passed is False
    assert gate_res.verdict != "PASS"
    assert gate_res.stages["stage0_conflict_resolution"]["ok"] is False
    assert isinstance(gate_res.repair_packet, dict) and gate_res.repair_packet

    res = resolve_git_conflicts_semantically(
        missing,
        driver="builtin_ast",
        run_cone_tests=False,
    )
    assert res.ok is False
    assert res.verdict != "MERGED_VERIFIED"


def test_malformed_jev_response_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.merge_train_cells._common import (
        _load_sibling_module,
        _resolve_scripts_dir,
    )
    from fractalpus.merge_train_cells.astra_and_jev import (
        evaluate_jev_semantic_drift_gate,
    )

    repo = tmp_path / "repo"
    _init_repo(repo)
    _commit_file(repo, "mod.py", "def f() -> int:\n    return 1\n", "init")

    scripts_dir = _resolve_scripts_dir()
    jev_adapter = _load_sibling_module("jev_adapter", base_dir=scripts_dir)
    jev_gates = _load_sibling_module("jev_gates", base_dir=scripts_dir)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(
        jev_gates,
        "evaluate_pr_gate",
        lambda **kwargs: {"jev_status": "ok", "jev_invoked": False},
    )

    res = evaluate_jev_semantic_drift_gate(
        repo_root=repo,
        base="main",
        branches=["feat/a"],
        touched_files=["mod.py"],
        ast_findings=[],
        diff_text="+def g(): return 2\n",
        policy="gate",
    )
    assert res["blocked"] is True
    assert res["verdict"] == "fail"


def test_dry_run_and_operator_disabled_skip_hosted_jev(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.merge_train_cells._common import (
        _load_sibling_module,
        _resolve_scripts_dir,
    )

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))

    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt"
    _init_repo(repo)
    _commit_file(repo, "pkg/__init__.py", "", "init package")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-b", "feat/clean", base_sha)
    _commit_file(repo, "pkg/clean.py", "def clean() -> int:\n    return 1\n", "add clean")
    _git(repo, "checkout", "main")

    scripts_dir = _resolve_scripts_dir()
    jev_adapter = _load_sibling_module("jev_adapter", base_dir=scripts_dir)
    jev_gates = _load_sibling_module("jev_gates", base_dir=scripts_dir)

    calls: list[dict[str, Any]] = []

    def _record_evaluate_pr_gate(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {"jev_status": "ok", "jev_invoked": True, "verdict": "pass"}

    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(jev_gates, "evaluate_pr_gate", _record_evaluate_pr_gate)

    # (a) dry_run=True under default jev_drift_policy ("advisory")
    dry_receipt = run_merge_train(
        branches=["feat/clean"],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=True,
        crosscheck=False,
    )
    assert calls == []
    assert isinstance(dry_receipt["jev_drift_result"], dict)
    assert dry_receipt["jev_drift_result"]["verdict"] == "skipped"
    assert dry_receipt["jev_drift_result"]["blocked"] is False

    # (b) dry_run=False with no Jev hook flags enabled in repo or isolated home
    live_receipt = run_merge_train(
        branches=["feat/clean"],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
        test_cmd="",
        dry_run=False,
        crosscheck=False,
    )
    assert calls == []
    assert isinstance(live_receipt["jev_drift_result"], dict)
    assert live_receipt["jev_drift_result"]["verdict"] == "skipped"
    assert live_receipt["jev_drift_result"]["blocked"] is False
