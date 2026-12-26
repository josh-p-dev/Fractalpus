"""Behavioral regression tests for Shift-32 RSI Velocity Gates (#2559).

Covers:
1. Native Blood & C-FFI asset classification in ``fractalpus/incremental_ci.py``.
2. Fail-fast static/hygiene/slop ordering before pytest in ``fractalpus/ci_local.py``.
3. External ops_runtime_dir closeout artifact allowlist for L2 strict coordinators in
   ``hooks/guards/l2_delegation.py`` while keeping all repo source/test/config edits blocked.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import ci_local, incremental_ci
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation


def _make_mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "fractalpus-native" / "sys_ffi" / "c").mkdir(parents=True)
    (repo / "fractalpus-native" / "sys_ffi" / "src").mkdir(parents=True)

    (repo / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_native_bridge.py").write_text(
        'NATIVE_DIR = "fractalpus-native/sys_ffi"\n\ndef test_bridge():\n    assert NATIVE_DIR\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_unrelated.py").write_text(
        "def test_unrelated():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    (repo / "fractalpus-native" / "sys_ffi" / "c" / "sys_posix.c").write_text(
        "int sys_ping(void) { return 0; }\n", encoding="utf-8"
    )
    (repo / "fractalpus-native" / "sys_ffi" / "c" / "sys_ffi.h").write_text(
        "int sys_ping(void);\n", encoding="utf-8"
    )
    (repo / "fractalpus-native" / "sys_ffi" / "src" / "lib.blood").write_text(
        "pub fn ping() -> i32 { 0 }\n", encoding="utf-8"
    )
    (repo / "fractalpus-native" / "sys_ffi" / "package.blood").write_text(
        'name = "sys_ffi"\n', encoding="utf-8"
    )
    (repo / "fractalpus-native" / "workspace.blood").write_text(
        'members = ["sys_ffi"]\n', encoding="utf-8"
    )
    (repo / "fractalpus-native" / "blood-lint.json").write_text("{}\n", encoding="utf-8")
    (repo / "fractalpus-native" / "package.lock").write_text("lock=1\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("rel_path", "expected_kind"),
    [
        ("fractalpus-native/sys_ffi/c/sys_posix.c", "native_blood_ffi"),
        ("fractalpus-native/sys_ffi/c/sys_ffi.h", "native_blood_ffi"),
        ("fractalpus-native/sys_ffi/src/lib.blood", "native_blood"),
        ("fractalpus-native/sys_ffi/package.blood", "native_blood"),
        ("fractalpus-native/workspace.blood", "native_blood"),
        ("fractalpus-native/blood-lint.json", "native_blood"),
        ("fractalpus-native/package.lock", "native_blood"),
    ],
)
def test_incremental_ci_classifies_native_blood_and_ffi_assets_without_full_matrix(
    tmp_path: Path,
    rel_path: str,
    expected_kind: str,
) -> None:
    repo = _make_mini_repo(tmp_path)
    receipt = incremental_ci.select_affected_tests(repo, [rel_path], use_cache=False)

    assert receipt["fallback_full_suite"] is False
    assert receipt["fail_closed_reason"] is None
    assert receipt["selected_tests"] == ["tests/test_native_bridge.py"]
    reasons = receipt["selection_reasons"]["tests/test_native_bridge.py"]
    assert f"asset_rule:{expected_kind}:{rel_path}" in reasons


@pytest.mark.parametrize(
    ("rel_path", "expected_prefix"),
    [
        ("package.lock", "fail_closed_file:package.lock"),
        (".github/workflows/ci.yml", "fail_closed_file:.github/workflows/ci.yml"),
        ("unknown_root_asset.bin", "unknown_asset:unknown_root_asset.bin"),
        ("fractalpus-native/unexpected.bin", "unknown_asset:fractalpus-native/unexpected.bin"),
    ],
)
def test_incremental_ci_preserves_fail_closed_for_unknown_and_root_lock_assets(
    tmp_path: Path,
    rel_path: str,
    expected_prefix: str,
) -> None:
    repo = _make_mini_repo(tmp_path)
    receipt = incremental_ci.select_affected_tests(repo, [rel_path], use_cache=False)

    assert receipt["fallback_full_suite"] is True
    assert receipt["fail_closed_reason"] == expected_prefix
    assert set(receipt["selected_tests"]) == {
        "tests/test_native_bridge.py",
        "tests/test_unrelated.py",
    }


def test_ci_local_pre_pr_parity_orders_all_fast_static_gates_before_pytest(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests"])
    names = [s["name"] for s in steps]

    expected_static = (
        "oss_shield",
        "public_hygiene",
        "tdd_slop_guard",
        "borax_stub_audit",
        "anti_theater_guard",
        "immutable_rails",
        "guard_universal_safety_self_test",
        "null_work_probe",
    )
    assert names[-1] == "pytest"
    pytest_idx = names.index("pytest")
    for gate in expected_static:
        assert gate in names
        assert names.index(gate) < pytest_idx
    assert names.index("tdd_slop_guard") < names.index("borax_stub_audit")


@pytest.mark.parametrize(
    ("failing_marker", "expected_step"),
    [
        ("--tdd-slop-guard", "tdd_slop_guard"),
        ("scripts/check_public_hygiene.py", "public_hygiene"),
    ],
)
def test_ci_local_pre_pr_parity_fails_fast_before_slow_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_marker: str,
    expected_step: str,
) -> None:
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: [])
    monkeypatch.setenv("FRACTALPUS_PYTEST_WORKERS", "2")

    executed: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        executed.append(list(cmd))
        rc = 1 if failing_marker in cmd else 0
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(ci_local.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        ci_local,
        "run_changed_unit_tests",
        lambda *_a, **_kw: pytest.fail("changed unit tests must not run after static gate failure"),
    )

    receipt = ci_local.run_fast_gate(
        tmp_path,
        force_all=True,
        pre_pr_parity=True,
        run_tests=True,
    )
    assert receipt["passed"] is False
    assert receipt["status"] == "fail"
    assert receipt["steps"][-1]["name"] == expected_step
    assert receipt["steps"][-1]["exit_code"] == 1
    assert all("pytest" not in cmd for cmd in executed)
    assert all(s["name"] != "pytest" for s in receipt["steps"])


def test_ci_local_self_test_passes() -> None:
    assert ci_local.run_self_test() == 0


def _make_l2_strict_ctx(ws_root: Path, target_path: str) -> GuardContext:
    return GuardContext(
        payload={"conversationId": "test-l2-cos-shift"},
        ws_root=ws_root,
        topo={
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "allowed_coordinator_edit_globs": [".ops/**"],
        },
        tool_name="write_file",
        args={"Path": target_path},
        harness="antigravity",
        level="L2",
        velocity_tier="",
        is_direct_edit=True,
        extracted_targets=[target_path],
        l2_mode="strict",
        law_val="strict_org_bus",
        forbid_edit_levels={"L0", "L1"},
        sniper_max_files=20,
    )


@pytest.mark.parametrize(
    "artifact_name",
    [
        "deliverable.md",
        "DONE.json",
        "SHIFT_HANDOFF.md",
        "SHIFT_HANDOFF.json",
        "astra_m1_brief.md",
    ],
)
def test_l2_strict_allows_external_runs_closeout_artifacts(
    tmp_path: Path,
    artifact_name: str,
) -> None:
    ws_root = tmp_path / "worktree"
    ws_root.mkdir()
    external_target = tmp_path / "ops-fast" / "runs" / "l2-cos-slot" / artifact_name

    ctx = _make_l2_strict_ctx(ws_root, str(external_target))
    assert check_edits_swarm_and_l2_delegation(ctx) is None


def test_l2_strict_allows_worktree_configured_ops_runtime_dir_closeout(
    tmp_path: Path,
) -> None:
    main_repo = tmp_path / "main-repo"
    ops_dir = main_repo / ".ops"
    ops_dir.mkdir(parents=True)
    external_ops = tmp_path / "custom-ops-runtime"
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(external_ops)}}),
        encoding="utf-8",
    )

    wt_gitdir = main_repo / ".git" / "worktrees" / "slot-wt"
    wt_gitdir.mkdir(parents=True)
    ws_root = tmp_path / "slot-wt"
    ws_root.mkdir()
    (ws_root / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    closeout = external_ops / "DONE.json"
    ctx = _make_l2_strict_ctx(ws_root, str(closeout))
    assert check_edits_swarm_and_l2_delegation(ctx) is None

    disallowed_ext_py = external_ops / "helper.py"
    ctx_py = _make_l2_strict_ctx(ws_root, str(disallowed_ext_py))
    decision = check_edits_swarm_and_l2_delegation(ctx_py)
    assert isinstance(decision, dict)
    assert decision.get("decision") == "deny" or decision.get("hookSpecificOutput", {}).get("permissionDecision") == "deny" or "BLOCK" in json.dumps(decision)


@pytest.mark.parametrize(
    "rel_or_ext",
    [
        "fractalpus/ci_local.py",
        "tests/test_example.py",
        "fractalpus.config.json",
        "runs/slot-1/DONE.json",
    ],
)
def test_l2_strict_still_blocks_all_repo_edits_including_in_repo_runs(
    tmp_path: Path,
    rel_or_ext: str,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    target = ws_root / rel_or_ext

    ctx = _make_l2_strict_ctx(ws_root, str(target))
    decision = check_edits_swarm_and_l2_delegation(ctx)
    assert decision is not None
    assert "BLOCK" in json.dumps(decision)


def test_l2_strict_blocks_non_closeout_code_file_in_external_runs_dir(
    tmp_path: Path,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    target = tmp_path / "ops-fast" / "runs" / "slot-1" / "payload.py"

    ctx = _make_l2_strict_ctx(ws_root, str(target))
    decision = check_edits_swarm_and_l2_delegation(ctx)
    assert decision is not None
    assert "BLOCK" in json.dumps(decision)


def _make_l1_ctx(ws_root: Path, target_path: str) -> GuardContext:
    return GuardContext(
        payload={"conversationId": "test-l1-cos-shift"},
        ws_root=ws_root,
        topo={
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "allowed_coordinator_edit_globs": [".ops/**"],
        },
        tool_name="write_file",
        args={"Path": target_path},
        harness="antigravity",
        level="L1",
        velocity_tier="",
        is_direct_edit=True,
        extracted_targets=[target_path],
        l2_mode="strict",
        law_val="strict_org_bus",
        forbid_edit_levels={"L0", "L1"},
        sniper_max_files=20,
    )


def test_l1_and_l2_allow_briefs_runs_and_brain_scratch_but_block_repo_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    ops_runtime = tmp_path / "ops-runtime"
    monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(ops_runtime))

    allowed_targets = [
        ws_root / ".ops" / "briefs" / "wave_brief.md",
        ops_runtime / "briefs" / "l2_dispatch.md",
        ops_runtime / "runs" / "slot-42" / "deliverable.md",
        tmp_path / "external-fast" / "briefs" / "cos_handoff.md",
        tmp_path / ".gemini" / "antigravity" / "brain" / "conv-123" / "scratch" / "brief.md",
    ]
    for target in allowed_targets:
        l1_decision = check_edits_swarm_and_l2_delegation(_make_l1_ctx(ws_root, str(target)))
        assert isinstance(l1_decision, dict)
        assert l1_decision.get("decision") != "deny"

        l2_decision = check_edits_swarm_and_l2_delegation(_make_l2_strict_ctx(ws_root, str(target)))
        assert l2_decision is None

    for blocked in (
        ws_root / "fractalpus" / "cli.py",
        ws_root / "tests" / "test_cli.py",
        ws_root / "briefs" / "in_repo_brief.md",
    ):
        l1_block = check_edits_swarm_and_l2_delegation(_make_l1_ctx(ws_root, str(blocked)))
        assert isinstance(l1_block, dict)
        assert l1_block.get("decision") == "deny"


def test_l2_delegation_hook_is_pure_stdlib_isolated_safe() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "fractalpus.hook_isolation_canary", "--plugin-root", str(repo_root), "--strict", "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload.get("ok") is True or payload.get("passed") is True
