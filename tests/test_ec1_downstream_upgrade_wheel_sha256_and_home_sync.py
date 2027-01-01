"""Tests for EC-1 #8719: default upgrade runner wheel SHA-256 verification and legacy home state dual-sync."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.subsystems.downstream_auto_upgrade import (
    run_downstream_auto_upgrade_tick,
)
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau


def _make_fake_wheel(directory: Path, name: str = "fractalpus-5.21.63-py3-none-any.whl", payload: bytes = b"wheel-bytes-ok") -> tuple[Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / name
    wheel.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest().lower()
    return wheel, digest


def _write_sha256sums(directory: Path, wheel_name: str, digest: str, filename: str = "SHA256SUMS.txt") -> Path:
    manifest = directory / filename
    manifest.write_text(f"{digest}  {wheel_name}\n", encoding="utf-8")
    return manifest


def _fake_completed_proc(payload: dict[str, Any], returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["python", "-m", "fractalpus", "upgrade"],
        returncode=returncode,
        stdout=json.dumps(payload),
        stderr=stderr,
    )


def _setup_downstream_repo(tmp_path: Path, *, lock_version: str = "5.21.62", home_version: str = "5.7.2") -> tuple[Path, Path, Path]:
    repo = tmp_path / "downstream_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "verify_canary": True}}),
        encoding="utf-8",
    )
    (ops / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "installed_version": lock_version,
                "version": lock_version,
                "plugin_version": lock_version,
            }
        ),
        encoding="utf-8",
    )
    user_home_state_dir = tmp_path / "fake_home_fractalpus"
    user_home_state_dir.mkdir(parents=True, exist_ok=True)
    home_state = user_home_state_dir / dau.STATE_FILENAME
    home_state.write_text(
        json.dumps({"installed_version": home_version, "version": home_version}),
        encoding="utf-8",
    )
    user_cfg = user_home_state_dir / "config.json"
    user_cfg.write_text(json.dumps({}), encoding="utf-8")
    return repo, user_home_state_dir, user_cfg


def _assert_no_utf8_bom(path: Path) -> bytes:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected UTF-8 BOM in {path}"
    return raw


def test_default_upgrade_runner_verifies_wheel_via_sha256sums_when_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel, digest = _make_fake_wheel(tmp_path / "dist")
    _write_sha256sums(tmp_path / "dist", wheel.name, digest)

    # Simulate subprocess returning ok=True with omitted/blank wheel verification fields.
    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _fake_completed_proc(
            {
                "ok": True,
                "changed": True,
                "installed_version": "5.21.63",
                "canary_ok": True,
                "wheel_sha256": "",
                "verified_wheel_path": "",
            }
        )

    monkeypatch.setattr(dau.subprocess, "run", fake_run)
    res = dau._default_upgrade_runner("v5.21.63", wheel_path=wheel)
    assert res["ok"] is True
    assert res["wheel_sha256_verified"] is True
    assert res["wheel_sha256"] == digest
    assert res["verified_wheel_path"] == str(wheel)
    assert res["error"] == ""


def test_default_upgrade_runner_preserves_valid_receipt_and_rejects_expected_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel, digest = _make_fake_wheel(tmp_path / "dist")
    other_digest = "a" * 64

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _fake_completed_proc(
            {
                "ok": True,
                "changed": True,
                "installed_version": "5.21.63",
                "canary_ok": True,
                "wheel_sha256": digest,
                "verified_wheel_path": str(wheel),
                "wheel_sha256_verified": True,
            }
        )

    monkeypatch.setattr(dau.subprocess, "run", fake_run)
    ok_res = dau._default_upgrade_runner("v5.21.63", expected_sha256=digest)
    assert ok_res["ok"] is True
    assert ok_res["wheel_sha256_verified"] is True
    assert ok_res["wheel_sha256"] == digest
    assert ok_res["verified_wheel_path"] == str(wheel)

    bad_res = dau._default_upgrade_runner("v5.21.63", expected_sha256=other_digest)
    assert bad_res["ok"] is False
    assert bad_res["wheel_sha256_verified"] is False
    assert bad_res["wheel_sha256"] == ""
    assert bad_res["verified_wheel_path"] == ""
    assert "sha256_mismatch" in bad_res["error"]


def test_default_upgrade_runner_fails_closed_on_mismatched_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel, _actual_digest = _make_fake_wheel(tmp_path / "dist", payload=b"tampered-wheel")
    _write_sha256sums(tmp_path / "dist", wheel.name, "0" * 64)

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _fake_completed_proc(
            {
                "ok": True,
                "changed": True,
                "installed_version": "5.21.63",
                "canary_ok": True,
            }
        )

    monkeypatch.setattr(dau.subprocess, "run", fake_run)
    res = dau._default_upgrade_runner("v5.21.63", wheel_path=wheel)
    assert res["ok"] is False
    assert res["wheel_sha256_verified"] is False
    assert res["wheel_sha256"] == ""
    assert res["verified_wheel_path"] == ""
    assert "sha256_mismatch" in res["error"]


def test_default_upgrade_runner_fails_closed_on_missing_manifest_or_wheel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel, _digest = _make_fake_wheel(tmp_path / "no_manifest")

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _fake_completed_proc(
            {
                "ok": True,
                "changed": True,
                "installed_version": "5.21.63",
                "canary_ok": True,
            }
        )

    monkeypatch.setattr(dau.subprocess, "run", fake_run)
    no_manifest = dau._default_upgrade_runner("v5.21.63", wheel_path=wheel)
    assert no_manifest["ok"] is False
    assert no_manifest["wheel_sha256_verified"] is False
    assert no_manifest["error"] == "missing_checksum_manifest"

    missing_wheel = dau._default_upgrade_runner(
        "v5.21.63",
        wheel_path=tmp_path / "does_not_exist.whl",
        expected_sha256="b" * 64,
    )
    assert missing_wheel["ok"] is False
    assert missing_wheel["wheel_sha256_verified"] is False
    assert missing_wheel["error"] == "missing_verified_wheel_path"


def test_run_downstream_auto_upgrade_happy_path_dual_syncs_lock_and_home_bomless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, home_state_dir, user_cfg = _setup_downstream_repo(tmp_path, lock_version="5.21.62", home_version="5.7.2")
    wheel, digest = _make_fake_wheel(tmp_path / "release_assets")
    _write_sha256sums(tmp_path / "release_assets", wheel.name, digest)

    monkeypatch.setattr(dau, "default_user_state_dir", lambda: home_state_dir)
    monkeypatch.setattr(dau, "prune_stale_repos_registry", lambda *a, **kw: {"ok": True, "pruned": 0})

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _fake_completed_proc(
            {
                "ok": True,
                "changed": True,
                "installed_version": "5.21.63",
                "canary_ok": True,
                "wheel_sha256": "",
                "verified_wheel_path": "",
            }
        )

    monkeypatch.setattr(dau.subprocess, "run", fake_run)

    receipt = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        installed_version="5.21.62",
        staged_wheel_path=wheel,
        expected_wheel_sha256=digest,
        pre_swap_canary=lambda: {"ok": True, "canary_ok": True},
        fetch_fn=lambda **kw: {
            "ok": True,
            "tag": "v5.21.63",
            "version": "5.21.63",
            "wheel_sha256_verified": True,
            "wheel_sha256": digest,
        },
        now=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert receipt["status"] == "upgraded"
    assert receipt["wheel_sha256_verified"] is True
    assert receipt["wheel_sha256"] == digest
    assert receipt["verified_wheel_path"] == str(wheel)
    assert receipt["installed_version"] == "5.21.63"

    lock_path = repo / ".ops" / "fractalpus.lock.json"
    lock_data = json.loads(_assert_no_utf8_bom(lock_path).decode("utf-8"))
    assert lock_data["installed_version"] == "5.21.63"

    home_state = home_state_dir / dau.STATE_FILENAME
    home_data = json.loads(_assert_no_utf8_bom(home_state).decode("utf-8"))
    assert home_data["installed_version"] == "5.21.63"
    assert home_data["wheel_sha256_verified"] is True
    assert home_data["wheel_sha256"] == digest
    assert home_data["verified_wheel_path"] == str(wheel)


def test_run_downstream_auto_upgrade_hash_mismatch_does_not_advance_lock_or_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, home_state_dir, user_cfg = _setup_downstream_repo(tmp_path, lock_version="5.21.62", home_version="5.7.2")
    wheel, _digest = _make_fake_wheel(tmp_path / "release_assets", payload=b"bad-bytes")
    bad_expected = "f" * 64

    monkeypatch.setattr(dau, "default_user_state_dir", lambda: home_state_dir)
    monkeypatch.setattr(dau, "prune_stale_repos_registry", lambda *a, **kw: {"ok": True, "pruned": 0})

    receipt = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        installed_version="5.21.62",
        staged_wheel_path=wheel,
        expected_wheel_sha256=bad_expected,
        fetch_fn=lambda **kw: {
            "ok": True,
            "tag": "v5.21.63",
            "version": "5.21.63",
            "wheel_sha256_verified": True,
            "wheel_sha256": bad_expected,
        },
        now=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert receipt["status"] == "failed"
    assert receipt["sha256_mismatch"] is True
    assert receipt["installed_version"] == "5.21.62"

    lock_data = json.loads((repo / ".ops" / "fractalpus.lock.json").read_text(encoding="utf-8"))
    assert lock_data["installed_version"] == "5.21.62"

    home_data = json.loads((home_state_dir / dau.STATE_FILENAME).read_text(encoding="utf-8"))
    assert home_data["installed_version"] == "5.7.2"


def test_run_downstream_auto_upgrade_up_to_date_dual_syncs_stale_home_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, home_state_dir, user_cfg = _setup_downstream_repo(tmp_path, lock_version="5.21.62", home_version="5.7.2")
    monkeypatch.setattr(dau, "default_user_state_dir", lambda: home_state_dir)
    monkeypatch.setattr(dau, "prune_stale_repos_registry", lambda *a, **kw: {"ok": True, "pruned": 0})

    receipt = dau.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        installed_version="5.21.62",
        fetch_fn=lambda **kw: {
            "ok": True,
            "tag": "v5.21.62",
            "version": "5.21.62",
            "wheel_sha256_verified": True,
            "wheel_sha256": "c" * 64,
        },
        now=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert receipt["status"] == "skipped"
    assert receipt["skipped_reason"] == "up_to_date"

    home_state = home_state_dir / dau.STATE_FILENAME
    home_data = json.loads(_assert_no_utf8_bom(home_state).decode("utf-8"))
    assert home_data["installed_version"] == "5.21.62"


def test_autopilot_tick_forwards_verified_wheel_path(monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.autopilot.subsystems.downstream_auto_upgrade as tick_mod

    monkeypatch.setattr(
        tick_mod,
        "run_downstream_auto_upgrade",
        lambda **kw: {
            "status": "upgraded",
            "installed_version": "5.21.63",
            "latest_version": "5.21.63",
            "wheel_sha256_verified": True,
            "wheel_sha256": "d" * 64,
            "verified_wheel_path": "dist/fractalpus-5.21.63-py3-none-any.whl",
        },
    )
    tick_res = run_downstream_auto_upgrade_tick(dry_run=True)
    assert tick_res["ok"] is True
    assert tick_res["wheel_sha256_verified"] is True
    assert tick_res["wheel_sha256"] == "d" * 64
    assert tick_res["verified_wheel_path"] == "dist/fractalpus-5.21.63-py3-none-any.whl"
