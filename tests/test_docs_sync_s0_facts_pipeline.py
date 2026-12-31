"""Behavioral tests for S0 offline fact extraction, diff-checking, and zero-drift pipeline."""

from __future__ import annotations

import ast
import json
import socket
from pathlib import Path
from typing import Any

import pytest

from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.docs_sync.s0_facts import (
    _sanitize_single_line,
    collect_canonical_facts,
    diff_s0_facts,
    extract_s0_bundle,
)


def _build_synthetic_repo(
    root: Path,
    *,
    version: str = "4.2.0",
    doc_text: str | None = None,
    manifest_docs: list[dict[str, Any]] | None = None,
) -> Path:
    """Create a minimal synthetic repo fixture for offline S0/pipeline tests."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "synthetic-docs-sync-fixture"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "pcp" / "levels").mkdir(parents=True, exist_ok=True)
    for lvl in ("l0", "l1", "l2"):
        (root / "pcp" / "levels" / f"{lvl}.md").write_text(f"# {lvl}\n", encoding="utf-8")

    (root / "pcp" / "roles").mkdir(parents=True, exist_ok=True)
    for role in ("builder", "verifier"):
        (root / "pcp" / "roles" / f"{role}.md").write_text(f"# {role}\n", encoding="utf-8")

    skill_dir = root / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\n# Demo\n", encoding="utf-8")

    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "sample_tool.py").write_text("VALUE = 1\n", encoding="utf-8")

    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    docs_list = manifest_docs or [
        {
            "path": "guide.md",
            "required": True,
            "expected_version_header": {
                "pattern": r"^# Guide v(?P<version>\d+\.\d+\.\d+)$",
                "template": "# Guide v{version}",
            },
        }
    ]
    manifest = {
        "schema_version": "1.0",
        "generator": "scripts/sync_living_docs.py",
        "remediation_command": "python -B scripts/sync_living_docs.py --write",
        "version_source": "pyproject.toml",
        "truth_invariants": {"forbidden_phrases": []},
        "docs": docs_list,
    }
    (docs_dir / "LIVING_DOCS_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )

    body = doc_text if doc_text is not None else f"# Guide v{version}\n\nClean offline guide.\n"
    (root / "guide.md").write_text(body, encoding="utf-8")
    return root


def test_offline_extraction_is_deterministic_across_runs(tmp_path: Path) -> None:
    repo = _build_synthetic_repo(tmp_path / "repo")

    first = extract_s0_bundle(repo, write=False, include_manifest_truth_patterns=True)
    second = extract_s0_bundle(repo, write=False, include_manifest_truth_patterns=True)

    assert first["ok"] is True
    assert second["ok"] is True
    assert first["facts_sha256"] == second["facts_sha256"]
    assert first["facts"]["version"] == "4.2.0"
    assert first["facts"]["level_count"] == 3
    assert first["facts"]["role_count"] == 2
    assert first["facts"]["skill_count"] == 1
    assert first["facts"]["script_count"] == 1
    assert first["mismatched_keys"] == []
    assert second["mismatched_keys"] == []


def test_diff_s0_facts_reports_exact_mismatched_keys() -> None:
    expected = {
        "version": "4.2.0",
        "role_count": 2,
        "skill_count": 1,
        "legacy_key": "present",
        "repo_root": "synthetic-a",
    }
    actual = {
        "version": "4.3.0",
        "role_count": 2,
        "skill_count": 3,
        "new_key": "added",
        "repo_root": "synthetic-b",
    }

    diff = diff_s0_facts(expected, actual)

    assert diff["ok"] is False
    assert diff["mismatched_keys"] == ["legacy_key", "new_key", "skill_count", "version"]
    assert diff["added"] == {"new_key": "added"}
    assert diff["removed"] == {"legacy_key": "present"}
    assert diff["changed"] == {
        "version": {"expected": "4.2.0", "actual": "4.3.0"},
        "skill_count": {"expected": 1, "actual": 3},
    }

    clean = diff_s0_facts(expected, {**expected, "repo_root": "synthetic-other"})
    assert clean["ok"] is True
    assert clean["mismatched_keys"] == []
    assert clean["added"] == {}
    assert clean["removed"] == {}
    assert clean["changed"] == {}


def test_offline_pipeline_clean_pass_and_drift_detection(tmp_path: Path) -> None:
    clean_repo = _build_synthetic_repo(tmp_path / "clean", version="4.2.0")
    clean_res = run_living_docs_pipeline(clean_repo, write=False, offline=True)

    assert clean_res["status"] == "ok"
    assert clean_res["exit_code"] == 0
    assert clean_res["mismatches"] == []
    assert clean_res["mismatched_keys"] == []

    stale_doc = (
        "# Guide v4.1.0\n\n"
        "Download: https://github.com/example/repo/releases/download/v4.1.0/"
        "fractalpus-4.1.0-py3-none-any.whl\n"
    )
    drift_repo = _build_synthetic_repo(tmp_path / "drift", version="4.2.0", doc_text=stale_doc)
    drift_res = run_living_docs_pipeline(drift_repo, write=False, offline=True)

    assert drift_res["status"] == "drift"
    assert drift_res["exit_code"] == 1
    assert "expected_version_header" in drift_res["mismatched_keys"]
    assert "anti_theater.stale_wheel_url" in drift_res["mismatched_keys"]


def test_offline_paths_make_zero_network_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Offline S0/pipeline path must never open a network socket")

    monkeypatch.setattr(socket, "socket", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    repo = _build_synthetic_repo(tmp_path / "offline_net", version="4.2.0")
    facts = collect_canonical_facts(repo)
    bundle = extract_s0_bundle(repo, write=False)
    diff = diff_s0_facts(facts, bundle["facts"])
    res = run_living_docs_pipeline(repo, write=False, offline=True)

    assert diff["ok"] is True
    assert res["status"] == "ok"
    assert res["exit_code"] == 0


def test_sanitize_removes_bucket_a_host_paths() -> None:
    synthetic_win = "C:" + "\\" + "Users" + "\\" + "example_user" + "\\project"
    synthetic_mac = "/" + "Users" + "/" + "example_user" + "/project"
    synthetic_linux = "/" + "home" + "/" + "example_user" + "/project"

    for raw in (synthetic_win, synthetic_mac, synthetic_linux):
        cleaned = _sanitize_single_line(f"path={raw}")
        assert "example_user" not in cleaned
        assert "<local-path>" in cleaned


def test_s0_facts_and_pipeline_have_zero_subprocess_or_network_imports() -> None:
    forbidden = {"subprocess", "urllib", "http", "socket", "requests", "httpx"}
    for rel in (
        Path("fractalpus/docs_sync/s0_facts.py"),
        Path("fractalpus/docs_sync/pipeline.py"),
    ):
        tree = ast.parse(rel.read_text(encoding="utf-8"), filename=str(rel))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".", 1)[0])
        assert imported.isdisjoint(forbidden), f"{rel} imports forbidden modules: {imported & forbidden}"
