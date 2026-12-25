"""Tests for Wave 12-2 Zero-Config External Polyglot Cartridge v2."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402
import merge_train  # noqa: E402
import repo_profiler  # noqa: E402

EXPECTED_PACKAGE_KEYS = frozenset({
    "name",
    "path",
    "language",
    "package_manager",
    "test_cmd",
    "lint_cmd",
    "typecheck_cmd",
    "build_cmd",
})


def _make_polyglot_monorepo(root: Path) -> Path:
    """Create a nested polyglot monorepo: frontend/ (JS/TS), backend/ (Go), crates/core/ (Rust)."""
    fe = root / "frontend"
    fe.mkdir(parents=True)
    (fe / "package.json").write_text(
        json.dumps({
            "name": "web-frontend",
            "scripts": {
                "test": "vitest run",
                "lint": "biome check .",
                "typecheck": "tsc --noEmit",
                "build": "astro build",
            },
            "devDependencies": {
                "vitest": "^2.0.0",
                "@biomejs/biome": "^1.9.0",
                "astro": "^5.0.0",
            },
        }),
        encoding="utf-8",
    )

    be = root / "backend"
    be.mkdir(parents=True)
    (be / "go.mod").write_text(
        "module example.com/backend\n\ngo 1.22\n",
        encoding="utf-8",
    )
    (be / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")

    cr = root / "crates" / "core"
    cr.mkdir(parents=True)
    (cr / "Cargo.toml").write_text(
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (cr / "src").mkdir()
    (cr / "src" / "lib.rs").write_text("pub fn hello() -> i32 { 1 }\n", encoding="utf-8")
    return root


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)


def _commit_all(repo: Path, msg: str) -> str:
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo), check=True, capture_output=True)
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _make_init_args(
    repo: Path,
    *,
    auto: bool = True,
    preset: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        repo_dir=str(repo),
        project=None,
        mission=None,
        preset=preset,
        auto=auto,
        github_repo=None,
        worktree_root=None,
        ops_runtime_dir=None,
        interactive=False,
        codex_hooks=False,
        force=True,
        dry_run=False,
        json=True,
        json_out=True,
    )


def _make_doctor_args(repo: Path) -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo),
        plugins_dir=None,
        json=True,
        json_out=True,
        strict=False,
    )


def _run_cmd_init(repo: Path, *, auto: bool = True, preset: str | None = None) -> tuple[int, dict[str, Any]]:
    args = _make_init_args(repo, auto=auto, preset=preset)
    rc = fractalpus_cli.cmd_init(args)
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    return rc, cfg


# === 1. Nested Polyglot Monorepo Profiling ===


class TestNestedPolyglotMonorepo:
    def test_packages_exact_keys_and_rollup_commands(self, tmp_path: Path) -> None:
        repo = _make_polyglot_monorepo(tmp_path / "mono")
        profile = repo_profiler.profile_repo(repo, max_depth=3)

        packages = profile.get("packages")
        assert isinstance(packages, list) and len(packages) == 3

        by_path = {p["path"]: p for p in packages}
        assert set(by_path.keys()) == {"frontend", "backend", "crates/core"}

        for pkg in packages:
            assert set(pkg.keys()) == EXPECTED_PACKAGE_KEYS
            assert all(isinstance(v, str) for v in pkg.values())

        commands = profile["commands"]
        assert isinstance(commands, dict)
        for key in ("test", "lint", "typecheck", "build"):
            assert key in commands
        # All three sub-packages should contribute executable test commands.
        assert commands["test"], "Expected rolled-up test commands for polyglot monorepo"
        joined_test = " ".join(commands["test"])
        assert "frontend" in joined_test
        assert "backend" in joined_test
        assert "crates/core" in joined_test or "core" in joined_test

        assert commands["lint"]
        assert commands["typecheck"]
        assert commands["build"]

    def test_risk_globs_and_compact_summary(self, tmp_path: Path) -> None:
        repo = _make_polyglot_monorepo(tmp_path / "mono_risk")
        profile = repo_profiler.profile_repo(repo, max_depth=3)

        risk_globs = profile.get("risk_globs")
        assert isinstance(risk_globs, list)
        assert risk_globs == sorted(set(risk_globs))
        for required in ("**/migrations/**", "**/auth/**", ".github/workflows/**"):
            assert required in risk_globs
        joined = " ".join(risk_globs)
        assert "package.json" in joined
        assert "Cargo.toml" in joined
        assert "go.mod" in joined

        summary = repo_profiler.compact_profile_summary(profile)
        assert isinstance(summary, dict)
        assert "packages" in summary
        assert "risk_globs" in summary
        assert len(summary["packages"]) == 3
        assert summary["risk_globs"] == risk_globs
        # Preserve existing summary keys
        for key in ("languages", "commands"):
            if key in profile:
                assert key in summary

    def test_skip_dirs_and_max_depth_ignored(self, tmp_path: Path) -> None:
        repo = tmp_path / "skip_depth"
        repo.mkdir()
        # Fake manifests inside SKIP_DIRS
        (repo / "node_modules" / "fake").mkdir(parents=True)
        (repo / "node_modules" / "fake" / "package.json").write_text('{"name":"bad-nm"}', encoding="utf-8")
        (repo / "target" / "fake").mkdir(parents=True)
        (repo / "target" / "fake" / "Cargo.toml").write_text('[package]\nname="bad-target"\n', encoding="utf-8")
        (repo / ".venv" / "fake").mkdir(parents=True)
        (repo / ".venv" / "fake" / "pyproject.toml").write_text('[project]\nname="bad-venv"\n', encoding="utf-8")

        # Valid shallow package (depth 1) and overly deep package (depth 4 > max_depth=2)
        (repo / "app").mkdir()
        (repo / "app" / "package.json").write_text('{"name":"valid-app","scripts":{"test":"vitest"}}', encoding="utf-8")
        deep = repo / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "package.json").write_text('{"name":"too-deep"}', encoding="utf-8")

        profile = repo_profiler.profile_repo(repo, max_depth=2)
        paths = [p["path"] for p in profile["packages"]]
        assert paths == ["app"]


# === 2. Modern Stack Detectors (Root & Nested) ===


class TestModernStackDetectors:
    @pytest.mark.parametrize("wrangler_file", ["wrangler.toml", "wrangler.jsonc", "wrangler.json"])
    def test_cloudflare_workers_by_config_file(self, tmp_path: Path, wrangler_file: str) -> None:
        repo = tmp_path / f"cf_{wrangler_file.replace('.', '_')}"
        repo.mkdir()
        (repo / wrangler_file).write_text('name = "my-worker"\n', encoding="utf-8")
        profile = repo_profiler.profile_repo(repo)
        blob = json.dumps(profile).lower()
        assert "cloudflare-workers" in blob

    def test_cloudflare_workers_by_dependency_and_modern_stacks_root(self, tmp_path: Path) -> None:
        repo = tmp_path / "modern_root"
        repo.mkdir()
        (repo / "package.json").write_text(
            json.dumps({
                "name": "modern-app",
                "dependencies": {
                    "hono": "^4.0.0",
                    "astro": "^5.0.0",
                    "@sveltejs/kit": "^2.0.0",
                },
                "devDependencies": {
                    "wrangler": "^3.0.0",
                    "vitest": "^2.0.0",
                    "jest": "^29.0.0",
                    "@playwright/test": "^1.48.0",
                    "@biomejs/biome": "^1.9.0",
                    "eslint": "^9.0.0",
                },
                "scripts": {"test": "vitest run"},
            }),
            encoding="utf-8",
        )
        profile = repo_profiler.profile_repo(repo)
        blob = json.dumps(profile).lower()
        for token in (
            "cloudflare-workers",
            "hono",
            "astro",
            "sveltekit",
            "vitest",
            "jest",
            "playwright",
            "biome",
            "eslint",
        ):
            assert token in blob, f"Expected modern stack detector {token!r} in profile"

    def test_modern_stacks_nested_package(self, tmp_path: Path) -> None:
        repo = tmp_path / "modern_nested"
        web = repo / "apps" / "web"
        web.mkdir(parents=True)
        (web / "wrangler.jsonc").write_text('{"name": "edge"}\n', encoding="utf-8")
        (web / "package.json").write_text(
            json.dumps({
                "name": "edge-web",
                "dependencies": {"hono": "^4.0.0", "astro": "^5.0.0"},
                "devDependencies": {
                    "@sveltejs/kit": "^2.0.0",
                    "vitest": "^2.0.0",
                    "jest": "^29.0.0",
                    "playwright": "^1.48.0",
                    "@biomejs/biome": "^1.9.0",
                    "eslint": "^9.0.0",
                },
                "scripts": {"test": "vitest run", "lint": "biome check ."},
            }),
            encoding="utf-8",
        )
        profile = repo_profiler.profile_repo(repo, max_depth=3)
        blob = json.dumps(profile).lower()
        for token in (
            "cloudflare-workers",
            "hono",
            "astro",
            "sveltekit",
            "vitest",
            "jest",
            "playwright",
            "biome",
            "eslint",
        ):
            assert token in blob, f"Expected nested modern stack detector {token!r} in profile"


# === 3. cmd_init --auto ===


class TestCmdInitAutoPolyglot:
    def test_non_python_polyglot_sets_test_cmd_without_pytest_and_risk_globs(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _make_polyglot_monorepo(tmp_path / "init_mono")
        rc, cfg = _run_cmd_init(repo, auto=True)
        capsys.readouterr()
        assert rc == 0

        mt = cfg["merge_train"]
        assert mt["default_test_cmd"]
        assert "pytest" not in mt["default_test_cmd"].lower()
        assert isinstance(mt.get("high_risk_globs"), list) and len(mt["high_risk_globs"]) > 0
        assert "**/migrations/**" in mt["high_risk_globs"]

    def test_non_python_without_test_scripts_gets_empty_test_cmd(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "no_tests_js"
        repo.mkdir()
        (repo / "package.json").write_text(
            json.dumps({"name": "static-site", "scripts": {"build": "echo ok"}}),
            encoding="utf-8",
        )
        rc, cfg = _run_cmd_init(repo, auto=True)
        capsys.readouterr()
        assert rc == 0
        assert cfg["merge_train"]["default_test_cmd"] == ""

    def test_python_repo_with_pytest_keeps_pytest_cmd(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "py_pytest"
        (repo / "tests").mkdir(parents=True)
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "py-demo"\ndependencies = ["pytest"]\n',
            encoding="utf-8",
        )
        rc, cfg = _run_cmd_init(repo, auto=True)
        capsys.readouterr()
        assert rc == 0
        assert "pytest" in cfg["merge_train"]["default_test_cmd"].lower()

    def test_local_first_no_git_remote_disables_issue_binding(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "local_only"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "package.json").write_text('{"name":"local-app"}', encoding="utf-8")

        rc, cfg = _run_cmd_init(repo, auto=True)
        capsys.readouterr()
        assert rc == 0
        gh = cfg["github"]
        assert gh["enforce_issue_binding"] is False
        assert gh["require_sub_issues_per_wave"] is False

    def test_preset_require_sub_issues_preserved_when_repo_empty(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "preset_sub_issues"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "package.json").write_text('{"name":"preset-app"}', encoding="utf-8")

        preset_path = tmp_path / "preset.json"
        preset_path.write_text(
            json.dumps({
                "github": {
                    "repo": "",
                    "require_sub_issues_per_wave": True,
                }
            }),
            encoding="utf-8",
        )
        rc, cfg = _run_cmd_init(repo, auto=True, preset=str(preset_path))
        capsys.readouterr()
        assert rc == 0
        gh = cfg["github"]
        assert gh["enforce_issue_binding"] is False
        assert gh["require_sub_issues_per_wave"] is True


# === 4. cmd_doctor --json ===


class TestCmdDoctorPolyglotAndAccelerators:
    def _run_doctor_json(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
        rc = fractalpus_cli.cmd_doctor(_make_doctor_args(repo))
        captured = capsys.readouterr()
        raw = captured.out
        data = json.loads(raw)
        return rc, data, raw

    def test_repo_toolchains_missing_binary_warns_not_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo = _make_polyglot_monorepo(tmp_path / "doc_missing")
        _run_cmd_init(repo, auto=True)
        capsys.readouterr()

        orig_which = fractalpus_cli.shutil.which
        monkeypatch.setattr(
            fractalpus_cli.shutil,
            "which",
            lambda _name: orig_which(_name) if _name == "git" else None,
        )
        rc, data, _raw = self._run_doctor_json(repo, capsys)

        assert rc == 0
        assert "repo_toolchains" in data
        tc = data["repo_toolchains"]
        assert isinstance(tc, dict)
        assert {"detected", "found", "missing"}.issubset(tc.keys())
        assert len(tc["missing"]) > 0

        checks_by_name = {c["name"]: c for c in data["checks"]}
        assert "repo_toolchains" in checks_by_name
        assert checks_by_name["repo_toolchains"]["status"] == "WARN"

    def test_accelerators_absent_degraded_offline_safe(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo = tmp_path / "doc_accel_off"
        repo.mkdir()
        _run_cmd_init(repo, auto=True)
        capsys.readouterr()

        for env_key in ("JEV_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(env_key, raising=False)
        orig_which = fractalpus_cli.shutil.which
        monkeypatch.setattr(
            fractalpus_cli.shutil,
            "which",
            lambda _name: orig_which(_name) if _name == "git" else None,
        )
        orig_load = fractalpus_cli._load_script_module

        def _fake_load(name: str, *args: Any, **kwargs: Any) -> Any:
            if name in {"jev_adapter", "invoke_astra_portable"}:
                return None
            return orig_load(name, *args, **kwargs)

        monkeypatch.setattr(fractalpus_cli, "_load_script_module", _fake_load)

        rc, data, _raw = self._run_doctor_json(repo, capsys)
        assert rc == 0
        assert "accelerators" in data
        accel = data["accelerators"]
        assert accel["jev"]["status"] == "degraded_offline_safe"
        assert accel["astra"]["status"] == "degraded_offline_safe"

        checks_by_name = {c["name"]: c for c in data["checks"]}
        assert "accelerators" in checks_by_name
        assert checks_by_name["accelerators"]["status"] in {"PASS", "WARN"}

    def test_accelerators_present_ready_and_no_secret_leak(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo = tmp_path / "doc_accel_on"
        repo.mkdir()
        _run_cmd_init(repo, auto=True)
        capsys.readouterr()

        fake_secret = "jev-dummy-sentinel-value-987654"
        monkeypatch.setenv("JEV_API_KEY", fake_secret)
        orig_which = fractalpus_cli.shutil.which
        monkeypatch.setattr(
            fractalpus_cli.shutil,
            "which",
            lambda name: (
                orig_which(name)
                if name == "git"
                else (f"/fake/bin/{name}" if name in {"codex", "astra"} else None)
            ),
        )

        rc, data, raw = self._run_doctor_json(repo, capsys)
        assert rc == 0
        accel = data["accelerators"]
        assert accel["jev"]["status"] == "ready"
        assert accel["astra"]["status"] == "ready"
        assert fake_secret not in raw


# === 5. Polyglot merge_train.assess_risk & merge_train.validate_ast_drift ===


class TestMergeTrainPolyglot:
    def test_merge_train_assess_risk_globs(self) -> None:
        globs = [
            "**/migrations/**",
            "**/auth/**",
            "src/*.ts",
            "config?.toml",
            "Cargo.toml",
        ]
        score, matched = merge_train.assess_risk(
            ["services/api/migrations/001_init.sql"],
            high_risk_globs=globs,
        )
        assert score > 0 and matched

        score, matched = merge_train.assess_risk(
            ["packages/auth/login.ts"],
            high_risk_globs=globs,
        )
        assert score > 0 and matched

        score, matched = merge_train.assess_risk(
            ["src/index.ts"],
            high_risk_globs=globs,
        )
        assert score > 0 and matched

        score, matched = merge_train.assess_risk(
            ["config1.toml"],
            high_risk_globs=globs,
        )
        assert score > 0 and matched

        score, matched = merge_train.assess_risk(
            ["Cargo.toml"],
            high_risk_globs=globs,
        )
        assert score > 0 and matched

        score, matched = merge_train.assess_risk(
            ["docs/notes.md"],
            high_risk_globs=globs,
        )
        assert score == 0 and matched == []

    def test_merge_train_validate_ast_drift_js_ts(self, tmp_path: Path) -> None:
        repo = tmp_path / "drift_ts"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "util.ts").write_text("export function computeTax(x: number): number { return x * 0.1; }\n", encoding="utf-8")
        (repo / "consumer.ts").write_text("import { computeTax } from './util';\nconsole.log(computeTax(10));\n", encoding="utf-8")
        base_sha = _commit_all(repo, "base")

        # Remove exported symbol while consumer.ts still references it.
        (repo / "util.ts").write_text("export function other(): number { return 0; }\n", encoding="utf-8")
        _commit_all(repo, "remove export")
        issues = merge_train.validate_ast_drift(repo, base_sha)
        assert any(i["symbol"] == "computeTax" and i["kind"] == "removed_symbol" for i in issues)

    def test_merge_train_validate_ast_drift_rust(self, tmp_path: Path) -> None:
        repo = tmp_path / "drift_rs"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "lib.rs").write_text("pub fn build_widget() -> i32 { 1 }\npub struct Widget;\n", encoding="utf-8")
        (repo / "main.rs").write_text("fn main() { let _ = build_widget(); }\n", encoding="utf-8")
        base_sha = _commit_all(repo, "base")

        (repo / "lib.rs").write_text("pub struct Widget;\n", encoding="utf-8")
        _commit_all(repo, "remove export")
        issues = merge_train.validate_ast_drift(repo, base_sha)
        assert any(i["symbol"] == "build_widget" and i["kind"] == "removed_symbol" for i in issues)

    def test_merge_train_validate_ast_drift_go(self, tmp_path: Path) -> None:
        repo = tmp_path / "drift_go"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "api.go").write_text("package api\n\nfunc ServeRequest() {}\ntype Config struct{}\n", encoding="utf-8")
        (repo / "main.go").write_text("package api\n\nfunc run() { ServeRequest() }\n", encoding="utf-8")
        base_sha = _commit_all(repo, "base")

        (repo / "api.go").write_text("package api\n\ntype Config struct{}\n", encoding="utf-8")
        _commit_all(repo, "remove export")
        issues = merge_train.validate_ast_drift(repo, base_sha)
        assert any(i["symbol"] == "ServeRequest" and i["kind"] == "removed_symbol" for i in issues)

    def test_candidate_pr_cannot_disable_trusted_repo_root_risk_policy(self, tmp_path: Path) -> None:
        repo = tmp_path / "risk_policy_repo"
        wt_root = tmp_path / "wt"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".ops").mkdir()
        (repo / ".ops" / "fractalpus.json").write_text(
            json.dumps({"merge_train": {"high_risk_globs": ["**/auth/**"]}}),
            encoding="utf-8",
        )
        (repo / "src" / "auth").mkdir(parents=True)
        (repo / "src" / "auth" / "login.ts").write_text("export function login() { return true; }\n", encoding="utf-8")
        _commit_all(repo, "base")

        # Branch tries to clear its own high_risk_globs while modifying an auth file.
        subprocess.run(["git", "checkout", "-b", "feat/disable-gate"], cwd=str(repo), check=True, capture_output=True)
        (repo / ".ops" / "fractalpus.json").write_text(
            json.dumps({"merge_train": {"high_risk_globs": []}}),
            encoding="utf-8",
        )
        (repo / "src" / "auth" / "login.ts").write_text("export function login() { return false; }\n", encoding="utf-8")
        _commit_all(repo, "attempt bypass")
        subprocess.run(["git", "checkout", "main"], cwd=str(repo), check=True, capture_output=True)

        # Trusted repo_root policy must still flag src/auth/login.ts and trigger risk_gate.
        receipt = merge_train.run_merge_train(
            branches=["feat/disable-gate"],
            base="main",
            test_cmd="",
            risk_gate=True,
            astra_cmd=f'"{sys.executable}" -c "import sys; sys.exit(1)"',
            astra_policy="off",
            repo_root=repo,
            worktree_root=wt_root,
        )
        assert receipt["status"] == "fail"
        assert receipt["failure_stage"] == "risk_gate"
        assert "src/auth/login.ts" in receipt["high_risk_files"]
        assert receipt["risk_score"] >= 1

        # Trusted gitignored .ops/fractalpus.local.json override in repo_root is also respected.
        subprocess.run(["git", "checkout", "-b", "feat/touch-readme", "main"], cwd=str(repo), check=True, capture_output=True)
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        _commit_all(repo, "touch readme")
        subprocess.run(["git", "checkout", "main"], cwd=str(repo), check=True, capture_output=True)
        (repo / ".ops" / "fractalpus.local.json").write_text(
            json.dumps({"merge_train": {"high_risk_globs": ["src/auth/login.ts", "README.md"]}}),
            encoding="utf-8",
        )
        receipt_local = merge_train.run_merge_train(
            branches=["feat/touch-readme"],
            base="main",
            test_cmd="",
            dry_run=True,
            astra_policy="off",
            repo_root=repo,
            worktree_root=wt_root,
        )
        assert "README.md" in receipt_local["high_risk_files"]

    def test_omitted_test_cmd_uses_repo_default_and_explicit_empty_skips(self, tmp_path: Path) -> None:
        repo = tmp_path / "default_test_cmd_repo"
        wt_root = tmp_path / "wt"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".ops").mkdir()
        fail_cmd = subprocess.list2cmdline([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"])
        (repo / ".ops" / "fractalpus.json").write_text(
            json.dumps({"merge_train": {"default_test_cmd": fail_cmd}}),
            encoding="utf-8",
        )
        (repo / "app.txt").write_text("v1\n", encoding="utf-8")
        _commit_all(repo, "base")

        subprocess.run(["git", "checkout", "-b", "feat/change"], cwd=str(repo), check=True, capture_output=True)
        (repo / "app.txt").write_text("v2\n", encoding="utf-8")
        _commit_all(repo, "change")
        subprocess.run(["git", "checkout", "main"], cwd=str(repo), check=True, capture_output=True)

        # CLI with --test-cmd omitted executes default_test_cmd from .ops/fractalpus.json and fails.
        proc_fail = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "merge_train.py"),
                "run",
                "--branches", "feat/change",
                "--base", "main",
                "--repo-root", str(repo),
                "--worktree-root", str(wt_root),
                "--astra-policy", "off",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_fail.returncode == 1
        data_fail = json.loads(proc_fail.stdout)
        assert data_fail["failure_stage"] == "test"
        assert data_fail["test_returncode"] == 3
        assert "boom" in data_fail["test_stderr_tail"]

        # CLI with explicit --test-cmd "" skips tests.
        proc_skip = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "merge_train.py"),
                "run",
                "--branches", "feat/change",
                "--base", "main",
                "--test-cmd", "",
                "--repo-root", str(repo),
                "--worktree-root", str(wt_root),
                "--astra-policy", "off",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_skip.returncode == 0
        data_skip = json.loads(proc_skip.stdout)
        assert data_skip["status"] == "pass"
        assert data_skip["test_returncode"] is None

    def test_merge_train_validate_ast_drift_js_ts_hardening(self, tmp_path: Path) -> None:
        # 1. export default -> named export with default import in consumer
        repo_def = tmp_path / "drift_js_default"
        repo_def.mkdir()
        _init_git_repo(repo_def)
        (repo_def / "widget.ts").write_text("export default function Widget() { return 1; }\n", encoding="utf-8")
        (repo_def / "app.ts").write_text("import MyWidget from './widget';\nconsole.log(MyWidget());\n", encoding="utf-8")
        (repo_def / "other.ts").write_text("export function switchDemo(x: number) { switch (x) { default: return 0; } }\n", encoding="utf-8")
        base_sha = _commit_all(repo_def, "base")

        (repo_def / "widget.ts").write_text("export function Widget() { return 1; }\n", encoding="utf-8")
        _commit_all(repo_def, "convert default to named")
        issues = merge_train.validate_ast_drift(repo_def, base_sha)
        default_issues = [i for i in issues if i["symbol"] == "default" and i["kind"] == "removed_symbol"]
        assert len(default_issues) == 1
        assert default_issues[0]["references"] == ["app.ts"]

        # 2. string literal mentioning removed export must NOT keep it
        repo_str = tmp_path / "drift_js_string"
        repo_str.mkdir()
        _init_git_repo(repo_str)
        (repo_str / "mod.ts").write_text("export function computeFee() { return 5; }\n", encoding="utf-8")
        (repo_str / "use.ts").write_text("import { computeFee } from './mod';\ncomputeFee();\n", encoding="utf-8")
        base_sha = _commit_all(repo_str, "base")

        (repo_str / "mod.ts").write_text('const doc = "export function computeFee() { return 5; }";\n', encoding="utf-8")
        _commit_all(repo_str, "move export into string")
        issues = merge_train.validate_ast_drift(repo_str, base_sha)
        assert any(i["symbol"] == "computeFee" and i["kind"] == "removed_symbol" for i in issues)

        # 3. $ identifier support with non-\b boundaries
        repo_dollar = tmp_path / "drift_js_dollar"
        repo_dollar.mkdir()
        _init_git_repo(repo_dollar)
        (repo_dollar / "vars.ts").write_text("export const $price = 42;\nexport const $keep = 1;\n", encoding="utf-8")
        (repo_dollar / "use.ts").write_text("console.log($price);\n", encoding="utf-8")
        (repo_dollar / "noise.ts").write_text("const bar$price = 1;\nconst $price2 = 2;\nconsole.log(bar$price, $price2);\n", encoding="utf-8")
        base_sha = _commit_all(repo_dollar, "base")

        (repo_dollar / "vars.ts").write_text("export const $keep = 1;\n", encoding="utf-8")
        _commit_all(repo_dollar, "remove $price")
        issues = merge_train.validate_ast_drift(repo_dollar, base_sha)
        dollar_issues = [i for i in issues if i["symbol"] == "$price" and i["kind"] == "removed_symbol"]
        assert len(dollar_issues) == 1
        assert dollar_issues[0]["references"] == ["use.ts"]

        # 4. compact export{foo}
        repo_compact = tmp_path / "drift_js_compact"
        repo_compact.mkdir()
        _init_git_repo(repo_compact)
        (repo_compact / "exp.ts").write_text("const helper = () => 1;\nexport{helper};\n", encoding="utf-8")
        (repo_compact / "use.ts").write_text("import { helper } from './exp';\nhelper();\n", encoding="utf-8")
        base_sha = _commit_all(repo_compact, "base")

        (repo_compact / "exp.ts").write_text("const helper = () => 1;\n", encoding="utf-8")
        _commit_all(repo_compact, "remove compact export")
        issues = merge_train.validate_ast_drift(repo_compact, base_sha)
        assert any(i["symbol"] == "helper" and i["kind"] == "removed_symbol" for i in issues)

    def test_repo_profiler_preserves_legacy_fractalpus_risk_globs(self, tmp_path: Path) -> None:
        repo = tmp_path / "legacy_fp"
        (repo / "hooks").mkdir(parents=True)
        (repo / "scripts").mkdir(parents=True)
        (repo / "hooks" / "guard.py").write_text("# guard\n", encoding="utf-8")
        (repo / "scripts" / "merge_train.py").write_text("# train\n", encoding="utf-8")
        (repo / "contract.sha256").write_text("deadbeef\n", encoding="utf-8")
        profile = repo_profiler.profile_repo(repo)
        risk_globs = profile.get("risk_globs", [])
        for required in ("hooks/**", "scripts/merge_train.py", "contract.sha256"):
            assert required in risk_globs, f"Expected legacy risk glob {required!r} in {risk_globs}"
