"""Behavioral tests for fast in-process vitals checks and paired capability ledger wiring."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME
from fractalpus.vitals.checks_astra import inspect_astra_coverage
from fractalpus.vitals.checks_hygiene import (
    check_compounding_hooks_unwired,
    check_host_split_brain,
    check_parity_gate,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.checks_topology import check_topology_parallelism
from fractalpus.vitals.common import (
    BOARD_AUDIT_CACHE_RELPATH,
    CANONICAL_JEV_LABELS,
    JEV_OUTCOMES_FILENAME,
)
from fractalpus.vitals.friction_radar import run_friction_radar
from fractalpus.vitals.observer import (
    reconcile_observer_events,
    record_eligible_event,
    record_witnessed_event,
)
from fractalpus.vitals.pareto_radar import compute_pareto_radar
from fractalpus.vitals.reporting import (
    check_board_drift,
    format_vitals_banner,
    format_vitals_json_summary,
)
from fractalpus.vitals.runner import run_vitals


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else ts
    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(json.dumps(row) + "\n" for row in rows)
    path.write_text(content, encoding="utf-8")
    return path


def _read_ledger(ops_dir: Path) -> list[dict[str, Any]]:
    ledger_path = ops_dir / LEDGER_FILENAME
    if not ledger_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            records.append(json.loads(stripped))
    return records


def _matching_records(
    records: list[dict[str, Any]],
    *,
    organ_id: str,
    phase_prefix: str,
    event_name: str,
    check_name: str | None = None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("organ_id") != organ_id:
            continue
        if not str(rec.get("phase") or "").startswith(phase_prefix):
            continue
        detail = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
        if detail.get("event") != event_name:
            continue
        if check_name is not None and detail.get("check") != check_name:
            continue
        matched.append(rec)
    return matched


def _assert_paired_effective_receipt(
    records: list[dict[str, Any]],
    *,
    organ_id: str,
    phase_prefix: str,
    event_name: str,
    check_name: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Assert valid paired (invoked + effective) 4-gate receipts with zero orphans."""
    matched = _matching_records(
        records,
        organ_id=organ_id,
        phase_prefix=phase_prefix,
        event_name=event_name,
        check_name=check_name,
    )
    assert matched, (
        f"Expected paired ledger receipt for organ={organ_id!r}, "
        f"phase_prefix={phase_prefix!r}, event={event_name!r}; "
        f"saw organs={sorted({str(r.get('organ_id')) for r in records})}"
    )

    by_exec: dict[str, list[dict[str, Any]]] = {}
    for rec in matched:
        exec_id = str(rec.get("execution_id") or "")
        assert exec_id, f"Missing execution_id on {organ_id} receipt"
        by_exec.setdefault(exec_id, []).append(rec)

    paired_candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for exec_id, group in by_exec.items():
        inv_items = [r for r in group if r.get("event_type") == "invoked"]
        eff_items = [r for r in group if r.get("event_type") == "effective"]
        # Every execution_id containing an effective record must pair 1:1 with invoked.
        assert len(inv_items) + len(eff_items) == len(group), (
            f"Unexpected event_type in {organ_id} exec={exec_id}: {group}"
        )
        if eff_items:
            assert len(inv_items) == len(eff_items), (
                f"Unpaired/duplicate events for {organ_id} exec={exec_id}: "
                f"invoked={len(inv_items)}, effective={len(eff_items)}"
            )
            paired_candidates.append((inv_items[0], eff_items[0]))

    assert paired_candidates, (
        f"Found records for {organ_id} ({event_name}) but none emitted a paired "
        f"invoked+effective DecisionEffectV1 receipt."
    )

    inv_rec, eff_rec = paired_candidates[0]
    assert inv_rec["execution_id"] == eff_rec["execution_id"]
    for rec in (inv_rec, eff_rec):
        assert rec.get("capability_id") == organ_id
        assert rec.get("provenance") == "live_execution"
        detail = rec["detail"]
        contract = detail.get("decision_contract")
        effect = detail.get("decision_effect")
        assert isinstance(contract, dict)
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("default_on") is True
        assert isinstance(effect, dict)
        assert effect.get("schema_version") == "DecisionEffectV1"

    assert inv_rec["state"] == "invoked"
    assert eff_rec["state"] == "effective"
    assert inv_rec["detail"].get("decision_effect_state") == "INVOKED"
    assert inv_rec["detail"].get("operational_credit") == 0.0
    assert eff_rec["detail"].get("decision_effect_state") == "EFFECTIVE"
    assert eff_rec["detail"].get("operational_credit") == 1.0

    gate_check = evaluate_decision_effect_gates(eff_rec)
    assert gate_check["effective_state"] == "EFFECTIVE"
    assert gate_check["operational_credit"] == 1.0
    return inv_rec, eff_rec


def _assert_ineffective_receipt(
    records: list[dict[str, Any]],
    *,
    organ_id: str,
    phase_prefix: str,
    event_name: str,
    check_name: str | None = None,
) -> list[dict[str, Any]]:
    """Assert telemetry was emitted as invoked-only with zero operational credit."""
    matched = _matching_records(
        records,
        organ_id=organ_id,
        phase_prefix=phase_prefix,
        event_name=event_name,
        check_name=check_name,
    )
    assert matched, (
        f"Expected ineffective receipt for organ={organ_id!r}, "
        f"event={event_name!r}, check={check_name!r}"
    )
    for rec in matched:
        assert rec.get("event_type") == "invoked", (
            f"Ineffective path falsely emitted {rec.get('event_type')!r} for {organ_id}/{check_name}"
        )
        assert rec.get("provenance") == "live_execution"
        detail = rec.get("detail") or {}
        assert detail.get("operational_credit", 0.0) == 0.0
        effect = detail.get("decision_effect") or {}
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict), f"Expected dict behavioral_delta, got {delta!r}"
        assert delta.get("changed") is False
        gate_res = evaluate_decision_effect_gates(rec)
        assert gate_res["operational_credit"] == 0.0
    return matched


def _make_isolated_plugin_dir(tmp_path: Path, version: str = "1.0.0") -> Path:
    plugin_dir = tmp_path / "plugins" / "fractalpus"
    _write_json(plugin_dir / "plugin.json", {"name": "fractalpus", "version": version})
    hooks_dir = plugin_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "sample_hook.py").write_text("# sample\n", encoding="utf-8")
    _write_json(
        plugin_dir / "hooks.json",
        {"SessionStart": [{"command": "python hooks/sample_hook.py"}]},
    )
    return plugin_dir


def _install_strict_no_subprocess_guard(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Fail immediately on ANY subprocess.run invocation."""
    calls: list[Any] = []

    def _forbid_run(args: Any, *pos: Any, **kw: Any) -> Any:
        calls.append(args)
        raise AssertionError(f"fast_local_only must not call subprocess.run: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    return calls


def _seed_calibration_outcomes(ops_dir: Path, *, total_rows: int = 24) -> None:
    label = CANONICAL_JEV_LABELS[0]
    rows: list[dict[str, Any]] = []
    for idx in range(total_rows):
        y_true = 1 if idx % 2 == 0 else 0
        prob = 0.85 if y_true == 1 else 0.2
        rows.append(
            {
                "p": prob,
                "y_true": y_true,
                "caller_scope": "vitals_test",
                "label_type": label,
            }
        )
    _write_jsonl(ops_dir / JEV_OUTCOMES_FILENAME, rows)


def _seed_repo_for_full_vitals(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir = _make_isolated_plugin_dir(tmp_path, version="1.0.0")
    now = time.time()
    now_iso = _utc_iso(now)

    _write_json(
        ops_dir / "fractalpus.json",
        {
            "gear_state": {"active_gear": "high"},
            "jev": {"enabled": True, "live_hooks": {"done_audit": True}},
            "models": {"peer_sniper_enabled": True},
            "cul": {"enabled": True},
        },
    )
    _write_jsonl(
        ops_dir / "routing_ledger.jsonl",
        [{"source": "jev", "event": "jev_route", "status": "ok", "ts_utc": now_iso}],
    )
    _write_jsonl(
        ops_dir / "ghost_hands_outcomes.jsonl",
        [{"task_success": True, "action_latency_ms": 12.5, "abstained": False}],
    )
    _write_json(
        ops_dir / "shifts" / "lane_alpha.json",
        {"level": "L2", "slot": "lane_alpha", "cid": "cid-lane-alpha"},
    )
    _write_json(
        ops_dir / "astra_audit_live.json",
        {"status": "pass", "verdict": "approved", "passes_used": 1, "ts_utc": now_iso},
    )
    _seed_calibration_outcomes(ops_dir, total_rows=24)
    record_eligible_event("evt-1", ops_dir=ops_dir, now_ts=now, deadline_s=60.0)
    record_witnessed_event("evt-1", ops_dir=ops_dir, now_ts=now)
    return repo, ops_dir, plugins_dir


def test_run_vitals_fast_local_only_in_process_zero_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ops_dir, plugins_dir = _seed_repo_for_full_vitals(tmp_path)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    calls = _install_strict_no_subprocess_guard(monkeypatch)

    report = run_vitals(
        repo_root=repo,
        fast_local_only=True,
        plugins_dir=plugins_dir,
    )

    assert not calls
    for key in (
        "status",
        "health_state",
        "checks",
        "alarms",
        "elapsed_ms",
        "remediation_hints",
        "observer",
        "jev_calibration",
    ):
        assert key in report
    assert report["elapsed_ms"] >= 0.0
    assert isinstance(report["alarms"], list)

    checks = report["checks"]
    assert checks["showcase_sync"]["status"] == "skipped"
    assert checks["organ_activation"]["status"] == "skipped"
    assert checks["registry_worktree_hygiene"]["git_skipped"] is True
    assert checks["jev_calibration"]["status"] != "no_opportunity"
    assert checks["jev_calibration"]["valid_count"] >= 20
    assert any(
        group.get("autotune_eligible") is True
        for group in checks["jev_calibration"]["groups"].values()
    )
    assert checks["jev_live"]["receipt_count"] >= 1
    assert checks["topology_parallelism"]["artifacts_scanned"] >= 1
    assert checks["astra_coverage"]["receipt_count"] >= 1
    assert report["observer"]["health_state"] == "healthy"

    ledger = _read_ledger(ops_dir)
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.calibration",
        phase_prefix="close_wave",
        event_name="vitals.calibration.threshold_suggestion_emitted",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_astra",
        phase_prefix="session_start",
        event_name="astra_coverage_inspected",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_core",
        phase_prefix="session_start",
        event_name="vitals.core_checks.completed",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_hygiene",
        phase_prefix="session_start",
        event_name="vitals.hygiene.checks_hygiene.activation",
    )
    _assert_ineffective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_hygiene",
        phase_prefix="session_start",
        event_name="vitals.hygiene.checks_hygiene.activation",
        check_name="_check_organ_activation",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_topology",
        phase_prefix="session_start",
        event_name="vitals.topology_parallelism.audited",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.observer",
        phase_prefix="post_tool_use",
        event_name="observer.traffic_accounted",
    )
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.runner",
        phase_prefix="session_start",
        event_name="vitals.runner.completed",
    )


def test_hygiene_fast_local_only_zero_subprocesses_even_with_foreign_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir = _make_isolated_plugin_dir(tmp_path, version="1.0.0")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    calls = _install_strict_no_subprocess_guard(monkeypatch)

    split_brain = check_host_split_brain(
        repo,
        plugins_dir=plugins_dir,
        fast_local_only=True,
    )
    foreign_sb = check_host_split_brain(
        repo,
        plugins_dir=plugins_dir,
        python_interpreters=["foreign-python.exe"],
        fast_local_only=True,
    )
    drift = check_plugin_version_drift(
        repo,
        plugins_dir=plugins_dir,
        fast_local_only=True,
    )
    hygiene = check_registry_worktree_hygiene(repo, fast_local_only=True)

    assert not calls
    assert sys.executable in split_brain["interpreter_versions"]
    assert foreign_sb["interpreter_versions"]["foreign-python.exe"] is None
    assert "host_split_brain" in drift
    assert sys.executable in drift["host_split_brain"]["interpreter_versions"]
    assert drift["status"] != "no_plugin_installed"
    assert hygiene["git_skipped"] is True

    ledger = _read_ledger(ops_dir)
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_hygiene",
        phase_prefix="session_start",
        event_name="vitals.hygiene.checks_hygiene.activation",
    )


def test_hygiene_ineffective_checks_emit_zero_operational_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    empty_plugins = tmp_path / "empty_plugins"
    empty_plugins.mkdir(parents=True, exist_ok=True)
    empty_hooks = tmp_path / "empty_hooks"
    empty_hooks.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    drift = check_plugin_version_drift(repo, plugins_dir=empty_plugins, fast_local_only=True)
    hooks = check_compounding_hooks_unwired(repo, hooks_dir=empty_hooks)

    assert drift["status"] == "no_plugin_installed"
    assert hooks["status"] == "ok"
    assert hooks["discovered_hooks"] == []

    ledger = _read_ledger(ops_dir)
    _assert_ineffective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_hygiene",
        phase_prefix="session_start",
        event_name="vitals.hygiene.checks_hygiene.activation",
        check_name="check_plugin_version_drift",
    )
    _assert_ineffective_receipt(
        ledger,
        organ_id="fractalpus.vitals.checks_hygiene",
        phase_prefix="session_start",
        event_name="vitals.hygiene.checks_hygiene.activation",
        check_name="check_compounding_hooks_unwired",
    )


def test_parity_gate_requires_installed_distribution_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    plugins_dir = _make_isolated_plugin_dir(tmp_path, version="1.0.0")
    native_bin = tmp_path / "fractalpus-native.exe"
    native_bin.write_bytes(b"stub")

    def _raise_not_found(dist_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(dist_name)

    monkeypatch.setattr(importlib.metadata, "version", _raise_not_found)

    result = check_parity_gate(
        repo,
        plugins_dir=plugins_dir,
        python_interpreters=[sys.executable],
        mcp_manifest={
            "version": "1.0.0",
            "tool_count": 23,
            "repo_root": str(repo),
        },
        native_binary_path=native_bin,
    )

    assert result["parity_ok"] is False
    assert "wheels_missing" in result["drift_reasons"]


def test_checks_astra_no_self_inflation_and_survives_over_256kib_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    _write_json(
        ops_dir / "fractalpus.json",
        {"models": {"peer_sniper_enabled": True}},
    )
    now_iso = _utc_iso()
    ledger_path = ops_dir / LEDGER_FILENAME
    seed_rows: list[dict[str, Any]] = [
        {
            "capability_id": "peer_reviewer:codex",
            "organ_id": "peer_reviewer:codex",
            "stage": "effective",
            "event_type": "effective",
            "ts_utc": now_iso,
        }
    ]
    padding = "x" * 1024
    for idx in range(280):
        seed_rows.append(
            {
                "capability_id": "other.organ",
                "organ_id": "other.organ",
                "event_type": "invoked",
                "ts_utc": now_iso,
                "detail": {"seq": idx, "pad": padding},
            }
        )
    _write_jsonl(ledger_path, seed_rows)
    assert ledger_path.stat().st_size > 262144

    overlay = {"models": {"peer_sniper_enabled": True}}
    first, _ = inspect_astra_coverage(repo, ops_dir, active_gear="high", overlay=overlay)
    ledger_after_first = _read_ledger(ops_dir)
    _assert_paired_effective_receipt(
        ledger_after_first,
        organ_id="fractalpus.vitals.checks_astra",
        phase_prefix="session_start",
        event_name="astra_coverage_inspected",
    )

    second, _ = inspect_astra_coverage(repo, ops_dir, active_gear="high", overlay=overlay)
    ledger_after_second = _read_ledger(ops_dir)

    assert first["status"] == "ok"
    assert first["effective_count"] >= 1
    assert second["status"] == "ok"
    assert second["invoked_count"] == first["invoked_count"]
    assert second["effective_count"] == first["effective_count"]
    assert second["receipt_count"] == first["receipt_count"]
    assert len(ledger_after_second) > len(ledger_after_first)


def test_cold_day1_repo_never_creates_ops_dir_across_vitals_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    cold_repo = tmp_path / "cold_day1_repo"
    cold_repo.mkdir(parents=True, exist_ok=True)
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir(parents=True, exist_ok=True)
    empty_plugins = tmp_path / "empty_plugins"
    empty_plugins.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(empty_cwd)

    topo_result, topo_alarms = check_topology_parallelism(repo_root=cold_repo)
    run_vitals(
        repo_root=cold_repo,
        fast_local_only=True,
        include_friction_radar=True,
        plugins_dir=empty_plugins,
    )
    check_board_drift(cold_repo)
    compute_pareto_radar(repo_root=cold_repo)

    assert topo_result["status"] == "no_opportunity"
    assert topo_alarms == []
    assert not (cold_repo / ".ops").exists()
    assert not (empty_cwd / ".ops").exists()
    assert not (empty_cwd / LEDGER_FILENAME).exists()


def test_calibration_quarantined_only_emits_zero_operational_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir = _make_isolated_plugin_dir(tmp_path, version="1.0.0")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    _write_jsonl(ops_dir / JEV_OUTCOMES_FILENAME, [{"p": "not_a_number", "y_true": 1}])

    report = run_vitals(
        repo_root=repo,
        fast_local_only=True,
        plugins_dir=plugins_dir,
    )

    cal = report["checks"]["jev_calibration"]
    assert cal["valid_count"] == 0
    assert cal["quarantined_count"] >= 1

    ledger = _read_ledger(ops_dir)
    _assert_ineffective_receipt(
        ledger,
        organ_id="fractalpus.vitals.calibration",
        phase_prefix="close_wave",
        event_name="vitals.calibration.threshold_suggestion_emitted",
    )


def test_friction_radar_effective_and_draft_only_ineffective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    now = time.time()
    old_iso = _utc_iso(now - 900.0)
    _write_json(
        ops_dir / "shifts" / "stalled_lane.json",
        {
            "level": "L2",
            "slot": "stalled-lane",
            "cid": "cid-stalled",
            "updated_utc": old_iso,
        },
    )
    prs = [
        {
            "number": 42,
            "isDraft": False,
            "headRefName": "feat/stalled-pr",
            "headRefOid": "abc123",
            "updatedAt": old_iso,
            "statusCheckRollup": [{"conclusion": "FAILURE", "completedAt": old_iso}],
        }
    ]

    report = run_friction_radar(
        repo_root=repo,
        ops_dir=ops_dir,
        prs=prs,
        emit_alerts=False,
        now_ts=now,
    )

    assert report["status"] == "alarm"
    assert report["counts"]["red_pr_stalled"] >= 1
    assert any(a.get("code") == "RED_PR_STALLED" for a in report["alarms"])
    _assert_paired_effective_receipt(
        _read_ledger(ops_dir),
        organ_id="fractalpus.vitals.friction_radar",
        phase_prefix="session_start",
        event_name="friction_radar.scan_completed",
    )

    draft_repo = tmp_path / "draft_repo"
    draft_ops = draft_repo / ".ops"
    draft_ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(draft_ops))
    draft_report = run_friction_radar(
        repo_root=draft_repo,
        ops_dir=draft_ops,
        prs=[
            {
                "number": 7,
                "isDraft": True,
                "headRefName": "draft/wip",
                "headRefOid": "def456",
                "updatedAt": old_iso,
                "statusCheckRollup": [{"conclusion": "FAILURE", "completedAt": old_iso}],
            }
        ],
        emit_alerts=False,
        now_ts=now,
    )
    assert draft_report["status"] == "ok"
    _assert_ineffective_receipt(
        _read_ledger(draft_ops),
        organ_id="fractalpus.vitals.friction_radar",
        phase_prefix="session_start",
        event_name="friction_radar.scan_completed",
    )


def test_observer_healthy_and_degraded_emit_isolated_paired_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()

    ops_healthy = tmp_path / "ops_healthy"
    ops_healthy.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_healthy))
    record_eligible_event("obs-ok", ops_dir=ops_healthy, now_ts=now, deadline_s=60.0)
    record_witnessed_event("obs-ok", ops_dir=ops_healthy, now_ts=now)

    healthy = reconcile_observer_events(ops_dir=ops_healthy, now_ts=now)
    assert healthy["health_state"] == "healthy"
    assert healthy["witnessed_count"] >= 1
    _assert_paired_effective_receipt(
        _read_ledger(ops_healthy),
        organ_id="fractalpus.vitals.observer",
        phase_prefix="post_tool_use",
        event_name="observer.traffic_accounted",
    )

    ops_degraded = tmp_path / "ops_degraded"
    ops_degraded.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_degraded))
    record_eligible_event("obs-miss", ops_dir=ops_degraded, now_ts=now - 120.0, deadline_s=10.0)

    degraded = reconcile_observer_events(ops_dir=ops_degraded, now_ts=now)
    assert degraded["health_state"] == "degraded"
    assert degraded["missed_count"] >= 1
    _assert_paired_effective_receipt(
        _read_ledger(ops_degraded),
        organ_id="fractalpus.vitals.observer",
        phase_prefix="post_tool_use",
        event_name="observer.traffic_accounted",
    )


def test_pareto_radar_strict_readonly_explicit_ops_dir_and_slo_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            {
                "gear": "cruise",
                "level": "L2",
                "role": "coordinator",
                "merged": True,
                "rework_rounds": 0,
                "actual_usd": 0.12,
                "wall_seconds": 45.0,
                "pr_number": 101,
            },
            {
                "gear": "high",
                "level": "L2",
                "role": "coordinator",
                "merged": True,
                "rework_rounds": 0,
                "actual_usd": 0.35,
                "wall_seconds": 30.0,
                "pr_number": 102,
            },
        ],
    )

    # Explicit ops_dir MUST stay strictly read-only even when FRACTALPUS_OPS_DIR is set.
    env_ops = tmp_path / "env_ops"
    env_ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(env_ops))
    ro_report = compute_pareto_radar(repo_root=repo, ops_dir=ops_dir)
    assert ro_report["cold_start"] is False
    assert ro_report["elapsed_ms"] < 300.0
    assert ro_report["within_300ms_slo"] is True
    assert not (ops_dir / LEDGER_FILENAME).exists()
    assert not (env_ops / LEDGER_FILENAME).exists()

    # With ops_dir=None and FRACTALPUS_OPS_DIR set, emits paired 2-event receipt within SLO.
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    report = compute_pareto_radar(repo_root=repo)
    assert report["cold_start"] is False
    assert report["elapsed_ms"] < 300.0
    assert report["within_300ms_slo"] is True
    assert report["pareto_bandit"]["recommended_gear"] in {"cruise", "high"}

    _assert_paired_effective_receipt(
        _read_ledger(ops_dir),
        organ_id="fractalpus.vitals.pareto_radar",
        phase_prefix="session_start",
        event_name="vitals.pareto_radar.computed",
    )


def test_reporting_board_drift_and_renderers_emit_paired_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    _write_json(
        repo / BOARD_AUDIT_CACHE_RELPATH,
        {
            "stale_in_progress": 2,
            "starved_mega_epics": 1,
            "total_findings": 3,
        },
    )

    drift = check_board_drift(repo, run_audit=False)
    codes = {a.get("code") for a in drift["alarms"]}
    assert "BOARD_STALE_IN_PROGRESS" in codes
    assert "BOARD_MEGA_EPIC_STARVED" in codes

    sample_report = {
        "status": "alarm",
        "health_state": "degraded",
        "alarms": [
            {
                "code": "BOARD_STALE_IN_PROGRESS",
                "severity": "advisory",
                "detail": "Stale issues found.",
            }
        ],
    }
    banner = format_vitals_banner(sample_report)
    summary = format_vitals_json_summary(sample_report)

    assert "BOARD_STALE_IN_PROGRESS" in banner
    assert summary["status"] == "alarm"
    assert summary["alarm_count"] >= 1
    assert summary["recommended_action"] == "review_advisories"

    ledger = _read_ledger(ops_dir)
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.reporting",
        phase_prefix="session_start",
        event_name="vitals.reporting.board_drift_checked",
    )
    rendered_formats = {
        str((rec.get("detail") or {}).get("format") or "")
        for rec in ledger
        if rec.get("organ_id") == "fractalpus.vitals.reporting"
        and rec.get("event_type") == "effective"
        and (rec.get("detail") or {}).get("event") == "vitals.reporting.rendered"
    }
    assert {"banner", "json_summary"}.issubset(rendered_formats)
    _assert_paired_effective_receipt(
        ledger,
        organ_id="fractalpus.vitals.reporting",
        phase_prefix="session_start",
        event_name="vitals.reporting.rendered",
    )
