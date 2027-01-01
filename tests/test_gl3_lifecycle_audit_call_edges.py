"""Adversarial falsification tests for GL-3 (#9146) lifecycle-audit call edges,
parallel cached scanning, BOM-less --json-out, and portfolio_rollup_certifier wiring.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from fractalpus.auditor_cells.lifecycle_consumption.auditor import (
    TRUE_LIFECYCLE_CONSUMED,
    UNREALIZED_POTENTIAL,
    scan_lifecycle_consumption,
)
from fractalpus.board_cells.audit_and_pr import _compute_portfolio_rollup_summary

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_py(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _record_by_rel(report, rel_path: str):
    for rec in report.records:
        if rec.rel_path == rel_path:
            return rec
    raise AssertionError(f"Record {rel_path!r} not found")


def test_bare_import_in_lifecycle_caller_is_not_consumed(tmp_path: Path) -> None:
    """Bare imports (no call site) must appear in import_only_callers and NOT be consumed."""
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/demo_organ.py", "def run():\n    return 42\n")
    _write_py(
        tmp_path,
        "fractalpus/reexport_only.py",
        "from fractalpus.demo_organ import run\n__all__ = ['run']\n",
    )
    _write_py(
        tmp_path,
        "hooks/pre_hook.py",
        "from fractalpus.demo_organ import run\n",
    )

    report = scan_lifecycle_consumption(tmp_path, include_transitive=True)
    rec = _record_by_rel(report, "fractalpus/demo_organ.py")

    assert rec.classification == UNREALIZED_POTENTIAL
    assert not rec.is_direct_lifecycle
    assert not rec.is_transitive_lifecycle
    assert "hooks/pre_hook.py" in rec.import_only_callers
    assert "hooks/pre_hook.py" not in rec.invoked_by
    assert "hooks/pre_hook.py" not in rec.lifecycle_callers


def test_call_decorator_and_callback_are_consumed(tmp_path: Path) -> None:
    """ast.Call, decorator, and callback argument references count as invoked_by."""
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/call_target.py", "def action():\n    return 1\n")
    _write_py(tmp_path, "fractalpus/dec_target.py", "def wrap(fn):\n    return fn\n")
    _write_py(tmp_path, "fractalpus/cb_target.py", "def on_event():\n    return 2\n")
    _write_py(
        tmp_path,
        "hooks/live_hook.py",
        (
            "from fractalpus.call_target import action\n"
            "from fractalpus.dec_target import wrap\n"
            "from fractalpus.cb_target import on_event\n"
            "\n"
            "def register(cb):\n"
            "    return cb\n"
            "\n"
            "@wrap\n"
            "def run_hook():\n"
            "    register(on_event)\n"
            "    return action()\n"
        ),
    )

    report = scan_lifecycle_consumption(tmp_path, include_transitive=True)
    for rel in (
        "fractalpus/call_target.py",
        "fractalpus/dec_target.py",
        "fractalpus/cb_target.py",
    ):
        rec = _record_by_rel(report, rel)
        assert rec.classification == TRUE_LIFECYCLE_CONSUMED
        assert "hooks/live_hook.py" in rec.invoked_by
        assert "hooks/live_hook.py" in rec.lifecycle_callers
        assert "hooks/live_hook.py" not in rec.import_only_callers


def test_json_out_bomless_for_scan_and_cli_only(tmp_path: Path) -> None:
    """--json-out writes valid BOM-less UTF-8 LF JSON for both scan and cli-only."""
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/commands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/solo.py", "def helper():\n    return 7\n")
    _write_py(
        tmp_path,
        "fractalpus/commands/solo_cmd.py",
        "from fractalpus.solo import helper\n\ndef main():\n    return helper()\n",
    )

    scan_out = tmp_path / "out" / "scan.json"
    cli_out = tmp_path / "out" / "cli_only.json"

    for subcmd, out_path in (("scan", scan_out), ("cli-only", cli_out)):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "lifecycle-audit",
                subcmd,
                "--repo-root",
                str(tmp_path),
                "--json-out",
                str(out_path),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{subcmd} failed: {proc.stderr}"
        raw = out_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM detected in {out_path}"
        assert b"\r\n" not in raw, f"CRLF detected in {out_path}"
        parsed = json.loads(raw.decode("utf-8"))
        assert isinstance(parsed, dict)


def test_cache_invalidation_and_warm_repo_speed(tmp_path: Path) -> None:
    """Cache invalidates when a file changes, and warm scan on REPO_ROOT is <10s."""
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    target = _write_py(tmp_path, "fractalpus/mod_a.py", "def ping():\n    return 1\n")
    _write_py(
        tmp_path,
        "hooks/caller.py",
        "from fractalpus.mod_a import ping\n",
    )

    r1 = scan_lifecycle_consumption(tmp_path)
    assert _record_by_rel(r1, "fractalpus/mod_a.py").classification == UNREALIZED_POTENTIAL

    # Modify caller to genuinely invoke ping() and bump mtime/size.
    caller = tmp_path / "hooks/caller.py"
    new_src = "from fractalpus.mod_a import ping\n\ndef go():\n    return ping()\n"
    caller.write_text(new_src, encoding="utf-8")
    stat = caller.stat()
    os.utime(caller, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))

    r2 = scan_lifecycle_consumption(tmp_path)
    rec2 = _record_by_rel(r2, "fractalpus/mod_a.py")
    assert rec2.classification == TRUE_LIFECYCLE_CONSUMED
    assert "hooks/caller.py" in rec2.invoked_by
    assert target.exists()

    # Warm scan on real REPO_ROOT must complete in <10s.
    scan_lifecycle_consumption(REPO_ROOT)
    t0 = time.monotonic()
    warm = scan_lifecycle_consumption(REPO_ROOT)
    elapsed = time.monotonic() - t0
    assert elapsed < 10.0, f"Warm scan took {elapsed:.2f}s (expected <10s)"
    assert warm.total_organs > 0


def test_audit_and_pr_wires_portfolio_rollup_certifier() -> None:
    """audit_and_pr calls portfolio_rollup_certifier at runtime and registers in invoked_by."""
    issues = [
        {"number": 9137, "title": "Wave 22 Epic", "state": "open"},
        {"number": 9146, "title": "GL-3", "state": "open", "parent_issue": 9137},
    ]
    summary = _compute_portfolio_rollup_summary(issues)
    assert summary["mega_epic_id"] == "portfolio"
    assert summary["epic_count"] == 1
    assert summary["total_sub_issues"] == 1
    assert summary["certified"] is False

    report = scan_lifecycle_consumption(REPO_ROOT, include_transitive=True)
    cert_rec = _record_by_rel(report, "fractalpus/board_cells/portfolio_rollup_certifier.py")
    assert "fractalpus/board_cells/audit_and_pr.py" in cert_rec.invoked_by
