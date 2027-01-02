"""Behavioral tests for R47.1 SmartScripts default-on ledger, discovery, and zero-drift living docs."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import fractalpus.smartscripts.runtime as runtime_module
from fractalpus import capability_discovery
from fractalpus.smartscripts import (
    RepairProposal,
    SelfHealingEngine,
    SmartScriptManifest,
    SmartScriptRuntime,
    SmartScriptStep,
    get_skill_status,
    retire_skill,
)
from fractalpus.smartscripts.compiler import (
    _write_version_artifacts,
    generate_script_source,
)
from fractalpus.smartscripts.healer import _get_health_lock
from fractalpus.smartscripts.ledger_bridge import (
    SAVINGS_PRICING_BASIS,
    record_execution_outcome,
    record_seed_lifecycle_events,
    summarize_capability_ledger,
    sync_receipts_to_ledger,
)
from fractalpus.smartscripts.receipt_attribution_gate import ReceiptAttributionError
from fractalpus.smartscripts.recorder import PROVENANCE_LIVE, PROVENANCE_SYNTHETIC

REPO_ROOT = Path(__file__).resolve().parent.parent


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _materialize_custom_skill(
    store_dir: Path,
    skill_id: str,
    steps: list[SmartScriptStep],
    *,
    version: int = 1,
    provenance: str = PROVENANCE_LIVE,
    workflow_name: str | None = None,
    enabled: bool = True,
    health_state: str | None = None,
) -> tuple[SmartScriptManifest, Path, Path]:
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name or skill_id,
        version=version,
        provenance=provenance,
        verified_run_count=3,
        preconditions=[],
        steps=steps,
        postconditions=[],
        compiled_at_utc="2026-12-26T00:00:00Z",
        script_filename=f"v{version}_script.py",
        enabled=enabled,
    )
    source = generate_script_source(manifest)
    script_path, manifest_path = _write_version_artifacts(store_dir, manifest, source)
    skill_dir = store_dir / skill_id
    if health_state is not None:
        (skill_dir / "health.json").write_text(
            json.dumps(
                {
                    "skill_id": skill_id,
                    "version": version,
                    "health_state": health_state,
                    "degraded": health_state in {"degraded", "quarantined", "retired"},
                    "consecutive_failures": 0 if health_state == "healthy" else 3,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return manifest, script_path, manifest_path


def _seed_smartscripts_on_disk(repo_root: Path, skill_ids: list[str]) -> Path:
    store_dir = repo_root / ".ops" / "smartscripts"
    for sid in skill_ids:
        _materialize_custom_skill(
            store_dir,
            sid,
            [
                SmartScriptStep(
                    0,
                    "python_callable",
                    "python",
                    "noop_ok",
                    avg_tokens_used=800,
                )
            ],
        )
    return store_dir


def _load_sync_living_docs_module() -> Any:
    script_path = REPO_ROOT / "scripts" / "sync_living_docs.py"
    spec = importlib.util.spec_from_file_location("_test_sync_living_docs_r47_1", str(script_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. record_seed_lifecycle_events idempotency
# ---------------------------------------------------------------------------


def test_record_seed_lifecycle_events_idempotency_and_states(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    _seed_smartscripts_on_disk(repo, ["alpha-str"])

    seeded = [
        "alpha-str",
        "alpha-str",  # duplicate string ID within same call
        {"skill_id": "beta-enabled", "version": 2, "source": "catalog"},
        {"skill_id": "beta-enabled", "version": 2, "source": "catalog"},  # duplicate dict
        {"skill_id": "gamma-disabled", "version": 1, "enabled": False},
        {"skill_id": "delta-degraded", "version": 1, "health_state": "degraded"},
        {"skill_id": "epsilon-quarantined", "version": 1, "health_state": "quarantined"},
        {"skill_id": "zeta-retired", "version": 1, "health_state": "retired"},
    ]

    expected_pairs = {
        ("alpha-str", "available"),
        ("alpha-str", "enabled"),
        ("beta-enabled", "available"),
        ("beta-enabled", "enabled"),
        ("gamma-disabled", "available"),
        ("delta-degraded", "available"),
        ("epsilon-quarantined", "available"),
        ("zeta-retired", "available"),
    }
    expected_available = {sid for sid, state in expected_pairs if state == "available"}
    expected_enabled = {sid for sid, state in expected_pairs if state == "enabled"}
    total_candidates = sum(
        2 if isinstance(entry, str) else (
            2
            if entry.get("enabled", True)
            and entry.get("health_state") not in {"degraded", "quarantined", "retired"}
            else 1
        )
        for entry in seeded
    )

    first = record_seed_lifecycle_events(repo, seeded, ledger_path=ledger_path)
    assert first["skills_processed"] == len(seeded)
    assert first["emitted"] == len(expected_pairs)
    assert first["skipped_existing"] == total_candidates - len(expected_pairs)

    rows_after_first = _read_jsonl(ledger_path)
    assert len(rows_after_first) == len(expected_pairs)
    actual_pairs = {
        (row.get("capability_id") or row.get("skill_id"), row.get("state"))
        for row in rows_after_first
    }
    assert actual_pairs == expected_pairs

    # Repeat call must emit zero new rows and skip all candidate state checks
    second = record_seed_lifecycle_events(repo, seeded, ledger_path=ledger_path)
    assert second["emitted"] == 0
    assert second["skipped_existing"] == total_candidates
    assert len(_read_jsonl(ledger_path)) == len(rows_after_first)

    summary = summarize_capability_ledger(repo, ledger_path=ledger_path)
    assert summary["counts"]["available"] == len(expected_available)
    assert summary["counts"]["enabled"] == len(expected_enabled)
    assert summary["counts"]["available"] > 0
    assert summary["counts"]["enabled"] > 0


# ---------------------------------------------------------------------------
# 2. Real SmartScriptRuntime execution -> ledger & receipts without double-count
# ---------------------------------------------------------------------------


def test_string_seed_ids_use_active_version_and_enablement(tmp_path: Path) -> None:
    store = tmp_path / "custom-store"
    for name in ("active", "disabled", "unhealthy"):
        _materialize_custom_skill(
            store, name, [SmartScriptStep(0, "python_callable", "python", "ok")],
            version=3, enabled=name != "disabled",
            health_state="quarantined" if name == "unhealthy" else "healthy",
        )
    record_seed_lifecycle_events(
        tmp_path, ["active", "disabled", "unhealthy", "missing"], store_dir=store
    )
    rows = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    assert {(row["capability_id"], row["state"], row["detail"]["version"]) for row in rows} == {
        ("active", "available", 3), ("active", "enabled", 3),
        ("disabled", "available", 3), ("unhealthy", "available", 3),
    }


# When baseline=0 and used=0, post_verdict estimates DEFAULT_TOKENS_SAVED_PER_STEP (120) on the
# returned receipt object after _record_receipt_impl writes 0 to the ledger/JSONL log.
@pytest.mark.parametrize(
    ("baseline", "used", "net", "ledger_net"),
    [(1000, 300, 700, 700), (0, 0, 120, 0), (1, 0, 1, 1)],
)
def test_real_runtime_execution_updates_ledger_and_does_not_double_count(
    tmp_path: Path, baseline: int, used: int, net: int, ledger_net: int,
) -> None:
    repo = tmp_path / "repo"
    store_dir = repo / ".ops" / "smartscripts"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    receipts_path = store_dir / "exec_receipts.jsonl"

    steps = [
        SmartScriptStep(
            0,
            "gh_action",
            "gh",
            "compute_summary",
            params={"value": "ok"},
            avg_tokens_used=baseline,
        )
    ]
    _materialize_custom_skill(store_dir, "real-exec-skill", steps, version=1)

    runtime = SmartScriptRuntime(
        store_dir,
        gh_adapter=lambda step, params: {
            "outputs": {"summary": f"done:{params['value']}"}, "tokens_used": used,
        },
        ledger_path=ledger_path,
    )

    receipt = runtime.run(
        "real-exec-skill",
        {},
        dry_run=False,
        execution_id="exec-real-001",
        provenance=PROVENANCE_LIVE,
        ledger_path=ledger_path,
    )
    assert receipt.success is True
    assert receipt.execution_mode == "system1"
    assert ledger_path.is_file()
    assert receipts_path.is_file()

    ledger_rows = _read_jsonl(ledger_path)
    assert any(r.get("state") == "invoked" for r in ledger_rows)
    assert any(r.get("state") == "effective" for r in ledger_rows)

    receipt_rows = _read_jsonl(receipts_path)
    assert len(receipt_rows) == 1
    assert receipt_rows[0]["receipt_id"] == receipt.receipt_id

    summary1 = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert summary1["counts"]["invoked"] == 1
    assert summary1["counts"]["executed"] == 1
    assert summary1["counts"]["effective"] == 1
    assert receipt.tokens_used == used
    assert receipt.baseline_tokens_saved == net
    assert receipt.tokens_saved_est == max(0, net)
    assert summary1["savings"]["tokens_saved"] == ledger_net
    assert summary1["per_skill"]["real-exec-skill"]["tokens_saved"] == ledger_net
    assert summary1["savings"]["ms_saved"] > 0
    assert summary1["savings"]["usd_saved"] == pytest.approx(ledger_net * 0.000003)
    assert summary1["savings"]["pricing_basis"] == SAVINGS_PRICING_BASIS

    # First sync promotes the missing "verified" state (exit_code=0) without double-counting.
    sync_res = sync_receipts_to_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert sync_res["bridged"] == 1
    assert sync_res["skipped_existing"] == 0

    # Second sync and re-recording outcome must be idempotent and NOT double-count.
    sync_res2 = sync_receipts_to_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert sync_res2["bridged"] == 0
    assert sync_res2["skipped_existing"] == 1

    outcome_res = record_execution_outcome(repo, receipt, ledger_path=ledger_path)
    assert outcome_res["savings"]["tokens_saved"] == net
    assert "effective" in outcome_res["skipped_states"]
    assert "invoked" in outcome_res["skipped_states"]

    summary2 = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert summary2["counts"]["invoked"] == 1
    assert summary2["counts"]["executed"] == 1
    assert summary2["counts"]["effective"] == 1
    assert summary2["counts"]["verified"] == 1
    assert summary2["savings"] == summary1["savings"]


def test_all_steps_skipped_cannot_claim_execution_or_savings(tmp_path: Path) -> None:
    result = record_execution_outcome(tmp_path, {
        "receipt_id": "skipped", "skill_id": "conditional", "success": True,
        "step_outputs": [{"skipped": True, "exit_code": 0}], "baseline_tokens_saved": 1000,
    })
    assert result["emitted_states"] == ["invoked"]
    assert result["savings"]["tokens_saved"] == 0
    assert summarize_capability_ledger(tmp_path)["counts"]["executed"] == 0


def test_preflight_failure_is_only_invoked_in_ledger_and_receipts(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    runtime = SmartScriptRuntime(store, ledger_path=ledger_path)
    receipt = runtime.run("missing-skill", {}, dry_run=False)
    assert not receipt.success and receipt.fallback_reason == "load_failed"
    assert receipt.step_outputs == []
    assert summarize_capability_ledger(tmp_path)["counts"]["executed"] == 0
    bridged = record_execution_outcome(tmp_path, receipt)
    assert bridged["emitted_states"] == []
    assert [row["state"] for row in _read_jsonl(ledger_path)] == ["invoked"]
    counts = summarize_capability_ledger(tmp_path)["counts"]
    assert (counts["invoked"], counts["executed"], counts["effective"]) == (1, 0, 0)


@pytest.mark.parametrize(("fields", "net"), [
    ({"tokens_saved": 0, "tokens_saved_est": 900}, 0),
    ({"tokens_saved": 700, "tokens_used": 300}, 700),
    ({"tokens_saved_est": 1}, 1),
    ({}, 0),
])
def test_ledger_savings_respect_explicit_values_and_ignore_placeholders(
    tmp_path: Path, fields: dict[str, int], net: int,
) -> None:
    result = record_execution_outcome(tmp_path, {
        "receipt_id": "r", "skill_id": "skill", "success": True, **fields,
    })
    assert result["savings"]["tokens_saved"] == net
    assert summarize_capability_ledger(tmp_path)["savings"]["tokens_saved"] == net


# ---------------------------------------------------------------------------
# 3. Failed, dry_run, and synthetic_test runs NEVER increment effective/savings
# ---------------------------------------------------------------------------


def test_failed_dry_runs_preserve_identity_and_skip_stats_and_ledger(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    runtime = SmartScriptRuntime(store, ledger_path=ledger)
    step = SmartScriptStep(0, "python_callable", "python", "compute", avg_tokens_used=200)
    _materialize_custom_skill(store, "disabled", [step], enabled=False)
    _materialize_custom_skill(store, "blocked", [step], health_state="quarantined")
    _materialize_custom_skill(store, "synthetic", [step], provenance=PROVENANCE_SYNTHETIC)
    _, script, _ = _materialize_custom_skill(store, "modified", [step])
    script.write_text("raise RuntimeError()", encoding="utf-8")
    step.params = {"key": "{{inputs.missing}}"}
    _materialize_custom_skill(store, "template", [step])
    # Strict receipt attribution gate rejects placeholder skill ID "missing".
    with pytest.raises(ReceiptAttributionError, match="missing_or_unknown_skill_id"):
        runtime.run("missing", {}, dry_run=True)

    cases = (
        ("nonexistent-skill", "load_failed"),
        ("disabled", "skill_disabled"),
        ("blocked", "health_quarantined"),
        ("synthetic", "synthetic_provenance_rejected"),
        ("modified", "integrity_failed"),
        ("template", "template_render_failed"),
    )
    for skill_id, reason in cases:
        receipt = runtime.run(skill_id, {}, dry_run=True)
        assert not receipt.success and receipt.fallback_reason == reason
        assert receipt.execution_mode == receipt.hit_or_miss == "dry_run"
        assert not receipt.fallback_to_system2
        assert receipt.tokens_saved_est == receipt.baseline_tokens_saved == 0
    assert [
        (r["skill_id"], r["fallback_reason"])
        for r in _read_jsonl(store / "exec_receipts.jsonl")
    ] == list(cases)
    assert runtime.get_stats()["total_runs"] == 0
    assert _read_jsonl(ledger) == []


@pytest.mark.parametrize("source", ["health.json", "active.json"])
@pytest.mark.parametrize("state", ["retired", "quarantined"])
def test_either_state_file_can_veto_dispatch_and_recovery(
    tmp_path: Path, source: str, state: str,
) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill = store / "guarded"
    calls = []
    step = SmartScriptStep(0, "python_callable", "python", "compute", avg_tokens_used=200)
    _materialize_custom_skill(store, skill.name, [step], health_state="degraded")
    path = skill / source
    data = json.loads(path.read_text(encoding="utf-8"))
    data["health_state"] = state
    path.write_text(json.dumps(data), encoding="utf-8")
    runtime = SmartScriptRuntime(store, callable_registry={"compute": lambda: calls.append(1)})
    receipt = runtime.run(skill.name, {})
    assert not receipt.success and receipt.fallback_reason == f"health_{state}"
    assert receipt.tokens_saved_est == 0 and calls == []
    assert not runtime._update_health_on_success(skill.name, 1)
    assert get_skill_status(skill.name, store_dir=store)["health_state"] == state
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_retirement_stops_retries_before_redispatch(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(0, "python_callable", "python", "compute", retry_max=1, retry_backoff_s=0)
    _materialize_custom_skill(store, "retrying", [step])
    calls = []

    def compute() -> dict[str, int]:
        calls.append(1)
        retire_skill("retrying", store_dir=store)
        return {"exit_code": 1}

    runtime = SmartScriptRuntime(store, callable_registry={"compute": compute})
    receipt = runtime.run("retrying", {})
    assert calls == [1] and receipt.fallback_reason == "health_retired"
    assert receipt.tokens_saved_est == 0 and receipt.step_outputs[0]["attempts"] == 1


def test_stale_version_cannot_clear_or_degrade_new_active_version(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill = store / "upgraded"
    step_v1 = SmartScriptStep(0, "python_callable", "python", "compute_v1")
    step_v2 = SmartScriptStep(0, "python_callable", "python", "compute_v2")
    _materialize_custom_skill(store, skill.name, [step_v1])
    _materialize_custom_skill(store, skill.name, [step_v2], version=2, health_state="degraded")
    health, active = skill / "health.json", skill / "active.json"
    assert json.loads(active.read_text(encoding="utf-8"))["active_version"] == 2
    before = (health.read_bytes(), active.read_bytes())
    runtime = SmartScriptRuntime(store)
    assert not runtime._update_health_on_success(skill.name, 1)
    runtime._update_health_on_failure(skill.name, 1, "stale failure")
    assert (health.read_bytes(), active.read_bytes()) == before


@pytest.mark.parametrize("retire_at", ["failure", "repair"])
def test_retirement_during_heal_blocks_replay_or_activation(tmp_path: Path, retire_at: str) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(0, "python_callable", "python", "compute", avg_tokens_used=200)
    _materialize_custom_skill(store, "healing", [step])
    calls = []

    def compute() -> dict[str, Any]:
        phase = "repair" if calls else "failure"
        calls.append(phase)
        if phase == retire_at:
            retire_skill("healing", store_dir=store)
        if phase == "failure":
            return {"exit_code": 1, "succeeded": False, "error_message": "broken"}
        return {"outputs": {"value": 1}}

    healer = SelfHealingEngine(repair_callback=lambda ctx, manifest: RepairProposal(step, "retry", {}))
    runtime = SmartScriptRuntime(store, callable_registry={"compute": compute}, healer=healer)
    receipt = runtime.run("healing", {}, auto_heal=True)
    assert calls == (["failure"] if retire_at == "failure" else ["failure", "repair"])
    assert receipt.fallback_reason == "health_retired" and receipt.tokens_saved_est == 0
    status = get_skill_status("healing", store_dir=store)
    assert status["health_state"] == "retired" and status["versions"] == [1]


def test_retirement_serializes_with_recovery_and_survives_late_healer_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill = store / "racing"
    step = SmartScriptStep(0, "python_callable", "python", "compute")
    _materialize_custom_skill(store, skill.name, [step], health_state="degraded")
    runtime = SmartScriptRuntime(store)
    first_write = threading.Event()
    retiring = threading.Event()
    real_replace = runtime_module.os.replace

    def checked_replace(src: Any, dst: Any) -> None:
        if Path(dst) == skill / "health.json":
            payload = json.loads(Path(src).read_text(encoding="utf-8"))
            if payload.get("health_state") == "healthy":
                assert _get_health_lock(skill).locked()
                first_write.set()
                assert retiring.wait(timeout=5)
        real_replace(src, dst)

    def retire() -> dict[str, Any]:
        assert first_write.wait(timeout=5)
        retiring.set()
        return retire_skill(skill.name, store_dir=store, reason="operator")

    monkeypatch.setattr(runtime_module.os, "replace", checked_replace)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(retire)
        assert runtime._update_health_on_success(skill.name, 1)
        assert result.result(timeout=5)["retired"]
    healer = SelfHealingEngine()
    healer._reset_health(skill, skill.name, 1)
    healer._record_failure(skill, skill.name, 1, "late failure")
    assert not runtime._update_health_on_success(skill.name, 1)
    runtime._update_health_on_failure(skill.name, 1, "late failure")
    for path in (skill / "health.json", skill / "active.json"):
        assert json.loads(path.read_text(encoding="utf-8"))["health_state"] == "retired"
    assert runtime.run(skill.name, {}).fallback_reason == "health_retired"


def test_failed_dry_run_and_synthetic_never_increment_effective_or_savings(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    store_dir = repo / ".ops" / "smartscripts"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    receipts_path = store_dir / "exec_receipts.jsonl"

    _materialize_custom_skill(
        store_dir,
        "fail-skill",
        [SmartScriptStep(0, "python_callable", "python", "boom", avg_tokens_used=1000)],
    )
    _materialize_custom_skill(
        store_dir,
        "dry-skill",
        [SmartScriptStep(0, "python_callable", "python", "ok", avg_tokens_used=1000)],
    )
    _materialize_custom_skill(
        store_dir,
        "syn-skill",
        [SmartScriptStep(0, "python_callable", "python", "ok", avg_tokens_used=1000)],
        provenance=PROVENANCE_SYNTHETIC,
    )

    runtime = SmartScriptRuntime(
        store_dir,
        callable_registry={
            "ok": lambda: {"outputs": {"status": "ok"}},
            "boom": lambda: {"exit_code": 1, "succeeded": False, "error_message": "boom"},
        },
        ledger_path=ledger_path,
    )

    # 3a. dry_run emits zero ledger events and must not increment invoked/executed/effective
    dry_rcpt = runtime.run("dry-skill", {}, dry_run=True, ledger_path=ledger_path)
    assert dry_rcpt.execution_mode == "dry_run"
    assert _read_jsonl(ledger_path) == []

    dry_summary = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert dry_summary["counts"]["invoked"] == 0
    assert dry_summary["counts"]["executed"] == 0
    assert dry_summary["counts"]["effective"] == 0
    assert dry_summary["savings"]["tokens_saved"] == 0
    assert dry_summary["savings"]["ms_saved"] == 0.0
    assert dry_summary["savings"]["usd_saved"] == 0.0

    # 3b. failed run
    fail_rcpt = runtime.run(
        "fail-skill",
        {},
        dry_run=False,
        execution_id="exec-fail-001",
        provenance=PROVENANCE_LIVE,
        ledger_path=ledger_path,
    )
    assert fail_rcpt.success is False

    # 3c. synthetic_test provenance run (both via runtime rejection and direct bridge call)
    syn_rcpt = runtime.run(
        "syn-skill",
        {},
        dry_run=False,
        execution_id="exec-syn-001",
        provenance=PROVENANCE_SYNTHETIC,
        ledger_path=ledger_path,
    )
    assert syn_rcpt.success is False
    record_execution_outcome(
        repo,
        {
            "receipt_id": "rcpt-syn-direct",
            "execution_id": "exec-syn-direct",
            "skill_id": "syn-skill",
            "execution_mode": "system1_hit",
            "success": True,
            "provenance": PROVENANCE_SYNTHETIC,
            "baseline_tokens_saved": 2000,
            "latency_ms": 5.0,
        },
        ledger_path=ledger_path,
    )

    sync_res = sync_receipts_to_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert sync_res["bridged"] == 0
    assert sync_res["skipped_ineligible"] >= 3

    final_summary = summarize_capability_ledger(
        repo, ledger_path=ledger_path, receipts_path=receipts_path
    )
    assert final_summary["counts"]["executed"] == 1
    assert final_summary["per_skill"]["fail-skill"]["executed"] == 1
    assert final_summary["per_skill"]["syn-skill"]["executed"] == 0
    assert final_summary["counts"]["effective"] == 0
    assert final_summary["savings"]["tokens_saved"] == 0
    assert final_summary["savings"]["ms_saved"] == 0.0
    assert final_summary["savings"]["usd_saved"] == 0.0


# ---------------------------------------------------------------------------
# 4. build_action_time_capability_index: 8+ active, health states, <50ms, savings hint
# ---------------------------------------------------------------------------


def test_build_action_time_capability_index_full_list_health_latency_and_savings(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    active_ids = [f"active-script-{i:02d}" for i in range(1, 9)]  # 8 active skills
    store_dir = _seed_smartscripts_on_disk(repo, active_ids)

    _materialize_custom_skill(
        store_dir,
        "health-degraded-skill",
        [SmartScriptStep(0, "python_callable", "python", "noop")],
        health_state="degraded",
    )
    _materialize_custom_skill(
        store_dir,
        "health-quarantined-skill",
        [SmartScriptStep(0, "python_callable", "python", "noop")],
        health_state="quarantined",
    )
    _materialize_custom_skill(
        store_dir,
        "health-retired-skill",
        [SmartScriptStep(0, "python_callable", "python", "noop")],
        health_state="retired",
    )

    # Record one real effective execution so savings_summary & hint are populated
    record_execution_outcome(
        repo,
        {
            "receipt_id": "rcpt-eff-idx",
            "execution_id": "exec-eff-idx",
            "skill_id": active_ids[0],
            "execution_mode": "system1_hit",
            "success": True,
            "provenance": PROVENANCE_LIVE,
            "baseline_tokens_saved": 1200,
            "tokens_used": 100,
            "latency_ms": 12.0,
        },
    )

    # Cold call (warms caches)
    capability_discovery.build_action_time_capability_index(repo)

    # Warm call latency check (< 50ms)
    t0 = time.perf_counter()
    idx = capability_discovery.build_action_time_capability_index(repo)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"Warm build_action_time_capability_index took {elapsed_ms:.2f}ms"

    hints_text = "\n".join(idx["decision_hints"])

    # ALL 8 active SmartScripts must appear (no [:5] truncation)
    active_line = next(h for h in idx["decision_hints"] if h.startswith("SmartScripts active ("))
    assert "SmartScripts active (8):" in active_line
    for sid in active_ids:
        assert sid in active_line, f"Missing active skill {sid} from decision_hints"

    # Non-active health states must be excluded from active list
    for excluded_id in (
        "health-degraded-skill",
        "health-quarantined-skill",
        "health-retired-skill",
    ):
        assert excluded_id not in active_line

    # Degraded must appear in Degraded SmartScripts (...)
    degraded_line = next(h for h in idx["decision_hints"] if h.startswith("Degraded SmartScripts ("))
    assert "health-degraded-skill" in degraded_line

    # Status checks on structured smartscripts list
    by_id = {s["skill_id"]: s for s in idx["smartscripts"]}
    assert by_id["health-degraded-skill"]["status"] == "degraded"
    assert by_id["health-quarantined-skill"]["status"] == "quarantined"
    assert by_id["health-quarantined-skill"]["enabled"] is False
    assert by_id["health-retired-skill"]["status"] == "retired"
    assert by_id["health-retired-skill"]["enabled"] is False

    # savings_summary and savings receipt in decision_hints
    savings = idx["savings_summary"]
    assert savings["tokens_saved"] > 0
    assert savings["ms_saved"] > 0
    assert savings["usd_saved"] > 0
    assert "(saved ~" in hints_text
    assert "tok /" in hints_text
    assert "ms / $" in hints_text


# ---------------------------------------------------------------------------
# 5. Scar cure check: exported Python markers tuple
# ---------------------------------------------------------------------------


def test_scar_cure_python_markers_tuple_exported() -> None:
    exported = capability_discovery.FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P
    assert isinstance(exported, tuple)
    assert frozenset(exported) == capability_discovery._PYTHON_MARKERS
    assert "pyproject.toml" in exported
    assert "requirements.txt" in exported
    assert "setup.cfg" in exported
    assert "setup.py" in exported


# ---------------------------------------------------------------------------
# 6. sync_living_docs zero-drift check with gitignored .ops/ and 8+ SmartScripts
# ---------------------------------------------------------------------------


def test_sync_living_docs_zero_drift_with_gitignored_ops_smartscripts(tmp_path: Path) -> None:
    repo = tmp_path / "synthetic_repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo-repo"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    manifest = {
        "schema_version": "1.0",
        "generator": "scripts/sync_living_docs.py",
        "remediation_command": "python -B scripts/sync_living_docs.py --write",
        "version_source": "pyproject.toml",
        "docs": [
            {
                "path": "llms.txt",
                "required": True,
                "expected_version_header": {
                    "pattern": r"^#\s+Fractalpus \(`(?P<version>\d+\.\d+\.\d+)`\)$",
                    "template": "# Fractalpus (`{version}`)",
                    "v_prefix": False,
                },
                "version_replacements": [],
                "autogen_blocks": [
                    {
                        "id": "llms_live_snapshot",
                        "start_marker": "<!-- FRACTALPUS:AUTOGEN:START -->",
                        "end_marker": "<!-- FRACTALPUS:AUTOGEN:END -->",
                        "generator": "llms_live_snapshot",
                    }
                ],
                "forbidden_stale_live_headings": [],
            }
        ],
    }
    (repo / "docs" / "LIVING_DOCS_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "llms.txt").write_text(
        "# Fractalpus (`1.2.3`)\n\n"
        "<!-- FRACTALPUS:AUTOGEN:START -->\n"
        "placeholder\n"
        "<!-- FRACTALPUS:AUTOGEN:END -->\n",
        encoding="utf-8",
    )

    script_path = REPO_ROOT / "scripts" / "sync_living_docs.py"
    env = {**os.environ, "JEV_API_KEY": ""}

    # Write baseline living docs BEFORE seeding untracked .ops/smartscripts
    write_proc = subprocess.run(
        [sys.executable, "-B", str(script_path), "--write", "--repo-root", str(repo)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert write_proc.returncode == 0, f"--write failed: {write_proc.stdout}\n{write_proc.stderr}"

    # Seed 8 SmartScripts under gitignored .ops/smartscripts/
    _seed_smartscripts_on_disk(repo, [f"seeded-skill-{i:02d}" for i in range(1, 9)])

    # In-process check
    sync_mod = _load_sync_living_docs_module()
    cap_counts = sync_mod._collect_capability_index(repo)
    assert cap_counts["smartscripts_count"] == 0

    # Subprocess --check must report exit 0 (zero drift)
    check_proc = subprocess.run(
        [sys.executable, "-B", str(script_path), "--check", "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert check_proc.returncode == 0, (
        f"--check reported drift: {check_proc.stdout}\n{check_proc.stderr}"
    )
    payload = json.loads(check_proc.stdout)
    assert payload.get("drift_count", 0) == 0
