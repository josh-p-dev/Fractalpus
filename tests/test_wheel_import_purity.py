"""Behavioral tests for clean-room wheel import purity bridge and CLI command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.commands import get_command_spec, wheel_purity_cmd
from fractalpus.wheel_import_bridge import (
    audit_clean_room_imports,
    format_audit_report_text,
    load_config_safe,
    resolve_config_loader,
    resolve_internal_module,
    resolve_vitals_module,
    scan_static_scripts_imports,
)


def test_package_internal_resolution_helpers() -> None:
    cfg_mod = resolve_config_loader()
    assert cfg_mod is not None
    assert callable(getattr(cfg_mod, "load_config", None))

    cfg = load_config_safe()
    assert isinstance(cfg, dict)

    # Missing module degrades gracefully to None rather than raising ImportError.
    assert resolve_internal_module("definitely_nonexistent_internal_organ_xyz") is None
    # Vitals helper either resolves a module or returns None cleanly.
    vitals = resolve_vitals_module()
    assert vitals is None or hasattr(vitals, "__name__")


def test_static_scanner_detects_unconditional_scripts_imports(tmp_path: Path) -> None:
    clean_cmd = tmp_path / "clean_cmd.py"
    clean_cmd.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import scripts.type_only\n"
        "try:\n"
        "    import scripts.optional_fallback\n"
        "except ImportError:\n"
        "    pass\n",
        encoding="utf-8",
    )

    bad_cmd = tmp_path / "bad_cmd.py"
    bad_cmd.write_text(
        "import scripts.forbidden_direct\n"
        "from scripts.config_loader import load_config\n",
        encoding="utf-8",
    )

    violations = scan_static_scripts_imports(tmp_path)
    assert len(violations) == 2
    assert all(v["module"] == "bad_cmd" for v in violations)
    imports = {v["import"] for v in violations}
    assert "import scripts.forbidden_direct" in imports
    assert "from scripts.config_loader import load_config" in imports


def test_clean_room_subprocess_detects_scripts_runtime_warning(tmp_path: Path) -> None:
    bad_cmd = tmp_path / "broken_scripts_cmd.py"
    bad_cmd.write_text(
        "import scripts.config_loader\n",
        encoding="utf-8",
    )

    report = audit_clean_room_imports(commands_dir=tmp_path)
    assert report["status"] == "fail"
    assert report["clean_room_passed"] is False
    assert report["scanned_modules"] == 1
    assert len(report["static_violations"]) == 1
    assert len(report["scripts_runtime_warnings"]) >= 1
    assert any(
        "No module named 'scripts" in w["message"]
        for w in report["scripts_runtime_warnings"]
    )
    rendered = format_audit_report_text(report)
    assert "FAIL" in rendered
    assert "broken_scripts_cmd" in rendered


def test_clean_room_subprocess_passes_on_clean_command_dir(tmp_path: Path) -> None:
    good_cmd = tmp_path / "pure_cell_cmd.py"
    good_cmd.write_text(
        "from fractalpus.commands import CommandSpec\n"
        "from fractalpus.wheel_import_bridge import resolve_config_loader\n"
        "assert resolve_config_loader() is not None\n"
        "COMMAND_SPEC = CommandSpec(name='pure-cell', help='Pure cell')\n",
        encoding="utf-8",
    )

    report = audit_clean_room_imports(commands_dir=tmp_path)
    assert report["status"] == "pass"
    assert report["clean_room_passed"] is True
    assert report["scanned_modules"] == 1
    assert report["static_violations"] == []
    assert report["scripts_runtime_warnings"] == []


def test_live_cli_command_registration_and_execution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = get_command_spec("wheel-purity")
    assert spec is not None
    assert spec.name == "wheel-purity"
    assert spec.group == "packaging"

    good_cmd = tmp_path / "sample_cmd.py"
    good_cmd.write_text(
        "from fractalpus.commands import CommandSpec\n"
        "COMMAND_SPEC = CommandSpec(name='sample-cmd', help='Sample')\n",
        encoding="utf-8",
    )

    rc = wheel_purity_cmd.main(
        ["--commands-dir", str(tmp_path), "--json", "--strict"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "pass"
    assert payload["clean_room_passed"] is True
    assert payload["config_loader_resolved"] is True

    bad_cmd = tmp_path / "bad_cell_cmd.py"
    bad_cmd.write_text("import scripts.missing_mod\n", encoding="utf-8")
    rc_fail = wheel_purity_cmd.main(
        ["--commands-dir", str(tmp_path), "--static-only", "--json", "--strict"]
    )
    assert rc_fail == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["status"] == "fail"
    assert len(fail_payload["static_violations"]) == 1
