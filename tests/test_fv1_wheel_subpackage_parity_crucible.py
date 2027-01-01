"""Behavioral and adversarial falsification tests for FV-1 wheel-subpackage parity crucible."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from fractalpus.upgrade_cells.multi_python_parity_verifier import (
    VIOLATION_WHEEL_SUBPACKAGE_PARITY,
    verify_multi_python_parity,
)
from fractalpus.upgrade_cells.wheel_subpackage_parity_crucible import (
    SCHEMA_VERSION,
    run_wheel_subpackage_parity_crucible,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CRUCIBLE_PATH = (
    _REPO_ROOT / "fractalpus" / "upgrade_cells" / "wheel_subpackage_parity_crucible.py"
)
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]+|MAX_WORKERS|MAX_TABS|clamp_[a-z_]*concurrency)\b"
)


def test_real_fractalpus_tree_passes_crucible() -> None:
    report = run_wheel_subpackage_parity_crucible(
        verify_isolated_imports=True,
        timeout=120.0,
    )
    assert report.schema == SCHEMA_VERSION
    assert report.parity_ok is True
    assert report.ok is True
    assert report.missing_init_paths == ()
    assert report.failed_imports == ()
    assert len(report.checked_packages) > 0
    assert "fractalpus.upgrade_cells" in report.checked_packages
    assert "fractalpus.memory_cells" in report.checked_packages
    assert "fractalpus.telemetry_cells" in report.checked_packages


def test_missing_init_fails_closed(tmp_path: Path) -> None:
    pkg = tmp_path / "samplepkg"
    (pkg / "good_sub").mkdir(parents=True)
    (pkg / "bad_sub").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "good_sub" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "good_sub" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "bad_sub" / "orphan.py").write_text("VALUE = 2\n", encoding="utf-8")

    report = run_wheel_subpackage_parity_crucible(
        pkg,
        package_name="samplepkg",
        verify_isolated_imports=False,
    )
    assert report.parity_ok is False
    assert report.ok is False
    assert report.missing_init_paths == ("bad_sub",)
    assert "samplepkg.good_sub" in report.checked_packages
    assert "samplepkg.bad_sub" in report.checked_packages


def test_broken_init_import_fails_closed_in_isolated_subprocess(tmp_path: Path) -> None:
    pkg = tmp_path / "brokenpkg"
    (pkg / "explodes").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "explodes" / "__init__.py").write_text(
        'raise RuntimeError("boom")\n',
        encoding="utf-8",
    )

    report = run_wheel_subpackage_parity_crucible(
        pkg,
        package_name="brokenpkg",
        verify_isolated_imports=True,
        python_executable=sys.executable,
    )
    assert report.parity_ok is False
    assert report.missing_init_paths == ()
    assert len(report.failed_imports) == 1
    assert report.failed_imports[0]["module"] == "brokenpkg.explodes"
    assert "boom" in report.failed_imports[0]["error"]


def test_skips_pycache_and_hidden_dirs(tmp_path: Path) -> None:
    pkg = tmp_path / "cleanpkg"
    (pkg / "__pycache__").mkdir(parents=True)
    (pkg / ".hidden_cache").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__pycache__" / "cached.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / ".hidden_cache" / "secret.py").write_text("X = 2\n", encoding="utf-8")

    report = run_wheel_subpackage_parity_crucible(
        pkg,
        package_name="cleanpkg",
        verify_isolated_imports=True,
        python_executable=sys.executable,
    )
    assert report.parity_ok is True
    assert report.missing_init_paths == ()
    assert report.checked_packages == ("cleanpkg",)


def test_multi_python_parity_verifier_wiring(tmp_path: Path) -> None:
    clean_pkg = tmp_path / "wiredpkg"
    (clean_pkg / "sub").mkdir(parents=True)
    (clean_pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (clean_pkg / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (clean_pkg / "sub" / "mod.py").write_text("X = 1\n", encoding="utf-8")

    ok_report = verify_multi_python_parity(
        "wiredpkg",
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        verify_wheel_subpackages=True,
        wheel_package_root=clean_pkg,
    )
    assert ok_report.ok is True
    assert ok_report.wheel_subpackage_report is not None
    assert ok_report.wheel_subpackage_report["parity_ok"] is True
    assert "wheel_subpackage_report" in ok_report.to_dict()

    # Now remove sub/__init__.py and confirm fail-closed violation code.
    (clean_pkg / "sub" / "__init__.py").unlink()
    bad_report = verify_multi_python_parity(
        "wiredpkg",
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        verify_wheel_subpackages=True,
        wheel_package_root=clean_pkg,
    )
    assert bad_report.ok is False
    assert VIOLATION_WHEEL_SUBPACKAGE_PARITY in bad_report.violation_codes
    assert bad_report.wheel_subpackage_report is not None
    assert bad_report.wheel_subpackage_report["missing_init_paths"] == ["sub"]


def test_crucible_source_hygiene() -> None:
    source = _CRUCIBLE_PATH.read_text(encoding="utf-8")
    assert ("from datetime import " + "UTC") not in source
    assert _INVENTED_CAP_RE.search(source) is None
    assert "time_to_exhaustion" not in source
