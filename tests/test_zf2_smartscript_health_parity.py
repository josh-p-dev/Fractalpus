"""Behavioral regression tests for ZF-2 (#7762): SmartScripts health parity & skill_id attribution."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from fractalpus.smartscripts.__main__ import _cmd_doctor
from fractalpus.smartscripts.dag_executor import SmartScriptDagReceipt, retire_skill
from fractalpus.smartscripts.depot_harness_bridge import (
    DEFAULT_DEGRADED_PACKS,
    PROVENANCE_S0_DETERMINISTIC,
    capture_failure_signature,
    diagnose_degraded_packs,
    diagnose_pack_health,
)
from fractalpus.smartscripts.healer import (
    bounded_redacted_tail,
    sync_health_record_fields,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime
from fractalpus.smartscripts.runtime_cells.receipts import (
    update_health_on_failure,
    update_health_on_success,
)
from fractalpus.smartscripts.runtime_cells.store import _read_skill_health_state


def _fake_api_secret() -> str:
    return "sk-" + "or-v1-" + "a1b2c3d4e5f6g7h8i9j0"


def _seed_skill(store_dir: Path, skill_id: str, *, active_state: str = "healthy") -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    script_path = sdir / "v1_script.py"
    script_src = "def run(inputs):\n    return {'ok': True, 'exit_code': 0}\n"
    script_path.write_text(script_src, encoding="utf-8")
    digest = hashlib.sha256(script_src.encode("utf-8")).hexdigest()
    from fractalpus.smartscripts.compiler import SmartScriptManifest

    manifest_obj = SmartScriptManifest.from_dict(
        {
            "schema_version": "1.0",
            "skill_id": skill_id,
            "version": 1,
            "workflow_name": f"Test {skill_id}",
            "enabled": True,
            "degraded": active_state in {"degraded", "quarantined", "retired"},
            "rollback_disabled": False,
            "script_sha256": digest,
            "steps": [],
        }
    )
    manifest_dict = manifest_obj.to_dict()
    manifest_dict["manifest_sha256"] = manifest_obj.compute_sha256()
    (sdir / "v1.manifest.json").write_text(json.dumps(manifest_dict, indent=2), encoding="utf-8")
    active: dict[str, object] = {
        "skill_id": skill_id,
        "active_version": 1,
        "consecutive_failures": 0,
    }
    sync_health_record_fields(active, active_state, skill_id=skill_id)
    (sdir / "active.json").write_text(json.dumps(active, indent=2), encoding="utf-8")
    return sdir


def test_sync_health_record_fields_coherent_across_lifecycle() -> None:
    expected = {
        "healthy": ("active", False, False, False),
        "cooling": ("active", False, False, False),
        "degraded": ("degraded", True, False, False),
        "quarantined": ("quarantined", True, True, False),
        "retired": ("retired", True, False, True),
    }
    for state, (status, degraded, quarantined, retired) in expected.items():
        rec: dict[str, object] = {}
        sync_health_record_fields(rec, state, skill_id="retire-and-prune")
        assert rec["skill_id"] == "retire-and-prune"
        assert rec["health_state"] == state
        assert rec["health"] == state
        assert rec["status"] == status
        assert rec["skill_status"] == status
        assert rec["degraded"] is degraded
        assert rec["quarantined"] is quarantined
        assert rec["retired"] is retired


def test_bounded_redacted_tail_truncates_and_redacts_secrets() -> None:
    secret = _fake_api_secret()
    noisy = ("line-output\n" * 120) + f"ERROR token={secret}\nfinal-marker"
    tail = bounded_redacted_tail(noisy, limit=200)
    assert secret not in tail
    assert "final-marker" in tail
    assert "truncated" in tail
    assert len(tail) < 260


def test_update_health_on_failure_and_success_sync_both_files_and_capture_tails(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    sdir = _seed_skill(store_dir, "retire-and-prune")
    runtime = SmartScriptRuntime(store_dir)
    manifest, manifest_path, _ = runtime.store.load_manifest("retire-and-prune", 1)
    secret = _fake_api_secret()

    transition, count, _ = update_health_on_failure(
        runtime,
        "retire-and-prune",
        1,
        f"boom with token={secret}",
        manifest=manifest,
        manifest_path=manifest_path,
        exit_code=2,
        stdout="o" * 1200 + "\nstdout-tail-marker",
        stderr="e" * 1200 + f"\nstderr-tail-marker token={secret}",
    )
    assert count >= 1
    assert "->" in transition

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    assert health["health_state"] == active["health_state"]
    assert health["status"] == active["status"]
    assert health["skill_status"] == active["skill_status"]
    assert health["degraded"] == active["degraded"]
    assert health["quarantined"] == active["quarantined"]
    assert health["retired"] == active["retired"]
    assert health["last_exit_code"] == 2
    assert "stdout-tail-marker" in health["last_stdout_tail"]
    assert "stderr-tail-marker" in health["last_stderr_tail"]
    assert secret not in health["last_stderr_tail"]
    assert secret not in health["last_failure_reason"]

    # Recover back to healthy and verify both records stay synchronized
    recovered = update_health_on_success(
        runtime,
        "retire-and-prune",
        1,
        manifest=manifest,
        manifest_path=manifest_path,
    )
    assert recovered is True
    health_after = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    active_after = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    for rec in (health_after, active_after):
        assert rec["health_state"] == "healthy"
        assert rec["status"] == "active"
        assert rec["skill_status"] == "active"
        assert rec["degraded"] is False
        assert rec["quarantined"] is False
        assert rec["retired"] is False


def test_retire_skill_keeps_health_and_active_coherent(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    sdir = _seed_skill(store_dir, "retire-and-prune")
    result = retire_skill("retire-and-prune", reason="superseded", store_dir=store_dir)
    assert result["retired"] is True

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    for rec in (health, active):
        assert rec["health_state"] == "retired"
        assert rec["status"] == "retired"
        assert rec["skill_status"] == "retired"
        assert rec["degraded"] is True
        assert rec["retired"] is True
        assert rec["quarantined"] is False


def test_read_skill_health_state_uses_active_fallback_and_veto_precedence(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    sdir = _seed_skill(store_dir, "blood-check", active_state="healthy")
    assert _read_skill_health_state(sdir) == "healthy"

    # Veto in health.json wins even if active.json says healthy
    (sdir / "health.json").write_text(
        json.dumps({"health_state": "quarantined", "quarantined": True}),
        encoding="utf-8",
    )
    assert _read_skill_health_state(sdir) == "quarantined"

    # Veto in active.json wins even if health.json says healthy
    (sdir / "health.json").write_text(
        json.dumps({"health_state": "healthy", "degraded": False}),
        encoding="utf-8",
    )
    (sdir / "active.json").write_text(
        json.dumps({"health_state": "retired", "retired": True}),
        encoding="utf-8",
    )
    assert _read_skill_health_state(sdir) == "retired"


def test_doctor_reports_healthy_instead_of_unknown_without_health_json(
    tmp_path: Path, capsys
) -> None:
    store_dir = tmp_path / "smartscripts"
    _seed_skill(store_dir, "retire-and-prune", active_state="healthy")
    args = argparse.Namespace(
        store_dir=str(store_dir),
        sandbox=None,
        fix=False,
        dry_run=False,
        json=True,
    )
    rc = _cmd_doctor(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health_counts"].get("unknown", 0) == 0
    assert payload["health_counts"]["healthy"] == payload["skill_count"]


def test_dag_receipt_emits_skill_id_and_capture_signature_resolves_it() -> None:
    receipt = SmartScriptDagReceipt(
        plan_id="retire-and-prune",
        plan_hash="abc123",
        status="ok",
        started_at_utc="2027-01-01T00:00:00Z",
        finished_at_utc="2027-01-01T00:00:01Z",
        total_latency_ms=10.5,
        adaptive_concurrency={},
        wave_count=1,
        node_receipts=[],
        breaker_results=[],
    )
    data = receipt.to_dict()
    assert data["skill_id"] == "retire-and-prune"
    parsed = json.loads(receipt.to_jsonl_line())
    assert parsed["skill_id"] == "retire-and-prune"

    sig = capture_failure_signature({"skill_id": "blood-check", "exit_code": 0, "ok": True})
    assert sig.pack_id == "blood-check"
    assert sig.is_degraded is False


def test_watch_list_packs_require_live_probe_to_be_healthy() -> None:
    assert {"blood-check", "blood-test", "retire-and-prune"}.issubset(DEFAULT_DEGRADED_PACKS)
    missing_receipts = diagnose_degraded_packs()
    assert all(r.status == "degraded" and r.is_degraded for r in missing_receipts)

    for pack_id in ("blood-check", "blood-test", "retire-and-prune"):
        healthy = diagnose_pack_health(
            pack_id,
            probe_receipt={
                "skill_id": pack_id,
                "ok": True,
                "exit_code": 0,
                "provenance": PROVENANCE_S0_DETERMINISTIC,
            },
        )
        assert healthy.status == "healthy"
        assert healthy.is_degraded is False
