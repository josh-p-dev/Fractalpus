"""BH-1B (#9468): Verify lazy loading of heavy bus imports in ``scripts/org_bus.py``."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

_LAZY_BUS_MODULES = (
    "fractalpus.reopen_radar",
    "fractalpus.scale_ops",
    "fractalpus.bus.launch",
    "fractalpus.bus.rebind",
    "fractalpus.bus.retire",
    "fractalpus.bus.status",
    "fractalpus.bus.watch",
    "fractalpus.bus.worktrees",
)


def _probe_fresh_import() -> dict[str, object]:
    code = (
        "import json, sys, time\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "t0 = time.perf_counter()\n"
        "import scripts.org_bus\n"
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0\n"
        f"targets = {list(_LAZY_BUS_MODULES)!r}\n"
        "loaded = [m for m in targets if m in sys.modules]\n"
        "print(json.dumps({'elapsed_ms': elapsed_ms, 'loaded': loaded}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_bare_import_skips_eager_bus_submodules() -> None:
    report = _probe_fresh_import()
    assert report["loaded"] == [], f"Unexpected eager bus imports on bare import: {report['loaded']}"
    assert isinstance(report["elapsed_ms"], (int, float))
    assert report["elapsed_ms"] > 0.0


def test_lazy_exports_resolve_on_demand() -> None:
    from scripts import org_bus

    names = set(dir(org_bus))
    for sym in (
        "cmd_status",
        "cmd_launch",
        "graveyard_graph",
        "org_bus_supervisor",
        "BLACKBOARD_TYPED_SCHEMAS",
        "_BLACKBOARD_SEQ",
        "_format_launch_context",
    ):
        assert sym in names, f"Missing {sym!r} from dir(scripts.org_bus)"

    assert callable(org_bus.cmd_status)
    assert callable(org_bus.cmd_launch)
    assert callable(org_bus._format_launch_context)
    assert org_bus.graveyard_graph is not None
    assert org_bus.org_bus_supervisor is not None
    assert isinstance(org_bus.BLACKBOARD_TYPED_SCHEMAS, dict)
    assert isinstance(org_bus._BLACKBOARD_SEQ, int)
