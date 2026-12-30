"""Behavioral tests for universal desktop app discovery and Blood S0 dispatch."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIVERSAL_APPS_PY = REPO_ROOT / "fractalpus" / "ghost_hands" / "universal_apps.py"
NATIVE_PKG_DIR = REPO_ROOT / "native" / "universal_apps_s0"

from fractalpus.ghost_hands.universal_apps import (
    AudioPlugin,
    DiscoveredApp,
    DiscoveryReceipt,
    GpuDevice,
    UniversalAppRegistry,
    classify_executable,
    discover_universal_apps,
)


def _create_fake_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ-fake-executable")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _make_stub_native_bin(tmp_path: Path, body: str) -> Path:
    """Create a cross-platform runnable stub for FRACTALPUS_UNIVERSAL_APPS_S0_BIN."""
    script = tmp_path / "stub_s0.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / "stub_s0.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / "stub_s0.sh"
    wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


class TestClassifyExecutable:
    @pytest.mark.parametrize(
        ("filename", "expected_domain", "required_channels"),
        [
            ("blender.exe", "3d_render", {"cli_scripting", "python_api"}),
            ("reaper.exe", "daw_audio", {"uia"}),
            ("chrome.exe", "browser_cdp", {"cdp"}),
            ("ffmpeg.exe", "media_mux", {"cli_scripting"}),
            ("code.exe", "ide_code", {"uia"}),
            ("gimp.exe", "creative_gui", {"uia"}),
        ],
    )
    def test_domain_and_channel_classification(
        self,
        tmp_path: Path,
        filename: str,
        expected_domain: str,
        required_channels: set[str],
    ) -> None:
        exe = _create_fake_exe(tmp_path / filename)
        app = classify_executable(exe)
        assert isinstance(app, DiscoveredApp)
        assert app.domain == expected_domain
        assert app.executable_path == str(exe)
        assert required_channels.issubset(set(app.channels))
        assert app.app_id
        assert app.display_name
        assert app.classifier == "python_fallback"


class TestSyntheticAppTreeDiscovery:
    def test_discovers_apps_deduplicates_and_finds_audio_plugins(self, tmp_path: Path) -> None:
        apps_root = tmp_path / "apps"
        dup_root = tmp_path / "apps_dup"
        plugins_root = tmp_path / "plugins"

        expected_exes = [
            "blender.exe",
            "reaper.exe",
            "chrome.exe",
            "ffmpeg.exe",
            "code.exe",
            "gimp.exe",
        ]
        for name in expected_exes:
            _create_fake_exe(apps_root / name.removesuffix(".exe") / name)
        # Duplicate blender.exe under a second root should be deduplicated.
        _create_fake_exe(dup_root / "blender.exe")

        # Create skipped noise directory that must not dominate or break scan.
        _create_fake_exe(apps_root / "node_modules" / "ignored.exe")

        # Create audio plugin files across all four formats.
        plugin_files = {
            "vst3": plugins_root / "VST3" / "MySynth.vst3",
            "clap": plugins_root / "CLAP" / "MyFilter.clap",
            "sfz": plugins_root / "SFZ" / "Piano.sfz",
            "sf2": plugins_root / "SF2" / "Strings.sf2",
        }
        for p in plugin_files.values():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fake-plugin-data")

        registry = UniversalAppRegistry(
            app_roots=[apps_root, dup_root],
            audio_plugin_roots=[plugins_root],
        )
        receipt = registry.discover(include_gpus=False)

        assert isinstance(receipt, DiscoveryReceipt)
        assert receipt.elapsed_ms >= 0
        assert receipt.elapsed_ms < 5000

        by_id = {app.app_id: app for app in receipt.apps}
        assert len(by_id) == len(receipt.apps), "discovered apps must be deduplicated by app_id"

        found_domains = {app.domain for app in receipt.apps}
        assert {
            "3d_render",
            "daw_audio",
            "browser_cdp",
            "media_mux",
            "ide_code",
            "creative_gui",
        }.issubset(found_domains)

        found_names = {Path(app.executable_path).name.lower() for app in receipt.apps}
        assert "ignored.exe" not in found_names

        plugin_formats = {p.format for p in receipt.audio_plugins}
        assert {"vst3", "clap", "sfz", "sf2"}.issubset(plugin_formats)
        assert all(isinstance(p, AudioPlugin) for p in receipt.audio_plugins)


class TestLiveDiscoveryInvariants:
    def test_live_receipt_structure_and_honesty(self) -> None:
        receipt = discover_universal_apps()
        assert isinstance(receipt, DiscoveryReceipt)
        assert isinstance(receipt.elapsed_ms, (int, float))
        assert receipt.elapsed_ms >= 0
        assert receipt.platform_os
        assert receipt.timestamp_utc
        assert isinstance(receipt.apps, list)
        assert isinstance(receipt.gpus, list)
        assert isinstance(receipt.audio_plugins, list)
        assert isinstance(receipt.scanned_roots, list)
        assert all(isinstance(g, GpuDevice) for g in receipt.gpus)

        # Honest native vs fallback invariants.
        if receipt.used_native:
            assert receipt.binary_sha256 is not None and len(receipt.binary_sha256) == 64
            assert receipt.fallback_reason is None
        else:
            assert receipt.binary_sha256 is None
            assert isinstance(receipt.fallback_reason, str) and receipt.fallback_reason.strip()

        # Round-trip JSON serializability.
        payload = receipt.to_dict()
        encoded = json.dumps(payload)
        decoded = json.loads(encoded)
        assert decoded["used_native"] == receipt.used_native
        assert decoded["platform_os"] == receipt.platform_os

    def test_no_hardcoded_machine_username_in_source(self) -> None:
        assert UNIVERSAL_APPS_PY.exists(), "universal_apps.py must exist"
        source = UNIVERSAL_APPS_PY.read_text(encoding="utf-8")
        username = os.environ.get("USERNAME") or os.environ.get("USER") or ""
        if len(username) >= 4:
            # Check for hardcoded path segments like Users/<username> or home/<username>.
            lower_src = source.lower()
            lower_user = username.lower()
            assert f"users\\{lower_user}" not in lower_src
            assert f"users/{lower_user}" not in lower_src
            assert f"home/{lower_user}" not in lower_src


class TestNativeBloodS0Dispatch:
    def test_native_blood_package_files_exist(self) -> None:
        assert (NATIVE_PKG_DIR / "package.blood").is_file()
        assert (NATIVE_PKG_DIR / "src" / "main.blood").is_file()

    def test_native_dispatch_with_stub_binary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exe = _create_fake_exe(tmp_path / "apps" / "blender.exe")
        stub = _make_stub_native_bin(
            tmp_path,
            """
            import json
            import sys
            from pathlib import Path

            lines = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]
            apps = []
            for p in lines:
                stem = Path(p).stem.lower()
                apps.append({
                    "app_id": stem,
                    "display_name": stem.title(),
                    "executable_path": p,
                    "domain": "3d_render",
                    "channels": ["cli_scripting", "python_api"],
                    "version": "",
                    "source": "native_stub",
                    "confidence": 1.0,
                    "classifier": "blood_s0",
                })
            print(json.dumps({"apps": apps, "classifier": "blood_s0"}))
            """,
        )
        expected_sha = hashlib.sha256(stub.read_bytes()).hexdigest()
        monkeypatch.setenv("FRACTALPUS_UNIVERSAL_APPS_S0_BIN", str(stub))

        registry = UniversalAppRegistry(
            app_roots=[tmp_path / "apps"],
            audio_plugin_roots=[],
        )
        receipt = registry.discover()
        assert receipt.used_native is True
        assert receipt.binary_sha256 == expected_sha
        assert receipt.fallback_reason is None
        assert len(receipt.apps) == 1
        assert receipt.apps[0].executable_path == str(exe)
        assert receipt.apps[0].classifier in {"blood_s0", "native_s0"}

    def test_fail_closed_when_binary_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _create_fake_exe(tmp_path / "apps" / "ffmpeg.exe")
        missing = tmp_path / "does_not_exist_s0.exe"
        monkeypatch.setenv("FRACTALPUS_UNIVERSAL_APPS_S0_BIN", str(missing))

        registry = UniversalAppRegistry(
            app_roots=[tmp_path / "apps"],
            audio_plugin_roots=[],
        )
        receipt = registry.discover()
        assert receipt.used_native is False
        assert receipt.binary_sha256 is None
        assert receipt.fallback_reason
        assert any(a.domain == "media_mux" for a in receipt.apps)

    def test_fail_closed_when_binary_exits_nonzero(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _create_fake_exe(tmp_path / "apps" / "code.exe")
        failing_stub = _make_stub_native_bin(
            tmp_path,
            """
            import sys
            sys.stderr.write("boom\\n")
            sys.exit(2)
            """,
        )
        monkeypatch.setenv("FRACTALPUS_UNIVERSAL_APPS_S0_BIN", str(failing_stub))

        registry = UniversalAppRegistry(
            app_roots=[tmp_path / "apps"],
            audio_plugin_roots=[],
        )
        receipt = registry.discover()
        assert receipt.used_native is False
        assert receipt.binary_sha256 is None
        assert receipt.fallback_reason
        assert any(a.domain == "ide_code" for a in receipt.apps)


class TestWorldStatePublication:
    def test_publish_to_world_state_with_none_fabric(self, tmp_path: Path) -> None:
        _create_fake_exe(tmp_path / "apps" / "gimp.exe")
        registry = UniversalAppRegistry(
            app_roots=[tmp_path / "apps"],
            audio_plugin_roots=[],
        )
        receipt = registry.discover()
        # When SharedWorldStateFabric is not yet merged, fabric=None returns False gracefully.
        result = registry.publish_to_world_state(receipt, fabric=None)
        assert isinstance(result, bool)

    def test_publish_to_world_state_with_stub_fabric(self, tmp_path: Path) -> None:
        _create_fake_exe(tmp_path / "apps" / "gimp.exe")
        registry = UniversalAppRegistry(
            app_roots=[tmp_path / "apps"],
            audio_plugin_roots=[],
        )
        receipt = registry.discover()

        published_calls: list[tuple[str, object]] = []

        class _StubFabric:
            def publish(self, topic: str, payload: object) -> None:
                published_calls.append((topic, payload))

        ok = registry.publish_to_world_state(receipt, fabric=_StubFabric())
        assert ok is True
        assert len(published_calls) >= 1
