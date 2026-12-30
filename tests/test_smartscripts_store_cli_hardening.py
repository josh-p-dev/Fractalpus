"""Regression tests for SmartScripts store concurrency, shadow staging, rollback, and CLI hardening (#4591)."""

from __future__ import annotations

import argparse
import base64
import json
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.commands import smartscripts_cmd
from fractalpus.smartscripts import __main__ as ss_main
from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
    auto_compile_and_publish_to_primary_root,
)
from fractalpus.smartscripts.runtime_cells.store import SmartScriptStore


def _make_b64_argv(argv: list[str]) -> str:
    return base64.b64encode(json.dumps(argv).encode("utf-8")).decode("ascii")


def _subparser_help(parser: argparse.ArgumentParser, subcommand: str) -> str:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[subcommand].format_help()
    raise AssertionError(f"subcommand {subcommand!r} not found in parser")


def test_b2_10_concurrent_publishers_allocate_distinct_valid_versions(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    skill_id = "concurrent-skill"
    barrier = threading.Barrier(2)

    def _publish(label: str) -> dict[str, object]:
        seq = [[sys.executable, "-c", f"print('{label}')"]]
        barrier.wait(timeout=5)
        return auto_compile_and_publish_to_primary_root(
            sequences=[seq],
            repo_root=tmp_path,
            min_occurrences=1,
            skill_id=skill_id,
            run_shadow_verify=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_publish, ["alpha", "beta"]))

    assert all(r["published"] is True for r in results), results

    store = SmartScriptStore(tmp_path / ".ops" / "smartscripts", include_builtin=False)
    versions = {Path(str(r["manifest_path"])).name.split(".", 1)[0] for r in results}
    assert versions == {"v1", "v2"}, results

    for version in (1, 2):
        manifest, _mpath, spath = store.load_manifest(skill_id, version=version)
        ok, reason = manifest.verify_integrity(spath)
        assert ok is True, f"v{version} failed integrity check: {reason}"


def test_b2_11_shadow_rejected_draft_not_published_or_activated(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    skill_id = "single-step-skill"
    seq = [["git", "status"]]

    result = auto_compile_and_publish_to_primary_root(
        sequences=[seq, seq, seq],
        repo_root=tmp_path,
        min_occurrences=3,
        skill_id=skill_id,
        run_shadow_verify=True,
    )

    assert result["published"] is False, result
    assert result["reason"] == "shadow_verify_failed"
    assert result["shadow_verify"] is not None
    assert result["shadow_verify"]["reason"] == "insufficient_steps"
    assert result["manifest_path"] is None
    assert result["script_path"] is None
    assert result["active_path"] is None

    store_dir = tmp_path / ".ops" / "smartscripts"
    live_skill_dir = store_dir / skill_id
    if live_skill_dir.exists():
        assert not (live_skill_dir / "active.json").exists()
        assert list(live_skill_dir.glob("v*.manifest.json")) == []
        assert list(live_skill_dir.glob("v*_script.py")) == []

    # Draft manifest sitting on disk without active.json must not be treated as active.
    draft_skill_dir = store_dir / "draft-only-skill"
    draft_skill_dir.mkdir(parents=True, exist_ok=True)
    (draft_skill_dir / "v1.manifest.json").write_text(
        json.dumps({"skill_id": "draft-only-skill", "version": 1, "steps": []}),
        encoding="utf-8",
    )
    store = SmartScriptStore(store_dir, include_builtin=False)
    with pytest.raises(FileNotFoundError):
        store.get_active_version("draft-only-skill")


def test_b2_12_inherited_rollback_materializes_files_and_loads(
    tmp_path: Path,
) -> None:
    primary = tmp_path / "primary"
    primary_git = primary / ".git"
    primary_git.mkdir(parents=True)
    wt_gitdir = primary_git / "worktrees" / "wt1"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    skill_id = "inherited-skill"
    r1 = auto_compile_and_publish_to_primary_root(
        sequences=[[[sys.executable, "-c", "print('v1')"]]],
        repo_root=primary,
        min_occurrences=1,
        skill_id=skill_id,
        run_shadow_verify=False,
    )
    r2 = auto_compile_and_publish_to_primary_root(
        sequences=[[[sys.executable, "-c", "print('v2')"]]],
        repo_root=primary,
        min_occurrences=1,
        skill_id=skill_id,
        run_shadow_verify=False,
    )
    assert r1["published"] is True
    assert r2["published"] is True

    wt_store_dir = wt / ".ops" / "smartscripts"
    wt_store = SmartScriptStore(wt_store_dir, include_builtin=False)
    assert wt_store.get_active_version(skill_id) == 2

    updated = wt_store.rollback(skill_id, 1, reason="test_rollback")
    assert updated["active_version"] == 1

    sdir = wt_store_dir / skill_id
    assert (sdir / "v1.manifest.json").is_file()
    assert (sdir / "v1_script.py").is_file()
    assert (sdir / "active.json").is_file()
    assert wt_store.get_active_version(skill_id) == 1

    manifest, _mpath, spath = wt_store.load_manifest(skill_id)
    ok, reason = manifest.verify_integrity(spath)
    assert ok is True, reason


def test_b2_13_windows_argv_backslashes_and_argv_base64(
    tmp_path: Path,
) -> None:
    assert ss_main._split_cmd_string_windows(
        r'python C:\src\build.py --flag "two words"'
    ) == ["python", r"C:\src\build.py", "--flag", "two words"]
    assert ss_main._split_cmd_string(
        r"python C:\src\build.py", is_windows=True
    ) == ["python", r"C:\src\build.py"]
    assert ss_main._split_cmd_string(
        'python "a b"', is_windows=False
    ) == ["python", "a b"]

    for expected in (["python", "--version"], ["python", r"C:\src\build.py"]):
        ns = argparse.Namespace(
            argv_base64=_make_b64_argv(expected),
            argv_json=None,
            cmd=[],
            cmd_opt=None,
        )
        assert ss_main._resolve_record_cmd(ns) == expected

    bad_payloads = [
        "!!!not-base64!!!",
        base64.b64encode(b"\xff\xfe").decode("ascii"),
        base64.b64encode(b"{not-json").decode("ascii"),
        base64.b64encode(b"[]").decode("ascii"),
        base64.b64encode(b'["python", 123]').decode("ascii"),
    ]
    for bad_b64 in bad_payloads:
        ns = argparse.Namespace(
            argv_base64=bad_b64,
            argv_json=None,
            cmd=[],
            cmd_opt=None,
        )
        with pytest.raises(ValueError):
            ss_main._resolve_record_cmd(ns)

    corrupted_ns = argparse.Namespace(
        argv_base64=None,
        argv_json="[python,--version]",
        cmd=[],
        cmd_opt=None,
    )
    with pytest.raises(ValueError, match="--argv-base64"):
        ss_main._resolve_record_cmd(corrupted_ns)

    parser = ss_main.build_parser()
    assert "--argv-base64" in _subparser_help(parser, "record")
    assert "--argv-base64" in _subparser_help(parser, "record-step")

    powershell = shutil.which("powershell.exe")
    if powershell:
        wal_path = tmp_path / "ps_record.wal.jsonl"
        b64 = _make_b64_argv([sys.executable, "--version"])
        ps_cmd = (
            f"& '{sys.executable}' -m fractalpus.smartscripts record "
            f"--workflow ps-b64-test --wal '{wal_path}' --argv-base64 '{b64}'"
        )
        proc = subprocess.run(
            [powershell, "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert wal_path.is_file()


def test_defect_5_run_help_and_list_typed_input() -> None:
    parser = ss_main.build_parser()
    run_help = _subparser_help(parser, "run")
    assert "sub_issues=[1,2,3]" in run_help
    assert "sub_issues=[1,2,3]" in smartscripts_cmd._HELP_TEXT

    parsed = ss_main._parse_inputs(
        ["sub_issues=[1,2,3]", 'tags=["a","b"]'],
        schema_types={"sub_issues": "list", "tags": "list"},
    )
    assert parsed == {"sub_issues": [1, 2, 3], "tags": ["a", "b"]}
