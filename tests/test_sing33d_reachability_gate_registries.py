"""Behavioral tests for SING-33D (#9889): dynamic cellular registry tracing in reachability_gate.py.

Proves that all 5 dynamic cellular discovery contracts are traced directly from
AST/registration markers (no hardcoded filename allowlists or blanket directory ignores)
and that genuinely dead/unregistered modules inside those directories are still caught.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "reachability_gate.py"


def _discover_live_registry_cells(repo_root: Path) -> list[str]:
    """Dynamically discover live self-registering cells from real contracts."""
    discovered: list[str] = []
    registry_rules = (
        ("fractalpus/bus", ("BUS_COMMAND_SPEC", "BUS_COMMAND_SPECS", "@register_bus_command")),
        ("fractalpus/commands/cli_cells", ("def register_parser(", "def passthrough_dispatch(", "BACKWARD_COMPAT_EXPORTS")),
        ("fractalpus/organ_probes", ("@register_organ_probe", "ORGAN_PROBE_SPEC")),
        ("fractalpus/bus_cells", ("def register_subparser(",)),
    )
    for rel_dir, markers in registry_rules:
        for py_file in sorted((repo_root / rel_dir).glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            text = py_file.read_text(encoding="utf-8", errors="ignore")
            if any(marker in text for marker in markers):
                discovered.append(f"{rel_dir}/{py_file.name}")

    for py_file in sorted((repo_root / "fractalpus" / "mcp_server" / "gen3_organs").glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        if "ORGAN_META" in text and "def handle(" in text:
            discovered.append(f"fractalpus/mcp_server/gen3_organs/{py_file.name}")

    return discovered


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _run_gate(repo_root: Path, *args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", "-I", str(GATE_SCRIPT), "--repo-root", str(repo_root), *args, "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def _seed_registry_hosts(root: Path) -> None:
    _write(root / "fractalpus" / "__init__.py", "")
    _write(
        root / "fractalpus" / "cli.py",
        (
            "import fractalpus.bus\n"
            "import fractalpus.bus_cells\n"
            "import fractalpus.commands.cli_cells\n"
            "import fractalpus.organ_probes\n"
            "import fractalpus.mcp_server.discovery\n"
            "import fractalpus.mcp_server.gen3_organs\n"
        ),
    )
    _write(root / "fractalpus" / "bus" / "__init__.py", "")
    _write(root / "fractalpus" / "bus_cells" / "__init__.py", "")
    _write(root / "fractalpus" / "commands" / "__init__.py", "")
    _write(root / "fractalpus" / "commands" / "cli_cells" / "__init__.py", "")
    _write(root / "fractalpus" / "organ_probes" / "__init__.py", "")
    _write(root / "fractalpus" / "mcp_server" / "__init__.py", "")
    _write(root / "fractalpus" / "mcp_server" / "discovery.py", "")
    _write(root / "fractalpus" / "mcp_server" / "gen3_organs" / "__init__.py", "")


def test_bus_command_spec_and_decorator_traced_while_dead_file_caught(tmp_path: Path) -> None:
    _seed_registry_hosts(tmp_path)
    _write(
        tmp_path / "fractalpus" / "bus" / "spec_cmd.py",
        "BUS_COMMAND_SPEC = object()\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus" / "deco_cmd.py",
        "@register_bus_command('demo')\ndef reg(sub):\n    return sub\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus" / "dead_bus_junk.py",
        "def never_used():\n    return 0\n",
    )

    rc, report = _run_gate(tmp_path, "--full-repo")
    assert rc == 0
    unreach = set(report["unreachable_modules"])
    assert "fractalpus/bus/spec_cmd.py" not in unreach
    assert "fractalpus/bus/deco_cmd.py" not in unreach
    assert "fractalpus/bus/dead_bus_junk.py" in unreach
    assert report["dynamic_registry_breakdown"]["bus_cmd_spec"] == 2


def test_cli_cells_contract_traced_while_dead_cell_caught(tmp_path: Path) -> None:
    _seed_registry_hosts(tmp_path)
    _write(
        tmp_path / "fractalpus" / "commands" / "cli_cells" / "parser_cell.py",
        "def register_parser(subparsers, skip_cmds=None):\n    return subparsers\n",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "cli_cells" / "passthrough_cell.py",
        "def passthrough_dispatch(argv):\n    return None\n",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "cli_cells" / "compat_cell.py",
        "BACKWARD_COMPAT_EXPORTS = ('foo',)\n",
    )
    _write(
        tmp_path / "fractalpus" / "commands" / "cli_cells" / "dead_cli_cell.py",
        "def orphan():\n    return 1\n",
    )

    rc, report = _run_gate(tmp_path, "--full-repo")
    assert rc == 0
    unreach = set(report["unreachable_modules"])
    assert "fractalpus/commands/cli_cells/parser_cell.py" not in unreach
    assert "fractalpus/commands/cli_cells/passthrough_cell.py" not in unreach
    assert "fractalpus/commands/cli_cells/compat_cell.py" not in unreach
    assert "fractalpus/commands/cli_cells/dead_cli_cell.py" in unreach
    assert report["dynamic_registry_breakdown"]["cli_cell"] == 3


def test_organ_probes_contract_traced_while_dead_probe_caught(tmp_path: Path) -> None:
    _seed_registry_hosts(tmp_path)
    _write(
        tmp_path / "fractalpus" / "organ_probes" / "deco_probe.py",
        "@register_organ_probe(id='p1', name='Probe 1')\ndef audit(ctx):\n    return {}\n",
    )
    _write(
        tmp_path / "fractalpus" / "organ_probes" / "dict_probe.py",
        "ORGAN_PROBE_SPEC = {'id': 'p2', 'name': 'Probe 2'}\n",
    )
    _write(
        tmp_path / "fractalpus" / "organ_probes" / "dead_probe.py",
        "def unused_probe():\n    return {}\n",
    )

    rc, report = _run_gate(tmp_path, "--full-repo")
    assert rc == 0
    unreach = set(report["unreachable_modules"])
    assert "fractalpus/organ_probes/deco_probe.py" not in unreach
    assert "fractalpus/organ_probes/dict_probe.py" not in unreach
    assert "fractalpus/organ_probes/dead_probe.py" in unreach
    assert report["dynamic_registry_breakdown"]["organ_probe"] == 2


def test_gen3_organs_requires_both_meta_and_handle(tmp_path: Path) -> None:
    _seed_registry_hosts(tmp_path)
    _write(
        tmp_path / "fractalpus" / "mcp_server" / "gen3_organs" / "valid_organ.py",
        "ORGAN_META = {'name': 'valid'}\ndef handle(args, repo_root):\n    return {'ok': True}\n",
    )
    _write(
        tmp_path / "fractalpus" / "mcp_server" / "gen3_organs" / "meta_only_organ.py",
        "ORGAN_META = {'name': 'incomplete'}\n",
    )
    _write(
        tmp_path / "fractalpus" / "mcp_server" / "gen3_organs" / "handle_only_organ.py",
        "def handle(args, repo_root):\n    return {'ok': False}\n",
    )
    _write(
        tmp_path / "fractalpus" / "mcp_server" / "gen3_organs" / "dead_organ.py",
        "def nothing():\n    return None\n",
    )

    rc, report = _run_gate(tmp_path, "--full-repo")
    assert rc == 0
    unreach = set(report["unreachable_modules"])
    assert "fractalpus/mcp_server/gen3_organs/valid_organ.py" not in unreach
    assert "fractalpus/mcp_server/gen3_organs/meta_only_organ.py" in unreach
    assert "fractalpus/mcp_server/gen3_organs/handle_only_organ.py" in unreach
    assert "fractalpus/mcp_server/gen3_organs/dead_organ.py" in unreach
    assert report["dynamic_registry_breakdown"]["gen3_organ"] == 1


def test_bus_cells_subparser_and_symbol_resolution_while_dead_cell_caught(tmp_path: Path) -> None:
    _seed_registry_hosts(tmp_path)
    _write(
        tmp_path / "fractalpus" / "bus_cells" / "sub_cell.py",
        "def register_subparser(sub, org_bus_mod):\n    return None\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus_cells" / "sym_cell.py",
        "def compute_live_topology(m):\n    return []\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus_cells" / "attr_cell.py",
        "def emit_live_receipt(x):\n    return x\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus_cells" / "dead_bus_cell.py",
        "def genuinely_dead_helper():\n    return 999\n",
    )
    _write(
        tmp_path / "fractalpus" / "bus" / "caller.py",
        (
            "BUS_COMMAND_SPEC = object()\n"
            "def run(ob, bc):\n"
            "    bc.resolve_symbol('compute_live_topology')\n"
            "    return ob.emit_live_receipt(1)\n"
        ),
    )

    rc, report = _run_gate(tmp_path, "--full-repo")
    assert rc == 0
    unreach = set(report["unreachable_modules"])
    assert "fractalpus/bus_cells/sub_cell.py" not in unreach
    assert "fractalpus/bus_cells/sym_cell.py" not in unreach
    assert "fractalpus/bus_cells/attr_cell.py" not in unreach
    assert "fractalpus/bus_cells/dead_bus_cell.py" in unreach
    assert report["dynamic_registry_breakdown"]["bus_cell_subparser"] == 1
    assert report["dynamic_registry_breakdown"]["bus_cell_symbol_ref"] == 2


@pytest.mark.parametrize(
    "dead_rel",
    [
        "fractalpus/bus/unregistered_cmd.py",
        "fractalpus/bus_cells/unreferenced_cell.py",
        "fractalpus/commands/cli_cells/unregistered_cell.py",
        "fractalpus/organ_probes/unregistered_probe.py",
        "fractalpus/mcp_server/gen3_organs/unregistered_organ.py",
    ],
)
def test_diff_mode_rejects_unregistered_dead_module_in_registry_dirs(
    tmp_path: Path, dead_rel: str
) -> None:
    _seed_registry_hosts(tmp_path)
    _write(tmp_path / dead_rel, "def dead_code():\n    return 42\n")

    rc, report = _run_gate(tmp_path, "--changed-files", dead_rel)
    assert rc == 1
    assert report["ok"] is False
    assert dead_rel in report["unwired_new_modules"]


def test_live_repo_all_self_registering_cells_are_reachable() -> None:
    rc, report = _run_gate(REPO_ROOT, "--full-repo")
    assert rc == 0
    assert report["ok"] is True
    assert report["dynamic_registry_edges"] > 0
    breakdown = report["dynamic_registry_breakdown"]
    assert breakdown["bus_cmd_spec"] > 0
    assert breakdown["cli_cell"] > 0
    assert breakdown["organ_probe"] > 0
    assert breakdown["gen3_organ"] > 0
    assert breakdown["bus_cell_subparser"] > 0
    assert breakdown["bus_cell_symbol_ref"] > 0

    live_cells = _discover_live_registry_cells(REPO_ROOT)
    assert len(live_cells) > 0
    unreach = set(report["unreachable_modules"])
    still_flagged = [m for m in live_cells if m in unreach]
    assert still_flagged == [], f"Expected all live self-registering cells reachable, still flagged: {still_flagged}"
