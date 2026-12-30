"""Behavioral tests for content-addressed Blood incremental build cache."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.blood_build_cache import (
    TargetInfo,
    clean_cache,
    compute_target_input_hash,
    discover_targets,
    incremental_build,
    parse_package_manifest,
    parse_workspace_members,
    resolve_cache_dir,
)
from fractalpus.commands import get_command_spec

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_WORKSPACE = REPO_ROOT / "fractalpus-native"
SCRIPT_PATH = REAL_WORKSPACE / "scripts" / "incremental_build.py"


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "fractalpus-native"
    _write_text(
        ws / "workspace.blood",
        """// Sample workspace
Workspace {
  members: [
    "core",
    "app",
    "other",
    "ffi_pkg",
  ],
  toolchain: "0.0.23",
}
""",
    )
    _write_text(ws / "package.lock", 'Lock {\n  deps: []\n}\n')
    _write_text(ws / "toolchain" / "BLOOD_VERSION", "0.0.23\n")
    _write_text(
        ws / "toolchain" / "toolchain.lock.json",
        json.dumps({"schema_version": "1.0", "version": "0.0.23"}, indent=2),
    )

    _write_text(
        ws / "core" / "package.blood",
        """Package {
    name: "core"
    version: "0.1.0"
    entry: "core.main"
}
""",
    )
    _write_text(ws / "core" / "src" / "main.blood", "fn core_val() -> Int { 1 }\n")

    _write_text(
        ws / "app" / "package.blood",
        """Package {
    name: "app"
    version: "0.1.0"
    entry: "app.main"
    deps: [
        Dep { name: "core", source: .Path { path: "../core" }, caps: [] }
    ]
}
""",
    )
    _write_text(ws / "app" / "src" / "main.blood", "fn main() -> Int { core_val() }\n")

    _write_text(
        ws / "other" / "package.blood",
        """Package {
    name: "other"
    version: "0.1.0"
    entry: "other.main"
}
""",
    )
    _write_text(ws / "other" / "src" / "main.blood", "fn other_fn() -> Int { 99 }\n")

    _write_text(
        ws / "ffi_pkg" / "package.blood",
        """Package {
    name: "ffi_pkg"
    version: "0.1.0"
    ffi: Ffi {
        symbols: ["fp_helper"]
        linux: Link { c_sources: ["c/helper.c"] }
    }
}
""",
    )
    _write_text(ws / "ffi_pkg" / "src" / "lib.blood", "fn lib() -> Int { 0 }\n")
    _write_text(ws / "ffi_pkg" / "c" / "helper.c", "int fp_helper(void) { return 7; }\n")
    return ws


class _RecordingRunner:
    def __init__(self, *, returncode: int = 0) -> None:
        self.calls: list[str] = []
        self.returncode = returncode

    def __call__(
        self,
        target: TargetInfo,
        workspace_root: Path,
        artifact_path: Path,
        profile: str,
        flags: tuple[str, ...],
    ) -> tuple[int, str, str]:
        self.calls.append(target.name)
        if self.returncode != 0:
            return (self.returncode, "", f"failed {target.name}")
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_bytes(f"artifact:{target.name}:{profile}:{','.join(flags)}".encode())
        return (0, f"built {target.name}", "")


def test_cold_build_and_warm_cache_hit_under_5s(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    cold = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert cold.ok
    assert cold.cache_hit is False
    assert set(cold.targets_rebuilt) == {"core", "app", "other", "ffi_pkg"}
    assert cold.targets_skipped == []
    assert len(runner.calls) == 4

    runner.calls.clear()
    t0 = time.perf_counter()
    warm = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    wall_s = time.perf_counter() - t0

    assert warm.ok
    assert warm.cache_hit is True
    assert warm.targets_rebuilt == []
    assert set(warm.targets_skipped) == {"core", "app", "other", "ffi_pkg"}
    assert runner.calls == []
    assert warm.elapsed_ms < 5000.0
    assert wall_s < 5.0
    assert warm.input_hash == cold.input_hash


def test_source_edit_invalidates_only_affected_and_dependents(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    assert incremental_build(ws, cache_dir=cache_dir, runner=runner).ok
    runner.calls.clear()

    # Editing core affects core AND transitive dependent app, NOT other or ffi_pkg.
    _write_text(ws / "core" / "src" / "main.blood", "fn core_val() -> Int { 2 }\n")
    receipt = incremental_build(ws, cache_dir=cache_dir, runner=runner)

    assert receipt.ok
    assert receipt.cache_hit is False
    assert set(receipt.targets_rebuilt) == {"core", "app"}
    assert set(receipt.targets_skipped) == {"other", "ffi_pkg"}
    assert set(runner.calls) == {"core", "app"}


def test_manifest_and_ffi_edits_invalidate_only_affected_target(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    assert incremental_build(ws, cache_dir=cache_dir, runner=runner).ok

    # Edit other/package.blood -> only other rebuilds.
    runner.calls.clear()
    _write_text(
        ws / "other" / "package.blood",
        """Package {
    name: "other"
    version: "0.2.0"
    entry: "other.main"
}
""",
    )
    r_manifest = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert r_manifest.ok
    assert r_manifest.targets_rebuilt == ["other"]
    assert set(r_manifest.targets_skipped) == {"core", "app", "ffi_pkg"}

    # Edit ffi_pkg/c/helper.c -> only ffi_pkg rebuilds.
    runner.calls.clear()
    _write_text(ws / "ffi_pkg" / "c" / "helper.c", "int fp_helper(void) { return 42; }\n")
    r_ffi = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert r_ffi.ok
    assert r_ffi.targets_rebuilt == ["ffi_pkg"]
    assert set(r_ffi.targets_skipped) == {"core", "app", "other"}


def test_toolchain_lock_and_version_invalidate_all_targets(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    assert incremental_build(ws, cache_dir=cache_dir, runner=runner).ok

    runner.calls.clear()
    _write_text(
        ws / "toolchain" / "toolchain.lock.json",
        json.dumps({"schema_version": "1.0", "version": "0.0.24"}, indent=2),
    )
    r_lock = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert r_lock.ok
    assert set(r_lock.targets_rebuilt) == {"core", "app", "other", "ffi_pkg"}

    runner.calls.clear()
    _write_text(ws / "toolchain" / "BLOOD_VERSION", "0.0.24\n")
    r_ver = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert r_ver.ok
    assert set(r_ver.targets_rebuilt) == {"core", "app", "other", "ffi_pkg"}


def test_corrupt_or_missing_cache_entries_trigger_safe_rebuild(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    assert incremental_build(ws, cache_dir=cache_dir, runner=runner).ok

    # Corrupt manifest.json for other.
    other_manifest = cache_dir / "targets" / "other" / "manifest.json"
    other_manifest.write_text("{not valid json", encoding="utf-8")

    # Corrupt artifact.bin for ffi_pkg.
    ffi_artifact = cache_dir / "targets" / "ffi_pkg" / "artifact.bin"
    ffi_artifact.write_bytes(b"corrupted bytes")

    # Delete artifact.bin for core.
    core_artifact = cache_dir / "targets" / "core" / "artifact.bin"
    core_artifact.unlink()

    runner.calls.clear()
    receipt = incremental_build(ws, cache_dir=cache_dir, runner=runner)
    assert receipt.ok
    assert set(receipt.targets_rebuilt) == {"other", "ffi_pkg", "core"}
    assert receipt.targets_skipped == ["app"]


def test_check_only_and_clean_and_failed_build_not_cached(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    runner = _RecordingRunner()

    stale = incremental_build(ws, cache_dir=cache_dir, check_only=True, runner=runner)
    assert stale.ok
    assert stale.cache_hit is False
    assert runner.calls == []
    assert set(stale.targets_rebuilt) == {"core", "app", "other", "ffi_pkg"}
    assert all(t.status == "stale" and not t.rebuilt for t in stale.targets)

    # Failed build must not poison cache.
    failing = _RecordingRunner(returncode=2)
    fail_receipt = incremental_build(ws, ["other"], cache_dir=cache_dir, runner=failing)
    assert not fail_receipt.ok
    assert fail_receipt.errors

    # Subsequent run with succeeding runner rebuilds other.
    runner.calls.clear()
    ok_receipt = incremental_build(ws, ["other"], cache_dir=cache_dir, runner=runner)
    assert ok_receipt.ok
    assert ok_receipt.targets_rebuilt == ["other"]

    assert clean_cache(cache_dir) is True
    assert not cache_dir.exists()


def test_env_cache_dir_and_manifest_parsing(tmp_path: Path) -> None:
    custom = tmp_path / "env_cache"
    resolved = resolve_cache_dir(tmp_path, env={"FRACTALPUS_BLOOD_CACHE_DIR": str(custom)})
    assert resolved == custom

    ws = _make_workspace(tmp_path)
    members = parse_workspace_members(ws / "workspace.blood")
    assert members == ["core", "app", "other", "ffi_pkg"]

    app_manifest = parse_package_manifest(ws / "app" / "package.blood")
    assert app_manifest["name"] == "app"
    assert "../core" in app_manifest["local_deps"]

    ffi_manifest = parse_package_manifest(ws / "ffi_pkg" / "package.blood")
    assert ffi_manifest["c_sources"] == ["c/helper.c"]


def test_real_fractalpus_native_discovery_and_hash_determinism() -> None:
    t0 = time.perf_counter()
    targets = discover_targets(REAL_WORKSPACE)
    assert "architect" in targets
    assert "fractalpus_cli" in targets
    assert "sys_ffi" in targets

    h1, files1 = compute_target_input_hash(REAL_WORKSPACE, targets["architect"], targets)
    h2, files2 = compute_target_input_hash(REAL_WORKSPACE, targets["architect"], targets)
    elapsed_s = time.perf_counter() - t0

    assert len(h1) == 64
    assert h1 == h2
    assert files1 == files2
    assert elapsed_s < 5.0


def test_incremental_build_script_cli_json_without_pythonpath(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cli_cache"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPT_PATH),
            "architect",
            "--cache-dir",
            str(cache_dir),
            "--check-only",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload: dict[str, Any] = json.loads(proc.stdout)
    assert payload["schema_version"] == "1.0"
    assert payload["cache_hit"] is False
    assert payload["targets_rebuilt"] == ["architect"]
    assert payload["errors"] == []


def test_blood_cache_command_cell_registered() -> None:
    spec = get_command_spec("blood-cache")
    assert spec is not None
    assert spec.name == "blood-cache"
    assert spec.group == "native"
    assert callable(spec.register_parser)
    assert callable(spec.handler)
