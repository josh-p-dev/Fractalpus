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


def test_scan_includes_fractalpus_and_hooks(tmp_path: Path):
    pkg_dir = tmp_path / "fractalpus"
    hooks_dir = tmp_path / "hooks"
    pkg_dir.mkdir()
    hooks_dir.mkdir()
    (pkg_dir / "stub_engine.py").write_text(
        'def run_ablation():\n    return {"passed": False, "score": 0.0}\n',
        encoding="utf-8",
    )
    (hooks_dir / "bad_hook.py").write_text(
        'def report():\n    return {"focus_theft_events": 0}\n',
        encoding="utf-8",
    )

    report = anti_theater_guard.scan_repo(tmp_path)
    files = {f["file"] for f in report["findings"]}
    assert "fractalpus/stub_engine.py" in files
    assert "hooks/bad_hook.py" in files


def test_strict_fails_on_parse_error(tmp_path: Path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    res = subprocess.run(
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
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    assert len(payload["parse_errors"]) == 1
    assert payload["parse_errors"][0]["file"] == "scripts/broken.py"


def test_nc_6_2_hardcoded_ablation_stub_strict_exit_1(tmp_path: Path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "_neg_ctrl_stub.py").write_text(
        "def run_ablation(): return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )

    res = subprocess.run(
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
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    assert any(
        f["rule"] == "hardcoded_ablation_stub" and f["file"] == "scripts/_neg_ctrl_stub.py"
        for f in payload["findings"]
    )


def _run_diff_cement(tmp_path: Path, rel_path: str, code: str, added_lines: set[int]) -> list[dict]:
    full = tmp_path / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(code, encoding="utf-8")
    lines = code.splitlines()
    added_map = {ln: lines[ln - 1] for ln in added_lines if 1 <= ln <= len(lines)}
    _, hr_lines = anti_theater_guard._check_diff_hand_rolled_file_lists(
        tmp_path, rel_path, added_map
    )
    return anti_theater_guard._check_diff_cement_rules(tmp_path, rel_path, added_map, hr_lines)


def test_cement_exact_count_snapshot_positive(tmp_path: Path):
    code = (
        "def test_counts(skills, commands, skills_dir):\n"
        "    assert len(skills) == 64\n"
        "    assert 8 == len(list(skills_dir.glob('*.md')))\n"
        "class T:\n"
        "    def test_eq(self, commands):\n"
        "        self.assertEqual(len(commands), 12)\n"
        "        self.assertEqual(5, len(commands))\n"
    )
    findings = _run_diff_cement(
        tmp_path, "tests/test_counts.py", code, {2, 3, 6, 7}
    )
    rules_by_line = {f["line"]: f["rule"] for f in findings}
    assert rules_by_line == {
        2: "cement_exact_count_snapshot",
        3: "cement_exact_count_snapshot",
        6: "cement_exact_count_snapshot",
        7: "cement_exact_count_snapshot",
    }
    assert all(f.get("remediation") for f in findings)


def test_cement_exact_count_snapshot_negative(tmp_path: Path):
    code = (
        "def test_counts(skills, commands):\n"
        "    assert len(skills) >= 1\n"
        "    assert len(skills) > 0\n"
        "    assert len(skills) <= 200\n"
        "    assert 'status' in commands\n"
        "    assert len(skills) == True\n"
    )
    findings = _run_diff_cement(
        tmp_path, "tests/test_counts.py", code, {1, 2, 3, 4, 5, 6}
    )
    assert findings == []


def test_cement_hardcoded_inventory_tuple_positive(tmp_path: Path):
    code = (
        "EXPECTED_SKILLS = ('a', 'b')\n"
        "FILES = (\n"
        "    'README.md',\n"
        "    'AGENTS.md',\n"
        "    'config.json',\n"
        "    'ci.yml',\n"
        "    'release.yaml',\n"
        "    'helper.py',\n"
        "    'guide.md',\n"
        ")\n"
    )
    findings = _run_diff_cement(
        tmp_path, "tests/test_inv.py", code, {1, 2, 3}
    )
    rules_by_line = {f["line"]: f["rule"] for f in findings}
    assert rules_by_line[1] == "cement_hardcoded_inventory_tuple"
    assert rules_by_line[2] == "cement_hardcoded_inventory_tuple"
    assert all(f.get("remediation") for f in findings)


def test_cement_hardcoded_inventory_tuple_ignores_untouched_and_dedups(tmp_path: Path):
    code = (
        "EXPECTED_SKILLS = ('a', 'b')\n"
        "def test_unrelated():\n"
        "    assert 1 == 1\n"
    )
    findings = _run_diff_cement(tmp_path, "tests/test_inv.py", code, {2, 3})
    assert findings == []

    py_list_code = (
        "PATHS = [\n"
        "    'scripts/a.py',\n"
        "    'scripts/b.py',\n"
        "    'scripts/c.py',\n"
        "    'scripts/d.py',\n"
        "    'scripts/e.py',\n"
        "    'scripts/f.py',\n"
        "    'scripts/g.py',\n"
        "]\n"
    )
    findings_dedup = _run_diff_cement(tmp_path, "tests/test_paths.py", py_list_code, {1})
    assert not any(f["rule"] == "cement_hardcoded_inventory_tuple" for f in findings_dedup)


def test_cement_doc_prose_snapshot_positive(tmp_path: Path):
    code = (
        "from pathlib import Path\n"
        "REPO_ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_readme():\n"
        "    doc = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')\n"
        "    assert 'Exact marketing phrase' in doc\n"
        "class T:\n"
        "    def test_guide(self):\n"
        "        text = (REPO_ROOT / 'docs' / 'guide.md').read_text(encoding='utf-8')\n"
        "        self.assertIn('Specific heading text', text)\n"
    )
    findings = _run_diff_cement(tmp_path, "tests/test_docs.py", code, {5, 9})
    rules_by_line = {f["line"]: f["rule"] for f in findings}
    assert rules_by_line == {
        5: "cement_doc_prose_snapshot",
        9: "cement_doc_prose_snapshot",
    }
    assert all(f.get("remediation") for f in findings)


def test_cement_doc_prose_snapshot_negative_tmp_path(tmp_path: Path):
    code = (
        "def test_fixture(tmp_path):\n"
        "    p = tmp_path / 'README.md'\n"
        "    p.write_text('hello world', encoding='utf-8')\n"
        "    text = p.read_text(encoding='utf-8')\n"
        "    assert 'hello' in text\n"
    )
    findings = _run_diff_cement(tmp_path, "tests/test_fixture.py", code, {1, 2, 3, 4, 5})
    assert findings == []
