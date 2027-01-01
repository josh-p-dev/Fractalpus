"""Behavioral tests for WY-3 (#7344): drift churn prevention & store GC reconciliation."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _write_version_artifacts,
    generate_script_source,
    mint_patched_version,
    refresh_capability_index,
)
from fractalpus.smartscripts.store_gc import run_store_gc


def _make_manifest(skill_id: str = "demo-skill", version: int = 1, action: str = "echo-step") -> SmartScriptManifest:
    steps = [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action=action,
            params={"argv": ["python", "-c", "print('ok')"]},
        )
    ]
    return SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=version,
        steps=steps,
        provenance="live_execution",
        verified_run_count=2,
        compiled_at_utc="2026-12-31T00:00:00Z",
        script_filename=f"v{version}_script.py",
    )


def test_identical_recompile_does_not_mint_new_versions(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    m1 = _make_manifest("fleet-demo", version=1)
    src1 = generate_script_source(m1, store_dir=store)
    sp1, mp1 = _write_version_artifacts(store, m1, src1)

    for _ in range(5):
        dup = _make_manifest("fleet-demo", version=1)
        dup_src = generate_script_source(dup, store_dir=store)
        sp_next, mp_next = _write_version_artifacts(store, dup, dup_src)
        assert sp_next == sp1
        assert mp_next == mp1
        assert dup.version == 1

    skill_dir = store / "fleet-demo"
    manifests = sorted(p.name for p in skill_dir.glob("v*.manifest.json"))
    assert manifests == ["v1.manifest.json"]


def test_noop_missing_target_symbol_heal_does_not_bump_version(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    m1 = _make_manifest("blood-check", version=1)
    src1 = generate_script_source(m1, store_dir=store)
    _write_version_artifacts(store, m1, src1)

    # Identical steps with missing_target_symbol drift reason must not mint v2.
    same_steps = list(m1.steps)
    out_m, out_sp, out_mp = mint_patched_version(
        m1,
        same_steps,
        out_dir=store,
        heal_reason="drift:missing_target_symbol",
        heal_patch={"drift_kinds": ["missing_target_symbol"]},
    )
    assert out_m.version == 1
    assert out_sp.name == "v1_script.py"
    assert out_mp.name == "v1.manifest.json"

    # Genuine step change must still mint v2.
    changed_steps = [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="updated-step",
            params={"argv": ["python", "-c", "print('v2')"]},
        )
    ]
    v2_m, v2_sp, v2_mp = mint_patched_version(
        m1,
        changed_steps,
        out_dir=store,
        heal_reason="step_update",
        heal_patch={"changed": True},
    )
    assert v2_m.version == 2
    assert v2_sp.name == "v2_script.py"
    assert v2_mp.name == "v2.manifest.json"


def test_store_gc_prunes_superseded_versions_and_preserves_active(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    prev = _make_manifest("churn-skill", version=1, action="step-1")
    _write_version_artifacts(store, prev, generate_script_source(prev, store_dir=store))
    for idx in range(2, 8):
        next_steps = [
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action=f"step-{idx}",
                params={"argv": ["python", "-c", f"print({idx})"]},
            )
        ]
        prev, _, _ = mint_patched_version(
            prev,
            next_steps,
            out_dir=store,
            heal_reason=f"change-{idx}",
            heal_patch={"idx": idx},
        )

    skill_dir = store / "churn-skill"
    assert len(list(skill_dir.glob("v*.manifest.json"))) == 7

    report = run_store_gc(store, retain_versions=3, dry_run=False)
    assert report["ok"] is True
    remaining = sorted(p.name for p in skill_dir.glob("v*.manifest.json"))
    assert remaining == ["v5.manifest.json", "v6.manifest.json", "v7.manifest.json"]
    active_data = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert active_data["active_version"] == 7
    assert active_data["versions"] == [5, 6, 7]


def test_store_gc_compacts_pending_notices(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    store.mkdir(parents=True)
    notices = [{"id": f"n-{i}", "msg": "notice" * 10} for i in range(100)]
    acked = [f"n-{i}" for i in range(80)]
    notices_path = store / "pending_pre_invocation_notices.json"
    notices_path.write_text(
        json.dumps({"schema_version": "1.0", "notices": notices, "acked_ids": acked}),
        encoding="utf-8",
    )

    report = run_store_gc(store, retain_notices=10, retain_acked_ids=15, dry_run=False)
    assert report["notices_compacted"]["compacted"] == 1
    assert report["notices_compacted"]["before_notices"] == 100
    assert report["notices_compacted"]["after_notices"] == 10

    after = json.loads(notices_path.read_text(encoding="utf-8"))
    assert len(after["notices"]) == 10
    assert len(after["acked_ids"]) == 15
    assert after["notices"][-1]["id"] == "n-99"


def test_store_gc_reconciles_active_health_and_stale_index(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    m1 = _make_manifest("blood-test", version=1)
    _write_version_artifacts(store, m1, generate_script_source(m1, store_dir=store))

    skill_dir = store / "blood-test"
    # Simulate split-brain: active.json says degraded=False while health.json says degraded=True.
    active_path = skill_dir / "active.json"
    active_data = json.loads(active_path.read_text(encoding="utf-8"))
    active_data["degraded"] = False
    active_data["health_state"] = "healthy"
    active_path.write_text(json.dumps(active_data), encoding="utf-8")
    (skill_dir / "health.json").write_text(
        json.dumps({"degraded": True, "health_state": "degraded"}),
        encoding="utf-8",
    )

    # Simulate stale capability_index.json.
    index_path = store / "capability_index.json"
    refresh_capability_index(store)
    idx_data = json.loads(index_path.read_text(encoding="utf-8"))
    idx_data["stale"] = True
    index_path.write_text(json.dumps(idx_data), encoding="utf-8")

    report = run_store_gc(store, dry_run=False)
    assert "blood-test" in report["health_reconciled"]
    assert report["index_rebuilt"] is True

    reconciled_active = json.loads(active_path.read_text(encoding="utf-8"))
    assert reconciled_active["degraded"] is True
    assert reconciled_active["health_state"] == "degraded"

    rebuilt_idx = json.loads(index_path.read_text(encoding="utf-8"))
    assert rebuilt_idx["stale"] is False
    # Degraded skill must be excluded from the rebuilt healthy capability index.
    assert rebuilt_idx["skills"] == []
