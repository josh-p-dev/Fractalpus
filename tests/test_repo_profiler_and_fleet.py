"""Tests for universal repo auto-profiler, multi-repo fleet registry, packaging, config & docs."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402
import fractalpus_cli  # noqa: E402
import migrations  # noqa: E402
import repo_profiler  # noqa: E402

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None


def _run_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


# === SECTION: L2-A (Repo Profiler & init --auto) ===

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

        # Exact v1.0 header + zero-drift managed block written directly by `init --auto`
        assert agents_text.startswith("# AutoApp — Project Cartridge (`AGENTS.md`)\n\n")
        assert "<!-- FRACTALPUS:MANAGED:START -->" in agents_text
        assert "<!-- FRACTALPUS:MANAGED:END -->" in agents_text
        assert "## 3. Project-Specific Rules" in agents_text
        assert "`pytest`" in agents_text
        assert "`ruff check .`" in agents_text

        mig_res = migrations.migrate_agents_md(repo_dir=repo, plugin_root=REPO_ROOT, cfg=cfg, dry_run=True)
        assert mig_res["status"] == "unchanged"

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

        pcp_project = repo / ".ops" / "pcp" / "project.md"
        if pcp_project.is_file():
            pcp_text = pcp_project.read_text(encoding="utf-8")
            assert "cargo test" not in pcp_text
            assert "fractalpus init --auto" in pcp_text
        cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
        assert "repo_profile" not in cfg
        agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
        assert "*(Add your build/test commands, architecture invariants, and domain constraints here.)*" in agents_text
# === END SECTION: L2-A ===


# === SECTION: L2-B (Fleet Registry & Upgrade --all-repos) ===

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink() or fractalpus_cli._is_junction(p):
            snap[rel] = f"LINK:{os.readlink(p)}".encode("utf-8")
        elif p.is_file():
            snap[rel] = p.read_bytes()
    return snap


class TestFleetRegistry:
    def test_resolve_path_precedence(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        explicit = tmp_path / "explicit.json"
        env_path = tmp_path / "env.json"

        monkeypatch.delenv("FRACTALPUS_FLEET_REGISTRY", raising=False)
        default_path = migrations.resolve_fleet_registry_path()
        assert default_path == Path.home() / ".config" / "fractalpus" / "repos.json"

        monkeypatch.setenv("FRACTALPUS_FLEET_REGISTRY", str(env_path))
        assert migrations.resolve_fleet_registry_path() == env_path
        assert migrations.resolve_fleet_registry_path(explicit) == explicit

    def test_load_missing_and_corrupt_registry(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.json"
        assert migrations.load_fleet_registry(missing) == {"version": 1, "repos": []}

        # Corrupt JSON
        bad_json = tmp_path / "bad_json.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        with pytest.raises(ValueError, match="invalid JSON"):
            migrations.load_fleet_registry(bad_json)
        assert bad_json.read_text(encoding="utf-8") == "{not-json"

        # Non-dict JSON
        non_dict = tmp_path / "non_dict.json"
        non_dict.write_text("[]", encoding="utf-8")
        with pytest.raises(ValueError, match="expected JSON object"):
            migrations.load_fleet_registry(non_dict)

        # Unsupported version
        bad_ver = tmp_path / "bad_ver.json"
        _write_json(bad_ver, {"version": 99, "repos": []})
        with pytest.raises(ValueError, match="unsupported fleet registry version"):
            migrations.load_fleet_registry(bad_ver)

        # Non-list repos
        bad_repos = tmp_path / "bad_repos.json"
        _write_json(bad_repos, {"version": 1, "repos": {}})
        with pytest.raises(ValueError, match="expected 'repos' list"):
            migrations.load_fleet_registry(bad_repos)

        # Entry missing path
        bad_entry = tmp_path / "bad_entry.json"
        _write_json(bad_entry, {"version": 1, "repos": [{"name": "orphan"}]})
        with pytest.raises(ValueError, match="missing non-empty 'path'"):
            migrations.load_fleet_registry(bad_entry)

        # Corrupt registry must NOT be clobbered on register
        repo = tmp_path / "repo_a"
        repo.mkdir()
        with pytest.raises(ValueError):
            migrations.register_fleet_repo(repo, registry_path=bad_json)
        assert bad_json.read_text(encoding="utf-8") == "{not-json"

    def test_pytest_default_registry_guard(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)
        monkeypatch.delenv("FRACTALPUS_FLEET_REGISTRY", raising=False)
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_fleet::guard")

        repo = tmp_path / "auto_repo"
        repo.mkdir()
        res = migrations.register_fleet_repo(repo, auto=True)
        assert res == {"skipped": True, "reason": "pytest_default_registry_guard"}
        assert not (fake_home / ".config" / "fractalpus" / "repos.json").exists()

    def test_register_dedupe_and_remove_variants(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reg = tmp_path / "repos.json"
        repo = tmp_path / "AlphaRepo"
        repo.mkdir()

        times = iter(["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"])
        monkeypatch.setattr(migrations, "_utc_now_iso", lambda: next(times, "2026-01-04T00:00:00Z"))

        added = migrations.register_fleet_repo(repo, registry_path=reg)
        assert added["action"] == "added"
        assert added["entry"]["name"] == "AlphaRepo"
        assert added["entry"]["added_at"] == "2026-01-01T00:00:00Z"
        assert added["entry"]["last_seen_at"] == "2026-01-01T00:00:00Z"

        # Re-register via dot-dot path variant (and uppercase on Windows)
        variant = repo / ".." / repo.name
        if os.name == "nt":
            variant_arg: str | Path = str(variant).upper()
        else:
            variant_arg = variant

        updated = migrations.register_fleet_repo(variant_arg, name="alpha-custom", registry_path=reg)
        assert updated["action"] == "updated"
        assert updated["entry"]["name"] == "alpha-custom"
        assert updated["entry"]["added_at"] == "2026-01-01T00:00:00Z"
        assert updated["entry"]["last_seen_at"] == "2026-01-02T00:00:00Z"

        # Updating without explicit name preserves custom name
        updated2 = migrations.register_fleet_repo(repo, registry_path=reg)
        assert updated2["action"] == "updated"
        assert updated2["entry"]["name"] == "alpha-custom"
        assert updated2["entry"]["last_seen_at"] == "2026-01-03T00:00:00Z"

        listed = migrations.list_fleet_repos(registry_path=reg)
        assert listed["version"] == 1
        assert len(listed["repos"]) == 1
        assert listed["repos"][0]["exists"] is True

        # Remove by unique case-insensitive name
        removed = migrations.remove_fleet_repo("ALPHA-CUSTOM", registry_path=reg)
        assert removed["removed"] is True
        assert len(removed["removed_entries"]) == 1
        assert migrations.list_fleet_repos(registry_path=reg)["repos"] == []

        # Ambiguous case-insensitive names should NOT remove either
        r1 = tmp_path / "one"
        r2 = tmp_path / "two"
        r1.mkdir()
        r2.mkdir()
        migrations.register_fleet_repo(r1, name="Service", registry_path=reg)
        migrations.register_fleet_repo(r2, name="service", registry_path=reg)
        amb = migrations.remove_fleet_repo("SERVICE", registry_path=reg)
        assert amb["removed"] is False
        assert len(migrations.list_fleet_repos(registry_path=reg)["repos"]) == 2

        # Exact name match resolves cleanly
        exact = migrations.remove_fleet_repo("Service", registry_path=reg)
        assert exact["removed"] is True
        assert [e["name"] for e in exact["removed_entries"]] == ["Service"]

        # Remove by path works even if directory is already deleted
        r2.rmdir()
        assert migrations.list_fleet_repos(registry_path=reg)["repos"][0]["exists"] is False
        by_path = migrations.remove_fleet_repo(r2, registry_path=reg)
        assert by_path["removed"] is True
        assert migrations.list_fleet_repos(registry_path=reg)["repos"] == []

        # Removing from nonexistent registry returns removed=False without creating file
        nonexistent_reg = tmp_path / "never_created.json"
        noop = migrations.remove_fleet_repo("anything", registry_path=nonexistent_reg)
        assert noop["removed"] is False
        assert not nonexistent_reg.exists()

    def test_cli_fleet_add_list_remove_and_errors(self, tmp_path: Path) -> None:
        reg = tmp_path / "fleet" / "repos.json"
        env = {"FRACTALPUS_FLEET_REGISTRY": str(reg)}
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()

        # Empty list
        empty_proc = _run_cli("fleet", "list", "--json", env_extra=env)
        assert empty_proc.returncode == 0, empty_proc.stderr
        assert json.loads(empty_proc.stdout)["repos"] == []

        # Add missing dir fails cleanly
        bad_add = _run_cli("fleet", "add", str(tmp_path / "missing_dir"), "--json", env_extra=env)
        assert bad_add.returncode == 1
        assert "does not exist" in json.loads(bad_add.stdout)["error"]

        # Add repo_a with custom name and repo_b default name
        p_a = _run_cli("fleet", "add", str(repo_a), "--name", "app-a", "--json", env_extra=env)
        assert p_a.returncode == 0, p_a.stdout + p_a.stderr
        data_a = json.loads(p_a.stdout)
        assert data_a["action"] == "added"
        assert data_a["entry"]["name"] == "app-a"

        p_b = _run_cli("fleet", "add", str(repo_b), env_extra=env)
        assert p_b.returncode == 0, p_b.stdout + p_b.stderr
        assert "added: repo_b" in p_b.stdout

        # List human + JSON
        list_json = _run_cli("fleet", "list", "--json", env_extra=env)
        assert list_json.returncode == 0
        items = json.loads(list_json.stdout)["repos"]
        assert {i["name"] for i in items} == {"app-a", "repo_b"}
        assert all(i["exists"] is True for i in items)

        list_human = _run_cli("fleet", "list", env_extra=env)
        assert list_human.returncode == 0
        assert "app-a" in list_human.stdout
        assert "repo_b" in list_human.stdout

        # Remove by name and by path
        rem_name = _run_cli("fleet", "remove", "app-a", "--json", env_extra=env)
        assert rem_name.returncode == 0, rem_name.stdout + rem_name.stderr
        assert json.loads(rem_name.stdout)["removed"] is True

        rem_path = _run_cli("fleet", "remove", str(repo_b), env_extra=env)
        assert rem_path.returncode == 0, rem_path.stdout + rem_path.stderr
        assert "removed: repo_b" in rem_path.stdout

        # Removing nonexistent target exits non-zero
        rem_miss = _run_cli("fleet", "remove", "ghost", "--json", env_extra=env)
        assert rem_miss.returncode == 1
        assert json.loads(rem_miss.stdout)["removed"] is False

        # Corrupt registry fails cleanly
        reg.write_text("{corrupt", encoding="utf-8")
        corrupt_list = _run_cli("fleet", "list", "--json", env_extra=env)
        assert corrupt_list.returncode == 1
        assert "invalid JSON" in json.loads(corrupt_list.stdout)["error"]


class TestUpgradeAllRepos:
    def test_single_upgrade_auto_registers_unless_dry_run(self, tmp_path: Path) -> None:
        reg = tmp_path / "repos.json"
        env = {"FRACTALPUS_FLEET_REGISTRY": str(reg)}
        repo = tmp_path / "single_repo"
        repo.mkdir()
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir()

        # --dry-run must NOT create or modify the registry
        dry = _run_cli(
            "upgrade",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
            "--dry-run",
            "--json",
            env_extra=env,
        )
        assert dry.returncode == 0, dry.stdout + dry.stderr
        assert not reg.exists()

        # Real upgrade auto-registers while keeping single-repo JSON schema intact
        real = _run_cli(
            "upgrade",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert real.returncode == 0, real.stdout + real.stderr
        payload = json.loads(real.stdout)
        assert "all_repos" not in payload
        assert set(payload.keys()) == {
            "repo_dir",
            "dry_run",
            "changed",
            "plugin_refresh",
            "config",
            "agents_md",
            "legacy_plugins",
            "migration_note",
            "actions",
            "warnings",
        }
        listed = migrations.list_fleet_repos(registry_path=reg)
        assert len(listed["repos"]) == 1
        assert Path(listed["repos"][0]["path"]).resolve() == repo.resolve()

    def test_all_repos_dry_run_purity_and_missing_repo_handling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reg = tmp_path / "repos.json"
        env = {"FRACTALPUS_FLEET_REGISTRY": str(reg)}
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir()

        # Repo 1: legacy ORG_CONFIG.json needing migration
        repo1 = tmp_path / "repo_legacy"
        (repo1 / ".ops").mkdir(parents=True)
        _write_json(
            repo1 / ".ops" / "ORG_CONFIG.json",
            {"schema_version": "0.9", "default_l1_model": "fleet-l1", "github_repo": "acme/one"},
        )

        # Repo 2: initialized v1.0 repo needing AGENTS.md managed-block wrap
        repo2 = tmp_path / "repo_v1"
        assert _run_cli("init", str(repo2), "--project", "FleetV1").returncode == 0
        # Overwrite with an unmarked legacy v1.0 header to simulate a pre-managed-block repo
        (repo2 / "AGENTS.md").write_text("# FleetV1 — Legacy v1.0\n\nCustom rules.\n", encoding="utf-8")

        # Repo 3: registered then deleted
        repo3 = tmp_path / "repo_deleted"
        repo3.mkdir()

        migrations.register_fleet_repo(repo1, registry_path=reg)
        migrations.register_fleet_repo(repo2, registry_path=reg)
        migrations.register_fleet_repo(repo3, registry_path=reg)
        repo3.rmdir()

        # Dry-run MUST make zero changes across repos, plugins dir, and registry
        snap_r1 = _snapshot_tree(repo1)
        snap_r2 = _snapshot_tree(repo2)
        snap_plugins = _snapshot_tree(plugins_dir)
        snap_reg = reg.read_bytes()

        dry_proc = _run_cli(
            "upgrade",
            "--all-repos",
            "--dry-run",
            "--migrate-legacy",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert dry_proc.returncode == 0, dry_proc.stdout + dry_proc.stderr
        dry_data = json.loads(dry_proc.stdout)
        assert dry_data["all_repos"] is True
        assert dry_data["dry_run"] is True
        assert dry_data["summary"] == {
            "total": 3,
            "upgraded": 2,
            "unchanged": 0,
            "missing": 1,
            "errors": 0,
        }
        assert _snapshot_tree(repo1) == snap_r1
        assert _snapshot_tree(repo2) == snap_r2
        assert _snapshot_tree(plugins_dir) == snap_plugins
        assert reg.read_bytes() == snap_reg

        # Verify plugin install refresh is invoked EXACTLY ONCE across all repos
        refresh_calls = 0
        orig_refresh = fractalpus_cli._refresh_plugin_install

        def _counting_refresh(**kwargs: Any) -> dict[str, Any]:
            nonlocal refresh_calls
            refresh_calls += 1
            return orig_refresh(**kwargs)

        monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT))
        monkeypatch.setenv("FRACTALPUS_FLEET_REGISTRY", str(reg))
        monkeypatch.setattr(fractalpus_cli, "_refresh_plugin_install", _counting_refresh)

        rc = fractalpus_cli.main([
            "upgrade",
            "--all-repos",
            "--migrate-legacy",
            "--plugins-dir",
            str(plugins_dir),
        ])
        assert rc == 0
        assert refresh_calls == 1

        assert (repo1 / ".ops" / "fractalpus.json").is_file()
        assert (repo1 / ".ops" / "ORG_CONFIG.json.migrated.bak").is_file()
        assert "<!-- FRACTALPUS:MANAGED:START -->" in (repo2 / "AGENTS.md").read_text(encoding="utf-8")

        # Second run is strictly idempotent: unchanged=2, missing=1, errors=0
        second = _run_cli(
            "upgrade",
            "--all-repos",
            "--migrate-legacy",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert second.returncode == 0, second.stdout + second.stderr
        second_data = json.loads(second.stdout)
        assert second_data["summary"] == {
            "total": 3,
            "upgraded": 0,
            "unchanged": 2,
            "missing": 1,
            "errors": 0,
        }
        statuses = {r["name"]: r["status"] for r in second_data["repos"]}
        assert statuses == {
            "repo_legacy": "unchanged",
            "repo_v1": "unchanged",
            "repo_deleted": "missing",
        }

    def test_all_repos_continues_past_repo_error_and_returns_exit_1(self, tmp_path: Path) -> None:
        reg = tmp_path / "repos.json"
        env = {"FRACTALPUS_FLEET_REGISTRY": str(reg)}
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir()

        repo_bad = tmp_path / "repo_bad"
        repo_bad.mkdir()
        (repo_bad / "AGENTS.md").write_text(
            "<!-- FRACTALPUS:MANAGED:START -->\n<!-- FRACTALPUS:MANAGED:START -->\n",
            encoding="utf-8",
        )
        repo_good = tmp_path / "repo_good"
        assert _run_cli("init", str(repo_good), "--project", "GoodApp").returncode == 0
        # Overwrite with an unmarked legacy v1.0 header so upgrade has work to perform
        (repo_good / "AGENTS.md").write_text("# GoodApp — Legacy v1.0\n\nCustom rules.\n", encoding="utf-8")

        migrations.register_fleet_repo(repo_bad, registry_path=reg)
        migrations.register_fleet_repo(repo_good, registry_path=reg)

        proc = _run_cli(
            "upgrade",
            "--all-repos",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert proc.returncode == 1
        data = json.loads(proc.stdout)
        assert data["summary"] == {
            "total": 2,
            "upgraded": 1,
            "unchanged": 0,
            "missing": 0,
            "errors": 1,
        }
        statuses = {r["name"]: r["status"] for r in data["repos"]}
        assert statuses == {"repo_bad": "error", "repo_good": "upgraded"}

    def test_all_repos_empty_and_corrupt_registry(self, tmp_path: Path) -> None:
        reg = tmp_path / "repos.json"
        env = {"FRACTALPUS_FLEET_REGISTRY": str(reg)}
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir()

        empty = _run_cli(
            "upgrade",
            "--all-repos",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert empty.returncode == 0, empty.stdout + empty.stderr
        empty_data = json.loads(empty.stdout)
        assert empty_data["summary"] == {
            "total": 0,
            "upgraded": 0,
            "unchanged": 0,
            "missing": 0,
            "errors": 0,
        }

        reg.write_text("not json!", encoding="utf-8")
        corrupt = _run_cli(
            "upgrade",
            "--all-repos",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
            env_extra=env,
        )
        assert corrupt.returncode == 1
        assert "invalid JSON" in json.loads(corrupt.stdout)["error"]


# === SECTION: L2-C (Packaging, Config & Docs) ===


class TestPackagingAndConfig:
    """Validate PEP 639 packaging, data-files bundling, config defaults, role_overrides, and docs."""

    def test_pyproject_spdx_license_and_data_files(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        text = pyproject_path.read_text(encoding="utf-8")

        if _tomllib is not None:
            data = _tomllib.loads(text)
            assert data["build-system"]["requires"] == ["setuptools>=77.0.3", "wheel"]
            project = data["project"]
            assert project["license"] == "LicenseRef-MITNC-1.0"
            assert project["license-files"] == ["LICENSE"]
            assert "License :: OSI Approved :: MIT License" not in project.get("classifiers", [])
            plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
            assert project["version"] == plugin["version"]

            data_files = data["tool"]["setuptools"]["data-files"]
            assert isinstance(data_files, dict)
            root_entries = data_files.get("share/fractalpus", [])
            for required_root in (
                "plugin.json",
                "fractalpus.config.json",
                "fractalpus.config.schema.json",
                "hooks.json",
            ):
                assert required_root in root_entries, f"Missing {required_root} in share/fractalpus"

            all_targets = "\n".join(data_files.keys())
            for required_dir in ("pcp", "rules", "skills", "templates", "examples"):
                assert f"share/fractalpus/{required_dir}" in all_targets, (
                    f"Missing share/fractalpus/{required_dir} in [tool.setuptools.data-files]"
                )
        else:
            assert 'requires = ["setuptools>=77.0.3", "wheel"]' in text
            assert 'license = "LicenseRef-MITNC-1.0"' in text
            assert 'license-files = ["LICENSE"]' in text
            assert "License :: OSI Approved :: MIT License" not in text
            assert "[tool.setuptools.data-files]" in text
            for required in (
                "plugin.json",
                "fractalpus.config.json",
                "fractalpus.config.schema.json",
                "hooks.json",
                "share/fractalpus/pcp",
                "share/fractalpus/rules",
                "share/fractalpus/skills",
                "share/fractalpus/templates",
                "share/fractalpus/examples",
            ):
                assert required in text, f"Missing {required!r} in pyproject.toml"

    def test_config_and_presets_include_wave2_defaults(self) -> None:
        schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))
        assert "role_overrides" in schema["properties"]["models"]["properties"]
        for section in ("planning", "routing", "chief_of_staff"):
            assert section in schema["properties"], f"Missing {section!r} in schema"
            assert schema["properties"][section]["additionalProperties"] is False

        config_files = [
            REPO_ROOT / "fractalpus.config.json",
            *sorted((REPO_ROOT / "examples").glob("preset-*.json")),
        ]
        assert len(config_files) == 4, config_files

        for path in config_files:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            role_overrides = cfg["models"].get("role_overrides")
            assert isinstance(role_overrides, dict) and role_overrides, f"Missing role_overrides in {path.name}"
            for role in ("chief_of_staff", "researcher", "skeptic", "verifier"):
                assert isinstance(role_overrides.get(role), str) and role_overrides[role].strip(), (
                    f"Missing role_overrides[{role!r}] in {path.name}"
                )

            assert isinstance(cfg.get("planning"), dict), f"Missing planning in {path.name}"
            assert "enabled" in cfg["planning"]
            assert "auto_research_before_plan" in cfg["planning"]
            assert "require_issue_plan" in cfg["planning"]
            default_max_l2 = cfg["planning"]["default_max_l2_per_l1"]
            assert default_max_l2 is None or default_max_l2 == 0 or (
                isinstance(default_max_l2, int) and default_max_l2 >= 1
            )

            assert isinstance(cfg.get("routing"), dict), f"Missing routing in {path.name}"
            assert cfg["routing"]["mode"] in ("balanced", "budget-fast", "frontier-heavy")
            assert isinstance(cfg["routing"]["allow_fallback"], bool)
            assert isinstance(cfg["routing"]["respect_role_overrides"], bool)

            assert isinstance(cfg.get("chief_of_staff"), dict), f"Missing chief_of_staff in {path.name}"
            assert cfg["chief_of_staff"]["role"] == "chief_of_staff"
            assert isinstance(cfg["chief_of_staff"]["default_model_tier"], str)
            assert "L1" in cfg["chief_of_staff"]["allow_at_levels"]

    def test_resolve_model_role_override_and_bans(self) -> None:
        cfg = {
            "models": {
                "l0": "gemini-4-neon-high",
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "worker": "gemini-helium-medium",
                "subagent": "gemini-helium-medium",
                "aliases": {"cheap": "gemini-helium-low"},
                "role_overrides": {
                    "chief_of_staff": "worker",
                    "researcher": "cheap",
                    "banned_child": "gemini-4-neon-high",
                    "banned_univ": "claude-sonnet",
                },
            },
            "banned_models": {
                "universal_substrings": ["claude", "carbon", "flash-lite"],
                "child_only_substrings": ["neon-high"],
            },
            "routing": {
                "mode": "balanced",
                "allow_fallback": True,
                "respect_role_overrides": True,
            },
        }

        # Tier alias resolves cleanly to worker tier
        assert config_loader.resolve_model("l1", role="chief_of_staff", cfg=cfg) == "gemini-helium-medium"
        # Model alias resolves cleanly
        assert config_loader.resolve_model("l1", role="researcher", cfg=cfg) == "gemini-helium-low"
        # Explicit model always wins over role_overrides
        assert (
            config_loader.resolve_model("l1", explicit="gemini-helium-high", role="chief_of_staff", cfg=cfg)
            == "gemini-helium-high"
        )
        # Child-banned role override is rejected below L0, falling back to tier model
        assert config_loader.resolve_model("l1", role="banned_child", cfg=cfg) == "gemini-4-neon-medium"
        # Universally banned role override is rejected even at L0
        assert config_loader.resolve_model("l0", role="banned_univ", cfg=cfg) == "gemini-4-neon-high"
        # Backward-compatible callers without role continue to return tier model
        assert config_loader.resolve_model("l1", cfg=cfg) == "gemini-4-neon-medium"
        # Respect routing.respect_role_overrides = False
        cfg_no_override = json.loads(json.dumps(cfg))
        cfg_no_override["routing"]["respect_role_overrides"] = False
        assert (
            config_loader.resolve_model("l1", role="chief_of_staff", cfg=cfg_no_override)
            == "gemini-4-neon-medium"
        )

    def test_resolve_plugin_root_env_and_wheel_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)

        # FRACTALPUS_ROOT takes precedence over PLUGIN_ROOT
        fr_root = tmp_path / "fr_root"
        fr_root.mkdir()
        (fr_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")
        pr_root = tmp_path / "pr_root"
        pr_root.mkdir()
        (pr_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")

        monkeypatch.setenv("FRACTALPUS_ROOT", str(fr_root))
        monkeypatch.setenv("PLUGIN_ROOT", str(pr_root))
        assert config_loader.resolve_plugin_root() == fr_root

        # Simulate wheel install where __file__ parent has no config/pcp markers
        monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        fake_site = tmp_path / "site-packages" / "scripts" / "config_loader.py"
        fake_site.parent.mkdir(parents=True)
        fake_site.write_text("", encoding="utf-8")
        fake_prefix = tmp_path / "venv"
        wheel_share = fake_prefix / "share" / "fractalpus"
        (wheel_share / "pcp").mkdir(parents=True)

        monkeypatch.setattr(config_loader, "__file__", str(fake_site))
        monkeypatch.setattr(config_loader.importlib.util, "find_spec", lambda _name: None)
        monkeypatch.setattr(sys, "prefix", str(fake_prefix))
        assert config_loader.resolve_plugin_root() == wheel_share

    def test_docs_synced_with_wave2_terms_and_topology_lock(self) -> None:
        required_terms = (
            "init --auto",
            "upgrade --all-repos",
            "fleet",
            "chief_of_staff",
            "role_overrides",
            "rsi_metrics.py",
            "apply-plan",
            "close-wave",
            "rotate-shift",
            "/ops-delegate",
            "6-layer",
            "fractalpus.local.json",
            "L2 ONLY",
        )
        for doc_name in ("README.md", "llms.txt", "docs/AGENT-SETUP.md"):
            content = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
            low = content.lower()
            assert "4-layer" not in low, f"Stale '4-layer' reference remains in {doc_name}"
            for term in required_terms:
                assert term.lower() in low, f"Missing {term!r} in {doc_name}"
            assert "rsi ethos" in low, f"Missing RSI Ethos reference in {doc_name}"

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        assert "@grok" not in readme.lower()
        for line in (
            "Friction is a gift.",
            "Hone autonomic reflex.",
            "Improve through the work.",
            "Channel the water.",
            "Up hill is the only way.",
            "Physics, not wishes.",
            "Signal-to-noisemaxx.",
            "Snoop does not roll his own joints.",
            "There's a guy for that.",
            "Go deep, go wide. Do.",
            "Reduce, Reuse, Recycle.",
            "Take the wheel and drive.",
        ):
            assert line in readme, f"Missing RSI Ethos line in README.md: {line!r}"
