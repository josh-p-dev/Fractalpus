"""Security and fault-injection behavioral tests for Issue #4507.

Covers:
1. Missing SHA256SUMS.txt asset fails closed through _cmd_upgrade_from_github (pip never called).
2. Empty, malformed, missing-entry, and download-error SHA256SUMS.txt fail closed (pip never called).
3. Mismatched wheel SHA-256 digest fails closed (pip never called).
4. allow_unverified_source=True permits git+https for interactive upgrades; auto_upgrade=True forbids it.
5. downstream_auto_upgrade never passes --allow-unverified-source and rejects unverified receipts.
6. TOCTOU tampering between wheel resolution and pip_install_fn blocks pip_install_fn.
7. _pip_install_from_github re-verifies on-disk wheel digest and passes --require-hashes -r <file>.
8. Production _cmd_upgrade_from_github invokes apply_upgrade_with_canary_rollback and restores
   both plugin directory AND lockfile contents (and unlinks newly created lockfile) on failure.
9. Default canary contract emits ok=True, canary_ok=True, canary_checks, wheel_sha256,
   wheel_sha256_verified=True, verified_wheel_path and is accepted by downstream_auto_upgrade.
10. Windows locked-file OSError during restore_install_backup / apply_upgrade_with_canary_rollback
    never deletes unlocked sibling files, preserves temp backup on disk, and reports rollback_failed.
11. canary_fn() raising RuntimeError or returning invalid numeric/non-mapping result triggers
    full rollback (and preserves backup intact when restore fails).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _upgrade_github_helpers as gh_helpers
from fractalpus.commands.cli_cells import upgrade_github_cell as gh_cell
from fractalpus.upgrade_cells import canary_rollback, downstream_auto_upgrade

REPO_SLUG = "josh-p-dev/Fractalpus"
REF = "v5.4.0"
COMMIT_SHA = "a" * 40
WHEEL_NAME = "fractalpus-5.4.0-py3-none-any.whl"
WHEEL_BYTES = b"PK\x03\x04fake-verified-wheel-bytes-v5.4.0"
WHEEL_SHA256 = hashlib.sha256(WHEEL_BYTES).hexdigest()
WHEEL_URL = f"https://example.invalid/releases/{WHEEL_NAME}"
SUMS_URL = "https://example.invalid/releases/SHA256SUMS.txt"


class _FakeHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHTTPResponse:  # noqa: PYI034
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_args(
    repo_dir: Path,
    *,
    ref: str = REF,
    dry_run: bool = False,
    auto_upgrade: bool = False,
    allow_unverified_source: bool = False,
    json_out: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo_dir),
        ref=ref,
        dry_run=dry_run,
        auto_upgrade=auto_upgrade,
        allow_unverified_source=allow_unverified_source,
        all_repos=False,
        mode="copy",
        migrate_legacy=False,
        force=False,
        json=json_out,
    )


def _install_fake_release_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    release_payload: dict[str, Any],
    sums_bytes: bytes | Exception | None = None,
    wheel_bytes: bytes | Exception = WHEEL_BYTES,
) -> None:
    def _fake_urlopen(req: Any, timeout: float = 15) -> _FakeHTTPResponse:
        del timeout
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "/releases/tags/" in url:
            return _FakeHTTPResponse(json.dumps(release_payload).encode("utf-8"))
        if url == SUMS_URL:
            if isinstance(sums_bytes, Exception):
                raise sums_bytes
            if sums_bytes is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return _FakeHTTPResponse(sums_bytes)
        if url == WHEEL_URL:
            if isinstance(wheel_bytes, Exception):
                raise wheel_bytes
            return _FakeHTTPResponse(wheel_bytes)
        raise AssertionError(f"Unexpected URL fetched: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)


def _standard_release_payload(*, include_sums: bool = True, include_wheel: bool = True) -> dict[str, Any]:
    assets: list[dict[str, str]] = []
    if include_wheel:
        assets.append({"name": WHEEL_NAME, "browser_download_url": WHEEL_URL})
    if include_sums:
        assets.append({"name": "SHA256SUMS.txt", "browser_download_url": SUMS_URL})
    return {"assets": assets}


def _patch_common_cell_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pip_calls: list[tuple[str, dict[str, Any]]] | None = None,
    doctor_ok: bool = True,
    refresh_fn: Any = None,
    migrations_mod: Any = None,
    lock_version: str = "5.4.0",
) -> None:
    monkeypatch.setattr(
        gh_cell,
        "_resolve_github_ref",
        lambda repo, ref: {"ok": True, "repo": repo, "ref": ref, "commit_sha": COMMIT_SHA},
    )
    monkeypatch.setattr(gh_cell, "get_plugin_version", lambda *a, **k: lock_version)
    monkeypatch.setattr(
        gh_cell,
        "_resolve_upgrade_mode",
        lambda mode, **k: "copy",
    )
    if refresh_fn is None:
        monkeypatch.setattr(
            gh_cell,
            "_refresh_plugin_install",
            lambda **k: {"status": "updated", "reason": "ok", "changed": True},
        )
    else:
        monkeypatch.setattr(gh_cell, "_refresh_plugin_install", refresh_fn)
    monkeypatch.setattr(
        gh_cell,
        "_run_doctor_subprocess",
        lambda **k: {
            "ok": doctor_ok,
            "checks": [{"name": "core", "ok": doctor_ok, "detail": "ok" if doctor_ok else "fail"}],
        },
    )
    monkeypatch.setattr(gh_cell, "_try_load_migrations_module", lambda: migrations_mod)

    def _default_pip(spec: str, **kwargs: Any) -> tuple[bool, str]:
        if pip_calls is not None:
            pip_calls.append((spec, kwargs))
        return True, "Successfully installed fractalpus-5.4.0"

    monkeypatch.setattr(gh_cell, "_pip_install_from_github", _default_pip)


def test_missing_sha256sums_fails_closed_without_calling_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    pip_calls: list[tuple[str, dict[str, Any]]] = []
    _patch_common_cell_deps(monkeypatch, pip_calls=pip_calls)
    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=False),
    )

    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["error"] == "checksum_manifest_missing"
    assert payload["wheel_sha256_verified"] is False
    assert pip_calls == []


@pytest.mark.parametrize(
    ("sums_bytes", "expected_error_prefix"),
    [
        (b"   \n# comment only\n", "checksum_manifest_empty"),
        (b"not-a-valid-sha256  " + WHEEL_NAME.encode() + b"\n", f"checksum_entry_missing_or_malformed:{WHEEL_NAME}"),
        (f"{'b' * 64}  other-file.whl\n".encode(), f"checksum_entry_missing_or_malformed:{WHEEL_NAME}"),
        (urllib.error.URLError("network down"), "checksum_manifest_download_failed:"),
    ],
)
def test_bad_sha256sums_manifest_fails_closed_without_calling_pip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sums_bytes: bytes | Exception,
    expected_error_prefix: str,
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    pip_calls: list[tuple[str, dict[str, Any]]] = []
    _patch_common_cell_deps(monkeypatch, pip_calls=pip_calls)
    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=True),
        sums_bytes=sums_bytes,
    )

    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert str(payload["error"]).startswith(expected_error_prefix)
    assert pip_calls == []


def test_wheel_sha256_mismatch_fails_closed_without_calling_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    pip_calls: list[tuple[str, dict[str, Any]]] = []
    _patch_common_cell_deps(monkeypatch, pip_calls=pip_calls)
    wrong_digest = "0" * 64
    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=True),
        sums_bytes=f"{wrong_digest}  {WHEEL_NAME}\n".encode(),
        wheel_bytes=WHEEL_BYTES,
    )

    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["error"] == f"checksum_mismatch:{WHEEL_NAME}"
    assert payload["wheel_sha256_verified"] is False
    assert pip_calls == []


def test_allow_unverified_source_interactive_vs_auto_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    pip_calls: list[tuple[str, dict[str, Any]]] = []
    _patch_common_cell_deps(monkeypatch, pip_calls=pip_calls)

    # 1. auto_upgrade=True + allow_unverified_source=True MUST fail closed before ref resolution.
    def _boom_resolve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("resolve_ref must not be called")

    monkeypatch.setattr(gh_cell, "_resolve_github_ref", _boom_resolve)
    rc_auto = gh_cell._cmd_upgrade_from_github(
        _make_args(repo, auto_upgrade=True, allow_unverified_source=True),
        plugins_dir=plugins,
    )
    payload_auto = json.loads(capsys.readouterr().out)
    assert rc_auto == 1
    assert payload_auto["ok"] is False
    assert payload_auto["error"] == "unverified_source_forbidden_in_auto_upgrade"
    assert pip_calls == []

    # 2. Interactive (auto_upgrade=False) + allow_unverified_source=True permits git+https fallback.
    monkeypatch.setattr(
        gh_cell,
        "_resolve_github_ref",
        lambda r, ref: {"ok": True, "repo": r, "ref": ref, "commit_sha": COMMIT_SHA},
    )
    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=False),
    )
    rc_inter = gh_cell._cmd_upgrade_from_github(
        _make_args(repo, ref="main", auto_upgrade=False, allow_unverified_source=True),
        plugins_dir=plugins,
    )
    payload_inter = json.loads(capsys.readouterr().out)
    assert rc_inter == 0
    assert payload_inter["ok"] is True
    assert payload_inter["install_source"] == "git+https"
    assert payload_inter["wheel_sha256_verified"] is False
    assert len(pip_calls) == 1


def test_downstream_auto_upgrade_never_passes_allow_unverified_and_rejects_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({
                "ok": True,
                "changed": True,
                "installed_version": "5.4.0",
                "wheel_sha256_verified": False,
                "canary_ok": True,
                "rolled_back": False,
                "rollback_ok": False,
            }),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    runner_res = downstream_auto_upgrade._default_upgrade_runner(REF, repo_root=tmp_path)
    assert captured_cmds
    assert "--allow-unverified-source" not in captured_cmds[0]
    assert runner_res["wheel_sha256_verified"] is False

    repo = tmp_path / "downstream"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user.json"
    downstream_auto_upgrade.save_auto_upgrade_config(
        enabled=True, repo_root=repo, user_config_path=user_cfg
    )
    res = downstream_auto_upgrade.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        state_dir=ops,
        installed_version="5.3.0",
        fetch_fn=lambda **_k: {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": REF,
            "version": "5.4.0",
            "etag": '"e"',
            "wheel_sha256_verified": True,
        },
        upgrade_runner=lambda ref, **_k: runner_res,
    )
    assert res["status"] == "failed"
    assert res["error"] == "wheel_sha256_unverified"


def test_toctou_tampering_blocks_pip_install_fn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    pip_calls: list[tuple[str, dict[str, Any]]] = []
    _patch_common_cell_deps(monkeypatch, pip_calls=pip_calls)

    tmp_dir = gh_helpers._LockedTempDir()
    whl_path = Path(tmp_dir.name) / WHEEL_NAME
    whl_path.write_bytes(WHEEL_BYTES)
    req_path = Path(tmp_dir.name) / "requirements-verified.txt"
    req_path.write_text(f"fractalpus @ {whl_path.resolve().as_uri()} --hash=sha256:{WHEEL_SHA256}\n", encoding="utf-8")

    # Tamper the on-disk wheel AFTER resolution reports verified SHA-256.
    def _tampering_resolve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        whl_path.write_bytes(b"TAMPERED-WHEEL-BYTES")
        return {
            "ok": True,
            "package_spec": str(whl_path),
            "verified_wheel_path": str(whl_path),
            "wheel_sha256": WHEEL_SHA256,
            "wheel_sha256_verified": True,
            "require_hashes_file": str(req_path),
            "install_source": "release_wheel",
            "temp_dir": tmp_dir,
        }

    monkeypatch.setattr(gh_cell, "_resolve_verified_release_wheel_spec", _tampering_resolve)
    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert "wheel_toctou_integrity_failed" in str(payload["error"])
    assert pip_calls == []


def test_pip_install_from_github_reverifies_and_uses_require_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whl_path = tmp_path / WHEEL_NAME
    whl_path.write_bytes(WHEEL_BYTES)
    req_path = tmp_path / "requirements-verified.txt"
    req_path.write_text(f"fractalpus @ {whl_path.resolve().as_uri()} --hash=sha256:{WHEEL_SHA256}\n", encoding="utf-8")

    captured: list[list[str]] = []

    def _fake_subproc_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(gh_helpers.subprocess, "run", _fake_subproc_run)

    # 1. Valid wheel invokes pip with --require-hashes, --no-deps, -r <req_path>.
    ok, _detail = gh_helpers._pip_install_from_github(
        str(whl_path),
        force_reinstall=True,
        expected_sha256=WHEEL_SHA256,
        require_hashes_file=req_path,
    )
    assert ok is True
    assert len(captured) == 1
    cmd = captured[0]
    assert "--require-hashes" in cmd
    assert "--no-deps" in cmd
    assert cmd.count("--no-deps") == 1
    assert "-r" in cmd
    assert str(req_path) in cmd

    # 2. Tampered wheel blocks subprocess.run completely.
    captured.clear()
    whl_path.write_bytes(b"EVIL-TAMPERED-WHEEL")
    ok_bad, detail_bad = gh_helpers._pip_install_from_github(
        str(whl_path),
        expected_sha256=WHEEL_SHA256,
        require_hashes_file=req_path,
    )
    assert ok_bad is False
    assert "wheel_toctou_integrity_failed" in detail_bad
    assert captured == []


def test_production_cmd_invokes_canary_rollback_and_restores_plugin_and_lockfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    lock_path = ops / "fractalpus.lock.json"
    prior_lock_text = json.dumps({"ref": "v5.3.0", "commit_sha": "1" * 40})
    lock_path.write_text(prior_lock_text, encoding="utf-8")

    plugins = tmp_path / "plugins"
    live_plugin = plugins / "fractalpus"
    live_plugin.mkdir(parents=True)
    (live_plugin / "version.txt").write_text("5.3.0", encoding="utf-8")

    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=True),
        sums_bytes=f"{WHEEL_SHA256}  {WHEEL_NAME}\n".encode(),
        wheel_bytes=WHEEL_BYTES,
    )

    def _mutating_refresh(**kwargs: Any) -> dict[str, Any]:
        (live_plugin / "version.txt").write_text("5.4.0-broken", encoding="utf-8")
        (live_plugin / "corrupt.txt").write_text("bad", encoding="utf-8")
        return {"status": "updated", "reason": "copied", "changed": True}

    _patch_common_cell_deps(
        monkeypatch,
        doctor_ok=False,  # Triggers canary failure & rollback!
        refresh_fn=_mutating_refresh,
    )

    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["canary_ok"] is False
    assert payload["rolled_back"] is True
    assert payload["rollback_ok"] is True
    # Live plugin directory restored to v5.3.0 without stray file.
    assert (live_plugin / "version.txt").read_text(encoding="utf-8") == "5.3.0"
    assert not (live_plugin / "corrupt.txt").exists()
    # Lockfile restored to exact prior contents.
    assert lock_path.read_text(encoding="utf-8") == prior_lock_text
    # Transaction record marked rolled_back.
    tx = json.loads((ops / "auto_upgrade_tx.json").read_text(encoding="utf-8"))
    assert tx["status"] == "rolled_back"

    # Also test lockfile unlinking when it did NOT exist previously.
    lock_path.unlink()
    rc2 = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    payload2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1
    assert payload2["rolled_back"] is True
    assert not lock_path.exists()


def test_default_canary_contract_accepted_by_downstream_auto_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    _install_fake_release_urlopen(
        monkeypatch,
        release_payload=_standard_release_payload(include_sums=True),
        sums_bytes=f"{WHEEL_SHA256}  {WHEEL_NAME}\n".encode(),
        wheel_bytes=WHEEL_BYTES,
    )
    _patch_common_cell_deps(monkeypatch, doctor_ok=True)

    rc = gh_cell._cmd_upgrade_from_github(_make_args(repo), plugins_dir=plugins)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["canary_ok"] is True
    assert payload["canary_score"] == "5/5"
    assert isinstance(payload["canary_checks"], list) and payload["canary_checks"]
    assert payload["rolled_back"] is False
    assert payload["rollback_ok"] is False
    assert payload["wheel_sha256"] == WHEEL_SHA256
    assert payload["wheel_sha256_verified"] is True
    assert payload["verified_wheel_path"]

    # Pipe exact CLI JSON into _default_upgrade_runner -> run_downstream_auto_upgrade.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=""),
    )
    runner_res = downstream_auto_upgrade._default_upgrade_runner(REF, repo_root=repo)
    assert runner_res["ok"] is True
    assert runner_res["canary_ok"] is True
    assert runner_res["wheel_sha256"] == WHEEL_SHA256
    assert runner_res["wheel_sha256_verified"] is True
    assert runner_res["verified_wheel_path"] == payload["verified_wheel_path"]

    user_cfg = tmp_path / "user.json"
    downstream_auto_upgrade.save_auto_upgrade_config(
        enabled=True, repo_root=repo, user_config_path=user_cfg
    )
    res = downstream_auto_upgrade.run_downstream_auto_upgrade(
        repo,
        force=True,
        user_config_path=user_cfg,
        state_dir=repo / ".ops",
        installed_version="5.3.0",
        fetch_fn=lambda **_k: {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": REF,
            "version": "5.4.0",
            "etag": '"e"',
            "wheel_sha256_verified": True,
        },
        upgrade_runner=lambda ref, **_k: runner_res,
    )
    assert res["status"] == "upgraded"
    assert res["canary_ok"] is True
    assert res["wheel_sha256"] == WHEEL_SHA256
    assert res["verified_wheel_path"] == payload["verified_wheel_path"]


def test_windows_locked_file_oserror_preserves_live_siblings_and_temp_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / "keep_me.txt").write_text("v1-live-sibling", encoding="utf-8")
    (live_dir / "locked.exe").write_bytes(b"MZ-locked")

    real_replace = os.replace

    def _win_lock_replace(src: Any, dst: Any) -> None:
        if Path(src).resolve(strict=False) == live_dir.resolve(strict=False):
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        real_replace(src, dst)

    monkeypatch.setattr(canary_rollback.os, "replace", _win_lock_replace)

    res = canary_rollback.apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=lambda: (live_dir / "v2_marker.txt").write_text("v2", encoding="utf-8") and {"ok": True},
        canary_fn=lambda: {"ok": False, "passed_count": 4, "total_count": 5, "failed_probes": ["doctor"]},
        prior_version="5.3.0",
        target_version="5.4.0",
        rollback_on_failure=True,
    )
    assert res["ok"] is False
    assert res["rolled_back"] is False
    assert res["rollback_ok"] is False
    assert res["status"] == "rollback_failed"
    preserved = Path(res["backup_preserved_path"])
    assert preserved.is_dir()
    assert (preserved / "keep_me.txt").read_text(encoding="utf-8") == "v1-live-sibling"
    # Unlocked sibling in live_dir was NEVER deleted by rmtree(live, ignore_errors=True)!
    assert (live_dir / "keep_me.txt").read_text(encoding="utf-8") == "v1-live-sibling"
    assert (live_dir / "locked.exe").read_bytes() == b"MZ-locked"


@pytest.mark.parametrize(
    "bad_canary",
    [
        lambda: (_ for _ in ()).throw(RuntimeError("canary exploded")),
        lambda: {"ok": True, "passed_count": "bad", "total_count": 5},
        lambda: "not-a-mapping",
    ],
)
def test_canary_exception_or_invalid_result_triggers_rollback_and_preserves_backup_on_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_canary: Any
) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / "state.txt").write_text("v1-good", encoding="utf-8")

    # 1. Normal rollback succeeds cleanly.
    res_ok = canary_rollback.apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=lambda: ((live_dir / "state.txt").write_text("v2-bad", encoding="utf-8"), {"ok": True})[1],
        canary_fn=bad_canary,
        prior_version="5.3.0",
        target_version="5.4.0",
        rollback_on_failure=True,
    )
    assert res_ok["ok"] is False
    assert res_ok["canary_ok"] is False
    assert res_ok["status"] == "rolled_back"
    assert res_ok["rolled_back"] is True
    assert res_ok["rollback_ok"] is True
    assert (live_dir / "state.txt").read_text(encoding="utf-8") == "v1-good"

    # 2. When restore fails due to Windows lock, temp backup is preserved intact on disk.
    real_replace = os.replace

    def _fail_live_replace(src: Any, dst: Any) -> None:
        if Path(src).resolve(strict=False) == live_dir.resolve(strict=False):
            raise PermissionError(32, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(canary_rollback.os, "replace", _fail_live_replace)
    res_locked = canary_rollback.apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=lambda: ((live_dir / "state.txt").write_text("v2-bad", encoding="utf-8"), {"ok": True})[1],
        canary_fn=bad_canary,
        prior_version="5.3.0",
        target_version="5.4.0",
        rollback_on_failure=True,
    )
    assert res_locked["ok"] is False
    assert res_locked["status"] == "rollback_failed"
    assert res_locked["rolled_back"] is False
    assert res_locked["rollback_ok"] is False
    assert Path(res_locked["backup_preserved_path"]).is_dir()
