"""Tests for universal repo auto-profiler and fleet management."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# === SECTION: L2-A (Repo Profiler & init --auto) ===
import migrations  # noqa: E402
import repo_profiler  # noqa: E402


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_profiler_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_profiler.py"), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_no_machine_local_paths(text: str) -> None:
    assert not re.search(r"[A-Za-z]:\\{1,2}Users\\{1,2}(?!<|user\b)", text, re.IGNORECASE), (
        f"Windows user path leaked:\n{text}"
    )
    assert not re.search(r"(?<![A-Za-z0-9_.-])/Users/(?!<|user\b)", text), (
        f"macOS user path leaked:\n{text}"
    )
    assert not re.search(r"(?<![A-Za-z0-9_.-])/home/(?!<|user\b)", text), (
        f"Linux home path leaked:\n{text}"
    )


class TestRepoProfiler:
    def test_python_uv_fastapi_pytest_ruff_mypy(self, tmp_path: Path) -> None:
        repo = tmp_path / "py_api"
        (repo / "src").mkdir(parents=True)
        (repo / "tests").mkdir()
        (repo / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["hatchling"]\n\n'
            '[project]\nname = "py-api"\nversion = "0.1.0"\n'
            'dependencies = [\n  "fastapi>=0.110",\n]\n\n'
            '[project.optional-dependencies]\n'
            'dev = ["pytest>=8.0", "ruff>=0.5", "mypy>=1.10"]\n\n'
            '[tool.uv]\nmanaged = true\n\n'
            '[tool.ruff]\nline-length = 100\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (repo / "src" / "app.py").write_text("app = None\n", encoding="utf-8")
        (repo / "tests" / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")

        profile = repo_profiler.profile_repo(repo)
        assert profile["repo_name"] == "py_api"
        assert profile["languages"] == ["python"]
        assert "fastapi" in profile["frameworks"]
        assert profile["package_managers"] == ["uv"]
        assert "uv build" in profile["commands"]["build"]
        assert "uv run pytest" in profile["commands"]["test"]
        assert "uv run ruff check ." in profile["commands"]["lint"]
        assert "uv run mypy ." in profile["commands"]["typecheck"]
        assert "Python" in profile["primary_stack"]
        assert "FastAPI" in profile["primary_stack"]
        assert profile["suggested_rules"]

        # Verify Python 3.10 TOML fallback produces identical dependency/tool signals
        parsed_fallback = repo_profiler._parse_toml_fallback(
            (repo / "pyproject.toml").read_text(encoding="utf-8")
        )
        deps_fb = repo_profiler._collect_python_deps_from_pyproject(parsed_fallback)
        assert {"fastapi", "pytest", "ruff", "mypy"}.issubset(deps_fb)
        assert "uv" in parsed_fallback["tool"]
        assert "ruff" in parsed_fallback["tool"]

    def test_python_poetry_django_and_flask(self, tmp_path: Path) -> None:
        django_repo = tmp_path / "dj_app"
        django_repo.mkdir()
        (django_repo / "pyproject.toml").write_text(
            '[tool.poetry]\nname = "dj-app"\n\n'
            '[tool.poetry.dependencies]\npython = "^3.11"\ndjango = "^5.0"\n\n'
            '[tool.poetry.group.dev.dependencies]\npytest = "^8.0"\n',
            encoding="utf-8",
        )
        (django_repo / "poetry.lock").write_text("", encoding="utf-8")
        p_dj = repo_profiler.profile_repo(django_repo)
        assert "django" in p_dj["frameworks"]
        assert p_dj["package_managers"] == ["poetry"]
        assert "poetry run pytest" in p_dj["commands"]["test"]

        flask_repo = tmp_path / "fl_app"
        flask_repo.mkdir()
        (flask_repo / "requirements.txt").write_text("Flask==3.0.0\npytest\n", encoding="utf-8")
        (flask_repo / "app.py").write_text("from flask import Flask\n", encoding="utf-8")
        p_fl = repo_profiler.profile_repo(flask_repo)
        assert "flask" in p_fl["frameworks"]
        assert "pip" in p_fl["package_managers"]
        assert "pytest" in p_fl["commands"]["test"]

    def test_node_ts_nextjs_pnpm_and_monorepo(self, tmp_path: Path) -> None:
        repo = tmp_path / "web_mono"
        (repo / "apps" / "web").mkdir(parents=True)
        (repo / "packages" / "ui").mkdir(parents=True)
        (repo / "package.json").write_text(
            json.dumps({
                "name": "web-mono",
                "packageManager": "pnpm@9.0.0",
                "scripts": {
                    "build": "turbo build",
                    "test": "vitest run",
                    "lint": "eslint .",
                    "typecheck": "tsc --noEmit",
                },
                "dependencies": {"next": "14.2.0", "react": "18.3.0"},
            }),
            encoding="utf-8",
        )
        (repo / "tsconfig.json").write_text("{}", encoding="utf-8")
        (repo / "pnpm-workspace.yaml").write_text(
            "packages:\n  - 'apps/*'\n  - 'packages/*'\n",
            encoding="utf-8",
        )
        (repo / "turbo.json").write_text("{}", encoding="utf-8")
        (repo / "apps" / "web" / "page.tsx").write_text("export default function P(){}\n", encoding="utf-8")

        profile = repo_profiler.profile_repo(repo)
        assert profile["languages"] == ["typescript"]
        assert profile["frameworks"] == ["nextjs", "react"]
        assert profile["package_managers"] == ["pnpm"]
        assert profile["monorepo"] == {
            "is_monorepo": True,
            "tool": "turbo",
            "workspaces": ["apps/*", "packages/*"],
        }
        assert profile["commands"]["build"] == ["pnpm build"]
        assert profile["commands"]["test"] == ["pnpm test"]
        assert profile["commands"]["lint"] == ["pnpm lint"]
        assert profile["commands"]["typecheck"] == ["pnpm typecheck"]
        assert "TypeScript / Next.js (pnpm)" in profile["primary_stack"]

    def test_node_vue_vite_yarn_and_bun_npm_workspaces(self, tmp_path: Path) -> None:
        vue_repo = tmp_path / "vue_site"
        vue_repo.mkdir()
        (vue_repo / "package.json").write_text(
            json.dumps({
                "dependencies": {"vue": "^3.4.0"},
                "devDependencies": {"vite": "^5.0.0"},
                "scripts": {"build": "vite build"},
                "workspaces": ["packages/*"],
            }),
            encoding="utf-8",
        )
        (vue_repo / "yarn.lock").write_text("", encoding="utf-8")
        (vue_repo / "main.js").write_text("console.log('hi')\n", encoding="utf-8")
        p = repo_profiler.profile_repo(vue_repo)
        assert p["languages"] == ["javascript"]
        assert p["frameworks"] == ["vite", "vue"]
        assert p["package_managers"] == ["yarn"]
        assert p["monorepo"] == {"is_monorepo": True, "tool": "yarn", "workspaces": ["packages/*"]}
        assert p["commands"]["build"] == ["yarn build"]

    def test_rust_workspace(self, tmp_path: Path) -> None:
        repo = tmp_path / "rs_ws"
        (repo / "crates" / "core").mkdir(parents=True)
        (repo / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/core", "crates/cli"]\n',
            encoding="utf-8",
        )
        (repo / "crates" / "core" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
        # Poison target/ dir that MUST be skipped
        (repo / "target" / "debug").mkdir(parents=True)
        (repo / "target" / "debug" / "fake.py").write_text("pass\n", encoding="utf-8")

        profile = repo_profiler.profile_repo(repo)
        assert profile["languages"] == ["rust"]
        assert profile["package_managers"] == ["cargo"]
        assert profile["monorepo"] == {
            "is_monorepo": True,
            "tool": "cargo",
            "workspaces": ["crates/cli", "crates/core"],
        }
        assert "cargo build" in profile["commands"]["build"]
        assert "cargo test" in profile["commands"]["test"]
        assert "cargo clippy --all-targets" in profile["commands"]["lint"]
        assert "cargo check" in profile["commands"]["typecheck"]
        assert "Rust (cargo)" in profile["primary_stack"]

    def test_go_work_and_golangci(self, tmp_path: Path) -> None:
        repo = tmp_path / "go_svc"
        (repo / "svc").mkdir(parents=True)
        (repo / "go.work").write_text("go 1.22\n\nuse (\n\t./svc\n\t./pkg\n)\n", encoding="utf-8")
        (repo / "go.mod").write_text("module example.com/svc\n\ngo 1.22\n", encoding="utf-8")
        (repo / ".golangci.yml").write_text("linters: {}\n", encoding="utf-8")
        (repo / "svc" / "main.go").write_text("package main\n", encoding="utf-8")

        profile = repo_profiler.profile_repo(repo)
        assert profile["languages"] == ["go"]
        assert profile["package_managers"] == ["go"]
        assert profile["monorepo"] == {
            "is_monorepo": True,
            "tool": "go",
            "workspaces": ["./pkg", "./svc"],
        }
        assert "go build ./..." in profile["commands"]["build"]
        assert "go test ./..." in profile["commands"]["test"]
        assert "go vet ./..." in profile["commands"]["lint"]
        assert "golangci-lint run" in profile["commands"]["lint"]

    def test_java_maven_and_gradle(self, tmp_path: Path) -> None:
        mv = tmp_path / "java_mv"
        mv.mkdir()
        (mv / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
        (mv / "Main.java").write_text("class Main {}\n", encoding="utf-8")
        p_mv = repo_profiler.profile_repo(mv)
        assert p_mv["languages"] == ["java"]
        assert p_mv["package_managers"] == ["maven"]
        assert "mvn -B test" in p_mv["commands"]["test"]

        gr = tmp_path / "java_gr"
        gr.mkdir()
        (gr / "build.gradle.kts").write_text("plugins {}\n", encoding="utf-8")
        (gr / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
        p_gr = repo_profiler.profile_repo(gr)
        assert p_gr["languages"] == ["java"]
        assert p_gr["package_managers"] == ["gradle"]
        assert "./gradlew test" in p_gr["commands"]["test"]
        assert "./gradlew check" in p_gr["commands"]["lint"]

    def test_cpp_cmake_and_docker_and_ci(self, tmp_path: Path) -> None:
        repo = tmp_path / "cpp_ops"
        (repo / "src").mkdir(parents=True)
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / ".circleci").mkdir(parents=True)
        (repo / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n", encoding="utf-8")
        (repo / "src" / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
        (repo / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
        (repo / "Dockerfile.dev").write_text("FROM alpine\n", encoding="utf-8")
        (repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (repo / "compose.prod.yaml").write_text("services: {}\n", encoding="utf-8")
        (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
        (repo / ".gitlab-ci.yml").write_text("stages: []\n", encoding="utf-8")
        (repo / ".circleci" / "config.yml").write_text("version: 2.1\n", encoding="utf-8")

        profile = repo_profiler.profile_repo(repo)
        assert profile["languages"] == ["cpp"]
        assert profile["package_managers"] == ["cmake"]
        assert "cmake -B build" in profile["commands"]["build"]
        assert "cmake --build build" in profile["commands"]["build"]
        assert "ctest --test-dir build --output-on-failure" in profile["commands"]["test"]
        assert profile["docker"] == {
            "present": True,
            "files": [
                "Dockerfile",
                "Dockerfile.dev",
                "compose.prod.yaml",
                "docker-compose.yml",
            ],
        }
        assert profile["ci"] == {
            "providers": ["circleci", "github-actions", "gitlab-ci"],
            "workflows": [
                ".circleci/config.yml",
                ".github/workflows/ci.yml",
                ".gitlab-ci.yml",
            ],
        }

    def test_ml_research_and_docs_and_skip_dirs(self, tmp_path: Path) -> None:
        ml_repo = tmp_path / "ml_lab"
        ml_repo.mkdir()
        (ml_repo / "requirements.txt").write_text(
            "torch>=2.3\ntransformers>=4.40\ntensorflow\njax\nscikit-learn\n",
            encoding="utf-8",
        )
        (ml_repo / "train.ipynb").write_text("{}\n", encoding="utf-8")
        # Poison skipped dirs
        for skip in ("node_modules", ".venv", "venv", "dist", "build", "__pycache__", ".next", ".tox"):
            d = ml_repo / skip
            d.mkdir()
            (d / "poison.rs").write_text("fn main() {}\n", encoding="utf-8")
            (d / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")

        p_ml = repo_profiler.profile_repo(ml_repo)
        assert p_ml["languages"] == ["ml", "python"]
        assert p_ml["frameworks"] == ["jax", "pytorch", "scikit-learn", "tensorflow", "transformers"]
        assert "rust" not in p_ml["languages"]

        sphinx_repo = tmp_path / "sphinx_docs"
        (sphinx_repo / "docs").mkdir(parents=True)
        (sphinx_repo / "docs" / "conf.py").write_text("extensions = ['sphinx.ext.autodoc']\n", encoding="utf-8")
        (sphinx_repo / "docs" / "index.rst").write_text("Docs\n====\n", encoding="utf-8")
        p_sp = repo_profiler.profile_repo(sphinx_repo)
        assert "docs" in p_sp["languages"]
        assert "sphinx" in p_sp["frameworks"]
        assert any("sphinx-build" in c for c in p_sp["commands"]["build"])

        mkdocs_repo = tmp_path / "mkdocs_site"
        mkdocs_repo.mkdir()
        (mkdocs_repo / "mkdocs.yml").write_text("site_name: Demo\n", encoding="utf-8")
        p_mk = repo_profiler.profile_repo(mkdocs_repo)
        assert p_mk["languages"] == ["docs"]
        assert "mkdocs" in p_mk["frameworks"]
        assert "mkdocs build --strict" in p_mk["commands"]["build"]

        docus_repo = tmp_path / "docus_site"
        docus_repo.mkdir()
        (docus_repo / "docusaurus.config.ts").write_text("export default {}\n", encoding="utf-8")
        (docus_repo / "package.json").write_text(
            json.dumps({"dependencies": {"@docusaurus/core": "3.0.0"}, "scripts": {"build": "docusaurus build"}}),
            encoding="utf-8",
        )
        p_doc = repo_profiler.profile_repo(docus_repo)
        assert "docs" in p_doc["languages"]
        assert "docusaurus" in p_doc["frameworks"]

    def test_render_helpers_and_cli_json_no_local_paths(self, tmp_path: Path) -> None:
        repo = tmp_path / "fullstack"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "fs"\nversion = "0.1.0"\n'
            'dependencies = ["pytest", "ruff"]\n',
            encoding="utf-8",
        )
        (repo / "package.json").write_text(
            json.dumps({"dependencies": {"next": "14.0.0"}, "scripts": {"build": "next build"}}),
            encoding="utf-8",
        )
        (repo / "pnpm-lock.yaml").write_text("", encoding="utf-8")
        (repo / "tsconfig.json").write_text("{}", encoding="utf-8")

        proc = _run_profiler_cli("--repo", str(repo), "--json")
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["primary_stack"] == "Python (pytest, ruff) + TypeScript / Next.js (pnpm)"

        pcp_md = repo_profiler.render_project_pcp_md(data)
        agents_rules = repo_profiler.render_agents_project_rules(data)
        assert "# Project PCP Overlay — fullstack" in pcp_md
        assert "Python (pytest, ruff) + TypeScript / Next.js (pnpm)" in pcp_md
        assert "## 3. Project-Specific Rules" in agents_rules
        assert "`pytest`" in agents_rules
        assert "`pnpm build`" in agents_rules

        _assert_no_machine_local_paths(pcp_md)
        _assert_no_machine_local_paths(agents_rules)
        assert str(repo) not in pcp_md
        assert str(repo) not in agents_rules


class TestInitAuto:
    def test_init_auto_stamps_pcp_agents_and_config_preserving_v1_header(self, tmp_path: Path) -> None:
        repo = tmp_path / "auto_repo"
        (repo / "tests").mkdir(parents=True)
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "auto-repo"\nversion = "0.1.0"\n'
            'dependencies = ["fastapi", "pytest", "ruff"]\n',
            encoding="utf-8",
        )
        (repo / "tests" / "test_smoke.py").write_text("def test_s(): pass\n", encoding="utf-8")
        (repo / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
        (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")

        proc = _run_cli("init", str(repo), "--auto", "--project", "AutoApp")
        assert proc.returncode == 0, proc.stdout + proc.stderr

        cfg_path = repo / ".ops" / "fractalpus.json"
        pcp_path = repo / ".ops" / "pcp" / "project.md"
        agents_path = repo / "AGENTS.md"

        assert cfg_path.is_file()
        assert pcp_path.is_file()
        assert agents_path.is_file()

        cfg_text = cfg_path.read_text(encoding="utf-8")
        pcp_text = pcp_path.read_text(encoding="utf-8")
        agents_text = agents_path.read_text(encoding="utf-8")

        # Zero machine-local paths in any of these 3 stamped files
        _assert_no_machine_local_paths(cfg_text)
        _assert_no_machine_local_paths(pcp_text)
        _assert_no_machine_local_paths(agents_text)
        assert str(repo) not in cfg_text
        assert str(repo) not in pcp_text
        assert str(repo) not in agents_text

        cfg = json.loads(cfg_text)
        assert "repo_profile" in cfg
        rp = cfg["repo_profile"]
        assert "repo_root" not in rp
        assert rp["languages"] == ["python"]
        assert "fastapi" in rp["frameworks"]
        assert "pytest" in rp["commands"]["test"]
        assert "ruff check ." in rp["commands"]["lint"]

        # Exact v1.0 header compatibility with `migrations.migrate_agents_md`
        assert agents_text.startswith("# AutoApp — Project Cartridge (`AGENTS.md`)\n\n")
        assert "## 3. Project-Specific Rules" in agents_text
        assert "`pytest`" in agents_text
        assert "`ruff check .`" in agents_text

        mig_res = migrations.migrate_agents_md(repo_dir=repo, plugin_root=REPO_ROOT, cfg=cfg, dry_run=True)
        assert mig_res["status"] == "updated"
        assert mig_res["mode"] == "wrapped_v1_header"

    def test_init_auto_force_preserves_existing_user_keys(self, tmp_path: Path) -> None:
        repo = tmp_path / "auto_force_repo"
        ops = repo / ".ops"
        ops.mkdir(parents=True)
        (ops / "fractalpus.json").write_text(
            json.dumps({"schema_version": "1.0", "custom_user_key": "keep-me", "org_name": "CustomOrg"}),
            encoding="utf-8",
        )
        (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")

        proc = _run_cli("init", str(repo), "--auto", "--force", "--project", "ForceApp")
        assert proc.returncode == 0, proc.stdout + proc.stderr

        cfg = json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))
        assert cfg["custom_user_key"] == "keep-me"
        assert cfg["org_name"] == "CustomOrg"
        assert cfg["repo_profile"]["languages"] == ["rust"]
        assert "cargo test" in cfg["repo_profile"]["commands"]["test"]

    def test_init_without_auto_unchanged(self, tmp_path: Path) -> None:
        repo = tmp_path / "plain_repo"
        repo.mkdir()
        (repo / "Cargo.toml").write_text('[package]\nname = "plain"\n', encoding="utf-8")

        proc = _run_cli("init", str(repo), "--project", "PlainApp")
        assert proc.returncode == 0, proc.stdout + proc.stderr

        assert not (repo / ".ops" / "pcp" / "project.md").exists()
        cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
        assert "repo_profile" not in cfg
        agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
        assert "*(Add your build/test commands, architecture invariants, and domain constraints here.)*" in agents_text
# === END SECTION: L2-A ===
