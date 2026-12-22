"""Unit tests for scripts/anti_theater_guard.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "anti_theater_guard.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import anti_theater_guard  # noqa: E402


def test_sys_modules_clobber_positive_1421():
    code = """
import importlib.util
import sys

def _load_module_from_path(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
"""
    findings = anti_theater_guard.scan_source(code, "scripts/demo.py")
    assert any(f["rule"] == "sys_modules_clobber" for f in findings)


def test_sys_modules_clobber_negative_with_get_guard():
    code = """
import importlib.util
import sys

def _load_module_from_path(name, path):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
"""
    findings = anti_theater_guard.scan_source(code, "scripts/demo.py")
    assert findings == []


def test_sys_modules_clobber_negative_with_in_guard():
    code = """
import importlib.util
import sys

def _load_module_from_path(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    return mod
"""
    findings = anti_theater_guard.scan_source(code, "scripts/demo.py")
    assert findings == []


def test_hardcoded_ablation_stub_positive_1419():
    code = """
def run_ablation_case():
    return {"passed": False, "score": 0.0, "reason": "not implemented"}
"""
    findings = anti_theater_guard.scan_source(code, "scripts/ablation.py")
    assert any(f["rule"] == "hardcoded_ablation_stub" for f in findings)


def test_hardcoded_ablation_stub_negative_with_call():
    code = """
import subprocess

def run_ablation_case(cmd):
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        return {"passed": False, "score": 0}
    return {"passed": True, "score": 1.0}
"""
    findings = anti_theater_guard.scan_source(code, "scripts/ablation.py")
    assert findings == []


def test_hardcoded_zero_safety_metric_positive():
    code = """
def report():
    return {"focus_theft_events": 0, "token_savings_pct": 100.0}
"""
    findings = anti_theater_guard.scan_source(code, "scripts/report.py")
    rules = [f["rule"] for f in findings]
    assert rules.count("hardcoded_zero_safety_metric") == 2


def test_hardcoded_zero_safety_metric_negative():
    code = """
def report(focus_theft_events, token_savings_pct):
    return {"focus_theft_events": focus_theft_events, "token_savings_pct": token_savings_pct}
"""
    findings = anti_theater_guard.scan_source(code, "scripts/report.py")
    assert findings == []


def test_repo_root_clean_zero_false_positives():
    report = anti_theater_guard.scan_repo(REPO_ROOT)
    assert report["finding_count"] == 0, report["findings"]


def test_cli_json_text_and_strict_exit_codes(tmp_path: Path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "bad.py").write_text(
        'def run_ablation():\n    return {"passed": False, "score": 0.0}\n',
        encoding="utf-8",
    )

    res_non_strict = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(tmp_path), "--format", "text"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_non_strict.returncode == 0
    assert "hardcoded_ablation_stub" in res_non_strict.stdout

    res_strict_json = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_strict_json.returncode == 1
    payload = json.loads(res_strict_json.stdout)
    assert payload["finding_count"] == 1
    assert payload["findings"][0]["rule"] == "hardcoded_ablation_stub"
