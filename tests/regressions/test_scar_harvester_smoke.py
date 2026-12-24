"""Smoke tests for R4 runnable reproducer synthesis in scripts/scar_harvester.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_SCAR_HARVESTER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "scar_harvester.py"
_spec = importlib.util.spec_from_file_location("scripts_scar_harvester", _SCAR_HARVESTER_PATH)
assert _spec is not None and _spec.loader is not None
_scar_harvester = importlib.util.module_from_spec(_spec)
sys.modules["scripts_scar_harvester"] = _scar_harvester
_spec.loader.exec_module(_scar_harvester)
draft_repro_test = _scar_harvester.draft_repro_test


def test_draft_repro_test_generates_runnable_zero_skip_pytest(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    scar_id = "scar-smoke-001"
    record = {
        "schema_version": "2.0",
        "event": "scar",
        "scar_id": scar_id,
        "fingerprint": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "source": "ci_failure",
        "antibody_state": "active",
        "severity": "P1",
        "symptom_pattern": "ModuleNotFoundError: No module named foo",
        "trigger_matcher": {
            "tools": ["run_command"],
            "command_regex": r"pytest\s+tests/test_foo\.py",
            "file_globs": ["tests/test_foo.py"],
            "symbols": ["foo"],
        },
        "trust_tier": "receipt_verified",
        "receipt_verified": True,
        "falsifying_receipt": "sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
        "hit_count": 1,
        "prevented_count": 0,
    }
    (ops_dir / "graveyard.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

    out_dir = tmp_path / "generated"
    result = draft_repro_test(tmp_path, scar_id, out_dir)
    assert result["scar_id"] == scar_id
    assert result["written"] is True
    assert result["test_count"] >= 2
    assert result["contains_skip"] is False
    assert result["contains_assert_false"] is False

    target = Path(result["target_path"])
    assert target.name == f"test_scar_{scar_id}.py"
    source = target.read_text(encoding="utf-8")
    ast.parse(source)
    assert "@pytest.mark.skip" not in source
    assert "pytest.skip" not in source
    assert "assert False" not in source

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", target.name, "-q", "-p", "no:cacheprovider"],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "passed" in proc.stdout
    assert "skipped" not in proc.stdout.lower()
