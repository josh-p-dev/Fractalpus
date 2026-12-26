"""Concurrency and idempotency stress tests for thread-safe cell discovery.

Guards against the v3.9.6 release Step 13 race condition where concurrent
``doctor.run_doctor`` and ``cli._run_doctor_checks`` threads triggered
unlocked ``importlib.reload`` and unsynchronized shared scan buffers in
``fractalpus.organ_probes``, ``fractalpus.commands``, and
``fractalpus.commands.cli_cells``.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from fractalpus import organ_probes
from fractalpus.commands import (
    _ALIAS_MAP,
    _REGISTRY,
    discover_commands,
    get_command_registry,
)
from fractalpus.commands.cli_cells import clear_cli_cell_cache, discover_cli_cells

REPO_ROOT = Path(__file__).resolve().parent.parent


def _evict_organ_probe_submodules() -> None:
    prefix = "fractalpus.organ_probes."
    for mod_name in list(sys.modules):
        if mod_name.startswith(prefix) and not mod_name.endswith("._common"):
            sys.modules.pop(mod_name, None)


def test_organ_probes_concurrent_cold_discovery_stress() -> None:
    """16 threads x 5 rounds after evicting probe submodules must never race or drop probes."""
    baseline = organ_probes.discover_organ_probes()
    expected_ids = tuple(rec["id"] for rec in baseline)
    assert expected_ids, "Expected at least one organ probe to be discovered"
    assert "subpackage_wiring_coverage" in expected_ids

    num_threads = 16
    for _round in range(5):
        _evict_organ_probe_submodules()
        barrier = threading.Barrier(num_threads)

        def _worker(idx: int) -> tuple[str, ...]:
            barrier.wait(timeout=15)
            if idx % 2 == 0:
                records = organ_probes.discover_organ_probes()
            else:
                records = organ_probes.get_organs_registry()
            return tuple(rec["id"] for rec in records)

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(_worker, i) for i in range(num_threads)]
            results = [f.result(timeout=30) for f in futures]

        for thread_ids in results:
            assert thread_ids == expected_ids
            assert "subpackage_wiring_coverage" in thread_ids


def test_organ_probes_idempotent_without_reload_and_explicit_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated default discovery must not call importlib.reload; reload=True still reloads."""
    first = organ_probes.discover_organ_probes()
    first_ids = tuple(rec["id"] for rec in first)
    assert "subpackage_wiring_coverage" in first_ids

    reload_calls: list[str] = []
    real_reload = importlib.reload

    def _spy_reload(module: Any) -> Any:
        reload_calls.append(getattr(module, "__name__", str(module)))
        return real_reload(module)

    monkeypatch.setattr(importlib, "reload", _spy_reload)

    # Repeated calls with default reload=False must NOT invoke importlib.reload
    # and must still return the complete probe set.
    second = organ_probes.discover_organ_probes()
    third = organ_probes.get_organs_registry()
    assert reload_calls == []
    assert tuple(rec["id"] for rec in second) == first_ids
    assert tuple(rec["id"] for rec in third) == first_ids

    # Custom package_dir discovery works repeatedly without polluting default registry.
    custom_dir = tmp_path / "custom_probes"
    custom_dir.mkdir()
    (custom_dir / "alpha_probe.py").write_text(
        "from fractalpus.organ_probes import register_organ_probe\n"
        "@register_organ_probe(id='custom_alpha', name='Custom Alpha', order=10)\n"
        "def audit_alpha(ctx):\n"
        "    return {'id': 'custom_alpha', 'verdict': 'LIVE_VERIFIED'}\n",
        encoding="utf-8",
    )
    (custom_dir / "beta_probe.py").write_text(
        "def audit_beta(ctx):\n"
        "    return {'id': 'custom_beta', 'verdict': 'LIVE_VERIFIED'}\n"
        "ORGAN_PROBE_SPEC = {'id': 'custom_beta', 'name': 'Custom Beta', 'order': 20, 'audit_fn': audit_beta}\n",
        encoding="utf-8",
    )

    custom_first = organ_probes.discover_organ_probes(package_dir=custom_dir)
    custom_second = organ_probes.discover_organ_probes(package_dir=custom_dir)
    assert tuple(r["id"] for r in custom_first) == ("custom_alpha", "custom_beta")
    assert tuple(r["id"] for r in custom_second) == ("custom_alpha", "custom_beta")
    assert reload_calls == []

    # Default registry remains unpolluted after custom dir scan.
    after_custom = organ_probes.discover_organ_probes()
    assert tuple(r["id"] for r in after_custom) == first_ids

    # Explicit reload=True invokes importlib.reload cleanly and returns the full set.
    reloaded = organ_probes.discover_organ_probes(reload=True)
    assert len(reload_calls) > 0
    assert tuple(r["id"] for r in reloaded) == first_ids


def test_commands_and_cli_cells_concurrent_discovery_stress(tmp_path: Path) -> None:
    """16 threads hammering default+custom discover_commands() and discover_cli_cells() must not corrupt state."""
    baseline_cmds = set(discover_commands().keys())
    assert "doctor" in baseline_cmds
    baseline_cells = tuple(m.__name__ for m in discover_cli_cells())
    assert baseline_cells

    custom_dir = tmp_path / "custom_cmds"
    custom_dir.mkdir()
    (custom_dir / "temp_hello_cmd.py").write_text(
        "from fractalpus.commands import register_command\n"
        "@register_command(name='temp_hello_only', aliases=('th_only',), help='Temp')\n"
        "def cmd_temp_hello(args):\n"
        "    return 0\n",
        encoding="utf-8",
    )

    num_threads = 16
    for _round in range(3):
        clear_cli_cell_cache()
        barrier = threading.Barrier(num_threads)

        def _worker(idx: int) -> dict[str, Any]:
            barrier.wait(timeout=15)
            if idx % 3 == 0:
                cmds = discover_commands()
                return {"kind": "default_cmd", "keys": set(cmds.keys())}
            if idx % 3 == 1:
                custom = discover_commands(package_dir=custom_dir)
                return {"kind": "custom_cmd", "keys": set(custom.keys())}
            cells = discover_cli_cells()
            return {"kind": "cli_cells", "names": tuple(m.__name__ for m in cells)}

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(_worker, i) for i in range(num_threads)]
            results = [f.result(timeout=30) for f in futures]

        for res in results:
            if res["kind"] == "default_cmd":
                assert baseline_cmds.issubset(res["keys"])
                assert "temp_hello_only" not in res["keys"]
            elif res["kind"] == "custom_cmd":
                assert res["keys"] == {"temp_hello_only"}
            else:
                assert res["names"] == baseline_cells

    # Verify zero leakage into default command registry or alias map.
    final_registry = get_command_registry()
    assert baseline_cmds.issubset(set(final_registry.keys()))
    assert "temp_hello_only" not in _REGISTRY
    assert "th_only" not in _ALIAS_MAP


def test_cold_subprocess_concurrent_doctor_pattern(tmp_path: Path) -> None:
    """Reproduce exact doctor_cmd.py concurrent run_doctor + _run_doctor_checks from cold interpreters."""
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    fake_plugins = tmp_path / "plugins"
    fake_plugins.mkdir()

    script = (
        "import sys\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from fractalpus import cli, doctor as doctor_mod\n"
        "repo_dir = Path(sys.argv[2]).resolve()\n"
        "plugins_dir = Path(sys.argv[3]).resolve()\n"
        "def _load_organs():\n"
        "    from fractalpus import organ_activation_audit\n"
        "    return organ_activation_audit.get_organs_registry()\n"
        "with ThreadPoolExecutor(max_workers=4) as pool:\n"
        "    f_v3 = pool.submit(doctor_mod.run_doctor, repo_dir, fix=False, dry_run=False, strict=False, plugins_dir=plugins_dir)\n"
        "    f_leg = pool.submit(cli._run_doctor_checks, repo_dir=repo_dir, plugins_dir=plugins_dir)\n"
        "    f_org1 = pool.submit(_load_organs)\n"
        "    f_org2 = pool.submit(_load_organs)\n"
        "    v3_report = f_v3.result()\n"
        "    leg_report = f_leg.result()\n"
        "    org1 = f_org1.result()\n"
        "    org2 = f_org2.result()\n"
        "assert isinstance(v3_report, dict) and 'checks' in v3_report\n"
        "assert isinstance(leg_report, dict) and 'checks' in leg_report\n"
        "assert org1 and org1 == org2\n"
        "assert 'fractalpus.organ_probes.subpackage_wiring_coverage' in sys.modules\n"
        "print('CONCURRENT_DOCTOR_OK')\n"
    )
    for run_idx in range(3):
        proc = subprocess.run(
            [sys.executable, "-I", "-c", script, str(REPO_ROOT), str(fake_repo), str(fake_plugins)],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Cold subprocess concurrent doctor run {run_idx + 1} failed "
            f"(exit={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert "CONCURRENT_DOCTOR_OK" in proc.stdout
        assert "KeyError" not in proc.stderr
