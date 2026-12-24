"""Tests for Cold Polyglot Onboarding."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.polyglot_onboard import (
    apply_onboarding,
    detect_polyglot_stacks,
    preview_onboarding,
    synthesize_ops_config,
    validate_cold_health,
)


def _make_python_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample-py"\nversion = "0.1.0"\ndependencies = ["pytest"]\n',
        encoding="utf-8",
    )
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_sample.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    return root


def _make_ts_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-ts",
                "version": "1.0.0",
                "scripts": {"test": "vitest run", "build": "tsc --noEmit"},
                "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (root / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    return root


def _make_rust_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "sample-rs"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    return root


def _make_go_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.com/sample-go\n\ngo 1.22\n", encoding="utf-8")
    return root


def _make_monorepo(root: Path) -> Path:
    _make_python_repo(root / "services" / "api")
    _make_ts_repo(root / "apps" / "web")
    _make_rust_repo(root / "crates" / "core")
    _make_go_repo(root / "cmd" / "worker")
    return root


@pytest.mark.parametrize(
    ("factory", "expected_lang"),
    [
        (_make_python_repo, "python"),
        (_make_ts_repo, "typescript"),
        (_make_rust_repo, "rust"),
        (_make_go_repo, "go"),
    ],
)
def test_cold_polyglot_single_language(tmp_path: Path, factory: Any, expected_lang: str) -> None:
    repo = factory(tmp_path)
    stacks = detect_polyglot_stacks(repo)
    assert len(stacks) == 1
    assert stacks[0]["language"] == expected_lang
    assert stacks[0]["root"] == "."

    ops_cfg = synthesize_ops_config(repo)
    assert expected_lang in ops_cfg["polyglot"]["languages"]
    assert len(ops_cfg["fast_gates"]) == 1
    assert ops_cfg["owned_globs"]

    preview = preview_onboarding(repo)
    assert not (repo / ".ops").exists(), "preview_onboarding must not write .ops to disk"
    health = validate_cold_health(preview)
    assert health["ok"] is True
    assert health["warn_count"] == 0

    target = apply_onboarding(repo)
    assert target == repo / ".ops" / "fractalpus.json"
    assert target.is_file()
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert expected_lang in loaded["polyglot"]["languages"]


def test_cold_polyglot_monorepo(tmp_path: Path) -> None:
    repo = _make_monorepo(tmp_path)
    stacks = detect_polyglot_stacks(repo)
    langs = {s["language"] for s in stacks}
    assert {"python", "typescript", "rust", "go"}.issubset(langs)

    roots = {s["root"] for s in stacks}
    assert {"services/api", "apps/web", "crates/core", "cmd/worker"}.issubset(roots)

    preview = preview_onboarding(repo)
    assert not (repo / ".ops").exists()
    health = validate_cold_health(preview)
    assert health["ok"] is True
    assert health["warn_count"] == 0
    assert len(preview["disjoint_globs"]) >= 4


def test_repo_profiler_includes_polyglot_onboarding(tmp_path: Path) -> None:
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import repo_profiler  # type: ignore[import-not-found]

    repo = _make_python_repo(tmp_path)
    profile = repo_profiler.profile_repo(repo)
    assert "polyglot_onboarding" in profile
    assert not (repo / ".ops").exists()
