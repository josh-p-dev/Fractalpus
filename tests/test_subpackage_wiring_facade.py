"""Behavioral tests for transitive top-level facade resolution in subpackage_wiring_coverage."""

from __future__ import annotations

from pathlib import Path

from fractalpus.organ_probes.subpackage_wiring_coverage import audit_subpackage_wiring

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_runtime_to_top_level_facade_to_cells_is_wired(tmp_path: Path) -> None:
    """Strangler-Fig chain cli.py -> facade.py -> facade_cells/ resolves as WIRED_IN_DEFAULT_LOOP."""
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "cli.py",
        "from fractalpus import facade\n\ndef main() -> None:\n    facade.run()\n",
    )
    _write(
        tmp_path / "fractalpus" / "facade.py",
        "from fractalpus.facade_cells import core\n\ndef run() -> int:\n    return core.execute()\n",
    )
    _write(tmp_path / "fractalpus" / "facade_cells" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "facade_cells" / "core.py",
        "def execute() -> int:\n    return 0\n",
    )

    result = audit_subpackage_wiring(tmp_path)

    assert "facade_cells" in result["wired_in_default_loop"]
    assert "facade_cells" not in result["unit_only_unwired"]
    assert "facade_cells" not in result["cli_only_shelfware"]

    entry = result["subpackages"]["facade_cells"]
    assert entry["classification"] == "WIRED_IN_DEFAULT_LOOP"
    assert "fractalpus/facade.py (transitive)" in entry["runtime_callers"]


def test_multi_hop_and_cli_facade_chains(tmp_path: Path) -> None:
    """Verify mod->mod->pkg, pkg->mod->pkg, relative facade imports, and CLI-only facade attribution."""
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    # Runtime chain 1: cli.py -> alpha.py -> beta.py -> deep_cells/
    _write(
        tmp_path / "fractalpus" / "cli.py",
        "from . import alpha\nfrom fractalpus.engine import boot\n",
    )
    _write(
        tmp_path / "fractalpus" / "alpha.py",
        "from .beta import helper\n",
    )
    _write(
        tmp_path / "fractalpus" / "beta.py",
        "from fractalpus.deep_cells import worker\n",
    )
    _write(tmp_path / "fractalpus" / "deep_cells" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "deep_cells" / "worker.py", "READY = True\n")

    # Runtime chain 2: cli.py -> engine/ -> bridge.py -> bridged_cells/
    _write(tmp_path / "fractalpus" / "engine" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "engine" / "boot.py",
        "from .. import bridge\n",
    )
    _write(
        tmp_path / "fractalpus" / "bridge.py",
        "from . import bridged_cells\n",
    )
    _write(tmp_path / "fractalpus" / "bridged_cells" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "bridged_cells" / "impl.py", "OK = True\n")

    # CLI-only chain: commands/tool_cmd.py -> tool_facade.py -> tool_cells/
    _write(tmp_path / "fractalpus" / "commands" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "commands" / "tool_cmd.py",
        "from ..tool_facade import invoke\n",
    )
    _write(
        tmp_path / "fractalpus" / "tool_facade.py",
        "from fractalpus.tool_cells import runner\n",
    )
    _write(tmp_path / "fractalpus" / "tool_cells" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "tool_cells" / "runner.py", "def go() -> None: pass\n")

    result = audit_subpackage_wiring(tmp_path)

    assert "deep_cells" in result["wired_in_default_loop"]
    assert "fractalpus/beta.py (transitive)" in result["subpackages"]["deep_cells"]["runtime_callers"]

    assert "bridged_cells" in result["wired_in_default_loop"]
    assert "fractalpus/bridge.py (transitive)" in result["subpackages"]["bridged_cells"]["runtime_callers"]

    assert "tool_cells" in result["cli_only_shelfware"]
    assert "tool_cells" not in result["unit_only_unwired"]
    assert "fractalpus/tool_facade.py (transitive)" in result["subpackages"]["tool_cells"]["cli_callers"]


def test_genuinely_unwired_subpackage_remains_unit_only_unwired(tmp_path: Path) -> None:
    """An orphan subpackage imported only by tests/ (and unused facades) stays UNIT_ONLY_UNWIRED."""
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "cli.py", "def main() -> None:\n    pass\n")
    _write(tmp_path / "fractalpus" / "orphan_cells" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "orphan_cells" / "core.py",
        "def lonely() -> int:\n    return 42\n",
    )
    # Even if an unreferenced top-level facade imports orphan_cells, neither is wired into runtime.
    _write(
        tmp_path / "fractalpus" / "dead_facade.py",
        "from fractalpus.orphan_cells import core\n",
    )
    _write(
        tmp_path / "tests" / "test_orphan.py",
        "from fractalpus.orphan_cells.core import lonely\n\ndef test_lonely():\n    assert lonely() == 42\n",
    )

    result = audit_subpackage_wiring(tmp_path)

    assert "orphan_cells" in result["unit_only_unwired"]
    assert "orphan_cells" not in result["wired_in_default_loop"]
    assert "orphan_cells" not in result["cli_only_shelfware"]

    entry = result["subpackages"]["orphan_cells"]
    assert entry["classification"] == "UNIT_ONLY_UNWIRED"
    assert entry["runtime_callers"] == []
    assert entry["cli_callers"] == []
    assert "tests/test_orphan.py" in entry["test_callers"]


def test_live_repo_exorcist_cells_wired_via_exorcist_facade() -> None:
    """Live repo audit resolves fractalpus/exorcist_cells via fractalpus/exorcist.py."""
    result = audit_subpackage_wiring(REPO_ROOT)

    assert "exorcist_cells" in result["wired_in_default_loop"]
    assert "exorcist_cells" not in result["unit_only_unwired"]
    assert "exorcist_cells" not in result["cli_only_shelfware"]

    entry = result["subpackages"]["exorcist_cells"]
    assert entry["classification"] == "WIRED_IN_DEFAULT_LOOP"
    assert any("exorcist" in caller for caller in entry["runtime_callers"])


def test_runtime_to_proxy_to_dynamic_script_loader_to_cells_is_wired(tmp_path: Path) -> None:
    """runtime -> mod:proxy -> load_plugin_script('helper') -> scripts/helper.py -> pkg:helper_cells."""
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(
        tmp_path / "hooks" / "session_start.py",
        "from fractalpus import proxy\n"
        "from fractalpus import portal\n"
        "obs = _load_script_module('sup_runner')\n",
    )
    _write(
        tmp_path / "fractalpus" / "proxy.py",
        "from ._paths import load_plugin_script\n"
        "_mod = load_plugin_script('helper')\n",
    )
    _write(
        tmp_path / "scripts" / "helper.py",
        "from fractalpus.helper_cells import engine\n",
    )
    _write(tmp_path / "fractalpus" / "helper_cells" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "helper_cells" / "engine.py", "OK = True\n")

    # Direct hook -> _load_script_module('sup_runner') -> scripts/sup_runner.py -> pkg:sup_pkg
    _write(
        tmp_path / "scripts" / "sup_runner.py",
        "from fractalpus.sup_pkg import loop\n",
    )
    _write(tmp_path / "fractalpus" / "sup_pkg" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "sup_pkg" / "loop.py", "RUNNING = True\n")

    # Hook -> mod:portal -> _module_available / importlib.import_module -> pkg:frontier_pkg
    _write(
        tmp_path / "fractalpus" / "portal.py",
        "import importlib\n"
        "HAS_FRONTIER = _module_available('fractalpus.frontier_pkg.planner')\n"
        "MOD = importlib.import_module('fractalpus.dynamic_pkg.core')\n",
    )
    _write(tmp_path / "fractalpus" / "frontier_pkg" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "frontier_pkg" / "planner.py", "READY = True\n")
    _write(tmp_path / "fractalpus" / "dynamic_pkg" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "dynamic_pkg" / "core.py", "READY = True\n")

    result = audit_subpackage_wiring(tmp_path)

    for pkg in ("helper_cells", "sup_pkg", "frontier_pkg", "dynamic_pkg"):
        assert pkg in result["wired_in_default_loop"]
        assert pkg not in result["cli_only_shelfware"]
        assert pkg not in result["unit_only_unwired"]
        assert result["subpackages"][pkg]["classification"] == "WIRED_IN_DEFAULT_LOOP"

    assert "scripts/helper.py (transitive)" in result["subpackages"]["helper_cells"]["runtime_callers"]
    assert "scripts/sup_runner.py (transitive)" in result["subpackages"]["sup_pkg"]["runtime_callers"]
    assert "fractalpus/portal.py (transitive)" in result["subpackages"]["frontier_pkg"]["runtime_callers"]
    assert "fractalpus/portal.py (transitive)" in result["subpackages"]["dynamic_pkg"]["runtime_callers"]


def test_standalone_script_without_runtime_loader_remains_cli_only_shelfware(tmp_path: Path) -> None:
    """A standalone scripts/cli_only_tool.py -> pkg:cli_only_pkg with NO runtime loader stays CLI_ONLY_SHELFWARE."""
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "cli.py", "def main() -> None:\n    pass\n")
    _write(
        tmp_path / "scripts" / "cli_only_tool.py",
        "from fractalpus.cli_only_pkg import worker\n",
    )
    _write(tmp_path / "fractalpus" / "cli_only_pkg" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "cli_only_pkg" / "worker.py", "def run() -> None: pass\n")

    result = audit_subpackage_wiring(tmp_path)

    assert "cli_only_pkg" in result["cli_only_shelfware"]
    assert "cli_only_pkg" not in result["wired_in_default_loop"]
    assert "cli_only_pkg" not in result["unit_only_unwired"]

    entry = result["subpackages"]["cli_only_pkg"]
    assert entry["classification"] == "CLI_ONLY_SHELFWARE"
    assert entry["runtime_callers"] == []
    assert "scripts/cli_only_tool.py" in entry["cli_callers"]


def test_live_repo_zero_unwired_and_zero_cli_only_shelfware() -> None:
    """Live repo resolves dynamically loaded script/module facades with zero false-positive shelfware."""
    result = audit_subpackage_wiring(REPO_ROOT)

    assert result["unit_only_unwired"] == []
    assert result["cli_only_shelfware"] == []
    for pkg in ("jev_cells", "supervisor", "graveyard_cells", "rsi_propose_cells", "frontier"):
        assert pkg in result["wired_in_default_loop"]
        assert result["subpackages"][pkg]["classification"] == "WIRED_IN_DEFAULT_LOOP"
