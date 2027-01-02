"""Adversarial falsification & parity tests for scripts/anti_theater_guard.py speedup (#9691)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "anti_theater_guard.py"

if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
import anti_theater_guard as atg


def _run_cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "clean.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=str(repo), check=True)


def _seed_all_violations(repo: Path) -> None:
    scripts = repo / "scripts"
    tests = repo / "tests"
    scripts.mkdir(parents=True, exist_ok=True)
    tests.mkdir(parents=True, exist_ok=True)

    (scripts / "clobber.py").write_text(
        "import importlib.util, sys\n"
        "def load(name, path):\n"
        "    spec = importlib.util.spec_from_file_location(name, path)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[name] = mod\n"
        "    return mod\n",
        encoding="utf-8",
    )
    (scripts / "stub.py").write_text(
        "def run_ablation():\n"
        "    return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )
    (scripts / "metric.py").write_text(
        "def report():\n"
        "    return {'focus_theft_events': 0, 'token_savings_pct': 100}\n",
        encoding="utf-8",
    )
    # Hex-escaped dict key ensures keyword pre-filter never skips escaped literals.
    (scripts / "escaped_metric.py").write_text(
        "def report():\n"
        "    return {'\\x66ocus_theft_events': 0}\n",
        encoding="utf-8",
    )
    (tests / "test_w99_snapshot.py").write_text(
        "def test_ok():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (tests / "test_registry_freeze.py").write_text(
        "def test_reg(mod):\n    assert mod.__all__ == ['a']\n",
        encoding="utf-8",
    )
    (tests / "test_yaml_grep.py").write_text(
        "def test_ci():\n"
        "    p = '.github/workflows/ci.yml'\n"
        "    assert 'pytest' in p\n",
        encoding="utf-8",
    )
    (tests / "test_import_yaml.py").write_text(
        "import yaml\n"
        "def test_y():\n    assert yaml is not None\n",
        encoding="utf-8",
    )


def test_isolated_mode_and_full_vs_changed_only_catch_all_rules(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    _seed_all_violations(tmp_path)

    expected_rules = {
        "sys_modules_clobber",
        "hardcoded_ablation_stub",
        "hardcoded_zero_safety_metric",
        "cement_wave_snapshot_name",
        "cement_exact_registry_eq",
        "cement_workflow_yaml_grep",
        "test_pyyaml_import",
    }

    full_proc = _run_cli(
        ["--repo-root", str(tmp_path), "--strict", "--skip-organ-wiring", "--format", "json"],
        cwd=tmp_path,
    )
    assert full_proc.returncode == 1, full_proc.stderr or full_proc.stdout
    full_payload = json.loads(full_proc.stdout)
    full_rules = {f["rule"] for f in full_payload["findings"]}
    assert expected_rules.issubset(full_rules)
    assert any(f["file"] == "scripts/escaped_metric.py" for f in full_payload["findings"])

    changed_proc = _run_cli(
        ["--repo-root", str(tmp_path), "--strict", "--changed-only", "origin/main", "--format", "json"],
        cwd=tmp_path,
    )
    assert changed_proc.returncode == 1, changed_proc.stderr or changed_proc.stdout
    changed_payload = json.loads(changed_proc.stdout)
    changed_rules = {f["rule"] for f in changed_payload["findings"]}
    assert changed_rules == full_rules
    assert changed_payload["finding_count"] == full_payload["finding_count"]


def test_cache_parity_and_mtime_invalidation(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    target = scripts / "sample.py"
    target.write_text("def clean():\n    return 42\n", encoding="utf-8")

    cold_nocache = atg.scan_repo(tmp_path, use_cache=False)
    cold_cached = atg.scan_repo(tmp_path, use_cache=True)
    warm_cached = atg.scan_repo(tmp_path, use_cache=True)
    assert cold_nocache["findings"] == cold_cached["findings"] == warm_cached["findings"] == []

    # Mutate file with a guaranteed distinct mtime_ns + content to prove cache invalidation.
    target.write_text(
        "def run_ablation():\n    return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    after_edit_cached = atg.scan_repo(tmp_path, use_cache=True)
    after_edit_nocache = atg.scan_repo(tmp_path, use_cache=False)
    assert after_edit_cached["findings"] == after_edit_nocache["findings"]
    assert any(f["rule"] == "hardcoded_ablation_stub" for f in after_edit_cached["findings"])


def test_changed_only_ignores_unrelated_unmodified_violations(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "scripts" / "legacy_bad.py").write_text(
        "def run_ablation():\n    return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True)
    subprocess.run(["git", "commit", "-m", "legacy"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=str(tmp_path), check=True)

    (tmp_path / "scripts" / "new_clean.py").write_text("def ok():\n    return 2\n", encoding="utf-8")

    changed_proc = _run_cli(
        ["--repo-root", str(tmp_path), "--strict", "--changed-only", "origin/main", "--format", "json"],
        cwd=tmp_path,
    )
    assert changed_proc.returncode == 0, changed_proc.stderr or changed_proc.stdout
    changed_payload = json.loads(changed_proc.stdout)
    assert changed_payload["finding_count"] == 0
    assert changed_payload["scanned_files"] == 1


def test_changed_only_catches_parse_error_in_clean_keyword_file(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "scripts" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    proc = _run_cli(
        ["--repo-root", str(tmp_path), "--strict", "--changed-only", "origin/main", "--format", "json"],
        cwd=tmp_path,
    )
    assert proc.returncode == 1, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert len(payload["parse_errors"]) == 1
    assert payload["parse_errors"][0]["file"] == "scripts/broken.py"


def test_changed_only_default_base_arg_is_fast(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    t0 = time.perf_counter()
    proc = _run_cli(
        ["--repo-root", str(tmp_path), "--strict", "--changed-only"],
        cwd=tmp_path,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert elapsed_ms < 5000.0
