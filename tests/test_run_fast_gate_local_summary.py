"""Unit tests for ci_local --summary compact output flag (#894)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path or sys.path[0] != _REPO_ROOT:
    sys.path.insert(0, _REPO_ROOT)

_WORKTREE_CI_LOCAL = Path(_REPO_ROOT) / "fractalpus" / "ci_local.py"
_existing_mod = sys.modules.get("fractalpus.ci_local")
_existing_file = Path(getattr(_existing_mod, "__file__", "")).resolve() if _existing_mod else None
if _existing_mod is not None and _existing_file == _WORKTREE_CI_LOCAL.resolve():
    ci_local = _existing_mod
else:
    spec = importlib.util.spec_from_file_location("fractalpus.ci_local", _WORKTREE_CI_LOCAL)
    assert spec is not None and spec.loader is not None
    ci_local = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus.ci_local"] = ci_local
    spec.loader.exec_module(ci_local)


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
