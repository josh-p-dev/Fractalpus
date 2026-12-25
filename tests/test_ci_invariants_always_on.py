"""Always-on CI invariants & pre-PR verification contract tests.

Verifies three layers work together so repo-wide invariants cannot be bypassed:
1. ``.github/workflows/ci.yml`` (``fast-gate-static``) runs ungated, installs
   ``.[dev]``, runs all 6 static invariant tests (including
   ``tests/test_no_bare_scripts_import.py``), and checks immutable rails.
2. ``scripts/ci_router.py`` injects ``ALWAYS_ON_INVARIANT_TESTS`` into
   ``ast_scoped`` Python PR selections while keeping ``docs_release_fast``
   clean and handling synthetic repos without those files.
3. ``fractalpus/smartscripts/fleet_ops.py`` (``pre-pr-verify``) runs all
   pre-push gates (including both ``test_no_sys_path_mutations.py`` and
   ``test_no_bare_scripts_import.py``) plus ``git diff --stat``, fails closed
   on every single gate, supports ``skip_pytest=True`` and deduplicated custom
   ``pytest_targets``, and passes a live smoke run against the repository.
"""

from __future__ import annotations

import importlib.util
import re
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_ops

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_ROUTER_PATH = REPO_ROOT / "scripts" / "ci_router.py"

EXPECTED_INVARIANT_TESTS: tuple[str, ...] = (
    "tests/test_no_sys_path_mutations.py",
    "tests/test_no_bare_scripts_import.py",
    "tests/test_packaging_and_hygiene.py",
    "tests/test_hook_contract_parity.py",
    "tests/test_ops_config_override_isolation.py",
    "tests/test_truth_privacy_hygiene_gate.py",
    "tests/test_wheel_smoke_gate.py",
    "tests/test_fractalpus_config_and_cli.py",
    "tests/test_config_validation.py",
)

FAST_GATE_STATIC_INVARIANT_TESTS: tuple[str, ...] = (
    "tests/test_no_sys_path_mutations.py",
    "tests/test_no_bare_scripts_import.py",
    "tests/test_packaging_and_hygiene.py",
    "tests/test_hook_contract_parity.py",
    "tests/test_ops_config_override_isolation.py",
    "tests/test_release_parity_workflow.py",
)

PRE_PR_INVARIANT_TESTS: tuple[str, ...] = (
    "tests/test_no_sys_path_mutations.py",
    "tests/test_no_bare_scripts_import.py",
)

# Pure docs/markdown changes intentionally keep packaging hygiene, NOT the
# other four code/hook/config/workflow invariant tests.
NON_DOCS_INVARIANT_TESTS: tuple[str, ...] = tuple(
    p for p in EXPECTED_INVARIANT_TESTS if p != "tests/test_packaging_and_hygiene.py"
)

GATE_MATCHERS: tuple[tuple[str, str], ...] = (
    ("pytest_invariants", "test_no_sys_path_mutations.py"),
    ("pytest_bare_scripts_import", "test_no_bare_scripts_import.py"),
    ("public_hygiene", "check_public_hygiene.py"),
    ("borax_stub_audit", "borax_stub_audit.py"),
    ("anti_theater_guard", "anti_theater_guard.py"),
    ("immutable_rails", "fractalpus.rsi.immutable_rails"),
    ("git_diff_stat", "diff --stat"),
)

_CI_ROUTER_CACHE: ModuleType | None = None


def _load_ci_router() -> ModuleType:
    """Load ``scripts/ci_router.py`` via importlib without mutating sys.path."""
    global _CI_ROUTER_CACHE
    if _CI_ROUTER_CACHE is None:
        spec = importlib.util.spec_from_file_location("ci_router_always_on_under_test", CI_ROUTER_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CI_ROUTER_CACHE = module
    return _CI_ROUTER_CACHE


def _extract_job_block(workflow_text: str, job_id: str) -> str:
    """Extract a top-level GitHub Actions job YAML block using stdlib regex."""
    pattern = rf"^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)"
    match = re.search(pattern, workflow_text, re.M | re.S)
    assert match is not None, f"Job {job_id!r} not found in {CI_WORKFLOW}"
    return match.group(1)


def _extract_step_block(job_text: str, step_name: str) -> str:
    """Extract a single step block from a GitHub Actions job block."""
    pattern = rf"(      - name: {re.escape(step_name)}\n.*?)(?=\n      - name: |\Z)"
    match = re.search(pattern, job_text, re.S)
    assert match is not None, f"Step {step_name!r} not found in job block"
    return match.group(1)


def _cmd_matches(cmd: list[str], token: str) -> bool:
    return token in " ".join(cmd)


def _is_pytest_cmd(cmd: list[str]) -> bool:
    return "pytest" in cmd


def _create_invariant_stub_files(repo: Path) -> None:
    for rel in EXPECTED_INVARIANT_TESTS:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_stub() -> None:\n    assert True\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. .github/workflows/ci.yml (fast-gate-static)
# ---------------------------------------------------------------------------


def test_ci_workflow_invariant_files_exist() -> None:
    missing = [rel for rel in FAST_GATE_STATIC_INVARIANT_TESTS if not (REPO_ROOT / rel).is_file()]
    assert not missing, f"Expected invariant test files missing: {missing}"


def test_fast_gate_static_has_no_needs_and_installs_dev_extras() -> None:
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    job_text = _extract_job_block(workflow_text, "fast-gate-static")

    # Must NOT be gated by classify-risk (or any other job).
    assert re.search(r"^    needs:", job_text, re.M) is None, (
        "fast-gate-static must not declare `needs:`"
    )

    install_step = _extract_step_block(job_text, "Install Fractalpus")
    assert re.search(r'pip\s+install\s+-e\s+["\']?\.\[dev\]["\']?', install_step), (
        f"Install Fractalpus must install .[dev], got:\n{install_step}"
    )


def test_fast_gate_static_runs_all_six_invariants_and_immutable_rails() -> None:
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    job_text = _extract_job_block(workflow_text, "fast-gate-static")

    parallel_step = _extract_step_block(job_text, "Run static gates in parallel")
    for inv_path in FAST_GATE_STATIC_INVARIANT_TESTS:
        assert inv_path in parallel_step, (
            f"fast-gate-static parallel step must run {inv_path}"
        )
    assert "pytest" in parallel_step
    assert "PID_INVARIANTS" in parallel_step
    assert "RC_INVARIANTS" in parallel_step
    assert 'invariants:$RC_INVARIANTS:' in parallel_step

    rails_step = _extract_step_block(job_text, "Immutable Rails Guard")
    assert "fractalpus.rsi.immutable_rails" in rails_step
    assert "--self-check" in rails_step


# ---------------------------------------------------------------------------
# 2. scripts/ci_router.py
# ---------------------------------------------------------------------------


def test_ci_router_always_on_invariant_tests_exact_paths() -> None:
    ci_router = _load_ci_router()
    assert ci_router.ALWAYS_ON_INVARIANT_TESTS == EXPECTED_INVARIANT_TESTS


def test_ci_router_isolated_ast_scoped_pr_includes_all_five_invariants_synthetic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    ci_router = _load_ci_router()

    repo = tmp_path / "isolated_pr_repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "isolated_helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_isolated_helper.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _create_invariant_stub_files(repo)

    fake_inc = ModuleType("fake_incremental_ci")
    fake_inc.select_affected_tests = lambda _root, _files: {  # type: ignore[attr-defined]
        "selected_tests": ["tests/test_isolated_helper.py"],
        "fallback_full_suite": False,
        "full_suite": False,
        "rationale": "Isolated 1-file AST selection.",
    }
    monkeypatch.setattr(ci_router, "_load_incremental_ci", lambda _root: fake_inc)

    result = ci_router.select_impacted_tests(repo, ["scripts/isolated_helper.py"])
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    targets = set(result["pytest_targets"])
    assert "tests/test_isolated_helper.py" in targets
    for inv in EXPECTED_INVARIANT_TESTS:
        assert inv in targets, f"Missing always-on invariant {inv} in {sorted(targets)}"
    assert result["selected_test_count"] == len(result["pytest_targets"])


def test_ci_router_real_repo_isolated_py_file_includes_all_five_invariants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    ci_router = _load_ci_router()

    result = ci_router.select_impacted_tests(REPO_ROOT, ["scripts/ci_router.py"])
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    targets = set(result["pytest_targets"])
    for inv in EXPECTED_INVARIANT_TESTS:
        assert inv in targets, f"Missing always-on invariant {inv} for real-repo ast_scoped PR"
    assert result["selected_test_count"] == len(result["pytest_targets"])


@pytest.mark.parametrize("doc_path", ["README.md", "docs/architecture.md", "CHANGELOG.md"])
def test_ci_router_pure_docs_pr_stays_docs_release_fast(
    monkeypatch: pytest.MonkeyPatch,
    doc_path: str,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    ci_router = _load_ci_router()

    result = ci_router.select_impacted_tests(REPO_ROOT, [doc_path])
    assert result["ci_path"] == "docs_release_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    targets = set(result["pytest_targets"])
    for non_doc_inv in NON_DOCS_INVARIANT_TESTS:
        assert non_doc_inv not in targets, (
            f"Pure docs PR ({doc_path}) should not pull in {non_doc_inv}"
        )


def test_ci_router_synthetic_repo_without_invariant_files_omits_missing_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    ci_router = _load_ci_router()

    repo = tmp_path / "minimal_synthetic_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    fake_inc = ModuleType("fake_incremental_ci")
    fake_inc.select_affected_tests = lambda _root, _files: {  # type: ignore[attr-defined]
        "selected_tests": ["tests/test_app.py"],
        "fallback_full_suite": False,
        "full_suite": False,
        "rationale": "Single matched test.",
    }
    monkeypatch.setattr(ci_router, "_load_incremental_ci", lambda _root: fake_inc)

    result = ci_router.select_impacted_tests(repo, ["app.py"])
    assert result["ci_path"] == "ast_scoped"
    assert result["pytest_targets"] == ["tests/test_app.py"]
    assert result["selected_test_count"] == 1
    for inv in EXPECTED_INVARIANT_TESTS:
        assert inv not in result["pytest_targets"]


# ---------------------------------------------------------------------------
# 3. fractalpus/smartscripts/fleet_ops.py (pre-pr-verify)
# ---------------------------------------------------------------------------


def test_pre_pr_verify_dry_run_plans_all_five_gates_and_git_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    result = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), dry_run=True)

    assert result["exit_code"] == 0
    assert result["checks_passed"] is True
    assert result["dry_run"] is True
    planned_blob = "\n".join(str(a) for a in result["planned_actions"])
    for gate_name, token in GATE_MATCHERS:
        assert token in planned_blob, (
            f"dry_run planned_actions missing gate {gate_name} ({token}): {result['planned_actions']}"
        )


def test_pre_pr_verify_live_stub_runs_all_gates_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lock = threading.Lock()
    recorded: list[list[str]] = []

    def _stub_run_cmd(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        with lock:
            recorded.append(list(argv))
        return 0, "ok\n", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", _stub_run_cmd)
    result = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), dry_run=False)

    assert result["exit_code"] == 0
    assert result["checks_passed"] is True
    assert result["dry_run"] is False
    for gate_name, token in GATE_MATCHERS:
        assert any(_cmd_matches(cmd, token) for cmd in recorded), (
            f"Expected gate {gate_name} ({token}) in executed commands: {recorded}"
        )


@pytest.mark.parametrize(("gate_name", "token"), GATE_MATCHERS)
def test_pre_pr_verify_fails_closed_on_each_single_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gate_name: str,
    token: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store_dir = tmp_path / "store"

    def _stub_fail_one(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        if _cmd_matches(argv, token):
            return 2, "", f"simulated failure in {gate_name}"
        return 0, "ok\n", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", _stub_fail_one)

    direct = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), dry_run=False)
    assert direct["checks_passed"] is False, f"{gate_name} did not fail closed"
    assert direct["exit_code"] != 0
    assert direct["failed_cmd"]
    assert _cmd_matches(direct["failed_cmd"], token), (
        f"Expected failed_cmd to match {gate_name} ({token}), got {direct['failed_cmd']}"
    )

    receipt = fleet_ops.run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo)},
        store_dir=store_dir,
        dry_run=False,
    )
    assert receipt.success is False
    assert receipt.outputs.get("checks_passed") is False
    assert receipt.outputs.get("exit_code") != 0
    assert receipt.outputs.get("failed_cmd")
    assert _cmd_matches(receipt.outputs["failed_cmd"], token)


def test_pre_pr_verify_spec_describes_both_static_invariants() -> None:
    spec = fleet_ops.get_fleet_spec("pre-pr-verify")
    for inv_path in PRE_PR_INVARIANT_TESTS:
        assert Path(inv_path).name in spec.description, (
            f"pre-pr-verify description must mention {Path(inv_path).name}: {spec.description}"
        )


def test_pre_pr_verify_skip_pytest_omits_pytest_but_runs_other_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lock = threading.Lock()
    recorded: list[list[str]] = []

    def _stub_run_cmd(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        with lock:
            recorded.append(list(argv))
        return 0, "ok\n", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", _stub_run_cmd)
    result = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), skip_pytest=True, dry_run=False)

    assert result["exit_code"] == 0
    assert result["checks_passed"] is True
    assert not any(_is_pytest_cmd(cmd) for cmd in recorded), (
        f"skip_pytest=True must omit pytest, got: {recorded}"
    )
    for gate_name, token in GATE_MATCHERS:
        if gate_name in {"pytest_invariants", "pytest_bare_scripts_import"}:
            continue
        assert any(_cmd_matches(cmd, token) for cmd in recorded), (
            f"skip_pytest=True must still run {gate_name} ({token}): {recorded}"
        )


def test_pre_pr_verify_custom_pytest_targets_prepends_invariant_and_dedups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    for inv_rel in PRE_PR_INVARIANT_TESTS:
        inv_file = repo / inv_rel
        inv_file.parent.mkdir(parents=True, exist_ok=True)
        inv_file.write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    lock = threading.Lock()
    recorded: list[list[str]] = []

    def _stub_run_cmd(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        with lock:
            recorded.append(list(argv))
        return 0, "ok\n", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", _stub_run_cmd)
    result = fleet_ops._fleet_pre_pr_checks(
        repo_root=str(repo),
        pytest_targets=[
            "tests/test_alpha.py",
            "tests/test_no_sys_path_mutations.py",
            "tests/test_no_bare_scripts_import.py",
            "tests/test_beta.py",
            "tests/test_alpha.py",
        ],
        dry_run=False,
    )
    assert result["exit_code"] == 0
    assert result["checks_passed"] is True

    pytest_cmds = [cmd for cmd in recorded if _is_pytest_cmd(cmd)]
    assert len(pytest_cmds) == 1
    target_args = [tok for tok in pytest_cmds[0] if tok.startswith("tests/")]
    assert target_args == [
        "tests/test_no_sys_path_mutations.py",
        "tests/test_no_bare_scripts_import.py",
        "tests/test_alpha.py",
        "tests/test_beta.py",
    ]


def test_pre_pr_verify_live_smoke_real_repo() -> None:
    result = fleet_ops._fleet_pre_pr_checks(repo_root=str(REPO_ROOT), dry_run=False)
    assert result["exit_code"] == 0, f"pre-pr-verify failed: {result}"
    assert result["checks_passed"] is True
    assert result["dry_run"] is False
