"""BO-4 (#8207): Linked-worktree resolution tests for hooks/guards/plan_contract_gate.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.planner_council.contract import seal_plan_contract
from hooks.guards import plan_contract_gate

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout.strip()


def _init_repo_with_linked_worktree(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create a real temp git repo + linked worktree and return (main_repo, wt_dir, main_sha, wt_base_sha)."""
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    _git(main_repo, "init", "-b", "main")
    _git(main_repo, "config", "user.email", "ci-test@example.invalid")
    _git(main_repo, "config", "user.name", "CI Test")

    (main_repo / "README.md").write_text("init\n", encoding="utf-8")
    (main_repo / ".ops").mkdir(parents=True, exist_ok=True)
    (main_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "planning": {"enforce_plan_contract_gate": True},
                "github": {"repo": "example/demo"},
            }
        ),
        encoding="utf-8",
    )
    _git(main_repo, "add", "README.md")
    _git(main_repo, "commit", "-m", "initial commit")
    base_sha = _git(main_repo, "rev-parse", "HEAD")

    wt_dir = tmp_path / "linked-wt"
    _git(main_repo, "worktree", "add", "-b", "feat/linked-wt", str(wt_dir), base_sha)

    # Advance main repo so merge-base differs if resolved against the wrong tree.
    (main_repo / "main_only.txt").write_text("main\n", encoding="utf-8")
    _git(main_repo, "add", "main_only.txt")
    _git(main_repo, "commit", "-m", "advance main")
    main_sha = _git(main_repo, "rev-parse", "HEAD")

    # Sanity check: linked worktree still sees base_sha as merge-base with main.
    assert _git(wt_dir, "merge-base", "main", "HEAD") == base_sha
    assert _git(main_repo, "merge-base", "main", "HEAD") == main_sha
    return main_repo, wt_dir, main_sha, base_sha


def _write_contract(root: Path, *, work_id: str, base_sha: str, owned_globs: list[str]) -> Path:
    contract = seal_plan_contract(
        work_id=work_id,
        repo="example/demo",
        base_sha=base_sha,
        owned_globs=owned_globs,
        intent="BO-4 linked-worktree resolution test",
        alternatives_rejected=["No gate"],
        invariants=["Resolve contracts, merge-base, and target_paths against linked worktree"],
        verification=["pytest -q tests/test_bo4_plan_contract_gate_worktree_resolution.py"],
        consumer_wiring_proof={
            "producer_paths": ["fractalpus/planner_council/contract.py"],
            "runtime_callers": ["hooks/pre_tool_use_dispatcher.py"],
            "autonomic_trigger": "PreToolUse",
        },
        council_seats=["architect", "skeptic"],
        independent_verifier="astra",
        a2_skeptic_verdict="SEALED",
        expiry="2099-01-01T00:00:00Z",
        cross_family_sha256="c" * 64,
    )
    contracts_dir = root / plan_contract_gate.DEFAULT_CONTRACTS_REL_DIR
    contracts_dir.mkdir(parents=True, exist_ok=True)
    path = contracts_dir / f"{work_id}.json"
    path.write_text(json.dumps(contract.to_dict(), indent=2), encoding="utf-8")
    return path


def test_python_isolated_stdlib_safety() -> None:
    gate_path = REPO_ROOT / "hooks" / "guards" / "plan_contract_gate.py"
    probe = (
        "import importlib.util, sys; "
        f"p={str(gate_path)!r}; "
        "spec=importlib.util.spec_from_file_location('plan_contract_gate', p); "
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
        "bad=[k for k in sys.modules if k=='fractalpus' or k.startswith('fractalpus.')]; "
        "assert not bad, f'forbidden imports: {bad}'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", probe],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_linked_worktree_target_uses_wt_contracts_merge_base_and_normalization(tmp_path: Path) -> None:
    main_repo, wt_dir, _main_sha, wt_base_sha = _init_repo_with_linked_worktree(tmp_path)

    # Contract sealed inside the LINKED worktree against the linked worktree's merge-base.
    _write_contract(
        wt_dir,
        work_id="bo4-wt-local",
        base_sha=wt_base_sha,
        owned_globs=["hooks/guards/plan_contract_gate.py"],
    )

    target_in_wt = wt_dir / "hooks" / "guards" / "plan_contract_gate.py"
    # Invoked with cwd=main_repo while targeting a file inside wt_dir.
    res = plan_contract_gate.evaluate_pre_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {"Path": str(target_in_wt)},
            "cwd": str(main_repo),
            "wave_key": "bo4-wt-wave",
            "wave_kind": "multi_lane",
            "work_id": "bo4-wt-local",
            "repo": "example/demo",
            "enforce_plan_contract_gate": True,
        },
        now_utc="2027-01-01T00:00:00Z",
    )
    assert res is None, f"expected allow for linked worktree contract, got: {res}"


def test_linked_worktree_cwd_falls_back_to_main_contracts_when_wt_has_none(tmp_path: Path) -> None:
    main_repo, wt_dir, _main_sha, wt_base_sha = _init_repo_with_linked_worktree(tmp_path)

    # Contract lives only in main repo, sealed for the linked worktree's merge-base.
    _write_contract(
        main_repo,
        work_id="bo4-main-fallback",
        base_sha=wt_base_sha,
        owned_globs=["hooks/guards/sample.py"],
    )

    target_in_wt = wt_dir / "hooks" / "guards" / "sample.py"
    res = plan_contract_gate.evaluate_pre_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {"Path": str(target_in_wt)},
            "cwd": str(wt_dir),
            "wave_key": "bo4-fallback-wave",
            "wave_kind": "multi_lane",
            "work_id": "bo4-main-fallback",
            "repo": "example/demo",
            "enforce_plan_contract_gate": True,
        },
        now_utc="2027-01-01T00:00:00Z",
    )
    assert res is None, f"expected fallback allow using main repo contracts, got: {res}"


def test_linked_worktree_detects_out_of_scope_target_after_normalization(tmp_path: Path) -> None:
    main_repo, wt_dir, _main_sha, wt_base_sha = _init_repo_with_linked_worktree(tmp_path)

    _write_contract(
        wt_dir,
        work_id="bo4-scope-check",
        base_sha=wt_base_sha,
        owned_globs=["hooks/guards/allowed.py"],
    )

    forbidden_in_wt = wt_dir / "hooks" / "guards" / "forbidden.py"
    res = plan_contract_gate.evaluate_pre_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {"Path": str(forbidden_in_wt)},
            "cwd": str(main_repo),
            "wave_key": "bo4-scope-wave",
            "wave_kind": "multi_lane",
            "work_id": "bo4-scope-check",
            "repo": "example/demo",
            "enforce_plan_contract_gate": True,
        },
        now_utc="2027-01-01T00:00:00Z",
    )
    assert res is not None
    assert plan_contract_gate.REASON_CONTRACT_SCOPE_VIOLATION in json.dumps(res)
