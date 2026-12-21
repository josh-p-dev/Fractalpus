"""Unit tests for ci_local --summary compact output flag (#894)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HELPER_PATH = _REPO_ROOT / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

ci_local = _HELPER_MOD.load_sibling_module(
    "ci_local",
    base_dir=_REPO_ROOT / "fractalpus",
    cache_name="fractalpus.ci_local",
)


def test_help_includes_summary(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        ci_local.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--summary" in out


def test_dry_run_summary_is_compact_and_omits_commands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_default = ci_local.main(["--dry-run"])
    default_out = capsys.readouterr().out
    assert rc_default == 0

    rc_summary = ci_local.main(["--dry-run", "--summary"])
    summary_out = capsys.readouterr().out
    assert rc_summary == 0

    assert "Fast Gate Local Summary (DRY-RUN)" in summary_out
    assert "Steps:" in summary_out
    assert "DRY-RUN=" in summary_out
    assert "scripts/check_public_hygiene.py" not in summary_out
    assert "scripts/org_bus.py" not in summary_out
    assert len(summary_out) < len(default_out)


def test_default_output_unchanged_without_summary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = ci_local.main(["--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("Fast Gate Local (DRY-RUN)\n")
    assert "Steps:\n" in out
    assert "scripts/check_public_hygiene.py" in out


def test_format_compact_summary_passing_omits_step_details() -> None:
    receipt = {
        "base_ref": "origin/main",
        "changed_files": ["a.py", "b.py"],
        "pytest_targets": ["tests/test_a.py"],
        "dry_run": False,
        "passed": True,
        "status": "pass",
        "total_duration_seconds": 1.234,
        "steps": [
            {
                "name": "public_hygiene",
                "command": ["python", "-I", "scripts/check_public_hygiene.py"],
                "exit_code": 0,
                "duration_seconds": 0.12,
                "dry_run": False,
            },
            {
                "name": "pytest",
                "command": ["python", "-m", "pytest", "-q", "tests/test_a.py"],
                "exit_code": 0,
                "duration_seconds": 1.114,
                "dry_run": False,
            },
        ],
    }
    text = ci_local.format_compact_summary(receipt)
    assert text == "\n".join(
        [
            "Fast Gate Local Summary (PASS)",
            "Base: origin/main | Changed: 2 | Targets: 1 | Duration: 1.234s",
            "Steps: 2 (PASS=2, FAIL=0)",
        ]
    )
    assert "public_hygiene" not in text
    assert "check_public_hygiene.py" not in text
    assert "Failed steps:" not in text


def test_format_compact_summary_failing_and_main_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    failing_receipt = {
        "base_ref": "main",
        "changed_files": ["fractalpus/ci_local.py"],
        "pytest_targets": ["tests/test_ci_local.py"],
        "dry_run": False,
        "passed": False,
        "status": "fail",
        "total_duration_seconds": 2.5,
        "steps": [
            {
                "name": "public_hygiene",
                "command": ["python", "-I", "scripts/check_public_hygiene.py"],
                "exit_code": 0,
                "duration_seconds": 0.2,
                "dry_run": False,
            },
            {
                "name": "borax_stub_audit",
                "command": ["python", "-I", "scripts/borax_stub_audit.py"],
                "exit_code": 2,
                "duration_seconds": 2.3,
                "dry_run": False,
            },
        ],
    }
    text = ci_local.format_compact_summary(failing_receipt)
    assert text == "\n".join(
        [
            "Fast Gate Local Summary (FAIL)",
            "Base: main | Changed: 1 | Targets: 1 | Duration: 2.500s",
            "Steps: 2 (PASS=1, FAIL=1)",
            "Failed steps:",
            "  - borax_stub_audit: exit=2 (2.300s)",
        ]
    )
    assert "public_hygiene" not in text
    assert "scripts/borax_stub_audit.py" not in text

    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **kwargs: failing_receipt)
    rc = ci_local.main(["--summary"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Fast Gate Local Summary (FAIL)" in out
    assert "borax_stub_audit: exit=2 (2.300s)" in out
