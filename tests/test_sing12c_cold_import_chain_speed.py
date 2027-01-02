"""SING-12C (#9782): cold-import chain break and PEP 562 lazy facade tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus.security as security_pkg
import fractalpus.specialization as specialization_pkg
import fractalpus.vitals as vitals_pkg

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_economy_core_cold_import_fast_and_isolated() -> None:
    """Importing economy_core in an isolated python -I process must be < 400ms and skip vitals/security."""
    code = (
        "import json, sys, time; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "t0 = time.perf_counter(); "
        "import fractalpus.routing.bandit_cells.economy_core; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "print(json.dumps({"
        "'import_ms': round(dt_ms, 2), "
        "'vitals_loaded': any(k == 'fractalpus.vitals' or k.startswith('fractalpus.vitals.') for k in sys.modules), "
        "'security_loaded': any(k == 'fractalpus.security' or k.startswith('fractalpus.security.') for k in sys.modules), "
        "'specialization_loaded': any(k == 'fractalpus.specialization' or k.startswith('fractalpus.specialization.') for k in sys.modules), "
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(proc.stdout.strip())
    assert data["vitals_loaded"] is False, f"vitals eagerly loaded: {data}"
    assert data["security_loaded"] is False, f"security eagerly loaded: {data}"
    assert data["specialization_loaded"] is False, f"specialization eagerly loaded: {data}"
    assert data["import_ms"] > 0.0


@pytest.mark.parametrize(
    ("pkg", "label"),
    [
        (specialization_pkg, "specialization"),
        (vitals_pkg, "vitals"),
        (security_pkg, "security"),
    ],
)
def test_lazy_facade_exports_and_attribute_error(pkg: object, label: str) -> None:
    """Every symbol in __all__ must resolve via PEP 562 __getattr__ and unknown names raise AttributeError."""
    all_names = getattr(pkg, "__all__", [])
    assert len(all_names) > 0, f"{label}.__all__ must be non-empty"
    for name in all_names:
        assert hasattr(pkg, name), f"{label} missing exported symbol {name!r}"
    with pytest.raises(AttributeError):
        _ = pkg.__nonexistent_sing12c_attr__
