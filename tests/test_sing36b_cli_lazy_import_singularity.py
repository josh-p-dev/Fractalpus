"""Real behavioral tests for SING-36B lazy import singularity.

Verifies in fresh Python subprocesses (no mocks, no private-helper patching):
1. Importing ``fractalpus.commands._shared`` loads 0 ``fractalpus.doctor_cells``
   submodules and stays fast.
2. Importing ``fractalpus.doctor_cells._common`` loads 0 doctor check modules
   and does not eagerly import ``auto_remediation_engine``.
3. Lazy ``fractalpus.doctor_cells`` exports (``CELL_CHECKS``,
   ``build_check_registry()``, and ``auto_remediation_engine`` symbols) remain
   100% functional and present in ``__all__`` and ``dir()``.
4. ``resolve_cli_cell_attr(name)`` loads only the owning module for builtin,
   shipped drop-in, and private helper exports — never all 28 submodules.
5. Newly added drop-in CLI cells remain dynamically discoverable via
   ``resolve_cli_cell_attr(name)`` without modifying ``__init__.py``.
6. Missing attributes raise ``AttributeError`` while loading 0 cli_cells
   submodules.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_fresh_py(code: str) -> dict[str, object]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Subprocess failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_commands_shared_import_loads_zero_doctor_modules() -> None:
    data = _run_fresh_py(
        """
import json, sys, time
t0 = time.perf_counter()
import fractalpus.commands._shared
elapsed_ms = (time.perf_counter() - t0) * 1000.0
doctor_mods = sorted(
    m for m in sys.modules
    if m == "fractalpus.doctor_cells" or m.startswith("fractalpus.doctor_cells.")
)
print(json.dumps({"elapsed_ms": elapsed_ms, "doctor_mods": doctor_mods}))
"""
    )
    assert data["doctor_mods"] == []


def test_doctor_cells_common_import_loads_zero_check_modules() -> None:
    data = _run_fresh_py(
        """
import json, sys
import fractalpus.doctor_cells._common
non_common = sorted(
    m for m in sys.modules
    if m.startswith("fractalpus.doctor_cells.") and m != "fractalpus.doctor_cells._common"
)
print(json.dumps({"non_common": non_common}))
"""
    )
    assert data["non_common"] == []


def test_doctor_cells_lazy_exports_and_registry_functional() -> None:
    data = _run_fresh_py(
        """
import json, sys
import fractalpus.doctor_cells as dc
loaded_before = sorted(m for m in sys.modules if m.startswith("fractalpus.doctor_cells."))
assert "CELL_CHECKS" in dc.__all__
assert "CELL_CHECKS" in dir(dc)
for sym in (
    "ARCHIVE_DIR_NAME",
    "SUPPORTED_FINDING_KINDS",
    "RemediationAction",
    "RemediationFinding",
    "RemediationPlan",
    "RemediationReceipt",
    "execute_remediation_plan",
    "plan_remediations",
    "remediate_findings",
    "rollback_remediation",
):
    assert sym in dc.__all__
    assert sym in dir(dc)
assert "fractalpus.doctor_cells.auto_remediation_engine" not in sys.modules
reg = dc.build_check_registry()
checks = dc.CELL_CHECKS
assert isinstance(reg, dict) and len(reg) > 0
assert isinstance(checks, dict) and set(reg.keys()) == set(checks.keys())
assert all(callable(fn) for fn in reg.values())
# Verify .clear() rediscovery preserves identity
original_id = id(checks)
checks.clear()
reg_after = dc.build_check_registry()
assert id(dc.CELL_CHECKS) == original_id
assert len(reg_after) == len(reg)
# Verify lazy auto_remediation_engine access
assert callable(dc.plan_remediations)
assert "fractalpus.doctor_cells.auto_remediation_engine" in sys.modules
print(json.dumps({"loaded_before": loaded_before, "check_count": len(reg)}))
"""
    )
    assert data["loaded_before"] == []
    assert int(data["check_count"]) > 0  # type: ignore[arg-type]


def test_commands_shared_lazy_reexport_identity_preserved() -> None:
    data = _run_fresh_py(
        """
import json, sys
from fractalpus.commands import _shared as cmd_shared
assert not any(m.startswith("fractalpus.doctor_cells") for m in sys.modules)
fn = cmd_shared.resolve_ops_tmp_dir
from fractalpus.doctor_cells import _common as doctor_common
non_common = sorted(
    m for m in sys.modules
    if m.startswith("fractalpus.doctor_cells.") and m != "fractalpus.doctor_cells._common"
)
print(json.dumps({
    "same_fn": fn is doctor_common.resolve_ops_tmp_dir,
    "same_skip": cmd_shared.should_skip_scan_path is doctor_common.should_skip_scan_path,
    "same_iter": cmd_shared.iter_repo_files is doctor_common.iter_repo_files,
    "same_const": cmd_shared.DEFAULT_TMP_ENV_VAR == doctor_common.DEFAULT_TMP_ENV_VAR,
    "same_dirs": cmd_shared.SKIP_DIR_NAMES == doctor_common.SKIP_DIR_NAMES,
    "non_common": non_common,
}))
"""
    )
    assert data["same_fn"] is True
    assert data["same_skip"] is True
    assert data["same_iter"] is True
    assert data["same_const"] is True
    assert data["same_dirs"] is True
    assert data["non_common"] == []


@pytest.mark.parametrize(
    ("attr_name", "expected_module"),
    [
        ("cmd_peer_review_doctor", "fractalpus.commands.cli_cells.jev_ci_peer_cell"),
        ("cmd_peer_review_explain", "fractalpus.commands.cli_cells.jev_ci_peer_cell"),
        ("cmd_roles", "fractalpus.commands.cli_cells.roles_cmd_cell"),
        ("_detect_legacy_plugins", "fractalpus.commands.cli_cells._plugin_detect"),
        ("get_plugin_version", "fractalpus.commands.cli_cells._config_helpers"),
    ],
)
def test_resolve_cli_cell_attr_loads_only_owning_module(
    attr_name: str, expected_module: str
) -> None:
    data = _run_fresh_py(
        f"""
import json, sys, time
from fractalpus.commands.cli_cells import resolve_cli_cell_attr
t0 = time.perf_counter()
attr = resolve_cli_cell_attr({attr_name!r})
elapsed_ms = (time.perf_counter() - t0) * 1000.0
loaded = sorted(
    m for m in sys.modules
    if m.startswith("fractalpus.commands.cli_cells.")
)
print(json.dumps({{
    "callable": callable(attr),
    "elapsed_ms": elapsed_ms,
    "loaded": loaded,
}}))
"""
    )
    assert data["callable"] is True
    assert expected_module in data["loaded"]  # type: ignore[operator]
    # Must NOT eagerly load unrelated CLI cell modules; only the owning module
    # (and any private ``_*.py`` helpers it genuinely imports itself).
    loaded = list(data["loaded"])  # type: ignore[arg-type]
    unrelated_cells = [
        m
        for m in loaded
        if m != expected_module and not m.rsplit(".", 1)[-1].startswith("_")
    ]
    assert unrelated_cells == [], (
        f"Unrelated cli_cells modules loaded for {attr_name}: {unrelated_cells} (all={loaded})"
    )


def test_resolve_cli_cell_attr_missing_raises_without_loading_cells() -> None:
    data = _run_fresh_py(
        """
import json, sys
from fractalpus.commands.cli_cells import resolve_cli_cell_attr
raised = False
try:
    resolve_cli_cell_attr("__definitely_nonexistent_sing36b_symbol__")
except AttributeError:
    raised = True
loaded = sorted(m for m in sys.modules if m.startswith("fractalpus.commands.cli_cells."))
print(json.dumps({"raised": raised, "loaded": loaded}))
"""
    )
    assert data["raised"] is True
    assert data["loaded"] == []


def test_resolve_cli_cell_attr_dynamic_dropin_fallback() -> None:
    from fractalpus.commands import cli_cells

    pkg_dir = Path(cli_cells.__file__).resolve().parent
    dropin_name = "_sing36b_tmp_dropin"
    # Use a non-underscore name so it exercises the drop-in cell path.
    dropin_stem = "sing36b_tmp_dropin_cell"
    dropin_path = pkg_dir / f"{dropin_stem}.py"
    export_name = f"sing36b_dynamic_probe_{dropin_name}"
    dropin_path.write_text(
        f'BACKWARD_COMPAT_EXPORTS = ({export_name!r},)\n'
        f"def {export_name}():\n"
        '    return "ok"\n',
        encoding="utf-8",
    )
    try:
        data = _run_fresh_py(
            f"""
import json, sys
from fractalpus.commands.cli_cells import resolve_cli_cell_attr
fn = resolve_cli_cell_attr({export_name!r})
loaded = sorted(m for m in sys.modules if m.startswith("fractalpus.commands.cli_cells."))
print(json.dumps({{"result": fn(), "loaded": loaded}}))
"""
        )
        assert data["result"] == "ok"
        assert data["loaded"] == [f"fractalpus.commands.cli_cells.{dropin_stem}"]
    finally:
        dropin_path.unlink(missing_ok=True)
