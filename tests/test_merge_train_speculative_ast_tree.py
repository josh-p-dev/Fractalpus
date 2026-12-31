"""Real behavioral tests for speculative merge-tree & semantic AST automerger hardening (RT-2 #5970)."""
from __future__ import annotations

import ast
import io
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells.semantic_ast_automerger import (
    semantic_ast_merge_python,
)
from fractalpus.merge_train_cells.speculative_merge_tree import (
    _safe_extract_tar,
    run_speculative_cumulative_gate,
    synthesize_cumulative_merge_tree,
    verify_cumulative_tree,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "test-user")
    _git(repo, "config", "user.email", "test@local")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text("def base_fn():\n    return 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _commit_branch(repo: Path, base: str, branch: str, files: dict[str, str], msg: str) -> None:
    _git(repo, "checkout", "-B", branch, base)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", msg)
    _git(repo, "checkout", base)


def _exec_merged(source: str) -> dict[str, Any]:
    ast.parse(source)
    ns: dict[str, Any] = {}
    exec(compile(source, "<merged>", "exec"), ns)  # noqa: S102
    return ns


@pytest.mark.parametrize("bad_side", ["base", "ours", "theirs"])
def test_ast_merge_syntax_error_fails_closed(bad_side: str) -> None:
    valid = "def ok() -> int:\n    return 1\n"
    broken = "def broken(:\n    return 1\n"
    base = broken if bad_side == "base" else valid
    ours = broken if bad_side == "ours" else valid
    theirs = broken if bad_side == "theirs" else valid
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any(f"syntax_error:{bad_side}" in c for c in res.conflicts)


def test_ast_merge_identical_broken_sides_still_fail_closed() -> None:
    valid = "def ok() -> int:\n    return 1\n"
    broken = "def bad(:\n"
    res = semantic_ast_merge_python(valid, broken, broken, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any("syntax_error:ours" in c for c in res.conflicts)


def test_ast_merge_disjoint_functions_and_fast_forwards() -> None:
    base = "def a() -> int:\n    return 1\n\ndef b() -> int:\n    return 2\n"
    ours = base.replace("return 1", "return 10")
    theirs = base.replace("return 2", "return 20")

    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.merged_source is not None
    ns = _exec_merged(res.merged_source)
    assert ns["a"]() == 10
    assert ns["b"]() == 20

    ff_theirs = semantic_ast_merge_python(base, base, theirs, emit_telemetry=False)
    assert ff_theirs.merged is True
    assert ff_theirs.strategy == "fast_forward_theirs"
    assert ff_theirs.merged_source == theirs

    ff_ours = semantic_ast_merge_python(base, ours, base, emit_telemetry=False)
    assert ff_ours.merged is True
    assert ff_ours.strategy == "fast_forward_ours"
    assert ff_ours.merged_source == ours


def test_ast_merge_overlapping_and_signature_hazards_fail_closed() -> None:
    base = "def f(x: int) -> int:\n    return x\n\ndef caller() -> int:\n    return f(1)\n"
    ours_body = base.replace("return x", "return x + 1")
    theirs_body = base.replace("return x", "return x + 2")
    overlap = semantic_ast_merge_python(base, ours_body, theirs_body, emit_telemetry=False)
    assert overlap.merged is False
    assert "symbol_overlap:f" in overlap.conflicts

    ours_sig = base.replace("def f(x: int)", "def f(x: int, y: int)")
    theirs_caller = base.replace("return f(1)", "return f(1) + 10")
    hazard = semantic_ast_merge_python(base, ours_sig, theirs_caller, emit_telemetry=False)
    assert hazard.merged is False
    assert any("call_graph_hazard" in c and "f" in c for c in hazard.conflicts)


def test_speculative_tree_empty_pr_refs_returns_base_tree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_tree = _git(repo, "rev-parse", "main^{tree}")
    res = synthesize_cumulative_merge_tree(repo, "main", [])
    assert res.ok is True
    assert res.tree_oid == base_tree
    assert res.merged_refs == []

    gate = run_speculative_cumulative_gate(repo, "main", [], verify_cmd=lambda _p: (0, "", ""))
    assert gate.ok is True
    assert gate.clean_prs == []
    assert gate.quarantined_prs == []
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0


def test_speculative_tree_order_independent_disjoint_batch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    branches = ["pr_a", "pr_b", "pr_c", "pr_d"]
    for idx, name in enumerate(branches):
        _commit_branch(repo, "main", name, {f"pkg/m_{idx}.py": f"VAL = {idx}\n"}, f"add {name}")

    res_fwd = synthesize_cumulative_merge_tree(repo, "main", branches)
    res_rev = synthesize_cumulative_merge_tree(repo, "main", list(reversed(branches)))
    assert res_fwd.ok is True
    assert res_rev.ok is True
    assert res_fwd.tree_oid == res_rev.tree_oid


def test_speculative_tree_no_artificial_batch_size_cap(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    branches = [f"pr_{idx:02d}" for idx in range(12)]
    for idx, name in enumerate(branches):
        _commit_branch(repo, "main", name, {f"pkg/mod_{idx:02d}.py": f"VALUE = {idx}\n"}, name)

    gate = run_speculative_cumulative_gate(repo, "main", branches, verify_cmd=lambda _p: (0, "ok", ""))
    assert gate.ok is True
    assert gate.clean_prs == branches
    assert gate.quarantined_prs == []
    assert gate.bisect_steps == 0
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0


def test_speculative_tree_missing_ref_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_branch(repo, "main", "pr_ok", {"pkg/ok.py": "OK = True\n"}, "ok")
    gate = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr_ok", "does_not_exist"],
        verify_cmd=lambda _p: (0, "", ""),
    )
    assert gate.ok is False
    assert gate.failure_stage == "resolve_refs"
    assert gate.quarantined_prs == ["does_not_exist"]
    assert gate.clean_prs == ["pr_ok"]
    assert gate.leaked_worktrees == 0
    assert gate.leaked_refs == 0


def test_speculative_tree_verify_timeout_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_branch(repo, "main", "pr_slow", {"pkg/slow.py": "SLOW = True\n"}, "slow")
    res = verify_cumulative_tree(
        repo,
        "main",
        ["pr_slow"],
        verify_cmd=[sys.executable, "-c", "import time; time.sleep(5)"],
        timeout=1,
    )
    assert res.ok is False
    assert res.failure_stage == "verify_timeout"
    assert res.returncode == 124


def test_safe_extract_tar_rejects_path_traversal(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"nope"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="Path traversal"):
        _safe_extract_tar(buf.getvalue(), tmp_path / "dest")
