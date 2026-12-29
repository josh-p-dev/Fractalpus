"""Behavioral tests for Gen-3 Track K CI velocity and diff-scoped gates.

Covers:
1. Diff-scoped ``scripts/check_public_hygiene.py`` (``--files`` and ``--git-diff``).
2. Scoped ``scripts/anti_theater_guard.py --files`` and parallel ``verify_slice``.
3. Single-job ``fast-gate`` CI workflow invariants and sterile ``fractalpus.commands.*``
   imports with ``smartscript_depot`` blocked and ``RuntimeWarning`` treated as error.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.nozzles import verify_slice

REPO_ROOT = Path(__file__).resolve().parent.parent
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"
ANTI_THEATER_SCRIPT = REPO_ROOT / "scripts" / "anti_theater_guard.py"

_STERILE_IMPORT_PROBE = """\
import importlib
import sys
import time
import warnings

warnings.simplefilter("error", RuntimeWarning)

class _BlockSmartscriptDepot:
    def find_spec(self, fullname, path, target=None):
        if fullname == "smartscript_depot" or fullname.startswith("smartscript_depot."):
            raise ModuleNotFoundError(f"Blocked sterile import: {fullname}")
        return None

sys.meta_path.insert(0, _BlockSmartscriptDepot())
t0 = time.perf_counter()
for mod_name in sys.argv[1:]:
    importlib.import_module(mod_name)
print(f"{time.perf_counter() - t0:.4f}")
"""


def _synthetic_machine_local_path() -> str:
    """Build a synthetic machine-local path dynamically so this test stays hygiene-clean."""
    return "/".join(["", "Users", "exampledev", "proj", "secret.txt"])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=True,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.invalid")


def _run_hygiene(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(HYGIENE_SCRIPT), "--repo", str(repo), *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _run_anti_theater(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(ANTI_THEATER_SCRIPT), "--repo-root", str(repo), *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _load_workflow_jobs(workflow_name: str) -> dict[str, Any]:
    yaml = pytest.importorskip("yaml")
    workflow_path = REPO_ROOT / ".github" / "workflows" / workflow_name
    parsed = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    jobs = parsed.get("jobs")
    assert isinstance(jobs, dict)
    return jobs


def _find_matching_steps(steps: list[dict[str, Any]], *required_tokens: str) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        run_block = str(step.get("run") or "")
        if all(token in run_block for token in required_tokens):
            matches.append(step)
    return matches


def _steps_have_condition(steps: list[dict[str, Any]], token: str) -> bool:
    return any(token in str(step.get("if") or "") for step in steps)


def _run_sterile_import(module_names: list[str], extra_pythonpath: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    parts = [str(REPO_ROOT)]
    if extra_pythonpath is not None:
        parts.insert(0, str(extra_pythonpath))
    if existing_pp:
        parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return subprocess.run(
        [sys.executable, "-B", "-c", _STERILE_IMPORT_PROBE, *module_names],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=15,
        check=False,
    )


# ---------------------------------------------------------------------------
# Kill #1: check_public_hygiene.py diff-scoped --files and --git-diff
# ---------------------------------------------------------------------------


def test_public_hygiene_files_flag_scopes_to_clean_and_dirty_targets(tmp_path: Path) -> None:
    repo = tmp_path / "hygiene_files_repo"
    _init_git_repo(repo)
    clean_file = repo / "clean.py"
    dirty_file = repo / "dirty.py"
    clean_file.write_text('VALUE = "ok"\n', encoding="utf-8")
    dirty_file.write_text(f'LEAK = "{_synthetic_machine_local_path()}"\n', encoding="utf-8")
    _git(repo, "add", "clean.py", "dirty.py")
    _git(repo, "commit", "-m", "initial commit")

    clean_proc = _run_hygiene(repo, "--files", "clean.py", "--json")
    assert clean_proc.returncode == 0, clean_proc.stderr
    clean_payload = json.loads(clean_proc.stdout)
    assert clean_payload["ok"] is True
    assert clean_payload["files_scanned"] == 1
    assert clean_payload["scoped"] is True
    assert clean_payload["findings"] == []

    clean_compact = _run_hygiene(repo, "--files", "clean.py", "--json", "--only-violations")
    assert clean_compact.returncode == 0, clean_compact.stderr
    compact_payload = json.loads(clean_compact.stdout)
    assert compact_payload["ok"] is True
    assert compact_payload["findings"] == []

    dirty_proc = _run_hygiene(repo, "--files", "dirty.py", "--json", "--only-violations")
    assert dirty_proc.returncode == 1
    dirty_payload = json.loads(dirty_proc.stdout)
    assert dirty_payload["ok"] is False
    assert len(dirty_payload["findings"]) >= 1
    assert all(f["path"] == "dirty.py" for f in dirty_payload["findings"])


def test_public_hygiene_git_diff_catches_leak_and_passes_clean_commit(tmp_path: Path) -> None:
    repo = tmp_path / "hygiene_diff_repo"
    _init_git_repo(repo)
    (repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-m", "base commit")

    (repo / "clean_change.py").write_text("CLEAN = 2\n", encoding="utf-8")
    _git(repo, "add", "clean_change.py")
    _git(repo, "commit", "-m", "clean change")

    clean_diff = _run_hygiene(repo, "--git-diff", "HEAD~1...HEAD", "--json")
    assert clean_diff.returncode == 0, clean_diff.stderr
    clean_payload = json.loads(clean_diff.stdout)
    assert clean_payload["ok"] is True
    assert clean_payload["scoped"] is True
    assert clean_payload["files_scanned"] == 1

    (repo / "leak_change.py").write_text(
        f'PATH = "{_synthetic_machine_local_path()}"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "leak_change.py")
    _git(repo, "commit", "-m", "introduce synthetic leak")

    dirty_diff = _run_hygiene(repo, "--git-diff", "HEAD~1...HEAD", "--json", "--only-violations")
    assert dirty_diff.returncode == 1
    dirty_payload = json.loads(dirty_diff.stdout)
    assert dirty_payload["ok"] is False
    assert any(f["path"] == "leak_change.py" for f in dirty_payload["findings"])


# ---------------------------------------------------------------------------
# Kill #2: anti_theater_guard.py --files & verify_slice parallel public_hygiene
# ---------------------------------------------------------------------------


def test_anti_theater_guard_files_flag_scopes_findings(tmp_path: Path) -> None:
    repo = tmp_path / "anti_theater_repo"
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "clean_mod.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (scripts_dir / "dirty_mod.py").write_text(
        'def metrics() -> dict:\n    return {"focus_theft_events": 0}\n',
        encoding="utf-8",
    )

    clean_proc = _run_anti_theater(
        repo,
        "--files",
        "scripts/clean_mod.py",
        "--strict",
        "--skip-organ-wiring",
        "--format",
        "json",
    )
    assert clean_proc.returncode == 0, clean_proc.stderr
    clean_payload = json.loads(clean_proc.stdout)
    assert clean_payload["scoped"] is True
    assert clean_payload["scanned_files"] == 1
    assert clean_payload["findings"] == []

    dirty_proc = _run_anti_theater(
        repo,
        "--files",
        "scripts/dirty_mod.py",
        "--strict",
        "--skip-organ-wiring",
        "--format",
        "json",
    )
    assert dirty_proc.returncode == 1
    dirty_payload = json.loads(dirty_proc.stdout)
    assert dirty_payload["scoped"] is True
    assert dirty_payload["scanned_files"] == 1
    assert len(dirty_payload["findings"]) >= 1
    assert all(f["file"] == "scripts/dirty_mod.py" for f in dirty_payload["findings"])


def test_verify_slice_runs_public_hygiene_and_anti_theater_on_scoped_files(tmp_path: Path) -> None:
    repo = tmp_path / "verify_slice_repo"
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "clean_slice.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (scripts_dir / "dirty_hygiene.py").write_text(
        f'LOCAL = "{_synthetic_machine_local_path()}"\n',
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    clean_receipt = verify_slice.run_verify_slice(
        repo_root=repo,
        files=["scripts/clean_slice.py"],
        skip_pytest=True,
        skip_ruff=True,
    )
    elapsed_s = time.perf_counter() - t0
    assert elapsed_s < 5.0, f"clean single-file slice took {elapsed_s:.2f}s (>= 5s)"
    assert clean_receipt["status"] == "ok"
    assert "public_hygiene" in clean_receipt["checks"]
    assert "anti_theater" in clean_receipt["checks"]
    assert clean_receipt["checks"]["public_hygiene"]["status"] == "ok"
    assert clean_receipt["checks"]["anti_theater"]["status"] == "ok"

    dirty_receipt = verify_slice.run_verify_slice(
        repo_root=repo,
        files=["scripts/dirty_hygiene.py"],
        skip_pytest=True,
        skip_ruff=True,
    )
    assert dirty_receipt["status"] == "failed"
    hygiene_check = dirty_receipt["checks"]["public_hygiene"]
    assert hygiene_check["exit_code"] == 1
    assert hygiene_check["status"] == "failed"
    assert any("dirty_hygiene.py" in line for line in hygiene_check["failing_lines"])


# ---------------------------------------------------------------------------
# Kill #4: Sterile fractalpus/commands/* import check & CI workflow invariants
# ---------------------------------------------------------------------------


def test_ci_workflow_single_job_has_diff_scoped_pr_gates() -> None:
    jobs = _load_workflow_jobs("ci.yml")
    assert len(jobs) == 1
    job_name, job_cfg = next(iter(jobs.items()))
    assert job_name == "fast-gate"
    steps = job_cfg.get("steps")
    assert isinstance(steps, list) and steps

    hygiene_steps = _find_matching_steps(steps, "check_public_hygiene.py", "--git-diff")
    assert hygiene_steps, "Expected diff-scoped check_public_hygiene.py --git-diff PR step"
    assert _steps_have_condition(hygiene_steps, "pull_request")

    anti_theater_steps = _find_matching_steps(steps, "anti_theater_guard.py", "--files")
    assert anti_theater_steps, "Expected diff-scoped anti_theater_guard.py --files PR step"
    assert _steps_have_condition(anti_theater_steps, "pull_request")

    sterile_steps = _find_matching_steps(steps, "fractalpus/commands/", "smartscript_depot")
    assert sterile_steps, "Expected sterile fractalpus/commands/ import check blocking smartscript_depot"
    assert _steps_have_condition(sterile_steps, "pull_request")

    doc_sync_steps = _find_matching_steps(steps, "sync_living_docs.py", "--check")
    assert doc_sync_steps, "Expected conditional sync_living_docs.py --check step"
    assert _steps_have_condition(doc_sync_steps, "doc_sync_needed")

    classify_steps = [
        step
        for step in steps
        if isinstance(step, dict) and "Classify PR scope" in str(step.get("name") or "")
    ]
    assert classify_steps, "Expected 'Classify PR scope' step in ci.yml"
    run_lines = str(classify_steps[0].get("run") or "").splitlines()
    trigger_idx = next(
        (i for i, line in enumerate(run_lines) if "doc_sync_needed=true" in line),
        None,
    )
    assert trigger_idx is not None, (
        "Expected doc_sync_needed=true assignment in 'Classify PR scope' step"
    )
    if_idx = trigger_idx - 1
    while if_idx >= 0 and not run_lines[if_idx].lstrip().startswith("if "):
        if_idx -= 1
    assert if_idx >= 0, "Expected 'if' condition preceding doc_sync_needed=true"
    doc_sync_trigger_block = "\n".join(run_lines[if_idx:trigger_idx])

    for surface_file in (
        "README.md",
        "llms.txt",
        "docs/ARCHITECTURE.md",
        "docs/AGENT-SETUP.md",
        "docs/CAPABILITIES-AND-ROADMAP.md",
        "docs/ROADMAP.md",
        "pyproject.toml",
        "plugin.json",
    ):
        assert surface_file in doc_sync_trigger_block, (
            f"Expected {surface_file!r} in doc_sync_needed trigger block"
        )
    for excluded_dir in ("'fractalpus/commands/'", "'scripts/'", "'skills/'"):
        assert excluded_dir not in doc_sync_trigger_block, (
            f"Did not expect {excluded_dir} in doc_sync_needed trigger block"
        )


@pytest.mark.parametrize(
    ("module_name", "max_import_s"),
    [
        ("fractalpus.commands.status_cmd", 2.0),
        ("fractalpus.commands.doctor_cmd", 10.0),
    ],
)
def test_real_command_module_imports_sterilely(module_name: str, max_import_s: float) -> None:
    proc = _run_sterile_import([module_name])
    assert proc.returncode == 0, f"sterile import failed for {module_name}: {proc.stderr}"
    import_elapsed_s = float(proc.stdout.strip().splitlines()[-1])
    assert import_elapsed_s < max_import_s, (
        f"sterile import of {module_name} took {import_elapsed_s:.2f}s (>= {max_import_s:.1f}s)"
    )


def test_synthetic_command_importing_smartscript_depot_fails_sterile_check(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "synthetic_cmd_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "bad_cmd.py").write_text("import smartscript_depot\n", encoding="utf-8")

    proc = _run_sterile_import(["synthetic_cmd_pkg.bad_cmd"], extra_pythonpath=tmp_path)
    assert proc.returncode != 0
    assert "smartscript_depot" in proc.stderr
