"""Unit tests for Ghost Hands autonomic bootstrap, visual PR reflex, and binary installer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import auto_pr_visual_reflex as vpr
from fractalpus.ghost_hands import autonomic_bootstrap as ab
from fractalpus.ghost_hands import binary_installer as bi


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_tar_gz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o755
            info.type = tarfile.REGTYPE
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


# ---------------------------------------------------------------------------
# 1. autonomic_bootstrap.py — fail-closed dispatch & readiness probing
# ---------------------------------------------------------------------------


class TestAutonomicBootstrapDispatchFailClosed:
    """Verify bootstrap dispatchers fail closed and preserve real backend exceptions."""

    def test_dispatch_hands_desktop_unavailable_backends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ab, "_try_import_optional", lambda _name: None)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        result = ab.dispatch_hands_desktop(
            app="notepad.exe",
            actions=["inspect"],
            desktop_tier="isolated_hdesk",
            repo_root=tmp_path,
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert isinstance(result.get("error"), str) and result["error"]
        assert "ghost-hands-cli" in result["error"] or "ghost-handsd" in result["error"]

    @pytest.mark.parametrize(
        ("exc_cls", "exc_msg"),
        [
            (TypeError, "unexpected keyword argument 'app_or_hwnd'"),
            (RuntimeError, "native desktop daemon unreachable"),
        ],
    )
    def test_dispatch_hands_desktop_preserves_backend_exception(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc_cls: type[Exception],
        exc_msg: str,
    ) -> None:
        class FailingGhostHands:
            def desktop_do(
                self,
                app_or_hwnd: str,
                actions: list[str],
                desktop_tier: str,
                context: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                raise exc_cls(exc_msg)

        fake_mod = types.SimpleNamespace(GhostHands=FailingGhostHands)

        def fake_import(name: str) -> Any:
            if name == "fractalpus.ghost_hands.ghost_hands":
                return fake_mod
            return None

        monkeypatch.setattr(ab, "_try_import_optional", fake_import)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        result = ab.dispatch_hands_desktop(
            app="notepad.exe",
            actions=["click"],
            desktop_tier="isolated_hdesk",
            repo_root=tmp_path,
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert exc_cls.__name__ in result["error"]
        assert exc_msg in result["error"]
        assert any(exc_msg in err for err in result["errors"])

    def test_dispatch_hands_browse_unavailable_backends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ab, "_try_import_optional", lambda _name: None)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        result = ab.dispatch_hands_browse(
            urls=["https://example.com"],
            repo_root=tmp_path,
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert isinstance(result.get("error"), str) and result["error"]
        assert "CDP" in result["error"]

    @pytest.mark.parametrize(
        ("exc_cls", "exc_msg"),
        [
            (TypeError, "missing required argument 'targets_or_query'"),
            (RuntimeError, "browser websocket handshake failed"),
        ],
    )
    def test_dispatch_hands_browse_preserves_backend_exception(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc_cls: type[Exception],
        exc_msg: str,
    ) -> None:
        class FailingGhostHands:
            def browse_swarm(self, targets_or_query: Any, max_tabs: int | None, mode: str) -> dict[str, Any]:
                raise exc_cls(exc_msg)

        fake_mod = types.SimpleNamespace(GhostHands=FailingGhostHands)

        def fake_import(name: str) -> Any:
            if name == "fractalpus.ghost_hands.ghost_hands":
                return fake_mod
            return None

        monkeypatch.setattr(ab, "_try_import_optional", fake_import)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        result = ab.dispatch_hands_browse(
            urls=["https://example.com"],
            repo_root=tmp_path,
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert exc_cls.__name__ in result["error"]
        assert exc_msg in result["error"]
        assert any(exc_msg in err for err in result["errors"])

    def test_discover_desktop_windows_unavailable_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ab, "_try_import_optional", lambda _name: None)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))

        result = ab.discover_desktop_windows(repo_root=tmp_path, desktop_tier="isolated_hdesk")

        assert result["ok"] is False
        assert result["executed"] is False
        assert result["windows"] == []
        assert isinstance(result.get("error"), str) and result["error"]

    def test_discover_desktop_windows_backend_exception_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(desktop_tier: str, query: str) -> list[dict[str, Any]]:
            raise RuntimeError("window enumeration access denied")

        fake_dm = types.SimpleNamespace(discover_windows=boom)

        def fake_import(name: str) -> Any:
            if name == "fractalpus.ghost_hands.desktop_matrix":
                return fake_dm
            return None

        monkeypatch.setattr(ab, "_try_import_optional", fake_import)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))

        result = ab.discover_desktop_windows(repo_root=tmp_path, desktop_tier="isolated_hdesk")

        assert result["ok"] is False
        assert result["executed"] is False
        assert "RuntimeError" in result["error"]
        assert "window enumeration access denied" in result["error"]

    def test_capture_desktop_surface_unavailable_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ab, "_try_import_optional", lambda _name: None)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))

        result = ab.capture_desktop_surface(
            repo_root=tmp_path,
            app="notepad.exe",
            desktop_tier="isolated_hdesk",
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert result["captured"] is False
        assert isinstance(result.get("error"), str) and result["error"]

    def test_capture_desktop_surface_backend_exception_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(app: str, hwnd: str, desktop_tier: str) -> dict[str, Any]:
            raise RuntimeError("dxgi frame capture timed out")

        fake_dm = types.SimpleNamespace(capture_surface=boom)

        def fake_import(name: str) -> Any:
            if name == "fractalpus.ghost_hands.desktop_matrix":
                return fake_dm
            return None

        monkeypatch.setattr(ab, "_try_import_optional", fake_import)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))

        result = ab.capture_desktop_surface(
            repo_root=tmp_path,
            app="notepad.exe",
            desktop_tier="isolated_hdesk",
        )

        assert result["ok"] is False
        assert result["executed"] is False
        assert result["captured"] is False
        assert "RuntimeError" in result["error"]
        assert "dxgi frame capture timed out" in result["error"]


class TestProbeGhostHandsReadiness:
    """Verify readiness calculation across fresh probes, cache hits, and backends."""

    def test_fresh_and_cached_probe_not_ready_when_no_backend_or_cdp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        fresh = ab.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            probe_cdp_socket=True,
            write_cache=True,
        )
        assert fresh["from_cache"] is False
        assert fresh["ready"] is False
        assert fresh["hint"] == ab.GHOST_HANDS_NOT_READY_HINT
        assert fresh["hint"] != ab.GHOST_HANDS_READY_HINT
        assert "NOT READY" in fresh["hint"]

        cached = ab.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=True,
            probe_cdp_socket=True,
            write_cache=False,
        )
        assert cached["from_cache"] is True
        assert cached["ready"] is False
        assert cached["hint"] == ab.GHOST_HANDS_NOT_READY_HINT

    def test_probe_ready_when_native_backend_available(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ab,
            "_discover_ghost_hands_binaries",
            lambda _root: ("/usr/local/bin/ghost-hands-cli", None),
        )
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: False)

        result = ab.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            probe_cdp_socket=True,
            write_cache=False,
        )
        assert result["ready"] is True
        assert result["desktop"]["native_backend_available"] is True
        assert result["hint"] == ab.GHOST_HANDS_READY_HINT

    def test_probe_ready_when_cdp_live_without_native_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ab, "_discover_ghost_hands_binaries", lambda _root: (None, None))
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: True)

        result = ab.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            probe_cdp_socket=True,
            write_cache=False,
        )
        assert result["ready"] is True
        assert result["browser"]["cdp_live"] is True
        assert result["hint"] == ab.GHOST_HANDS_READY_HINT

    def test_probe_not_ready_when_kill_switch_engaged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "ghost_hands_kill_switch").write_text("paused", encoding="utf-8")
        monkeypatch.setattr(
            ab,
            "_discover_ghost_hands_binaries",
            lambda _root: ("/usr/local/bin/ghost-hands-cli", None),
        )
        monkeypatch.setattr(ab, "_probe_loopback_tcp", lambda *_a, **_kw: True)

        result = ab.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            probe_cdp_socket=True,
            write_cache=False,
        )
        assert result["ready"] is False
        assert result["authority"]["kill_switch_engaged"] is True
        assert result["hint"] == ab.GHOST_HANDS_KILL_SWITCH_HINT


# ---------------------------------------------------------------------------
# 2. auto_pr_visual_reflex.py — refuse <pre><code> component source theater
# ---------------------------------------------------------------------------


class TestAutoPrVisualReflexComponentSources:
    """Verify UI component source files fail closed without synthetic HTML theater."""

    @pytest.mark.parametrize("ext", [".tsx", ".jsx", ".vue", ".svelte"])
    def test_build_source_preview_html_refuses_component_sources(self, ext: str) -> None:
        with pytest.raises(RuntimeError, match="unrendered_component_source"):
            vpr._build_source_preview_html(
                f"src/App{ext}",
                "export default function App() { return <div />; }",
                theme="dark",
            )

    def test_build_source_preview_html_renders_css_swatches(self) -> None:
        html_doc = vpr._build_source_preview_html(
            "src/theme.css",
            ":root { --bg: #0d1117; --accent: #58a6ff; }",
            theme="dark",
        )
        assert "#0d1117" in html_doc
        assert "#58a6ff" in html_doc
        assert "background:#0d1117" in html_doc
        assert "background:#58a6ff" in html_doc

    @pytest.mark.parametrize("filename", ["Widget.tsx", "Panel.jsx"])
    def test_run_auto_pr_visual_reflex_fails_closed_for_component_source(
        self, tmp_path: Path, filename: str
    ) -> None:
        comp_file = tmp_path / filename
        comp_file.write_text(
            "export function Demo() { return <button>Save</button>; }\n",
            encoding="utf-8",
        )
        jev_calls: list[dict[str, Any]] = []

        def fake_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
            jev_calls.append({"args": args, "kwargs": kwargs})
            return {"status": "ok", "answer": {}}

        report = vpr.run_auto_pr_visual_reflex(
            repo_root=tmp_path,
            explicit_files=[filename],
            live=True,
            offline=False,
            ask_pack_fn=fake_ask_pack,
        )

        assert report["ok"] is False
        assert report["executed"] is False
        assert report["verdict"] == "BLOCK"
        assert report["render_failed"] is True
        assert jev_calls == []

        assert len(report["files"]) == 1
        entry = report["files"][0]
        assert entry["ok"] is False
        assert entry["executed"] is False
        assert entry["verdict"] == "BLOCK"
        assert entry["render_failed"] is True
        assert entry["renderer"] == "none"

        combined_notes = f"{entry['error']} {' '.join(entry['blocking_findings'])}"
        assert "browser" in combined_notes.lower() or "dev-server" in combined_notes.lower()
        assert "<pre><code>" in combined_notes


# ---------------------------------------------------------------------------
# 3. binary_installer.py — platform resolution, zero-cargo install, checksums
# ---------------------------------------------------------------------------


class TestBinaryInstaller:
    """Verify prebuilt binary installer platform matrix and fail-closed SHA-256 checks."""

    def test_resolve_platform_support_matrix(self) -> None:
        win = bi.resolve_platform_support(sys_platform="win32", machine="AMD64")
        assert win["supported"] is True
        assert win["asset_name"] == "fractalpus-ghost-hands-windows-x86_64.zip"
        assert win["binaries"] == ["ghost-hands-cli.exe", "ghost-handsd.exe"]

        linux = bi.resolve_platform_support(sys_platform="linux", machine="x86_64")
        assert linux["supported"] is True
        assert linux["asset_name"] == "fractalpus-ghost-hands-linux-x86_64.tar.gz"
        assert linux["binaries"] == ["ghost-hands-cli", "ghost-handsd"]

        darwin_arm = bi.resolve_platform_support(sys_platform="darwin", machine="arm64")
        assert darwin_arm["supported"] is True
        assert darwin_arm["asset_name"] == "fractalpus-ghost-hands-macos-arm64.tar.gz"
        assert darwin_arm["binaries"] == ["ghost-hands-cli", "ghost-handsd"]

        unsupported = bi.resolve_platform_support(sys_platform="freebsd14", machine="riscv64")
        assert unsupported["supported"] is False
        assert unsupported["status"] == "unsupported_platform"
        assert unsupported["asset_name"] is None
        assert unsupported["binaries"] == []

    def test_install_unsupported_platform_returns_ok_false(self, tmp_path: Path) -> None:
        result = bi.install_ghost_hands_binaries(
            version="v1.2.3",
            target_dir=tmp_path / "bin",
            sys_platform="freebsd14",
            machine="riscv64",
        )
        assert result["ok"] is False
        assert result["supported"] is False
        assert result["status"] == "unsupported_platform"

    def test_install_valid_windows_zip_without_cargo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)

        cli_bytes = b"MZ-fake-ghost-hands-cli-windows"
        daemon_bytes = b"MZ-fake-ghost-handsd-windows"
        zip_bytes = _make_zip_bytes(
            {"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": daemon_bytes}
        )
        zip_sha = _sha256_hex(zip_bytes)
        cli_sha = _sha256_hex(cli_bytes)
        daemon_sha = _sha256_hex(daemon_bytes)
        sums_text = (
            f"{zip_sha}  fractalpus-ghost-hands-windows-x86_64.zip\n"
            f"{cli_sha}  ghost-hands-cli.exe\n"
            f"{daemon_sha}  ghost-handsd.exe\n"
        ).encode()

        def fake_fetch(url: str) -> bytes:
            if url.endswith("/SHA256SUMS.txt"):
                return sums_text
            if url.endswith("/fractalpus-ghost-hands-windows-x86_64.zip"):
                return zip_bytes
            raise AssertionError(f"Unexpected URL fetched: {url}")

        target = tmp_path / "win_bin"
        result = bi.install_ghost_hands_binaries(
            version="v1.2.3",
            target_dir=target,
            fetcher=fake_fetch,
            sys_platform="win32",
            machine="AMD64",
        )

        assert result["ok"] is True
        assert result["status"] == "installed"
        assert result["verified_sha256"] is True
        assert result["sha256"] == zip_sha
        assert (target / "ghost-hands-cli.exe").read_bytes() == cli_bytes
        assert (target / "ghost-handsd.exe").read_bytes() == daemon_bytes

        receipt_path = target / bi.RECEIPT_FILENAME
        assert receipt_path.is_file()
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["asset_sha256"] == zip_sha
        assert receipt["binaries"]["ghost-hands-cli.exe"] == cli_sha
        assert receipt["binaries"]["ghost-handsd.exe"] == daemon_sha

    def test_install_valid_posix_zip_sets_executable_mode_without_cargo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)

        chmod_calls: list[tuple[str, int]] = []
        real_chmod = os.chmod

        def tracking_chmod(path: Any, mode: int) -> None:
            chmod_calls.append((str(path), mode))
            real_chmod(path, mode)

        if os.name == "nt":
            # Replace only the module-local os binding so stdlib pathlib keeps Windows semantics.
            class _PosixOsProxy:
                name = "posix"

                def chmod(self, path: Any, mode: int) -> None:
                    tracking_chmod(path, mode)

                def __getattr__(self, attr: str) -> Any:
                    return getattr(os, attr)

            monkeypatch.setattr(bi, "os", _PosixOsProxy())

        cli_bytes = b"#!/bin/sh\necho ghost-hands-cli\n"
        daemon_bytes = b"#!/bin/sh\necho ghost-handsd\n"
        tar_bytes = _make_tar_gz_bytes(
            {"ghost-hands-cli": cli_bytes, "ghost-handsd": daemon_bytes}
        )
        tar_sha = _sha256_hex(tar_bytes)
        cli_sha = _sha256_hex(cli_bytes)
        daemon_sha = _sha256_hex(daemon_bytes)
        sums_text = (
            f"{tar_sha}  fractalpus-ghost-hands-linux-x86_64.tar.gz\n"
            f"{cli_sha}  ghost-hands-cli\n"
            f"{daemon_sha}  ghost-handsd\n"
        ).encode()

        def fake_fetch(url: str) -> bytes:
            if url.endswith("/SHA256SUMS.txt"):
                return sums_text
            if url.endswith("/fractalpus-ghost-hands-linux-x86_64.tar.gz"):
                return tar_bytes
            raise AssertionError(f"Unexpected URL fetched: {url}")

        target = tmp_path / "posix_bin"
        result = bi.install_ghost_hands_binaries(
            version="v1.2.3",
            target_dir=target,
            fetcher=fake_fetch,
            sys_platform="linux",
            machine="x86_64",
        )

        assert result["ok"] is True
        assert result["status"] == "installed"
        cli_path = target / "ghost-hands-cli"
        daemon_path = target / "ghost-handsd"
        assert cli_path.read_bytes() == cli_bytes
        assert daemon_path.read_bytes() == daemon_bytes

        if sys.platform != "win32":
            assert cli_path.stat().st_mode & stat.S_IXUSR
            assert daemon_path.stat().st_mode & stat.S_IXUSR
        else:
            assert len(chmod_calls) == 2
            assert all(mode == 0o755 for _p, mode in chmod_calls)

        receipt = json.loads((target / bi.RECEIPT_FILENAME).read_text(encoding="utf-8"))
        assert receipt["binaries"]["ghost-hands-cli"] == cli_sha
        assert receipt["binaries"]["ghost-handsd"] == daemon_sha

    def test_install_archive_sha256_mismatch_fails_closed_and_leaves_dir_clean(
        self, tmp_path: Path
    ) -> None:
        zip_bytes = _make_zip_bytes(
            {"ghost-hands-cli.exe": b"cli-data", "ghost-handsd.exe": b"daemon-data"}
        )
        wrong_sha = "0" * 64
        sums_text = f"{wrong_sha}  fractalpus-ghost-hands-windows-x86_64.zip\n".encode()

        def fake_fetch(url: str) -> bytes:
            return sums_text if url.endswith("/SHA256SUMS.txt") else zip_bytes

        target = tmp_path / "clean_target"
        target.mkdir()
        with pytest.raises(bi.ChecksumVerificationError, match="SHA-256 mismatch"):
            bi.install_ghost_hands_binaries(
                version="v1.2.3",
                target_dir=target,
                fetcher=fake_fetch,
                sys_platform="win32",
                machine="AMD64",
            )

        assert list(target.iterdir()) == []

    def test_install_missing_asset_in_sha256sums_fails_closed(self, tmp_path: Path) -> None:
        zip_bytes = _make_zip_bytes(
            {"ghost-hands-cli.exe": b"cli-data", "ghost-handsd.exe": b"daemon-data"}
        )
        sums_text = f"{'a' * 64}  some-other-asset.zip\n".encode()

        def fake_fetch(url: str) -> bytes:
            return sums_text if url.endswith("/SHA256SUMS.txt") else zip_bytes

        target = tmp_path / "missing_entry"
        with pytest.raises(bi.ChecksumVerificationError, match="not found"):
            bi.install_ghost_hands_binaries(
                version="v1.2.3",
                target_dir=target,
                fetcher=fake_fetch,
                sys_platform="win32",
                machine="AMD64",
            )

        assert not target.exists()

    def test_install_per_binary_sha256_mismatch_fails_closed(self, tmp_path: Path) -> None:
        cli_bytes = b"real-cli-payload"
        daemon_bytes = b"real-daemon-payload"
        zip_bytes = _make_zip_bytes(
            {"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": daemon_bytes}
        )
        zip_sha = _sha256_hex(zip_bytes)
        bad_cli_sha = "f" * 64
        daemon_sha = _sha256_hex(daemon_bytes)
        sums_text = (
            f"{zip_sha}  fractalpus-ghost-hands-windows-x86_64.zip\n"
            f"{bad_cli_sha}  ghost-hands-cli.exe\n"
            f"{daemon_sha}  ghost-handsd.exe\n"
        ).encode()

        def fake_fetch(url: str) -> bytes:
            return sums_text if url.endswith("/SHA256SUMS.txt") else zip_bytes

        target = tmp_path / "bin_mismatch"
        with pytest.raises(bi.ChecksumVerificationError, match="ghost-hands-cli.exe"):
            bi.install_ghost_hands_binaries(
                version="v1.2.3",
                target_dir=target,
                fetcher=fake_fetch,
                sys_platform="win32",
                machine="AMD64",
            )

        assert not (target / "ghost-hands-cli.exe").exists()
        assert not (target / "ghost-handsd.exe").exists()
        assert not (target / bi.RECEIPT_FILENAME).exists()

    def test_install_dry_run_returns_release_urls_without_writing_files(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "dry_run_bin"
        result = bi.install_ghost_hands_binaries(
            version="v3.4.0",
            target_dir=target,
            dry_run=True,
            sys_platform="win32",
            machine="AMD64",
        )

        assert result["ok"] is True
        assert result["status"] == "dry_run"
        assert result["dry_run"] is True
        assert (
            result["asset_url"]
            == "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/"
            "fractalpus-ghost-hands-windows-x86_64.zip"
        )
        assert (
            result["checksums_url"]
            == "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/SHA256SUMS.txt"
        )
        assert not target.exists()
