"""Behavioral regression tests for Shift-32 RSI Velocity Gates (#2559).

Covers:
1. Native Blood & C-FFI asset classification in ``fractalpus/incremental_ci.py``
   (including ``pathlib`` directory references and fail-closed fallback when unmatched).
2. Fail-fast static/hygiene/slop ordering before pytest in ``fractalpus/ci_local.py``.
3. Trusted runtime root, linked-worktree backlink, brain-scratch, and central level
   enforcement in ``hooks/guards/l2_delegation.py`` while blocking unconfigured external
   paths, sibling repos, traversals, symlink escapes, prefix collisions, and L0/L3 bypasses.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from fractalpus import ci_local, incremental_ci
from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib, run_hook_isolation_canary
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import (
    _is_allowed_coordinator_runtime_artifact,
    check_edits_swarm_and_l2_delegation,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolate_runtime_config_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent host-level user config or runtime env vars from bleeding into unit tests."""
    for var in (
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "_no_user_config.json"))


def _is_denied(decision: dict[str, object] | None) -> bool:
    if not isinstance(decision, dict):
        return False
    if str(decision.get("decision", "")).lower() in {"deny", "block"}:
        return True
    nested = decision.get("hookSpecificOutput")
    if isinstance(nested, dict) and str(nested.get("permissionDecision", "")).lower() in {
        "deny",
        "block",
    }:
        return True
    return "BLOCK" in json.dumps(decision)


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    """Create a directory symlink (falling back to an NTFS junction on Windows)."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        return
    except OSError:
        if os.name != "nt":
            pytest.skip("Directory symlinks require elevated privileges in this environment")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"Neither symlink nor NTFS junction could be created: {proc.stderr}")


def _make_mini_repo(tmp_path: Path, *, include_native_tests: bool = True) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "fractalpus-native" / "sys_ffi" / "c").mkdir(parents=True)
    (repo / "fractalpus-native" / "sys_ffi" / "src").mkdir(parents=True)

    (repo / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    if include_native_tests:
        (repo / "tests" / "test_native_bridge.py").write_text(
            'NATIVE_DIR = "fractalpus-native/sys_ffi"\n\ndef test_bridge():\n    assert NATIVE_DIR\n',
            encoding="utf-8",
        )
        (repo / "tests" / "test_native_pathlib.py").write_text(
            'from pathlib import Path\n'
            'SMARTSCRIPTS_DIR = Path(".") / "fractalpus-native" / "smartscripts"\n\n'
            'def test_pathlib_manifest():\n    assert SMARTSCRIPTS_DIR.name == "smartscripts"\n',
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
    assert receipt["selected_tests"] == [
        "tests/test_native_bridge.py",
        "tests/test_native_pathlib.py",
    ]
    for selected in receipt["selected_tests"]:
        reasons = receipt["selection_reasons"][selected]
        assert f"asset_rule:{expected_kind}:{rel_path}" in reasons


def test_incremental_ci_fails_closed_when_no_native_tests_match(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path, include_native_tests=False)
    rel_path = "fractalpus-native/sys_ffi/c/sys_posix.c"
    receipt = incremental_ci.select_affected_tests(repo, [rel_path], use_cache=False)

    assert receipt["fallback_full_suite"] is True
    assert receipt["fail_closed_reason"] == f"native_unmatched:{rel_path}"
    assert receipt["selected_tests"] == ["tests/test_unrelated.py"]


def test_incremental_ci_selects_real_pathlib_blood_runtime_test() -> None:
    packages = sorted(REPO_ROOT.glob("fractalpus-native/*/package.blood"))
    for test in sorted(REPO_ROOT.glob("tests/test_blood*.py")):
        if not test.is_file():
            continue
        # Normalize quotes and whitespace in pathlib expressions without importing the test.
        source = ast.unparse(ast.parse(test.read_text(encoding="utf-8")))
        if "from pathlib import Path" not in source and "import pathlib" not in source:
            continue
        for package in packages:
            relative = package.relative_to(REPO_ROOT)
            if not package.is_file() or " / ".join(map(repr, relative.parts)) not in source:
                continue
            asset = relative.as_posix()
            receipt = incremental_ci.select_affected_tests(REPO_ROOT, [asset], use_cache=False)
            assert receipt["fallback_full_suite"] is False
            assert test.relative_to(REPO_ROOT).as_posix() in receipt["selected_tests"]
            return
    pytest.fail("No real Blood test references an existing package.blood via pathlib")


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
        "tests/test_native_pathlib.py",
        "tests/test_unrelated.py",
    }


def test_ci_local_pre_pr_parity_orders_all_fast_static_gates_before_pytest(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    fast_steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests"])
    fast_names = [s["name"] for s in fast_steps]
    assert fast_names == [
        "oss_shield",
        "immutable_rails",
        "tdd_slop_guard",
        "organ_wiring_gate",
        "pytest",
    ]

    steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests"], full_audit=True)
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
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci_router.py").write_text("# stub\n", encoding="utf-8")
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
        full_audit=(expected_step == "public_hygiene"),
    )
    assert receipt["passed"] is False
    assert receipt["status"] == "fail"
    failed_steps = [s for s in receipt["steps"] if not s["passed"]]
    assert any(s["name"] == expected_step and s["exit_code"] == 1 for s in failed_steps)
    assert all("pytest" not in cmd for cmd in executed)
    assert all(s["name"] != "pytest" for s in receipt["steps"])


def test_ci_local_self_test_passes() -> None:
    assert ci_local.run_self_test() == 0


def _make_ctx(
    ws_root: Path,
    targets: list[str],
    *,
    level: str,
    velocity_tier: str = "",
    payload: dict[str, object] | None = None,
    allowed_globs: list[str] | None = None,
) -> GuardContext:
    merged_payload: dict[str, object] = {"conversationId": f"test-{level.lower()}-shift"}
    if payload:
        merged_payload.update(payload)
    return GuardContext(
        payload=merged_payload,
        ws_root=ws_root,
        topo={
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "allowed_coordinator_edit_globs": [".ops/**"] if allowed_globs is None else allowed_globs,
        },
        tool_name="write_file",
        args={"Path": targets[0] if targets else ""},
        harness="antigravity",
        level=level,
        velocity_tier=velocity_tier,
        is_direct_edit=True,
        extracted_targets=list(targets),
        l2_mode="strict",
        law_val="strict_org_bus",
        forbid_edit_levels={"L0", "L1"},
        sniper_max_files=20,
    )


def _make_valid_worktree(tmp_path: Path, external_ops: Path) -> tuple[Path, Path]:
    main_repo = tmp_path / "main-repo"
    ops_dir = main_repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(external_ops)}}),
        encoding="utf-8",
    )
    wt_gitdir = main_repo / ".git" / "worktrees" / "slot-wt"
    wt_gitdir.mkdir(parents=True)
    ws_root = tmp_path / "slot-wt"
    ws_root.mkdir()
    (ws_root / ".git").write_text(f"gitdir: {wt_gitdir.as_posix()}\n", encoding="utf-8")
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_gitdir / "gitdir").write_text(f"{(ws_root / '.git').as_posix()}\n", encoding="utf-8")
    return main_repo, ws_root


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
def test_l1_and_l2_allow_configured_ops_runtime_closeout_artifacts(
    tmp_path: Path,
    artifact_name: str,
) -> None:
    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    ops_runtime = tmp_path / "ops-fast"
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )
    external_target = ops_runtime / "runs" / "l2-cos-slot" / artifact_name

    l1_decision = check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(external_target)], level="L1"))
    assert not _is_denied(l1_decision)
    l2_decision = check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(external_target)], level="L2"))
    assert l2_decision is None


def test_l1_and_l2_allow_verified_worktree_inherited_ops_runtime_dir(tmp_path: Path) -> None:
    external_ops = tmp_path / "custom-ops-runtime"
    _main_repo, ws_root = _make_valid_worktree(tmp_path, external_ops)

    for rel in ("DONE.json", "briefs/dispatch.md", "runs/slot-1/deliverable.md"):
        target = external_ops / rel
        assert not _is_denied(
            check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1"))
        )
        assert check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")) is None


@pytest.mark.parametrize(
    "defect",
    [
        "missing_commondir",
        "missing_backlink",
        "mismatched_backlink",
        "outside_worktrees_dir",
        "multiline_git_pointer",
    ],
)
def test_malformed_worktree_pointers_cannot_inherit_primary_ops_runtime_dir(
    tmp_path: Path,
    defect: str,
) -> None:
    external_ops = tmp_path / "primary-ops-runtime"
    main_repo = tmp_path / "main-repo"
    (main_repo / ".ops").mkdir(parents=True)
    (main_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(external_ops)}}),
        encoding="utf-8",
    )
    (main_repo / ".git").mkdir(parents=True)
    ws_root = tmp_path / "forged-wt"
    ws_root.mkdir()

    if defect == "outside_worktrees_dir":
        wt_gitdir = main_repo / ".git" / "not-worktrees" / "slot"
    else:
        wt_gitdir = main_repo / ".git" / "worktrees" / "slot"
    wt_gitdir.mkdir(parents=True)
    if defect == "multiline_git_pointer":
        (ws_root / ".git").write_text(
            f"gitdir: {wt_gitdir.as_posix()}\nextra: ignored\n", encoding="utf-8"
        )
    else:
        (ws_root / ".git").write_text(f"gitdir: {wt_gitdir.as_posix()}\n", encoding="utf-8")

    if defect != "missing_commondir":
        (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    if defect == "mismatched_backlink":
        other_wt = tmp_path / "other-wt"
        other_wt.mkdir()
        (wt_gitdir / "gitdir").write_text(f"{(other_wt / '.git').as_posix()}\n", encoding="utf-8")
    elif defect != "missing_backlink":
        (wt_gitdir / "gitdir").write_text(f"{(ws_root / '.git').as_posix()}\n", encoding="utf-8")

    target = external_ops / "DONE.json"
    assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1")))
    assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")))


def test_l1_and_l2_allow_trusted_briefs_runs_and_real_brain_scratch_and_block_repo_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    ops_runtime = tmp_path / "ops-runtime"
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )

    allowed_targets = [
        ws_root / ".ops" / "briefs" / "wave_brief.md",
        ops_runtime / "briefs" / "l2_dispatch.md",
        ops_runtime / "runs" / "slot-42" / "deliverable.md",
        fake_home / ".gemini" / "antigravity" / "brain" / "conv-123" / "scratch" / "brief.md",
    ]
    for target in allowed_targets:
        assert not _is_denied(
            check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1"))
        )
        assert check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")) is None

    blocked_targets = [
        ws_root / "fractalpus" / "cli.py",
        ws_root / "tests" / "test_cli.py",
        ws_root / "fractalpus.config.json",
        ws_root / "runs" / "slot-1" / "DONE.json",
        ws_root / "briefs" / "in_repo_brief.md",
    ]
    for blocked in blocked_targets:
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(blocked)], level="L1"))
        )
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(blocked)], level="L2"))
        )


def test_l1_and_l2_block_unconfigured_external_sibling_repos_and_fake_brain_ancestors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    ops_runtime = tmp_path / "ops-runtime"
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )

    sibling_repo = tmp_path / "sibling-repo"
    (sibling_repo / ".git").mkdir(parents=True)

    denied_targets = [
        sibling_repo / "runs" / "slot-1" / "DONE.json",
        sibling_repo / "briefs" / "config.json",
        sibling_repo / ".gemini" / "antigravity" / "brain" / "conv-123" / "scratch" / "brief.md",
        tmp_path / "ops-runtime-evil" / "briefs" / "collision.md",
        tmp_path / "ops-runtime-evil" / "runs" / "slot-1" / "DONE.json",
        fake_home / ".gemini" / "antigravity" / "brain-evil" / "conv-123" / "scratch" / "brief.md",
        fake_home / ".gemini" / "antigravity" / "brain" / "conv-123" / "notes" / "escape.md",
        fake_home / ".gemini" / "antigravity" / "brain" / "nested" / "conv-123" / "scratch" / "brief.md",
        ws_root / ".ops" / "briefs-evil" / "pwn.md",
    ]
    for target in denied_targets:
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(
                _make_ctx(ws_root, [str(target)], level="L1", allowed_globs=[])
            )
        ), f"L1 unexpectedly allowed {target}"
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(
                _make_ctx(ws_root, [str(target)], level="L2", allowed_globs=[])
            )
        ), f"L2 unexpectedly allowed {target}"


def test_l1_and_l2_block_traversal_and_symlink_escapes_including_ops_briefs_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    src_dir = ws_root / "fractalpus"
    src_dir.mkdir(parents=True)
    (src_dir / "cli.py").write_text("# source\n", encoding="utf-8")

    ops_runtime = tmp_path / "ops-runtime"
    (ops_runtime / "briefs").mkdir(parents=True)
    (ws_root / ".ops").mkdir(parents=True)
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )

    traversals = [
        f"{ops_runtime.as_posix()}/briefs/../../repo/fractalpus/cli.py",
        f"{(fake_home / '.gemini' / 'antigravity' / 'brain' / 'conv-1' / 'scratch').as_posix()}/../../../../../../repo/fractalpus/cli.py",
        f"{(ws_root / '.ops' / 'briefs').as_posix()}/../../fractalpus/cli.py",
    ]
    for raw_target in traversals:
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [raw_target], level="L1")))
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [raw_target], level="L2")))

    # Symlink / junction .ops/briefs itself directly into repo source.
    _create_dir_link(ws_root / ".ops" / "briefs", src_dir)
    # Symlink / junction inside ops_runtime/briefs pointing to repo source.
    _create_dir_link(ops_runtime / "briefs" / "escape", src_dir)
    # Symlink / junction inside real brain scratch pointing to repo source.
    brain_scratch = fake_home / ".gemini" / "antigravity" / "brain" / "conv-1" / "scratch"
    _create_dir_link(brain_scratch / "escape", src_dir)

    symlink_targets = [
        ws_root / ".ops" / "briefs" / "cli.py",
        ops_runtime / "briefs" / "escape" / "cli.py",
        brain_scratch / "escape" / "cli.py",
    ]
    for target in symlink_targets:
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1")))
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")))


def test_l0_tier_s_and_non_l1_l2_levels_cannot_use_runtime_artifact_exemption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    brain_scratch = fake_home / ".gemini" / "antigravity" / "brain" / "conv-l0" / "scratch" / "notes.md"

    # Central helper rejects every level outside ("L1", "L2").
    for forbidden_level in ("L0", "L3", "worker", ""):
        assert (
            _is_allowed_coordinator_runtime_artifact(
                str(brain_scratch),
                ws_root,
                [],
                level=forbidden_level,
            )
            is False
        )

    # L0 in velocity tier S with owned_globs must NOT pass via empty product_targets,
    # for either brain scratch OR a configured ops_runtime_dir.
    ops_runtime = tmp_path / "ops-runtime"
    (ws_root / ".ops").mkdir(parents=True, exist_ok=True)
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )
    for target in (brain_scratch, ops_runtime / "DONE.json"):
        l0_tier_s = _make_ctx(
            ws_root,
            [str(target)],
            level="L0",
            velocity_tier="S",
            payload={"owned_globs": ["src/**"]},
            allowed_globs=[],
        )
        assert _is_denied(check_edits_swarm_and_l2_delegation(l0_tier_s))

    # Arbitrary source files inside a configured ops_runtime_dir are also denied for L1 and L2.
    for bad_runtime_code in (
        ops_runtime / "src" / "code.py",
        ops_runtime / "helper.py",
        ops_runtime / "runs" / "slot-1" / "payload.py",
    ):
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(
                _make_ctx(ws_root, [str(bad_runtime_code)], level="L1", allowed_globs=[])
            )
        )
        assert _is_denied(
            check_edits_swarm_and_l2_delegation(
                _make_ctx(ws_root, [str(bad_runtime_code)], level="L2", allowed_globs=[])
            )
        )


def test_l3_delegation_accounting_counts_brain_scratch_and_configured_runtime_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    ops_runtime = tmp_path / "ops-runtime"
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )

    # 1. Brain scratch artifacts must count toward L3 solo-builder delegation accounting.
    scratch_dir = fake_home / ".gemini" / "antigravity" / "brain" / "conv-l3" / "scratch"
    conv_brain = f"l3-accounting-brain-{uuid.uuid4().hex}"
    brain_decisions = [
        check_edits_swarm_and_l2_delegation(
            _make_ctx(
                ws_root,
                [str(scratch_dir / f"artifact_{idx}.md")],
                level="L3",
                payload={"conversationId": conv_brain},
                allowed_globs=[],
            )
        )
        for idx in range(3)
    ]
    assert brain_decisions[0] is None
    assert brain_decisions[1] is None
    assert _is_denied(brain_decisions[2])
    assert "subagent_spawns=0" in json.dumps(brain_decisions[2])

    # 2. Configured ops_runtime_dir/runs/*.md must ALSO count toward L3 delegation accounting.
    conv_rt = f"l3-accounting-rt-{uuid.uuid4().hex}"
    rt_decisions = [
        check_edits_swarm_and_l2_delegation(
            _make_ctx(
                ws_root,
                [str(ops_runtime / "runs" / f"slot_{idx}.md")],
                level="L3",
                payload={"conversationId": conv_rt},
                allowed_globs=[],
            )
        )
        for idx in range(3)
    ]
    assert rt_decisions[0] is None
    assert rt_decisions[1] is None
    assert _is_denied(rt_decisions[2])
    assert "subagent_spawns=0" in json.dumps(rt_decisions[2])


def test_mixed_targets_deny_entire_edit_for_l1_and_l2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    ops_runtime = tmp_path / "ops-runtime"
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_runtime)}}),
        encoding="utf-8",
    )

    good_runtime = ops_runtime / "briefs" / "ok.md"
    good_brain = fake_home / ".gemini" / "antigravity" / "brain" / "conv-1" / "scratch" / "ok.md"
    bad_source = ws_root / "fractalpus" / "cli.py"
    bad_external = tmp_path / "sibling-repo" / "briefs" / "config.json"

    for targets in ([str(good_runtime), str(bad_source)], [str(good_brain), str(bad_external)]):
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, targets, level="L1")))
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, targets, level="L2")))


def test_overly_broad_env_runtime_dir_and_airgap_mode_do_not_bypass_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    ws_root = tmp_path / "repo"
    (ws_root / ".ops").mkdir(parents=True)
    (ws_root / "fractalpus").mkdir(parents=True)

    # Home dir, ws_root, ws_root parent, and ws_root/fractalpus must be rejected.
    for broad_root in (fake_home, ws_root, ws_root.parent, ws_root / "fractalpus"):
        monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(broad_root))
        target = fake_home / "other-repo" / "briefs" / "config.json" if broad_root == fake_home else ws_root / "fractalpus" / "cli.py"
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1")))
        assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")))

    # airgap_mode=true must prevent FRACTALPUS_OPS_RUNTIME_DIR from expanding trust externally.
    external_ops = tmp_path / "airgap-external-ops"
    monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(external_ops))
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"privacy": {"airgap_mode": True}}),
        encoding="utf-8",
    )
    target = external_ops / "DONE.json"
    assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L1")))
    assert _is_denied(check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [str(target)], level="L2")))

    # airgap_mode=true with .ops itself linked/junctioned into a sibling repository must NOT
    # turn that sibling repository into an external trusted runtime root.
    linked_ws = tmp_path / "airgap-linked-repo"
    linked_ws.mkdir()
    sibling_repo = tmp_path / "sibling-target-repo"
    (sibling_repo / "runs" / "slot-1").mkdir(parents=True)
    (sibling_repo / "fractalpus.json").write_text(
        json.dumps({"privacy": {"airgap_mode": True}}),
        encoding="utf-8",
    )
    _create_dir_link(linked_ws / ".ops", sibling_repo)
    escaped_target = sibling_repo / "runs" / "slot-1" / "DONE.json"
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(
            _make_ctx(linked_ws, [str(escaped_target)], level="L1", allowed_globs=[])
        )
    )
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(
            _make_ctx(linked_ws, [str(escaped_target)], level="L2", allowed_globs=[])
        )
    )


def test_l2_delegation_hook_is_pure_stdlib_isolated_safe() -> None:
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []
    result = run_hook_isolation_canary(REPO_ROOT, isolated=True)
    assert result["ok"] is True, result


def _is_nightly_or_manual_only_if(expr: object) -> bool:
    """Return True iff a GitHub Actions `if:` expression restricts execution to schedule/workflow_dispatch."""
    import re

    if not isinstance(expr, str) or not expr.strip():
        return False
    normalized = " ".join(expr.split())
    if any(forbidden in normalized for forbidden in ("pull_request", "FRACTALPUS_CI_FULL", "push", "docs_only")):
        return False
    terms = [t.strip().strip("()") for t in normalized.split("||")]
    # Strip optional outer `always() && (...)` wrapper for artifact/summary steps.
    if len(terms) == 2 and terms[0].startswith("always() &&"):
        terms = [terms[0].split("&&", 1)[1].strip().lstrip("(").strip(), terms[1].rstrip(")").strip()]
    allowed_exact = {
        "github.event_name == 'schedule'",
        'github.event_name == "schedule"',
        "github.event_name == 'workflow_dispatch'",
        'github.event_name == "workflow_dispatch"',
    }
    return bool(terms) and all(re.sub(r"\s+", " ", t) in allowed_exact for t in terms)


def _find_git_bash() -> str | None:
    import shutil

    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(cand).is_file():
                return cand
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


def _parse_workflow_jobs_stdlib(workflow_path: Path) -> dict[str, Any]:
    """Pure-stdlib parser for top-level triggers and jobs/steps in GitHub Actions YAML.

    Avoids requiring undeclared PyYAML in clean dev/matrix environments.
    """
    lines = workflow_path.read_text(encoding="utf-8").splitlines()
    triggers: set[str] = set()
    jobs: dict[str, dict[str, Any]] = {}

    section: str | None = None
    cur_job: dict[str, Any] | None = None
    cur_step: dict[str, Any] | None = None
    block_target: tuple[dict[str, Any], str, int, bool] | None = None  # (dict, key, indent, folded)

    def _strip_quotes(val: str) -> str:
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            return val[1:-1]
        return val

    for raw in lines:
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))

        if block_target is not None:
            b_dict, b_key, b_indent, b_folded = block_target
            if not stripped or indent > b_indent:
                piece = raw[b_indent + 2 :] if len(raw) > b_indent + 2 else ("" if not stripped else stripped)
                sep = " " if b_folded else "\n"
                if b_dict.get(b_key):
                    b_dict[b_key] = f"{b_dict[b_key]}{sep}{piece.strip() if b_folded else piece}"
                else:
                    b_dict[b_key] = piece.strip() if b_folded else piece
                continue
            block_target = None

        if not stripped or stripped.startswith("#"):
            continue

        if indent == 0 and stripped.endswith(":"):
            key = stripped[:-1].strip()
            section = key if key in ("on", "jobs") else None
            cur_job = None
            cur_step = None
            continue

        if section == "on" and indent == 2 and ":" in stripped:
            triggers.add(stripped.split(":", 1)[0].strip())
            continue

        if section != "jobs":
            continue

        if indent == 2 and stripped.endswith(":"):
            job_id = stripped[:-1].strip()
            cur_job = {"steps": []}
            jobs[job_id] = cur_job
            cur_step = None
            continue

        if cur_job is None:
            continue

        if indent == 4 and ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()
            if key == "steps":
                cur_step = None
            elif val in ("|", "|-", ">", ">-"):
                cur_job[key] = ""
                block_target = (cur_job, key, indent, val.startswith(">"))
            else:
                cur_job[key] = _strip_quotes(val)
            continue

        if indent == 6 and stripped.startswith("- "):
            cur_step = {}
            cur_job["steps"].append(cur_step)
            rest = stripped[2:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                k = k.strip()
                v = v.strip()
                if v in ("|", "|-", ">", ">-"):
                    cur_step[k] = ""
                    block_target = (cur_step, k, indent + 2, v.startswith(">"))
                else:
                    cur_step[k] = _strip_quotes(v)
            continue

        if cur_step is not None and indent == 8 and ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip()
            if v in ("|", "|-", ">", ">-"):
                cur_step[k] = ""
                block_target = (cur_step, k, indent, v.startswith(">"))
            else:
                cur_step[k] = _strip_quotes(v)

    return {"triggers": triggers, "jobs": jobs}


def _contains_all(text: str, required_fragments: tuple[str, ...]) -> bool:
    return all(fragment in text for fragment in required_fragments)


def test_ci_pr_fast_path_blocks_whole_repo_bloat_creep(tmp_path: Path) -> None:
    """Anti-creep gate (#3622): whole-repo audits stay off PR fast path; diff-scoped checks stay on."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    wf = _parse_workflow_jobs_stdlib(ci_path)
    jobs = wf["jobs"]

    # Branch-protection required check names must stay exact, with no job-level if on fast-gate-static.
    assert jobs["fast-gate-static"]["name"] == "Fast gate static (ubuntu-latest / Python 3.12)"
    assert jobs["fast-gate-static"].get("if") is None
    assert jobs["fast-gate"]["name"] == "Fast gate (ubuntu-latest / Python 3.12)"

    # classify-risk must fail closed (exit non-zero) on router failure rather than dropping PR coverage.
    classify_script = next(
        step["run"]
        for step in jobs["classify-risk"]["steps"]
        if step.get("id") == "classify"
    )
    bash = _find_git_bash()
    if bash is not None:
        out_file = tmp_path / "gh_output.txt"
        out_file.write_text("", encoding="utf-8")
        proc = subprocess.run(
            [bash, "-c", classify_script],
            cwd=str(tmp_path),
            env={
                **os.environ,
                "EVENT_NAME": "pull_request",
                "FRACTALPUS_CI_FULL": "false",
                "BASE_SHA": "0000000",
                "HEAD_SHA": "1111111",
                "GITHUB_OUTPUT": str(out_file),
                "RUNNER_TEMP": str(tmp_path),
            },
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode != 0, (
            f"classify-risk must fail loudly when ci_router fails on PR, got rc=0: {proc.stdout}{proc.stderr}"
        )

    bloated_pr_tokens = (
        "borax_stub_audit.py",
        "anti_theater_guard.py",
        "check_public_hygiene.py",
        "check_release_parity.py",
        "org_bus.py --self-test",
        "gh_board.py --self-test",
        "guard_universal_safety.py --self-test",
        "fractalpus ci-local",
        "tests/test_packaging_and_hygiene.py",
        "tests/test_hook_contract_parity.py",
        "tests/test_ops_config_override_isolation.py",
        "tests/test_release_parity_workflow.py",
    )

    static_steps = jobs["fast-gate-static"]["steps"]
    pr_static_runs: list[str] = []
    main_or_nightly_static_runs: list[str] = []
    nightly_static_runs: list[str] = []
    for step in static_steps:
        step_if = step.get("if", "")
        step_run = step.get("run") or ""
        step_name = step.get("name", "")
        if _is_nightly_or_manual_only_if(step_if):
            nightly_static_runs.append(step_run)
            main_or_nightly_static_runs.append(step_run)
        elif "github.event_name == 'push'" in str(step_if) and "pull_request" not in str(step_if):
            main_or_nightly_static_runs.append(step_run)
        else:
            pr_static_runs.append(step_run)
            for token in bloated_pr_tokens:
                assert token not in step_run, (
                    f"CI bloat creep (#3622): step {step_name!r} executes {token!r} on pull_request "
                    f"(if={step_if!r}). Gate it to push/schedule/workflow_dispatch only."
                )
            for slow_cop in ("--tdd-slop-guard", "scripts/check_organ_wiring.py", "scripts/wheel_smoke_gate.py"):
                assert slow_cop not in step_run, (
                    f"PR CI velocity rip: step {step_name!r} must not run {slow_cop!r} on pull_request."
                )
            assert not _contains_all(step_name, ("ci-local-receipt",)), (
                f"CI bloat creep (#3622): step {step_name!r} must be gated to schedule/workflow_dispatch only."
            )

    combined_nightly_runs = "\n".join(nightly_static_runs)
    for token in bloated_pr_tokens:
        assert token in combined_nightly_runs, (
            f"Nightly/manual audit step must retain {token!r} gated to schedule/workflow_dispatch."
        )

    combined_main_nightly_runs = "\n".join(main_or_nightly_static_runs)
    for cop_fragment in ("--tdd-slop-guard", "scripts/check_organ_wiring.py", "scripts/wheel_smoke_gate.py"):
        assert cop_fragment in combined_main_nightly_runs, (
            f"Main/nightly static gates must retain {cop_fragment!r}."
        )

    combined_pr_runs = "\n".join(pr_static_runs)
    required_pr_fragments = (
        "ruff check",
        "fractalpus.hook_isolation_canary",
        "fractalpus.rsi.immutable_rails",
    )
    assert _contains_all(combined_pr_runs, required_pr_fragments), (
        f"Missing required fast PR gate fragment(s): {required_pr_fragments}"
    )

    # Dedicated oss-shield workflow stays intact on pull_request.
    oss_wf = _parse_workflow_jobs_stdlib(REPO_ROOT / ".github" / "workflows" / "oss-shield.yml")
    assert oss_wf["triggers"].issuperset({"pull_request"})
    assert isinstance(oss_wf["jobs"].get("oss-shield"), dict)


def test_ci_native_blood_interop_not_forced_by_full_matrix_on_pr() -> None:
    """PR CI velocity rip: native-blood-interop runs on push/schedule/workflow_dispatch/CI_FULL, not PRs."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    wf = _parse_workflow_jobs_stdlib(ci_path)
    jobs = wf["jobs"]

    native_if = str(jobs["native-blood-interop"].get("if", ""))
    assert _contains_all(native_if, ("github.event_name == 'push'", "github.event_name == 'schedule'")), native_if
    assert not _contains_all(native_if, ("native_interop_required",)), native_if
    assert not _contains_all(native_if, ("full_matrix_required",)), native_if
    assert not _contains_all(native_if, ("pytest_targets",)), native_if

    fast_gate_step = jobs["fast-gate"]["steps"][0]
    fast_gate_script = fast_gate_step["run"]
    bash = _find_git_bash()
    if bash is None:
        pytest.skip("bash unavailable to execute fast-gate script")

    cases = [
        # (env_overrides, expected_rc)
        (
            {
                "EVENT_NAME": "pull_request",
                "CI_PATH": "full_matrix",
                "STATIC_RESULT": "success",
                "TESTS_RESULT": "success",
                "NATIVE_INTEROP_RESULT": "skipped",
                "NATIVE_INTEROP_REQUIRED": "false",
                "FULL_MATRIX_REQUIRED": "true",
                "PYTEST_TARGETS": "tests",
                "CI_FULL": "false",
            },
            0,
        ),
        (
            {
                "EVENT_NAME": "pull_request",
                "CI_PATH": "targeted",
                "STATIC_RESULT": "success",
                "TESTS_RESULT": "success",
                "NATIVE_INTEROP_RESULT": "skipped",
                "NATIVE_INTEROP_REQUIRED": "true",
                "FULL_MATRIX_REQUIRED": "false",
                "PYTEST_TARGETS": "tests/test_sample.py",
                "CI_FULL": "false",
            },
            0,
        ),
        (
            {
                "EVENT_NAME": "push",
                "CI_PATH": "fast_main",
                "STATIC_RESULT": "success",
                "TESTS_RESULT": "success",
                "NATIVE_INTEROP_RESULT": "skipped",
                "NATIVE_INTEROP_REQUIRED": "true",
                "FULL_MATRIX_REQUIRED": "false",
                "PYTEST_TARGETS": "tests/test_sample.py",
                "CI_FULL": "false",
            },
            1,
        ),
        (
            {
                "EVENT_NAME": "pull_request",
                "CI_PATH": "targeted",
                "STATIC_RESULT": "success",
                "TESTS_RESULT": "success",
                "NATIVE_INTEROP_RESULT": "skipped",
                "NATIVE_INTEROP_REQUIRED": "false",
                "FULL_MATRIX_REQUIRED": "false",
                "PYTEST_TARGETS": "tests/test_sample.py",
                "CI_FULL": "false",
            },
            0,
        ),
        (
            {
                "EVENT_NAME": "pull_request",
                "CI_PATH": "targeted",
                "STATIC_RESULT": "success",
                "TESTS_RESULT": "success",
                "NATIVE_INTEROP_RESULT": "skipped",
                "NATIVE_INTEROP_REQUIRED": "false",
                "FULL_MATRIX_REQUIRED": "false",
                "PYTEST_TARGETS": "",
                "CI_FULL": "true",
            },
            1,
        ),
    ]
    for env_overrides, expected_rc in cases:
        proc = subprocess.run(
            [bash, "-c", fast_gate_script],
            env={**os.environ, **env_overrides},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == expected_rc, (
            f"fast-gate returned {proc.returncode} (expected {expected_rc}) for {env_overrides}: "
            f"{proc.stdout}{proc.stderr}"
        )
