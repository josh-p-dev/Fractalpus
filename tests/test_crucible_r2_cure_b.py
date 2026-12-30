"""Crucible R2 Cure B regression tests:
1. P0-3: Fast living_arch_map scanning (<2.0s) with accurate symbols/entrypoints/edges.
2. P0-5: Honest wiring_coverage status/error surfacing in capabilities text output + fast wiring audit.
3. P0-1 residual: Wheel-safe import of fractalpus.octopus_mesh.neural_routing without scripts.config_loader.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from fractalpus.commands.cli_cells import doctor_caps_cell
from fractalpus.onboarding.living_arch_map import (
    check_living_architecture_map,
    scan_repo_architecture,
    write_living_architecture_map,
)


def test_living_arch_map_fast_scan_accuracy_and_speed(tmp_path: Path) -> None:
    """Verify fast Python scanner extracts accurate symbols, entrypoints, and edges quickly."""
    pkg = tmp_path / "mypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text(
        "class Engine:\n    pass\n\ndef run_engine():\n    return True\n",
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        "from .core import (\n    Engine,\n    run_engine,\n)\n\n"
        "def main():\n    return run_engine()\n\n"
        "if __name__ == '__main__':\n    main()\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for i in range(40):
        (tests_dir / f"test_mod_{i}.py").write_text(
            f"from mypkg.core import Engine\n\ndef test_case_{i}():\n    assert Engine is not None\n",
            encoding="utf-8",
        )

    t0 = time.perf_counter()
    arch = scan_repo_architecture(tmp_path)
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 2.0, f"Expected fast scan <2.0s, took {elapsed_s:.3f}s"
    by_path = {m.path: m for m in arch.modules}
    assert "mypkg/core.py" in by_path
    assert "Engine" in by_path["mypkg/core.py"].symbols
    assert "run_engine" in by_path["mypkg/core.py"].symbols
    assert "mypkg/cli.py" in arch.entrypoints
    edge_pairs = {(e.source, e.target) for e in arch.edges}
    assert ("mypkg/cli.py", "mypkg/core.py") in edge_pairs

    write_res = write_living_architecture_map(tmp_path)
    assert write_res.changed is True
    check_res = check_living_architecture_map(tmp_path)
    assert check_res.up_to_date is True


def test_capabilities_text_output_surfaces_wiring_timeout_and_error(
    tmp_path: Path, capsys
) -> None:
    """P0-5: When wiring_coverage times out or fails, text output must surface status & error."""
    fake_caps = {
        "installed_version": {"plugin": "1.0.0", "wheel": "1.0.0"},
        "stale_checkout_detected": False,
        "stale_checkout_detail": "ok",
        "subsystems": {},
    }
    fake_lp = {"ok": True, "summary": {"PASSED": 1}, "probes": []}
    fake_wiring_timeout = {
        "ok": False,
        "status": "TIMED_OUT",
        "error": "wiring_coverage timed out after 9.5s",
    }
    fake_mcp = {"ok": True, "tool_names": ["t1"]}

    args = argparse.Namespace(
        repo=str(tmp_path),
        json=False,
        out=None,
        verify_live=True,
        live_network=False,
        probe_timeout_s=5.0,
    )

    fake_lp_mod = mock.MagicMock()
    fake_lp_mod.run_live_probes.return_value = fake_lp
    fake_cap_mod = mock.MagicMock()
    fake_cap_mod.probe_environment.return_value = {"ok": True}

    def _fake_import(name: str, **_kw):
        if name == "live_probes":
            return fake_lp_mod
        return fake_cap_mod

    with (
        mock.patch.object(doctor_caps_cell, "_collect_capabilities", return_value=fake_caps),
        mock.patch.object(doctor_caps_cell, "_import_fractalpus_module", side_effect=_fake_import),
        mock.patch.object(
            doctor_caps_cell, "_collect_wiring_backlog_summary", return_value=fake_wiring_timeout
        ),
        mock.patch.object(
            doctor_caps_cell, "_collect_octopus_ledger_mcp_summary", return_value=fake_mcp
        ),
    ):
        doctor_caps_cell.cmd_capabilities(args)

    out = capsys.readouterr().out
    assert "Wiring coverage: ok=False open_gaps=0 status=TIMED_OUT" in out
    assert "wiring_coverage timed out after 9.5s" in out


def test_neural_routing_wheel_safe_import_isolated(tmp_path: Path) -> None:
    """P0-1 residual: fractalpus.octopus_mesh.neural_routing must import cleanly without scripts.*."""
    repo_root = Path(__file__).resolve().parent.parent
    probe_code = (
        "import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "class _BlockScripts:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'scripts' or fullname.startswith('scripts.'):\n"
        "            raise ModuleNotFoundError(f'Blocked wheel-unsafe import: {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockScripts())\n"
        "import fractalpus.octopus_mesh.neural_routing as nr\n"
        "assert nr._JEV_MODEL_SLUG\n"
        "print('WHEEL_SAFE_OK', nr._JEV_MODEL_SLUG)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe_code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated import failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "WHEEL_SAFE_OK" in proc.stdout
