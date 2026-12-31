"""Real-behavior tests for sterile downstream consumer imports and zero bare scripts.* imports."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "scripts" / "sterile_downstream_import_gate.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

IN_SCOPE_FILES: tuple[str, ...] = (
    # core-fixes
    "fractalpus/bus_cells/_deps.py",
    # scripts-imports-a (19 files)
    "fractalpus/auditor_cells/determinism_collapse_auditor.py",
    "fractalpus/autopilot/heartbeat_cells/card_state.py",
    "fractalpus/autopilot/heartbeat_cells/rotation.py",
    "fractalpus/autopilot/merge_train_v2.py",
    "fractalpus/autopilot/proprioception/probes.py",
    "fractalpus/board/gh_portal.py",
    "fractalpus/cascade/s2_floor_router.py",
    "fractalpus/commands/cli_cells/contrib_ship_cell.py",
    "fractalpus/commands/orphan_sweep_cmd.py",
    "fractalpus/consolidation/full_session_handoff_organ.py",
    "fractalpus/consolidation/lossless_handoff_compressor.py",
    "fractalpus/docs_sync/s1_jev_gate.py",
    "fractalpus/doctor_cells/_common.py",
    "fractalpus/doctrine/capture.py",
    "fractalpus/doctrine/gate.py",
    "fractalpus/epistemic_calibration/dual_blade_scope_scorer.py",
    "fractalpus/eval/blind_witness_grader.py",
    "fractalpus/eval/perturbation_sweep.py",
    "fractalpus/eval/prior_art_gate.py",
    # scripts-imports-b (19 files)
    "fractalpus/gh_board.py",
    "fractalpus/ghost_hands/closed_loop_agent.py",
    "fractalpus/graveyard_cells/_constants.py",
    "fractalpus/humanizer/anti_slop_prose_gate.py",
    "fractalpus/immune/pipeline_core.py",
    "fractalpus/intel/provider_router.py",
    "fractalpus/intel/triad.py",
    "fractalpus/jev_triage_reflex.py",
    "fractalpus/jev_tuner/calibration.py",
    "fractalpus/jev_tuner/perturbations.py",
    "fractalpus/keys_setup.py",
    "fractalpus/memory_cone_injector.py",
    "fractalpus/metacognition/gravity_well.py",
    "fractalpus/planner_council/council.py",
    "fractalpus/quality/frontier_sandbag_inquisitor.py",
    "fractalpus/rsi/autonomous_loop_state.py",
    "fractalpus/rsi/loop.py",
    "fractalpus/rsi/reflective_mutator.py",
    "fractalpus/rsi/scar_compiler.py",
)

_SHADOW_SENTINEL = "shadowed by downstream repo scripts/!"

_EXPLICIT_CRITICAL_PROBE = r"""
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path

pkg_dir = Path(os.environ["FRACTALPUS_PKG_DIR"]).resolve()
repo_root = pkg_dir.parent.resolve()
cwd_resolved = Path.cwd().resolve()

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

import scripts
assert Path(scripts.__file__).resolve() == (cwd_resolved / "scripts" / "__init__.py").resolve()
assert getattr(scripts, "HOSTILE_DOWNSTREAM_SCRIPTS", False) is True

spec = importlib.util.spec_from_file_location(
    "fractalpus",
    pkg_dir / "__init__.py",
    submodule_search_locations=[str(pkg_dir)],
)
assert spec is not None and spec.loader is not None
pkg = importlib.util.module_from_spec(spec)
sys.modules["fractalpus"] = pkg
spec.loader.exec_module(pkg)

from fractalpus._paths import load_plugin_script
from fractalpus.bus_cells import _deps

_deps.reset_degraded_organs()

cfg = load_plugin_script("config_loader")
assert cfg is not None
assert hasattr(cfg, "load_config")

gs = _deps._load_gear_shifting()
assert isinstance(gs, dict)
for sym, val in gs.items():
    assert val is not None, f"gear_shifting symbol {sym} resolved to None"

routing_economy = importlib.import_module("fractalpus.routing_economy")
assert routing_economy is not None

auditor_cells = importlib.import_module("fractalpus.auditor_cells")
assert getattr(auditor_cells, "audit_repo", None) is not None

auto_transmission = importlib.import_module("fractalpus.auto_transmission")
assert auto_transmission is not None

bus_parallel = importlib.import_module("fractalpus.bus_parallel")
assert bus_parallel is not None

degraded = _deps.get_degraded_organs()
print(json.dumps({"ok": len(degraded) == 0, "degraded": degraded}))
"""


def _is_scripts_module_name(name: str | None) -> bool:
    return bool(name) and (name == "scripts" or name.startswith("scripts."))


def _find_bare_scripts_imports(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=path.as_posix())
    hits: list[str] = []
    rel = path.relative_to(REPO_ROOT).as_posix()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_scripts_module_name(alias.name):
                    hits.append(f"{rel}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and _is_scripts_module_name(node.module):
                names = ", ".join(a.name for a in node.names)
                hits.append(f"{rel}:{node.lineno}: from {node.module} import {names}")
        elif isinstance(node, ast.Call):
            func = node.func
            is_import_call = (
                (isinstance(func, ast.Attribute) and func.attr == "import_module")
                or (isinstance(func, ast.Name) and func.id in {"import_module", "__import__"})
            )
            if is_import_call and node.args:
                arg0 = node.args[0]
                if (
                    isinstance(arg0, ast.Constant)
                    and isinstance(arg0.value, str)
                    and _is_scripts_module_name(arg0.value)
                ):
                    hits.append(f"{rel}:{node.lineno}: dynamic import {arg0.value!r}")
    return hits


def test_sterile_downstream_import_gate_passes_end_to_end() -> None:
    """Run scripts/sterile_downstream_import_gate.py --json and verify zero errors."""
    proc = subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    payload = json.loads(proc.stdout)
    assert proc.returncode == 0, (
        f"Gate failed (exit={proc.returncode}):\n{json.dumps(payload, indent=2)}\nSTDERR:\n{proc.stderr}"
    )
    assert payload["ok"] is True
    assert payload["scripts_resolved_to_hostile"] is True
    assert payload["degraded_import_errors"] == []
    assert payload["degraded_organs"] == []
    assert payload["failures"] == []


def test_critical_modules_survive_hostile_downstream_scripts_shadow() -> None:
    """Explicitly load critical modules while cwd/scripts/ raises AssertionError on shadow."""
    with tempfile.TemporaryDirectory(prefix="fractalpus_hostile_scripts_") as tmp:
        tmp_path = Path(tmp).resolve()
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (scripts_dir / "__init__.py").write_text(
            "HOSTILE_DOWNSTREAM_SCRIPTS = True\n", encoding="utf-8", newline="\n"
        )
        for mod in ("config_loader.py", "gear_shifting.py"):
            (scripts_dir / mod).write_text(
                f'raise AssertionError("{_SHADOW_SENTINEL}")\n',
                encoding="utf-8",
                newline="\n",
            )

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["FRACTALPUS_PKG_DIR"] = str((REPO_ROOT / "fractalpus").resolve())
        env["FRACTALPUS_QUIET_DEGRADED_ORGANS"] = "1"

        proc = subprocess.run(
            [sys.executable, "-c", _EXPLICIT_CRITICAL_PROBE],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        assert proc.returncode == 0, (
            f"Critical probe failed (exit={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        result = json.loads(proc.stdout)
        assert result["ok"] is True, f"Degraded organs emitted: {result['degraded']}"
        assert result["degraded"] == []


def test_zero_bare_scripts_imports_in_in_scope_files() -> None:
    """AST scan verifying zero bare scripts.* imports remain across the 39 in-scope files."""
    assert len(IN_SCOPE_FILES) == 39
    violations: list[str] = []
    for rel in IN_SCOPE_FILES:
        path = REPO_ROOT / rel
        assert path.is_file(), f"Missing in-scope file: {rel}"
        violations.extend(_find_bare_scripts_imports(path))
    assert violations == [], (
        "Found bare scripts.* imports in in-scope files:\n"
        + "\n".join(f"  - {v}" for v in violations)
    )
