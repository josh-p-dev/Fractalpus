"""Unit tests for scripts/ci_router.py (no live network)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router  # noqa: E402


def _make_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_passing_and_pending_prs_do_not_fetch_logs_or_wake_l0() -> None:
    calls: list[tuple[list[str], int]] = []

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, timeout))
        assert cmd[:3] == ["gh", "pr", "view"]
        pr_num = int(cmd[3])
        if pr_num == 101:
            payload = {
                "number": 101,
                "state": "OPEN",
                "headRefName": "feat/a",
                "statusCheckRollup": [{"name": "pytest", "conclusion": "SUCCESS"}],
            }
        else:
            payload = {
                "number": 102,
                "state": "OPEN",
                "headRefName": "feat/b",
                "statusCheckRollup": [{"name": "pytest", "status": "IN_PROGRESS", "conclusion": ""}],
            }
        return _make_proc(stdout=json.dumps(payload))

    manifest = {
        "wave": "w85",
        "prs": [
            {"number": 101, "owner_l1": "l1_a"},
            {"number": 102, "owner_l1": "l1_b"},
        ],
    }
    state = {"strikes": {}, "wave_merged_notified": False}
    report = ci_router.route_wave_ci(manifest, state, timeout=15, runner=fake_runner)

    assert report["all_merged"] is False
    assert report["l1_routes"] == []
    assert report["l0_wakes"] == []
    assert all(r["logs_fetched"] == 0 for r in report["pr_results"])
    assert len(calls) == 2
    assert all(timeout == 15 for _, timeout in calls)
    assert not any("run" in cmd for cmd, _ in calls)


def test_failing_pr_fetches_compact_excerpt_and_routes_to_owning_l1() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 201,
                "state": "OPEN",
                "headRefName": "feat/ci-fix",
                "statusCheckRollup": [
                    {
                        "name": "unit-tests",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/998877/job/123",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        if cmd[:3] == ["gh", "run", "view"]:
            assert cmd[3] == "998877"
            assert "--log-failed" in cmd
            log_lines = [f"step {i}: ok" for i in range(60)]
            log_lines.append("FAILED tests/test_demo.py::test_x - AssertionError: expected 1 == 2")
            log_lines.append("exit code 1")
            return _make_proc(stdout="\n".join(log_lines))
        raise AssertionError(f"Unexpected command: {cmd}")

    manifest = {"wave": "w85", "prs": [{"number": 201, "owner_l1": "l1_owner"}]}
    state = {"strikes": {}, "wave_merged_notified": False}
    report = ci_router.route_wave_ci(manifest, state, runner=fake_runner)

    assert len(report["l1_routes"]) == 1
    route = report["l1_routes"][0]
    assert route["target"] == "l1_owner"
    assert route["pr"] == 201
    assert route["check"] == "unit-tests"
    assert route["strike_count"] == 1
    assert "AssertionError" in route["excerpt"]
    assert len(route["excerpt"]) <= ci_router.DEFAULT_EXCERPT_MAX_CHARS
    assert report["l0_wakes"] == []
    assert len(calls) == 2


def test_second_failure_triggers_two_strike_escalation_to_l0() -> None:
    attempt_urls = iter(
        [
            "https://github.com/org/repo/actions/runs/555/job/1",
            "https://github.com/org/repo/actions/runs/556/job/2",
        ]
    )

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 301,
                "state": "OPEN",
                "headRefName": "feat/flaky",
                "headRefOid": "abc123",
                "statusCheckRollup": [
                    {
                        "name": "ci-check",
                        "conclusion": "FAILURE",
                        "detailsUrl": next(attempt_urls),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: boom\n")

    manifest = {"wave": "w85", "prs": [{"number": 301, "owner_l1": "l1_flaky"}]}
    state = {"strikes": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l0_wakes"] == []
    assert first["l1_routes"][0]["strike_count"] == 1

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert len(second["l0_wakes"]) == 1
    wake = second["l0_wakes"][0]
    assert wake["reason"] == "two_strike_escalation"
    assert wake["pr"] == 301
    assert wake["check"] == "ci-check"
    assert wake["strike_count"] == 2


def test_all_wave_prs_merged_triggers_wave_merged_wake_once() -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["gh", "pr", "view"]
        pr_num = int(cmd[3])
        return _make_proc(
            stdout=json.dumps({"number": pr_num, "state": "MERGED", "headRefName": f"feat/{pr_num}"})
        )

    manifest = {
        "wave": "w85",
        "prs": [
            {"number": 401, "owner_l1": "l1_a"},
            {"number": 402, "owner_l1": "l1_b"},
        ],
    }
    state = {"strikes": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["all_merged"] is True
    assert first["l1_routes"] == []
    assert len(first["l0_wakes"]) == 1
    assert first["l0_wakes"][0]["reason"] == "wave_merged"
    assert first["l0_wakes"][0]["merged_count"] == 2

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["all_merged"] is True
    assert second["l0_wakes"] == []


def test_select_impacted_tests_leaf_vs_core_high_risk() -> None:
    leaf = ci_router.select_impacted_tests(ROOT, ["fractalpus/some_leaf.py"])
    assert "fractalpus/some_leaf.py" not in leaf["high_risk_matches"]

    core = ci_router.select_impacted_tests(ROOT, ["fractalpus/cli.py"])
    assert "fractalpus/cli.py" in core["high_risk_matches"]


def test_select_impacted_tests_native_bridge_triggers_include_bridge_tests(tmp_path: Path) -> None:
    expected_targets = (
        "tests/test_r50_native_blood_runner.py",
        "tests/test_r53_2_unified_native_blood_binary.py",
        "tests/test_bb6_native_security_concurrency_interop.py",
    )
    trigger_paths = (
        "fractalpus-native/cli/main.blood",
        "fractalpus/native_blood_runner.py",
        "fractalpus/native_cutover/installer.py",
        "hooks/native_hook_shim.py",
        ".github/workflows/blood-ci.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        "scripts/dual_mode_dispatch.py",
        "skills/blood/SKILL.md",
        "pcp/roles/blood_worker.md",
        "pcp/roles/registry.json",
        "scripts/pcp_engine.py",
        "fractalpus/bus_cells/_shared.py",
        *expected_targets,
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for rel in expected_targets:
        (tmp_path / rel).touch()

    expected_set = set(expected_targets)
    for trigger in trigger_paths:
        res = ci_router.select_impacted_tests(tmp_path, [trigger])
        targets = set(res["pytest_targets"])
        if targets == {"tests"}:
            assert res["pytest_targets"] == ["tests"], trigger
        else:
            assert expected_set.issubset(targets), (trigger, targets)
        assert res["native_interop_required"] is True, trigger
        assert res["missing_native_bridge_targets"] == [], trigger
        assert set(res["selected_tests"]) == targets, trigger
        assert res["selected_test_count"] == len(targets), trigger

    # A full-matrix fallback must not append duplicate individual test files.
    full = ci_router.select_impacted_tests(tmp_path, [trigger_paths[0], "tests/conftest.py"])
    assert full["full_matrix_required"] is True
    assert full["native_interop_required"] is True
    assert full["missing_native_bridge_targets"] == []
    assert full["pytest_targets"] == ["tests"]
    assert full["selected_test_count"] == 1


def test_select_impacted_tests_missing_native_interop_fails_closed(tmp_path: Path) -> None:
    present_targets = (
        "tests/test_r50_native_blood_runner.py",
        "tests/test_r53_2_unified_native_blood_binary.py",
    )
    missing_interop = "tests/test_bb6_native_security_concurrency_interop.py"
    blood_workflow = ".github/workflows/blood-ci.yml"

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for rel in present_targets:
        (tmp_path / rel).touch()

    res = ci_router.select_impacted_tests(tmp_path, [blood_workflow])
    assert res["native_interop_required"] is True
    assert missing_interop in res["pytest_targets"]
    assert missing_interop in res["selected_tests"]
    assert res["missing_native_bridge_targets"] == [missing_interop]
    assert res["selected_test_count"] == len(res["pytest_targets"])

    gh_out = tmp_path / "github_output.txt"
    rc = ci_router.main(
        [
            "--select-tests",
            "--repo-root",
            str(tmp_path),
            "--changed-files",
            blood_workflow,
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0
    kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert kv.get("native_interop_required") == "true"
    assert missing_interop in kv.get("pytest_targets", "").split()


def test_select_impacted_tests_pcp_registry_triggers_native_interop(tmp_path: Path) -> None:
    interop_target = "tests/test_bb6_native_security_concurrency_interop.py"
    expected_targets = (
        "tests/test_r50_native_blood_runner.py",
        "tests/test_r53_2_unified_native_blood_binary.py",
        interop_target,
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for rel in expected_targets:
        (tmp_path / rel).touch()
    # Provide a PCP fast-path test so pcp/roles/registry.json stays on docs_release_fast.
    (tests_dir / "test_packaging_and_hygiene.py").touch()

    for trigger in (
        "pcp/roles/registry.json",
        "scripts/pcp_engine.py",
        "fractalpus/bus_cells/_shared.py",
    ):
        res = ci_router.select_impacted_tests(tmp_path, [trigger])
        assert res["native_interop_required"] is True, trigger
        assert interop_target in res["pytest_targets"], trigger
        assert interop_target in res["selected_tests"], trigger
        assert res["missing_native_bridge_targets"] == [], trigger


def test_parse_notify_cmd_rejects_shell_metacharacters() -> None:
    import pytest

    for bad in ("echo hi; rm -rf /", "a && b", "a | b", "a > out", "echo $(whoami)"):
        with pytest.raises(ValueError):
            ci_router._parse_notify_cmd(bad)

    assert ci_router._parse_notify_cmd("echo hello world") == ["echo", "hello", "world"]


def test_save_state_atomic_no_leftover_files(tmp_path: Path) -> None:
    state_path = tmp_path / "router_state.json"
    ci_router.save_state(state_path, {"strikes": {}, "wave_merged_notified": False})
    assert state_path.exists()
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith((".tmp", ".lock"))]
    assert leftovers == []


def test_format_wave_summary_mixed_statuses_and_empty() -> None:
    empty_summary = ci_router.format_wave_summary(
        {"wave": "w51c", "all_merged": False, "pr_results": [], "l1_routes": [], "l0_wakes": []}
    )
    assert empty_summary == (
        "wave=w51c total=0 merged=0 passing=0 pending=0 failing=0 l1_routes=0 l0_wakes=0 all_merged=false"
    )

    report = {
        "wave": "w51c",
        "all_merged": False,
        "pr_results": [
            {"pr": 1, "branch": "feat/a", "owner_l1": "l1_a", "status": "merged"},
            {"pr": 2, "branch": "feat/b", "owner_l1": "l1_b", "status": "passing"},
            {"pr": 3, "branch": "feat/c", "owner_l1": "l1_c", "status": "pending"},
            {"pr": 4, "branch": "feat/d", "owner_l1": "l1_d", "status": "failing", "failing_count": 2},
        ],
        "l1_routes": [{"target": "l1_d", "pr": 4}],
        "l0_wakes": [
            {"reason": "two_strike_escalation", "pr": 4, "check": "pytest", "strike_count": 2},
            {"reason": "wave_merged", "wave": "w51c"},
        ],
    }
    summary = ci_router.format_wave_summary(report)
    lines = summary.splitlines()
    assert lines[0] == (
        "wave=w51c total=4 merged=1 passing=1 pending=1 failing=1 l1_routes=1 l0_wakes=2 all_merged=false"
    )
    assert "PR #1 [merged] owner=l1_a branch=feat/a" in summary
    assert "PR #4 [failing] owner=l1_d branch=feat/d failing=2" in summary
    assert "WAKE [two_strike_escalation] PR #4 check=pytest strikes=2" in summary
    assert "WAKE [wave_merged] wave=w51c" in summary


def test_main_summary_flag_vs_default_json(monkeypatch, capsys) -> None:
    sample_report = {
        "wave": "w51c",
        "all_merged": True,
        "pr_results": [{"pr": 868, "branch": "feat/s", "owner_l1": "w51c", "status": "merged"}],
        "l1_routes": [],
        "l0_wakes": [{"reason": "wave_merged", "wave": "w51c"}],
    }
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda *a, **kw: sample_report)

    rc_summary = ci_router.main(["--wave", "w51c", "--pr", "868:w51c", "--summary"])
    assert rc_summary == 0
    out_summary = capsys.readouterr().out.strip()
    assert out_summary.startswith(
        "wave=w51c total=1 merged=1 passing=0 pending=0 failing=0 l1_routes=0 l0_wakes=1 all_merged=true"
    )
    assert "PR #868 [merged] owner=w51c branch=feat/s" in out_summary
    assert not out_summary.startswith("{")

    rc_default = ci_router.main(["--wave", "w51c", "--pr", "868:w51c"])
    assert rc_default == 0
    out_default = capsys.readouterr().out.strip()
    parsed = json.loads(out_default)
    assert parsed == sample_report


def test_pure_docs_pr_routes_to_docs_only_fast_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("PR_TITLE", raising=False)
    monkeypatch.delenv("PR_BODY", raising=False)
    monkeypatch.delenv("PR_LABELS", raising=False)

    doc_files = [
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
        "llms.txt",
        "LICENSE.txt",
        "LICENSE-MIT.md",
        "docs/ARCHITECTURE.md",
        "docs/nested/guide.txt",
    ]
    res = ci_router.select_impacted_tests(ROOT, doc_files)

    assert res["ci_path"] == "docs_only"
    assert res["full_matrix_required"] is False
    assert res["native_interop_required"] is False
    assert res["packaging_changed"] is False
    assert res["selected_test_count"] == 0
    assert res["pytest_targets"] == []
    assert res["shard_count"] == 1
    assert res["shard_matrix"] == "[1]"

    gh_out = tmp_path / "github_output.txt"
    rc = ci_router.main(
        [
            "--select-tests",
            "--repo-root",
            str(ROOT),
            "--changed-files",
            *doc_files,
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0
    kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert kv["ci_path"] == "docs_only"
    assert kv["full_matrix_required"] == "false"
    assert kv["native_interop_required"] == "false"
    assert kv["packaging_changed"] == "false"
    assert kv["pytest_targets"] == "docs_only"
    assert kv["selected_test_count"] == "0"
    assert kv["shard_count"] == "1"
    assert kv["shard_matrix"] == "[1]"


def test_operational_markdown_mixed_unset_and_non_pr_are_not_docs_only(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)

    for non_prose in (
        "rules/AGENTS.md",
        "pcp/levels/l0.md",
        "pcp/roles/architect.md",
        "skills/chief-of-staff/SKILL.md",
        "AGENTS.md",
        "notes.txt",
    ):
        res = ci_router.select_impacted_tests(ROOT, [non_prose])
        assert res["ci_path"] != "docs_only", non_prose
        assert res["selected_test_count"] > 0, non_prose

    mixed_res = ci_router.select_impacted_tests(ROOT, ["README.md", "fractalpus/some_leaf.py"])
    assert mixed_res["ci_path"] != "docs_only"
    assert mixed_res["selected_test_count"] > 0

    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    unset_res = ci_router.select_impacted_tests(ROOT, ["README.md"])
    assert unset_res["ci_path"] != "docs_only"
    assert unset_res["selected_test_count"] > 0

    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    push_res = ci_router.select_impacted_tests(ROOT, ["README.md"])
    assert push_res["ci_path"] != "docs_only"
    assert push_res["packaging_changed"] is True


def test_git_rename_py_to_docs_md_is_not_docs_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    repo = tmp_path / "rename_repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_packaging_and_hygiene.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "foo.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    subprocess.run(["git", "-C", str(repo), "mv", "foo.py", "docs/foo.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "rename py to md"], check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    changed = ci_router._git_changed_files(repo, base_sha, head_sha)
    assert "foo.py" in changed
    assert "docs/foo.md" in changed

    res = ci_router.select_impacted_tests(repo, changed, base_ref=base_sha, head_ref=head_sha)
    assert res["ci_path"] != "docs_only"


def test_packaging_changed_flag_scopes_wheel_smoke(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    non_pkg = ci_router.select_impacted_tests(ROOT, ["fractalpus/some_leaf.py"])
    assert non_pkg["packaging_changed"] is False

    for pkg_path in (
        "pyproject.toml",
        ".github/workflows/ci.yml",
        "fractalpus/_build_backend.py",
        "fractalpus/release_train.py",
        "hooks.json",
        "MANIFEST.in",
        "plugin.json",
        "install.sh",
        "scripts/wheel_smoke_gate.py",
        "scripts/check_packaging_parity.py",
        "fractalpus/local_self_upgrade.py",
        "fractalpus/__init__.py",
    ):
        res = ci_router.select_impacted_tests(ROOT, [pkg_path])
        assert res["packaging_changed"] is True, pkg_path


def test_wheel_smoke_target_scoped_to_packaging_changes(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    wheel_test = ci_router._WHEEL_SMOKE_TEST_PATH
    non_pkg = ci_router.select_impacted_tests(ROOT, ["fractalpus/some_leaf.py"])
    assert non_pkg["packaging_changed"] is False
    assert wheel_test not in non_pkg["pytest_targets"]

    explicit_test = ci_router.select_impacted_tests(ROOT, [wheel_test])
    assert wheel_test in explicit_test["pytest_targets"]

    backend_res = ci_router.select_impacted_tests(ROOT, ["fractalpus/_build_backend.py"])
    assert backend_res["packaging_changed"] is True
    assert wheel_test in backend_res["pytest_targets"]


def _fake_non_version_pyproject_runner(cmd, cwd):
    """Return realistic CompletedProcess TOML payloads with a non-version change."""
    import subprocess

    target = cmd[-1] if cmd else ""
    if "HEAD~1:" in target:
        body = '[project]\nname = "fractalpus"\nversion = "5.3.2"\nrequires-python = ">=3.11"\n'
    else:
        body = '[project]\nname = "fractalpus"\nversion = "5.3.2"\nrequires-python = ">=3.12"\n'
    return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")


def test_pr_3623_regression_no_full_matrix_escalation(monkeypatch) -> None:
    """PR #3623 shape (deleted mojo + py + test + non-version pyproject.toml) stays 1-shard scoped."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("PR_TITLE", raising=False)
    monkeypatch.delenv("PR_BODY", raising=False)
    monkeypatch.delenv("PR_LABELS", raising=False)

    res = ci_router.select_impacted_tests(
        ROOT,
        [
            "fractalpus-mojo/main.mojo",
            "fractalpus/blood_subtractive_parity_gate.py",
            "tests/test_ci_router.py",
            "pyproject.toml",
        ],
        base_ref="HEAD~1",
        head_ref="HEAD",
        runner=_fake_non_version_pyproject_runner,
    )
    assert res["full_matrix_required"] is False
    assert res["ci_path"] == "ast_scoped"
    assert 1 <= res["shard_count"] <= 4
    assert res["pytest_targets"] != ["tests"]
    assert "tests/test_ci_router.py" in res["pytest_targets"]


def test_pr_unverified_metadata_scoped_while_opt_in_and_schedule_full_matrix(monkeypatch) -> None:
    """Non-version pyproject.toml stays 1-shard on PR, but escalates on FRACTALPUS_CI_FULL=1 or schedule."""
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("PR_TITLE", raising=False)
    monkeypatch.delenv("PR_BODY", raising=False)
    monkeypatch.delenv("PR_LABELS", raising=False)

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    pr_res = ci_router.select_impacted_tests(
        ROOT,
        ["pyproject.toml"],
        base_ref="HEAD~1",
        head_ref="HEAD",
        runner=_fake_non_version_pyproject_runner,
    )
    assert pr_res["full_matrix_required"] is False
    assert pr_res["ci_path"] == "ast_scoped"
    assert 1 <= pr_res["shard_count"] <= 4
    assert pr_res["pytest_targets"] != ["tests"]
    assert len(pr_res["pytest_targets"]) >= 1

    monkeypatch.setenv("FRACTALPUS_CI_FULL", "1")
    opt_in_res = ci_router.select_impacted_tests(
        ROOT,
        ["pyproject.toml"],
        base_ref="HEAD~1",
        head_ref="HEAD",
        runner=_fake_non_version_pyproject_runner,
    )
    assert opt_in_res["full_matrix_required"] is True
    assert opt_in_res["ci_path"] == "full_matrix"
    assert opt_in_res["pytest_targets"] == ["tests"]

    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    sched_res = ci_router.select_impacted_tests(
        ROOT,
        ["pyproject.toml"],
        base_ref="HEAD~1",
        head_ref="HEAD",
        runner=_fake_non_version_pyproject_runner,
    )
    assert sched_res["full_matrix_required"] is True
    assert sched_res["ci_path"] == "full_matrix"
    assert sched_res["pytest_targets"] == ["tests"]


def test_pr_polyglot_pure_non_python_skips_whole_repo_pytest(monkeypatch) -> None:
    """Pure non-Python polyglot PR runs 1-shard ast_scoped with non-empty Core Safety Pack, not ['tests']."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    res = ci_router.select_impacted_tests(ROOT, ["crates/demo/Cargo.toml"])
    assert res["full_matrix_required"] is False
    assert res["ci_path"] == "ast_scoped"
    assert res["shard_count"] == 1
    assert res["pytest_targets"] != ["tests"]
    assert 1 <= len(res["pytest_targets"]) <= 20


def test_pr_feature_omits_release_parity_packaging_and_living_docs_tests(monkeypatch) -> None:
    """Feature PRs that do not touch release/packaging/living-docs omit those unrelated suites."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    res = ci_router.select_impacted_tests(ROOT, ["fractalpus/blood_subtractive_parity_gate.py"])
    assert res["full_matrix_required"] is False
    targets = set(res["pytest_targets"])
    assert "tests/test_release_parity_workflow.py" not in targets
    assert "tests/test_packaging_and_hygiene.py" not in targets
    assert "tests/test_exorcise_presets_and_living_docs_ssot.py" not in targets


def test_pr_fast_path_parallelizes_shards_above_8_tests() -> None:
    """PR fast paths shard across 2-4 parallel runners when >8 tests are selected."""
    assert ci_router._shard_policy("ast_scoped", 8) == (1, "[1]")
    assert ci_router._shard_policy("ast_scoped", 9) == (2, "[1,2]")
    assert ci_router._shard_policy("ast_scoped", 17) == (3, "[1,2,3]")
    assert ci_router._shard_policy("ast_scoped", 25) == (4, "[1,2,3,4]")
    assert ci_router._shard_policy("full_matrix", 5) == (4, "[1,2,3,4]")


def test_pr_ast_scoped_tightens_to_direct_affected_tests(monkeypatch) -> None:
    """On pull_request, ast_scoped selects direct affected tests without transitive explosion."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    res = ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    assert res["ci_path"] == "ast_scoped"
    assert res["full_matrix_required"] is False
    assert "tests/test_ci_router.py" in res["pytest_targets"]
    assert res["selected_test_count"] <= 16


def test_ci_yml_parses_cleanly_with_yaml_safe_load() -> None:
    """Verify .github/workflows/ci.yml is valid YAML with runnable job definitions."""
    import pytest

    yaml = pytest.importorskip("yaml")
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    parsed = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    jobs = parsed.get("jobs")
    assert isinstance(jobs, dict) and jobs
    assert all(isinstance(cfg, dict) and bool(cfg.get("steps") or cfg.get("uses")) for cfg in jobs.values())


def test_pr_markdown_governance_docs_do_not_trigger_security_rails_fast(monkeypatch) -> None:
    """Markdown governance/skills/PCP docs stay on docs_release_fast instead of 17-file security_rails_fast."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("FRACTALPUS_CI_FULL", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    res = ci_router.select_impacted_tests(ROOT, ["rules/safety_rails.md", "skills/oss_shield/SKILL.md"])
    assert res["ci_path"] == "docs_release_fast"
    assert res["full_matrix_required"] is False


def test_direct_pr_docs_only_includes_github_md_non_workflow(tmp_path: Path) -> None:
    res = ci_router.select_direct_pr_targets(
        tmp_path,
        ["README.md", "docs/guide.md", ".github/PULL_REQUEST_TEMPLATE.md"],
    )
    assert res["ci_path"] == "docs_only"
    assert res["pytest_targets"] == []
    assert res["selected_test_count"] == 0
    assert res["shard_count"] == 1
    assert res["shard_matrix"] == "[1]"
    assert res["full_matrix_required"] is False
    assert res["native_interop_required"] is False
    assert res["packaging_changed"] is False
    assert res["smoke_imports"] == []


def test_direct_pr_selects_only_direct_matches_and_changed_tests(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "pkg" / "widget.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_widget.py").write_text("def test_w(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "test_other.py").write_text("def test_o(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "fixtures" / "fake.py").write_text("X = 1\n", encoding="utf-8")

    res = ci_router.select_direct_pr_targets(
        tmp_path,
        ["pkg/widget.py", "tests/test_other.py", "tests/fixtures/fake.py"],
    )
    assert res["ci_path"] == "direct_pr"
    assert res["pytest_targets"] == ["tests/test_other.py", "tests/test_widget.py"]
    assert res["selected_test_count"] == 2
    assert res["shard_count"] == 1
    assert res["shard_matrix"] == "[1]"
    assert res["full_matrix_required"] is False
    assert res["smoke_imports"] == []


def test_direct_pr_without_matching_test_populates_smoke_imports(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "orphan.py").write_text("VALUE = 1\n", encoding="utf-8")

    res = ci_router.select_direct_pr_targets(tmp_path, ["pkg/orphan.py"])
    assert res["ci_path"] == "direct_pr"
    assert res["pytest_targets"] == []
    assert res["selected_test_count"] == 0
    assert res["smoke_imports"] == ["pkg/orphan.py"]


def test_direct_pr_cli_github_output_emits_expected_keys(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "alpha.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_alpha.py").write_text("def test_a(): pass\n", encoding="utf-8")

    gh_out = tmp_path / "github_output.txt"
    rc = ci_router.main(
        [
            "--select-tests",
            "--direct-pr",
            "--repo-root",
            str(tmp_path),
            "--changed-files",
            "pkg/alpha.py",
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0
    kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert kv["ci_path"] == "direct_pr"
    assert kv["full_matrix_required"] == "false"
    assert kv["native_interop_required"] == "false"
    assert kv["packaging_changed"] == "false"
    assert kv["pytest_targets"] == "tests/test_alpha.py"
    assert kv["shard_count"] == "1"
    assert kv["shard_matrix"] == "[1]"
    assert kv["selected_test_count"] == "1"
    assert kv["smoke_imports"] == ""





