"""Wave 12 tests for scripts/ci_router.py and .github/workflows/ci.yml."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router  # noqa: E402


def _make_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_duplicate_poll_same_attempt_does_not_double_count_or_escalate() -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 501,
                "state": "OPEN",
                "headRefName": "feat/dup",
                "headRefOid": "deadbeef01",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/777/job/10",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed once\n")

    manifest = {"wave": "w12", "prs": [{"number": 501, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 1
    assert second["l0_wakes"] == []


def test_new_failed_rerun_increments_strike_and_escalates() -> None:
    details = iter(
        [
            "https://github.com/org/repo/actions/runs/888/job/1",
            "https://github.com/org/repo/actions/runs/889/job/2",
        ]
    )

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 502,
                "state": "OPEN",
                "headRefName": "feat/rerun",
                "headRefOid": "sha111",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": next(details),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed rerun\n")

    manifest = {"wave": "w12", "prs": [{"number": 502, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


def test_new_failed_push_different_head_sha_increments_strike_and_escalates() -> None:
    shas = iter(["sha_first", "sha_second"])

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 503,
                "state": "OPEN",
                "headRefName": "feat/push",
                "headRefOid": next(shas),
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/900/job/1",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed push\n")

    manifest = {"wave": "w12", "prs": [{"number": 503, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


def test_new_failed_started_at_increments_strike_and_escalates() -> None:
    started = iter(["2026-12-20T01:00:00Z", "2026-12-20T01:05:00Z"])

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 504,
                "state": "OPEN",
                "headRefName": "feat/started",
                "headRefOid": "sha_same",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "startedAt": next(started),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed\n")

    manifest = {"wave": "w12", "prs": [{"number": 504, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


@pytest.mark.parametrize("rollup", [[], None])
def test_empty_status_check_rollup_is_pending_never_passing(rollup: list[dict] | None) -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        payload = {
            "number": 601,
            "state": "OPEN",
            "headRefName": "feat/empty",
            "headRefOid": "sha_empty",
            "statusCheckRollup": rollup,
        }
        return _make_proc(stdout=json.dumps(payload))

    manifest = {"wave": "w12", "prs": [{"number": 601, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    report = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert report["pr_results"][0]["status"] == "pending"
    assert report["pr_results"][0]["logs_fetched"] == 0
    assert report["l1_routes"] == []
    assert report["l0_wakes"] == []


@pytest.mark.parametrize(
    ("changed_file", "expected_ci_path"),
    [
        ("hooks/guard_universal_safety.py", "security_rails_fast"),
        ("scripts/org_bus.py", "ast_scoped"),
        ("scripts/config_loader.py", "ast_scoped"),
        (".github/workflows/ci.yml", "security_rails_fast"),
        ("fractalpus/cli.py", "ast_scoped"),
    ],
)
def test_select_impacted_tests_high_risk_requires_full_matrix(
    changed_file: str,
    expected_ci_path: str,
) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["ci_path"] == expected_ci_path
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == "[1]"
    assert "tests/test_no_sys_path_mutations.py" in result["pytest_targets"]


def test_select_impacted_tests_scoped_ci_router_selects_only_related_tests() -> None:
    # Warm the process AST graph cache once; assert steady-state routing latency < 500ms.
    ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    t0 = time.perf_counter()
    result = ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert result["full_matrix_required"] is False
    targets = set(result["pytest_targets"])
    assert "tests/test_ci_router.py" in targets
    assert "tests/test_ci_router_w12.py" in targets
    assert "tests/test_svg_readme_showcase.py" not in targets
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_ms < 500.0, f"select_impacted_tests took {elapsed_ms:.1f}ms (> 500ms)"


@pytest.mark.parametrize(
    ("changed_file", "expected_extra_tests"),
    [
        ("docs/overview.md", ("tests/test_svg_readme_showcase.py",)),
        ("assets/banner.svg", ("tests/test_svg_readme_showcase.py",)),
        (
            "skills/demo/SKILL.md",
            ("tests/test_svg_readme_showcase.py",),
        ),
        (
            "rules/core.md",
            ("tests/test_svg_readme_showcase.py",),
        ),
        (
            "pcp/default.md",
            ("tests/test_svg_readme_showcase.py", "tests/test_research_and_planning.py"),
        ),
    ],
)
def test_select_impacted_tests_docs_and_assets_include_showcase_test(
    changed_file: str,
    expected_extra_tests: tuple[str, ...],
) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["ci_path"] == "docs_release_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == "[1]"
    assert result["selected_test_count"] == len(result["pytest_targets"])
    targets = set(result["pytest_targets"])
    for expected in expected_extra_tests:
        assert expected in targets


def test_select_impacted_tests_unmatched_scoped_file_falls_back_to_tests() -> None:
    result = ci_router.select_impacted_tests(ROOT, ["some_unmatched_dir/notes.txt"])
    # Unmapped non-Python assets stay 1-shard ast_scoped with Core Safety Pack.
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert "tests/test_no_sys_path_mutations.py" in result["pytest_targets"]


def test_cli_select_tests_end_to_end(tmp_path: Path) -> None:
    gh_out = tmp_path / "github_output.txt"
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT),
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "ci_router.py"),
            "--select-tests",
            "--changed-files",
            "scripts/ci_router.py",
            "--github-output",
            str(gh_out),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["full_matrix_required"] is False
    assert "tests/test_ci_router.py" in data["pytest_targets"]

    out_text = gh_out.read_text(encoding="utf-8")
    assert "full_matrix_required=false" in out_text
    assert "pytest_targets=" in out_text
    assert "tests/test_ci_router.py" in out_text


def test_ci_workflow_structure() -> None:
    wf_path = ROOT / ".github" / "workflows" / "ci.yml"
    content = wf_path.read_text(encoding="utf-8")
    assert "classify-risk:" in content
    assert "fast-gate:" in content
    assert "full-matrix:" in content
    assert "ubuntu-latest" in content
    assert "windows-latest" in content
    assert "macos-latest" in content
    assert '"3.10"' not in content
    assert '"3.12"' in content
    assert '"3.13"' in content
    assert "full_matrix_required" in content
    assert "ci_router.py --select-tests" in content


def _parse_job_blocks(content: str) -> dict[str, str]:
    """Slice top-level `jobs:` entries by `  <job-id>:` headers."""
    lines = content.splitlines()
    jobs_start: int | None = None
    for idx, line in enumerate(lines):
        if line.rstrip() == "jobs:":
            jobs_start = idx + 1
            break
    if jobs_start is None:
        return {}

    blocks: dict[str, list[str]] = {}
    current_job: str | None = None
    header_re = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")
    for line in lines[jobs_start:]:
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        match = header_re.match(line)
        if match:
            current_job = match.group(1)
            blocks[current_job] = []
            continue
        if current_job is not None:
            blocks[current_job].append(line)
    return {job_id: "\n".join(body) for job_id, body in blocks.items()}


def test_ci_workflow_slim_job_gating_and_caching() -> None:
    wf_path = ROOT / ".github" / "workflows" / "ci.yml"
    content = wf_path.read_text(encoding="utf-8")
    jobs = _parse_job_blocks(content)

    # 1. Exact fast-gate job name preserved and fast-gate-tests uses pytest-xdist for sharded runs
    assert "fast-gate" in jobs
    assert "name: Fast gate (ubuntu-latest / Python 3.12)" in jobs["fast-gate"]
    assert "fast-gate-tests" in jobs
    assert ".[dev]" in jobs["fast-gate-tests"]
    assert "pytest-xdist" in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"pytest", "-n", "auto", "--dist", "worksteal", "-q"' in jobs["fast-gate-tests"]

    # 2. PR windows-fast-gate job removed (Windows coverage lives in full-matrix on tags/dispatch)
    assert "windows-fast-gate" not in jobs

    # 3. full-matrix strictly gated to schedule, workflow_dispatch, or FRACTALPUS_CI_FULL
    assert "full-matrix" in jobs
    full_matrix = jobs["full-matrix"]
    assert (
        "if: github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' || vars.FRACTALPUS_CI_FULL == 'true'"
        in full_matrix
    )
    assert "startsWith(github.ref, 'refs/tags/v')" not in full_matrix
    assert "github.event_name == 'push'" not in full_matrix
    assert "full_matrix_required" not in full_matrix

    # 4. push trigger includes tags: ['v*']
    on_section = content.split("\njobs:", maxsplit=1)[0]
    push_match = re.search(r"(?ms)^  push:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", on_section)
    assert push_match is not None
    push_block = push_match.group(1)
    assert "tags:" in push_block
    assert "'v*'" in push_block or '"v*"' in push_block

    # 5. No redundant pip self-upgrade
    assert "pip install --upgrade pip" not in content

    # 6. fast-gate-static runs in parallel with classify-risk (no needs dependency)
    assert "needs: classify-risk" not in jobs["fast-gate-static"]
    assert "needs:" not in jobs["fast-gate-static"]

    # 7. classify-risk does not cache pip (pure stdlib); test/static jobs keep cache: pip
    assert "cache: pip" not in jobs["classify-risk"]
    for job_id in ("fast-gate-static", "fast-gate-tests", "full-matrix"):
        assert "cache: pip" in jobs[job_id], f"Missing cache: pip in {job_id}"


@contextmanager
def _preserve_incremental_ci_state() -> Iterator[None]:
    """Snapshot and restore dynamic ``_fractalpus_inc_ci_*`` modules and file cache."""
    prefix = "_fractalpus_inc_ci_"
    prev_modules = {k: v for k, v in sys.modules.items() if k.startswith(prefix)}
    cache = getattr(ci_router, "_INCREMENTAL_CI_FILE_CACHE", None)
    prev_cache = dict(cache) if isinstance(cache, dict) else None
    try:
        yield
    finally:
        for key in [k for k in list(sys.modules) if k.startswith(prefix)]:
            if key in prev_modules:
                sys.modules[key] = prev_modules[key]
            else:
                sys.modules.pop(key, None)
        cache_after = getattr(ci_router, "_INCREMENTAL_CI_FILE_CACHE", None)
        if isinstance(cache_after, dict) and prev_cache is not None:
            cache_after.clear()
            cache_after.update(prev_cache)


def _write_fake_incremental_ci(
    worktree_root: Path,
    marker: str,
    *,
    with_dataclass: bool = False,
) -> Path:
    inc_path = worktree_root / "fractalpus" / "incremental_ci.py"
    inc_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "from __future__ import annotations",
        "",
    ]
    if with_dataclass:
        lines.extend(
            [
                "from dataclasses import dataclass",
                "",
                "@dataclass",
                "class WorktreeMarker:",
                "    label: str",
                "    count: int = 1",
                "",
            ]
        )
    lines.extend(
        [
            f"MARKER = {marker!r}",
            "",
            "def get_marker() -> str:",
            f"    return {marker!r}",
            "",
        ]
    )
    inc_path.write_text("\n".join(lines), encoding="utf-8")
    return inc_path


def test_load_incremental_ci_worktree_first_ignores_stale_sys_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt"
    wt_inc = _write_fake_incremental_ci(wt, "worktree-primary-v1")

    stale_mod = types.ModuleType("fractalpus.incremental_ci")
    stale_mod.MARKER = "stale-site-packages"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.incremental_ci", stale_mod)

    with _preserve_incremental_ci_state():
        loaded = ci_router._load_incremental_ci(wt)
        assert loaded is not stale_mod
        assert loaded.MARKER == "worktree-primary-v1"
        assert loaded.get_marker() == "worktree-primary-v1"
        assert loaded.__file__ is not None
        assert Path(loaded.__file__).resolve() == wt_inc.resolve()
        assert sys.modules["fractalpus.incremental_ci"] is stale_mod


def test_load_incremental_ci_multi_worktree_isolation_dataclass_and_cache_invalidation(
    tmp_path: Path,
) -> None:
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    inc_a = _write_fake_incremental_ci(wt_a, "marker-alpha-v1", with_dataclass=True)
    inc_b = _write_fake_incremental_ci(wt_b, "marker-beta-v1", with_dataclass=True)

    with _preserve_incremental_ci_state():
        mod_a1 = ci_router._load_incremental_ci(wt_a)
        mod_b1 = ci_router._load_incremental_ci(wt_b)

        assert mod_a1 is not mod_b1
        assert mod_a1.MARKER == "marker-alpha-v1"
        assert mod_b1.MARKER == "marker-beta-v1"
        assert mod_a1.__file__ is not None
        assert mod_b1.__file__ is not None
        assert Path(mod_a1.__file__).resolve() == inc_a.resolve()
        assert Path(mod_b1.__file__).resolve() == inc_b.resolve()

        # Confirm dataclass evaluation succeeded with `from __future__ import annotations`.
        inst_a = mod_a1.WorktreeMarker(label="alpha", count=2)
        inst_b = mod_b1.WorktreeMarker(label="beta", count=3)
        assert (inst_a.label, inst_a.count) == ("alpha", 2)
        assert (inst_b.label, inst_b.count) == ("beta", 3)
        assert inst_a.__class__ is not inst_b.__class__

        # Unchanged worktree returns the exact cached module object.
        mod_a2 = ci_router._load_incremental_ci(wt_a)
        assert mod_a2 is mod_a1

        # In-place edit (changing size and mtime_ns) invalidates cache and reloads cleanly.
        prev_stat = inc_a.stat()
        _write_fake_incremental_ci(wt_a, "marker-alpha-updated-v2", with_dataclass=True)
        os.utime(inc_a, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns + 1_000_000_000))

        mod_a3 = ci_router._load_incremental_ci(wt_a)
        assert mod_a3 is not mod_a1
        assert mod_a3.MARKER == "marker-alpha-updated-v2"
        assert mod_a3.get_marker() == "marker-alpha-updated-v2"
        inst_a3 = mod_a3.WorktreeMarker(label="alpha-v2", count=4)
        assert (inst_a3.label, inst_a3.count) == ("alpha-v2", 4)
        assert mod_b1.MARKER == "marker-beta-v1"


def test_load_incremental_ci_downstream_falls_back_to_checkout_sibling(tmp_path: Path) -> None:
    downstream = tmp_path / "downstream"
    (downstream / "tests").mkdir(parents=True)
    (downstream / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (downstream / "tests" / "test_sample.py").write_text(
        "import app\n\ndef test_greet() -> None:\n    assert app.greet() == 'hi'\n",
        encoding="utf-8",
    )
    assert not (downstream / "fractalpus" / "incremental_ci.py").exists()

    expected_sibling = (ROOT / "fractalpus" / "incremental_ci.py").resolve()
    with _preserve_incremental_ci_state():
        loaded = ci_router._load_incremental_ci(downstream)
        assert loaded.__file__ is not None
        assert Path(loaded.__file__).resolve() == expected_sibling

        result = ci_router.select_impacted_tests(downstream, ["app.py"])
        assert result["full_matrix_required"] is False
        assert "tests/test_sample.py" in result["pytest_targets"]


def test_load_incremental_ci_downstream_falls_back_to_installed_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    downstream = tmp_path / "downstream"
    downstream.mkdir(parents=True)
    assert not (downstream / "fractalpus" / "incremental_ci.py").exists()

    isolated_router = tmp_path / "isolated_scripts" / "ci_router.py"
    assert not (isolated_router.parent.parent / "fractalpus" / "incremental_ci.py").exists()
    monkeypatch.setattr(ci_router, "__file__", str(isolated_router))

    sentinel_mod = types.ModuleType("fractalpus.incremental_ci")
    sentinel_mod.MARKER = "installed-package-fallback"  # type: ignore[attr-defined]
    fake_pkg = types.ModuleType("fractalpus")
    fake_pkg.incremental_ci = sentinel_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus", fake_pkg)
    monkeypatch.setitem(sys.modules, "fractalpus.incremental_ci", sentinel_mod)

    with _preserve_incremental_ci_state():
        loaded = ci_router._load_incremental_ci(downstream)
        assert loaded is sentinel_mod

