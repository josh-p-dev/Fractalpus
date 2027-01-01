"""CJ-3 #8401: Polyglot 8-stack profiler adapters & init-org cleanroom crucible tests."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.onboarding.multistack_cleanroom_suite import (
    _STACK_FIXTURES,
    POLYGLOT_EIGHT_STACKS,
    SUPPORTED_STACKS,
)
from fractalpus.onboarding.zero_to_swarm_wizard import run_zero_to_swarm_wizard
from fractalpus.stack_profiler.detector import profile_repo


def _write_files(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return root


@pytest.mark.parametrize(
    ("stack_name", "files", "expected_stack_id", "expected_test_cmd"),
    [
        (
            "java_maven",
            {
                "pom.xml": "<project><artifactId>demo</artifactId></project>\n",
                "src/main/java/App.java": "public class App {}\n",
            },
            "java",
            "mvn test",
        ),
        (
            "kotlin_gradle",
            {
                "build.gradle.kts": 'plugins { kotlin("jvm") }\n',
                "src/main/kotlin/Main.kt": "fun main() {}\n",
            },
            "java",
            "./gradlew test",
        ),
        (
            "csharp_dotnet",
            {
                "Demo.csproj": '<Project Sdk="Microsoft.NET.Sdk"></Project>\n',
                "src/Program.cs": "class Program {}\n",
            },
            "csharp",
            "dotnet test",
        ),
        (
            "go_module",
            {
                "go.mod": "module example.com/demo\n\ngo 1.22\n",
                "main.go": "package main\nfunc main() {}\n",
            },
            "go",
            "go test ./...",
        ),
        (
            "swift_pkg",
            {
                "Package.swift": "// swift-tools-version: 5.9\n",
                "Sources/App/Main.swift": "struct App {}\n",
            },
            "swift",
            "swift test",
        ),
        (
            "ruby_bundler",
            {
                "Gemfile": 'source "https://rubygems.org"\n',
                "lib/app.rb": "module App; end\n",
            },
            "ruby",
            "bundle exec rspec",
        ),
        (
            "php_composer",
            {
                "composer.json": '{"name": "demo/app"}\n',
                "src/App.php": "<?php\nclass App {}\n",
            },
            "php",
            "vendor/bin/phpunit",
        ),
        (
            "dart_flutter",
            {
                "pubspec.yaml": "name: demo\ndependencies:\n  flutter:\n    sdk: flutter\n",
                "lib/main.dart": "void main() {}\n",
            },
            "dart",
            "flutter test",
        ),
        (
            "dart_plain",
            {
                "pubspec.yaml": "name: demo_dart\n",
                "lib/main.dart": "void main() {}\n",
            },
            "dart",
            "dart test",
        ),
    ],
)
def test_polyglot_repos_are_not_unknown(
    tmp_path: Path,
    stack_name: str,
    files: dict[str, str],
    expected_stack_id: str,
    expected_test_cmd: str,
) -> None:
    repo = _write_files(tmp_path / stack_name, files)
    report = profile_repo(repo, emit_ledger=False)
    stack_ids = [s.stack_id for s in report.stacks]

    assert "unknown" not in stack_ids
    assert expected_stack_id in stack_ids
    assert expected_test_cmd in report.recommended_commands.get("test", [])


def test_monorepo_detects_multiple_ecosystems(tmp_path: Path) -> None:
    repo = _write_files(tmp_path / "monorepo", _STACK_FIXTURES["monorepo"])
    report = profile_repo(repo, emit_ledger=False)
    stack_ids = {s.stack_id for s in report.stacks}

    assert {"python", "typescript", "go"}.issubset(stack_ids)
    test_cmds = report.recommended_commands.get("test", [])
    assert any("pytest" in cmd for cmd in test_cmds)
    assert any("go test" in cmd for cmd in test_cmds)
    assert any("test" in cmd for cmd in test_cmds if "pytest" not in cmd and "go test" not in cmd)


@pytest.mark.parametrize("stack", POLYGLOT_EIGHT_STACKS)
def test_eight_stack_init_org_non_interactive_under_5s(
    tmp_path: Path,
    stack: str,
) -> None:
    assert stack in SUPPORTED_STACKS
    repo = _write_files(tmp_path / f"repo-{stack}", _STACK_FIXTURES[stack])
    user_cfg = tmp_path / f"user-cfg-{stack}.json"

    t0 = time.perf_counter()
    result = run_zero_to_swarm_wizard(
        repo,
        non_interactive=True,
        user_config_path=user_cfg,
        skip_doctor=True,
    )
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 5.0, f"{stack} init-org took {elapsed_s:.2f}s (>= 5.0s)"
    assert result.ok is True
    assert result.doctor_ok is not False

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    stack_profile = cfg.get("stack_profile")
    assert isinstance(stack_profile, dict)
    assert len(stack_profile.get("detected_stacks", [])) >= 1
    commands = stack_profile.get("commands", {})
    assert isinstance(commands.get("test"), list) and len(commands["test"]) >= 1
    assert isinstance(commands.get("lint"), list) and len(commands["lint"]) >= 1
