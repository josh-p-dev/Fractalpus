"""Behavioral, parity, LOC, and circular-import tests for SING-11B (#9771)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import fleet_cells, fleet_ops
from fractalpus.smartscripts.fleet_cells import execution_ops, manifest_ops

REPO_ROOT = Path(__file__).resolve().parents[1]
FLEET_OPS_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "fleet_ops.py"
BASELINE_FACADE_LOC = 2659
MAX_FACADE_LOC = 1550


def test_facade_loc_reduction() -> None:
    """fleet_ops.py facade must be <= 1,550 lines (>= 40% reduction from 2,659)."""
    loc = len(FLEET_OPS_PATH.read_text(encoding="utf-8").splitlines())
    assert loc <= MAX_FACADE_LOC, f"fleet_ops.py has {loc} lines (target <= {MAX_FACADE_LOC})"
    reduction = (BASELINE_FACADE_LOC - loc) / BASELINE_FACADE_LOC
    assert reduction >= 0.40, f"expected >= 40% reduction, got {reduction:.1%}"


def test_public_api_and_registry_parity() -> None:
    """All public symbols and fleet.* callables remain exposed on fleet_ops."""
    expected_public = {
        "FLEET_OPS_SCHEMA_VERSION",
        "FLEET_SKILL_IDS",
        "FleetScriptSpec",
        "UnifiedDispatchReceipt",
        "UnifiedSmartScriptDispatcher",
        "audit_fleet_pack_reachability",
        "build_fleet_manifest",
        "build_fleet_repair_callback",
        "dispatch_smartscript",
        "get_fleet_callable_registry",
        "get_fleet_catalog",
        "get_fleet_spec",
        "heal_fleet_scripts",
        "materialize_fleet_scripts",
        "materialize_fleet_skill",
        "run_fleet_script",
    }
    assert expected_public <= set(fleet_ops.__all__)
    for sym in expected_public:
        assert hasattr(fleet_ops, sym), f"missing {sym} on fleet_ops"

    registry = fleet_ops.get_fleet_callable_registry()
    assert registry
    for key in (
        "fleet.merge.validate_ci",
        "fleet.merge.squash_and_pull",
        "fleet.ci.inspect_and_classify",
        "fleet.pre_pr.run_checks",
        "fleet.roadmap_replenish",
        "fleet.live_dogfood_crucible",
    ):
        assert key in registry, f"missing {key} in callable registry"
    for key, fn in registry.items():
        assert key.startswith("fleet."), f"unexpected key {key}"
        assert callable(fn), f"{key} is not callable"

    for sym in ("_run_cmd", "_ALLOWED_CI_CONCLUSIONS", "_ALREADY_MERGED_OR_WORKTREE_MARKERS"):
        assert getattr(fleet_ops, sym) is getattr(execution_ops, sym)
        assert getattr(fleet_cells, sym) is getattr(execution_ops, sym)

    for sym in (
        "_SYS_PATH_MUTATION_TEST",
        "_BARE_SCRIPTS_IMPORT_TEST",
        "_PACKAGING_HYGIENE_TEST",
        "_PRE_PR_INVARIANT_TESTS",
        "_build_blood_checks",
        "_build_pytest_command",
        "_detect_consumer_test_checks",
        "_has_active_shift_card",
        "_resolve_blood_bin",
        "_resolve_pre_pr_pytest_targets",
    ):
        assert getattr(fleet_ops, sym) is getattr(manifest_ops, sym)
        assert getattr(fleet_cells, sym) is getattr(manifest_ops, sym)


def test_zero_circular_imports_in_fresh_subprocesses() -> None:
    """Importing fleet_cells modules standalone must never import fleet_ops."""
    for module_name in (
        "fractalpus.smartscripts.fleet_cells",
        "fractalpus.smartscripts.fleet_cells.execution_ops",
        "fractalpus.smartscripts.fleet_cells.manifest_ops",
    ):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    f"import sys, {module_name}; "
                    "assert 'fractalpus.smartscripts.fleet_ops' not in sys.modules, "
                    f"'{module_name} imported fleet_ops!'"
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    proc_facade = subprocess.run(
        [sys.executable, "-c", "import fractalpus.smartscripts.fleet_ops"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc_facade.returncode == 0, proc_facade.stderr or proc_facade.stdout


def test_behavioral_manifest_and_execution_cells(tmp_path: Path) -> None:
    """Direct cell calls and facade calls agree on real validation and dry-run behavior."""
    repo = tmp_path / "repo"
    repo.mkdir()

    done_path = repo / "DONE.json"
    done_path.write_text(
        json.dumps({"status": "done", "slot": "sing11b", "conversation_id": "cid-1"}),
        encoding="utf-8",
    )
    res_ops = fleet_ops._fleet_retire_verify_done(
        repo_root=str(repo),
        done_json_path=str(done_path),
        slot="sing11b",
        conversation_id="cid-1",
    )
    res_cell = manifest_ops._fleet_retire_verify_done(
        repo_root=str(repo),
        done_json_path=str(done_path),
        slot="sing11b",
        conversation_id="cid-1",
    )
    assert res_ops == res_cell
    assert res_ops["exit_code"] == 0
    assert res_ops["done_valid"] is True

    log_path = repo / "ci.log"
    log_path.write_text("ERROR: connection reset by peer (ECONNRESET)\n", encoding="utf-8")
    ci_ops = fleet_ops._fleet_ci_inspect_and_classify(
        repo_root=str(repo),
        run_id="99",
        log_path=str(log_path),
    )
    ci_cell = execution_ops._fleet_ci_inspect_and_classify(
        repo_root=str(repo),
        run_id="99",
        log_path=str(log_path),
    )
    assert ci_ops == ci_cell
    assert ci_ops["classification"] == "flaky"


def test_subprocess_boundary_forwarding_through_facade(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Patching stdlib subprocess.run via fleet_ops intercepts extracted cell calls."""
    repo = tmp_path / "repo"
    repo.mkdir()
    seen_cmds: list[list[str]] = []

    def fake_subprocess_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(argv))
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(fleet_ops.subprocess, "run", fake_subprocess_run)

    res = fleet_ops._fleet_roadmap_replenish(
        repo_root=str(repo),
        include_reopen_radar=False,
        dry_run=False,
    )
    assert res["exit_code"] == 0
    assert len(seen_cmds) == 1
    assert "board" in seen_cmds[0]

    seen_cmds.clear()
    err_res, oid = fleet_ops._check_pr_ci_and_head(repo, 42)
    assert oid == ""
    assert err_res is not None
    assert len(seen_cmds) == 1
    assert seen_cmds[0][:4] == ["gh", "pr", "view", "42"]
