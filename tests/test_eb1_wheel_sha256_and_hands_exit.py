"""Tests for EB-1 #8708: 37-asset wheel SHA-256 verification, dual state sync, and hands capture exit code."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.subsystems.downstream_auto_upgrade import (
    run_downstream_auto_upgrade_tick,
)
from fractalpus.cli_fastpath import _hands_exit_code
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    _parse_checksum_manifest,
    _release_has_sha256_asset,
    run_downstream_auto_upgrade,
)

_WHEEL_NAME = "fractalpus-5.21.61-py3-none-any.whl"
_VALID_SHA256 = "dc2a363e4e821e826ea5d1f1bc8ea96a4e40abbaa903d64e5324c5f062f14e6e"
_OTHER_SHA256 = "0000000000000000000000000000000000000000000000000000000000000000"


def _build_37_asset_release(
    *,
    wheel_digest: str | None = f"sha256:{_VALID_SHA256}",
    include_sha256sums: bool = True,
    include_sha384sums: bool = True,
) -> dict[str, Any]:
    assets: list[dict[str, Any]] = []
    for i in range(34):
        assets.append(
            {
                "name": f"fractalpus-native-artifact-{i}.tar.gz",
                "browser_download_url": f"https://example.invalid/a-{i}.tar.gz",
            }
        )
    wheel_asset: dict[str, Any] = {
        "name": _WHEEL_NAME,
        "browser_download_url": f"https://example.invalid/{_WHEEL_NAME}",
    }
    if wheel_digest is not None:
        wheel_asset["digest"] = wheel_digest
    assets.append(wheel_asset)
    if include_sha256sums:
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            }
        )
    if include_sha384sums:
        assets.append(
            {
                "name": "SHA384SUMS",
                "browser_download_url": "https://example.invalid/SHA384SUMS",
            }
        )
    return {"tag_name": "v5.21.61", "assets": assets}


def test_37_asset_release_sha256_detection() -> None:
    body_inline = _build_37_asset_release(
        wheel_digest=f"sha256:{_VALID_SHA256}", include_sha256sums=False, include_sha384sums=False
    )
    assert _release_has_sha256_asset(body_inline) is True

    body_sha256sums = _build_37_asset_release(
        wheel_digest=None, include_sha256sums=True, include_sha384sums=False
    )
    assert _release_has_sha256_asset(body_sha256sums) is True

    body_sha384sums = _build_37_asset_release(
        wheel_digest=None, include_sha256sums=False, include_sha384sums=True
    )
    assert _release_has_sha256_asset(body_sha384sums) is True

    body_none = _build_37_asset_release(
        wheel_digest=None, include_sha256sums=False, include_sha384sums=False
    )
    assert _release_has_sha256_asset(body_none) is False


def test_parse_checksum_manifest_normalizes_and_fails_closed() -> None:
    manifest = (
        f"{_VALID_SHA256}  dist/{_WHEEL_NAME}\n"
        f"{_OTHER_SHA256}  ./other-package-1.0.0.tar.gz\n"
    )
    digest, err = _parse_checksum_manifest(manifest, _WHEEL_NAME)
    assert err == ""
    assert digest == _VALID_SHA256

    conflicting = (
        f"{_VALID_SHA256}  ./{_WHEEL_NAME}\n"
        f"{_OTHER_SHA256}  dist/{_WHEEL_NAME}\n"
    )
    digest, err = _parse_checksum_manifest(conflicting, _WHEEL_NAME)
    assert digest == ""
    assert err.startswith("conflicting_manifest_digest:")

    missing, err = _parse_checksum_manifest(
        f"{_OTHER_SHA256}  something-else.whl\n", _WHEEL_NAME
    )
    assert missing == ""
    assert err.startswith("wheel_not_in_manifest:")


def test_run_downstream_auto_upgrade_omitted_verified_uses_release_digest_and_dual_syncs(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "downstream-repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    user_state_path = tmp_path / "user-home" / "auto_upgrade_state.json"

    def _fake_fetch(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v5.21.61",
            "version": "5.21.61",
            "etag": '"etag-5.21.61"',
            "wheel_sha256_verified": True,
            "wheel_name": _WHEEL_NAME,
            "wheel_url": "",
            "wheel_sha256": _VALID_SHA256,
            "checksums_url": "",
            "assets": [],
            "error": "",
        }

    def _fake_upgrade(_target_ref: str, **_kwargs: Any) -> dict[str, Any]:
        # Mirrors upgrade_cmd.py omitting wheel_sha256_verified
        return {
            "ok": True,
            "returncode": 0,
            "changed": True,
            "installed_version": "5.21.61",
            "canary_ok": True,
            "canary_checks": [],
            "rolled_back": False,
            "wheel_sha256": "",
            "error": "",
        }

    cfg_path = ops_dir / "auto_upgrade_config.json"
    cfg_path.write_text(
        json.dumps({"enabled": True, "auto_upgrade": True, "verify_canary": True}),
        encoding="utf-8",
    )

    receipt = run_downstream_auto_upgrade(
        repo_root=repo_root,
        user_config_path=cfg_path,
        user_state_path=user_state_path,
        installed_version="5.21.59",
        force=True,
        fetch_fn=_fake_fetch,
        upgrade_runner=_fake_upgrade,
    )

    assert receipt["status"] == "upgraded"
    assert receipt["wheel_sha256_verified"] is True
    assert receipt["wheel_sha256"] == _VALID_SHA256

    repo_state_path = ops_dir / "auto_upgrade_state.json"
    for p in (repo_state_path, user_state_path):
        assert p.is_file()
        raw_bytes = p.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        data = json.loads(raw_bytes.decode("utf-8"))
        assert data["status"] == "upgraded"
        assert data["wheel_sha256"] == _VALID_SHA256
        assert data["wheel_sha256_verified"] is True


def test_run_downstream_auto_upgrade_fails_closed_on_explicit_false_and_mismatch(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "auto_upgrade_config.json"
    cfg_path.write_text(json.dumps({"enabled": True, "auto_upgrade": True}), encoding="utf-8")

    def _fetch(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v5.21.61",
            "version": "5.21.61",
            "etag": "",
            "wheel_sha256_verified": True,
            "wheel_sha256": _VALID_SHA256,
            "wheel_url": "",
            "error": "",
        }

    # Explicit False must fail closed
    rec_false = run_downstream_auto_upgrade(
        repo_root=repo_root,
        user_config_path=cfg_path,
        user_state_path=tmp_path / "u1.json",
        installed_version="5.21.59",
        force=True,
        fetch_fn=_fetch,
        upgrade_runner=lambda *_a, **_kw: {
            "ok": True,
            "changed": True,
            "installed_version": "5.21.61",
            "canary_ok": True,
            "wheel_sha256_verified": False,
            "wheel_sha256": _VALID_SHA256,
        },
    )
    assert rec_false["status"] == "failed"
    assert rec_false["error"] == "wheel_sha256_unverified"

    # Digest mismatch must fail closed even if caller sets wheel_sha256_verified=True
    rec_mismatch = run_downstream_auto_upgrade(
        repo_root=repo_root,
        user_config_path=cfg_path,
        user_state_path=tmp_path / "u2.json",
        installed_version="5.21.59",
        force=True,
        fetch_fn=_fetch,
        upgrade_runner=lambda *_a, **_kw: {
            "ok": True,
            "changed": True,
            "installed_version": "5.21.61",
            "canary_ok": True,
            "wheel_sha256_verified": True,
            "wheel_sha256": _OTHER_SHA256,
        },
    )
    assert rec_mismatch["status"] == "failed"
    assert rec_mismatch["error"] == "wheel_sha256_unverified"


def test_autopilot_subsystem_surfaces_wheel_sha256_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fractalpus.autopilot.subsystems.downstream_auto_upgrade.run_downstream_auto_upgrade",
        lambda **_kw: {
            "status": "upgraded",
            "installed_version": "5.21.61",
            "latest_version": "5.21.61",
            "wheel_sha256_verified": True,
            "wheel_sha256": _VALID_SHA256,
        },
    )
    out = run_downstream_auto_upgrade_tick()
    assert out["ok"] is True
    assert out["wheel_sha256_verified"] is True
    assert out["wheel_sha256"] == _VALID_SHA256


def test_hands_exit_code_capture_semantics() -> None:
    assert _hands_exit_code("capture", {"captured": True, "task_success": True}) == 0
    assert _hands_exit_code("capture", {"ok": True, "captured": True, "task_success": True}) == 0
    assert _hands_exit_code("capture", {"captured": False, "task_success": True}) == 1
    assert _hands_exit_code("capture", {"captured": True, "task_success": False}) == 1
    assert _hands_exit_code("capture", {"captured": True, "task_success": True, "ok": False}) == 1
    assert _hands_exit_code("capture", {"captured": True, "task_success": True, "error": "boom"}) == 1


@pytest.mark.skipif(
    shutil.which("ghost-hands-cli") is None,
    reason="ghost-hands-cli binary not installed in this environment",
)
def test_hands_capture_live_subprocess_exit_zero() -> None:
    worktree = str(Path(__file__).resolve().parents[1])
    env = os.environ.copy()
    env["PYTHONPATH"] = worktree
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "hands", "capture", "--hwnd", "owned-demo", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout.strip())
    assert data.get("ok") is True
    assert data.get("captured") is True
    assert data.get("task_success") is True
