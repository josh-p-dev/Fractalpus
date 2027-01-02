"""SING-16B (#9766): Pure-Blood S0 organ_graph_s0 parity tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
CLI_DIR = NATIVE_DIR / "cli"
OGS_DIR = NATIVE_DIR / "organ_graph_s0"
PY_WIRING = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _resolve_native_binary() -> Path | None:
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    exe = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    candidates = [
        CLI_DIR / "target" / "release" / exe,
        NATIVE_DIR / "target" / "release" / exe,
        CLI_DIR / "target" / "debug" / exe,
        NATIVE_DIR / "target" / "debug" / exe,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _run_native(native_bin: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(native_bin), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _run_python_wiring(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PY_WIRING), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_organ_graph_s0_registered_and_unsafe_free() -> None:
    workspace_text = (NATIVE_DIR / "workspace.blood").read_text(encoding="utf-8")
    cli_pkg_text = (CLI_DIR / "package.blood").read_text(encoding="utf-8")
    cli_health_text = (CLI_DIR / "health.blood").read_text(encoding="utf-8")
    cli_router_text = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    cli_main_text = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    pkg_text = (OGS_DIR / "package.blood").read_text(encoding="utf-8")
    graph_text = (OGS_DIR / "src" / "graph.blood").read_text(encoding="utf-8")
    main_text = (OGS_DIR / "src" / "main.blood").read_text(encoding="utf-8")

    assert '"organ_graph_s0"' in workspace_text
    assert 'name: "organ_graph_s0"' in cli_pkg_text
    assert '"organ_graph_s0"' in cli_health_text
    assert '"organ-graph"' in cli_health_text
    assert '"organ-graph"' in cli_router_text
    assert "organ_graph_s0.run_cli_args" in cli_main_text
    assert "smoke_organ_graph_s0" in cli_main_text
    assert "allow_ffi" not in pkg_text
    assert "std.Unsafe" not in graph_text
    assert "extern " not in graph_text
    assert "std.Unsafe" not in main_text
    assert "extern " not in main_text


def test_organ_graph_version_help_and_health(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    p_ver = _run_native(native_bin, ["organ-graph", "--version"], cwd=tmp_path)
    assert p_ver.returncode == 0
    assert "organ_graph_s0" in p_ver.stdout

    p_help = _run_native(native_bin, ["organ-graph", "--help"], cwd=tmp_path)
    assert p_help.returncode == 0
    assert "--strict" in p_help.stdout
    assert "--entrypoints" in p_help.stdout

    p_health = _run_native(native_bin, ["organ-graph", "health"], cwd=tmp_path)
    assert p_health.returncode == 0
    hdata = json.loads(p_health.stdout)
    assert hdata["ok"] is True
    assert hdata["engine"] == "organ_graph_s0"
    assert hdata["unsafe_free"] is True


def test_organ_graph_parity_connected_tree(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    fp_dir = tmp_path / "fractalpus"
    scripts_dir = tmp_path / "scripts"
    hooks_dir = tmp_path / "hooks"
    pkg_dir = fp_dir / "pkg"
    for d in (fp_dir, scripts_dir, hooks_dir, pkg_dir):
        d.mkdir(parents=True)

    (fp_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "core.py").write_text(
        "from . import leaf\ndef run():\n    return leaf.value()\n",
        encoding="utf-8",
    )
    (pkg_dir / "leaf.py").write_text("def value():\n    return 42\n", encoding="utf-8")
    (fp_dir / "dyn_target.py").write_text("def dyn():\n    return 7\n", encoding="utf-8")
    (scripts_dir / "entry.py").write_text(
        "from fractalpus.pkg.core import run\n"
        "import importlib\n"
        'm = importlib.import_module("fractalpus.dyn_target")\n',
        encoding="utf-8",
    )
    (hooks_dir / "hook_entry.py").write_text(
        "import fractalpus.pkg.leaf\n",
        encoding="utf-8",
    )

    py_proc = _run_python_wiring(
        ["--repo-root", str(tmp_path), "--check-entrypoint-reachability", "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_proc = _run_native(
        native_bin,
        ["organ-graph", "--root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )

    assert py_proc.returncode == 0, py_proc.stderr
    assert nat_proc.returncode == 0, nat_proc.stderr
    py_data = json.loads(py_proc.stdout)
    nat_data = json.loads(nat_proc.stdout)

    assert py_data["passed"] is True
    assert py_data["unreachable_modules"] == []
    assert nat_data["ok"] is True
    assert nat_data["engine"] == "organ_graph_s0"
    assert nat_data["orphans"] == []
    assert nat_data["rule2_violations"] == []
    assert nat_data["reachable_count"] == py_data["counts"]["reachable"]


def test_organ_graph_parity_orphans_type_checking_and_barrel_edges(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    fp_dir = tmp_path / "fractalpus"
    scripts_dir = tmp_path / "scripts"
    pkg_dir = fp_dir / "pkg"
    for d in (fp_dir, scripts_dir, pkg_dir):
        d.mkdir(parents=True)

    (fp_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        "from .barrel_only import helper\n",
        encoding="utf-8",
    )
    (pkg_dir / "api.py").write_text("def serve():\n    return 1\n", encoding="utf-8")
    (pkg_dir / "barrel_only.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
    (fp_dir / "tc_only.py").write_text("class T:\n    pass\n", encoding="utf-8")
    (fp_dir / "doc_fake.py").write_text("x = 1\n", encoding="utf-8")
    (fp_dir / "comment_fake.py").write_text("y = 1\n", encoding="utf-8")
    (fp_dir / "orphan_mod.py").write_text("def dead():\n    return 0\n", encoding="utf-8")

    (scripts_dir / "main.py").write_text(
        '"""\nfrom fractalpus.doc_fake import x\n"""\n'
        "# from fractalpus.comment_fake import y\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from fractalpus.tc_only import T\n"
        "from fractalpus.pkg import api\n",
        encoding="utf-8",
    )

    py_proc = _run_python_wiring(
        ["--repo-root", str(tmp_path), "--check-entrypoint-reachability", "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_strict = _run_native(
        native_bin,
        ["organ-graph", "--repo-root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_nonstrict = _run_native(
        native_bin,
        ["organ-graph", "--repo", str(tmp_path), "--json"],
        cwd=tmp_path,
    )

    assert py_proc.returncode == 1
    assert nat_strict.returncode == 1
    assert nat_nonstrict.returncode == 0

    py_data = json.loads(py_proc.stdout)
    nat_data = json.loads(nat_strict.stdout)

    assert sorted(nat_data["orphans"]) == sorted(py_data["unreachable_modules"])
    assert nat_data["reachable_count"] == py_data["counts"]["reachable"]
    assert nat_data["ok"] is False
    assert nat_data["engine"] == "organ_graph_s0"


def test_organ_graph_rule2_and_custom_entrypoints(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    fp_dir = tmp_path / "fractalpus"
    scripts_dir = tmp_path / "scripts"
    fp_dir.mkdir(parents=True)
    scripts_dir.mkdir(parents=True)

    (fp_dir / "__init__.py").write_text("", encoding="utf-8")
    (fp_dir / "used_mod.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    (fp_dir / "other_mod.py").write_text("def unused():\n    return False\n", encoding="utf-8")
    (scripts_dir / "custom_entry.py").write_text(
        "import sys\n"
        "from fractalpus.used_mod import ok\n"
        "def bad():\n"
        '    return sys.modules.get("fractalpus.ghost")\n'
        "def good():\n"
        '    m = sys.modules.get("fractalpus.used_mod")\n'
        "    return m\n",
        encoding="utf-8",
    )

    nat_proc = _run_native(
        native_bin,
        [
            "organ-graph",
            "--root",
            str(tmp_path),
            "--entrypoints",
            "scripts/custom_entry.py",
            "--json",
            "--strict",
        ],
        cwd=tmp_path,
    )
    assert nat_proc.returncode == 1
    data = json.loads(nat_proc.stdout)
    assert data["engine"] == "organ_graph_s0"
    assert data["orphans"] == ["fractalpus/other_mod.py"]
    assert len(data["rule2_violations"]) == 1
    v = data["rule2_violations"][0]
    assert v["rule"] == "sys_modules_dead_wiring"
    assert v["file"] == "scripts/custom_entry.py"
    assert v["organ_id"] == "fractalpus.ghost"


def test_organ_graph_native_latency_benchmark(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    fp_dir = tmp_path / "fractalpus"
    scripts_dir = tmp_path / "scripts"
    fp_dir.mkdir(parents=True)
    scripts_dir.mkdir(parents=True)
    (fp_dir / "__init__.py").write_text("", encoding="utf-8")

    imports = []
    for idx in range(50):
        (fp_dir / f"mod_{idx:03d}.py").write_text(
            f"def compute_{idx}(x: int) -> int:\n    return x + {idx}\n",
            encoding="utf-8",
        )
        imports.append(f"from fractalpus.mod_{idx:03d} import compute_{idx}")
    (scripts_dir / "entry.py").write_text("\n".join(imports) + "\n", encoding="utf-8")

    _run_native(native_bin, ["organ-graph", "--root", str(tmp_path), "--json"], cwd=tmp_path)
    t0 = time.perf_counter()
    nat_proc = _run_native(
        native_bin,
        ["organ-graph", "--root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_ms = (time.perf_counter() - t0) * 1000.0
    assert nat_proc.returncode == 0, nat_proc.stderr
    data = json.loads(nat_proc.stdout)
    assert data["ok"] is True
    assert data["reachable_count"] == 50
    assert data["orphans"] == []
    assert nat_ms < 2000.0
