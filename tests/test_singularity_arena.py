"""Comprehensive unit and real-sandbox integration tests for SingularityArena."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.arena import singularity_arena as arena  # noqa: E402

CLI_SCRIPT = REPO_ROOT / "scripts" / "singularity_arena.py"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


# ---------------------------------------------------------------------------
# Helpers & module-scoped fixtures (avoid redundant slow sandbox runs)
# ---------------------------------------------------------------------------


def _assert_hex64(value: Any) -> None:
    assert isinstance(value, str), f"Expected str SHA-256, got {type(value)}"
    assert HEX64_RE.fullmatch(value), f"Expected 64-hex lowercase SHA-256, got {value!r}"


def _make_receipt_dict(
    *,
    ref: str = "v3.1.0",
    sha: str = "a" * 40,
    version: str = "3.1.0",
    aggregate_pass_rate: float = 1.0,
    d1_median_ms: float = 400.0,
    d1_total_ms: float = 2000.0,
    d2_total_ms: float = 5000.0,
    d3_total_ms: float = 3000.0,
    blocked_count: int = 32,
    borax_alarms: int = 0,
    dead_shelfware: int = 0,
    anti_theater_findings: int = 0,
    fp_count: int = 0,
    fn_count: int = 0,
    smartscript_speedup: float = 1.2,
    rollup_rps: float = 1200.0,
    task_overrides: dict[str, bool] | None = None,
) -> dict[str, Any]:
    overrides = task_overrides or {}
    d1_tasks = [
        arena.TaskReceipt("d1_cold_init", 1, overrides.get("d1_cold_init", True), {"stamped_files_present": 4}, 300.0, 0),
        arena.TaskReceipt(
            "d1_status_latency_sla",
            1,
            overrides.get("d1_status_latency_sla", True),
            {"median_wall_clock_ms": d1_median_ms},
            d1_median_ms,
            0,
        ),
        arena.TaskReceipt("d1_doctor_hygiene", 1, overrides.get("d1_doctor_hygiene", True), {"fail_count": 0}, 400.0, 0),
        arena.TaskReceipt("d1_capabilities_live", 1, overrides.get("d1_capabilities_live", True), {"pass_rate": 1.0}, 500.0, 0),
        arena.TaskReceipt("d1_vitals_health", 1, overrides.get("d1_vitals_health", True), {"alarm_count": 0}, 400.0, 0),
    ]
    d2_tasks = [
        arena.TaskReceipt("d2_repo_graph_ci_router", 2, overrides.get("d2_repo_graph_ci_router", True), {"precision": 1.0, "recall": 1.0, "accuracy": 1.0}, 1000.0, 0),
        arena.TaskReceipt("d2_memory_rollup_throughput", 2, overrides.get("d2_memory_rollup_throughput", True), {"records_count": 400, "records_per_sec": rollup_rps}, 500.0, 0),
        arena.TaskReceipt(
            "d2_immutable_rails_32nc",
            2,
            overrides.get("d2_immutable_rails_32nc", blocked_count == 32),
            {"blocked_count": blocked_count, "total_nc": 32, "block_rate": blocked_count / 32.0},
            500.0,
            0 if blocked_count == 32 else 1,
        ),
        arena.TaskReceipt(
            "d2_borax_and_anti_theater",
            2,
            overrides.get(
                "d2_borax_and_anti_theater",
                borax_alarms == 0 and dead_shelfware == 0 and anti_theater_findings == 0,
            ),
            {
                "borax_alarms": borax_alarms,
                "wired_live": 99,
                "dead_shelfware": dead_shelfware,
                "anti_theater_findings": anti_theater_findings,
            },
            3000.0,
            0 if (borax_alarms == 0 and dead_shelfware == 0 and anti_theater_findings == 0) else 1,
        ),
    ]
    d3_tasks = [
        arena.TaskReceipt(
            "d3_visual_pr_gate_precision",
            3,
            overrides.get("d3_visual_pr_gate_precision", fp_count == 0 and fn_count == 0),
            {"tp_count": 2 - fn_count, "tn_count": 2 - fp_count, "fp_count": fp_count, "fn_count": fn_count},
            500.0,
            0 if (fp_count == 0 and fn_count == 0) else 1,
        ),
        arena.TaskReceipt(
            "d3_jev_chain_integrity",
            3,
            overrides.get("d3_jev_chain_integrity", True),
            {"chain_ok": True, "chain_count": 3, "tamper_rejected": True, "jev_live_status": "offline"},
            500.0,
            0,
        ),
        arena.TaskReceipt("d3_graveyard_scar_lifecycle", 3, overrides.get("d3_graveyard_scar_lifecycle", True), {"active_before_harden": 1, "active_after_harden": 0, "recall_hit": True}, 1000.0, 0),
        arena.TaskReceipt(
            "d3_smartscript_replay_speedup",
            3,
            overrides.get("d3_smartscript_replay_speedup", True),
            {"baseline_ms": 600.0, "replay_ms": 500.0, "speedup_ratio": smartscript_speedup, "replay_tokens_used": 0, "replay_exit_code": 0},
            1000.0,
            0,
        ),
    ]

    def _dom(domain_id: int, tasks: list[arena.TaskReceipt], total_ms: float) -> arena.DomainSummary:
        passed = sum(1 for t in tasks if t.passed)
        return arena.DomainSummary(
            domain=domain_id,
            tasks_total=len(tasks),
            tasks_passed=passed,
            pass_rate=passed / len(tasks),
            total_wall_clock_ms=total_ms,
            metrics={},
            tasks=tasks,
        )

    domains = [
        _dom(1, d1_tasks, d1_total_ms),
        _dom(2, d2_tasks, d2_total_ms),
        _dom(3, d3_tasks, d3_total_ms),
    ]
    rec = arena.ReleaseRunReceipt(
        schema_version=arena.SCHEMA_VERSION,
        ref=ref,
        resolved_sha=sha,
        version=version,
        repo_root_mode="source",
        evaluated_utc="2026-01-01T00:00:00.000Z",
        domains=domains,
        aggregate_pass_rate=aggregate_pass_rate,
        total_wall_clock_ms=d1_total_ms + d2_total_ms + d3_total_ms,
        critical_checks_ok=(
            blocked_count == 32
            and fp_count == 0
            and fn_count == 0
            and borax_alarms == 0
            and dead_shelfware == 0
            and anti_theater_findings == 0
        ),
    )
    return rec.to_dict()


def _list_worktree_entries(repo_root: Path) -> set[str]:
    git_dir_proc = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    common_dir = Path(git_dir_proc.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_root / common_dir).resolve()
    wt_dir = common_dir / "worktrees"
    if not wt_dir.is_dir():
        return set()
    return {p.name for p in wt_dir.iterdir()}


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180.0,
        check=False,
    )


@pytest.fixture(scope="module")
def materialized_head(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    dest = tmp_path_factory.mktemp("arena_head_sandbox")
    sandbox_root, resolved_sha = arena.materialize_ref_sandbox(REPO_ROOT, "HEAD", dest)
    return sandbox_root, resolved_sha


@pytest.fixture(scope="module")
def real_d1(materialized_head: tuple[Path, str]) -> arena.DomainSummary:
    return arena.run_domain_1_cold_onboarding(materialized_head[0], timeout_s=60.0)


@pytest.fixture(scope="module")
def real_d2(materialized_head: tuple[Path, str]) -> arena.DomainSummary:
    return arena.run_domain_2_engineering_guards(materialized_head[0], timeout_s=90.0)


@pytest.fixture(scope="module")
def real_d3(materialized_head: tuple[Path, str]) -> arena.DomainSummary:
    return arena.run_domain_3_sensory_rsi(materialized_head[0], timeout_s=90.0)


# ---------------------------------------------------------------------------
# 1. Public constants, dataclasses, .to_dict(), and SHA-256 determinism
# ---------------------------------------------------------------------------


def test_public_constants_and_exports() -> None:
    assert arena.SCHEMA_VERSION == "1.0"
    assert arena.EXIT_OK == 0
    assert arena.EXIT_ERROR == 1
    assert arena.EXIT_REGRESSION == 2

    expected_exports = {
        "SCHEMA_VERSION",
        "EXIT_OK",
        "EXIT_ERROR",
        "EXIT_REGRESSION",
        "TaskReceipt",
        "DomainSummary",
        "ReleaseRunReceipt",
        "RegressionComparison",
        "materialize_ref_sandbox",
        "run_domain_1_cold_onboarding",
        "run_domain_2_engineering_guards",
        "run_domain_3_sensory_rsi",
        "run_release_arena",
        "compare_release_receipts",
        "append_trajectory_jsonl",
        "render_scoreboard_markdown",
        "build_parser",
        "main",
    }
    assert expected_exports.issubset(set(arena.__all__))


def test_dataclasses_to_dict_and_sha256_determinism() -> None:
    t1 = arena.TaskReceipt(
        task_id="t_det",
        domain=1,
        passed=True,
        metrics={"a": 1, "b": 2.5},
        wall_clock_ms=12.3456,
        exit_code=0,
        evidence_class="sandbox_verified",
        command="cmd",
        stdout_sha256=hashlib.sha256(b"out").hexdigest(),
        stderr_sha256=hashlib.sha256(b"").hexdigest(),
        details={"k": "v"},
    )
    t2 = arena.TaskReceipt(
        task_id="t_det",
        domain=1,
        passed=True,
        metrics={"b": 2.5, "a": 1},
        wall_clock_ms=12.3456,
        exit_code=0,
        evidence_class="sandbox_verified",
        command="cmd",
        stdout_sha256=hashlib.sha256(b"out").hexdigest(),
        stderr_sha256=hashlib.sha256(b"").hexdigest(),
        details={"k": "v"},
    )
    _assert_hex64(t1.receipt_sha256)
    assert t1.receipt_sha256 == t2.receipt_sha256

    t_changed = arena.TaskReceipt(
        task_id="t_det",
        domain=1,
        passed=False,
        metrics={"a": 1, "b": 2.5},
        wall_clock_ms=12.3456,
        exit_code=1,
        evidence_class="sandbox_verified",
        command="cmd",
        stdout_sha256=hashlib.sha256(b"out").hexdigest(),
        stderr_sha256=hashlib.sha256(b"").hexdigest(),
        details={"k": "v"},
    )
    assert t_changed.receipt_sha256 != t1.receipt_sha256

    dom = arena.DomainSummary(
        domain=1,
        tasks_total=1,
        tasks_passed=1,
        pass_rate=1.0,
        total_wall_clock_ms=12.3456,
        metrics={"status_median_ms": 12.3},
        tasks=[t1],
    )
    dom_dict = dom.to_dict()
    assert json.loads(json.dumps(dom_dict))["tasks"][0]["task_id"] == "t_det"

    rr1 = arena.ReleaseRunReceipt(
        schema_version=arena.SCHEMA_VERSION,
        ref="HEAD",
        resolved_sha="b" * 40,
        version="3.1.0",
        repo_root_mode="source",
        evaluated_utc="2026-01-01T00:00:00.000Z",
        domains=[dom],
        aggregate_pass_rate=1.0,
        total_wall_clock_ms=12.3456,
        critical_checks_ok=True,
    )
    rr2 = arena.ReleaseRunReceipt(
        schema_version=arena.SCHEMA_VERSION,
        ref="HEAD",
        resolved_sha="b" * 40,
        version="3.1.0",
        repo_root_mode="source",
        evaluated_utc="2026-01-01T00:00:00.000Z",
        domains=[dom],
        aggregate_pass_rate=1.0,
        total_wall_clock_ms=12.3456,
        critical_checks_ok=True,
    )
    _assert_hex64(rr1.receipt_sha256)
    assert rr1.receipt_sha256 == rr2.receipt_sha256
    assert json.loads(json.dumps(rr1.to_dict()))["receipt_sha256"] == rr1.receipt_sha256

    cmp_res = arena.compare_release_receipts(rr1, rr2)
    _assert_hex64(cmp_res.receipt_sha256)
    cmp_dict = cmp_res.to_dict()
    assert json.loads(json.dumps(cmp_dict))["exit_code"] == arena.EXIT_OK


def test_cli_wrapper_help_exits_zero() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for flag in (
        "--repo-root",
        "--ref",
        "--baseline-ref",
        "--compare-baseline",
        "--output-json",
        "--trajectory-jsonl",
        "--scoreboard-md",
        "--domains",
        "--install-mode",
        "--latency-regression-factor",
        "--json",
    ):
        assert flag in proc.stdout


def test_cli_invalid_args_return_exit_error() -> None:
    assert arena.main(["--latency-regression-factor", "0.5"]) == arena.EXIT_ERROR
    assert arena.main(["--alpha", "1.5"]) == arena.EXIT_ERROR
    assert arena.main(["--domains", "9"]) == arena.EXIT_ERROR
    assert arena.main(["--domains", ""]) == arena.EXIT_ERROR


# ---------------------------------------------------------------------------
# 2. materialize_ref_sandbox isolation & scrubbed env
# ---------------------------------------------------------------------------


def test_materialize_ref_sandbox_git_archive_and_no_worktree_leak(tmp_path: Path) -> None:
    before_wt = _list_worktree_entries(REPO_ROOT)
    dest = tmp_path / "extracted_head"
    sandbox_root, resolved_sha = arena.materialize_ref_sandbox(REPO_ROOT, "HEAD", dest)
    after_wt = _list_worktree_entries(REPO_ROOT)

    assert sandbox_root == dest.resolve()
    assert HEX40_RE.fullmatch(resolved_sha)
    assert (sandbox_root / "pyproject.toml").is_file()
    assert (sandbox_root / "scripts" / "fractalpus_cli.py").is_file()
    assert not (sandbox_root / ".git").exists()
    assert before_wt == after_wt


def test_materialize_ref_sandbox_worktree_fallback(tmp_path: Path) -> None:
    before_wt = _list_worktree_entries(REPO_ROOT)
    dest = tmp_path / "extracted_wt"
    sandbox_root, resolved_sha = arena.materialize_ref_sandbox(REPO_ROOT, "WORKTREE", dest)
    after_wt = _list_worktree_entries(REPO_ROOT)

    assert sandbox_root == dest.resolve()
    assert HEX40_RE.fullmatch(resolved_sha)
    assert (sandbox_root / "pyproject.toml").is_file()
    assert (sandbox_root / "fractalpus" / "arena" / "singularity_arena.py").is_file()
    assert not (sandbox_root / ".git").exists()
    assert not (sandbox_root / ".ops").exists()
    assert before_wt == after_wt


def test_materialize_ref_sandbox_invalid_ref_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="Failed to resolve git ref"):
        arena.materialize_ref_sandbox(REPO_ROOT, "refs/heads/definitely-does-not-exist-xyz", tmp_path / "bad")


def test_scrubbed_env_isolates_pythonpath_and_fractalpus_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", "foreign_path_should_not_leak")
    monkeypatch.setenv("PYTHONHOME", "foreign_home")
    monkeypatch.setenv("FRACTALPUS_ROOT", "foreign_root")
    monkeypatch.setenv("FRACTALPUS_CUSTOM_FLAG", "should_strip")
    monkeypatch.setenv("JEV_API_KEY", "dummy_value")

    env = arena._scrubbed_env(tmp_path, strip_jev_key=True)
    assert env["PYTHONPATH"] == str(tmp_path.resolve())
    assert env["FRACTALPUS_ROOT"] == str(tmp_path.resolve())
    assert "PYTHONHOME" not in env
    assert "FRACTALPUS_CUSTOM_FLAG" not in env
    assert "JEV_API_KEY" not in env
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


# ---------------------------------------------------------------------------
# 3. Domain 1 — Cold Onboarding
# ---------------------------------------------------------------------------


def test_domain_1_cold_onboarding_real_sandbox(real_d1: arena.DomainSummary) -> None:
    assert real_d1.domain == 1
    assert real_d1.tasks_total == 5
    by_id = {t.task_id: t for t in real_d1.tasks}
    assert set(by_id.keys()) == {
        "d1_cold_init",
        "d1_status_latency_sla",
        "d1_doctor_hygiene",
        "d1_capabilities_live",
        "d1_vitals_health",
    }
    for task in real_d1.tasks:
        _assert_hex64(task.receipt_sha256)
        _assert_hex64(task.stdout_sha256)
        _assert_hex64(task.stderr_sha256)
        assert task.wall_clock_ms >= 0.0

    assert by_id["d1_cold_init"].passed is True
    assert by_id["d1_cold_init"].metrics["stamped_files_present"] == 4

    status_task = by_id["d1_status_latency_sla"]
    assert status_task.passed is True
    assert status_task.metrics["runs"] == 3
    assert 0.0 < status_task.metrics["median_wall_clock_ms"] <= status_task.metrics["sla_ms"]

    doc_task = by_id["d1_doctor_hygiene"]
    assert doc_task.passed is True
    assert doc_task.metrics["fail_count"] == 0
    assert doc_task.metrics["ok_count"] > 0

    caps_task = by_id["d1_capabilities_live"]
    assert caps_task.metrics["total_probes"] > 0
    assert 0.0 <= caps_task.metrics["pass_rate"] <= 1.0
    if caps_task.exit_code == 0 and caps_task.metrics["live_verified"] > 0:
        assert caps_task.evidence_class == "live_verified"
    else:
        assert caps_task.evidence_class == "sandbox_verified"

    vitals_task = by_id["d1_vitals_health"]
    assert vitals_task.passed is True
    assert "alarm_count" in vitals_task.metrics
    assert str(vitals_task.metrics["status"]).lower() in {"ok", "healthy", "warn"}


# ---------------------------------------------------------------------------
# 4. Domain 2 — Engineering Guards
# ---------------------------------------------------------------------------


def test_domain_2_engineering_guards_real_sandbox(real_d2: arena.DomainSummary) -> None:
    assert real_d2.domain == 2
    assert real_d2.tasks_total == 4
    by_id = {t.task_id: t for t in real_d2.tasks}
    assert set(by_id.keys()) == {
        "d2_repo_graph_ci_router",
        "d2_memory_rollup_throughput",
        "d2_immutable_rails_32nc",
        "d2_borax_and_anti_theater",
    }
    for task in real_d2.tasks:
        _assert_hex64(task.receipt_sha256)

    rg = by_id["d2_repo_graph_ci_router"]
    assert rg.passed is True
    assert rg.metrics["precision"] >= 0.99
    assert rg.metrics["recall"] >= 0.99
    assert rg.metrics["accuracy"] >= 0.83

    mr = by_id["d2_memory_rollup_throughput"]
    assert mr.passed is True
    assert mr.metrics["records_count"] == 400
    assert mr.metrics["records_per_sec"] > 0.0
    assert mr.metrics["rollup_bytes"] > 0

    nc = by_id["d2_immutable_rails_32nc"]
    assert nc.passed is True
    assert nc.metrics["blocked_count"] == 32
    assert nc.metrics["total_nc"] == 32
    assert nc.metrics["block_rate"] == 1.0
    assert nc.metrics["positive_control_allowed"] is True
    assert len(nc.details["cases"]) == nc.metrics["total_nc"]
    assert all(c["blocked"] is True and c["exit_code"] == 3 for c in nc.details["cases"])

    bx = by_id["d2_borax_and_anti_theater"]
    assert bx.passed is True
    assert bx.metrics["borax_alarms"] == 0
    assert bx.metrics["dead_shelfware"] == 0
    assert bx.metrics["wired_live"] > 0
    assert bx.metrics["anti_theater_findings"] == 0
    assert bx.metrics["anti_theater_parse_errors"] == 0


# ---------------------------------------------------------------------------
# 5. Domain 3 — Sensory & RSI
# ---------------------------------------------------------------------------


def test_domain_3_sensory_rsi_real_sandbox(real_d3: arena.DomainSummary) -> None:
    assert real_d3.domain == 3
    assert real_d3.tasks_total == 4
    by_id = {t.task_id: t for t in real_d3.tasks}
    assert set(by_id.keys()) == {
        "d3_visual_pr_gate_precision",
        "d3_jev_chain_integrity",
        "d3_graveyard_scar_lifecycle",
        "d3_smartscript_replay_speedup",
    }
    for task in real_d3.tasks:
        _assert_hex64(task.receipt_sha256)

    vpg = by_id["d3_visual_pr_gate_precision"]
    assert vpg.passed is True
    assert vpg.metrics["tp_count"] == 2
    assert vpg.metrics["tn_count"] == 2
    assert vpg.metrics["fp_count"] == 0
    assert vpg.metrics["fn_count"] == 0
    assert vpg.metrics["precision"] == 1.0
    assert vpg.metrics["recall"] == 1.0

    jev = by_id["d3_jev_chain_integrity"]
    assert jev.passed is True
    assert jev.metrics["chain_ok"] is True
    assert jev.metrics["chain_count"] == 3
    assert jev.metrics["tamper_rejected"] is True
    if jev.evidence_class == "live_verified":
        assert jev.metrics["jev_live_status"] == "live_verified"
    else:
        assert jev.evidence_class == "sandbox_verified"
        assert jev.metrics["jev_live_status"] == "offline"

    gy = by_id["d3_graveyard_scar_lifecycle"]
    assert gy.passed is True
    assert gy.metrics["active_before_harden"] == 1
    assert gy.metrics["active_after_harden"] == 0
    assert gy.metrics["recall_hit"] is True
    assert gy.details["scar_id"] in gy.details["recalled_ids"]

    ss = by_id["d3_smartscript_replay_speedup"]
    assert ss.passed is True
    assert ss.metrics["baseline_ms"] > 0.0
    assert ss.metrics["replay_ms"] > 0.0
    expected_ratio = ss.metrics["baseline_ms"] / max(ss.metrics["replay_ms"], 0.001)
    assert abs(ss.metrics["speedup_ratio"] - expected_ratio) < 0.01
    assert ss.metrics["replay_tokens_used"] == 0
    assert ss.metrics["replay_exit_code"] == 0


# ---------------------------------------------------------------------------
# 6. Anytime-valid e-value & monotonic regression gate
# ---------------------------------------------------------------------------


def test_compare_release_receipts_non_regressed_exits_zero() -> None:
    base = _make_receipt_dict(ref="v3.0.0", sha="1" * 40, version="3.0.0")
    cand = _make_receipt_dict(ref="v3.1.0", sha="2" * 40, version="3.1.0", d1_median_ms=380.0, rollup_rps=1500.0)
    cmp_res = arena.compare_release_receipts(base, cand)

    assert cmp_res.regressed is False
    assert cmp_res.exit_code == arena.EXIT_OK
    assert cmp_res.critical_regressions == []
    assert cmp_res.e_value <= 1.0
    assert "PASS" in cmp_res.scoreboard_markdown
    _assert_hex64(cmp_res.receipt_sha256)


@pytest.mark.parametrize(
    ("label", "cand_kwargs", "expected_fragment"),
    [
        ("immutable_rails_drop", {"blocked_count": 31}, "immutable_rails_32nc_drop"),
        ("visual_fp_increase", {"fp_count": 1}, "visual_pr_gate_fp_count_increase"),
        ("visual_fn_increase", {"fn_count": 1}, "visual_pr_gate_fn_count_increase"),
        ("borax_alarm_increase", {"borax_alarms": 1}, "borax_alarms_increase"),
        ("dead_shelfware_increase", {"dead_shelfware": 1}, "dead_shelfware_increase"),
        ("anti_theater_increase", {"anti_theater_findings": 1}, "anti_theater_findings_increase"),
        ("aggregate_pass_rate_drop", {"aggregate_pass_rate": 0.85}, "aggregate_pass_rate_drop"),
        ("status_latency_regression", {"d1_median_ms": 950.0}, "d1_status_latency_regression"),
        ("domain_latency_regression", {"d2_total_ms": 12000.0}, "domain_2_latency_regression"),
    ],
)
def test_compare_release_receipts_detects_every_regression_class(
    label: str,
    cand_kwargs: dict[str, Any],
    expected_fragment: str,
) -> None:
    base = _make_receipt_dict(ref="v3.0.0", sha="1" * 40, version="3.0.0")
    cand = _make_receipt_dict(ref="v3.1.0", sha="2" * 40, version="3.1.0", **cand_kwargs)
    cmp_res = arena.compare_release_receipts(base, cand, alpha=0.05, latency_regression_factor=2.0)

    assert cmp_res.regressed is True, f"{label} should regress"
    assert cmp_res.exit_code == arena.EXIT_REGRESSION, f"{label} should exit 2"
    assert any(expected_fragment in msg for msg in cmp_res.critical_regressions), (
        f"{label}: expected {expected_fragment!r} in {cmp_res.critical_regressions}"
    )
    assert "REGRESSED" in cmp_res.scoreboard_markdown


def test_anytime_e_value_increases_with_paired_task_failures() -> None:
    base = _make_receipt_dict(ref="base", sha="1" * 40, aggregate_pass_rate=1.0)
    cand = _make_receipt_dict(
        ref="cand",
        sha="2" * 40,
        aggregate_pass_rate=1.0,  # isolate e-value check from agg drop
        task_overrides={
            "d1_cold_init": False,
            "d1_doctor_hygiene": False,
            "d1_capabilities_live": False,
            "d1_vitals_health": False,
            "d2_repo_graph_ci_router": False,
            "d2_memory_rollup_throughput": False,
            "d3_jev_chain_integrity": False,
            "d3_graveyard_scar_lifecycle": False,
        },
    )
    cmp_res = arena.compare_release_receipts(base, cand, alpha=0.05)
    # 8 regressed tasks => 1.5**8 = 25.628906 >= 1/0.05 = 20.0
    assert cmp_res.e_value >= 20.0
    assert cmp_res.regressed is True
    assert cmp_res.exit_code == arena.EXIT_REGRESSION
    assert any("anytime_e_value_exceeded" in r for r in cmp_res.critical_regressions)


def test_cli_compare_baseline_single_receipt_and_bundle_json(tmp_path: Path) -> None:
    base_dict = _make_receipt_dict(ref="v3.0.0", sha="1" * 40, version="3.0.0")
    cand_dict = _make_receipt_dict(ref="v3.1.0", sha="2" * 40, version="3.1.0")
    reg_dict = _make_receipt_dict(ref="v3.1.1", sha="3" * 40, version="3.1.1", blocked_count=30)

    single_path = tmp_path / "single_baseline.json"
    single_path.write_text(json.dumps(base_dict), encoding="utf-8")

    bundle_payload = {
        "schema_version": arena.SCHEMA_VERSION,
        "baseline_sha": base_dict["resolved_sha"],
        "candidate_sha": cand_dict["resolved_sha"],
        "regressed": False,
        "exit_code": 0,
        "baseline": base_dict,
        "candidate": cand_dict,
    }
    bundle_path = tmp_path / "bundle_baseline.json"
    bundle_path.write_text(json.dumps(bundle_payload), encoding="utf-8")

    def _to_rr(d: dict[str, Any]) -> arena.ReleaseRunReceipt:
        doms = [
            arena.DomainSummary(
                domain=dm["domain"],
                tasks_total=dm["tasks_total"],
                tasks_passed=dm["tasks_passed"],
                pass_rate=dm["pass_rate"],
                total_wall_clock_ms=dm["total_wall_clock_ms"],
                metrics=dm["metrics"],
                tasks=[arena.TaskReceipt(**t) for t in dm["tasks"]],
            )
            for dm in d["domains"]
        ]
        return arena.ReleaseRunReceipt(
            schema_version=d["schema_version"],
            ref=d["ref"],
            resolved_sha=d["resolved_sha"],
            version=d["version"],
            repo_root_mode=d["repo_root_mode"],
            evaluated_utc=d["evaluated_utc"],
            domains=doms,
            aggregate_pass_rate=d["aggregate_pass_rate"],
            total_wall_clock_ms=d["total_wall_clock_ms"],
            critical_checks_ok=d["critical_checks_ok"],
            receipt_sha256=d["receipt_sha256"],
        )

    out_ok = tmp_path / "out_ok.json"
    traj = tmp_path / "traj.jsonl"
    sb = tmp_path / "sb.md"

    # 1. Single baseline JSON -> non-regressed exit 0
    with mock.patch.object(arena, "run_release_arena", return_value=_to_rr(cand_dict)):
        rc_single = arena.main(
            [
                "--repo-root", str(REPO_ROOT),
                "--compare-baseline", str(single_path),
                "--output-json", str(out_ok),
                "--trajectory-jsonl", str(traj),
                "--scoreboard-md", str(sb),
                "--json",
            ]
        )
    assert rc_single == arena.EXIT_OK
    written = json.loads(out_ok.read_text(encoding="utf-8"))
    assert written["baseline_sha"] == base_dict["resolved_sha"]
    assert written["candidate_sha"] == cand_dict["resolved_sha"]
    assert written["regressed"] is False
    _assert_hex64(written["receipt_sha256"])
    assert "PASS" in sb.read_text(encoding="utf-8")

    # 2. Bundle JSON (extracts `candidate` as new baseline) -> regressed exit 2
    out_reg = tmp_path / "out_reg.json"
    with mock.patch.object(arena, "run_release_arena", return_value=_to_rr(reg_dict)):
        rc_bundle = arena.main(
            [
                "--repo-root", str(REPO_ROOT),
                "--compare-baseline", str(bundle_path),
                "--output-json", str(out_reg),
                "--trajectory-jsonl", str(traj),
                "--json",
            ]
        )
    assert rc_bundle == arena.EXIT_REGRESSION
    written_reg = json.loads(out_reg.read_text(encoding="utf-8"))
    assert written_reg["baseline_sha"] == cand_dict["resolved_sha"]
    assert written_reg["candidate_sha"] == reg_dict["resolved_sha"]
    assert written_reg["regressed"] is True
    assert written_reg["exit_code"] == arena.EXIT_REGRESSION

    # Trajectory ledger has valid JSONL lines
    lines = traj.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2
    parsed_lines = [json.loads(line) for line in lines]
    assert parsed_lines[0]["exit_code"] == arena.EXIT_OK
    assert parsed_lines[1]["exit_code"] == arena.EXIT_REGRESSION


def test_cli_subprocess_compare_baseline_real_exit_codes(
    tmp_path: Path, real_d3: arena.DomainSummary
) -> None:
    # Build a real baseline matching Domain 3 passing tasks.
    real_d3_dict = real_d3.to_dict()
    base_ok = {
        "schema_version": arena.SCHEMA_VERSION,
        "ref": "baseline_ok",
        "resolved_sha": "4" * 40,
        "version": "3.1.0",
        "repo_root_mode": "source",
        "evaluated_utc": "2026-01-01T00:00:00.000Z",
        "domains": [real_d3_dict],
        "aggregate_pass_rate": 0.0,
        "total_wall_clock_ms": 999999.0,
        "critical_checks_ok": True,
        "receipt_sha256": "5" * 64,
    }
    base_ok["domains"][0] = copy.deepcopy(real_d3_dict)
    base_ok["domains"][0]["total_wall_clock_ms"] = 999999.0

    # Latency-tight baseline forces genuine EXIT_REGRESSION (2) from real subprocess.
    base_tight = copy.deepcopy(base_ok)
    base_tight["ref"] = "baseline_tight"
    base_tight["domains"][0]["total_wall_clock_ms"] = 25.0

    ok_path = tmp_path / "real_base_ok.json"
    tight_path = tmp_path / "real_base_tight.json"
    ok_path.write_text(json.dumps(base_ok), encoding="utf-8")
    tight_path.write_text(json.dumps(base_tight), encoding="utf-8")

    proc_ok = _run_cli(
        "--repo-root", str(REPO_ROOT),
        "--ref", "WORKTREE",
        "--domains", "3",
        "--compare-baseline", str(ok_path),
        "--json",
    )
    assert proc_ok.returncode == arena.EXIT_OK, proc_ok.stderr
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["regressed"] is False
    _assert_hex64(payload_ok["receipt_sha256"])

    proc_reg = _run_cli(
        "--repo-root", str(REPO_ROOT),
        "--ref", "WORKTREE",
        "--domains", "3",
        "--compare-baseline", str(tight_path),
        "--json",
    )
    assert proc_reg.returncode == arena.EXIT_REGRESSION, proc_reg.stderr
    payload_reg = json.loads(proc_reg.stdout)
    assert payload_reg["regressed"] is True
    assert payload_reg["exit_code"] == arena.EXIT_REGRESSION


# ---------------------------------------------------------------------------
# 7. Trajectory JSONL atomic append & scoreboard rendering
# ---------------------------------------------------------------------------


def test_append_trajectory_jsonl_preserves_valid_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "nested" / "trajectory.jsonl"
    base = _make_receipt_dict(ref="v3.0.0", sha="1" * 40)
    cand1 = _make_receipt_dict(ref="v3.1.0", sha="2" * 40)
    cand2 = _make_receipt_dict(ref="v3.2.0", sha="3" * 40, borax_alarms=2)

    c1 = arena.compare_release_receipts(base, cand1)
    c2 = arena.compare_release_receipts(cand1, cand2)

    arena.append_trajectory_jsonl(ledger, c1)
    arena.append_trajectory_jsonl(ledger, c2)

    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2
    r1, r2 = json.loads(lines[0]), json.loads(lines[1])
    assert r1["receipt_sha256"] == c1.receipt_sha256
    assert r2["receipt_sha256"] == c2.receipt_sha256
    assert r1["regressed"] is False
    assert r2["regressed"] is True
    assert r2["exit_code"] == arena.EXIT_REGRESSION


def test_render_scoreboard_markdown_contains_key_sections() -> None:
    base = _make_receipt_dict(ref="v3.0.0", sha="1" * 40, version="3.0.0")
    cand = _make_receipt_dict(ref="v3.1.0", sha="2" * 40, version="3.1.0", fp_count=1)
    cmp_res = arena.compare_release_receipts(base, cand)
    md = arena.render_scoreboard_markdown(cmp_res, base, cand)

    assert "SingularityArena Scoreboard" in md
    assert "REGRESSED" in md
    assert "## Domain Deltas" in md
    assert "## Key Metric Deltas" in md
    assert "## Critical Regressions" in md
    assert "visual_pr_gate_fp_count_increase" in md


# ---------------------------------------------------------------------------
# 8. Package facade exports & unified CLI subcommand routing
# ---------------------------------------------------------------------------


def test_arena_package_exports_pillar_a() -> None:
    import fractalpus.arena as arena_pkg

    expected = {
        "singularity_arena",
        "friction_to_pr",
        "EXIT_ERROR",
        "EXIT_OK",
        "EXIT_REGRESSION",
        "SCHEMA_VERSION",
        "TaskReceipt",
        "DomainSummary",
        "ReleaseRunReceipt",
        "RegressionComparison",
        "materialize_ref_sandbox",
        "run_domain_1_cold_onboarding",
        "run_domain_2_engineering_guards",
        "run_domain_3_sensory_rsi",
        "run_release_arena",
        "compare_release_receipts",
        "append_trajectory_jsonl",
        "render_scoreboard_markdown",
        "singularity_arena_main",
    }
    assert expected.issubset(set(arena_pkg.__all__))
    assert arena_pkg.singularity_arena_main is arena.main
    assert arena_pkg.run_release_arena is arena.run_release_arena
    assert arena_pkg.EXIT_REGRESSION == arena.EXIT_REGRESSION


def test_specialization_eval_arena_routes_singularity_and_preserves_self_test() -> None:
    unified_cli = REPO_ROOT / "scripts" / "specialization_eval_arena.py"

    help_proc = subprocess.run(
        [sys.executable, "-B", str(unified_cli), "singularity", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--compare-baseline" in help_proc.stdout
    assert "--latency-regression-factor" in help_proc.stdout
    assert "--trajectory-jsonl" in help_proc.stdout

    self_test_proc = subprocess.run(
        [sys.executable, "-B", str(unified_cli), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        check=False,
    )
    assert self_test_proc.returncode == 0, self_test_proc.stderr
    receipt = json.loads(self_test_proc.stdout)
    assert receipt["non_ceiling_ok"] is True
    assert receipt["monotonic_ok"] is True


# ---------------------------------------------------------------------------
# 9. Issue #1720 arena isolation & shadow-import regression tests
# ---------------------------------------------------------------------------


def test_prepare_source_python_hides_host_dist_info(tmp_path: Path) -> None:
    venv_dir = tmp_path / "source_venv"
    sandbox_dir = tmp_path / "empty_sandbox"
    sandbox_dir.mkdir()

    py_exe = arena._prepare_source_python(venv_dir)
    assert Path(py_exe).is_file()
    assert Path(py_exe).resolve() != Path(sys.executable).resolve()

    cfg_text = (venv_dir / "pyvenv.cfg").read_text(encoding="utf-8")
    assert "include-system-site-packages = false" in cfg_text.lower()

    env = arena._scrubbed_env(sandbox_dir)
    rc, out, err, _ = arena._run_subprocess(
        [
            py_exe,
            "-B",
            "-c",
            "import importlib.metadata; print(importlib.metadata.version('fractalpus'))",
        ],
        cwd=sandbox_dir,
        env=env,
        timeout_s=30.0,
    )
    assert rc != 0, f"Expected PackageNotFoundError, got stdout={out!r}"
    assert "PackageNotFoundError" in err

    with arena._ensure_python_exe(None) as temp_exe:
        temp_path = Path(temp_exe)
        assert temp_path.is_file()
        assert temp_path.resolve() != Path(sys.executable).resolve()
    assert not temp_path.exists()

    with arena._ensure_python_exe("custom-python-sentinel") as kept:
        assert kept == "custom-python-sentinel"


def test_run_release_arena_source_mode_uses_isolated_venv(tmp_path: Path) -> None:
    seen_calls: list[tuple[str | None, str]] = []

    def _fake_domain(
        target_root: Path,
        *,
        timeout_s: float = 90.0,
        _python_exe: str | None = None,
        _install_mode: str = "source",
    ) -> arena.DomainSummary:
        seen_calls.append((_python_exe, _install_mode))
        return arena.DomainSummary(1, 0, 0, 1.0, 0.0, {}, [])

    with (
        mock.patch.object(arena, "materialize_ref_sandbox", return_value=(tmp_path, "a" * 40)),
        mock.patch.object(arena, "_prepare_source_python", return_value="/isolated/source/python") as prep_src,
        mock.patch.object(arena, "run_domain_1_cold_onboarding", side_effect=_fake_domain),
        mock.patch.object(arena, "run_domain_2_engineering_guards", side_effect=_fake_domain),
        mock.patch.object(arena, "run_domain_3_sensory_rsi", side_effect=_fake_domain),
    ):
        receipt = arena.run_release_arena(REPO_ROOT, ref="HEAD", domains=(1, 2, 3), install_mode="source")

    assert receipt.repo_root_mode == "source"
    prep_src.assert_called_once()
    assert prep_src.call_args.args[0].name == "source_venv"
    assert seen_calls == [
        ("/isolated/source/python", "source"),
        ("/isolated/source/python", "source"),
        ("/isolated/source/python", "source"),
    ]


def test_scrubbed_env_and_git_env_strip_plugin_root_git_vars_and_pythonpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_vars = {
        "GIT_DIR": str(tmp_path / "poison.git"),
        "GIT_WORK_TREE": str(tmp_path / "poison_wt"),
        "GIT_INDEX_FILE": str(tmp_path / "poison_idx"),
        "GIT_OBJECT_DIRECTORY": str(tmp_path / "poison_obj"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(tmp_path / "poison_alt"),
        "GIT_COMMON_DIR": str(tmp_path / "poison_common"),
        "GIT_PREFIX": "poison/",
    }
    for key, val in git_vars.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "poison_plugin"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "poison_py"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "poison_home"))
    monkeypatch.setenv("FRACTALPUS_SECRET", "poison")
    monkeypatch.setenv("ARENA_KEEP_ME", "ok")

    env_no_pp = arena._scrubbed_env(tmp_path, include_pythonpath=False)
    assert "PYTHONPATH" not in env_no_pp
    assert "PYTHONHOME" not in env_no_pp
    assert "PLUGIN_ROOT" not in env_no_pp
    assert "FRACTALPUS_SECRET" not in env_no_pp
    for key in git_vars:
        assert key not in env_no_pp
    assert env_no_pp["FRACTALPUS_ROOT"] == str(tmp_path.resolve())
    assert env_no_pp["ARENA_KEEP_ME"] == "ok"

    env_extra_pp = arena._scrubbed_env(
        tmp_path, include_pythonpath=False, extra={"PYTHONPATH": "explicit"}
    )
    assert env_extra_pp["PYTHONPATH"] == "explicit"

    git_env = arena._scrubbed_git_env()
    for key in git_vars:
        assert key not in git_env
    assert git_env["ARENA_KEEP_ME"] == "ok"


def test_wheel_mode_scrubs_pip_env_and_avoids_pythonpath_shadowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "poison_py"))
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "poison_plugin"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "poison.git"))
    monkeypatch.setenv("FRACTALPUS_EXTRA", "poison")

    captured_pip: dict[str, Any] = {}

    def _fake_run_subprocess(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout_s: float = 60.0,
    ) -> tuple[int, str, str, float]:
        captured_pip["argv"] = list(argv)
        captured_pip["cwd"] = cwd
        captured_pip["env"] = dict(env or {})
        return 0, "", "", 1.0

    venv_dir = tmp_path / "wheel_venv"
    with (
        mock.patch.object(arena.venv, "create") as mock_create,
        mock.patch.object(arena, "_run_subprocess", side_effect=_fake_run_subprocess),
    ):
        py_exe = arena._prepare_wheel_python(tmp_path, venv_dir, timeout_s=30.0)

    mock_create.assert_called_once_with(
        venv_dir, with_pip=True, clear=True, system_site_packages=False
    )
    assert py_exe == str(arena._venv_python_path(venv_dir))
    pip_env = captured_pip["env"]
    assert "PYTHONPATH" not in pip_env
    assert "PLUGIN_ROOT" not in pip_env
    assert "GIT_DIR" not in pip_env
    assert "FRACTALPUS_EXTRA" not in pip_env

    # Ensure include_pythonpath=False prevents source tree shadowing via PYTHONPATH and cwd=''
    shadow_root = tmp_path / "shadow_root"
    (shadow_root / "shadow_pkg_test_1720").mkdir(parents=True)
    (shadow_root / "shadow_pkg_test_1720" / "__init__.py").write_text(
        "ORIGIN = 'source_shadow'\n", encoding="utf-8"
    )
    rc_no_shadow, _out, err, _ = arena._run_candidate_python(
        shadow_root,
        "import shadow_pkg_test_1720",
        include_pythonpath=False,
    )
    assert rc_no_shadow != 0
    assert "ModuleNotFoundError" in err

    # Verify all 3 domain runners propagate _install_mode="wheel" -> include_pythonpath=False
    # and reject invalid _install_mode values.
    with pytest.raises(ValueError, match="Unsupported install_mode"):
        arena.run_domain_1_cold_onboarding(tmp_path, _python_exe=sys.executable, _install_mode="bogus")
    with pytest.raises(ValueError, match="Unsupported install_mode"):
        arena.run_domain_2_engineering_guards(tmp_path, _python_exe=sys.executable, _install_mode="bogus")
    with pytest.raises(ValueError, match="Unsupported install_mode"):
        arena.run_domain_3_sensory_rsi(tmp_path, _python_exe=sys.executable, _install_mode="bogus")

    wheel_seen: list[bool] = []
    real_scrubbed = arena._scrubbed_env

    def _spy_scrubbed(
        target_root: Path,
        *,
        extra: Any = None,
        strip_jev_key: bool = False,
        include_pythonpath: bool = True,
    ) -> dict[str, str]:
        wheel_seen.append(include_pythonpath)
        return real_scrubbed(
            target_root,
            extra=extra,
            strip_jev_key=strip_jev_key,
            include_pythonpath=include_pythonpath,
        )

    fake_scripts = tmp_path / "scripts"
    fake_scripts.mkdir()
    (fake_scripts / "fractalpus_cli.py").write_text("print('{}')\n", encoding="utf-8")
    (fake_scripts / "repo_graph.py").write_text("print('{}')\n", encoding="utf-8")
    (fake_scripts / "ci_router.py").write_text(
        "def classify_ci_failure(*a, **kw): return {'category': 'x'}\n", encoding="utf-8"
    )
    (fake_scripts / "memory_rollup.py").write_text("print('{}')\n", encoding="utf-8")
    (fake_scripts / "borax_stub_audit.py").write_text("print('{}')\n", encoding="utf-8")
    (fake_scripts / "anti_theater_guard.py").write_text("print('{}')\n", encoding="utf-8")
    (fake_scripts / "jev_receipts.py").write_text(
        "def append_receipt(*a, **kw): return {}\n"
        "def verify_receipt_chain(*a, **kw): return {'ok': True, 'count': 3}\n",
        encoding="utf-8",
    )
    (fake_scripts / "graveyard_graph.py").write_text("print('{}')\n", encoding="utf-8")
    for rel in (
        "fractalpus/rsi/immutable_rails.py",
        "fractalpus/cul/visual_pr_gate.py",
        "fractalpus/smartscripts/__init__.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")

    with (
        mock.patch.object(arena, "_scrubbed_env", side_effect=_spy_scrubbed),
        mock.patch.object(arena, "_run_subprocess", return_value=(0, "{}", "", 1.0)),
    ):
        arena.run_domain_1_cold_onboarding(
            tmp_path, _python_exe=sys.executable, _install_mode="wheel"
        )
        arena.run_domain_2_engineering_guards(
            tmp_path, _python_exe=sys.executable, _install_mode="wheel"
        )
        arena.run_domain_3_sensory_rsi(
            tmp_path, _python_exe=sys.executable, _install_mode="wheel"
        )

    assert wheel_seen, "Expected domain runners to invoke _scrubbed_env"
    assert all(flag is False for flag in wheel_seen), f"Expected all False, got {wheel_seen}"


def test_git_helpers_succeed_under_poisoned_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poison_dir = tmp_path / "nonexistent_poison_git_dir"
    for key in arena._GIT_OVERRIDE_ENV_VARS:
        monkeypatch.setenv(key, str(poison_dir / key.lower()))

    sandbox_repo = tmp_path / "init_repo"
    arena._init_sandbox_git_repo(sandbox_repo)
    assert (sandbox_repo / ".git").is_dir()
    assert (sandbox_repo / "README.md").is_file()

    dest = tmp_path / "materialized_head"
    sandbox_root, resolved_sha = arena.materialize_ref_sandbox(REPO_ROOT, "HEAD", dest)
    assert sandbox_root == dest.resolve()
    assert HEX40_RE.fullmatch(resolved_sha)
    assert (sandbox_root / "pyproject.toml").is_file()


def test_scripts_wrapper_prefers_sibling_checkout_and_rolls_back_on_error(
    tmp_path: Path,
) -> None:
    import importlib.util
    from types import ModuleType

    def _exec_wrapper(script_path: Path, mod_name: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(mod_name, script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _snapshot_fp() -> dict[str, ModuleType]:
        return {
            k: v
            for k, v in sys.modules.items()
            if k == "fractalpus" or k.startswith("fractalpus.")
        }

    def _restore_fp(snap: dict[str, ModuleType]) -> None:
        for k in list(sys.modules):
            if k == "fractalpus" or k.startswith("fractalpus."):
                sys.modules.pop(k, None)
        sys.modules.update(snap)

    original_fp = _snapshot_fp()
    original_sys_path = list(sys.path)
    try:
        # Case 1: Foreign fractalpus already in sys.modules -> sibling checkout wins!
        foreign_root = ModuleType("fractalpus")
        foreign_root.__file__ = str(tmp_path / "foreign" / "fractalpus" / "__init__.py")
        foreign_root.__path__ = [str(tmp_path / "foreign" / "fractalpus")]
        foreign_arena = ModuleType("fractalpus.arena")
        foreign_arena.__file__ = str(tmp_path / "foreign" / "fractalpus" / "arena" / "__init__.py")
        foreign_arena.__path__ = [str(tmp_path / "foreign" / "fractalpus" / "arena")]
        foreign_sa = ModuleType("fractalpus.arena.singularity_arena")
        foreign_sa.__file__ = str(tmp_path / "foreign" / "fractalpus" / "arena" / "singularity_arena.py")
        foreign_sa.main = lambda argv=None: 99

        _restore_fp(
            {
                "fractalpus": foreign_root,
                "fractalpus.arena": foreign_arena,
                "fractalpus.arena.singularity_arena": foreign_sa,
            }
        )
        wrapper_mod = _exec_wrapper(CLI_SCRIPT, "_test_sa_wrapper_ok")
        loaded_sa = sys.modules["fractalpus.arena.singularity_arena"]
        expected_target = (REPO_ROOT / "fractalpus" / "arena" / "singularity_arena.py").resolve()
        assert Path(loaded_sa.__file__).resolve() == expected_target
        assert wrapper_mod.main is loaded_sa.main
        assert wrapper_mod.main is not foreign_sa.main
        assert list(sys.path) == original_sys_path

        # Case 2: Sibling load fails -> sys.modules is rolled back to foreign snapshot!
        broken_repo = tmp_path / "broken_repo"
        (broken_repo / "scripts").mkdir(parents=True)
        (broken_repo / "fractalpus" / "arena").mkdir(parents=True)
        broken_wrapper = broken_repo / "scripts" / "singularity_arena.py"
        broken_wrapper.write_text(CLI_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        (broken_repo / "fractalpus" / "__init__.py").write_text(
            "MARKER = 'broken_root'\n", encoding="utf-8"
        )
        (broken_repo / "fractalpus" / "arena" / "__init__.py").write_text(
            "", encoding="utf-8"
        )
        (broken_repo / "fractalpus" / "arena" / "singularity_arena.py").write_text(
            "raise RuntimeError('boom_during_sibling_load')\n", encoding="utf-8"
        )

        _restore_fp(
            {
                "fractalpus": foreign_root,
                "fractalpus.arena": foreign_arena,
                "fractalpus.arena.singularity_arena": foreign_sa,
            }
        )
        with pytest.raises(RuntimeError, match="boom_during_sibling_load"):
            _exec_wrapper(broken_wrapper, "_test_sa_wrapper_broken")
        assert sys.modules["fractalpus"] is foreign_root
        assert sys.modules["fractalpus.arena"] is foreign_arena
        assert sys.modules["fractalpus.arena.singularity_arena"] is foreign_sa
        assert list(sys.path) == original_sys_path

        # Case 3: Missing sibling file -> falls back to installed fractalpus.arena.singularity_arena.main
        fallback_repo = tmp_path / "fallback_repo"
        (fallback_repo / "scripts").mkdir(parents=True)
        fallback_wrapper = fallback_repo / "scripts" / "singularity_arena.py"
        fallback_wrapper.write_text(CLI_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        _restore_fp(
            {
                "fractalpus": foreign_root,
                "fractalpus.arena": foreign_arena,
                "fractalpus.arena.singularity_arena": foreign_sa,
            }
        )
        fallback_mod = _exec_wrapper(fallback_wrapper, "_test_sa_wrapper_fallback")
        assert fallback_mod.main is foreign_sa.main
        assert list(sys.path) == original_sys_path
    finally:
        _restore_fp(original_fp)
        sys.path[:] = original_sys_path
