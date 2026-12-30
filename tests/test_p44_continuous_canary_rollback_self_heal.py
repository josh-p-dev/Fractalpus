"""P44.4 continuous canary, automatic rollback, dirty-install self-healing, and receipt chain tests."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
    probe_install_integrity,
    resolve_plugin_backup_root,
    run_five_point_canary,
    verify_receipt_chain,
    write_upgrade_receipt,
)
from fractalpus.upgrade_cells.dirty_install_healer import (
    detect_dirty_install_states,
    heal_dirty_install,
)


def _make_valid_dist_info(sp_dir: Path, version: str = "7.61.0") -> Path:
    dist_info = sp_dir / f"fractalpus-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        encoding="utf-8",
    )
    return dist_info


def _make_broken_dist_info(sp_dir: Path, version: str = "7.60.0") -> Path:
    dist_info = sp_dir / f"fractalpus-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    # Intentionally omit METADATA
    return dist_info


def _make_stale_binary(bin_dir: Path, name: str = "fractalpus") -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(
        "#!/nonexistent/python/bin/python3.12\nimport sys\nprint('fractalpus')\n",
        encoding="utf-8",
    )
    return script


def _passing_probes() -> dict[str, Any]:
    return {
        "doctor": lambda: {"ok": True},
        "cli_version": lambda: {"ok": True},
        "mcp_handshake": lambda: {"ok": True},
        "hook_dry_run": lambda: {"ok": True},
        "bus_status": lambda: {"ok": True},
    }


def _make_failing_probes(fail_name: str) -> dict[str, Any]:
    probes = _passing_probes()
    probes[fail_name] = lambda: {"ok": False, "error": "boom"}
    return probes


# ---------------------------------------------------------------------------
# 1. Canary probe failure detection (broken wheel / editable shadow / stale binary)
# ---------------------------------------------------------------------------


def test_probe_install_integrity_detects_broken_wheel_missing_metadata(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    _make_broken_dist_info(sp_dir, "7.60.0")

    res = probe_install_integrity(site_packages_dirs=[sp_dir])
    assert res["ok"] is False
    assert len(res["broken_wheels"]) >= 1
    assert len(res["issues"]) >= 1


def test_probe_install_integrity_detects_dangling_pth(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir(parents=True)
    missing_target = tmp_path / "does-not-exist-src"
    (sp_dir / "fractalpus_editable.pth").write_text(str(missing_target) + "\n", encoding="utf-8")

    res = probe_install_integrity(site_packages_dirs=[sp_dir])
    assert res["ok"] is False
    assert len(res["broken_wheels"]) >= 1


def test_probe_install_integrity_detects_editable_shadow_with_wheel(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    src_dir = tmp_path / "editable-src"
    src_dir.mkdir(parents=True)
    _make_valid_dist_info(sp_dir, "7.61.0")
    (sp_dir / "__editable__.fractalpus-7.61.0.pth").write_text(
        str(src_dir) + "\n", encoding="utf-8"
    )

    res = probe_install_integrity(site_packages_dirs=[sp_dir])
    assert res["ok"] is False
    assert len(res["editable_shadows"]) >= 1


def test_probe_install_integrity_detects_plugins_shadow_backup_dir(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / ".fractalpus.backup.20261230").mkdir(parents=True)

    res = probe_install_integrity(plugins_dir=plugins_dir)
    assert res["ok"] is False
    assert len(res["editable_shadows"]) >= 1


def test_probe_install_integrity_detects_stale_binary(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _make_stale_binary(bin_dir, "fractalpus")

    res = probe_install_integrity(bin_dirs=[bin_dir])
    assert res["ok"] is False
    assert len(res["stale_binaries"]) >= 1


def test_run_five_point_canary_reports_failed_probe(tmp_path: Path) -> None:
    canary = run_five_point_canary(
        target_dir=tmp_path,
        probes=_make_failing_probes("mcp_handshake"),
    )
    assert canary["ok"] is False
    assert "mcp_handshake" in canary["failed_probes"]


# ---------------------------------------------------------------------------
# 2. Automatic rollback restoration on canary / integrity failure
# ---------------------------------------------------------------------------


def test_apply_upgrade_rolls_back_on_canary_failure(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    marker = live_dir / "version.txt"
    marker.write_text("v1\n", encoding="utf-8")
    receipt_path = tmp_path / "receipts" / "upgrade.jsonl"

    def _mutate_to_v2() -> None:
        (live_dir / "version.txt").write_text("v2\n", encoding="utf-8")
        (live_dir / "new_file.txt").write_text("v2-only\n", encoding="utf-8")

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        target_version="7.62.0",
        apply_fn=_mutate_to_v2,
        probes=_make_failing_probes("doctor"),
        receipt_path=receipt_path,
        rollback_on_failure=True,
    )
    assert receipt["ok"] is False
    assert receipt["rolled_back"] is True
    assert receipt["rollback_ok"] is True
    assert marker.read_text(encoding="utf-8") == "v1\n"
    assert not (live_dir / "new_file.txt").exists()


def test_apply_upgrade_rolls_back_on_dirty_site_packages_when_auto_heal_disabled(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    marker = live_dir / "version.txt"
    marker.write_text("v1\n", encoding="utf-8")
    sp_dir = tmp_path / "site-packages"
    _make_broken_dist_info(sp_dir, "7.60.0")
    receipt_path = tmp_path / "receipts" / "upgrade.jsonl"

    def _mutate_to_v2() -> None:
        (live_dir / "version.txt").write_text("v2\n", encoding="utf-8")

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        target_version="7.62.0",
        apply_fn=_mutate_to_v2,
        probes=_passing_probes(),
        receipt_path=receipt_path,
        site_packages_dirs=[sp_dir],
        auto_heal_on_dirty=False,
        rollback_on_failure=True,
    )
    assert receipt["ok"] is False
    assert receipt["rolled_back"] is True
    assert receipt["rollback_ok"] is True
    assert "install_integrity" in receipt["failed_probes"]
    assert marker.read_text(encoding="utf-8") == "v1\n"


# ---------------------------------------------------------------------------
# 3. Dirty-install shadow / stale-wheel / broken-wheel self-healing
# ---------------------------------------------------------------------------


def test_heal_dirty_install_removes_broken_shadow_and_stale_binary(
    tmp_path: Path, monkeypatch: Any
) -> None:
    @contextlib.contextmanager
    def _fake_lock(*_args: Any, **_kwargs: Any):
        yield (True, tmp_path / "upgrade.lock", None)

    monkeypatch.setattr(
        "fractalpus.upgrade_cells.dirty_install_healer._healer_upgrade_lock",
        _fake_lock,
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    sp_dir = tmp_path / "site-packages"
    src_dir = tmp_path / "editable-src"
    src_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    receipt_path = tmp_path / "receipts" / "heal.jsonl"

    _make_valid_dist_info(sp_dir, "7.61.0")
    broken_dist = _make_broken_dist_info(sp_dir, "7.60.0")
    shadow_pth = sp_dir / "__editable__.fractalpus-7.61.0.pth"
    shadow_pth.write_text(str(src_dir) + "\n", encoding="utf-8")
    stale_bin = _make_stale_binary(bin_dir, "fractalpus")

    before = detect_dirty_install_states(site_packages_dirs=[sp_dir], bin_dirs=[bin_dir])
    assert before["ok"] is False

    res = heal_dirty_install(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        site_packages_dirs=[sp_dir],
        bin_dirs=[bin_dir],
        run_doctor_check=False,
        dry_run=False,
        receipt_path=receipt_path,
    )
    assert res["dirty_states"]["before"]["ok"] is False
    assert res["dirty_states"]["after"]["ok"] is True
    assert not broken_dist.exists()
    assert not shadow_pth.exists()
    assert not stale_bin.exists()
    assert receipt_path.is_file()
    chain = verify_receipt_chain(receipt_path)
    assert chain["ok"] is True
    assert chain["count"] == 1


def test_apply_upgrade_auto_heals_dirty_install_and_succeeds(
    tmp_path: Path, monkeypatch: Any
) -> None:
    @contextlib.contextmanager
    def _fake_lock(*_args: Any, **_kwargs: Any):
        yield (True, tmp_path / "upgrade.lock", None)

    monkeypatch.setattr(
        "fractalpus.upgrade_cells.dirty_install_healer._healer_upgrade_lock",
        _fake_lock,
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    (live_dir / "version.txt").write_text("v1\n", encoding="utf-8")
    sp_dir = tmp_path / "site-packages"
    src_dir = tmp_path / "editable-src"
    src_dir.mkdir(parents=True)
    _make_valid_dist_info(sp_dir, "7.61.0")
    broken_dist = _make_broken_dist_info(sp_dir, "7.60.0")
    shadow_pth = sp_dir / "__editable__.fractalpus-7.61.0.pth"
    shadow_pth.write_text(str(src_dir) + "\n", encoding="utf-8")
    receipt_path = tmp_path / "receipts" / "upgrade.jsonl"

    def _mutate_to_v2() -> None:
        (live_dir / "version.txt").write_text("v2\n", encoding="utf-8")

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        target_version="7.62.0",
        apply_fn=_mutate_to_v2,
        probes=_passing_probes(),
        receipt_path=receipt_path,
        site_packages_dirs=[sp_dir],
        plugins_dir=plugins_dir,
        repo_root=repo_root,
        auto_heal_on_dirty=True,
        rollback_on_failure=True,
    )
    assert receipt["ok"] is True
    assert receipt["install_integrity"]["ok"] is True
    assert not broken_dist.exists()
    assert not shadow_pth.exists()
    assert (live_dir / "version.txt").read_text(encoding="utf-8") == "v2\n"


# ---------------------------------------------------------------------------
# 4. #5250 backup relocation preservation
# ---------------------------------------------------------------------------


def test_resolve_plugin_backup_root_stays_outside_plugins_dir(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)

    backup_root = resolve_plugin_backup_root(live_dir)
    expected = tmp_path / ".fractalpus-plugin-state" / "backups"
    assert backup_root == expected
    assert plugins_dir.resolve(strict=False) not in backup_root.resolve(strict=False).parents


def test_apply_upgrade_places_backup_under_plugin_state_outside_plugins(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    (live_dir / "version.txt").write_text("v1\n", encoding="utf-8")
    receipt_path = tmp_path / "receipts" / "upgrade.jsonl"

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        target_version="7.62.0",
        apply_fn=lambda: (live_dir / "version.txt").write_text("v2\n", encoding="utf-8"),
        probes=_passing_probes(),
        receipt_path=receipt_path,
    )
    assert receipt["ok"] is True
    backup_path = Path(receipt["backup_dir"])
    expected_root = (tmp_path / ".fractalpus-plugin-state" / "backups").resolve(strict=False)
    assert expected_root in backup_path.resolve(strict=False).parents or (
        backup_path.resolve(strict=False) == expected_root
    )
    assert plugins_dir.resolve(strict=False) not in backup_path.resolve(strict=False).parents


# ---------------------------------------------------------------------------
# 5. Immutable monotonic receipt logging
# ---------------------------------------------------------------------------


def test_immutable_monotonic_receipt_chain_and_tamper_detection(tmp_path: Path) -> None:
    receipt_path = tmp_path / "receipts" / "chain.jsonl"
    r1 = write_upgrade_receipt(receipt_path, {"event": "step_1", "ok": True})
    r2 = write_upgrade_receipt(receipt_path, {"event": "step_2", "ok": True})
    r3 = write_upgrade_receipt(receipt_path, {"event": "step_3", "ok": False})

    assert r1["receipt_seq"] == 1
    assert r1["prev_receipt_sha256"] == "0" * 64
    assert r2["receipt_seq"] == 2
    assert r2["prev_receipt_sha256"] == r1["receipt_sha256"]
    assert r3["receipt_seq"] == 3
    assert r3["prev_receipt_sha256"] == r2["receipt_sha256"]

    verified = verify_receipt_chain(receipt_path)
    assert verified["ok"] is True
    assert verified["count"] == 3
    assert verified["last_seq"] == 3
    assert verified["last_sha256"] == r3["receipt_sha256"]

    # Tamper with line 2 and verify chain fails
    lines = [ln for ln in receipt_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tampered = json.loads(lines[1])
    tampered["event"] = "tampered_step_2"
    lines[1] = json.dumps(tampered, separators=(",", ":"))
    receipt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tampered_check = verify_receipt_chain(receipt_path)
    assert tampered_check["ok"] is False
    assert len(tampered_check["errors"]) >= 1
