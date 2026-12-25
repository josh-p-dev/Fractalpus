"""Regression tests for P1 Cold Polyglot Gauntlet fixes (FRIC-03 & FRIC-04)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_router  # noqa: E402
import repo_profiler  # noqa: E402


def _create_four_package_polyglot_repo(repo: Path) -> Path:
    """Create a nested TS/JS/Python/Rust repo with no root workspace manifest."""
    edge = repo / "apps" / "edge-api"
    edge.mkdir(parents=True)
    (edge / "package.json").write_text(
        json.dumps({"name": "@dogfood/edge-api", "scripts": {"test": "node --test"}}),
        encoding="utf-8",
    )
    (edge / "src").mkdir()
    (edge / "src" / "router.mjs").write_text("export function route() {}\n", encoding="utf-8")

    contracts = repo / "packages" / "shared-contracts"
    contracts.mkdir(parents=True)
    (contracts / "package.json").write_text(
        json.dumps({"name": "@dogfood/shared-contracts", "scripts": {"test": "node --test"}}),
        encoding="utf-8",
    )
    (contracts / "src").mkdir()
    (contracts / "src" / "schema.ts").write_text(
        "export function normalizeTenantId(id: string): string { return id.trim(); }\n",
        encoding="utf-8",
    )

    worker = repo / "services" / "metrics-worker"
    worker.mkdir(parents=True)
    (worker / "pyproject.toml").write_text(
        '[project]\nname = "metrics-worker"\ndependencies = ["pytest"]\n',
        encoding="utf-8",
    )
    (worker / "tests").mkdir()
    (worker / "tests" / "test_worker.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    core = repo / "crates" / "telemetry-core"
    core.mkdir(parents=True)
    (core / "Cargo.toml").write_text(
        '[package]\nname = "telemetry-core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (core / "src").mkdir()
    (core / "src" / "lib.rs").write_text("pub fn fnv1a_span_hash(s: &str) -> u64 { s.len() as u64 }\n", encoding="utf-8")
    return repo


def _write_ops_config(repo: Path, profile: dict, high_risk_globs: list[str], filename: str = "fractalpus.json") -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "merge_train": {
            "enabled": True,
            "high_risk_globs": high_risk_globs,
        },
        "repo_profile": repo_profiler.compact_profile_summary(profile),
    }
    (ops_dir / filename).write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# === FRIC-03: Nested polyglot monorepo discovery ===


def test_fric03_nested_polyglot_monorepo_without_root_workspace(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "poly_mono")
    profile = repo_profiler.profile_repo(repo)

    expected_ws = [
        "apps/edge-api",
        "crates/telemetry-core",
        "packages/shared-contracts",
        "services/metrics-worker",
    ]
    assert profile["monorepo"] == {
        "is_monorepo": True,
        "tool": "polyglot-nested",
        "workspaces": expected_ws,
    }
    summary = repo_profiler.compact_profile_summary(profile)
    assert summary["monorepo"] == profile["monorepo"]
    pcp_md = repo_profiler.render_project_pcp_md(profile)
    assert "polyglot-nested" in pcp_md


def test_fric03_nested_single_language_multiple_packages(tmp_path: Path) -> None:
    repo = tmp_path / "js_nested"
    for rel in ("apps/web", "packages/ui"):
        pkg = repo / rel
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"name": rel.replace("/", "-")}), encoding="utf-8")

    profile = repo_profiler.profile_repo(repo)
    assert profile["monorepo"] == {
        "is_monorepo": True,
        "tool": "nested",
        "workspaces": ["apps/web", "packages/ui"],
    }


def test_fric03_declared_root_workspace_preserved(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "declared_mono")
    (repo / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n", encoding="utf-8")

    profile = repo_profiler.profile_repo(repo)
    assert profile["monorepo"] == {
        "is_monorepo": True,
        "tool": "pnpm",
        "workspaces": ["apps/*", "packages/*"],
    }


def test_fric03_single_nested_package_and_root_package_not_monorepo(tmp_path: Path) -> None:
    # Single nested dir containing both package.json and Cargo.toml is still 1 package dir.
    single_nested = tmp_path / "single_nested"
    pkg_dir = single_nested / "app"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(json.dumps({"name": "solo-app"}), encoding="utf-8")
    (pkg_dir / "Cargo.toml").write_text('[package]\nname = "solo-native"\nversion = "0.1.0"\n', encoding="utf-8")

    p_single_nested = repo_profiler.profile_repo(single_nested)
    assert p_single_nested["monorepo"] == {"is_monorepo": False, "tool": "", "workspaces": []}

    # Single root package repo.
    single_root = tmp_path / "single_root"
    single_root.mkdir()
    (single_root / "pyproject.toml").write_text('[project]\nname = "solo-py"\n', encoding="utf-8")
    (single_root / "main.py").write_text("print('ok')\n", encoding="utf-8")

    p_single_root = repo_profiler.profile_repo(single_root)
    assert p_single_root["monorepo"] == {"is_monorepo": False, "tool": "", "workspaces": []}


# === FRIC-04: ci_router high_risk_globs & polyglot routing ===


def test_fric04_ci_router_loads_high_risk_globs_from_repo_config(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "hr_poly")
    profile = repo_profiler.profile_repo(repo)
    _write_ops_config(
        repo,
        profile,
        high_risk_globs=[
            "**/Cargo.toml",
            "**/package.json",
            "Cargo.toml",
            "package.json",
            "**/auth/**",
            ".github/workflows/**",
        ],
    )

    result = ci_router.select_impacted_tests(
        repo,
        ["crates/telemetry-core/Cargo.toml", "packages/shared-contracts/package.json"],
    )
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["high_risk_matches"] == [
        "crates/telemetry-core/Cargo.toml",
        "packages/shared-contracts/package.json",
    ]
    assert result["impacted_packages"] == ["crates/telemetry-core", "packages/shared-contracts"]
    assert "cargo test --manifest-path crates/telemetry-core/Cargo.toml" in result["polyglot_commands"]
    assert "npm --prefix packages/shared-contracts test" in result["polyglot_commands"]
    assert result["ecosystem_checks"] == {
        "rust": ["cargo test --manifest-path crates/telemetry-core/Cargo.toml"],
        "typescript": ["npm --prefix packages/shared-contracts test"],
    }
    assert result["pytest_targets"] == []


def test_fric04_ci_router_matches_bare_basename_and_preserves_legacy_high_risk(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "bare_hr")
    profile = repo_profiler.profile_repo(repo)
    _write_ops_config(repo, profile, high_risk_globs=["Cargo.toml", "package.json"])

    # Bare basename globs match nested manifests.
    r_nested = ci_router.select_impacted_tests(repo, ["crates/telemetry-core/Cargo.toml"])
    assert r_nested["full_matrix_required"] is False
    assert r_nested["shard_count"] == 1
    assert r_nested["high_risk_matches"] == ["crates/telemetry-core/Cargo.toml"]

    # Legacy Fractalpus high-risk paths stay protected even when repo config defines custom globs.
    r_legacy = ci_router.select_impacted_tests(repo, ["scripts/org_bus.py"])
    assert r_legacy["full_matrix_required"] is False
    assert r_legacy["shard_count"] == 1
    assert r_legacy["high_risk_matches"] == ["scripts/org_bus.py"]

    # Local config override replaces merge_train.high_risk_globs cleanly.
    _write_ops_config(repo, profile, high_risk_globs=["**/*.proto"], filename="fractalpus.local.json")
    r_override = ci_router.select_impacted_tests(repo, ["api/v1/events.proto"])
    assert r_override["full_matrix_required"] is False
    assert r_override["shard_count"] == 1
    assert r_override["high_risk_matches"] == ["api/v1/events.proto"]


def test_fric04_ci_router_routes_ts_and_rust_source_diffs(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "src_poly")
    profile = repo_profiler.profile_repo(repo)
    _write_ops_config(repo, profile, high_risk_globs=["**/Cargo.toml", "**/package.json"])

    result = ci_router.select_impacted_tests(
        repo,
        ["packages/shared-contracts/src/schema.ts", "crates/telemetry-core/src/lib.rs"],
    )
    assert result["full_matrix_required"] is True
    assert result["high_risk_matches"] == []
    assert result["pytest_targets"] == []
    assert result["impacted_packages"] == ["crates/telemetry-core", "packages/shared-contracts"]
    assert result["polyglot_commands"] == [
        "cargo test --manifest-path crates/telemetry-core/Cargo.toml",
        "npm --prefix packages/shared-contracts test",
    ]
    assert result["ecosystem_checks"] == {
        "rust": ["cargo test --manifest-path crates/telemetry-core/Cargo.toml"],
        "typescript": ["npm --prefix packages/shared-contracts test"],
    }


def test_fric04_ci_router_polyglot_without_ops_config_uses_defaults(tmp_path: Path) -> None:
    repo = tmp_path / "no_ops_poly"
    repo.mkdir()
    result = ci_router.select_impacted_tests(repo, ["web/app.tsx", "svc/handler.go"])
    assert result["full_matrix_required"] is True
    assert result["pytest_targets"] == []
    assert result["polyglot_commands"] == ["go test ./...", "npm test"]
    assert result["ecosystem_checks"] == {
        "go": ["go test ./..."],
        "typescript": ["npm test"],
    }


def test_fric04_ci_router_mixed_python_and_rust_diff(tmp_path: Path) -> None:
    repo = _create_four_package_polyglot_repo(tmp_path / "mixed_poly")
    profile = repo_profiler.profile_repo(repo)
    _write_ops_config(repo, profile, high_risk_globs=["**/Cargo.toml", "**/package.json"])

    result = ci_router.select_impacted_tests(
        repo,
        ["services/metrics-worker/worker.py", "crates/telemetry-core/src/lib.rs"],
    )
    assert result["full_matrix_required"] is True
    assert result["pytest_targets"] == ["tests"]
    assert result["impacted_packages"] == ["crates/telemetry-core", "services/metrics-worker"]
    assert result["polyglot_commands"] == [
        "cargo test --manifest-path crates/telemetry-core/Cargo.toml",
        "pytest services/metrics-worker",
    ]
    assert result["ecosystem_checks"] == {
        "python": ["pytest services/metrics-worker"],
        "rust": ["cargo test --manifest-path crates/telemetry-core/Cargo.toml"],
    }


def test_fric04_python_only_and_unmatched_non_code_unchanged() -> None:
    py_res = ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    assert py_res["full_matrix_required"] is False
    assert py_res["high_risk_matches"] == []
    assert py_res["impacted_packages"] == []
    assert py_res["polyglot_commands"] == []
    assert py_res["ecosystem_checks"] == {}
    assert "tests/test_ci_router.py" in py_res["pytest_targets"]

    notes_res = ci_router.select_impacted_tests(ROOT, ["some_unmatched_dir/notes.txt"])
    # Unmapped non-Python assets stay 1-shard ast_scoped with Core Safety Pack.
    assert notes_res["ci_path"] == "ast_scoped"
    assert notes_res["full_matrix_required"] is False
    assert notes_res["shard_count"] == 1
    assert "tests/test_no_sys_path_mutations.py" in notes_res["pytest_targets"]
    assert notes_res["polyglot_commands"] == []
