"""End-to-end tests for downstream auto-upgrade deadlock elimination and repo-sync (Ticket #5084)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells import downstream_auto_upgrade as dau


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_downstream_repo(repo: Path) -> Path:
    """Create a real temporary downstream git repository with `.ops/` gitignored."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    (repo / "README.md").write_text("# Downstream Test Repo\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md", "AGENTS.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    return repo


def _git_status_porcelain(repo: Path) -> str:
    return _git(repo, "status", "--porcelain").stdout.strip()


def _build_valid_wheel(wheel_path: Path, version: str = "6.1.0") -> tuple[Path, str]:
    """Build a minimal valid wheel zip with `fractalpus/__init__.py` and `fractalpus/_paths.py`."""
    wheel_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fractalpus/__init__.py", f'__version__ = "{version}"\n')
        zf.writestr("fractalpus/_paths.py", "def ok() -> bool:\n    return True\n")
        dist_info = f"fractalpus-{version}.dist-info"
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        )
        zf.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest().lower()
    return wheel_path, digest


class _ReleaseServer:
    """Real local ThreadingHTTPServer serving release JSON, `.whl`, and `SHA256SUMS.txt`."""

    def __init__(self, assets_dir: Path, tag: str, wheel_name: str, wheel_sha256: str) -> None:
        self.assets_dir = assets_dir
        self.tag = tag
        self.wheel_name = wheel_name
        self.wheel_sha256 = wheel_sha256
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.endswith("/releases/latest"):
                    body = {
                        "tag_name": parent.tag,
                        "assets": [
                            {
                                "name": parent.wheel_name,
                                "browser_download_url": f"{parent.base_url}/assets/{parent.wheel_name}",
                                "digest": f"sha256:{parent.wheel_sha256}",
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": f"{parent.base_url}/assets/SHA256SUMS.txt",
                            },
                        ],
                    }
                    payload = json.dumps(body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("ETag", '"test-etag-5084"')
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == f"/assets/{parent.wheel_name}":
                    data = (parent.assets_dir / parent.wheel_name).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if self.path == "/assets/SHA256SUMS.txt":
                    data = (parent.assets_dir / "SHA256SUMS.txt").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_response(404)
                self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def _write_shift_card(shifts_dir: Path, name: str, payload: dict[str, Any], *, mtime_age_sec: float | None = None) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / name
    card_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if mtime_age_sec is not None:
        ts = time.time() - mtime_age_sec
        os.utime(card_path, (ts, ts))
    return card_path


def test_default_no_deadlock_and_stale_lockfile_repo_sync(tmp_path: Path) -> None:
    repo = _init_downstream_repo(tmp_path / "downstream_sync")
    user_cfg = tmp_path / "user_config.json"
    dau.save_auto_upgrade_config(
        enabled=True,
        repo_root=repo,
        user_config_path=user_cfg,
    )
    assert dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)["defer_on_active_shifts"] is False

    lock_path = repo / ".ops" / "fractalpus.lock.json"
    lock_path.write_text(json.dumps({"installed_version": "5.9.1"}, indent=2), encoding="utf-8")

    # Even a live-PID active shift card must NOT deadlock with default defer_on_active_shifts=False
    _write_shift_card(
        repo / ".ops" / "shifts",
        "shift-live.json",
        {
            "cid": "shift-live",
            "status": "active",
            "pid": os.getpid(),
            "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )

    inst_ver = "6.0.0"

    def _fetch_latest(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": f"v{inst_ver}",
            "version": inst_ver,
            "etag": '"etag-sync"',
            "wheel_sha256_verified": True,
            "error": "",
        }

    # Dry-run reports repo_sync_available without mutating the lockfile
    dry_receipt = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        installed_version=inst_ver,
        fetch_fn=_fetch_latest,
        dry_run=True,
    )
    assert dry_receipt["status"] == "dry_run_repo_sync_available"
    assert json.loads(lock_path.read_text(encoding="utf-8"))["installed_version"] == "5.9.1"

    # Real run syncs lockfile, playbook, and auto_upgrade_state.json without dirtying tracked files
    receipt = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        installed_version=inst_ver,
        fetch_fn=_fetch_latest,
    )
    assert receipt["status"] == "repo_synced"
    assert receipt["action"] == "repo_synced"
    assert receipt["repo_lock_version_before"] == "5.9.1"
    assert json.loads(lock_path.read_text(encoding="utf-8"))["installed_version"] == inst_ver
    assert (repo / ".ops" / "CAPABILITY_PLAYBOOK.md").is_file()
    state = json.loads((repo / ".ops" / dau.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["status"] == "repo_synced"
    assert state["installed_version"] == inst_ver
    assert _git_status_porcelain(repo) == ""


def test_opt_in_defer_on_active_shifts_filters_dead_and_stale_cards(tmp_path: Path) -> None:
    repo = _init_downstream_repo(tmp_path / "downstream_defer")
    user_cfg = tmp_path / "user_config.json"
    dau.save_auto_upgrade_config(
        enabled=True,
        defer_on_active_shifts=True,
        repo_root=repo,
        user_config_path=user_cfg,
    )
    assert dau.resolve_auto_upgrade_config(repo, user_config_path=user_cfg)["defer_on_active_shifts"] is True

    shifts_dir = repo / ".ops" / "shifts"
    stale_utc = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Dead PID card must NOT deadlock
    _write_shift_card(
        shifts_dir,
        "shift-dead-pid.json",
        {"cid": "shift-dead-pid", "status": "active", "pid": 99999999},
    )
    # 2. Missing PID with stale timestamp + stale mtime (2h ago) must NOT deadlock
    _write_shift_card(
        shifts_dir,
        "shift-stale-ts.json",
        {"cid": "shift-stale-ts", "status": "active", "updated_utc": stale_utc},
        mtime_age_sec=7200.0,
    )

    def _fetch_up_to_date(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": "v6.0.0",
            "version": "6.0.0",
            "etag": '"etag-defer"',
            "wheel_sha256_verified": True,
            "error": "",
        }

    res_stale = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        installed_version="6.0.0",
        fetch_fn=_fetch_up_to_date,
    )
    assert res_stale["status"] != "deferred_active_shifts"

    # 3. Live PID fresh card MUST defer and persist auto_upgrade_state.json atomically
    _write_shift_card(
        shifts_dir,
        "shift-live-fresh.json",
        {
            "cid": "shift-live-fresh",
            "status": "active",
            "pid": os.getpid(),
            "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    res_deferred = dau.run_downstream_auto_upgrade(
        repo,
        user_config_path=user_cfg,
        installed_version="6.0.0",
        fetch_fn=_fetch_up_to_date,
    )
    assert res_deferred["status"] == "deferred_active_shifts"
    assert res_deferred["action"] == "deferred_active_shifts"
    assert res_deferred["active_shifts"] == 1
    assert "shift-live-fresh" in res_deferred["active_shift_ids"]
    state = json.loads((repo / ".ops" / dau.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["status"] == "deferred_active_shifts"
    assert _git_status_porcelain(repo) == ""


def test_default_upgrade_runner_isolated_cmd_and_rollback_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_downstream_repo(tmp_path / "downstream_rollback")
    user_cfg = tmp_path / "user_config.json"
    dau.save_auto_upgrade_config(
        enabled=True,
        repo_root=repo,
        user_config_path=user_cfg,
    )

    assets_dir = tmp_path / "release_assets"
    wheel_name = "fractalpus-6.1.0-py3-none-any.whl"
    wheel_path, wheel_sha = _build_valid_wheel(assets_dir / wheel_name, version="6.1.0")
    (assets_dir / "SHA256SUMS.txt").write_text(f"{wheel_sha}  {wheel_name}\n", encoding="utf-8")

    captured: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = list(cmd)
        captured["timeout"] = kwargs.get("timeout")
        payload = {
            "ok": False,
            "changed": False,
            "installed_version": "6.0.0",
            "canary_ok": False,
            "canary_checks": ["import_probe"],
            "rolled_back": True,
            "rollback_ok": True,
            "rollback_reason": "canary_failed",
            "rollback_error": "",
            "backup_preserved_path": str(tmp_path / "backup_dir"),
            "wheel_sha256": wheel_sha,
            "verified_wheel_path": str(wheel_path),
            "wheel_sha256_verified": True,
            "error": "canary_failed_rolled_back",
        }
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout=json.dumps(payload),
            stderr="",
        )

    monkeypatch.setattr(dau.subprocess, "run", _fake_run)

    with _ReleaseServer(assets_dir, "v6.1.0", wheel_name, wheel_sha) as srv:
        receipt = dau.run_downstream_auto_upgrade(
            repo,
            user_config_path=user_cfg,
            installed_version="6.0.0",
            staged_wheel_path=wheel_path,
            expected_wheel_sha256=wheel_sha,
            pre_swap_canary=lambda: {"ok": True, "canary_ok": True},
            fetch_fn=lambda **kw: dau.fetch_latest_github_release(
                api_base_url=srv.base_url,
                etag=str(kw.get("etag") or ""),
            ),
        )

    expected_cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "fractalpus",
        "upgrade",
        "--from-github",
        "--ref",
        "v6.1.0",
        "--auto-upgrade",
        "--json",
        "--repo",
        str(repo.resolve()),
    ]
    assert captured["cmd"] == expected_cmd
    assert float(captured["timeout"]) >= 240.0

    assert receipt["status"] == "failed"
    state = json.loads((repo / ".ops" / dau.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["rolled_back"] is True
    assert state["rollback_ok"] is True
    assert state["rollback_reason"] == "canary_failed"
    assert state["rollback_error"] == ""
    assert state["backup_preserved_path"] == str(tmp_path / "backup_dir")
    assert state["canary_ok"] is False
    assert state["canary_checks"] == ["import_probe"]
    monkeypatch.undo()
    assert _git_status_porcelain(repo) == ""


def test_full_happy_path_upgrade_updates_state_and_lockfile(tmp_path: Path) -> None:
    repo = _init_downstream_repo(tmp_path / "downstream_happy")
    user_cfg = tmp_path / "user_config.json"
    dau.save_auto_upgrade_config(
        enabled=True,
        repo_root=repo,
        user_config_path=user_cfg,
    )
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    lock_path.write_text(json.dumps({"installed_version": "6.0.0"}, indent=2), encoding="utf-8")

    assets_dir = tmp_path / "release_assets_happy"
    wheel_name = "fractalpus-6.1.0-py3-none-any.whl"
    wheel_path, wheel_sha = _build_valid_wheel(assets_dir / wheel_name, version="6.1.0")
    (assets_dir / "SHA256SUMS.txt").write_text(f"{wheel_sha}  {wheel_name}\n", encoding="utf-8")

    with _ReleaseServer(assets_dir, "v6.1.0", wheel_name, wheel_sha) as srv:
        receipt = dau.run_downstream_auto_upgrade(
            repo,
            user_config_path=user_cfg,
            installed_version="6.0.0",
            staged_wheel_path=wheel_path,
            expected_wheel_sha256=wheel_sha,
            pre_swap_canary=lambda: {"ok": True, "canary_ok": True},
            fetch_fn=lambda **kw: dau.fetch_latest_github_release(
                api_base_url=srv.base_url,
                etag=str(kw.get("etag") or ""),
            ),
            upgrade_runner=lambda target_ref, repo_root=None: {
                "ok": True,
                "returncode": 0,
                "changed": True,
                "installed_version": "6.1.0",
                "canary_ok": True,
                "canary_checks": ["import_probe", "cli_probe"],
                "rolled_back": False,
                "rollback_ok": False,
                "wheel_sha256": wheel_sha,
                "verified_wheel_path": str(wheel_path),
                "wheel_sha256_verified": True,
                "error": "",
            },
        )

    assert receipt["status"] == "upgraded"
    assert receipt["upgraded_from"] == "6.0.0"
    assert receipt["upgraded_to"] == "6.1.0"
    state = json.loads((repo / ".ops" / dau.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["status"] == "upgraded"
    assert state["installed_version"] == "6.1.0"
    assert json.loads(lock_path.read_text(encoding="utf-8"))["installed_version"] == "6.1.0"
    assert _git_status_porcelain(repo) == ""
