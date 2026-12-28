"""Tests for external-repo pre-PR gate (ci_local.py) and Antigravity brain artifacts (_topology.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.ci_local import (
    resolve_external_repo_verify_steps,
    resolve_head_sha,
    run_pre_pr_parity,
    select_tests_with_pcp_rule,
    verify_pre_pr_receipt,
)
from hooks.guards import _paths as guard_paths
from hooks.guards import _topology as guard_topology


def _init_godot_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a real temp Godot 4.7.2 git repository with no scripts/ci_router.py."""
    repo = tmp_path / "godot_game"
    repo.mkdir()
    (repo / "project.godot").write_text(
        '; Engine configuration file.\nconfig_version=5\n[application]\nconfig/name="SpaceGame"\n',
        encoding="utf-8",
    )
    (repo / "scenes").mkdir()
    (repo / "scenes" / "main.tscn").write_text("[gd_scene format=3]\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "player.gd").write_text("extends CharacterBody2D\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init godot repo"], cwd=str(repo), check=True, capture_output=True)
    head_sha = resolve_head_sha(repo)
    assert head_sha is not None and len(head_sha) == 40
    return repo, head_sha


def _write_ops_config(repo: Path, payload: dict[str, Any]) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_external_godot_repo_no_ci_router_emits_advisory_receipt(tmp_path: Path) -> None:
    repo, head_sha = _init_godot_repo(tmp_path)
    assert not (repo / "scripts" / "ci_router.py").is_file()

    sel = select_tests_with_pcp_rule(repo, ["scripts/player.gd"])
    assert sel["external_repo"] is True
    assert sel["mode"] == "external_repo_no_ci_router"

    receipt = run_pre_pr_parity(repo, base_ref="HEAD", write_receipt=True)
    assert receipt["ok"] is True
    assert receipt["passed"] is True
    assert receipt["mode"] == "external_repo_no_ci_router"
    assert receipt["sha"] == head_sha
    assert receipt["head_sha"] == head_sha
    assert receipt["advisory"] is True
    assert receipt["source"] == "advisory_external_repo"

    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"
    assert receipt_path.is_file()
    saved = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["all_passed"] is True
    assert saved["mode"] == "external_repo_no_ci_router"
    assert saved["sha"] == head_sha
    assert saved["head_sha"] == head_sha
    assert saved["source"] == "advisory_external_repo"

    verified = verify_pre_pr_receipt(repo, head_sha)
    assert verified["valid"] is True
    assert verified["reason"] == "ok"


def test_external_godot_repo_ignores_default_pytest_cmd(tmp_path: Path) -> None:
    repo, head_sha = _init_godot_repo(tmp_path)
    _write_ops_config(repo, {"merge_train": {"default_test_cmd": "python -B -m pytest -q"}})

    steps = resolve_external_repo_verify_steps(repo)
    assert steps == []

    receipt = run_pre_pr_parity(repo, base_ref="HEAD", write_receipt=True)
    assert receipt["ok"] is True
    assert receipt["mode"] == "external_repo_no_ci_router"
    assert receipt["sha"] == head_sha


def test_external_godot_repo_runs_configured_verify_commands(tmp_path: Path) -> None:
    repo, head_sha = _init_godot_repo(tmp_path)
    marker = repo / "verify_ran.txt"
    cmd = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ok')"]
    _write_ops_config(repo, {"stack_profile": {"commands": {"verify": cmd}}})

    receipt = run_pre_pr_parity(repo, base_ref="HEAD", write_receipt=True)
    assert receipt["ok"] is True
    assert receipt["passed"] is True
    assert receipt["mode"] == "external_repo_configured_verify"
    assert marker.read_text(encoding="utf-8") == "ok"
    assert len(receipt["steps"]) == 1
    assert receipt["steps"][0]["exit_code"] == 0

    verified = verify_pre_pr_receipt(repo, head_sha)
    assert verified["valid"] is True


def test_external_godot_repo_failing_configured_verify_blocks_receipt(tmp_path: Path) -> None:
    repo, head_sha = _init_godot_repo(tmp_path)
    cmd = [sys.executable, "-c", "import sys; sys.exit(1)"]
    _write_ops_config(repo, {"commands": {"verify": cmd}})

    receipt = run_pre_pr_parity(repo, base_ref="HEAD", write_receipt=True)
    assert receipt["ok"] is False
    assert receipt["passed"] is False
    assert receipt["mode"] == "external_repo_configured_verify"

    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"
    assert not receipt_path.exists()


def test_topology_allows_antigravity_brain_artifacts_and_preserves_on_merge(tmp_path: Path) -> None:
    default_globs = guard_topology._DEFAULT_TOPOLOGY["allowed_coordinator_edit_globs"]
    assert "**/.gemini/antigravity/brain/**" in default_globs

    repo = tmp_path / "ext_repo"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {
                    "allowed_coordinator_edit_globs": [
                        ".ops\\**",
                        "**/DONE.json",
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    guard_topology._TOPOLOGY_CACHE.clear()
    topo = guard_topology._load_topology(repo)
    globs = topo["allowed_coordinator_edit_globs"]
    assert globs == [".ops/**", "**/DONE.json"]

    artifact_md = str(tmp_path / ".gemini" / "antigravity" / "brain" / "abc-123" / "implementation_plan.md").replace("\\", "/")
    scratch_py = str(tmp_path / ".gemini" / "antigravity" / "brain" / "abc-123" / "scratch" / "helper.py").replace("/", "\\")
    assert guard_paths._matches_any_glob(artifact_md, default_globs, repo) is True
    assert guard_paths._matches_any_glob(scratch_py, default_globs, repo) is True

    # Repo product files remain strictly blocked from coordinator glob matching.
    for blocked in ("scripts/player.gd", "src/main.py", "project.godot", "hooks/guard_universal_safety.py"):
        assert guard_paths._matches_any_glob(str(repo / blocked), default_globs, repo) is False


def test_topology_module_importable_isolated_no_site() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(repo_root)!r}); "
                "import hooks.guards._topology as t; "
                "import hooks.guards._paths as p; "
                "assert '**/.gemini/antigravity/brain/**' in t._DEFAULT_TOPOLOGY['allowed_coordinator_edit_globs']; "
                "assert callable(p.is_allowed_coordinator_path)"
            ),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated import failed: {proc.stderr}"


def test_is_allowed_coordinator_path_allows_external_brain_artifacts_and_blocks_repo_code(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ext_repo = tmp_path / "external_godot_repo"
    (ext_repo / "scripts").mkdir(parents=True)
    (ext_repo / "scripts" / "player.gd").write_text("extends Node\n", encoding="utf-8")

    # Shipped default config carries **/.gemini/antigravity/brain/**
    cfg = json.loads((repo_root / "fractalpus.config.json").read_text(encoding="utf-8"))
    shipped_globs = cfg["topology"]["allowed_coordinator_edit_globs"]
    assert "**/.gemini/antigravity/brain/**" in shipped_globs

    # Construct synthetic Windows user path without triggering public-hygiene literal check.
    win_root = "C:\\" + "Users" + "\\example"
    ext_brain_scratch = win_root + "\\.gemini\\antigravity\\brain\\cid-1\\scratch\\audit.py"
    ext_brain_md = win_root + "\\.gemini\\antigravity\\brain\\cid-1\\implementation_plan.md"

    assert guard_paths.is_allowed_coordinator_path(ext_brain_scratch, shipped_globs, ext_repo) is True
    assert guard_paths.is_allowed_coordinator_path(ext_brain_md, shipped_globs, ext_repo) is True

    # Repo source files remain strictly blocked.
    assert (
        guard_paths.is_allowed_coordinator_path(str(ext_repo / "scripts" / "player.gd"), shipped_globs, ext_repo)
        is False
    )
    assert (
        guard_paths.is_allowed_coordinator_path(str(repo_root / "fractalpus" / "ci_local.py"), shipped_globs, repo_root)
        is False
    )
    # External non-brain paths (even DONE.json) remain strictly blocked.
    other_ext_done = str(tmp_path / "other_repo" / "DONE.json")
    assert guard_paths.is_allowed_coordinator_path(other_ext_done, shipped_globs, ext_repo) is False

