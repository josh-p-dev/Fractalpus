"""Behavioral regression tests for subpackage cell facade-getter reachability (#8036)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _load_gate_module():
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_organ_wiring as mod

    return mod


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr or proc.stdout}"


def _run_gate(repo: Path, *extra: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(GATE_SCRIPT), "--repo-root", str(repo), "--json", "--no-ledger", *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}"
    return proc.returncode, json.loads(proc.stdout)


def _init_launch_cells_repo(repo: Path) -> None:
    _write(
        repo / "hooks.json",
        json.dumps(
            {
                "session": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python ./hooks/session_start.py"}
                    ],
                }
            }
        ),
    )
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "bus" / "__init__.py", "")
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.bus.launch import run_launch\n"
        "def main(seed: int = 1) -> int:\n"
        "    return run_launch(seed)\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "launch.py",
        "from fractalpus.bus.launch_cells.batch_preflight import run_batch_preflight\n"
        "def helper_op(x: int) -> int:\n"
        "    return x + 1\n"
        "def run_launch(seed: int) -> int:\n"
        "    return run_batch_preflight(seed)\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "launch_cells" / "__init__.py",
        "def launch_facade():\n"
        "    import fractalpus.bus.launch as _launch\n"
        "    return _launch\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "launch_cells" / "batch_preflight.py",
        "from fractalpus.bus.launch_cells import launch_facade\n"
        "from fractalpus.bus.wave_cone_preflight import run_wave_cone_preflight\n"
        "def run_batch_preflight(seed: int) -> int:\n"
        "    lf = launch_facade()\n"
        "    base = lf.helper_op(seed)\n"
        "    return run_wave_cone_preflight(base)\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "wave_cone_preflight.py",
        "def run_wave_cone_preflight(x: int) -> int:\n"
        "    return x * 2\n",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")


def test_subpackage_cell_with_facade_getter_consumes_helper_in_diff_gate_and_full_graph(
    tmp_path: Path,
) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _init_launch_cells_repo(repo)

    # Touch wave_cone_preflight.py so it is in the diff against main.
    _write(
        repo / "fractalpus" / "bus" / "wave_cone_preflight.py",
        "def run_wave_cone_preflight(x: int) -> int:\n"
        "    return x * 3\n",
    )

    # diff_gate mode (target_organs_hint populated) must see real consumption.
    g_diff = cow._build_python_graph(
        repo,
        target_organs_hint={"fractalpus.bus.wave_cone_preflight"},
        compute_rule24=False,
    )
    assert g_diff["reachable_from"].get("fractalpus.bus.wave_cone_preflight")
    assert cow._has_real_downstream_consumption("fractalpus.bus.wave_cone_preflight", g_diff) is True

    # Full-graph mode must agree.
    g_full = cow._build_python_graph(repo, compute_rule24=False)
    assert g_full["reachable_from"].get("fractalpus.bus.wave_cone_preflight")
    assert cow._has_real_downstream_consumption("fractalpus.bus.wave_cone_preflight", g_full) is True

    # CLI --diff-base main --strict must pass with zero static_import_theater findings.
    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 0, f"expected exit 0, got {rc}: {rep.get('findings')}"
    assert rep["passed"] is True
    assert not any(f["rule"] == "static_import_theater" for f in rep["findings"])


def test_subpackage_cell_with_facade_getter_still_flags_unused_import(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_launch_cells_repo(repo)

    _write(
        repo / "fractalpus" / "bus" / "unused_helper.py",
        "def unused_op(x: int) -> int:\n"
        "    return x - 1\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "launch_cells" / "batch_preflight.py",
        "from fractalpus.bus.launch_cells import launch_facade\n"
        "from fractalpus.bus.unused_helper import unused_op\n"
        "from fractalpus.bus.wave_cone_preflight import run_wave_cone_preflight\n"
        "def run_batch_preflight(seed: int) -> int:\n"
        "    lf = launch_facade()\n"
        "    base = lf.helper_op(seed)\n"
        "    return run_wave_cone_preflight(base)\n",
    )

    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert rep["passed"] is False
    assert any(
        f["rule"] == "static_import_theater" and f["file"] == "fractalpus/bus/unused_helper.py"
        for f in rep["findings"]
    ), f"expected static_import_theater for unused_helper.py, got {rep['findings']}"


def test_subpackage_cell_with_facade_getter_still_flags_type_checking_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_launch_cells_repo(repo)

    _write(
        repo / "fractalpus" / "bus" / "tc_helper.py",
        "def tc_op(x: int) -> int:\n"
        "    return x + 10\n",
    )
    _write(
        repo / "fractalpus" / "bus" / "launch_cells" / "batch_preflight.py",
        "from typing import TYPE_CHECKING\n"
        "from fractalpus.bus.launch_cells import launch_facade\n"
        "from fractalpus.bus.wave_cone_preflight import run_wave_cone_preflight\n"
        "if TYPE_CHECKING:\n"
        "    from fractalpus.bus.tc_helper import tc_op\n"
        "def run_batch_preflight(seed: int) -> int:\n"
        "    lf = launch_facade()\n"
        "    base = lf.helper_op(seed)\n"
        "    return run_wave_cone_preflight(base)\n",
    )

    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert rep["passed"] is False
    assert any(
        f["rule"] in {"unwired_organ", "static_import_theater"}
        and f["file"] == "fractalpus/bus/tc_helper.py"
        for f in rep["findings"]
    ), f"expected unwired_organ/static_import_theater for tc_helper.py, got {rep['findings']}"


def test_subpackage_cell_genuinely_unwired_module_still_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_launch_cells_repo(repo)

    _write(
        repo / "fractalpus" / "bus" / "orphan_module.py",
        "def orphan_op() -> int:\n"
        "    return 0\n",
    )

    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert rep["passed"] is False
    assert any(
        f["rule"] == "unwired_organ" and f["file"] == "fractalpus/bus/orphan_module.py"
        for f in rep["findings"]
    ), f"expected unwired_organ for orphan_module.py, got {rep['findings']}"
