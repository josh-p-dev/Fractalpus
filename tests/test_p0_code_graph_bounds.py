"""Behavioral tests for P0 #4270: code_graph.db bounds, .gitignore filtering & disk_guard reaper."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus import disk_guard
from hooks import symbol_guard_hook
from scripts import repo_graph

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_py(path: Path, body: str = "def fn() -> int:\n    return 1\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _make_db_group(
    cache_dir: Path,
    *,
    db_bytes: int,
    wal_bytes: int = 0,
    shm_bytes: int = 0,
    mtime: float | None = None,
) -> tuple[Path, Path | None, Path | None]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    db_path = cache_dir / "code_graph.db"
    db_path.write_bytes(b"X" * db_bytes)
    wal_path: Path | None = None
    shm_path: Path | None = None
    if wal_bytes > 0:
        wal_path = cache_dir / "code_graph.db-wal"
        wal_path.write_bytes(b"W" * wal_bytes)
    if shm_bytes > 0:
        shm_path = cache_dir / "code_graph.db-shm"
        shm_path.write_bytes(b"S" * shm_bytes)
    if mtime is not None:
        for p in (db_path, wal_path, shm_path):
            if p is not None and p.exists():
                os.utime(p, (mtime, mtime))
    return db_path, wal_path, shm_path


def _indexed_files(graph: repo_graph.RepoGraph) -> set[str]:
    rows = graph._conn.execute("SELECT rel_path FROM files").fetchall()
    return {str(r[0]) for r in rows}


# ---------------------------------------------------------------------------
# 1. Expanded IGNORED_DIRS
# ---------------------------------------------------------------------------


def test_ignored_dirs_skips_expanded_artifact_and_workspace_trees(tmp_path: Path) -> None:
    expected_new_dirs = (
        ".worktrees",
        "workspaces",
        "build",
        "dist",
        "target",
        "out",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "site-packages",
        "vendor",
        "third_party",
        ".next",
        ".nuxt",
        ".cargo",
        "htmlcov",
        "coverage",
    )
    _write_py(tmp_path / "src" / "real_mod.py", "def real_func() -> int:\n    return 42\n")
    for name in expected_new_dirs:
        _write_py(tmp_path / name / "noise.py", "def noise() -> int:\n    return 0\n")

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        count = graph.build(tmp_path)
        files = _indexed_files(graph)

    assert count == 1
    assert files == {"src/real_mod.py"}


# ---------------------------------------------------------------------------
# 2. Root .gitignore pure-stdlib filtering
# ---------------------------------------------------------------------------


def test_gitignore_skips_scratch_clones_globs_and_respects_negations(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text(
        "\n".join(
            [
                "# Ignore scratch folders and generated Python files",
                "scratch_clones/",
                "/rooted_only/",
                "nested/gen/",
                "crates/**/generated/",
                "*_generated.py",
                "scratch_keep/*",
                "!scratch_keep/wanted/",
                "!scratch_keep/keep_me.py",
                "",
            ]
        ),
        encoding="utf-8",
    )

    _write_py(tmp_path / "app" / "main.py")
    _write_py(tmp_path / "app" / "sub" / "rooted_only" / "should_index.py")
    _write_py(tmp_path / "rooted_only" / "skip_root.py")
    _write_py(tmp_path / "nested" / "gen" / "skip_nested.py")
    _write_py(tmp_path / "crates" / "core" / "sub" / "generated" / "skip_crate_gen.py")
    _write_py(tmp_path / "app" / "schema_generated.py")
    _write_py(tmp_path / "scratch_keep" / "drop.py")
    _write_py(tmp_path / "scratch_keep" / "keep_me.py")
    _write_py(tmp_path / "scratch_keep" / "wanted" / "inside.py")
    for idx in range(50):
        _write_py(tmp_path / "scratch_clones" / f"clone_{idx}" / "huge.py")

    walked = repo_graph._walk_python_files(tmp_path)
    assert walked == [
        "app/main.py",
        "app/sub/rooted_only/should_index.py",
        "scratch_keep/keep_me.py",
        "scratch_keep/wanted/inside.py",
    ]

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        count = graph.build(tmp_path)
        assert count == 4
        assert _indexed_files(graph) == set(walked)

        # Incremental update must also skip gitignored paths.
        updated = graph.update_incremental(
            [
                tmp_path / "scratch_clones" / "clone_0" / "huge.py",
                tmp_path / "app" / "schema_generated.py",
            ],
            repo_root=tmp_path,
        )
        assert updated == 0
        assert _indexed_files(graph) == set(walked)


def test_walk_prunes_gitignored_directory_without_descending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".gitignore").write_text("giant_scratch/\n", encoding="utf-8")
    _write_py(tmp_path / "pkg" / "ok.py")
    _write_py(tmp_path / "giant_scratch" / "deep" / "nested" / "bad.py")

    visited_dirs: list[str] = []
    real_walk = os.walk

    def _recording_walk(top: os.PathLike[str] | str, *args: object, **kwargs: object):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath).name)
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(repo_graph.os, "walk", _recording_walk)
    files = repo_graph._walk_python_files(tmp_path)

    assert files == ["pkg/ok.py"]
    assert "giant_scratch" not in visited_dirs
    assert "deep" not in visited_dirs


def test_fast_impact_tests_ignores_gitignored_tests(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("tests/ignored_scratch/\n", encoding="utf-8")
    _write_py(tmp_path / "src" / "helper.py", "def helper_fn() -> int:\n    return 1\n")
    _write_py(
        tmp_path / "tests" / "test_real.py",
        "from src.helper import helper_fn\n\ndef test_ok():\n    assert helper_fn() == 1\n",
    )
    _write_py(
        tmp_path / "tests" / "ignored_scratch" / "test_noise.py",
        "from src.helper import helper_fn\n\ndef test_noise():\n    assert helper_fn() == 1\n",
    )

    res = repo_graph.RepoGraph.fast_impact_tests(tmp_path, ["src/helper.py"], max_depth=1)
    assert res["impacted_tests"] == ["tests/test_real.py"]


# ---------------------------------------------------------------------------
# 3. Hard DB size cap in scripts/repo_graph.py
# ---------------------------------------------------------------------------


def test_code_graph_max_bytes_default_and_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, raising=False)
    assert repo_graph.get_code_graph_max_bytes() == 128 * 1024 * 1024

    monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, "2.5")
    assert repo_graph.get_code_graph_max_bytes() == int(2.5 * 1024 * 1024)

    for bad in ("0", "-5", "not-a-number", "nan", "inf"):
        monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, bad)
        assert repo_graph.get_code_graph_max_bytes() == 128 * 1024 * 1024


def test_repograph_resets_oversized_db_and_sidecars_on_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_py(tmp_path / "mod.py", "def hello() -> str:\n    return 'hi'\n")
    db_path, wal_path, shm_path = _make_db_group(
        tmp_path / ".ops" / "cache",
        db_bytes=200 * 1024,
        wal_bytes=150 * 1024,
        shm_bytes=32 * 1024,
    )
    assert wal_path is not None and shm_path is not None
    cap_mb = 0.3  # 307 KiB (> empty WAL schema ~160 KiB, < seeded 382 KiB)
    cap_bytes = int(cap_mb * 1024 * 1024)
    monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, str(cap_mb))

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        assert graph.was_reset_for_size_cap is True
        assert graph.is_build_complete() is False
        assert db_path.exists()
        assert not db_path.read_bytes().startswith(b"XXXX")
        assert repo_graph.db_total_size_bytes(db_path) <= cap_bytes
        assert graph.build(tmp_path) == 1
        assert graph.is_build_complete() is True


def test_repograph_update_incremental_resets_when_db_exceeds_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_path = _write_py(tmp_path / "mod.py", "def hello() -> int:\n    return 1\n")
    monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, "0.2")  # 200 KiB

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        assert graph.build(tmp_path) == 1
        # Simulate unbounded WAL growth after initial open.
        wal_path = Path(f"{graph.db_path}-wal")
        wal_path.write_bytes(b"W" * (250 * 1024))
        mod_path.write_text("def hello() -> int:\n    return 2\n", encoding="utf-8")

        parsed = graph.update_incremental([mod_path], repo_root=tmp_path)
        assert parsed == 0
        assert graph.was_reset_for_size_cap is True
        assert graph.last_stats.get("size_cap_exceeded") == 1
        assert graph.is_build_complete() is False
        assert repo_graph.db_total_size_bytes(graph.db_path) <= 200 * 1024


def test_repograph_build_enforces_cap_mid_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for idx in range(40):
        body = "\n".join(f"def generated_func_{idx}_{j}(x: int) -> int:\n    return x + {j}\n" for j in range(15))
        _write_py(tmp_path / f"mod_{idx:02d}.py", body)

    cap_mb = 0.25  # 256 KiB (> empty schema, < 40-file indexed graph)
    cap_bytes = int(cap_mb * 1024 * 1024)
    monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, str(cap_mb))

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        built = graph.build(tmp_path)
        assert built == 0
        assert graph.was_reset_for_size_cap is True
        assert graph.last_stats.get("size_cap_exceeded") == 1
        assert graph.is_build_complete() is False
        assert repo_graph.db_total_size_bytes(graph.db_path) <= cap_bytes


def test_repograph_refuses_open_when_oversized_db_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, _, _ = _make_db_group(tmp_path / ".ops" / "cache", db_bytes=300 * 1024)
    monkeypatch.setenv(repo_graph.CODE_GRAPH_MAX_MB_ENV, "0.1")  # 100 KiB

    real_unlink = Path.unlink

    def _deny_db_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == db_path:
            raise PermissionError("locked by another process")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _deny_db_unlink)

    with pytest.raises(OSError, match="exceeds size cap"):
        repo_graph.RepoGraph.for_repo(tmp_path)


# ---------------------------------------------------------------------------
# 4. hooks/symbol_guard_hook.py fail-open guard
# ---------------------------------------------------------------------------


def test_symbol_guard_hook_fails_open_on_oversized_db_without_touching_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_py(tmp_path / "pyproject.toml", "")
    target = _write_py(tmp_path / "app.py", "def foo(x: int) -> int:\n    return x\n")
    db_path, wal_path, _ = _make_db_group(
        tmp_path / ".ops" / "cache",
        db_bytes=120 * 1024,
        wal_bytes=120 * 1024,
    )
    assert wal_path is not None
    db_bytes_before = db_path.read_bytes()
    wal_bytes_before = wal_path.read_bytes()

    monkeypatch.setenv("FRACTALPUS_CODE_GRAPH_MAX_MB", "0.2")  # 200 KiB
    monkeypatch.setattr(
        symbol_guard_hook,
        "_import_guard_modules",
        lambda _root: (_ for _ in ()).throw(AssertionError("should not import heavy modules")),
    )

    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "edit_file",
        "cwd": str(tmp_path),
        "tool_input": {
            "Path": str(target),
            "Target": "def foo(x: int) -> int:",
            "Replacement": "def foo(x: int, y: int) -> int:",
        },
    }
    assert symbol_guard_hook.handle_payload(payload) == {}

    apply_patch_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "apply_patch",
        "cwd": str(tmp_path),
        "tool_input": {
            "patch": (
                "*** Begin Patch\n"
                "*** Update File: app.py\n"
                "@@\n"
                "-def foo(x: int) -> int:\n"
                "+def foo(x: int, y: int) -> int:\n"
                "*** End Patch\n"
            )
        },
    }
    assert symbol_guard_hook.handle_payload(apply_patch_payload) == {}

    # Hook must not modify, truncate, or delete the oversized DB.
    assert db_path.read_bytes() == db_bytes_before
    assert wal_path.read_bytes() == wal_bytes_before


def test_symbol_guard_hook_subprocess_oversized_db_exits_zero_fast(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    target = _write_py(tmp_path / "app.py", "def foo(x: int) -> int:\n    return x\n")
    _make_db_group(tmp_path / ".ops" / "cache", db_bytes=250 * 1024)

    env = dict(os.environ)
    env["FRACTALPUS_CODE_GRAPH_MAX_MB"] = "0.1"
    env.pop("PYTHONPATH", None)

    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "cwd": str(tmp_path),
        "tool_input": {
            "file_path": str(target),
            "old_string": "def foo(x: int) -> int:",
            "new_string": "def foo(x: int, y: int) -> int:",
        },
    }
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "hooks" / "symbol_guard_hook.py"), "--event", "pre"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    elapsed = time.perf_counter() - t0
    assert proc.returncode == 0
    assert json.loads(proc.stdout.strip()) == {}
    assert elapsed < 5.0


def test_symbol_guard_hook_still_warns_when_db_within_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    target = _write_py(tmp_path / "app.py", "def foo(x: int) -> int:\n    return x\n")
    monkeypatch.setenv("FRACTALPUS_CODE_GRAPH_MAX_MB", "16")

    with repo_graph.RepoGraph.for_repo(tmp_path) as graph:
        assert graph.build(tmp_path) == 1

    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "edit_file",
        "cwd": str(tmp_path),
        "tool_input": {
            "Path": str(target),
            "Target": "def foo(x: int) -> int:",
            "Replacement": "def foo(x: int, y: int) -> int:",
        },
    }
    result = symbol_guard_hook.handle_payload(payload)
    assert "symbolGuard" in result
    assert any(f["kind"] == "SIGNATURE_CHANGE" for f in result["symbolGuard"]["findings"])  # type: ignore[index]


# ---------------------------------------------------------------------------
# 5. fractalpus/disk_guard.py code_graph.db reaper
# ---------------------------------------------------------------------------


def test_disk_guard_reaps_oversized_code_graph_and_sidecars(tmp_path: Path) -> None:
    ops_root = tmp_path / ".ops"
    now = 1_700_000_000.0
    # Fresh file (age=0) with combined size 250 KiB > 200 KiB cap.
    db_path, wal_path, shm_path = _make_db_group(
        ops_root / "cache",
        db_bytes=120 * 1024,
        wal_bytes=120 * 1024,
        shm_bytes=10 * 1024,
        mtime=now,
    )
    assert wal_path is not None and shm_path is not None
    expected_total = 250 * 1024
    healthy_env = {"FRACTALPUS_DISK_WARN_GB": "0", "FRACTALPUS_DISK_BLOCK_GB": "0"}

    dry = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=False,
        min_age_hours=24.0,
        now_epoch=now,
        code_graph_max_mb=200 / 1024,
        env=healthy_env,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert len(dry["candidates"]) == 3
    assert {c["reason_code"] for c in dry["candidates"]} == {"oversized_code_graph"}
    assert dry["reclaimable_bytes"] == expected_total
    assert dry["deleted"] == []
    assert db_path.exists() and wal_path.exists() and shm_path.exists()

    applied = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        min_age_hours=24.0,
        now_epoch=now,
        code_graph_max_mb=200 / 1024,
        env=healthy_env,
    )
    assert applied["ok"] is True
    assert applied["reclaimed_bytes"] == expected_total
    assert len(applied["deleted"]) == 3
    assert not db_path.exists()
    assert not wal_path.exists()
    assert not shm_path.exists()


def test_disk_guard_disk_pressure_reaps_only_stale_code_graph(tmp_path: Path) -> None:
    ops_root = tmp_path / ".ops"
    now = 1_700_000_000.0
    pressure_env = {"FRACTALPUS_DISK_WARN_GB": "99999999", "FRACTALPUS_DISK_BLOCK_GB": "0"}
    healthy_env = {"FRACTALPUS_DISK_WARN_GB": "0", "FRACTALPUS_DISK_BLOCK_GB": "0"}

    # Fresh DB under disk pressure -> protected (too_recent).
    db_path, wal_path, _ = _make_db_group(
        ops_root / "cache",
        db_bytes=16 * 1024,
        wal_bytes=8 * 1024,
        mtime=now - 3600.0,  # 1h old
    )
    assert wal_path is not None

    recent = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        min_age_hours=24.0,
        now_epoch=now,
        code_graph_max_mb=128.0,
        env=pressure_env,
    )
    assert recent["deleted"] == []
    assert {p["reason_code"] for p in recent["protected"]} == {"too_recent"}
    assert db_path.exists() and wal_path.exists()

    # Age the group past min_age_hours; healthy disk keeps it.
    stale_mtime = now - 48 * 3600.0
    os.utime(db_path, (stale_mtime, stale_mtime))
    os.utime(wal_path, (stale_mtime, stale_mtime))

    healthy = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        min_age_hours=24.0,
        now_epoch=now,
        code_graph_max_mb=128.0,
        env=healthy_env,
    )
    assert healthy["deleted"] == []
    assert {p["reason_code"] for p in healthy["protected"]} == {"code_graph_within_bounds"}
    assert db_path.exists() and wal_path.exists()

    # Under disk pressure, stale group + sidecars are reaped.
    reaped = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        min_age_hours=24.0,
        now_epoch=now,
        code_graph_max_mb=128.0,
        env=pressure_env,
    )
    assert reaped["ok"] is True
    assert len(reaped["deleted"]) == 2
    assert {d["reason_code"] for d in reaped["deleted"]} == {"stale_code_graph_disk_pressure"}
    assert reaped["reclaimed_bytes"] == 24 * 1024
    assert not db_path.exists() and not wal_path.exists()


def test_disk_guard_preserves_sidecars_if_main_db_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_root = tmp_path / ".ops"
    db_path, wal_path, shm_path = _make_db_group(
        ops_root / "cache",
        db_bytes=200 * 1024,
        wal_bytes=100 * 1024,
        shm_bytes=8 * 1024,
    )
    assert wal_path is not None and shm_path is not None

    real_unlink = Path.unlink

    def _fail_main_db(self: Path, missing_ok: bool = False) -> None:
        if self == db_path:
            raise PermissionError("db in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fail_main_db)

    res = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        code_graph_max_mb=0.1,
        env={"FRACTALPUS_DISK_WARN_GB": "0", "FRACTALPUS_DISK_BLOCK_GB": "0"},
    )
    assert res["ok"] is False
    assert res["deleted"] == []
    assert len(res["errors"]) == 3
    assert db_path.exists()
    assert wal_path.exists()
    assert shm_path.exists()


def test_disk_guard_respects_protect_names_for_code_graph(tmp_path: Path) -> None:
    ops_root = tmp_path / ".ops"
    db_path, _, _ = _make_db_group(ops_root / "cache", db_bytes=300 * 1024)

    res = disk_guard.audit_and_reap_ops(
        ops_root,
        apply=True,
        protect_names=("code_graph.db",),
        code_graph_max_mb=0.1,
        env={"FRACTALPUS_DISK_WARN_GB": "0", "FRACTALPUS_DISK_BLOCK_GB": "0"},
    )
    assert res["deleted"] == []
    assert res["protected"][0]["reason_code"] == "protected_name"
    assert db_path.exists()
