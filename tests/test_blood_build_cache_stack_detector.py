"""Behavioral tests for blood_build_cache invalidation safety and stack_profiler.detector."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.blood_build_cache import (
    SCHEMA_VERSION,
    _target_cache_dir,
    incremental_build,
)
from fractalpus.stack_profiler.detector import (
    _has_recorded_stack_profile_commands,
    profile_repo,
)


def _create_blood_workspace(root: Path, *, source_text: str = "fn main() -> i32 { 0 }\n") -> Path:
    ws = root / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "workspace.blood").write_text(
        'workspace {\n  members: ["app"]\n}\n',
        encoding="utf-8",
    )
    app = ws / "app"
    app.mkdir()
    (app / "package.blood").write_text(
        'package {\n  name: "app"\n  version: "0.1.0"\n  entry: "main.blood"\n}\n',
        encoding="utf-8",
    )
    (app / "main.blood").write_text(source_text, encoding="utf-8")
    return ws


def _make_runner(calls: list[str], *, payload: bytes = b"artifact-v1", rc: int = 0) -> Any:
    def runner(
        target: Any,
        workspace_root: Path,
        artifact_path: Path,
        profile: str,
        flags: tuple[str, ...],
    ) -> dict[str, Any]:
        del workspace_root, artifact_path, profile, flags
        calls.append(target.name)
        return {
            "returncode": rc,
            "stdout": "built",
            "stderr": "" if rc == 0 else "boom",
            "artifact_bytes": payload,
        }

    return runner


def test_cache_miss_then_hit(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    r1 = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r1.ok
    assert not r1.cache_hit
    assert r1.targets_rebuilt == ["app"]
    assert r1.targets_skipped == []
    assert calls == ["app"]

    r2 = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r2.ok
    assert r2.cache_hit
    assert r2.targets_rebuilt == []
    assert r2.targets_skipped == ["app"]
    assert calls == ["app"]


def test_content_profile_and_flags_invalidation(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    r1 = incremental_build(ws, cache_dir=cache_dir, profile="debug", runner=_make_runner(calls))
    assert r1.ok and not r1.cache_hit

    # Content change invalidates cache
    (ws / "app" / "main.blood").write_text("fn main() -> i32 { 42 }\n", encoding="utf-8")
    r2 = incremental_build(ws, cache_dir=cache_dir, profile="debug", runner=_make_runner(calls))
    assert r2.ok and not r2.cache_hit
    assert r2.input_hash != r1.input_hash

    # Profile change invalidates cache
    r3 = incremental_build(ws, cache_dir=cache_dir, profile="release", runner=_make_runner(calls))
    assert r3.ok and not r3.cache_hit
    assert r3.input_hash != r2.input_hash

    # Flags change invalidates cache
    r4 = incremental_build(
        ws, cache_dir=cache_dir, profile="release", flags=("--opt-level=2",), runner=_make_runner(calls)
    )
    assert r4.ok and not r4.cache_hit
    assert r4.input_hash != r3.input_hash
    assert len(calls) == 4


def test_schema_version_mismatch_fails_closed(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    assert incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls)).ok
    manifest_path = _target_cache_dir(cache_dir, "app") / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = f"{SCHEMA_VERSION}-stale"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    r2 = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r2.ok
    assert not r2.cache_hit
    assert r2.targets[0].reason == "manifest schema_version mismatch"
    assert len(calls) == 2


def test_corrupt_and_non_utf8_manifest_fail_closed(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    assert incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls)).ok
    manifest_path = _target_cache_dir(cache_dir, "app") / "manifest.json"

    # Corrupt JSON
    manifest_path.write_text("{not-valid-json", encoding="utf-8")
    r_json = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r_json.ok and not r_json.cache_hit
    assert r_json.targets[0].reason.startswith("corrupt manifest.json:")

    # Invalid UTF-8 bytes
    manifest_path.write_bytes(b"\xff\xfe\x00\x01")
    r_utf8 = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r_utf8.ok and not r_utf8.cache_hit
    assert r_utf8.targets[0].reason.startswith("corrupt manifest.json:")
    assert len(calls) == 3


def test_tampered_and_missing_artifact_fail_closed(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    assert incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls)).ok
    artifact_path = _target_cache_dir(cache_dir, "app") / "artifact.bin"

    # Same size, different digest
    orig = artifact_path.read_bytes()
    artifact_path.write_bytes(bytes([orig[0] ^ 0xFF]) + orig[1:])
    r_sha = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r_sha.ok and not r_sha.cache_hit
    assert r_sha.targets[0].reason == "artifact sha256 mismatch"

    # Missing artifact
    artifact_path.unlink()
    r_missing = incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls))
    assert r_missing.ok and not r_missing.cache_hit
    assert r_missing.targets[0].reason == "missing artifact.bin"
    assert len(calls) == 3


def test_unknown_target_check_only_and_clean(tmp_path: Path) -> None:
    ws = _create_blood_workspace(tmp_path)
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    r_unknown = incremental_build(ws, targets=["nonexistent"], cache_dir=cache_dir, runner=_make_runner(calls))
    assert not r_unknown.ok
    assert not r_unknown.cache_hit
    assert "unknown target: nonexistent" in r_unknown.errors

    r_check = incremental_build(ws, cache_dir=cache_dir, check_only=True, runner=_make_runner(calls))
    assert r_check.ok and not r_check.cache_hit
    assert r_check.targets[0].status == "stale"
    assert calls == []

    assert incremental_build(ws, cache_dir=cache_dir, runner=_make_runner(calls)).cache_hit is False
    r_clean = incremental_build(ws, cache_dir=cache_dir, clean=True, runner=_make_runner(calls))
    assert r_clean.ok and not r_clean.cache_hit
    assert len(calls) == 2


def test_stack_profiler_empty_repo(tmp_path: Path) -> None:
    report = profile_repo(tmp_path, emit_ledger=False)
    assert report.total_files_scanned == 0
    assert report.stacks == []
    assert report.hotspots == []
    assert "Detected stacks:** None" in report.to_markdown()
    overlay = report.to_init_overlay()
    assert overlay["stack_profile"]["detected_stacks"] == []


def test_stack_profiler_deterministic_multilang_and_non_utf8(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n" * 10, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    (tmp_path / "src" / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (tmp_path / "project.godot").write_text("[application]\n", encoding="utf-8")
    (tmp_path / "src" / "main.gd").write_text("extends Node\n", encoding="utf-8")
    # Non-UTF-8 binary content inside a rule file and a source file must not crash
    (tmp_path / ".cursorrules").write_bytes(b"\xff\xfe\x00" + b"rule\n" * 210)
    (tmp_path / "src" / "weird.py").write_bytes(b"\x80\x81\x82\n" * 320)

    r1 = profile_repo(tmp_path, emit_ledger=False)
    r2 = profile_repo(tmp_path, emit_ledger=False)

    assert [s.stack_id for s in r1.stacks] == [s.stack_id for s in r2.stacks]
    assert "godot" in [s.stack_id for s in r1.stacks]
    assert [h["path"] for h in r1.hotspots] == [h["path"] for h in r2.hotspots]
    assert r1.discovered_rule_files == r2.discovered_rule_files
    assert ".cursorrules" in r1.discovered_rule_files

    # Relative evidence/hotspot paths must never leak absolute repo root
    root_str = str(tmp_path.resolve())
    for stack in r1.stacks:
        for ev in stack.evidence_files:
            assert root_str not in ev
    for hotspot in r1.hotspots:
        assert root_str not in hotspot["path"]


def test_stack_profiler_corrupt_ledger_safe(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "capability_ledger.jsonl").write_bytes(b"\xff\xfe\x00not-utf8")
    assert _has_recorded_stack_profile_commands(ops_dir, {"test": ["pytest"]}) is False
