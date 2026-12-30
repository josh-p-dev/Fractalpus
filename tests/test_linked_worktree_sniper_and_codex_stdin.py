"""Live behavioral tests for Issue #4809:

1. Linked-worktree ``--sniper-file`` path validation via
   ``validate_sniper_files_for_root`` and ``prepare_launch_one_context``.
2. Large (>40 KB) and small (<1 KB) UTF-8 prompt delivery via
   ``fractalpus.astra_pool.dispatcher._run_one`` using a real subprocess probe.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import subprocess
import sys
import types

import pytest

from fractalpus.astra_pool.dispatcher import (
    WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES,
    AstraMissionSpec,
    _run_one,
)
from fractalpus.bus.launch_cells.single_prepare import prepare_launch_one_context
from fractalpus.bus.launch_cells.worktree_and_gh import validate_sniper_files_for_root


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )


def _create_repo_with_linked_worktree(
    tmp_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    primary = tmp_path / "primary_repo"
    linked = tmp_path / "linked_worktree"
    primary.mkdir()
    _git(primary, "init")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test User")
    (primary / "README.md").write_text("# primary\n", encoding="utf-8")
    _git(primary, "add", "README.md")
    _git(primary, "commit", "-m", "initial commit")
    _git(primary, "worktree", "add", "-b", "wt-sniper-test", str(linked))
    return primary, linked


def _make_launch_args(
    *,
    repo_root: pathlib.Path,
    brief_file: pathlib.Path,
    output_dir: pathlib.Path,
    sniper_files: list[str],
) -> argparse.Namespace:
    return argparse.Namespace(
        slot="sniper-wt-4809",
        title="Sniper linked worktree test",
        repo_root=str(repo_root),
        output_dir=str(output_dir),
        brief_file=str(brief_file),
        handoff_from_cid="",
        handoff_file="",
        tags="",
        level="",
        role="",
        goal=None,
        sniper=True,
        sniper_file=sniper_files,
        owned_glob=[],
        no_worktree=True,
        no_gh_issue=True,
        gh_issue="",
        gh_repo="",
        epic="",
        issue="",
        allow_peer_takeover=False,
        ignore_disk_guard=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        disable_worktree_pool=True,
        wave_id="wave-4809",
        parent_cid="human",
        allow_unverified_parent=False,
        project_id="fractalpus-test",
        shifts_dir="",
        retire_old_cid="",
        allow_l0_model=False,
        model="",
        effort="",
        tier="",
        force=False,
        dry_run=True,
        no_launch=True,
    )


def test_linked_worktree_sniper_file_validation_and_prepare(tmp_path: pathlib.Path) -> None:
    primary, linked = _create_repo_with_linked_worktree(tmp_path)
    try:
        wt_only = linked / "src" / "only_in_worktree.py"
        wt_only.parent.mkdir(parents=True, exist_ok=True)
        wt_only.write_text("VALUE = 4809\n", encoding="utf-8")

        assert wt_only.is_file()
        assert not (primary / "src" / "only_in_worktree.py").exists()

        # Direct helper validation against linked worktree root.
        assert validate_sniper_files_for_root(["src/only_in_worktree.py"], linked) == [
            "src/only_in_worktree.py"
        ]

        # Path traversal, absolute paths, and missing files must be rejected.
        with pytest.raises(ValueError, match=r"\.\."):
            validate_sniper_files_for_root(["../escape.py"], linked)
        with pytest.raises(ValueError, match="absolute"):
            validate_sniper_files_for_root([str(wt_only.resolve())], linked)
        with pytest.raises(ValueError, match="does not exist"):
            validate_sniper_files_for_root(["src/does_not_exist.py"], linked)

        # End-to-end prepare_launch_one_context using real org_bus module.
        import fractalpus.org_bus as ob

        brief_file = tmp_path / "brief.md"
        brief_file.write_text("Scoped sniper fix inside linked worktree.\n", encoding="utf-8")
        output_dir = tmp_path / "out"
        args = _make_launch_args(
            repo_root=linked,
            brief_file=brief_file,
            output_dir=output_dir,
            sniper_files=["src/only_in_worktree.py"],
        )
        ctx = prepare_launch_one_context(args, ob=ob)
        assert isinstance(ctx, dict)
        assert "exit_code" not in ctx
        assert ctx["sniper_files"] == ["src/only_in_worktree.py"]

        # Reject invalid paths through prepare_launch_one_context as well.
        for bad_file in ("../escape.py", str(wt_only.resolve()), "src/does_not_exist.py"):
            bad_args = _make_launch_args(
                repo_root=linked,
                brief_file=brief_file,
                output_dir=output_dir,
                sniper_files=[bad_file],
            )
            with pytest.raises((ob.BusUserError, ValueError)):
                prepare_launch_one_context(bad_args, ob=ob)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked)],
            cwd=primary,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


def _write_stdin_probe(tmp_path: pathlib.Path) -> pathlib.Path:
    probe = tmp_path / "stdin_probe.py"
    probe.write_text(
        """
import hashlib
import pathlib
import sys

out_path = pathlib.Path(sys.argv[1])
data = sys.stdin.buffer.read()
digest = hashlib.sha256(data).hexdigest()
out_path.write_text(
    f"Verdict: PASS\\nBYTE_LEN={len(data)}\\nSHA256={digest}\\n",
    encoding="utf-8",
)
""".lstrip(),
        encoding="utf-8",
    )
    return probe


def _make_stub_portable(probe_script: pathlib.Path) -> types.SimpleNamespace:
    def build_codex_argv(*, output_path: pathlib.Path, **_kwargs: object) -> list[str]:
        return [sys.executable, str(probe_script), str(output_path), "-"]

    def kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.kill()

    return types.SimpleNamespace(
        DEFAULT_MODEL="gemini-4-neon-medium",
        DEFAULT_EFFORT="low",
        jev_gates=None,
        build_codex_argv=build_codex_argv,
        _kill_process_tree=kill_process_tree,
    )


def _run_probe_prompt(
    tmp_path: pathlib.Path,
    *,
    slot: str,
    prompt: str,
) -> tuple[dict[str, object], str, pathlib.Path]:
    probe_script = _write_stdin_probe(tmp_path)
    portable = _make_stub_portable(probe_script)
    cwd = tmp_path / f"cwd_{slot}"
    cwd.mkdir(parents=True, exist_ok=True)
    output_path = tmp_path / f"out_{slot}" / "report.md"
    ledger = tmp_path / f"ledger_{slot}.jsonl"
    mission = AstraMissionSpec(
        slot=slot,
        mode="audit",
        cwd=cwd,
        prompt=prompt,
        model="gemini-4-neon-medium",
        effort="low",
        output_path=output_path,
        timeout_s=30,
    )
    result = _run_one(
        mission,
        portable,  # type: ignore[arg-type]
        pathlib.Path(sys.executable),
        ledger,
        "wave-4809",
    )
    report_text = output_path.read_text(encoding="utf-8") if output_path.is_file() else ""
    return result, report_text, output_path.parent


def test_run_one_delivers_large_utf8_prompt_via_stdin_file(tmp_path: pathlib.Path) -> None:
    unit = "ASCII_LINE_4809 | multibyte: \u03b1\u03b2\u03b3 \u4e2d\u6587 \U0001f680\n"
    repeats = (48 * 1024 // len(unit.encode("utf-8"))) + 1
    prompt = unit * repeats
    prompt_bytes = prompt.encode("utf-8")
    expected_len = len(prompt_bytes)
    expected_sha256 = hashlib.sha256(prompt_bytes).hexdigest()

    assert expected_len > 40960
    assert expected_len > WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES

    result, report_text, out_dir = _run_probe_prompt(
        tmp_path,
        slot="large-utf8-4809",
        prompt=prompt,
    )

    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert result["prompt_transport"] == "stdin_file"
    assert "WinError 206" not in str(result.get("error", ""))
    assert f"BYTE_LEN={expected_len}" in report_text
    assert f"SHA256={expected_sha256}" in report_text
    assert not list(out_dir.rglob("prompt_stdin.txt"))


def test_run_one_delivers_small_utf8_prompt_via_stdin_pipe(tmp_path: pathlib.Path) -> None:
    prompt = "Small UTF-8 probe \u03c0\n"
    prompt_bytes = prompt.encode("utf-8")
    expected_len = len(prompt_bytes)
    expected_sha256 = hashlib.sha256(prompt_bytes).hexdigest()

    assert expected_len < 1024
    assert expected_len <= WINDOWS_PROMPT_STDIN_FILE_THRESHOLD_BYTES

    result, report_text, out_dir = _run_probe_prompt(
        tmp_path,
        slot="small-utf8-4809",
        prompt=prompt,
    )

    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert result["prompt_transport"] == "stdin_pipe"
    assert f"BYTE_LEN={expected_len}" in report_text
    assert f"SHA256={expected_sha256}" in report_text
    assert not list(out_dir.rglob("prompt_stdin.txt"))
    assert os.path.exists(out_dir)
