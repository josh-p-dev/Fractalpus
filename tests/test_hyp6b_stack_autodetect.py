"""Tests for fractalpus.onboarding.stack_autodetect_cell (HYP-6B #9635)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.onboarding.stack_autodetect_cell import StackProfile, detect_stacks


def test_empty_directory_returns_clean_profile(tmp_path: Path) -> None:
    profile = detect_stacks(tmp_path)
    assert isinstance(profile, StackProfile)
    assert profile.stacks == []
    assert profile.primary_stack is None
    assert profile.manifest_paths == []
    assert profile.recommended_test_commands == []
    assert profile.recommended_lint_commands == []
    assert profile.warnings == []

    serialized = json.dumps(profile.to_dict())
    assert json.loads(serialized)["stacks"] == []


def test_detect_python_stack(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[tool.pytest.ini_options]\n[tool.ruff]\nline-length = 100\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("pytest>=8\n", encoding="utf-8")

    profile = detect_stacks(tmp_path)
    assert profile.stacks == ["python"]
    assert profile.primary_stack == "python"
    assert profile.manifest_paths == ["pyproject.toml", "requirements.txt"]
    assert "pytest" in profile.recommended_test_commands
    assert "ruff check" in profile.recommended_lint_commands
    assert profile.warnings == []


def test_detect_node_ts_stack(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"test": "vitest", "lint": "eslint ."}}),
        encoding="utf-8",
    )
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")

    profile = detect_stacks(tmp_path)
    assert profile.stacks == ["node"]
    assert profile.primary_stack == "node"
    assert "package.json" in profile.manifest_paths
    assert "tsconfig.json" in profile.manifest_paths
    assert profile.recommended_test_commands == ["npm test"]
    assert profile.recommended_lint_commands == ["npm run lint"]
    assert profile.warnings == []


def test_detect_rust_go_blood_cloudflare_stacks(tmp_path: Path) -> None:
    rust_dir = tmp_path / "rust_app"
    rust_dir.mkdir()
    (rust_dir / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    rust_profile = detect_stacks(rust_dir)
    assert rust_profile.primary_stack == "rust"
    assert "cargo test" in rust_profile.recommended_test_commands
    assert "cargo clippy" in rust_profile.recommended_lint_commands

    go_dir = tmp_path / "go_app"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    go_profile = detect_stacks(go_dir)
    assert go_profile.primary_stack == "go"
    assert "go test ./..." in go_profile.recommended_test_commands

    blood_dir = tmp_path / "blood_app"
    blood_dir.mkdir()
    (blood_dir / "workspace.blood").write_text('name = "demo"\n', encoding="utf-8")
    blood_profile = detect_stacks(blood_dir)
    assert blood_profile.primary_stack == "blood"
    assert "blood test" in blood_profile.recommended_test_commands

    cf_dir = tmp_path / "worker_app"
    cf_dir.mkdir()
    (cf_dir / "wrangler.jsonc").write_text(
        '// Cloudflare worker config\n{"name": "demo-worker"}\n',
        encoding="utf-8",
    )
    cf_profile = detect_stacks(cf_dir)
    assert cf_profile.primary_stack == "cloudflare_workers"
    assert any("wrangler" in cmd for cmd in cf_profile.recommended_test_commands)
    assert cf_profile.warnings == []


def test_polyglot_monorepo_ranks_root_and_dedupes_commands(tmp_path: Path) -> None:
    # Root Python manifest should rank above sub-package manifests.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "mono"\n', encoding="utf-8")

    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"test": "node --test", "lint": "eslint ."}}),
        encoding="utf-8",
    )

    api = tmp_path / "api"
    api.mkdir()
    (api / "go.mod").write_text("module example.com/api\n", encoding="utf-8")

    worker = tmp_path / "edge"
    worker.mkdir()
    (worker / "wrangler.toml").write_text('name = "edge"\n', encoding="utf-8")

    profile = detect_stacks(tmp_path)
    assert profile.primary_stack == "python"
    assert set(profile.stacks) == {"python", "node", "go", "cloudflare_workers"}
    assert "pyproject.toml" in profile.manifest_paths
    assert "web/package.json" in profile.manifest_paths
    assert "api/go.mod" in profile.manifest_paths
    assert "edge/wrangler.toml" in profile.manifest_paths
    # Commands must be deduplicated.
    assert len(profile.recommended_test_commands) == len(set(profile.recommended_test_commands))
    assert len(profile.recommended_lint_commands) == len(set(profile.recommended_lint_commands))
    # Relative POSIX paths only (no absolute path prefix).
    for manifest in profile.manifest_paths:
        assert not manifest.startswith("/")
        assert ":\\" not in manifest
        assert "\\" not in manifest


def test_corrupt_manifests_degrade_gracefully_with_warnings(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{not valid json", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project\nbroken = true", encoding="utf-8")

    profile = detect_stacks(tmp_path)
    assert set(profile.stacks) == {"python", "node"}
    assert len(profile.warnings) == 2
    assert any("package.json" in w for w in profile.warnings)
    assert any("pyproject.toml" in w for w in profile.warnings)


def test_stack_detect_cli_command_discovery_and_json_output(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "cli-demo"\n[tool.pytest.ini_options]\n[tool.ruff]\nline-length = 100\n',
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "cli-demo-rs"\n', encoding="utf-8")

    registry = discover_commands()
    assert "stack-detect" in registry
    assert registry["stack-detect"].group == "onboarding"

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "stack-detect", "--repo", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["primary_stack"] == "python"
    assert payload["stacks"] == ["python", "rust"]
    assert "pyproject.toml" in payload["manifest_paths"]
    assert "Cargo.toml" in payload["manifest_paths"]
    assert "pytest" in payload["recommended_test_commands"]
    assert "cargo test" in payload["recommended_test_commands"]
    assert payload["warnings"] == []


def test_stack_detect_cli_human_output_and_missing_repo(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/cli\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "stack-detect", "--repo", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "Primary stack: go" in proc.stdout
    assert "go.mod" in proc.stdout

    missing = tmp_path / "does_not_exist"
    bad_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "stack-detect", "--repo", str(missing), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    bad_payload = json.loads(bad_proc.stdout)
    assert bad_payload["stacks"] == []
    assert bad_payload["warnings"]
