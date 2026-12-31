"""Behavioral hardening tests for merge-train semantic AST automerger and speculative merge-tree."""
from __future__ import annotations

import ast
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

from fractalpus.merge_train_cells.semantic_ast_automerger import (
    semantic_ast_merge_python,
)
from fractalpus.merge_train_cells.speculative_merge_tree import (
    _count_refs,
    _count_worktrees,
    _safe_extract_tar,
    run_speculative_cumulative_gate,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=tester", "-c", "user.email=tester@local", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.py").write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "b.py").write_text("def beta() -> int:\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "a.py", "b.py")
    _git(repo, "commit", "-m", "base commit")
    return repo


def _make_tar_with_member(info: tarfile.TarInfo, data: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        tf.addfile(info, io.BytesIO(data) if data else None)
    return buf.getvalue()


def test_semantic_ast_merge_rejects_non_string_inputs() -> None:
    res = semantic_ast_merge_python(None, "x = 1\n", "x = 1\n", emit_telemetry=False)  # type: ignore[arg-type]
    assert not res.merged
    assert any("invalid_input_type:base:NoneType" in c for c in res.conflicts)

    res2 = semantic_ast_merge_python("x = 1\n", b"x = 1\n", "x = 1\n", emit_telemetry=False)  # type: ignore[arg-type]
    assert not res2.merged
    assert any("invalid_input_type:ours:bytes" in c for c in res2.conflicts)


def test_semantic_ast_merge_fast_paths_and_disjoint_merge() -> None:
    base = "def a() -> int:\n    return 1\n\ndef b() -> int:\n    return 2\n"
    ours = "def a() -> int:\n    return 10\n\ndef b() -> int:\n    return 2\n"
    theirs = "def a() -> int:\n    return 1\n\ndef b() -> int:\n    return 20\n"

    ff_theirs = semantic_ast_merge_python(base, base, theirs, emit_telemetry=False)
    assert ff_theirs.merged
    assert ff_theirs.strategy == "fast_forward_theirs"
    assert ff_theirs.merged_source == theirs

    ff_ours = semantic_ast_merge_python(base, ours, base, emit_telemetry=False)
    assert ff_ours.merged
    assert ff_ours.strategy == "fast_forward_ours"
    assert ff_ours.merged_source == ours

    identical = semantic_ast_merge_python(base, ours, ours, emit_telemetry=False)
    assert identical.merged
    assert identical.strategy == "identical_sides"

    merged = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert merged.merged
    assert merged.merged_source is not None
    ast.parse(merged.merged_source)
    assert "return 10" in merged.merged_source
    assert "return 20" in merged.merged_source


def test_semantic_ast_merge_conflict_fails_closed() -> None:
    base = "def a() -> int:\n    return 1\n"
    ours = "def a() -> int:\n    return 2\n"
    theirs = "def a() -> int:\n    return 3\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert not res.merged
    assert res.merged_source is None
    assert len(res.conflicts) >= 1


def test_count_worktrees_and_refs_return_none_on_git_error(tmp_path: Path) -> None:
    non_repo = tmp_path / "not_a_repo"
    non_repo.mkdir()
    assert _count_worktrees(non_repo) is None
    assert _count_refs(non_repo) is None


def test_safe_extract_tar_rejects_special_and_escaping_members(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()

    # FIFO member must be rejected.
    fifo = tarfile.TarInfo(name="pipe")
    fifo.type = tarfile.FIFOTYPE
    with pytest.raises(ValueError, match="special tar member"):
        _safe_extract_tar(_make_tar_with_member(fifo), dest)

    # Character device must be rejected.
    chr_dev = tarfile.TarInfo(name="devnull")
    chr_dev.type = tarfile.CHRTYPE
    with pytest.raises(ValueError, match="special tar member"):
        _safe_extract_tar(_make_tar_with_member(chr_dev), dest)

    # Absolute symlink target must be rejected.
    abs_sym = tarfile.TarInfo(name="link")
    abs_sym.type = tarfile.SYMTYPE
    abs_sym.linkname = "/etc/passwd"
    with pytest.raises(ValueError, match="absolute link target"):
        _safe_extract_tar(_make_tar_with_member(abs_sym), dest)

    # Escaping hardlink target (relative to archive root) must be rejected.
    esc_lnk = tarfile.TarInfo(name="sub/hard")
    esc_lnk.type = tarfile.LNKTYPE
    esc_lnk.linkname = "../outside.txt"
    with pytest.raises(ValueError, match="escapes destination root"):
        _safe_extract_tar(_make_tar_with_member(esc_lnk), dest)


def test_speculative_cumulative_gate_deduplicates_and_quarantines(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)

    _git(repo, "checkout", "-b", "pr-clean-1", "main")
    (repo / "a.py").write_text("def alpha() -> int:\n    return 100\n", encoding="utf-8")
    _git(repo, "commit", "-am", "pr-clean-1")

    _git(repo, "checkout", "-b", "pr-clean-2", "main")
    (repo / "b.py").write_text("def beta() -> int:\n    return 200\n", encoding="utf-8")
    _git(repo, "commit", "-am", "pr-clean-2")

    _git(repo, "checkout", "-b", "pr-conflict", "main")
    (repo / "a.py").write_text("def alpha() -> int:\n    return 999\n", encoding="utf-8")
    _git(repo, "commit", "-am", "pr-conflict")

    _git(repo, "checkout", "main")

    # Duplicate refs should be deduplicated cleanly.
    dup_res = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr-clean-1", "pr-clean-1", "pr-clean-2"],
        verify_cmd=lambda _p: (0, "ok", ""),
    )
    assert dup_res.ok
    assert dup_res.requested_prs == ["pr-clean-1", "pr-clean-2"]
    assert dup_res.clean_prs == ["pr-clean-1", "pr-clean-2"]
    assert dup_res.leaked_worktrees == 0
    assert dup_res.leaked_refs == 0

    # Conflicting PR should be quarantined while clean PRs pass.
    q_res = run_speculative_cumulative_gate(
        repo,
        "main",
        ["pr-clean-1", "pr-clean-2", "pr-conflict"],
        verify_cmd=lambda _p: (0, "ok", ""),
    )
    assert not q_res.ok
    assert q_res.clean_prs == ["pr-clean-1", "pr-clean-2"]
    assert q_res.quarantined_prs == ["pr-conflict"]
    assert "a.py" in q_res.conflict_files
    assert q_res.leaked_worktrees == 0
    assert q_res.leaked_refs == 0
