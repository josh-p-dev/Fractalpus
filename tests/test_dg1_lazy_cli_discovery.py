"""DG-1 #8493: Tests for zero-import AST command manifest & lazy single-cell CLI discovery."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import scan_command_manifest, scan_command_metadata


def _run_py(code: str, cwd: Path | None = None) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"subprocess failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


def test_drop_in_cell_manifest_discovers_name_and_aliases(tmp_path: Path) -> None:
    cell = tmp_path / "sample_dropin_cell.py"
    cell.write_text(
        'from fractalpus.commands import CommandSpec\n'
        'COMMAND_SPEC = CommandSpec(\n'
        '    name="sample-dropin",\n'
        '    help="Sample drop-in cell",\n'
        '    aliases=("sd-alias", "sample_dropin_alt"),\n'
        '    group="lab",\n'
        ')\n',
        encoding="utf-8",
    )

    manifest = scan_command_manifest(tmp_path, reload=True)
    metadata = scan_command_metadata(tmp_path, reload=True)

    assert manifest["sample-dropin"] == "sample_dropin_cell"
    assert manifest["sd-alias"] == "sample_dropin_cell"
    assert manifest["sample_dropin_alt"] == "sample_dropin_cell"
    assert "sample-dropin" in metadata
    assert "fractalpus.commands.sample_dropin_cell" not in sys.modules


def test_get_command_spec_lazy_resolves_without_import_storm() -> None:
    code = r"""
import json, sys, time
import fractalpus.commands as cmds

t0 = time.perf_counter()
spec_missing = cmds.get_command_spec("definitely-does-not-exist-dg1")
elapsed_missing_ms = (time.perf_counter() - t0) * 1000.0

t1 = time.perf_counter()
spec_octopus = cmds.get_command_spec("octopus-census")
elapsed_octopus_ms = (time.perf_counter() - t1) * 1000.0

spec_lifecycle = cmds.get_command_spec("lifecycle-audit")

loaded_cmd_modules = sorted(
    m for m in sys.modules
    if m.startswith("fractalpus.commands.")
    and m not in ("fractalpus.commands.__init__",)
)
payload = {
    "missing_is_none": spec_missing is None,
    "discovered_default": cmds._DISCOVERED_DEFAULT,
    "crucible_loaded": "fractalpus.crucibles.mission_control_hud_e2e_proof" in sys.modules,
    "octopus_name": spec_octopus.name if spec_octopus is not None else None,
    "lifecycle_name": spec_lifecycle.name if spec_lifecycle is not None else None,
    "loaded_cmd_modules": loaded_cmd_modules,
    "elapsed_missing_ms": round(elapsed_missing_ms, 2),
    "elapsed_octopus_ms": round(elapsed_octopus_ms, 2),
}
print(json.dumps(payload))
"""
    data = _run_py(code)
    assert data["missing_is_none"] is True
    assert data["discovered_default"] is False
    assert data["crucible_loaded"] is False
    assert data["octopus_name"] == "octopus-census"
    assert len(data["loaded_cmd_modules"]) <= 2, f"unexpected modules loaded: {data['loaded_cmd_modules']}"
    assert data["elapsed_missing_ms"] < 200.0, f"missing lookup too slow: {data['elapsed_missing_ms']}ms"
    assert data["elapsed_octopus_ms"] < 200.0, f"octopus lookup too slow: {data['elapsed_octopus_ms']}ms"
