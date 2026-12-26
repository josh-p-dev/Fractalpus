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


def test_p0_no_import_lock_inversion_deadlock_subprocess() -> None:
    """P0 #1: Ordinary import of blood_bench_cell + concurrent get_command_spec/discover_commands must not deadlock."""
    script = (
        "import importlib, sys, threading, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import fractalpus.commands as cmds\n"
        "entered_register = threading.Event()\n"
        "release_register = threading.Event()\n"
        "real_register = cmds.register_command\n"
        "def _paused_register(*args, **kwargs):\n"
        "    if not entered_register.is_set():\n"
        "        entered_register.set()\n"
        "        release_register.wait(timeout=10)\n"
        "    return real_register(*args, **kwargs)\n"
        "cmds.register_command = _paused_register\n"
        "errors = []\n"
        "results = {}\n"
        "def _thread_a():\n"
        "    try:\n"
        "        importlib.import_module('fractalpus.commands.blood_bench_cell')\n"
        "    except BaseException as exc:\n"
        "        errors.append(('A', exc))\n"
        "def _thread_b():\n"
        "    try:\n"
        "        assert entered_register.wait(timeout=10), 'Thread A never reached register_command'\n"
        "        results['spec'] = cmds.get_command_spec('blood-bench')\n"
        "        results['all'] = cmds.discover_commands()\n"
        "    except BaseException as exc:\n"
        "        errors.append(('B', exc))\n"
        "t_a = threading.Thread(target=_thread_a, daemon=True)\n"
        "t_b = threading.Thread(target=_thread_b, daemon=True)\n"
        "t_a.start()\n"
        "t_b.start()\n"
        "assert entered_register.wait(timeout=10)\n"
        "time.sleep(0.15)\n"
        "release_register.set()\n"
        "t_a.join(timeout=15)\n"
        "t_b.join(timeout=15)\n"
        "assert not t_a.is_alive() and not t_b.is_alive(), 'ABBA import-lock deadlock detected'\n"
        "assert not errors, f'Errors: {errors}'\n"
        "assert results.get('spec') is not None and results['spec'].name == 'blood-bench'\n"
        "assert 'blood-bench' in results.get('all', {})\n"
        "print('NO_DEADLOCK_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"P0 #1 deadlock regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "NO_DEADLOCK_OK" in proc.stdout


def test_p0_no_partial_module_probe_drop_during_concurrent_import_subprocess() -> None:
    """P0 #2: Concurrent discover_organ_probes() during paused ordinary import must wait and return all probes."""
    script = (
        "import importlib, sys, threading, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import fractalpus.organ_probes as op\n"
        "paused = threading.Event()\n"
        "release = threading.Event()\n"
        "real_reg = op.register_organ_probe\n"
        "def _paused_reg(*args, **kwargs):\n"
        "    if kwargs.get('id') == 'auto_transmission' and not paused.is_set():\n"
        "        paused.set()\n"
        "        release.wait(timeout=10)\n"
        "    return real_reg(*args, **kwargs)\n"
        "op.register_organ_probe = _paused_reg\n"
        "errors = []\n"
        "discovered = []\n"
        "def _thread_a():\n"
        "    try:\n"
        "        importlib.import_module('fractalpus.organ_probes.auto_transmission')\n"
        "    except BaseException as exc:\n"
        "        errors.append(('A', exc))\n"
        "def _thread_b():\n"
        "    try:\n"
        "        assert paused.wait(timeout=10), 'Thread A never paused in auto_transmission'\n"
        "        discovered.extend(op.discover_organ_probes())\n"
        "    except BaseException as exc:\n"
        "        errors.append(('B', exc))\n"
        "t_a = threading.Thread(target=_thread_a, daemon=True)\n"
        "t_b = threading.Thread(target=_thread_b, daemon=True)\n"
        "t_a.start()\n"
        "t_b.start()\n"
        "assert paused.wait(timeout=10)\n"
        "time.sleep(0.2)\n"
        "release.set()\n"
        "t_a.join(timeout=15)\n"
        "t_b.join(timeout=15)\n"
        "assert not t_a.is_alive() and not t_b.is_alive(), 'Deadlock during concurrent organ probe import'\n"
        "assert not errors, f'Errors: {errors}'\n"
        "ids = [r['id'] for r in discovered]\n"
        "full_ids = [r['id'] for r in op.discover_organ_probes()]\n"
        "assert 'auto_transmission' in ids, f'auto_transmission dropped! got {ids}'\n"
        "assert ids == full_ids, f'Partial probe list: {ids} != {full_ids}'\n"
        "print(f'COMPLETE_PROBES_OK count={len(ids)}')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"P0 #2 partial-module regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "COMPLETE_PROBES_OK" in proc.stdout


def test_p1_custom_command_dir_collision_does_not_corrupt_default_registry(tmp_path: Path) -> None:
    """P1 #3: Custom package_dir defining a colliding command name/alias must not overwrite _REGISTRY/_ALIAS_MAP."""
    defaults = discover_commands()
    assert "blood-bench" in defaults
    original_spec = defaults["blood-bench"]
    original_aliases = dict(_ALIAS_MAP)

    custom_dir = tmp_path / "colliding_cmds"
    custom_dir.mkdir()
    (custom_dir / "blood_bench_collision.py").write_text(
        "from fractalpus.commands import register_command\n"
        "@register_command(name='blood-bench', aliases=('bb_custom_alias', 'doctor'), help='Shadowed')\n"
        "def cmd_shadowed_blood_bench(args):\n"
        "    return 99\n",
        encoding="utf-8",
    )

    custom_snapshot = discover_commands(package_dir=custom_dir)
    assert "blood-bench" in custom_snapshot
    assert custom_snapshot["blood-bench"].help == "Shadowed"
    assert custom_snapshot["blood-bench"].handler is not original_spec.handler

    # Default registry and alias map must remain completely untouched.
    assert _REGISTRY["blood-bench"] is original_spec
    assert "bb_custom_alias" not in _ALIAS_MAP
    assert dict(_ALIAS_MAP) == original_aliases


def test_p1_failed_strict_reload_preserves_existing_command_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #4: A failed discover_commands(reload=True, strict=True) must never wipe the registry."""
    before = discover_commands()
    assert len(before) >= 20
    assert "doctor" in before

    def _boom_reload(_mod: Any) -> Any:
        raise RuntimeError("injected strict reload failure")

    monkeypatch.setattr(importlib, "reload", _boom_reload)

    with pytest.raises(RuntimeError, match="injected strict reload failure"):
        discover_commands(reload=True, strict=True)

    after = get_command_registry()
    assert len(after) == len(before)
    for name, spec in before.items():
        assert after[name] is spec, f"Failed reload replaced {name}"
