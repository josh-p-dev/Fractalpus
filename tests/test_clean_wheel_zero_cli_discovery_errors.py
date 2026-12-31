"""Clean-wheel / sterile downstream CLI discovery gate tests.

Verifies that:
1. ``run_sterile_downstream_import_gate()`` passes with zero CLI discovery
   errors, zero failures, and zero degraded import errors when ``cwd/scripts/``
   shadows top-level ``scripts.*``.
2. All 18 previously shadowed command modules import cleanly and register
   their CLI parsers without error under a hostile dummy ``scripts/`` package.
3. ``evaluate_gate_ok()`` fails closed when any CLI discovery error is present.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.sterile_downstream_import_gate import (
    REPO_ROOT,
    _write_hostile_scripts_package,
    evaluate_gate_ok,
    run_sterile_downstream_import_gate,
)

CURED_COMMAND_MODULES: tuple[str, ...] = (
    "autophagy_bot_cmd",
    "autopilot_cmd",
    "autopilot_health_cmd",
    "autopilot_ipc_cmd",
    "autopilot_wire_cmd",
    "cleanroom_release_cmd",
    "end_user_proof_cmd",
    "flywheel_crucible_cmd",
    "genius_capsule_cmd",
    "handoff_capsule_cmd",
    "hub_scale_cmd",
    "lifecycle_consumption_cmd",
    "meld_sync_cmd",
    "packaging_parity_cmd",
    "prompt_audit_cmd",
    "proprioception_cmd",
    "release_precut_gate_cmd",
    "release_sim_cmd",
    "release_train_cmd",
    "rubric_antibodies_cmd",
    "supervisor_daemon_cmd",
)

_CURED_PROBE_SCRIPT = r"""
import argparse
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path

pkg_dir = Path(os.environ["FRACTALPUS_GATE_PKG_DIR"]).resolve()
repo_root = pkg_dir.parent.resolve()
cwd_resolved = Path.cwd().resolve()
modules = json.loads(os.environ["FRACTALPUS_CURED_MODULES"])

cleaned = []
for entry in sys.path:
    if entry == "":
        continue
    try:
        resolved = Path(entry).resolve()
    except OSError:
        cleaned.append(entry)
        continue
    if resolved in (repo_root, cwd_resolved):
        continue
    cleaned.append(entry)

sys.path[:] = [str(cwd_resolved), *cleaned]

scripts_mod = importlib.import_module("scripts")
scripts_file = Path(getattr(scripts_mod, "__file__", "") or "").resolve()
hostile_init = (cwd_resolved / "scripts" / "__init__.py").resolve()
scripts_resolved_to_hostile = (
    scripts_file == hostile_init
    and bool(getattr(scripts_mod, "HOSTILE_DOWNSTREAM_SCRIPTS", False))
)

if "fractalpus" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "fractalpus",
        pkg_dir / "__init__.py",
        submodule_search_locations=[str(pkg_dir)],
    )
    assert spec is not None and spec.loader is not None
    pkg_mod = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus"] = pkg_mod
    spec.loader.exec_module(pkg_mod)

results = {}
for name in modules:
    fq = f"fractalpus.commands.{name}"
    try:
        mod = importlib.import_module(fq)
        spec_obj = getattr(mod, "COMMAND_SPEC", None)
        register = (
            getattr(spec_obj, "register_parser", None)
            or getattr(spec_obj, "register_subparser", None)
            or getattr(mod, "register_parser", None)
            or getattr(mod, "register_subparser", None)
            or getattr(mod, "register", None)
        )
        if not callable(register):
            results[name] = {"ok": False, "error": f"{fq} has no callable COMMAND_SPEC.register_parser"}
            continue
        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="cmd")
        register(subparsers)
        results[name] = {"ok": True}
    except BaseException as exc:
        results[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

print(
    json.dumps(
        {
            "scripts_resolved_to_hostile": scripts_resolved_to_hostile,
            "results": results,
        },
        sort_keys=True,
    )
)
"""


def test_sterile_downstream_import_gate_zero_cli_discovery_errors() -> None:
    report = run_sterile_downstream_import_gate(timeout_seconds=120.0)
    assert report["scripts_resolved_to_hostile"] is True
    assert report["cli_discovery_errors"] == []
    assert report["failures"] == []
    assert report["degraded_import_errors"] == []
    assert report["ok"] is True


def test_cured_command_modules_import_and_register_under_hostile_scripts() -> None:
    pkg_dir = (REPO_ROOT / "fractalpus").resolve()
    with tempfile.TemporaryDirectory(prefix="fractalpus_cured_cmds_") as tmp:
        tmp_path = Path(tmp).resolve()
        _write_hostile_scripts_package(tmp_path)

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["FRACTALPUS_GATE_PKG_DIR"] = str(pkg_dir)
        env["FRACTALPUS_CURED_MODULES"] = json.dumps(list(CURED_COMMAND_MODULES))
        env["FRACTALPUS_QUIET_DEGRADED_ORGANS"] = "1"

        proc = subprocess.run(
            [sys.executable, "-c", _CURED_PROBE_SCRIPT],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["scripts_resolved_to_hostile"] is True
    failed = {
        name: info
        for name, info in payload["results"].items()
        if not info.get("ok")
    }
    assert failed == {}, f"Cured command modules failed under hostile scripts/: {failed}"


def test_gate_evaluate_ok_fails_closed_on_cli_discovery_error() -> None:
    clean_report = {
        "failures": [],
        "cli_discovery_errors": [],
        "degraded_import_errors": [],
        "degraded_organs": [],
    }
    assert evaluate_gate_ok(clean_report) is True

    failing_report = {
        "failures": [],
        "cli_discovery_errors": [
            {
                "module": "fractalpus.commands.synthetic_broken_cmd",
                "type": "AssertionError",
                "error": "shadowed by downstream repo scripts/!",
                "path": "synthetic/path.py",
            }
        ],
        "degraded_import_errors": [],
        "degraded_organs": [],
    }
    assert evaluate_gate_ok(failing_report) is False
