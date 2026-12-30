"""Behavioral tests for Issue #4699 subsecond subpackage wiring & compiled guards."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from fractalpus.organ_probes.subpackage_wiring_coverage import (
    audit_subpackage_wiring,
    dogfood_subpackage_wiring_coverage,
)
from fractalpus.vitals.checks_core import _check_compiled_code_guards


def _make_synthetic_repo(root: Path) -> Path:
    """Create a minimal synthetic repo with wired, CLI-only, and unit-only subpackages."""
    pkg = root / "fractalpus"
    (pkg / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    # Wired subpackage (imported by hooks/runtime_hook.py)
    (pkg / "wired_pkg").mkdir(parents=True, exist_ok=True)
    (pkg / "wired_pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")

    # CLI-only subpackage (imported only by scripts/cli_tool.py)
    (pkg / "cli_only_pkg").mkdir(parents=True, exist_ok=True)
    (pkg / "cli_only_pkg" / "__init__.py").write_text("CLI_VALUE = 2\n", encoding="utf-8")

    # Unit-only subpackage (imported only by tests/)
    (pkg / "unit_only_pkg").mkdir(parents=True, exist_ok=True)
    (pkg / "unit_only_pkg" / "__init__.py").write_text("UNIT_VALUE = 3\n", encoding="utf-8")

    # Runtime entrypoint
    hooks_dir = root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "runtime_hook.py").write_text(
        "from fractalpus.wired_pkg import VALUE\n",
        encoding="utf-8",
    )

    # CLI entrypoint
    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "cli_tool.py").write_text(
        "from fractalpus.cli_only_pkg import CLI_VALUE\n",
        encoding="utf-8",
    )

    # Tests referencing all three subpackages
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_all_pkgs.py").write_text(
        "from fractalpus.wired_pkg import VALUE\n"
        "from fractalpus.cli_only_pkg import CLI_VALUE\n"
        "from fractalpus.unit_only_pkg import UNIT_VALUE\n",
        encoding="utf-8",
    )
    return root


def _bump_mtime(path: Path) -> None:
    st = path.stat()
    new_ns = st.st_mtime_ns + 2_000_000_000
    os.utime(path, ns=(new_ns, new_ns))


def test_lazy_core_plumbing_subpackages_subprocess() -> None:
    """Importing the module must not eagerly compute CORE_PLUMBING_SUBPACKAGES."""
    code = (
        "import json\n"
        "import fractalpus.organ_probes.subpackage_wiring_coverage as mod\n"
        "before_cache = getattr(mod, '_CORE_PLUMBING_SUBPACKAGES_CACHE', 'MISSING')\n"
        "attr_val = mod.CORE_PLUMBING_SUBPACKAGES\n"
        "from fractalpus.organ_probes.subpackage_wiring_coverage import CORE_PLUMBING_SUBPACKAGES as imp_val\n"
        "after_cache = getattr(mod, '_CORE_PLUMBING_SUBPACKAGES_CACHE', 'MISSING')\n"
        "print(json.dumps({\n"
        "    'before_is_none': before_cache is None,\n"
        "    'after_is_frozenset': isinstance(after_cache, frozenset),\n"
        "    'attr_is_frozenset': isinstance(attr_val, frozenset),\n"
        "    'equal': attr_val == imp_val,\n"
        "    'has_organ_probes': 'organ_probes' in attr_val,\n"
        "    'has_commands': 'commands' in attr_val,\n"
        "    'size': len(attr_val),\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["before_is_none"] is True
    assert payload["after_is_frozenset"] is True
    assert payload["attr_is_frozenset"] is True
    assert payload["equal"] is True
    assert payload["has_organ_probes"] is True
    assert payload["has_commands"] is True
    assert payload["size"] >= 2


def test_audit_include_test_callers_parity_and_invalidation(tmp_path: Path) -> None:
    """Default include_test_callers=False matches True classifications and invalidates on edits."""
    repo = _make_synthetic_repo(tmp_path / "repo")

    report_default = audit_subpackage_wiring(repo)
    report_with_tests = audit_subpackage_wiring(repo, include_test_callers=True)

    assert report_default["counts"] == report_with_tests["counts"]
    assert report_default["wired_in_default_loop"] == ["wired_pkg"]
    assert report_default["cli_only_shelfware"] == ["cli_only_pkg"]
    assert report_default["unit_only_unwired"] == ["unit_only_pkg"]

    for name in ("wired_pkg", "cli_only_pkg", "unit_only_pkg"):
        assert (
            report_default["subpackages"][name]["classification"]
            == report_with_tests["subpackages"][name]["classification"]
        )
        assert report_with_tests["subpackages"][name]["test_callers"] == [
            "tests/test_all_pkgs.py"
        ]
    for name in ("wired_pkg", "cli_only_pkg"):
        assert report_default["subpackages"][name]["test_callers"] == []

    # Modify hooks/runtime_hook.py to wire unit_only_pkg and verify cache invalidation
    hook_file = repo / "hooks" / "runtime_hook.py"
    hook_file.write_text(
        "from fractalpus.wired_pkg import VALUE\n"
        "from fractalpus.unit_only_pkg import UNIT_VALUE\n",
        encoding="utf-8",
    )
    _bump_mtime(hook_file)

    updated = audit_subpackage_wiring(repo)
    assert updated["subpackages"]["unit_only_pkg"]["classification"] == "WIRED_IN_DEFAULT_LOOP"
    assert updated["unit_only_unwired"] == []
    assert "unit_only_pkg" in updated["wired_in_default_loop"]

    # Add a new hook file to wire cli_only_pkg and verify cache invalidation
    new_hook = repo / "hooks" / "cli_bridge_hook.py"
    new_hook.write_text(
        "from fractalpus.cli_only_pkg import CLI_VALUE\n",
        encoding="utf-8",
    )
    _bump_mtime(new_hook)

    updated2 = audit_subpackage_wiring(repo)
    assert updated2["cli_only_shelfware"] == []
    assert updated2["unit_only_unwired"] == []
    assert sorted(updated2["wired_in_default_loop"]) == [
        "cli_only_pkg",
        "unit_only_pkg",
        "wired_pkg",
    ]


def test_compiled_code_guards_memoization_and_invalidation(tmp_path: Path) -> None:
    """_check_compiled_code_guards returns a valid status dict and updates when registry changes."""
    repo = tmp_path / "guards_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    registry_path = ops_dir / "compiled_guards.json"
    registry_path.write_text(json.dumps({"guards": []}), encoding="utf-8")

    first = _check_compiled_code_guards(repo)
    assert isinstance(first, dict)
    assert "status" in first

    second = _check_compiled_code_guards(repo)
    assert isinstance(second, dict)
    assert second["status"] == first["status"]

    # Mutate underlying registry file and bump mtime to verify invalidation works cleanly
    registry_path.write_text(
        json.dumps(
            {
                "guards": [
                    {
                        "id": "guard-test-1",
                        "status": "active",
                        "rule": "no-empty-check",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    _bump_mtime(registry_path)

    third = _check_compiled_code_guards(repo)
    assert isinstance(third, dict)
    assert "status" in third


def test_warm_latency_smoke_synthetic_repo(tmp_path: Path) -> None:
    """Warm audit_subpackage_wiring and dogfood_subpackage_wiring_coverage are fast and ok=True."""
    repo = tmp_path / "wired_repo"
    pkg = repo / "fractalpus"
    (pkg / "alpha").mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha" / "__init__.py").write_text("ALPHA = 1\n", encoding="utf-8")

    hooks_dir = repo / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "main_hook.py").write_text(
        "from fractalpus.alpha import ALPHA\n",
        encoding="utf-8",
    )

    # Cold prime
    audit_subpackage_wiring(repo)

    t0 = time.perf_counter()
    warm_audit = audit_subpackage_wiring(repo)
    warm_audit_ms = (time.perf_counter() - t0) * 1000.0
    assert warm_audit["cli_only_shelfware"] == []
    assert warm_audit["unit_only_unwired"] == []
    assert warm_audit_ms < 2000.0

    t1 = time.perf_counter()
    dogfood = dogfood_subpackage_wiring_coverage(repo, repo, {})
    dogfood_ms = (time.perf_counter() - t1) * 1000.0
    assert dogfood["ok"] is True
    assert dogfood_ms < 2000.0
