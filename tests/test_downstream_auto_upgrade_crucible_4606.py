"""End-to-end downstream auto-upgrade, SHA-256 canary & injected-failure rollback crucible (#4606).

Zero mocks of the HTTP release server, git repo, wheel extraction, or backup/rollback engine:
- Spins up a real temporary downstream git repository (``git init`` + initial commit +
  ``.ops/fractalpus.json`` with ``auto_upgrade.enabled: true``).
- Spins up an isolated live install directory seeded at version ``5.9.0``.
- Spins up a real local ``http.server.ThreadingHTTPServer`` on ``127.0.0.1:0`` serving
  GitHub-format ``/repos/josh-p-dev/Fractalpus/releases/latest`` (``v5.9.9``),
  real ``.whl`` payloads, and ``SHA256SUMS.txt`` with HTTP ``ETag`` / ``304 Not Modified``.
- Proves fail-closed SHA-256, zip-slip / symlink rejection, happy-path 5/5 canary upgrade
  (``5.9.0 -> 5.9.9``) with clean downstream git status, and injected canary failure
  automatic atomic rollback back to exact ``5.9.0`` state.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import stat
import subprocess
import threading
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells import canary_rollback as cr
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau

REPO_SLUG = "josh-p-dev/Fractalpus"
PRIOR_VERSION = "5.9.0"
TARGET_VERSION = "5.9.9"
TARGET_TAG = f"v{TARGET_VERSION}"
WHEEL_NAME = f"fractalpus-{TARGET_VERSION}-py3-none-any.whl"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_wheel_bytes(
    version: str,
    *,
    extra_entries: list[tuple[str, bytes, int | None]] | None = None,
) -> bytes:
    """Build a valid in-memory wheel ZIP with optional extra/malicious entries."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fractalpus/__init__.py", f'__version__ = "{version}"\n')
        zf.writestr("fractalpus/_paths.py", "ROOT_MARKER = True\n")
        zf.writestr(
            f"fractalpus-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        )
        for name, content, mode in extra_entries or []:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.external_attr = mode << 16
            zf.writestr(info, content)
    return buf.getvalue()


def _init_downstream_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "downstream_repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Downstream App\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "crucible@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Crucible Bot"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "initial commit"],
        check=True,
        capture_output=True,
    )
    dau.save_auto_upgrade_config(
        enabled=True,
        channel="latest",
        interval_minutes=15,
        repo_root=repo,
    )
    return repo


def _git_status_porcelain(repo: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _seed_live_install(tmp_path: Path, version: str = PRIOR_VERSION) -> Path:
    live_dir = tmp_path / "live_install"
    pkg_dir = live_dir / "fractalpus"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (live_dir / "marker.txt").write_text(f"live-{version}-clean", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg_dir / "_paths.py").write_text("ROOT_MARKER = True\n", encoding="utf-8")
    return live_dir


def _snapshot_dir_bytes(directory: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for p in sorted(directory.rglob("*")):
        if p.is_file():
            rel = p.relative_to(directory).as_posix()
            snap[rel] = p.read_bytes()
    return snap


@contextmanager
def _local_release_server(
    *,
    tag: str,
    wheel_name: str,
    wheel_bytes: bytes,
    sums_text: str | None,
    etag: str = '"crucible-etag-599"',
    include_asset_digest: bool = True,
) -> Iterator[str]:
    """Serve GitHub-format ``/repos/<slug>/releases/latest`` + wheel + ``SHA256SUMS.txt``."""
    wheel_digest = _sha256_bytes(wheel_bytes)
    api_path = f"/repos/{REPO_SLUG}/releases/latest"
    wheel_path = f"/downloads/{wheel_name}"
    sums_path = "/downloads/SHA256SUMS.txt"
    base_url_holder: list[str] = [""]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == api_path:
                if_none_match = str(self.headers.get("If-None-Match") or "")
                if etag and if_none_match == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                base = base_url_holder[0]
                wheel_asset: dict[str, Any] = {
                    "name": wheel_name,
                    "browser_download_url": f"{base}{wheel_path}",
                }
                if include_asset_digest:
                    wheel_asset["digest"] = f"sha256:{wheel_digest}"
                assets: list[dict[str, Any]] = [wheel_asset]
                if sums_text is not None:
                    assets.append(
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": f"{base}{sums_path}",
                        }
                    )
                payload = json.dumps({"tag_name": tag, "assets": assets}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path == wheel_path:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(wheel_bytes)))
                self.end_headers()
                self.wfile.write(wheel_bytes)
                return

            if self.path == sums_path and sums_text is not None:
                data = sums_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    base_url_holder[0] = base_url
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _download_bytes(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=10.0) as resp:
        return resp.read()


def _all_green_probes(expected_version: str) -> dict[str, Any]:
    return {
        "doctor": lambda: {"ok": True, "detail": "doctor green"},
        "cli_version": lambda: {"ok": True, "version": expected_version},
        "mcp_handshake": lambda: {"ok": True, "detail": "handshake ok"},
        "hook_dry_run": lambda: {"ok": True, "detail": "hook ok"},
        "bus_status": lambda: {"ok": True, "detail": "bus ok"},
    }


def test_release_discovery_etag_and_304(tmp_path: Path) -> None:
    """fetch_latest_github_release discovers wheel/checksum URLs, digest, and honors ETag 304."""
    wheel_bytes = _build_wheel_bytes(TARGET_VERSION)
    wheel_sha = _sha256_bytes(wheel_bytes)
    sums_text = f"{wheel_sha}  {WHEEL_NAME}\n"

    with _local_release_server(
        tag=TARGET_TAG,
        wheel_name=WHEEL_NAME,
        wheel_bytes=wheel_bytes,
        sums_text=sums_text,
    ) as base_url:
        res1 = dau.fetch_latest_github_release(
            github_repo=REPO_SLUG,
            api_base_url=base_url,
        )
        assert res1["ok"] is True
        assert res1["status"] == 200
        assert res1["not_modified"] is False
        assert res1["tag"] == TARGET_TAG
        assert res1["version"] == TARGET_VERSION
        assert res1["wheel_name"] == WHEEL_NAME
        assert res1["wheel_url"] == f"{base_url}/downloads/{WHEEL_NAME}"
        assert res1["wheel_sha256"] == wheel_sha
        assert res1["checksums_url"] == f"{base_url}/downloads/SHA256SUMS.txt"
        assert res1["wheel_sha256_verified"] is True
        assert isinstance(res1["assets"], list) and len(res1["assets"]) == 2

        res304 = dau.fetch_latest_github_release(
            github_repo=REPO_SLUG,
            api_base_url=base_url,
            etag=res1["etag"],
        )
        assert res304["ok"] is True
        assert res304["status"] == 304
        assert res304["not_modified"] is True


def test_fail_closed_missing_checksum_and_tampered_digest(tmp_path: Path) -> None:
    """Missing checksum entry, missing expected SHA-256, and tampered digest all fail closed."""
    repo = _init_downstream_git_repo(tmp_path)
    live_dir = _seed_live_install(tmp_path, PRIOR_VERSION)
    before_snap = _snapshot_dir_bytes(live_dir)
    state_dir = repo / ".ops"

    wheel_bytes = _build_wheel_bytes(TARGET_VERSION)
    wheel_sha = _sha256_bytes(wheel_bytes)
    staged_wheel = tmp_path / "downloads" / WHEEL_NAME
    staged_wheel.parent.mkdir(parents=True, exist_ok=True)
    staged_wheel.write_bytes(wheel_bytes)

    # 1. Missing checksum manifest entry (no digest on asset either) -> blocked, live untouched.
    with _local_release_server(
        tag=TARGET_TAG,
        wheel_name=WHEEL_NAME,
        wheel_bytes=wheel_bytes,
        sums_text=f"{'a' * 64}  unrelated.whl\n",
        include_asset_digest=False,
    ) as base_url:
        rel = dau.fetch_latest_github_release(github_repo=REPO_SLUG, api_base_url=base_url)
        sums_downloaded = _download_bytes(rel["checksums_url"]).decode("utf-8")
        verify_res = cr.verify_release_artifacts({WHEEL_NAME: staged_wheel}, sums_downloaded)
        assert verify_res["ok"] is False
        assert verify_res["sha256_mismatch"] is True
        assert f"missing_checksum_entry:{WHEEL_NAME}" in verify_res["error"]

        # Fail-closed even if staged_wheel_path is passed to run_downstream_auto_upgrade with no digest.
        rcpt_missing = dau.run_downstream_auto_upgrade(
            repo_root=repo,
            force=True,
            state_dir=state_dir,
            installed_version=PRIOR_VERSION,
            fetch_fn=lambda **_kw: {
                "ok": True,
                "not_modified": False,
                "tag": TARGET_TAG,
                "version": TARGET_VERSION,
                "wheel_sha256_verified": True,
                "wheel_sha256": "",
            },
            staged_wheel_path=staged_wheel,
            expected_wheel_sha256="",
            upgrade_runner=lambda *_a, **_kw: pytest.fail("upgrade_runner must not be called"),
        )
        assert rcpt_missing["status"] == "failed"
        assert rcpt_missing["sha256_mismatch"] is True
        assert "missing_expected_sha256" in rcpt_missing["error"]

    # 2. Tampered checksum / mismatched digest -> failed with sha256_mismatch=True, live untouched.
    bad_digest = "0" * 64
    assert bad_digest != wheel_sha
    rcpt_bad = dau.run_downstream_auto_upgrade(
        repo_root=repo,
        force=True,
        state_dir=state_dir,
        installed_version=PRIOR_VERSION,
        fetch_fn=lambda **_kw: {
            "ok": True,
            "not_modified": False,
            "tag": TARGET_TAG,
            "version": TARGET_VERSION,
            "wheel_sha256_verified": True,
            "wheel_sha256": bad_digest,
        },
        staged_wheel_path=staged_wheel,
        upgrade_runner=lambda *_a, **_kw: pytest.fail("upgrade_runner must not be called"),
    )
    assert rcpt_bad["status"] == "failed"
    assert rcpt_bad["sha256_mismatch"] is True
    assert "sha256_mismatch" in rcpt_bad["error"]

    assert _snapshot_dir_bytes(live_dir) == before_snap
    assert _git_status_porcelain(repo) == ""


@pytest.mark.parametrize(
    ("label", "evil_entry", "expected_err_substr"),
    [
        ("dotdot_posix", ("../evil.txt", b"pwned", None), "zip_path_traversal_rejected"),
        ("dotdot_backslash", (r"sub\..\..\evil.txt", b"pwned", None), "zip_path_traversal_rejected"),
        ("absolute_posix", ("/tmp/evil.txt", b"pwned", None), "zip_absolute_path_rejected"),
        ("drive_letter", ("C:\\evil.txt", b"pwned", None), "zip_absolute_path_rejected"),
        ("symlink_entry", ("fractalpus/evil_link", b"/etc/passwd", stat.S_IFLNK | 0o777), "zip_symlink_rejected"),
    ],
)
def test_safe_extract_zip_rejects_zip_slip_and_symlinks(
    tmp_path: Path,
    label: str,
    evil_entry: tuple[str, bytes, int | None],
    expected_err_substr: str,
) -> None:
    """safe_extract_zip and verify_staged_wheel_canary reject traversal and symlink payloads."""
    live_dir = _seed_live_install(tmp_path, PRIOR_VERSION)
    before_snap = _snapshot_dir_bytes(live_dir)

    evil_wheel_bytes = _build_wheel_bytes(TARGET_VERSION, extra_entries=[evil_entry])
    evil_wheel_path = tmp_path / f"evil-{label}.whl"
    evil_wheel_path.write_bytes(evil_wheel_bytes)
    evil_sha = _sha256_bytes(evil_wheel_bytes)

    extract_dest = tmp_path / "sandbox" / f"dest-{label}"
    with pytest.raises(ValueError, match=expected_err_substr):
        cr.safe_extract_zip(evil_wheel_path, extract_dest)

    # Confirm nothing escaped into parent or sandbox root.
    assert not (tmp_path / "sandbox" / "evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()

    # verify_staged_wheel_canary must also reject the malicious wheel even with valid SHA-256.
    canary_res = dau.verify_staged_wheel_canary(
        evil_wheel_path,
        expected_sha256=evil_sha,
    )
    assert canary_res["ok"] is False
    assert canary_res["canary_ok"] is False
    assert expected_err_substr in canary_res["error"]

    assert _snapshot_dir_bytes(live_dir) == before_snap


def test_happy_path_full_e2e_upgrade_5_of_5_canary(tmp_path: Path) -> None:
    """Discover v5.9.9 -> download -> verify SHA-256 -> safe_extract_zip -> 5/5 canary -> version 5.9.9."""
    repo = _init_downstream_git_repo(tmp_path)
    live_dir = _seed_live_install(tmp_path, PRIOR_VERSION)
    state_dir = repo / ".ops"
    receipt_path = state_dir / "upgrade_receipt.json"

    wheel_bytes = _build_wheel_bytes(TARGET_VERSION)
    wheel_sha = _sha256_bytes(wheel_bytes)
    sums_text = f"{wheel_sha}  {WHEEL_NAME}\n"

    with _local_release_server(
        tag=TARGET_TAG,
        wheel_name=WHEEL_NAME,
        wheel_bytes=wheel_bytes,
        sums_text=sums_text,
    ) as base_url:
        # 1. Real HTTP discovery against local release server.
        discovered = dau.fetch_latest_github_release(
            github_repo=REPO_SLUG,
            api_base_url=base_url,
        )
        assert discovered["ok"] is True
        assert discovered["tag"] == TARGET_TAG

        # 2. Download real wheel and SHA256SUMS.txt.
        dl_dir = tmp_path / "downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        staged_wheel = dl_dir / discovered["wheel_name"]
        staged_wheel.write_bytes(_download_bytes(discovered["wheel_url"]))
        downloaded_sums = _download_bytes(discovered["checksums_url"]).decode("utf-8")

        # 3. Verify SHA-256 manifest before extraction.
        verify_res = cr.verify_release_artifacts(
            {discovered["wheel_name"]: staged_wheel},
            downloaded_sums,
        )
        assert verify_res["ok"] is True
        assert verify_res["sha256_mismatch"] is False

        canary_receipt_holder: dict[str, Any] = {}

        def _apply_and_canary_runner(target_ref: str, *, repo_root: Path | None = None) -> dict[str, Any]:
            assert target_ref == TARGET_TAG
            assert repo_root == repo.resolve()

            def _apply_from_wheel() -> dict[str, Any]:
                extracted = cr.safe_extract_zip(staged_wheel, live_dir)
                assert any(p.name == "__init__.py" for p in extracted)
                (live_dir / "VERSION").write_text(f"{TARGET_VERSION}\n", encoding="utf-8")
                (live_dir / "marker.txt").write_text(f"live-{TARGET_VERSION}-upgraded", encoding="utf-8")
                return {"ok": True}

            res = cr.apply_upgrade_with_canary_rollback(
                live_dir=live_dir,
                apply_fn=_apply_from_wheel,
                probes=_all_green_probes(TARGET_VERSION),
                prior_version=PRIOR_VERSION,
                target_version=TARGET_VERSION,
                receipt_path=receipt_path,
                rollback_on_failure=True,
            )
            canary_receipt_holder.update(res)
            return {
                "ok": res["ok"],
                "changed": res["ok"],
                "installed_version": res.get("installed_version", ""),
                "canary_ok": res["canary_ok"],
                "canary_checks": list(res.get("probes", {}).keys()),
                "rolled_back": res["rolled_back"],
                "rollback_ok": res["rollback_ok"],
                "wheel_sha256": wheel_sha,
                "verified_wheel_path": str(staged_wheel),
                "wheel_sha256_verified": True,
                "error": res.get("error", ""),
            }

        # 4. Run full downstream auto-upgrade engine (includes real isolated pre-swap canary import).
        dau_receipt = dau.run_downstream_auto_upgrade(
            repo_root=repo,
            force=True,
            state_dir=state_dir,
            installed_version=PRIOR_VERSION,
            fetch_fn=lambda **_kw: discovered,
            staged_wheel_path=staged_wheel,
            expected_wheel_sha256=wheel_sha,
            upgrade_runner=_apply_and_canary_runner,
        )

    assert dau_receipt["status"] == "upgraded"
    assert dau_receipt["canary_ok"] is True
    assert dau_receipt["upgraded_from"] == PRIOR_VERSION
    assert dau_receipt["upgraded_to"] == TARGET_VERSION
    assert dau_receipt["installed_version"] == TARGET_VERSION
    assert canary_receipt_holder["ok"] is True
    assert canary_receipt_holder["status"] == "upgraded"
    assert canary_receipt_holder["canary_ok"] is True
    assert canary_receipt_holder["canary_score"] == "5/5"
    assert canary_receipt_holder["installed_version"] == TARGET_VERSION
    assert canary_receipt_holder["exit_code"] == 0

    # Verify live install advanced to 5.9.9.
    assert (live_dir / "VERSION").read_text(encoding="utf-8").strip() == TARGET_VERSION
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == f"live-{TARGET_VERSION}-upgraded"
    assert f'__version__ = "{TARGET_VERSION}"' in (live_dir / "fractalpus" / "__init__.py").read_text(encoding="utf-8")

    # Downstream git repository remains completely clean.
    assert _git_status_porcelain(repo) == ""


def test_injected_canary_failure_triggers_atomic_rollback_to_5_9_0(tmp_path: Path) -> None:
    """Injected canary failure automatically rolls back live install to exact 5.9.0 state."""
    repo = _init_downstream_git_repo(tmp_path)
    live_dir = _seed_live_install(tmp_path, PRIOR_VERSION)
    prior_snapshot = _snapshot_dir_bytes(live_dir)
    state_dir = repo / ".ops"
    receipt_path = state_dir / "rollback_receipt.json"

    wheel_bytes = _build_wheel_bytes(TARGET_VERSION)
    wheel_sha = _sha256_bytes(wheel_bytes)
    sums_text = f"{wheel_sha}  {WHEEL_NAME}\n"

    with _local_release_server(
        tag=TARGET_TAG,
        wheel_name=WHEEL_NAME,
        wheel_bytes=wheel_bytes,
        sums_text=sums_text,
    ) as base_url:
        discovered = dau.fetch_latest_github_release(
            github_repo=REPO_SLUG,
            api_base_url=base_url,
        )
        staged_wheel = tmp_path / WHEEL_NAME
        staged_wheel.write_bytes(_download_bytes(discovered["wheel_url"]))

        # Inject a failure in one of the 5 canary probes.
        failing_probes = _all_green_probes(TARGET_VERSION)
        failing_probes["mcp_handshake"] = lambda: {"ok": False, "error": "injected_handshake_fault"}

        rb_receipt_holder: dict[str, Any] = {}

        def _apply_with_fault(target_ref: str, *, repo_root: Path | None = None) -> dict[str, Any]:
            assert target_ref == TARGET_TAG
            assert repo_root == repo.resolve()

            def _apply_v599() -> dict[str, Any]:
                cr.safe_extract_zip(staged_wheel, live_dir)
                (live_dir / "VERSION").write_text(f"{TARGET_VERSION}\n", encoding="utf-8")
                (live_dir / "marker.txt").write_text(f"live-{TARGET_VERSION}-broken", encoding="utf-8")
                (live_dir / "stray_v599_artifact.txt").write_text("must-be-rolled-back", encoding="utf-8")
                return {"ok": True}

            res = cr.apply_upgrade_with_canary_rollback(
                live_dir=live_dir,
                apply_fn=_apply_v599,
                probes=failing_probes,
                prior_version=PRIOR_VERSION,
                target_version=TARGET_VERSION,
                receipt_path=receipt_path,
                rollback_on_failure=True,
            )
            rb_receipt_holder.update(res)
            return {
                "ok": res["ok"],
                "changed": False,
                "installed_version": res.get("restored_version", ""),
                "canary_ok": res["canary_ok"],
                "rolled_back": res["rolled_back"],
                "rollback_ok": res["rollback_ok"],
                "wheel_sha256": wheel_sha,
                "verified_wheel_path": str(staged_wheel),
                "wheel_sha256_verified": True,
                "error": res.get("error", ""),
            }

        dau_receipt = dau.run_downstream_auto_upgrade(
            repo_root=repo,
            force=True,
            state_dir=state_dir,
            installed_version=PRIOR_VERSION,
            fetch_fn=lambda **_kw: discovered,
            staged_wheel_path=staged_wheel,
            expected_wheel_sha256=wheel_sha,
            upgrade_runner=_apply_with_fault,
        )

    assert dau_receipt["status"] == "failed"
    assert dau_receipt["canary_ok"] is False
    assert dau_receipt["rolled_back"] is True
    assert dau_receipt["rollback_ok"] is True

    assert rb_receipt_holder["ok"] is False
    assert rb_receipt_holder["rolled_back"] is True
    assert rb_receipt_holder["rollback_ok"] is True
    assert rb_receipt_holder["restored_version"] == PRIOR_VERSION
    assert rb_receipt_holder["exit_code"] == 1
    assert rb_receipt_holder["canary_score"] == "4/5"
    assert rb_receipt_holder["failed_probes"] == ["mcp_handshake"]

    # Exact prior working version (5.9.0) and files restored byte-for-byte; stray file gone.
    assert _snapshot_dir_bytes(live_dir) == prior_snapshot
    assert not (live_dir / "stray_v599_artifact.txt").exists()
    assert (live_dir / "VERSION").read_text(encoding="utf-8").strip() == PRIOR_VERSION
    assert _git_status_porcelain(repo) == ""
