"""Behavioral tests for #3621 parallel static pre-PR gates and diff-scoped packaging invariants."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from fractalpus import ci_local, incremental_ci


def _init_mini_repo(repo: Path) -> None:
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "ci_router.py").write_text(
        "def select_impacted_tests(repo_root, changed_files):\n"
        "    return {'full_matrix_required': False, 'reason': 'stub', 'pytest_targets': []}\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    for name in (
        "test_no_sys_path_mutations.py",
        "test_no_bare_scripts_import.py",
        "test_packaging_and_hygiene.py",
        "test_feature.py",
    ):
        (repo / "tests" / name).write_text("def test_ok():\n    assert True\n", encoding="utf-8")


@pytest.mark.parametrize("full_audit,expected_count", [(False, 4), (True, 10)])
def test_pre_pr_parity_runs_static_gates_concurrently_in_deterministic_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full_audit: bool,
    expected_count: int,
) -> None:
    _init_mini_repo(tmp_path)
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: [])
    monkeypatch.setattr(ci_local, "discover_changed_files", lambda _root, base_ref="origin/main": [])
    monkeypatch.setattr(
        ci_local,
        "select_pre_pr_impacted_tests",
        lambda _root, base_ref="origin/main": {"selected_tests": ["tests/test_feature.py"]},
    )
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "a" * 40)

    expected_static_order = [
        s["name"]
        for s in ci_local.build_pre_pr_parity_steps(
            tmp_path, ["tests/test_feature.py"], full_audit=full_audit
        )
        if s["name"] != "pytest"
    ]
    assert len(expected_static_order) == expected_count

    barrier = threading.Barrier(len(expected_static_order), timeout=5.0)
    call_order: list[str] = []
    static_starts: list[float] = []
    static_ends: list[float] = []
    lock = threading.Lock()

    def _concurrent_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "pytest" in cmd:
            with lock:
                call_order.append("pytest")
            return subprocess.CompletedProcess(cmd, 0)
        # All static gates must enter concurrently before the barrier releases.
        with lock:
            static_starts.append(time.monotonic())
        barrier.wait()
        time.sleep(0.15)
        with lock:
            static_ends.append(time.monotonic())
            call_order.append("static")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(ci_local.subprocess, "run", _concurrent_run)

    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
        full_audit=full_audit,
    )
    static_wall = max(static_ends) - min(static_starts)

    assert receipt["passed"] is True
    assert receipt["status"] == "pass"
    actual_order = [s["name"] for s in receipt["steps"]]
    assert actual_order == [*expected_static_order, "pytest"]
    assert call_order[-1] == "pytest"
    assert call_order.count("static") == len(expected_static_order)
    static_sum = sum(s["duration_seconds"] for s in receipt["steps"] if s["name"] != "pytest")
    assert static_wall < static_sum
    receipt_path = tmp_path / ".ops" / "pre_pr_receipts" / f"{'a' * 40}.json"
    assert receipt_path.is_file()


def test_pre_pr_parity_default_strips_heavy_whole_repo_bloat(tmp_path: Path) -> None:
    _init_mini_repo(tmp_path)
    default_steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests/test_feature.py"])
    default_names = [s["name"] for s in default_steps]
    static_names = [n for n in default_names if n != "pytest"]
    assert len(static_names) <= 4
    assert default_names == [
        "oss_shield",
        "immutable_rails",
        "tdd_slop_guard",
        "organ_wiring_gate",
        "pytest",
    ]
    for bloat in (
        "public_hygiene",
        "borax_stub_audit",
        "anti_theater_guard",
        "guard_universal_safety_self_test",
        "null_work_probe",
    ):
        assert bloat not in default_names

    full_audit_names = [
        s["name"]
        for s in ci_local.build_pre_pr_parity_steps(
            tmp_path, ["tests/test_feature.py"], full_audit=True
        )
    ]
    assert full_audit_names == [
        "oss_shield",
        "public_hygiene",
        "tdd_slop_guard",
        "borax_stub_audit",
        "anti_theater_guard",
        "organ_wiring_gate",
        "immutable_rails",
        "guard_universal_safety_self_test",
        "immutable_rails_self_check",
        "null_work_probe",
        "pytest",
    ]


def test_anti_creep_always_on_invariant_tests_locked() -> None:
    fast_invariants = incremental_ci.PRE_PR_FAST_INVARIANT_TESTS
    assert len(fast_invariants) <= 2
    for forbidden in (
        "tests/test_packaging_and_hygiene.py",
        "tests/test_fractalpus_config_and_cli.py",
        "tests/test_hook_contract_parity.py",
        "tests/test_ops_config_override_isolation.py",
    ):
        assert forbidden not in fast_invariants
    # Phase 4 continues to receive full hygiene coverage via ALWAYS_ON_INVARIANT_TESTS.
    assert "tests/test_packaging_and_hygiene.py" in incremental_ci.ALWAYS_ON_INVARIANT_TESTS


def test_pre_pr_parity_static_failure_fails_closed_without_pytest_or_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_mini_repo(tmp_path)
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: [])
    monkeypatch.setattr(ci_local, "discover_changed_files", lambda _root, base_ref="origin/main": [])
    monkeypatch.setattr(
        ci_local,
        "select_pre_pr_impacted_tests",
        lambda _root, base_ref="origin/main": {"selected_tests": ["tests/test_feature.py"]},
    )
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "b" * 40)

    executed: list[list[str]] = []
    lock = threading.Lock()

    def _fail_one(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        with lock:
            executed.append(list(cmd))
        rc = 1 if "scripts/oss_shield_check.py" in cmd else 0
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(ci_local.subprocess, "run", _fail_one)

    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
    )
    assert receipt["passed"] is False
    assert receipt["status"] == "fail"
    assert all("pytest" not in cmd for cmd in executed)
    assert all(s["name"] != "pytest" for s in receipt["steps"])
    failed_names = [s["name"] for s in receipt["steps"] if not s["passed"]]
    assert failed_names == ["oss_shield"]
    assert not (tmp_path / ".ops" / "pre_pr_receipts" / f"{'b' * 40}.json").exists()


def test_pre_pr_parity_dry_run_preserves_deterministic_order_and_zero_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_mini_repo(tmp_path)
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: [])
    monkeypatch.setattr(
        ci_local,
        "select_pre_pr_impacted_tests",
        lambda _root, base_ref="origin/main": {"selected_tests": ["tests/test_feature.py"]},
    )

    expected_order = [
        s["name"]
        for s in ci_local.build_pre_pr_parity_steps(tmp_path, ["tests/test_feature.py"])
    ]
    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        dry_run=True,
        pre_pr_parity=True,
    )
    assert receipt["dry_run"] is True
    assert [s["name"] for s in receipt["steps"]] == expected_order
    assert all(s["duration_seconds"] == 0.0 for s in receipt["steps"])


def test_packaging_hygiene_not_unconditional_for_unrelated_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_mini_repo(tmp_path)
    (tmp_path / "fractalpus" / "ghost_hands").mkdir(parents=True)
    (tmp_path / "fractalpus" / "ghost_hands" / "tier_policy.py").write_text(
        "def tier() -> str:\n    return 'A'\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_tier_policy.py").write_text(
        "from fractalpus.ghost_hands.tier_policy import tier\n\ndef test_tier():\n    assert tier() == 'A'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        incremental_ci,
        "discover_changed_files_checked",
        lambda _root, base_ref="origin/main": (["fractalpus/ghost_hands/tier_policy.py"], None),
    )

    result = incremental_ci.select_pre_pr_impacted_tests(tmp_path, base_ref="origin/main")
    selected = result["selected_tests"]
    assert "tests/test_no_sys_path_mutations.py" in selected
    assert "tests/test_no_bare_scripts_import.py" in selected
    assert "tests/test_tier_policy.py" in selected
    assert "tests/test_packaging_and_hygiene.py" not in selected


@pytest.mark.parametrize(
    "changed_path",
    [
        "skills/demo/SKILL.md",
        "fractalpus/upgrade/healer.py",
        "fractalpus/_upgrade_helper.py",
        "fractalpus/_build_backend.py",
        "fractalpus/commands/cli_cells/upgrade_cell.py",
        "scripts/check_public_hygiene.py",
        "hooks/guard_universal_safety.py",
        "pyproject.toml",
        "mcp_config.json",
        "LICENSE",
        "pcp/roles/builder.md",
        "examples/demo/README.md",
        "templates/AGENTS.md",
        "docs/AGENT-SETUP.md",
        "assets/logo.svg",
        "README.md",
        "CHANGELOG.md",
        "llms.txt",
    ],
)
def test_packaging_hygiene_selected_when_trigger_file_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_path: str,
) -> None:
    _init_mini_repo(tmp_path)
    target = tmp_path / changed_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if changed_path.endswith(".py"):
        target.write_text("VALUE = 1\n", encoding="utf-8")
    else:
        target.write_text("content\n", encoding="utf-8")

    monkeypatch.setattr(
        incremental_ci,
        "discover_changed_files_checked",
        lambda _root, base_ref="origin/main": ([changed_path], None),
    )
    assert incremental_ci.should_run_packaging_hygiene([changed_path]) is True
    result = incremental_ci.select_pre_pr_impacted_tests(tmp_path, base_ref="origin/main")
    assert "tests/test_packaging_and_hygiene.py" in result["selected_tests"]


def test_packaging_hygiene_appended_in_ci_local_pre_pr_parity_on_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_mini_repo(tmp_path)
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: ["skills/demo/SKILL.md"])

    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        dry_run=True,
        pre_pr_parity=True,
    )
    assert "tests/test_packaging_and_hygiene.py" in receipt["pytest_targets"]
    assert "tests/test_no_sys_path_mutations.py" in receipt["pytest_targets"]
    assert "tests/test_no_bare_scripts_import.py" in receipt["pytest_targets"]


@pytest.mark.parametrize("target_count,expect_xdist", [(1, False), (3, False), (4, False), (5, True)])
def test_xdist_skipped_for_four_or_fewer_test_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_count: int,
    expect_xdist: bool,
) -> None:
    (tmp_path / "tests").mkdir()
    targets: list[str] = []
    for i in range(target_count):
        rel = f"tests/test_case_{i}.py"
        (tmp_path / rel).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        targets.append(rel)

    monkeypatch.setattr(ci_local, "has_xdist", lambda: True)
    monkeypatch.setattr(ci_local, "compute_dynamic_pytest_workers", lambda _root: 4)

    fast_cmd = [s for s in ci_local.build_fast_gate_steps(tmp_path, targets) if s["name"] == "pytest"][0]["command"]
    pre_pr_cmd = [s for s in ci_local.build_pre_pr_parity_steps(tmp_path, targets) if s["name"] == "pytest"][0]["command"]

    assert ("-n" in fast_cmd) is expect_xdist
    assert ("-n" in pre_pr_cmd) is expect_xdist


def test_real_router_skips_packaging_for_unrelated_python_and_keeps_on_mixed_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)

    monkeypatch.setattr(
        ci_local,
        "collect_changed_files",
        lambda _root, _ref: ["fractalpus/ghost_hands/tier_policy.py"],
    )
    unrelated_receipt = ci_local.run_fast_gate(
        repo_root,
        base_ref="origin/main",
        dry_run=True,
        pre_pr_parity=True,
    )
    assert "tests/test_packaging_and_hygiene.py" not in unrelated_receipt["pytest_targets"]
    assert "tests/test_no_sys_path_mutations.py" in unrelated_receipt["pytest_targets"]
    assert "tests/test_no_bare_scripts_import.py" in unrelated_receipt["pytest_targets"]

    monkeypatch.setattr(
        ci_local,
        "collect_changed_files",
        lambda _root, _ref: ["tests/conftest.py", "docs/AGENT-SETUP.md", "mcp_config.json"],
    )
    mixed_receipt = ci_local.run_fast_gate(
        repo_root,
        base_ref="origin/main",
        dry_run=True,
        pre_pr_parity=True,
    )
    assert "tests/test_packaging_and_hygiene.py" in mixed_receipt["pytest_targets"]
    assert "tests/test_no_sys_path_mutations.py" in mixed_receipt["pytest_targets"]
    assert "tests/test_no_bare_scripts_import.py" in mixed_receipt["pytest_targets"]


def test_immutable_rails_step_inspects_git_diff(tmp_path: Path) -> None:
    steps = ci_local.build_pre_pr_parity_steps(
        tmp_path, ["tests/test_feature.py"], base_ref="origin/main", head_ref="HEAD"
    )
    rails = next(s for s in steps if s["name"] == "immutable_rails")
    cmd = rails["command"]
    assert "--git-diff" in cmd
    assert "origin/main...HEAD" in cmd
    assert "--mode" in cmd and "all-pr" in cmd
    assert "--self-check" not in cmd

    full_steps = ci_local.build_pre_pr_parity_steps(
        tmp_path,
        ["tests/test_feature.py"],
        base_ref="origin/main",
        head_ref="HEAD",
        full_audit=True,
    )
    self_check = next(s for s in full_steps if s["name"] == "immutable_rails_self_check")
    assert "--self-check" in self_check["command"]


def test_prohibited_cockpit_asset_fails_closed_without_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assert incremental_ci.should_run_packaging_hygiene(["fractalpus/cockpit/app.js"]) is True
    # Copy scripts/check_public_hygiene.py pointer via real repo root and create the added asset.
    cockpit_file = tmp_path / "fractalpus" / "cockpit" / "app.js"
    cockpit_file.parent.mkdir(parents=True, exist_ok=True)
    cockpit_file.write_text("console.log('bad');\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "check_public_hygiene.py").write_text(
        (repo_root / "scripts" / "check_public_hygiene.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "ci_router.py").write_text(
        "def select_impacted_tests(repo_root, changed_files):\n"
        "    return {'full_matrix_required': False, 'reason': 'stub', 'pytest_targets': []}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "test_no_sys_path_mutations.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "tests" / "test_no_bare_scripts_import.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(
        ci_local,
        "collect_changed_files",
        lambda _root, _ref: ["fractalpus/cockpit/app.js"],
    )
    monkeypatch.setattr(
        ci_local,
        "discover_changed_files",
        lambda _root, base_ref="origin/main": ["fractalpus/cockpit/app.js"],
    )
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "c" * 40)

    def _no_subprocess(cmd: list[str], *_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        pytest.fail("pytest/static subprocesses must not run on prohibited AG-6.3 asset")

    monkeypatch.setattr(ci_local.subprocess, "run", _no_subprocess)
    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
    )
    assert receipt["passed"] is False
    assert receipt["status"] == "fail"
    assert receipt["steps"][0]["name"] == "changed_path_hygiene"
    assert receipt["steps"][0]["exit_code"] == 1
    assert any(
        f.get("rule") == "AG-6.3" and f.get("path") == "fractalpus/cockpit/app.js"
        for f in receipt["steps"][0]["findings"]
    )
    assert not (tmp_path / ".ops" / "pre_pr_receipts" / f"{'c' * 40}.json").exists()

    # Deleted prohibited asset (absent on disk) must NOT fail hygiene check.
    cockpit_file.unlink()
    assert ci_local._check_changed_paths_hygiene(tmp_path, ["fractalpus/cockpit/app.js"]) == []


def test_unapproved_media_asset_fails_closed_without_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    (tmp_path / "demo.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    allowlist = tmp_path / "assets" / "approved_media_allowlist.json"
    allowlist.parent.mkdir(parents=True, exist_ok=True)
    allowlist.write_text(
        (repo_root / "assets" / "approved_media_allowlist.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "check_public_hygiene.py").write_text(
        (repo_root / "scripts" / "check_public_hygiene.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "ci_router.py").write_text(
        "def select_impacted_tests(repo_root, changed_files):\n"
        "    return {'full_matrix_required': False, 'reason': 'stub', 'pytest_targets': []}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "test_no_sys_path_mutations.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "tests" / "test_no_bare_scripts_import.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: ["demo.mp4"])
    monkeypatch.setattr(ci_local, "discover_changed_files", lambda _root, base_ref="origin/main": ["demo.mp4"])
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "d" * 40)

    def _no_subprocess(cmd: list[str], *_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        pytest.fail("pytest/static subprocesses must not run on unapproved media asset")

    monkeypatch.setattr(ci_local.subprocess, "run", _no_subprocess)
    receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
    )
    assert receipt["passed"] is False
    assert receipt["steps"][0]["name"] == "changed_path_hygiene"
    assert any(
        f.get("rule") == "unallowlisted_media_asset" and f.get("path") == "demo.mp4"
        for f in receipt["steps"][0]["findings"]
    ), receipt["steps"][0]["findings"]
    assert not (tmp_path / ".ops" / "pre_pr_receipts" / f"{'d' * 40}.json").exists()


def test_changed_text_privacy_and_protected_ops_capture_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "check_public_hygiene.py").write_text(
        (repo_root / "scripts" / "check_public_hygiene.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "ci_router.py").write_text(
        "def select_impacted_tests(repo_root, changed_files):\n"
        "    return {'full_matrix_required': False, 'reason': 'stub', 'pytest_targets': []}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "test_no_sys_path_mutations.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "tests" / "test_no_bare_scripts_import.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    # 1. Text privacy violation (linux_home_path) in an ordinary Python module fails closed.
    widget = tmp_path / "fractalpus" / "trial_widget.py"
    widget.parent.mkdir(parents=True, exist_ok=True)
    fake_home = "/ho" + "me/da" + "ve/cache"
    widget.write_text(f"CACHE = '{fake_home}'\n", encoding="utf-8")
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _ref: ["fractalpus/trial_widget.py"])
    monkeypatch.setattr(ci_local, "discover_changed_files", lambda _root, base_ref="origin/main": ["fractalpus/trial_widget.py"])
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "e" * 40)

    def _no_subprocess(cmd: list[str], *_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        pytest.fail("pytest/static subprocesses must not run on changed-path privacy violation")

    monkeypatch.setattr(ci_local.subprocess, "run", _no_subprocess)
    text_receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
    )
    assert text_receipt["passed"] is False
    assert text_receipt["steps"][0]["name"] == "changed_path_hygiene"
    assert any(
        f.get("path") == "fractalpus/trial_widget.py" and f.get("rule") == "linux_home_path"
        for f in text_receipt["steps"][0]["findings"]
    ), text_receipt["steps"][0]["findings"]
    assert not (tmp_path / ".ops" / "pre_pr_receipts" / f"{'e' * 40}.json").exists()

    # 2. Protected .ops/captures/** artifact is preserved for privacy check alongside ordinary Python edit.
    widget.write_text("CACHE = 'ok'\n", encoding="utf-8")
    capture = tmp_path / ".ops" / "captures" / "session.json"
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        ci_local,
        "discover_changed_files",
        lambda _root, base_ref="origin/main": ["fractalpus/trial_widget.py", ".ops/captures/session.json"],
    )
    monkeypatch.setattr(ci_local, "resolve_head_sha", lambda _root: "f" * 40)
    capture_receipt = ci_local.run_fast_gate(
        tmp_path,
        base_ref="origin/main",
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=True,
    )
    assert capture_receipt["passed"] is False
    assert capture_receipt["steps"][0]["name"] == "changed_path_hygiene"
    assert any(
        f.get("path") == ".ops/captures/session.json"
        for f in capture_receipt["steps"][0]["findings"]
    ), capture_receipt["steps"][0]["findings"]
    assert not (tmp_path / ".ops" / "pre_pr_receipts" / f"{'f' * 40}.json").exists()


def test_unicode_filename_discovery_and_staged_denylist_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "check_public_hygiene.py").write_text(
        (repo_root / "scripts" / "check_public_hygiene.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    allowlist = tmp_path / "assets" / "approved_media_allowlist.json"
    allowlist.parent.mkdir(parents=True, exist_ok=True)
    allowlist.write_text(
        (repo_root / "assets" / "approved_media_allowlist.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@example.invalid"], check=True, capture_output=True)
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)

    # 1. Non-ASCII filename (café.png) must be decoded via -z and caught by media privacy gate.
    unicode_img = tmp_path / "fractalpus" / "caf\u00e9.png"
    unicode_img.parent.mkdir(parents=True, exist_ok=True)
    unicode_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    discovered = incremental_ci.discover_changed_files(tmp_path, base_ref="HEAD")
    assert "fractalpus/caf\u00e9.png" in discovered
    hits = ci_local._check_changed_paths_hygiene(tmp_path, discovered)
    assert any(
        f.get("rule") == "unallowlisted_media_asset" and f.get("path") == "fractalpus/caf\u00e9.png"
        for f in hits
    ), hits
    unicode_img.unlink()

    # 2. Staged denylisted string removed from working tree must still be caught.
    denylist_token = "SECRET_SYNTH_" + "DENY_9911"
    denylist_file = tmp_path / "private_denylist.txt"
    denylist_file.write_text(f"{denylist_token}\n", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_PRIVATE_DENYLIST", str(denylist_file))
    mod_file = tmp_path / "fractalpus" / "widget.py"
    mod_file.write_text(f"X = '{denylist_token}'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "fractalpus/widget.py"], check=True, capture_output=True)
    mod_file.write_text("X = 'clean'\n", encoding="utf-8")
    staged_hits = ci_local._check_changed_paths_hygiene(tmp_path, ["fractalpus/widget.py"])
    assert any("denylist" in str(f.get("kind", "")).lower() or "denylist" in str(f.get("rule", "")).lower() for f in staged_hits), staged_hits

    # 2b. Staged denylisted file deleted from working tree (no existing changed files) must STILL be caught.
    mod_file.unlink()
    deleted_staged_hits = ci_local._check_changed_paths_hygiene(tmp_path, ["fractalpus/widget.py"])
    assert any(
        "denylist" in str(f.get("kind", "")).lower() or "denylist" in str(f.get("rule", "")).lower()
        for f in deleted_staged_hits
    ), deleted_staged_hits

    # 2c. Staged forbidden privacy artifact deleted from working tree must STILL be caught.
    dtap = tmp_path / "scratch" / "DevToolsActivePort"
    dtap.parent.mkdir(parents=True, exist_ok=True)
    dtap.write_text("9222\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "scratch/DevToolsActivePort"], check=True, capture_output=True)
    dtap.unlink()
    dtap_hits = ci_local._check_changed_paths_hygiene(tmp_path, ["scratch/DevToolsActivePort"])
    assert any(
        f.get("rule") == "forbidden_privacy_rail_artifact" and f.get("path") == "scratch/DevToolsActivePort"
        for f in dtap_hits
    ), dtap_hits
    subprocess.run(["git", "-C", str(tmp_path), "reset", "HEAD", "--", "scratch/DevToolsActivePort"], check=True, capture_output=True)

    # 3. Leading-space filename preserved under -z discovery and caught by media privacy gate.
    leading_space = tmp_path / " recording.mp4"
    leading_space.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    discovered_ws = incremental_ci.discover_changed_files(tmp_path, base_ref="HEAD")
    assert " recording.mp4" in discovered_ws
    ws_hits = ci_local._check_changed_paths_hygiene(tmp_path, discovered_ws)
    assert any(
        f.get("rule") == "unallowlisted_media_asset" and f.get("path") == " recording.mp4"
        for f in ws_hits
    ), ws_hits
    leading_space.unlink()

    # 4. Renamed required packaging input exposes original path via --no-renames.
    mcp_file = tmp_path / "mcp_config.json"
    mcp_file.write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "mcp_config.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "add mcp"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "mv", "mcp_config.json", "mcp_config.saved"], check=True, capture_output=True)
    discovered_mv = incremental_ci.discover_changed_files(tmp_path, base_ref="HEAD")
    assert "mcp_config.json" in discovered_mv
    assert incremental_ci.should_run_packaging_hygiene(discovered_mv) is True


def test_dependency_selected_packaging_test_is_preserved_and_receipt_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, ref: ref)
    monkeypatch.setattr(
        ci_local,
        "collect_changed_files",
        lambda _root, _ref: ["fractalpus/cul/binary_installer.py"],
    )
    receipt = ci_local.run_fast_gate(
        repo_root,
        base_ref="origin/main",
        dry_run=True,
        pre_pr_parity=True,
    )
    assert "tests/test_packaging_and_hygiene.py" in receipt["pytest_targets"]
    assert receipt["selected_tests"] == receipt["pytest_targets"]

