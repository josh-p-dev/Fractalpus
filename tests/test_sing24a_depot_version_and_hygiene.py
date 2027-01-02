"""Behavioral tests for SING-24A (#9796): depot verify version resolution & pre-pr native-hygiene."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import importlib.metadata
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands import depot_cmd
from fractalpus.native_cutover.hygiene_native_bridge import run_native_hygiene_scan
from fractalpus.smartscripts.compiler import (
    SmartScriptStep,
    generate_script_source,
    validate_step_safety,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    _spec_from_manifest,
    build_fleet_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PRE_PR_PACK_PATH = REPO_ROOT / "smartscripts" / "packs" / "fleet" / "pre-pr-verify.smartscript.json"


class TestDepotVerifyVersionResolution:
    """Tests for installed smartscript-depot version resolution and human formatting."""

    def test_resolve_prefers_importlib_metadata(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "0.31.2" if pkg == "smartscript-depot" else "0.0.0")
        installed, version = depot_cmd._resolve_installed_depot_version()
        assert installed is True
        assert version == "0.31.2"

    def test_resolve_falls_back_to_module_dunder_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _missing(pkg: str) -> str:
            raise importlib.metadata.PackageNotFoundError(pkg)

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        real_import = importlib.import_module

        def _fake_import(name: str, package: str | None = None) -> Any:
            if name == "smartscript_depot":
                return SimpleNamespace(__version__="0.30.5")
            return real_import(name, package)

        monkeypatch.setattr(importlib, "import_module", _fake_import)
        installed, version = depot_cmd._resolve_installed_depot_version()
        assert installed is True
        assert version == "0.30.5"

    def test_resolve_returns_false_when_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _missing(pkg: str) -> str:
            raise importlib.metadata.PackageNotFoundError(pkg)

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        real_import = importlib.import_module

        def _fake_import(name: str, package: str | None = None) -> Any:
            if name == "smartscript_depot":
                raise ImportError("No module named 'smartscript_depot'")
            return real_import(name, package)

        monkeypatch.setattr(importlib, "import_module", _fake_import)
        installed, version = depot_cmd._resolve_installed_depot_version()
        assert installed is False
        assert version is None

    def test_format_human_verify_omitting_version_resolves_package_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            importlib.metadata, "version", lambda pkg: "0.29.9" if pkg == "smartscript-depot" else "0.0.0"
        )
        out = depot_cmd._format_human(
            "verify",
            {"installed": True, "ok": True, "verified": True, "signature_verified": True, "target": "demo.json"},
        )
        first_line = out.splitlines()[0]
        assert first_line == "ssdepot (verify): installed=True version=0.29.9"
        assert "version=unknown" not in out

    def test_format_human_verify_ok_without_installed_flag_resolves_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            importlib.metadata, "version", lambda pkg: "0.32.0" if pkg == "smartscript-depot" else "0.0.0"
        )
        out = depot_cmd._format_human(
            "verify",
            {"ok": True, "verified": False, "signature_verified": False, "target": "unsigned.json"},
        )
        first_line = out.splitlines()[0]
        assert first_line == "ssdepot (verify): installed=True version=0.32.0"
        assert "version=unknown" not in out

    def test_format_human_uninstalled_emits_clean_diagnostic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _missing(pkg: str) -> str:
            raise importlib.metadata.PackageNotFoundError(pkg)

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        real_import = importlib.import_module

        def _fake_import(name: str, package: str | None = None) -> Any:
            if name == "smartscript_depot":
                raise ImportError("No module named 'smartscript_depot'")
            return real_import(name, package)

        monkeypatch.setattr(importlib, "import_module", _fake_import)
        out = depot_cmd._format_human(
            "verify",
            {"installed": False, "ok": False, "verified": False, "signature_verified": False, "target": "demo.json"},
        )
        lines = out.splitlines()
        assert lines[0] == "ssdepot (verify): installed=False version=not-installed"
        assert "version=unknown" not in out
        assert any(line.startswith("hint: ") and "smartscript-depot" in line for line in lines)

    def test_format_human_installed_without_resolvable_version_reports_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _missing(pkg: str) -> str:
            raise importlib.metadata.PackageNotFoundError(pkg)

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        real_import = importlib.import_module

        def _fake_import(name: str, package: str | None = None) -> Any:
            if name == "smartscript_depot":
                return SimpleNamespace()
            return real_import(name, package)

        monkeypatch.setattr(importlib, "import_module", _fake_import)
        out = depot_cmd._format_human(
            "verify",
            {"installed": True, "ok": True, "target": "demo.json"},
        )
        assert out.splitlines()[0] == "ssdepot (verify): installed=True version=unavailable"
        assert "version=unknown" not in out

    def test_cmd_depot_verify_json_populates_missing_version(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(
            importlib.metadata, "version", lambda pkg: "0.33.1" if pkg == "smartscript-depot" else "0.0.0"
        )
        monkeypatch.setattr(
            depot_cmd,
            "verify_depot_pack",
            lambda *args, **kwargs: {
                "installed": True,
                "ok": True,
                "verified": True,
                "signature_verified": True,
                "target": "pack.json",
            },
        )
        ns = argparse.Namespace(
            depot_command="verify",
            json=True,
            target_pos="pack.json",
            target=None,
            allow_unsigned=False,
            public_key=None,
        )
        rc = depot_cmd.cmd_depot(ns)
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["version"] == "0.33.1"
        assert payload["installed"] is True


class TestPrePrVerifyNativeHygienePack:
    """Tests for native hygiene-scan wiring in pre-pr-verify.smartscript.json."""

    def test_pack_schema_steps_and_safety_validation(self) -> None:
        raw = json.loads(PRE_PR_PACK_PATH.read_text(encoding="utf-8"))
        assert raw["skill_id"] == "pre-pr-verify"
        spec = _spec_from_manifest(raw)
        assert len(spec.steps) == 2

        hygiene_step = spec.steps[0]
        assert isinstance(hygiene_step, SmartScriptStep)
        assert hygiene_step.step_kind == "shell"
        assert hygiene_step.action == "native-hygiene"
        assert SmartScriptStep.from_dict(raw["steps"][0]).optional is True
        assert hygiene_step.params["argv"] == [
            "fractalpus",
            "native-hygiene",
            "--path",
            "{{repo_root}}",
            "--json",
        ]
        ok_hygiene, reason_hygiene = validate_step_safety(hygiene_step)
        assert ok_hygiene is True, reason_hygiene

        checks_step = spec.steps[1]
        assert checks_step.step_kind == "python_callable"
        assert checks_step.action == "fleet.pre_pr.run_checks"
        ok_checks, reason_checks = validate_step_safety(checks_step)
        assert ok_checks is True, reason_checks

        assert any(c.name == "checks_passed" for c in spec.postconditions)

    def test_build_fleet_manifest_and_generate_script_source(self) -> None:
        manifest, script_source = build_fleet_manifest("pre-pr-verify")
        assert manifest.skill_id == "pre-pr-verify"
        assert [s.action for s in manifest.steps] == ["native-hygiene", "fleet.pre_pr.run_checks"]
        ast.parse(script_source)
        regenerated = generate_script_source(manifest)
        ast.parse(regenerated)

    def test_native_hygiene_falls_back_gracefully_when_binary_absent(self, tmp_path: Path) -> None:
        clean_file = tmp_path / "clean.py"
        clean_file.write_text("value = 42\n", encoding="utf-8")

        clean_report = run_native_hygiene_scan(
            tmp_path,
            binary_path=tmp_path / "does-not-exist-native",
        )
        assert clean_report["ok"] is True
        assert clean_report["used_native"] is False
        assert clean_report["fallback_reason"] == "binary_absent"
        assert clean_report["scanned_count"] == 1
        assert clean_report["findings"] == []

        # Construct synthetic Bucket-A host path via concatenation to keep this test file clean.
        bad_path = "C:" + "\\" + "Users" + "\\" + "example_user" + "\\" + "secret.txt"
        dirty_file = tmp_path / "dirty.txt"
        dirty_file.write_text(f"path = {bad_path}\n", encoding="utf-8")

        dirty_report = run_native_hygiene_scan(
            tmp_path,
            binary_path=tmp_path / "does-not-exist-native",
        )
        assert dirty_report["ok"] is False
        assert dirty_report["used_native"] is False
        assert dirty_report["fallback_reason"] == "binary_absent"
        assert len(dirty_report["findings"]) == 1
        assert dirty_report["findings"][0]["rule"] == "host_path_windows_users"

    def test_native_hygiene_falls_back_when_binary_lacks_subcommand(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "repo"
        target.mkdir()
        (target / "ok.py").write_text("print('hi')\n", encoding="utf-8")

        fake_bin = tmp_path / "fractalpus-native"
        fake_bytes = b"fake-native-binary-bytes"
        fake_bin.write_bytes(fake_bytes)
        expected_sha = hashlib.sha256(fake_bytes).hexdigest()

        def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=args[0] if args else [],
                returncode=2,
                stdout="",
                stderr="error: unknown subcommand 'hygiene-scan'",
            )

        monkeypatch.setattr(subprocess, "run", _fake_run)
        report = run_native_hygiene_scan(
            target,
            binary_path=fake_bin,
            expected_sha256=expected_sha,
        )
        assert report["ok"] is True
        assert report["used_native"] is False
        assert report["fallback_reason"] == "native_subcommand_unsupported"
        assert report["binary_sha256"] == expected_sha
        assert report["scanned_count"] == 1
