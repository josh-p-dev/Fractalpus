"""Adversarial strangler-fig verification tests for SING-39A (#10006).

Verifies:
  - Facade LOC ceiling (< 450 LOC) and per-cell LOC ceiling (< 700 LOC).
  - Direct isolated import of every cell under scripts/organ_wiring_cells/ (zero circular imports).
  - Zero orphaned cells: every cell module is wired in CELL_MODULES and reachable from the facade.
  - Real end-to-end wiring scan on a synthetic fixture repo detecting both wired and orphaned organs,
    sys.modules dead wiring, and invalid ledger provenance.
  - CLI --help, --json schema parity, --strict exit codes, and python -I isolated execution.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from scripts import check_organ_wiring as facade

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "scripts" / "check_organ_wiring.py"
CELLS_DIR = REPO_ROOT / "scripts" / "organ_wiring_cells"

FACADE_LOC_LIMIT = 450
CELL_LOC_LIMIT = 700


def _cell_files() -> list[Path]:
    return sorted(p for p in CELLS_DIR.glob("*.py") if p.name != "__init__.py")


def test_facade_and_cell_loc_ceilings() -> None:
    facade_loc = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert facade_loc < FACADE_LOC_LIMIT, (
        f"Expected scripts/check_organ_wiring.py < {FACADE_LOC_LIMIT} LOC, got {facade_loc}"
    )

    cells = _cell_files()
    assert len(cells) >= 8, f"Expected cohesive cell decomposition, found only {len(cells)} cells"
    for cell in cells:
        loc = len(cell.read_text(encoding="utf-8").splitlines())
        assert loc < CELL_LOC_LIMIT, (
            f"Cell {cell.name} exceeds {CELL_LOC_LIMIT} LOC ceiling: {loc}"
        )


def test_all_cells_import_cleanly_without_circular_imports() -> None:
    cells = _cell_files()
    for cell in cells:
        mod_name = f"scripts.organ_wiring_cells.{cell.stem}"
        proc = subprocess.run(
            [sys.executable, "-c", f"import importlib; importlib.import_module({mod_name!r})"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"Circular or broken import in {mod_name}:\n{proc.stderr}"


def test_no_orphaned_cells_and_reexport_identity() -> None:
    disk_cells = {p.stem for p in _cell_files()}
    declared_cells = set(facade.CELL_MODULES)
    assert disk_cells == declared_cells, (
        f"Mismatch between disk cells {sorted(disk_cells)} and CELL_MODULES {sorted(declared_cells)}"
    )

    tree = ast.parse(FACADE_PATH.read_text(encoding="utf-8"))
    imported_cell_mods = {
        node.module.rsplit(".", 1)[-1]
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.startswith("scripts.organ_wiring_cells.")
    }
    assert imported_cell_mods == disk_cells, (
        f"Unwired cell(s) not imported by facade: {sorted(disk_cells - imported_cell_mods)}"
    )

    for sym in facade.__all__:
        assert hasattr(facade, sym), f"Missing symbol {sym!r} from __all__"


def _build_synthetic_fixture(root: Path) -> None:
    (root / "hooks").mkdir(parents=True, exist_ok=True)
    (root / "fractalpus").mkdir(parents=True, exist_ok=True)
    (root / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")

    (root / "fractalpus" / "wired_organ.py").write_text(
        'def compute_signal(value: int) -> int:\n'
        '    return value * 2\n',
        encoding="utf-8",
    )
    (root / "fractalpus" / "orphan_organ.py").write_text(
        'def unused_orphan_fn() -> str:\n'
        '    return "never_called"\n',
        encoding="utf-8",
    )
    (root / "fractalpus" / "dead_wired.py").write_text(
        'import sys\n'
        'def peek_dead() -> object:\n'
        '    return sys.modules.get("fractalpus.wired_organ")\n',
        encoding="utf-8",
    )
    (root / "fractalpus" / "bad_ledger.py").write_text(
        'def emit_organ_event(*, provenance: str) -> None:\n'
        '    _ = provenance\n'
        'def trigger() -> None:\n'
        '    emit_organ_event(provenance="bogus_unverified")\n',
        encoding="utf-8",
    )
    (root / "hooks" / "live_entry.py").write_text(
        'from fractalpus.wired_organ import compute_signal\n'
        'from fractalpus.dead_wired import peek_dead\n'
        'from fractalpus.bad_ledger import trigger\n'
        'def run_hook(x: int) -> int:\n'
        '    _ = peek_dead()\n'
        '    trigger()\n'
        '    return compute_signal(x) + 1\n',
        encoding="utf-8",
    )


def test_synthetic_fixture_detects_wired_orphan_dead_and_bad_provenance(tmp_path: Path) -> None:
    _build_synthetic_fixture(tmp_path)

    report = facade.audit_organ_wiring(tmp_path, full_audit=True, emit_ledger=False)
    assert report["schema_version"] == facade.SCHEMA_VERSION
    assert report["mode"] == "full_audit"
    assert report["passed"] is False

    flagged_files = {item["file"] for item in report["findings"]}
    assert "fractalpus/orphan_organ.py" in flagged_files, (
        f"Expected orphan_organ.py to be flagged, got: {report['findings']}"
    )
    assert "fractalpus/wired_organ.py" not in {
        item["file"] for item in report["findings"] if "unreachable" in item["rule"]
    }, f"wired_organ.py should NOT be flagged as unreachable: {report['findings']}"

    dead_findings = facade.scan_sys_modules_dead_wiring(
        (tmp_path / "fractalpus" / "dead_wired.py").read_text(encoding="utf-8"),
        "fractalpus/dead_wired.py",
    )
    assert dead_findings, "Expected sys.modules dead wiring finding in dead_wired.py"
    assert dead_findings[0]["rule"] == "sys_modules_dead_wiring"

    prov_findings = facade.scan_ledger_provenance(
        (tmp_path / "fractalpus" / "bad_ledger.py").read_text(encoding="utf-8"),
        "fractalpus/bad_ledger.py",
    )
    assert prov_findings, "Expected invalid ledger provenance finding in bad_ledger.py"
    assert prov_findings[0]["rule"] == "invalid_ledger_provenance"


def test_cli_help_isolated_and_json_schema_parity(tmp_path: Path) -> None:
    help_proc = subprocess.run(
        [sys.executable, "-I", str(FACADE_PATH), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr or help_proc.stdout
    assert "usage:" in (help_proc.stdout + help_proc.stderr).lower()
    assert "--check-entrypoint-reachability" in help_proc.stdout
    assert "--audit-cli-shelfware" in help_proc.stdout

    _build_synthetic_fixture(tmp_path)
    json_proc = subprocess.run(
        [
            sys.executable,
            str(FACADE_PATH),
            "--repo-root",
            str(tmp_path),
            "--full-audit",
            "--no-ledger",
            "--json",
            "--strict",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert json_proc.returncode == 1, f"Expected exit 1 on orphan fixture, got {json_proc.returncode}"
    payload = json.loads(json_proc.stdout)
    expected_keys = {
        "schema_version",
        "mode",
        "passed",
        "counts",
        "findings",
        "parse_errors",
        "latency_ms",
    }
    assert expected_keys.issubset(payload.keys()), (
        f"Missing expected JSON keys: {expected_keys - set(payload.keys())}"
    )
    assert payload["passed"] is False
    assert any(item["file"] == "fractalpus/orphan_organ.py" for item in payload["findings"])
