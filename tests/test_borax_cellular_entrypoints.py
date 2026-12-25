"""Behavioral tests for self-registering cellular entrypoint discovery in borax_stub_audit."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_borax_audit_module() -> Any:
    script_path = REPO_ROOT / "scripts" / "borax_stub_audit.py"
    module_name = "_test_borax_stub_audit_cellular_mod"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_command_cell_wires_engine_live_while_orphan_fails_closed(tmp_path: Path) -> None:
    mod = _load_borax_audit_module()

    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "commands" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "commands" / "foo_cmd.py",
        "from fractalpus.foo_pkg.engine import run_engine\n\n"
        "def cmd_foo(args):\n"
        "    return run_engine()\n",
    )
    _write(tmp_path / "fractalpus" / "foo_pkg" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "foo_pkg" / "engine.py",
        "def run_engine() -> int:\n"
        "    return 0\n",
    )
    _write(tmp_path / "fractalpus" / "orphan_pkg" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "orphan_pkg" / "dead.py",
        "def unused_helper() -> int:\n"
        "    return 42\n",
    )

    report = mod.run_borax_stub_audit(tmp_path)
    scorecard = {entry.module: entry for entry in report.wiring_scorecard}

    assert scorecard["fractalpus.foo_pkg.engine"].status == "WIRED_LIVE"
    assert "fractalpus/commands/foo_cmd.py" in scorecard["fractalpus.foo_pkg.engine"].live_entrypoints

    dead_alarms = [
        alarm
        for alarm in report.alarms
        if alarm.alarm_class == "DEAD_SHELFWARE_ENGINE"
    ]
    dead_symbols = {alarm.symbol for alarm in dead_alarms}
    assert "fractalpus.foo_pkg.engine" not in dead_symbols
    assert "fractalpus.orphan_pkg.dead" in dead_symbols
    assert scorecard["fractalpus.orphan_pkg.dead"].status == "DEAD_SHELFWARE"


def test_bus_and_organ_probe_cells_wire_engines_and_skip_private_underscore_files(
    tmp_path: Path,
) -> None:
    mod = _load_borax_audit_module()

    _write(tmp_path / "fractalpus" / "__init__.py", "")

    # Self-registering bus cell
    _write(tmp_path / "fractalpus" / "bus" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "bus" / "bar_bus.py",
        "from fractalpus.bar_pkg.worker import execute\n\n"
        "def register_bar():\n"
        "    return execute()\n",
    )
    _write(tmp_path / "fractalpus" / "bar_pkg" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "bar_pkg" / "worker.py",
        "def execute() -> str:\n"
        "    return 'ok'\n",
    )

    # Self-registering organ probe cell
    _write(tmp_path / "fractalpus" / "organ_probes" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "organ_probes" / "baz_probe.py",
        "from fractalpus.baz_pkg.monitor import check_health\n\n"
        "def probe() -> dict[str, bool]:\n"
        "    return {'ok': check_health()}\n",
    )
    _write(tmp_path / "fractalpus" / "baz_pkg" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "baz_pkg" / "monitor.py",
        "def check_health() -> bool:\n"
        "    return True\n",
    )

    # Private underscore file in commands/ is NOT auto-discovered by commands/__init__.py
    _write(tmp_path / "fractalpus" / "commands" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "commands" / "_private_helper.py",
        "from fractalpus.shadow_pkg.hidden import secret_work\n\n"
        "def helper() -> int:\n"
        "    return secret_work()\n",
    )
    _write(tmp_path / "fractalpus" / "shadow_pkg" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "shadow_pkg" / "hidden.py",
        "def secret_work() -> int:\n"
        "    return 1\n",
    )

    report = mod.run_borax_stub_audit(tmp_path)
    scorecard = {entry.module: entry for entry in report.wiring_scorecard}

    assert scorecard["fractalpus.bar_pkg.worker"].status == "WIRED_LIVE"
    assert "fractalpus/bus/bar_bus.py" in scorecard["fractalpus.bar_pkg.worker"].live_entrypoints

    assert scorecard["fractalpus.baz_pkg.monitor"].status == "WIRED_LIVE"
    assert (
        "fractalpus/organ_probes/baz_probe.py"
        in scorecard["fractalpus.baz_pkg.monitor"].live_entrypoints
    )

    # Underscore-prefixed helper must not whitelist shadow_pkg.hidden
    dead_symbols = {
        alarm.symbol
        for alarm in report.alarms
        if alarm.alarm_class == "DEAD_SHELFWARE_ENGINE"
    }
    assert "fractalpus.shadow_pkg.hidden" in dead_symbols
    assert scorecard["fractalpus.shadow_pkg.hidden"].status == "DEAD_SHELFWARE"
