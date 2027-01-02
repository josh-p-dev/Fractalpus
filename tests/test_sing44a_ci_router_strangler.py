"""Behavioral tests for SING-44A (#10055) ci_router Strangler-Fig decomposition."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router
from ci_router_cells import polyglot, rules_and_discovery, selector


def test_docs_and_security_and_kill_switch_routing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("PR_TITLE", raising=False)
    monkeypatch.delenv("PR_BODY", raising=False)
    monkeypatch.delenv("PR_LABELS", raising=False)

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "intro.md").write_text("# Intro\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_oss_shield.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    docs_res = ci_router.select_impacted_tests(tmp_path, ["docs/intro.md"])
    assert docs_res["ci_path"] == "docs_only"
    assert docs_res["full_matrix_required"] is False
    assert docs_res["pytest_targets"] == []
    assert docs_res["shard_count"] == 1

    sec_res = ci_router.select_impacted_tests(tmp_path, ["fractalpus/eval_firewall.py"])
    assert sec_res["ci_path"] == "security_rails_fast"
    assert sec_res["full_matrix_required"] is False
    assert "tests/test_oss_shield.py" in sec_res["pytest_targets"]

    monkeypatch.setenv("FRACTALPUS_CI_FULL", "1")
    full_res = ci_router.select_impacted_tests(tmp_path, ["docs/intro.md"])
    assert full_res["ci_path"] == "full_matrix"
    assert full_res["full_matrix_required"] is True
    assert full_res["pytest_targets"] == ["tests"]
    assert full_res["shard_count"] == 4


def test_direct_pr_routing_and_smoke_imports(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "mod_a.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "mod_b.py").write_text("Y = 2\n", encoding="utf-8")
    (tmp_path / "tests" / "test_mod_a.py").write_text("def test_a(): assert True\n", encoding="utf-8")

    matched = ci_router.select_direct_pr_targets(tmp_path, ["pkg/mod_a.py"])
    assert matched["ci_path"] == "direct_pr"
    assert matched["pytest_targets"] == ["tests/test_mod_a.py"]
    assert matched["smoke_imports"] == []
    assert matched["shard_count"] == 1

    orphan = selector.select_direct_pr_targets(tmp_path, ["pkg/mod_b.py"])
    assert orphan["ci_path"] == "direct_pr"
    assert orphan["pytest_targets"] == []
    assert orphan["smoke_imports"] == ["pkg/mod_b.py"]


def test_polyglot_ecosystem_detection_and_package_commands() -> None:
    repo_cfg = {
        "repo_profile": {
            "packages": [
                {"path": "web", "language": "typescript", "test_cmd": "pnpm --dir web test"},
                {"path": "crates/core", "language": "rust", "test_cmd": "cargo test -p core"},
            ],
            "commands": {"test": ["go test ./..."]},
        }
    }
    ecosystems, impacted, cmds, checks, has_py = polyglot._route_polyglot_changes(
        ["web/package.json", "crates/core/src/lib.rs", "svc/main.go"],
        repo_cfg,
    )
    assert ecosystems == ["go", "rust", "typescript"]
    assert impacted == ["crates/core", "web"]
    assert "pnpm --dir web test" in cmds
    assert "cargo test -p core" in cmds
    assert "go test ./..." in cmds
    assert checks["typescript"] == ["pnpm --dir web test"]
    assert has_py is False


def test_shard_policy_scales_across_fast_and_full_lanes() -> None:
    assert rules_and_discovery._shard_policy("ast_scoped", 1) == (1, "[1]")
    assert rules_and_discovery._shard_policy("ast_scoped", 8) == (1, "[1]")
    assert rules_and_discovery._shard_policy("ast_scoped", 9) == (2, "[1,2]")
    assert rules_and_discovery._shard_policy("ast_scoped", 20) == (3, "[1,2,3]")
    assert rules_and_discovery._shard_policy("ast_scoped", 40) == (4, "[1,2,3,4]")
    assert rules_and_discovery._shard_policy("full_matrix", 1) == (4, "[1,2,3,4]")


def test_facade_worktree_repo_graph_error_fails_closed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg" / "leaf.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "scripts" / "repo_graph.py").write_text(
        "raise RuntimeError('simulated worktree graph failure')\n",
        encoding="utf-8",
    )

    res = ci_router.select_impacted_tests(tmp_path, ["pkg/leaf.py"])
    assert res["ci_path"] == "full_matrix"
    assert res["full_matrix_required"] is True
    assert res["fail_closed_reason"] == "repo_graph_error:RuntimeError"


def test_facade_main_respects_monkeypatched_wave_router(monkeypatch, capsys) -> None:
    payload = {
        "wave": "sing44a",
        "all_merged": True,
        "pr_results": [{"pr": 10055, "branch": "feat/sing44a", "owner_l1": "l1", "status": "merged"}],
        "l1_routes": [],
        "l0_wakes": [],
    }
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda *a, **kw: payload)
    rc = ci_router.main(["--wave", "sing44a", "--pr", "10055:l1"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == payload


def test_cells_import_cleanly_without_cycles_in_fresh_process() -> None:
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "import ci_router_cells.wave_state, "
        "ci_router_cells.rules_and_discovery, "
        "ci_router_cells.polyglot, "
        "ci_router_cells.graph_loader, "
        "ci_router_cells.selector, "
        "ci_router_cells.cli, "
        "ci_router"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
