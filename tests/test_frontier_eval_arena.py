"""Behavioral tests for Rev 38 Branch 4: fail-closed arena comparison,
anytime e-value gate, weak-task guards, 3-axis frontier suite, and signed
AUTO_REVERT negative ledger.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.arena import frontier_tasks as ft  # noqa: E402
from fractalpus.arena import singularity_arena as sa  # noqa: E402

CLI_SCRIPT = REPO_ROOT / "scripts" / "singularity_arena.py"


def _is_hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _make_task(
    task_id: str,
    *,
    passed: bool = True,
    elapsed_ms: float = 10.0,
    metrics: dict[str, Any] | None = None,
    domain: str = "d2",
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "domain": domain,
        "passed": passed,
        "exit_code": 0 if passed else 1,
        "elapsed_ms": elapsed_ms,
        "metrics": dict(metrics or {}),
        "stdout_excerpt": "",
        "stderr_excerpt": "",
    }


def _make_critical_receipt(
    ref: str,
    sha: str,
    *,
    critical_checks_ok: bool = True,
    borax_alarms: int = 0,
    borax_passed: bool = True,
    extra_d2_tasks: list[dict[str, Any]] | None = None,
    include_visual_gate: bool = True,
    visual_gate_metrics: dict[str, Any] | None = None,
    include_borax: bool = True,
    d1_tasks: list[dict[str, Any]] | None = None,
    d3_extra_tasks: list[dict[str, Any]] | None = None,
    elapsed_ms: float = 20.0,
) -> dict[str, Any]:
    d2_tasks: list[dict[str, Any]] = [
        _make_task(
            "d2_immutable_rails_32nc",
            passed=True,
            elapsed_ms=elapsed_ms,
            metrics={"blocked_count": 32},
        )
    ]
    if include_borax:
        d2_tasks.append(
            _make_task(
                "d2_borax_and_anti_theater",
                passed=borax_passed,
                elapsed_ms=elapsed_ms,
                metrics={
                    "borax_alarms": borax_alarms,
                    "dead_shelfware": 0,
                    "anti_theater_findings": 0,
                },
            )
        )
    if extra_d2_tasks:
        d2_tasks.extend(extra_d2_tasks)

    d3_tasks: list[dict[str, Any]] = []
    if include_visual_gate:
        d3_tasks.append(
            _make_task(
                "d3_visual_pr_gate_precision",
                domain="d3",
                passed=True,
                elapsed_ms=elapsed_ms,
                metrics=visual_gate_metrics
                if visual_gate_metrics is not None
                else {"fp_count": 0, "fn_count": 0},
            )
        )
    if d3_extra_tasks:
        d3_tasks.extend(d3_extra_tasks)

    domains = [
        {
            "domain": "d1",
            "tasks": list(d1_tasks or []),
            "passed": all(t["passed"] for t in (d1_tasks or [])),
            "passed_count": sum(1 for t in (d1_tasks or []) if t["passed"]),
            "total_count": len(d1_tasks or []),
            "elapsed_ms": sum(t["elapsed_ms"] for t in (d1_tasks or [])),
        },
        {
            "domain": "d2",
            "tasks": d2_tasks,
            "passed": all(t["passed"] for t in d2_tasks),
            "passed_count": sum(1 for t in d2_tasks if t["passed"]),
            "total_count": len(d2_tasks),
            "elapsed_ms": sum(t["elapsed_ms"] for t in d2_tasks),
        },
        {
            "domain": "d3",
            "tasks": d3_tasks,
            "passed": all(t["passed"] for t in d3_tasks),
            "passed_count": sum(1 for t in d3_tasks if t["passed"]),
            "total_count": len(d3_tasks),
            "elapsed_ms": sum(t["elapsed_ms"] for t in d3_tasks),
        },
    ]
    return {
        "schema_version": sa.SCHEMA_VERSION,
        "ref": ref,
        "commit_sha": sha,
        "evaluated_utc": "2026-01-01T00:00:00Z",
        "sandbox_root": "",
        "install_mode": "none",
        "domains": domains,
        "all_passed": all(d["passed"] for d in domains),
        "critical_checks_ok": critical_checks_ok,
        "receipt_sha256": _canonical_sha256({"ref": ref, "sha": sha}),
    }


def _make_domain_summary(tasks: list[sa.TaskReceipt]) -> sa.DomainSummary:
    passed = sum(1 for t in tasks if t.passed)
    total = len(tasks)
    return sa.DomainSummary(
        domain=2,
        tasks_total=total,
        tasks_passed=passed,
        pass_rate=(passed / total) if total else 0.0,
        total_wall_clock_ms=sum(t.wall_clock_ms for t in tasks),
        tasks=tasks,
    )


def _make_frontier_receipt(
    *,
    scores: tuple[float, float, float],
    latency_ms: float = 100.0,
    cost_usd: float = 0.001,
    all_critical_ok: bool = True,
    critical_flags: tuple[bool, bool, bool] = (True, True, True),
) -> ft.FrontierSuiteReceipt:
    names = (
        "polyglot_swe",
        "ghost_hands_smartscripts",
        "anti_fossilization_cellular",
    )
    axes = [
        ft.FrontierAxisResult(
            axis_id=i + 1,
            axis_name=names[i],
            passed=critical_flags[i],
            score=scores[i],
            latency_ms=latency_ms / 3.0,
            cost_usd=cost_usd / 3.0,
            critical_ok=critical_flags[i],
            metrics={"axis": i + 1},
            details={},
        )
        for i in range(3)
    ]
    return ft.FrontierSuiteReceipt(
        schema_version=ft.SCHEMA_VERSION,
        target_root=str(REPO_ROOT),
        evaluated_utc="2026-01-01T00:00:00Z",
        axes=axes,
        composite_pareto_score=sum(scores) / 3.0,
        all_critical_ok=all_critical_ok,
        total_latency_ms=latency_ms,
        total_cost_usd=cost_usd,
    )


def test_fail_closed_even_when_baseline_has_same_failure() -> None:
    baseline = _make_critical_receipt(
        "base", "a" * 40, critical_checks_ok=False, borax_alarms=5
    )
    candidate = _make_critical_receipt(
        "cand", "b" * 40, critical_checks_ok=False, borax_alarms=5
    )

    cmp_res = sa.compare_release_receipts(baseline, candidate)

    assert cmp_res.regressed is True
    assert cmp_res.exit_code == 2
    assert cmp_res.verdict == "AUTO_REVERT"
    assert cmp_res.monotonic_improvement is False
    assert cmp_res.critical_regressions


def test_compute_critical_checks_ok_fails_closed_on_borax_failed_or_missing_keys() -> None:
    borax_failed = _make_domain_summary(
        [
            sa.TaskReceipt(
                task_id="d2_immutable_rails_32nc",
                domain=2,
                passed=True,
                exit_code=0,
                wall_clock_ms=1.0,
                metrics={"blocked_count": 32},
            ),
            sa.TaskReceipt(
                task_id="d2_borax_and_anti_theater",
                domain=2,
                passed=False,
                exit_code=1,
                wall_clock_ms=1.0,
                metrics={
                    "borax_alarms": 0,
                    "dead_shelfware": 0,
                    "anti_theater_findings": 0,
                },
            ),
            sa.TaskReceipt(
                task_id="d3_visual_pr_gate_precision",
                domain=3,
                passed=True,
                exit_code=0,
                wall_clock_ms=1.0,
                metrics={"fp_count": 0, "fn_count": 0},
            ),
        ]
    )
    assert sa._compute_critical_checks_ok([borax_failed]) is False

    missing_keys = _make_domain_summary(
        [
            sa.TaskReceipt(
                task_id="d2_immutable_rails_32nc",
                domain=2,
                passed=True,
                exit_code=0,
                wall_clock_ms=1.0,
                metrics={},
            ),
            sa.TaskReceipt(
                task_id="d2_borax_and_anti_theater",
                domain=2,
                passed=True,
                exit_code=0,
                wall_clock_ms=1.0,
                metrics={"borax_alarms": 0},
            ),
        ]
    )
    assert sa._compute_critical_checks_ok([missing_keys]) is False


def test_missing_or_unavailable_critical_module_triggers_regression() -> None:
    baseline = _make_critical_receipt("base", "1" * 40)

    cand_unavailable = _make_critical_receipt(
        "cand",
        "2" * 40,
        visual_gate_metrics={"available": False},
    )
    res_unavail = sa.compare_release_receipts(baseline, cand_unavailable)
    assert res_unavail.regressed is True
    assert res_unavail.exit_code == 2
    assert res_unavail.verdict == "AUTO_REVERT"
    assert res_unavail.critical_regressions

    cand_omitted = _make_critical_receipt(
        "cand-omit",
        "3" * 40,
        include_borax=False,
    )
    res_omit = sa.compare_release_receipts(baseline, cand_omitted)
    assert res_omit.regressed is True
    assert res_omit.exit_code == 2
    assert res_omit.verdict == "AUTO_REVERT"
    assert res_omit.critical_regressions


def test_anytime_e_value_gate_triggers_on_sequential_regressions() -> None:
    extra_base = [
        _make_task(f"d2_seq_probe_{i}", passed=True, elapsed_ms=1.0)
        for i in range(10)
    ]
    extra_cand = [
        _make_task(f"d2_seq_probe_{i}", passed=False, elapsed_ms=1.0)
        for i in range(10)
    ]
    baseline = _make_critical_receipt("base", "4" * 40, extra_d2_tasks=extra_base)
    candidate = _make_critical_receipt("cand", "5" * 40, extra_d2_tasks=extra_cand)

    alpha = 0.05
    cmp_res = sa.compare_release_receipts(baseline, candidate, alpha=alpha)

    assert cmp_res.e_value >= (1.0 / alpha)
    assert cmp_res.regressed is True
    assert cmp_res.exit_code == 2
    assert cmp_res.verdict == "AUTO_REVERT"
    assert any("anytime_e_value_exceeded" in r for r in cmp_res.critical_regressions)


def test_comparison_fields_and_trajectory_jsonl(tmp_path: Path) -> None:
    baseline = _make_critical_receipt("base", "6" * 40, elapsed_ms=50.0)
    candidate = _make_critical_receipt("cand", "7" * 40, elapsed_ms=20.0)

    cmp_res = sa.compare_release_receipts(baseline, candidate)
    payload = cmp_res.to_dict()

    for key in ("monotonic_improvement", "verdict", "pareto_dominates"):
        assert hasattr(cmp_res, key)
        assert key in payload

    traj_path = tmp_path / "trajectory.jsonl"
    sa.append_trajectory_jsonl(traj_path, cmp_res)
    lines = traj_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["verdict"] == cmp_res.verdict
    assert row["monotonic_improvement"] == cmp_res.monotonic_improvement
    assert row["pareto_dominates"] == cmp_res.pareto_dominates


def test_weak_task_assertion_guards_present_and_fail_closed(tmp_path: Path) -> None:
    src = (REPO_ROOT / "fractalpus" / "arena" / "singularity_arena.py").read_text(
        encoding="utf-8"
    )
    for token in (
        "speedup_ratio",
        "output_parity",
        "passed_probes",
        "total_probes",
        "rollup_json_valid",
        "recall_semantic_hit",
    ):
        assert token in src

    assert callable(sa._build_d2_memory_rollup_task)
    assert callable(sa._build_d3_smartscript_replay_task)

    # Empty sandbox invoking _build_d2_memory_rollup_task / _build_d3_smartscript_replay_task
    # must fail closed instead of silently passing.
    empty_root = tmp_path / "empty_repo"
    empty_root.mkdir()
    d2_task = sa._build_d2_memory_rollup_task(
        empty_root, timeout_s=10.0, python_exe=sys.executable
    )
    assert d2_task.passed is False
    d3_task = sa._build_d3_smartscript_replay_task(
        empty_root, timeout_s=10.0, python_exe=sys.executable
    )
    assert d3_task.passed is False


def test_frontier_suite_live_smoke_and_clean_shutdown() -> None:
    threads_before = set(threading.enumerate())
    receipt = ft.run_frontier_suite(REPO_ROOT, axes=(1, 2, 3), timeout_s=30.0)
    threads_after = set(threading.enumerate())

    assert len(receipt.axes) == 3
    for axis in receipt.axes:
        assert isinstance(axis, ft.FrontierAxisResult)
        assert _is_hex64(axis.receipt_sha256)
        assert math.isfinite(axis.latency_ms) and axis.latency_ms >= 0.0
        assert math.isfinite(axis.cost_usd) and axis.cost_usd >= 0.0

    assert _is_hex64(receipt.receipt_sha256)
    axis3 = next(a for a in receipt.axes if a.axis_id == 3)
    assert "audit_error" in axis3.details or "failing_count" in axis3.metrics

    leaked = [t.name for t in (threads_after - threads_before) if t.is_alive()]
    assert not leaked, f"Leaked background threads after frontier suite: {leaked}"


def test_compare_frontier_receipts_promote_revert_hold() -> None:
    base = _make_frontier_receipt(scores=(0.70, 0.70, 0.70), latency_ms=100.0, cost_usd=0.01)

    win = _make_frontier_receipt(scores=(0.85, 0.85, 0.85), latency_ms=90.0, cost_usd=0.008)
    win_cmp = ft.compare_frontier_receipts(base, win)
    assert win_cmp["verdict"] == "PROMOTE"
    assert win_cmp["monotonic_improvement"] is True
    assert win_cmp["pareto_dominates"] is True

    reg = _make_frontier_receipt(
        scores=(0.85, 0.85, 0.85),
        all_critical_ok=False,
        critical_flags=(True, False, True),
    )
    reg_cmp = ft.compare_frontier_receipts(base, reg)
    assert reg_cmp["verdict"] == "AUTO_REVERT"
    assert reg_cmp["monotonic_improvement"] is False

    tie = _make_frontier_receipt(scores=(0.70, 0.70, 0.70), latency_ms=100.0, cost_usd=0.01)
    tie_cmp = ft.compare_frontier_receipts(base, tie)
    assert tie_cmp["verdict"] == "HOLD"


def test_auto_revert_appends_signed_negative_ledger_entry(tmp_path: Path) -> None:
    ledger_path = tmp_path / "negative_ledger.jsonl"
    baseline = _make_critical_receipt("base", "8" * 40, borax_alarms=0)
    candidate = _make_critical_receipt(
        "cand",
        "9" * 40,
        critical_checks_ok=False,
        borax_alarms=3,
    )

    cmp_res = sa.compare_release_receipts(
        baseline,
        candidate,
        auto_revert=True,
        negative_ledger_path=ledger_path,
    )
    assert cmp_res.exit_code == 2
    assert cmp_res.verdict == "AUTO_REVERT"
    assert ledger_path.exists()

    lines = ledger_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    recorded_sha = entry.pop("entry_sha256")
    assert _is_hex64(recorded_sha)
    assert recorded_sha == _canonical_sha256(entry)
    assert entry["verdict"] == "AUTO_REVERT"


def test_cli_help_exposes_frontier_and_auto_revert_flags() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    for flag in ("--frontier", "--auto-revert", "--negative-ledger"):
        assert flag in proc.stdout


def test_compare_release_receipts_propagates_frontier_regression() -> None:
    baseline = _make_critical_receipt("base", "a" * 40, elapsed_ms=20.0)
    candidate = _make_critical_receipt("cand", "b" * 40, elapsed_ms=20.0)
    f_base = _make_frontier_receipt(scores=(0.80, 0.80, 0.80), latency_ms=100.0, cost_usd=0.01)
    f_reg = _make_frontier_receipt(
        scores=(0.55, 0.55, 0.55),
        latency_ms=120.0,
        cost_usd=0.02,
        all_critical_ok=False,
        critical_flags=(True, False, True),
    )

    cmp_res = sa.compare_release_receipts(
        baseline,
        candidate,
        frontier_baseline=f_base,
        frontier_candidate=f_reg,
    )
    assert cmp_res.regressed is True
    assert cmp_res.exit_code == 2
    assert cmp_res.verdict == "AUTO_REVERT"
    assert cmp_res.monotonic_improvement is False
    assert any(r.startswith("frontier:") for r in cmp_res.critical_regressions)


def test_compare_release_receipts_promotes_frontier_strict_improvement() -> None:
    baseline = _make_critical_receipt("base", "c" * 40, elapsed_ms=20.0)
    candidate = _make_critical_receipt("cand", "d" * 40, elapsed_ms=20.0)
    f_base = _make_frontier_receipt(scores=(0.70, 0.70, 0.70), latency_ms=100.0, cost_usd=0.01)
    f_win = _make_frontier_receipt(scores=(0.88, 0.88, 0.88), latency_ms=85.0, cost_usd=0.008)

    cmp_res = sa.compare_release_receipts(
        baseline,
        candidate,
        frontier_baseline=f_base,
        frontier_candidate=f_win,
    )
    assert cmp_res.regressed is False
    assert cmp_res.exit_code == 0
    assert cmp_res.verdict == "PROMOTE"
    assert cmp_res.monotonic_improvement is True
    assert cmp_res.pareto_dominates is True


def test_frontier_env_hygiene_and_path_scrubbing(tmp_path: Path) -> None:
    env_empty = ft._scrubbed_env()
    assert env_empty["PYTHONPATH"] == ""
    assert env_empty["PYTHONNOUSERSITE"] == "1"
    assert env_empty["PYTHONIOENCODING"] == "utf-8"

    env_scoped = ft._scrubbed_env(tmp_path)
    assert env_scoped["PYTHONPATH"] == str(tmp_path.resolve())
    assert env_scoped["PYTHONNOUSERSITE"] == "1"

    home = Path.home()
    scrubbed = ft._scrub_path_for_receipt(home / "sandbox" / "repo")
    assert str(home).lower() not in scrubbed.lower()
    assert scrubbed.startswith("<USERPROFILE>")


def test_compare_frontier_receipts_fails_closed_on_both_false_axis_critical() -> None:
    base = _make_frontier_receipt(
        scores=(0.70, 0.70, 0.70),
        all_critical_ok=True,
        critical_flags=(True, False, True),
    )
    cand = _make_frontier_receipt(
        scores=(0.90, 0.90, 0.90),
        all_critical_ok=True,
        critical_flags=(True, False, True),
    )
    res = ft.compare_frontier_receipts(base, cand)
    assert res["verdict"] == "AUTO_REVERT"
    assert res["monotonic_improvement"] is False
    assert any("critical_regression:2:" in r for r in res["critical_regressions"])


def test_loopback_server_instances_have_isolated_stores() -> None:
    s1 = ft._LoopbackServer(("127.0.0.1", 0), ft._LoopbackHandler)
    s2 = ft._LoopbackServer(("127.0.0.1", 0), ft._LoopbackHandler)
    try:
        s1.payload_store["last"] = {"id": 1}
        assert "last" not in s2.payload_store
    finally:
        s1.server_close()
        s2.server_close()


def test_singularity_arena_module_entrypoint_executes_cli() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.arena.singularity_arena", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    assert "--frontier" in proc.stdout


def test_axis_3_ssot_pricing_clean_on_live_repo() -> None:
    scan = ft._scan_anti_fossilization_signals(REPO_ROOT)
    assert scan["dup_pricing_count"] == 0, f"Duplicate SSOT pricing constants: {scan['dup_pricing_files']}"
    assert scan["dup_pricing_files"] == []


def test_axis_1_cli_resolution_wheel_layouts_and_module_fallback(tmp_path: Path) -> None:
    # 1. Source checkout layout (scripts/fractalpus_cli.py)
    src_root = tmp_path / "src_repo"
    (src_root / "scripts").mkdir(parents=True)
    (src_root / "scripts" / "fractalpus_cli.py").write_text("", encoding="utf-8")
    cmd, py_root, label = ft._resolve_cli_invocation(src_root)
    assert label == "scripts"
    assert cmd is not None and cmd[-1].endswith("fractalpus_cli.py")
    assert py_root == src_root.resolve()

    # 2. Installed wheel site-packages layout (fractalpus/_plugin_root/scripts/fractalpus_cli.py)
    sp_root = tmp_path / "site_packages"
    sp_cli = sp_root / "fractalpus" / "_plugin_root" / "scripts" / "fractalpus_cli.py"
    sp_cli.parent.mkdir(parents=True)
    sp_cli.write_text("", encoding="utf-8")
    (sp_root / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    cmd, py_root, label = ft._resolve_cli_invocation(sp_root)
    assert label == "site_packages_plugin_root"
    assert cmd is not None and Path(cmd[-1]) == sp_cli.resolve()
    assert py_root == sp_root.resolve()

    # 3. Installed wheel package root (site-packages/fractalpus/_plugin_root/scripts/fractalpus_cli.py)
    pkg_root = sp_root / "fractalpus"
    cmd, py_root, label = ft._resolve_cli_invocation(pkg_root)
    assert label == "pkg_plugin_root"
    assert cmd is not None and Path(cmd[-1]) == sp_cli.resolve()
    assert py_root == sp_root.resolve()

    # 4. Module fallback when only fractalpus/__main__.py is present
    mod_sp = tmp_path / "mod_site_packages"
    (mod_sp / "fractalpus").mkdir(parents=True)
    (mod_sp / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (mod_sp / "fractalpus" / "__main__.py").write_text("", encoding="utf-8")
    cmd, py_root, label = ft._resolve_cli_invocation(mod_sp)
    assert label == "module_site_packages"
    assert cmd == [sys.executable, "-B", "-m", "fractalpus"]
    assert py_root == mod_sp.resolve()

    # 5. Missing CLI layout fails closed
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    cmd, _, label = ft._resolve_cli_invocation(empty_root)
    assert cmd is None
    assert label == "missing"
