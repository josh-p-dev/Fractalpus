from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.selector_migration.migrator import (
    RecoveryProposal,
    SelectorDriftError,
    ShadowReplayResult,
    heal_and_migrate_selector,
    run_smartscript_with_migrations,
)
from fractalpus.ghost_hands.selector_migration.registry import (
    MigrationNotFoundError,
    MigrationStateError,
    SelectorMigrationRegistry,
    StoreIntegrityError,
    verify_store,
)
from fractalpus.ghost_hands.selector_migration.rollback import (
    rollback_migration,
    verify_backup_snapshot,
)


def _write_json(path: Path, payload: dict[str, Any]) -> bytes:
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _make_multi_script_fixture(scripts_dir: Path, old_sel: str) -> dict[str, bytes]:
    script_a = {
        "name": "checkout_primary",
        "steps": [
            {"action": "click", "selector": old_sel},
            {"action": "click", "css_selector": old_sel},
            {"action": "click", "data_testid": old_sel},
            {"action": "fill", "selector": "#unrelated-keep-me"},
        ],
    }
    script_b = {
        "name": "checkout_nested",
        "steps": [
            {
                "action": "click",
                "args": {
                    "selector": old_sel,
                    "css_selector": old_sel,
                    "data_testid": old_sel,
                    "other": "#unrelated-arg",
                },
            },
            {"action": "click", "params": {"selector": old_sel}},
            {"action": "click", "target": {"selector": old_sel}},
        ],
    }
    path_a = scripts_dir / "checkout_primary.json"
    path_b = scripts_dir / "nested" / "checkout_nested.json"
    return {
        str(path_a): _write_json(path_a, script_a),
        str(path_b): _write_json(path_b, script_b),
    }


def _extract_step_selector(step: dict[str, Any]) -> str | None:
    for key in ("selector", "css_selector", "data_testid"):
        val = step.get(key)
        if isinstance(val, str):
            return val
    for container in ("args", "params", "target"):
        sub = step.get(container)
        if isinstance(sub, dict):
            for key in ("selector", "css_selector", "data_testid"):
                val = sub.get(key)
                if isinstance(val, str):
                    return val
    return None


def test_full_drift_recovery_and_zero_cost_replay(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    scripts_dir = tmp_path / "scripts"
    old_sel = "#submit-btn-old"
    new_sel = "#submit-btn-new"
    _make_multi_script_fixture(scripts_dir, old_sel)
    script_a = scripts_dir / "checkout_primary.json"
    script_b = scripts_dir / "nested" / "checkout_nested.json"

    stub_calls = 0

    def stub_jev_recovery(app_id: str, app_version: str, missing_selector: str) -> RecoveryProposal:
        nonlocal stub_calls
        stub_calls += 1
        assert app_id == "billing-web"
        assert app_version == "build-hash-001"
        assert missing_selector == old_sel
        return RecoveryProposal(
            new_selector=new_sel,
            confidence=0.98,
            verified_jev_receipt_id="jev-receipt-001",
            cost_usd=0.0025,
        )

    def shadow_replay_ok(src: str, dst: str, record: Any) -> ShadowReplayResult:
        assert src == old_sel
        assert dst == new_sel
        assert record.new_selector == new_sel
        return ShadowReplayResult(passed=True, reason="element visible and clickable")

    def step_executor(step: dict[str, Any], selector: str) -> dict[str, Any]:
        if selector == old_sel:
            raise SelectorDriftError(f"Selector not found: {selector}")
        return {"ok": True, "selector": selector, "action": step["action"]}

    first_run = run_smartscript_with_migrations(
        script_a,
        app_id="billing-web",
        app_version_or_hash="build-hash-001",
        step_executor=step_executor,
        scripts_dir=scripts_dir,
        store_dir=store_dir,
        recovery_fn=stub_jev_recovery,
        shadow_replay_fn=shadow_replay_ok,
    )
    assert first_run.ok is True
    assert first_run.jev_invoked is True
    assert first_run.jev_calls == 1
    assert stub_calls == 1
    assert first_run.migration_id is not None

    # Verify backup snapshot manifest and files exist
    backup_dir = store_dir / "backups" / first_run.migration_id
    manifest_path = backup_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["migration_id"] == first_run.migration_id
    assert len(manifest["files"]) == 2
    for entry in manifest["files"]:
        assert (backup_dir / entry["backup_file"]).is_file()

    # Verify registry state
    registry = SelectorMigrationRegistry(store_dir)
    rec = registry.get_migration(first_run.migration_id)
    assert rec.status == "applied"
    assert rec.shadow_replay_passed is True

    # Verify all selector positions were upgraded and unrelated selectors untouched
    data_a = json.loads(script_a.read_text(encoding="utf-8"))
    assert data_a["steps"][0]["selector"] == new_sel
    assert data_a["steps"][1]["css_selector"] == new_sel
    assert data_a["steps"][2]["data_testid"] == new_sel
    assert data_a["steps"][3]["selector"] == "#unrelated-keep-me"

    data_b = json.loads(script_b.read_text(encoding="utf-8"))
    assert data_b["steps"][0]["args"]["selector"] == new_sel
    assert data_b["steps"][0]["args"]["css_selector"] == new_sel
    assert data_b["steps"][0]["args"]["data_testid"] == new_sel
    assert data_b["steps"][0]["args"]["other"] == "#unrelated-arg"
    assert data_b["steps"][1]["params"]["selector"] == new_sel
    assert data_b["steps"][2]["target"]["selector"] == new_sel

    # Subsequent run executes deterministically at $0 with zero Jev Vision calls
    second_run = run_smartscript_with_migrations(
        script_a,
        app_id="billing-web",
        app_version_or_hash="build-hash-001",
        step_executor=step_executor,
        scripts_dir=scripts_dir,
        store_dir=store_dir,
        recovery_fn=stub_jev_recovery,
        shadow_replay_fn=shadow_replay_ok,
    )
    assert second_run.ok is True
    assert second_run.jev_invoked is False
    assert second_run.jev_calls == 0
    assert second_run.cost_usd == 0.0
    assert stub_calls == 1


def test_failed_shadow_replay_is_fail_closed(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    scripts_dir = tmp_path / "scripts"
    originals = _make_multi_script_fixture(scripts_dir, "#old-btn")

    def recovery_fn(app_id: str, app_version: str, old_sel: str) -> RecoveryProposal:
        return RecoveryProposal(
            new_selector="#wrong-btn",
            confidence=0.42,
            verified_jev_receipt_id="jev-receipt-fail",
        )

    def shadow_replay_fail(src: str, dst: str, record: Any) -> ShadowReplayResult:
        return ShadowReplayResult(passed=False, reason="shadow DOM mismatch")

    result = heal_and_migrate_selector(
        "billing-web",
        "build-hash-002",
        "#old-btn",
        scripts_dir=scripts_dir,
        recovery_fn=recovery_fn,
        shadow_replay_fn=shadow_replay_fail,
        store_dir=store_dir,
    )
    assert result.applied is False
    assert result.status == "failed"

    for path_str, expected_bytes in originals.items():
        assert Path(path_str).read_bytes() == expected_bytes

    rec = SelectorMigrationRegistry(store_dir).get_migration(result.migration_id)
    assert rec.status == "failed"
    assert rec.error is not None and "mismatch" in rec.error.lower()


def test_atomic_rollback_and_integrity_guards(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    scripts_dir = tmp_path / "scripts"
    old_sel = "#pay-now-old"
    new_sel = "#pay-now-new"
    originals = _make_multi_script_fixture(scripts_dir, old_sel)

    apply_res = heal_and_migrate_selector(
        "shop-app",
        "build-hash-003",
        old_sel,
        scripts_dir=scripts_dir,
        recovery_fn=lambda a, v, s: (new_sel, 0.99, "jev-receipt-rb"),
        shadow_replay_fn=lambda o, n, r: True,
        store_dir=store_dir,
    )
    assert apply_res.applied is True
    mid = apply_res.migration_id

    snap_before = verify_backup_snapshot(mid, store_dir=store_dir, scripts_dir=scripts_dir)
    assert snap_before["ok"] is True

    # Tamper check on a separate migration: rollback must fail closed BEFORE mutating targets
    rb_res = rollback_migration(mid, store_dir=store_dir, scripts_dir=scripts_dir)
    assert rb_res.status == "rolled_back"
    assert rb_res.rolled_back_utc

    for path_str, expected_bytes in originals.items():
        assert Path(path_str).read_bytes() == expected_bytes

    snap_after = verify_backup_snapshot(mid, store_dir=store_dir, scripts_dir=scripts_dir)
    assert snap_after["ok"] is True

    rec = SelectorMigrationRegistry(store_dir).get_migration(mid)
    assert rec.status == "rolled_back"
    assert rec.rolled_back_utc is not None

    with pytest.raises(MigrationStateError):
        rollback_migration(mid, store_dir=store_dir, scripts_dir=scripts_dir)

    with pytest.raises(MigrationNotFoundError):
        rollback_migration("mig-does-not-exist", store_dir=store_dir, scripts_dir=scripts_dir)

    # Now apply a second migration, tamper with its backup file, verify StoreIntegrityError
    apply_res2 = heal_and_migrate_selector(
        "shop-app",
        "build-hash-004",
        old_sel,
        scripts_dir=scripts_dir,
        recovery_fn=lambda a, v, s: (new_sel, 0.97, "jev-receipt-tamper"),
        shadow_replay_fn=lambda o, n, r: True,
        store_dir=store_dir,
    )
    assert apply_res2.applied is True
    mid2 = apply_res2.migration_id
    upgraded_bytes = {p: Path(p).read_bytes() for p in originals}

    backup_dir2 = store_dir / "backups" / mid2
    manifest2 = json.loads((backup_dir2 / "manifest.json").read_text(encoding="utf-8"))
    tampered_backup = backup_dir2 / manifest2["files"][0]["backup_file"]
    tampered_backup.write_bytes(b"CORRUPTED-BACKUP-BYTES")

    with pytest.raises(StoreIntegrityError):
        rollback_migration(mid2, store_dir=store_dir, scripts_dir=scripts_dir)

    for path_str, expected_upgraded in upgraded_bytes.items():
        assert Path(path_str).read_bytes() == expected_upgraded


def test_persistence_versioning_and_verify_store(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    reg = SelectorMigrationRegistry(store_dir)

    r1 = reg.record_migration(
        "crm-app",
        "v-alpha",
        "#save",
        "#save-v1",
        0.91,
        "jev-r1",
        shadow_replay_passed=True,
        status="verified",
    )
    r2 = reg.record_migration(
        "crm-app",
        "v-beta",
        "#save",
        "#save-v2",
        0.95,
        "jev-r2",
        shadow_replay_passed=True,
        status="verified",
    )

    # Reload from disk via a fresh instance
    reloaded = SelectorMigrationRegistry(store_dir)
    assert reloaded.lookup_migration("crm-app", "v-alpha", "#save").migration_id == r1.migration_id
    assert reloaded.lookup_migration("crm-app", "v-beta", "#save").migration_id == r2.migration_id
    assert reloaded.lookup_migration("crm-app", "v-gamma", "#save") is None

    healthy = verify_store(store_dir=store_dir)
    assert healthy["ok"] is True
    assert healthy["record_count"] == 2

    # Invalid status caught by verify_store
    snapshot_path = store_dir / "migrations.json"
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    data["records"][0]["status"] = "bogus-status"
    snapshot_path.write_text(json.dumps(data), encoding="utf-8")
    bad_status = verify_store(store_dir=store_dir)
    assert bad_status["ok"] is False
    assert bad_status["errors"]

    # Corrupted JSON caught by verify_store
    snapshot_path.write_text("{not valid json", encoding="utf-8")
    corrupt = verify_store(store_dir=store_dir)
    assert corrupt["ok"] is False
    assert corrupt["errors"]


def test_thread_safety_concurrent_records(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    reg = SelectorMigrationRegistry(store_dir)
    total = 24

    def _worker(i: int) -> str:
        rec = reg.record_migration(
            "thread-app",
            f"ver-{i}",
            f"#old-{i}",
            f"#new-{i}",
            0.9,
            f"jev-thread-{i}",
        )
        return rec.migration_id

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(_worker, range(total)))

    assert len(set(ids)) == total
    report = verify_store(store_dir=store_dir)
    assert report["ok"] is True
    assert report["record_count"] == total


def test_cli_selector_migrations_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store_dir = tmp_path / "cli_store"
    scripts_dir = tmp_path / "cli_scripts"
    old_sel = "#cli-old"
    new_sel = "#cli-new"
    originals = _make_multi_script_fixture(scripts_dir, old_sel)

    # list empty
    rc = cli_main(["selector-migrations", "list", "--store-dir", str(store_dir), "--json"])
    assert rc == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["migrations"] == []

    # apply without --shadow-passed fails closed and leaves files untouched
    rc = cli_main(
        [
            "selector-migrations",
            "apply",
            "--store-dir",
            str(store_dir),
            "--scripts-dir",
            str(scripts_dir),
            "--app-id",
            "cli-app",
            "--app-version",
            "cli-ver-1",
            "--old-selector",
            old_sel,
            "--new-selector",
            new_sel,
            "--confidence",
            "0.94",
            "--jev-receipt-id",
            "jev-cli-no-shadow",
            "--json",
        ]
    )
    assert rc == 1
    capsys.readouterr()
    for path_str, expected_bytes in originals.items():
        assert Path(path_str).read_bytes() == expected_bytes

    # apply with --shadow-passed succeeds and upgrades files
    rc = cli_main(
        [
            "selector-migrations",
            "apply",
            "--store-dir",
            str(store_dir),
            "--scripts-dir",
            str(scripts_dir),
            "--app-id",
            "cli-app",
            "--app-version",
            "cli-ver-1",
            "--old-selector",
            old_sel,
            "--new-selector",
            new_sel,
            "--confidence",
            "0.96",
            "--jev-receipt-id",
            "jev-cli-ok",
            "--shadow-passed",
            "--json",
        ]
    )
    assert rc == 0
    applied_payload = json.loads(capsys.readouterr().out)
    assert applied_payload["result"]["applied"] is True
    mid = applied_payload["result"]["migration_id"]

    # list populated
    rc = cli_main(["selector-migrations", "list", "--store-dir", str(store_dir), "--json"])
    assert rc == 0
    listed_payload = json.loads(capsys.readouterr().out)
    assert len(listed_payload["migrations"]) == 2

    # verify healthy applied store
    rc = cli_main(
        [
            "selector-migrations",
            "verify",
            "--store-dir",
            str(store_dir),
            "--scripts-dir",
            str(scripts_dir),
            "--json",
        ]
    )
    assert rc == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True

    # rollback restores exact original bytes
    rc = cli_main(
        [
            "selector-migrations",
            "rollback",
            mid,
            "--store-dir",
            str(store_dir),
            "--scripts-dir",
            str(scripts_dir),
            "--json",
        ]
    )
    assert rc == 0
    rb_payload = json.loads(capsys.readouterr().out)
    assert rb_payload["result"]["status"] == "rolled_back"
    for path_str, expected_bytes in originals.items():
        assert Path(path_str).read_bytes() == expected_bytes

    # verify healthy rolled-back store
    rc = cli_main(
        [
            "selector-migrations",
            "verify",
            "--store-dir",
            str(store_dir),
            "--scripts-dir",
            str(scripts_dir),
            "--json",
        ]
    )
    assert rc == 0
    verify_after = json.loads(capsys.readouterr().out)
    assert verify_after["ok"] is True
