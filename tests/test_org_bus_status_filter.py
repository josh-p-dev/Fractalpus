"""Unit tests for `org_bus.py status` filtering flags (--active-only, --only-active, --summary, --format table)."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ORG_BUS = REPO_ROOT / "scripts" / "org_bus.py"


def _write_manifest(tmp_path: pathlib.Path) -> pathlib.Path:
    manifest = {
        "conversations": [
            {
                "slot": "active_l1",
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "level": "L1",
                "role": "builder",
                "model": "gemini-helium-low",
                "steps": 12,
                "status": "IDLE",
                "retired": False,
            },
            {
                "slot": "retired_l2",
                "conversation_id": "22222222-2222-2222-2222-222222222222",
                "level": "L2",
                "role": "builder",
                "model": "gemini-helium-low",
                "steps": 45,
                "status": "DONE",
                "retired": True,
            },
        ]
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


def _run_status(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ORG_BUS), "status", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_status_backwards_compatible(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest))
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert isinstance(rows, list)
    assert [r["slot"] for r in rows] == ["active_l1"]


def test_include_retired_shows_all(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--include-retired")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1", "retired_l2"]


def test_active_only_filters_retired(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1"]
    assert all(not r.get("retired") for r in rows)


def test_active_only_overrides_include_retired(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--include-retired", "--active-only")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1"]


def test_summary_compact_json(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--summary")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["total"] == 1
    assert data["active"] == 1
    assert data["retired"] == 0
    assert "by_level" in data
    assert "elapsed_ms" in data


def test_active_only_summary_combined(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only", "--summary")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["total"] == 1
    assert data["active"] == 1
    assert data["retired"] == 0


def test_format_table_compact(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only", "--format", "table")
    assert proc.returncode == 0, proc.stderr
    assert "active_l1" in proc.stdout
    assert "retired_l2" not in proc.stdout
    assert "slot" in proc.stdout
    assert "level" in proc.stdout
    assert "state" in proc.stdout
