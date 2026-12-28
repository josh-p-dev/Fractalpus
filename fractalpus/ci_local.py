"""Local Fast Gate runner mirroring .github/workflows/ci.yml.

Pure Python 3.10+ stdlib, ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from fractalpus.incremental_ci import (
    PACKAGING_HYGIENE_TEST,
    PRE_PR_FAST_INVARIANT_TESTS,
    discover_changed_files,
    is_full_suite_env_enabled,
    normalize_repo_path,
    select_pre_pr_impacted_tests,
    should_run_packaging_hygiene,
)

RECEIPT_SCHEMA_VERSION = "2.0"
SUPPORTED_RECEIPT_SCHEMA_VERSIONS = ("1.0", "2.0")
PRE_PR_RECEIPTS_RELDIR = Path(".ops") / "pre_pr_receipts"
PRE_PR_RECEIPT_SCHEMA_VERSION = "1.0"
_HEX_CHARS = frozenset("0123456789abcdef")

PCP_REGRESSION_TESTS = (
    "tests/test_config_validation.py",
    "tests/test_fractalpus_config_and_cli.py",
)


def _filter_existing_targets(repo_root: Path, targets: list[str]) -> list[str]:
    """Filter pytest targets to paths that exist under repo_root, preserving order."""
    existing: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        if not isinstance(raw, str):
            continue
        target = raw.strip()
        if not target or target in seen:
            continue
        if (repo_root / target).exists():
            seen.add(target)
            existing.append(target)
    return existing


def parse_ci_workflow(ci_yml_path: Path) -> dict[str, Any]:
    """Parse .github/workflows/ci.yml (read-only) for fast-gate metadata."""
    if not ci_yml_path.is_file():
        return {"exists": False, "jobs": [], "default_pytest_targets": ["tests"]}

    text = ci_yml_path.read_text(encoding="utf-8", errors="replace")
    jobs: list[str] = []
    in_jobs = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "jobs:":
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith(" "):
            break
        if in_jobs and line.startswith("  ") and not line.startswith("    ") and stripped.endswith(":"):
            jobs.append(stripped[:-1])

    return {
        "exists": True,
        "jobs": jobs,
        "default_pytest_targets": ["tests"],
    }


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def resolve_base_ref(repo_root: Path, requested_base: str | None = None) -> str:
    """Resolve base git ref with clean fallback if requested base or origin/main is absent."""
    candidates: list[str] = []
    if requested_base and requested_base.strip():
        candidates.append(requested_base.strip())
    for fallback in ("origin/main", "main", "HEAD~1", "HEAD"):
        if fallback not in candidates:
            candidates.append(fallback)
    for ref in candidates:
        if _git_ref_exists(repo_root, ref):
            return ref
    return candidates[0]


def _is_valid_sha40(sha: str) -> bool:
    return len(sha) == 40 and all(c in _HEX_CHARS for c in sha)


def resolve_head_sha(repo_root: Path) -> str | None:
    """Resolve current HEAD commit SHA as a 40-char lowercase hex string, or None."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip().lower()
    return sha if _is_valid_sha40(sha) else None


def write_pre_pr_receipt(
    repo_root: Path,
    head_sha: str,
    *,
    all_passed: bool,
    base_ref: str = "origin/main",
    source: str = "ci-local",
    checks: list[dict[str, Any]] | None = None,
    selected_tests: list[str] | None = None,
    timestamp_utc: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> Path:
    """Atomically write a SHA-bound pre-PR receipt JSON under .ops/pre_pr_receipts/."""
    sha = str(head_sha).strip().lower()
    if not _is_valid_sha40(sha):
        raise ValueError(f"Invalid 40-char hex head_sha: {head_sha!r}")

    target = Path(repo_root) / PRE_PR_RECEIPTS_RELDIR / f"{sha}.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    ts = (
        timestamp_utc
        if timestamp_utc is not None
        else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    payload: dict[str, Any] = {
        "schema_version": PRE_PR_RECEIPT_SCHEMA_VERSION,
        "head_sha": sha,
        "timestamp_utc": ts,
        "all_passed": bool(all_passed),
        "base_ref": base_ref,
        "source": source,
        "selected_tests": list(selected_tests or []),
        "checks": list(checks or []),
    }
    if isinstance(extra_fields, dict):
        for key, value in extra_fields.items():
            if key not in ("schema_version", "head_sha", "timestamp_utc", "all_passed"):
                payload[key] = value

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def verify_pre_pr_receipt(repo_root: Path, head_sha: str | None = None) -> dict[str, Any]:
    """Verify that a valid, passing, timestamped SHA-bound pre-PR receipt exists."""
    root = Path(repo_root)
    sha = resolve_head_sha(root) if head_sha is None else str(head_sha).strip().lower()
    if not sha or not _is_valid_sha40(sha):
        return {
            "valid": False,
            "head_sha": None,
            "receipt_path": None,
            "reason": "invalid_or_missing_head_sha",
            "receipt": None,
        }

    receipt_path = root / PRE_PR_RECEIPTS_RELDIR / f"{sha}.json"
    if not receipt_path.is_file():
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "receipt_missing",
            "receipt": None,
        }

    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "invalid_receipt_json",
            "receipt": None,
        }

    if not isinstance(data, dict):
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "invalid_receipt_json",
            "receipt": None,
        }

    if str(data.get("head_sha") or "").strip().lower() != sha:
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "head_sha_mismatch",
            "receipt": data,
        }

    if data.get("all_passed") is not True:
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "receipt_not_passed",
            "receipt": data,
        }

    ts = data.get("timestamp_utc") if data.get("timestamp_utc") is not None else data.get("timestamp")
    if not isinstance(ts, str) or not ts.strip():
        return {
            "valid": False,
            "head_sha": sha,
            "receipt_path": str(receipt_path),
            "reason": "missing_timestamp",
            "receipt": data,
        }

    return {
        "valid": True,
        "head_sha": sha,
        "receipt_path": str(receipt_path),
        "reason": "ok",
        "receipt": data,
    }


def _is_ops_runtime_path(path_str: str) -> bool:
    """Return True if path_str is under `.ops/` runtime state."""
    norm = normalize_repo_path(path_str)
    return norm == ".ops" or norm.startswith(".ops/")


def collect_changed_files(repo_root: Path, base_ref: str) -> list[str]:
    """Collect changed files from base...HEAD, staged, working-tree modified, and untracked.

    Excludes `.ops/` runtime artifacts so untracked/ephemeral `.ops/` files never trigger
    spurious security/risk escalations.
    """
    return [
        path
        for path in discover_changed_files(repo_root, base_ref=base_ref)
        if not _is_ops_runtime_path(path)
    ]


_DEFAULT_PYTEST_CMDS = frozenset(
    {
        "pytest",
        "pytest -q",
        "python -m pytest",
        "python -m pytest -q",
        "python -b -m pytest",
        "python -b -m pytest -q",
        "python3 -m pytest",
        "python3 -m pytest -q",
        "python3 -b -m pytest",
        "python3 -b -m pytest -q",
    }
)

_PYTHON_REPO_MARKERS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "Pipfile",
    "poetry.lock",
    "tox.ini",
    "pytest.ini",
)


def _has_ci_router(repo_root: Path) -> bool:
    """Return True when the repository ships Fractalpus's scripts/ci_router.py."""
    return (repo_root / "scripts" / "ci_router.py").is_file()


def _load_ops_fractalpus_config(repo_root: Path) -> dict[str, Any]:
    """Load <repo_root>/.ops/fractalpus.json as a dict, or return {} if absent/invalid."""
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_python_repo(repo_root: Path) -> bool:
    """Heuristically detect whether repo_root contains a Python project."""
    for marker in _PYTHON_REPO_MARKERS:
        if (repo_root / marker).is_file():
            return True
    for subdir in (repo_root, repo_root / "src", repo_root / "tests"):
        try:
            if subdir.is_dir() and any(p.is_file() and p.suffix == ".py" for p in subdir.iterdir()):
                return True
        except OSError:
            continue
    return False


def _is_default_pytest_cmd(cmd: Any) -> bool:
    """Return True if cmd matches Fractalpus's default pytest command string."""
    if isinstance(cmd, (list, tuple)):
        text = " ".join(str(part).strip() for part in cmd if str(part).strip())
    elif isinstance(cmd, str):
        text = cmd
    else:
        return False
    normalized = " ".join(text.strip().lower().split())
    return normalized in _DEFAULT_PYTEST_CMDS


def _coerce_verify_step(raw: Any, default_name: str) -> dict[str, Any] | None:
    """Normalize a single verification command entry from .ops/fractalpus.json."""
    name = default_name
    cmd_val: Any = raw
    if isinstance(raw, dict):
        raw_name = raw.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
        cmd_val = raw.get("command") if "command" in raw else raw.get("cmd")
    if isinstance(cmd_val, str) and cmd_val.strip():
        cmd_str = cmd_val.strip()
        return {"name": name, "command": [cmd_str], "shell": True}
    if isinstance(cmd_val, (list, tuple)) and cmd_val:
        argv = [str(part).strip() for part in cmd_val if isinstance(part, str) and part.strip()]
        if argv:
            return {"name": name, "command": argv, "shell": False}
    return None


def _coerce_verify_steps(raw: Any, prefix: str) -> list[dict[str, Any]]:
    """Expand a string, argv-list, dict, or list of commands into step dicts."""
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        step = _coerce_verify_step(raw, prefix)
        return [step] if step is not None else []
    if isinstance(raw, (list, tuple)):
        if raw and all(isinstance(x, str) for x in raw):
            if prefix == "fast_gates":
                steps: list[dict[str, Any]] = []
                for idx, entry in enumerate(raw, start=1):
                    step = _coerce_verify_step(entry, f"{prefix}_{idx}")
                    if step is not None:
                        steps.append(step)
                return steps
            step = _coerce_verify_step(raw, prefix)
            return [step] if step is not None else []
        steps = []
        for idx, entry in enumerate(raw, start=1):
            step = _coerce_verify_step(entry, f"{prefix}_{idx}")
            if step is not None:
                steps.append(step)
        return steps
    return []


def resolve_external_repo_verify_steps(repo_root: Path) -> list[dict[str, Any]]:
    """Resolve repo-configured verification steps from .ops/fractalpus.json for external repos.

    Priority order:
      1. ``stack_profile.commands.verify``
      2. ``commands.verify``
      3. ``fast_gates``
      4. ``merge_train.default_test_cmd`` (skipped when it is the default pytest command on a non-Python repo)
    """
    cfg = _load_ops_fractalpus_config(repo_root)
    if not cfg:
        return []

    stack_profile = cfg.get("stack_profile")
    if isinstance(stack_profile, dict):
        sp_cmds = stack_profile.get("commands")
        if isinstance(sp_cmds, dict) and sp_cmds.get("verify"):
            steps = _coerce_verify_steps(sp_cmds.get("verify"), "stack_verify")
            if steps:
                return steps

    top_cmds = cfg.get("commands")
    if isinstance(top_cmds, dict) and top_cmds.get("verify"):
        steps = _coerce_verify_steps(top_cmds.get("verify"), "verify")
        if steps:
            return steps

    fast_gates = cfg.get("fast_gates")
    if fast_gates:
        steps = _coerce_verify_steps(fast_gates, "fast_gates")
        if steps:
            return steps

    merge_train = cfg.get("merge_train")
    if isinstance(merge_train, dict):
        default_test_cmd = merge_train.get("default_test_cmd")
        if default_test_cmd:
            if _is_default_pytest_cmd(default_test_cmd) and not _is_python_repo(repo_root):
                return []
            steps = _coerce_verify_steps(default_test_cmd, "merge_train_verify")
            if steps:
                return steps

    return []


def _load_ci_router(repo_root: Path) -> Any:
    router_path = repo_root / "scripts" / "ci_router.py"
    spec = importlib.util.spec_from_file_location("fractalpus_ci_router", router_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load ci_router from {router_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_pcp_level_file(path_str: str) -> bool:
    norm = normalize_repo_path(path_str)
    return norm.startswith("pcp/levels/") and norm.endswith(".md")


def select_tests_with_pcp_rule(
    repo_root: Path,
    changed_files: list[str],
    force_all: bool = False,
) -> dict[str, Any]:
    """Select impacted pytest targets using ci_router + PCP regression rule."""
    env_full, env_reason = is_full_suite_env_enabled()
    if force_all or env_full:
        reason = (
            f"Full suite forced by {env_reason}."
            if env_full
            else "--all specified; running full tests suite."
        )
        return {
            "full_matrix_required": True,
            "reason": reason,
            "changed_files": changed_files,
            "pytest_targets": ["tests"],
            "kill_switch_active": True,
            "fail_closed_reason": env_reason if env_full else "force_all",
        }

    if not _has_ci_router(repo_root):
        return {
            "full_matrix_required": False,
            "reason": "External repository without scripts/ci_router.py; skipping Fractalpus ci_router.",
            "changed_files": changed_files,
            "pytest_targets": [],
            "external_repo": True,
            "mode": "external_repo_no_ci_router",
        }

    ci_router = _load_ci_router(repo_root)
    selection = ci_router.select_impacted_tests(repo_root, changed_files)
    targets: list[str] = list(selection.get("pytest_targets") or ["tests"])

    if any(_is_pcp_level_file(f) for f in changed_files) and targets != ["tests"]:
        target_set = set(targets)
        for pcp_test in PCP_REGRESSION_TESTS:
            if (repo_root / pcp_test).exists():
                target_set.add(pcp_test)
        targets = sorted(target_set)

    if targets != ["tests"]:
        existing_targets = _filter_existing_targets(repo_root, targets)
        targets = existing_targets or ["tests"]
    selection["pytest_targets"] = targets

    return selection


def has_xdist() -> bool:
    """Return True if pytest-xdist (xdist) is installed."""
    return importlib.util.find_spec("xdist") is not None


def compute_dynamic_pytest_workers(repo_root: Path) -> int:
    """Compute dynamic pytest-xdist worker count from host CPU and active git worktrees.

    Respects explicit ``FRACTALPUS_PYTEST_WORKERS`` when set to a valid positive integer.
    Otherwise divides ``os.cpu_count() or 4`` by active git worktree count (floor 2) with
    zero invented hard caps.
    """
    env_raw = os.environ.get("FRACTALPUS_PYTEST_WORKERS", "").strip()
    if env_raw:
        try:
            parsed = int(env_raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass

    active_worktree_count = 1
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        if proc.returncode == 0:
            count = sum(
                1
                for line in (proc.stdout or "").splitlines()
                if line.startswith("worktree ")
            )
            if count >= 1:
                active_worktree_count = count
    except (OSError, subprocess.TimeoutExpired):
        active_worktree_count = 1

    cpu_count = os.cpu_count() or 4
    return max(2, cpu_count // max(1, active_worktree_count))


def build_fast_gate_steps(
    repo_root: Path,
    pytest_targets: list[str],
    *,
    base_ref: str = "origin/main",
) -> list[dict[str, Any]]:
    """Build the 8-step Fast gate command sequence."""
    py = sys.executable
    targets = _filter_existing_targets(repo_root, pytest_targets) or ["tests"]
    use_xdist = has_xdist() and (
        len(targets) > 4 or any((repo_root / t).is_dir() for t in targets)
    )
    if use_xdist:
        workers = compute_dynamic_pytest_workers(repo_root)
        pytest_cmd = [py, "-m", "pytest", "-n", str(workers), "--dist", "loadfile", "-q", *targets]
    else:
        pytest_cmd = [py, "-m", "pytest", "-q", *targets]

    return [
        {"name": "public_hygiene", "command": [py, "-I", "scripts/check_public_hygiene.py"]},
        {"name": "org_bus_self_test", "command": [py, "-I", "scripts/org_bus.py", "--self-test"]},
        {"name": "gh_board_self_test", "command": [py, "-I", "scripts/gh_board.py", "--self-test"]},
        {
            "name": "guard_universal_safety_self_test",
            "command": [py, "-I", "hooks/guard_universal_safety.py", "--self-test"],
        },
        {
            "name": "borax_stub_audit",
            "command": [py, "-I", "scripts/borax_stub_audit.py", "--strict", "--fail-on-p0"],
        },
        {
            "name": "organ_wiring_gate",
            "command": [
                py,
                "-B",
                "scripts/check_organ_wiring.py",
                "--repo-root",
                str(repo_root),
                "--diff-base",
                base_ref,
                "--strict",
                "--json",
                "--no-ledger",
            ],
        },
        {
            "name": "null_work_probe",
            "command": [
                py,
                "-B",
                "-m",
                "fractalpus.epistemic.null_work_probe",
                "--strict",
                "--json",
            ],
        },
        {"name": "pytest", "command": pytest_cmd},
    ]


def _merge_invariant_and_targets(repo_root: Path, pytest_targets: list[str]) -> list[str]:
    cleaned = [t for t in pytest_targets if isinstance(t, str) and t.strip()]
    if "tests" in cleaned:
        return ["tests"]
    merged: list[str] = []
    seen: set[str] = set()
    for inv in PRE_PR_FAST_INVARIANT_TESTS:
        if inv not in seen and (repo_root / inv).is_file():
            seen.add(inv)
            merged.append(inv)
    for target in cleaned:
        if target not in seen and (repo_root / target).exists():
            seen.add(target)
            merged.append(target)
    return merged or ["tests"]


def build_pre_pr_parity_steps(
    repo_root: Path,
    pytest_targets: list[str],
    *,
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    full_audit: bool = False,
) -> list[dict[str, Any]]:
    """Build the pre-PR gate command sequence.

    By default (``full_audit=False``) runs only the 4 fast diff-scoped security/quality
    gates concurrently (``oss_shield``, ``immutable_rails``, ``tdd_slop_guard``,
    ``organ_wiring_gate``) plus scoped ``pytest`` (<15s typical).

    When ``full_audit=True`` (``--full-audit``), includes the 5 heavy whole-repo/self-test
    gates (``public_hygiene``, ``borax_stub_audit``, ``anti_theater_guard``,
    ``guard_universal_safety_self_test``, ``null_work_probe``) for nightly/release runs.
    """
    py = sys.executable
    targets = _merge_invariant_and_targets(repo_root, pytest_targets)
    use_xdist = has_xdist() and (
        len(targets) > 4 or any((repo_root / t).is_dir() for t in targets)
    )
    if use_xdist:
        workers = compute_dynamic_pytest_workers(repo_root)
        pytest_cmd = [py, "-B", "-m", "pytest", "-n", str(workers), "--dist", "worksteal", "-q", *targets]
    else:
        pytest_cmd = [py, "-B", "-m", "pytest", "-q", *targets]

    oss_shield_step: dict[str, Any] = {
        "name": "oss_shield",
        "command": [
            py,
            "-B",
            "scripts/oss_shield_check.py",
            "--base",
            base_ref,
            "--head",
            head_ref,
            "--json",
            "--repo",
            str(repo_root),
        ],
    }
    immutable_rails_step: dict[str, Any] = {
        "name": "immutable_rails",
        "command": [
            py,
            "-B",
            "-m",
            "fractalpus.rsi.immutable_rails",
            "--repo-root",
            str(repo_root),
            "--git-diff",
            f"{base_ref}...{head_ref}",
            "--mode",
            "all-pr",
            "--json",
        ],
    }
    tdd_slop_guard_step: dict[str, Any] = {
        "name": "tdd_slop_guard",
        "command": [
            py,
            "-B",
            "-m",
            "fractalpus.anti_sandbag_auditor",
            "--tdd-slop-guard",
            "--strict",
            "--json",
            "--diff-base",
            base_ref,
        ],
    }
    organ_wiring_step: dict[str, Any] = {
        "name": "organ_wiring_gate",
        "command": [
            py,
            "-B",
            "scripts/check_organ_wiring.py",
            "--repo-root",
            str(repo_root),
            "--diff-base",
            base_ref,
            "--strict",
            "--json",
            "--no-ledger",
        ],
    }
    pytest_step: dict[str, Any] = {"name": "pytest", "command": pytest_cmd}

    if not full_audit:
        return [
            oss_shield_step,
            immutable_rails_step,
            tdd_slop_guard_step,
            organ_wiring_step,
            pytest_step,
        ]

    return [
        oss_shield_step,
        {
            "name": "public_hygiene",
            "command": [py, "-B", "scripts/check_public_hygiene.py", "--repo", str(repo_root)],
        },
        tdd_slop_guard_step,
        {
            "name": "borax_stub_audit",
            "command": [
                py,
                "-B",
                "scripts/borax_stub_audit.py",
                "--repo-root",
                str(repo_root),
                "--strict",
                "--json",
            ],
        },
        {
            "name": "anti_theater_guard",
            "command": [
                py,
                "-I",
                "-B",
                "scripts/anti_theater_guard.py",
                "--repo-root",
                str(repo_root),
                "--strict",
                "--skip-organ-wiring",
                "--format",
                "json",
            ],
            "env": {"PYTHONPATH": ""},
        },
        organ_wiring_step,
        immutable_rails_step,
        {
            "name": "guard_universal_safety_self_test",
            "command": [py, "-I", "hooks/guard_universal_safety.py", "--self-test"],
        },
        {
            "name": "immutable_rails_self_check",
            "command": [
                py,
                "-B",
                "-m",
                "fractalpus.rsi.immutable_rails",
                "--self-check",
                "--json",
            ],
        },
        {
            "name": "null_work_probe",
            "command": [
                py,
                "-B",
                "-m",
                "fractalpus.epistemic.null_work_probe",
                "--strict",
                "--json",
            ],
        },
        pytest_step,
    ]


def format_elegance_delta(delta: int) -> str:
    """Format an integer elegance score delta with explicit + sign when positive."""
    if delta > 0:
        return f"+{delta}"
    return str(delta)


def _extract_score_from_json(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("elegance_score"), (int, float)) and not isinstance(data.get("elegance_score"), bool):
        return int(data["elegance_score"])
    nested = data.get("elegance")
    if isinstance(nested, dict) and isinstance(nested.get("elegance_score"), (int, float)) and not isinstance(nested.get("elegance_score"), bool):
        return int(nested["elegance_score"])
    return None


def load_elegance_baseline(
    repo_root: Path,
    baseline: str,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Load baseline elegance score from a JSON file path or a git ref."""
    candidate = Path(baseline)
    if not candidate.is_absolute() and not candidate.is_file():
        repo_candidate = repo_root / baseline
        if repo_candidate.is_file():
            candidate = repo_candidate

    if candidate.is_file():
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "source": baseline,
                "kind": "json",
                "elegance_score": None,
                "error": f"failed to read baseline JSON: {exc}",
            }
        score = _extract_score_from_json(raw)
        if score is None:
            return {
                "source": baseline,
                "kind": "json",
                "elegance_score": None,
                "error": "baseline JSON missing numeric elegance_score",
            }
        return {"source": baseline, "kind": "json", "elegance_score": score}

    if not _git_ref_exists(repo_root, baseline):
        return {
            "source": baseline,
            "kind": "git_ref",
            "elegance_score": None,
            "error": f"baseline ref or file not found: {baseline}",
        }

    py_files = [
        normalize_repo_path(f)
        for f in (changed_files or [])
        if f.endswith(".py")
    ]
    if not py_files:
        return {"source": baseline, "kind": "git_ref", "elegance_score": 100, "files_checked": 0}

    from fractalpus.elegance_gate import _compute_score, analyze_file_elegance

    total_p1 = 0
    total_p2 = 0
    checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        for rel_path in py_files:
            proc = subprocess.run(
                ["git", "show", f"{baseline}:{rel_path}"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0:
                continue
            tmp_file = tmp_root / rel_path
            tmp_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file.write_text(proc.stdout, encoding="utf-8")
            report = analyze_file_elegance(tmp_file)
            total_p1 += int(report.get("p1_count", 0))
            total_p2 += int(report.get("p2_count", 0))
            checked += 1

    return {
        "source": baseline,
        "kind": "git_ref",
        "elegance_score": _compute_score(total_p1, total_p2),
        "p1_count": total_p1,
        "p2_count": total_p2,
        "files_checked": checked,
    }


def apply_elegance_baseline(
    elegance_summary: dict[str, Any],
    baseline_info: dict[str, Any],
) -> dict[str, Any]:
    """Attach baseline score and +/- delta fields to an elegance summary dict."""
    updated = dict(elegance_summary)
    updated["baseline_source"] = baseline_info.get("source", "")
    updated["baseline_kind"] = baseline_info.get("kind", "")
    base_score = baseline_info.get("elegance_score")
    if base_score is None:
        updated["baseline_score"] = None
        updated["delta"] = None
        updated["delta_str"] = "n/a"
        if baseline_info.get("error"):
            updated["baseline_error"] = baseline_info["error"]
        return updated

    current_score = int(updated.get("elegance_score", 100))
    delta = current_score - int(base_score)
    updated["baseline_score"] = int(base_score)
    updated["delta"] = delta
    updated["delta_str"] = format_elegance_delta(delta)
    return updated


def discover_changed_unit_tests(repo_root: Path, changed_files: list[str]) -> list[str]:
    """Return existing changed unit test files matching tests/**/test_*.py or tests/**/*_test.py."""
    seen: set[str] = set()
    targets: list[str] = []
    for raw in changed_files:
        norm = normalize_repo_path(raw)
        if norm in seen:
            continue
        name = norm.rsplit("/", 1)[-1]
        is_unit = norm.startswith("tests/") and (
            (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")
        )
        if is_unit and (repo_root / norm).is_file():
            seen.add(norm)
            targets.append(norm)
    return targets


def run_changed_unit_tests(
    repo_root: Path,
    changed_files: list[str],
    *,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    """Run each changed tests/test_*.py file in an isolated subprocess with timeout."""
    test_files = discover_changed_unit_tests(repo_root, changed_files)
    results: list[dict[str, Any]] = []
    passed = 0
    failed = 0
    timed_out = 0

    for test_file in test_files:
        cmd = [sys.executable, "-m", "pytest", "-q", test_file]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            elapsed = round(time.monotonic() - t0, 3)
            if proc.returncode == 0:
                status = "pass"
                passed += 1
            else:
                status = "fail"
                failed += 1
            results.append(
                {
                    "file": test_file,
                    "status": status,
                    "exit_code": proc.returncode,
                    "duration_seconds": elapsed,
                    "timed_out": False,
                }
            )
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 3)
            timed_out += 1
            results.append(
                {
                    "file": test_file,
                    "status": "timeout",
                    "exit_code": -1,
                    "duration_seconds": elapsed,
                    "timed_out": True,
                }
            )

    return {
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "timed_out": timed_out,
        "timeout_seconds": timeout_seconds,
        "ok": failed == 0 and timed_out == 0,
        "results": results,
    }


def format_run_tests_summary(run_tests: dict[str, Any]) -> str:
    """Format a concise one-line summary for --run-tests results."""
    total = run_tests.get("total", 0)
    if total == 0:
        status = "SKIP"
    elif run_tests.get("ok"):
        status = "PASS"
    else:
        status = "FAIL"
    return (
        f"Changed unit tests: {status} | total={total} | "
        f"passed={run_tests.get('passed', 0)} | failed={run_tests.get('failed', 0)} | "
        f"timed_out={run_tests.get('timed_out', 0)}"
    )


def load_receipt(path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate a saved schema_version=1.0 JSON receipt."""
    target = Path(path)
    if not target.is_file():
        return None, f"baseline receipt not found: {target}"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"failed to parse baseline receipt JSON: {exc}"
    if not isinstance(data, dict):
        return None, "baseline receipt JSON must be an object"
    schema_version = data.get("schema_version")
    if schema_version not in SUPPORTED_RECEIPT_SCHEMA_VERSIONS:
        return (
            None,
            f"unsupported baseline receipt schema_version: {schema_version!r} "
            f"(expected one of {SUPPORTED_RECEIPT_SCHEMA_VERSIONS!r})",
        )
    return data, None


def compare_receipts(
    baseline: dict[str, Any],
    current: dict[str, Any],
    *,
    baseline_source: str = "",
) -> dict[str, Any]:
    """Compare baseline and current schema_version=1.0 receipts for deltas and regressions."""
    regressions: list[str] = []
    improvements: list[str] = []
    base_status = baseline.get("status")
    curr_status = current.get("status")
    if (base_status == "pass" and curr_status == "fail") or (
        baseline.get("passed") is True and current.get("passed") is False
    ):
        regressions.append(f"status regressed: {base_status} -> {curr_status}")
    if (base_status == "fail" and curr_status == "pass") or (
        baseline.get("passed") is False and current.get("passed") is True
    ):
        improvements.append(f"status improved: {base_status} -> {curr_status}")

    step_deltas: list[dict[str, Any]] | None = None
    base_steps = baseline.get("steps")
    curr_steps = current.get("steps")
    if isinstance(base_steps, list) and isinstance(curr_steps, list):
        base_step_obj_map = {
            s.get("name"): s
            for s in base_steps
            if isinstance(s, dict) and s.get("name")
        }
        curr_step_obj_map = {
            s.get("name"): s
            for s in curr_steps
            if isinstance(s, dict) and s.get("name")
        }
        for s in curr_steps:
            if not isinstance(s, dict):
                continue
            name = s.get("name")
            curr_exit = s.get("exit_code")
            base_s = base_step_obj_map.get(name)
            base_exit = base_s.get("exit_code") if base_s is not None else None
            if name and base_exit == 0 and isinstance(curr_exit, int) and curr_exit != 0:
                regressions.append(f"step '{name}' regressed: exit 0 -> {curr_exit}")
            if (
                name
                and isinstance(base_exit, int)
                and not isinstance(base_exit, bool)
                and base_exit != 0
                and curr_exit == 0
                and not isinstance(curr_exit, bool)
            ):
                improvements.append(f"step '{name}' improved: exit {base_exit} -> 0")

        step_deltas = []
        for name in sorted(set(base_step_obj_map) | set(curr_step_obj_map)):
            base_s = base_step_obj_map.get(name)
            curr_s = curr_step_obj_map.get(name)
            base_exit = base_s.get("exit_code") if base_s is not None else None
            curr_exit = curr_s.get("exit_code") if curr_s is not None else None
            b_dur_raw = base_s.get("duration_seconds") if base_s is not None else None
            c_dur_raw = curr_s.get("duration_seconds") if curr_s is not None else None
            b_dur = (
                round(float(b_dur_raw), 3)
                if isinstance(b_dur_raw, (int, float)) and not isinstance(b_dur_raw, bool)
                else None
            )
            c_dur = (
                round(float(c_dur_raw), 3)
                if isinstance(c_dur_raw, (int, float)) and not isinstance(c_dur_raw, bool)
                else None
            )
            dur_delta = round(c_dur - b_dur, 3) if (b_dur is not None and c_dur is not None) else None
            if base_s is None:
                change = "added"
            elif curr_s is None:
                change = "removed"
            elif base_exit == 0 and isinstance(curr_exit, int) and not isinstance(curr_exit, bool) and curr_exit != 0:
                change = "regressed"
            elif isinstance(base_exit, int) and not isinstance(base_exit, bool) and base_exit != 0 and curr_exit == 0 and not isinstance(curr_exit, bool):
                change = "improved"
            else:
                change = "unchanged"
            step_deltas.append(
                {
                    "name": name,
                    "baseline_exit": base_exit,
                    "current_exit": curr_exit,
                    "baseline_duration": b_dur,
                    "current_duration": c_dur,
                    "duration_delta": dur_delta,
                    "change": change,
                }
            )

    comparison: dict[str, Any] = {
        "baseline_source": baseline_source,
        "baseline_status": base_status,
        "current_status": curr_status,
    }
    base_dur = baseline.get("total_duration_seconds")
    curr_dur = current.get("total_duration_seconds")
    if (
        isinstance(base_dur, (int, float))
        and not isinstance(base_dur, bool)
        and isinstance(curr_dur, (int, float))
        and not isinstance(curr_dur, bool)
    ):
        comparison["duration_seconds"] = {
            "baseline": round(float(base_dur), 3),
            "current": round(float(curr_dur), 3),
            "delta": round(float(curr_dur) - float(base_dur), 3),
        }
    if step_deltas is not None:
        comparison["step_deltas"] = step_deltas

    base_el = baseline.get("elegance") if isinstance(baseline.get("elegance"), dict) else None
    curr_el = current.get("elegance") if isinstance(current.get("elegance"), dict) else None
    if base_el is not None or curr_el is not None:
        if base_el is not None and curr_el is not None:
            base_score = int(base_el.get("elegance_score", 0))
            curr_score = int(curr_el.get("elegance_score", 0))
            score_delta = curr_score - base_score
            base_p1 = int(base_el.get("p1_count", 0))
            curr_p1 = int(curr_el.get("p1_count", 0))
            p1_delta = curr_p1 - base_p1
            base_p2 = int(base_el.get("p2_count", 0))
            curr_p2 = int(curr_el.get("p2_count", 0))
            p2_delta = curr_p2 - base_p2
            el_regressed = score_delta < 0 or p1_delta > 0
            if score_delta < 0:
                regressions.append(
                    f"elegance score regressed: {base_score} -> {curr_score} "
                    f"({format_elegance_delta(score_delta)})"
                )
            if p1_delta > 0:
                regressions.append(
                    f"elegance p1_count increased: {base_p1} -> {curr_p1} (+{p1_delta})"
                )
            comparison["elegance"] = {
                "baseline_score": base_score,
                "current_score": curr_score,
                "score_delta": score_delta,
                "p1_delta": p1_delta,
                "p2_delta": p2_delta,
                "regressed": el_regressed,
            }
        else:
            comparison["elegance"] = {
                "baseline_score": base_el.get("elegance_score") if base_el else None,
                "current_score": curr_el.get("elegance_score") if curr_el else None,
                "score_delta": None,
                "p1_delta": None,
                "p2_delta": None,
                "regressed": False,
            }

    base_rt = baseline.get("run_tests") if isinstance(baseline.get("run_tests"), dict) else None
    curr_rt = current.get("run_tests") if isinstance(current.get("run_tests"), dict) else None
    if base_rt is not None or curr_rt is not None:
        if base_rt is not None and curr_rt is not None:
            passed_delta = int(curr_rt.get("passed", 0)) - int(base_rt.get("passed", 0))
            base_failed = int(base_rt.get("failed", 0))
            curr_failed = int(curr_rt.get("failed", 0))
            failed_delta = curr_failed - base_failed
            base_to = int(base_rt.get("timed_out", 0))
            curr_to = int(curr_rt.get("timed_out", 0))
            timed_out_delta = curr_to - base_to
            rt_regressed = failed_delta > 0 or timed_out_delta > 0
            if failed_delta > 0:
                regressions.append(
                    f"run_tests failed increased: {base_failed} -> {curr_failed} (+{failed_delta})"
                )
            if timed_out_delta > 0:
                regressions.append(
                    f"run_tests timed_out increased: {base_to} -> {curr_to} (+{timed_out_delta})"
                )
            comparison["run_tests"] = {
                "passed_delta": passed_delta,
                "failed_delta": failed_delta,
                "timed_out_delta": timed_out_delta,
                "regressed": rt_regressed,
            }
        else:
            comparison["run_tests"] = {
                "passed_delta": None,
                "failed_delta": None,
                "timed_out_delta": None,
                "regressed": False,
            }

    comparison["regressed"] = bool(regressions)
    comparison["regressions"] = regressions
    comparison["improvements"] = improvements
    return comparison


def apply_receipt_comparison(
    receipt: dict[str, Any],
    baseline_path: str | Path,
) -> tuple[dict[str, Any], bool]:
    """Attach comparison dict to receipt. Returns (receipt, ok) where ok=False on error/regression."""
    source = str(baseline_path)
    baseline, error = load_receipt(baseline_path)
    if error is not None or baseline is None:
        receipt["comparison"] = {
            "baseline_source": source,
            "error": error or "unknown error",
            "regressed": False,
            "regressions": [],
        }
        return receipt, False
    comp = compare_receipts(baseline, receipt, baseline_source=source)
    receipt["comparison"] = comp
    return receipt, not comp["regressed"]


def format_comparison_summary(comparison: dict[str, Any]) -> str:
    """Format a concise human-readable summary of a receipt comparison."""
    if comparison.get("error"):
        return f"Receipt comparison: ERROR | {comparison['error']}"
    status = "REGRESSED" if comparison.get("regressed") else "OK"
    parts = [f"Receipt comparison: {status}"]
    el = comparison.get("elegance")
    if isinstance(el, dict) and el.get("score_delta") is not None:
        parts.append(
            f"elegance_score={format_elegance_delta(el['score_delta'])} "
            f"p1={format_elegance_delta(el['p1_delta'])} "
            f"p2={format_elegance_delta(el['p2_delta'])}"
        )
    rt = comparison.get("run_tests")
    if isinstance(rt, dict) and rt.get("passed_delta") is not None:
        parts.append(
            f"tests_passed={format_elegance_delta(rt['passed_delta'])} "
            f"tests_failed={format_elegance_delta(rt['failed_delta'])} "
            f"tests_timed_out={format_elegance_delta(rt['timed_out_delta'])}"
        )
    lines = [" | ".join(parts)]
    for item in comparison.get("regressions") or []:
        lines.append(f"  - REGRESSION: {item}")
    return "\n".join(lines)


def format_comparison_markdown(comparison: dict[str, Any]) -> str:
    """Format a deterministic Markdown summary table for a receipt comparison."""
    if comparison.get("error"):
        return f"### CI-Local Receipt Comparison\n\n**Status:** ERROR — {comparison['error']}\n"

    base_status = comparison.get("baseline_status")
    curr_status = comparison.get("current_status")
    if comparison.get("regressed"):
        status_label = "REGRESSED"
    elif comparison.get("improvements"):
        status_label = "IMPROVED"
    else:
        status_label = "OK"

    lines = [
        "### CI-Local Receipt Comparison",
        "",
        "| Metric | Baseline | Current | Delta | Status |",
        "| --- | --- | --- | --- | --- |",
        f"| Overall status | {base_status} | {curr_status} | - | {status_label} |",
    ]

    dur = comparison.get("duration_seconds")
    if isinstance(dur, dict):
        b = float(dur["baseline"])
        c = float(dur["current"])
        d = float(dur["delta"])
        dur_status = "slower" if d > 0 else ("faster" if d < 0 else "unchanged")
        lines.append(f"| Total duration (s) | {b:.3f} | {c:.3f} | {d:+.3f} | {dur_status} |")

    el = comparison.get("elegance")
    if isinstance(el, dict) and el.get("score_delta") is not None:
        sd = int(el["score_delta"])
        el_status = "regressed" if el.get("regressed") else ("improved" if sd > 0 else "unchanged")
        lines.append(
            f"| Elegance score | {el.get('baseline_score')} | {el.get('current_score')} | "
            f"{format_elegance_delta(sd)} | {el_status} |"
        )

    rt = comparison.get("run_tests")
    if isinstance(rt, dict) and rt.get("passed_delta") is not None:
        pd = int(rt["passed_delta"])
        fd = int(rt.get("failed_delta", 0))
        pd_status = "improved" if pd > 0 else ("regressed" if pd < 0 else "unchanged")
        fd_status = "regressed" if fd > 0 else ("improved" if fd < 0 else "unchanged")
        lines.append(f"| Tests passed | - | - | {format_elegance_delta(pd)} | {pd_status} |")
        lines.append(f"| Tests failed | - | - | {format_elegance_delta(fd)} | {fd_status} |")

    step_deltas = comparison.get("step_deltas") or []
    if step_deltas:
        lines.extend(
            [
                "",
                "#### Step Deltas",
                "",
                "| Step | Baseline Exit | Current Exit | Duration Delta (s) | Change |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for sd_row in step_deltas:
            b_exit = "-" if sd_row.get("baseline_exit") is None else str(sd_row["baseline_exit"])
            c_exit = "-" if sd_row.get("current_exit") is None else str(sd_row["current_exit"])
            dd = sd_row.get("duration_delta")
            dd_str = "-" if dd is None else f"{float(dd):+.3f}"
            lines.append(
                f"| {sd_row.get('name')} | {b_exit} | {c_exit} | {dd_str} | {sd_row.get('change')} |"
            )

    regressions = comparison.get("regressions") or []
    if regressions:
        lines.extend(["", "#### Regressions", ""])
        for item in regressions:
            lines.append(f"- {item}")

    improvements = comparison.get("improvements") or []
    if improvements:
        lines.extend(["", "#### Improvements", ""])
        for item in improvements:
            lines.append(f"- {item}")

    return "\n".join(lines) + "\n"


def _test_file_depends_on_changed(
    repo_root: Path,
    test_rel: str,
    changed_files: list[str],
) -> bool:
    """Return True if ``test_rel`` directly references any changed file or module stem."""
    test_path = repo_root / test_rel
    if not test_path.is_file():
        return False
    try:
        source = test_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for raw in changed_files:
        norm = normalize_repo_path(str(raw))
        if not norm or norm == test_rel:
            continue
        if norm in source:
            return True
        if norm.endswith(".py"):
            stem = Path(norm).stem
            if stem and stem != "__init__" and stem in source:
                return True
    return False


def _check_changed_paths_hygiene(
    repo_root: Path,
    changed_files: list[str],
) -> list[dict[str, Any]]:
    """Run fast O(len(changed_files)) public-hygiene checks on existing changed paths and staged index."""
    existing_changed = [
        norm
        for raw in changed_files
        if (norm := normalize_repo_path(str(raw), strip_whitespace=False)) and (repo_root / norm).exists()
    ]
    hygiene_path = repo_root / "scripts" / "check_public_hygiene.py"
    if not hygiene_path.is_file():
        return []
    spec = importlib.util.spec_from_file_location("_fractalpus_changed_hygiene", hygiene_path)
    if spec is None or spec.loader is None:
        return []
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    findings: list[dict[str, Any]] = []
    denylist_loader = getattr(mod, "_load_private_denylist", None)
    denylist_patterns = denylist_loader() if callable(denylist_loader) else []

    staged_index_paths: list[str] = []
    try:
        idx_proc = subprocess.run(
            ["git", "diff", "-z", "--no-renames", "--cached", "--name-only", "--diff-filter=ACMRT"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if idx_proc.returncode == 0:
            for item in (idx_proc.stdout or "").split("\0"):
                norm_item = normalize_repo_path(item, strip_whitespace=False)
                if norm_item:
                    staged_index_paths.append(norm_item)
    except OSError:
        staged_index_paths = []

    media_paths = sorted(set(existing_changed) | set(staged_index_paths))
    media_checker = getattr(mod, "check_media_privacy_gate", None)
    if media_paths and callable(media_checker):
        hits = media_checker(repo_root, media_paths, downstream=False)
        if isinstance(hits, list):
            findings.extend(hits)

    filename_denylist = getattr(mod, "_scan_filename_for_denylist", None)
    if callable(filename_denylist):
        for norm in media_paths:
            hits = filename_denylist(norm, denylist_patterns)
            if isinstance(hits, list):
                findings.extend(hits)

    if existing_changed:
        ui_checker = getattr(mod, "_check_web_cockpit_ui_bloat", None)
        is_binary = getattr(mod, "_is_known_binary_path", None)
        read_utf8 = getattr(mod, "_read_text_if_utf8", None)
        scan_text = getattr(mod, "scan_file_text", None)
        scan_jev = getattr(mod, "scan_jev_honesty_text", None)
        scan_denylist = getattr(mod, "_scan_text_for_denylist", None)

        for norm in existing_changed:
            if callable(ui_checker):
                hits = ui_checker(norm)
                if isinstance(hits, list):
                    findings.extend(hits)
            if _is_ops_runtime_path(norm):
                continue
            if callable(is_binary) and is_binary(norm):
                continue
            file_path = repo_root / norm
            if not file_path.is_file() or not callable(read_utf8):
                continue
            text = read_utf8(file_path)
            if text is None:
                continue
            if callable(scan_text):
                hits = scan_text(norm, text)
                if isinstance(hits, list):
                    findings.extend(hits)
            if callable(scan_jev):
                hits = scan_jev(norm, text)
                if isinstance(hits, list):
                    findings.extend(hits)
            if callable(scan_denylist):
                hits = scan_denylist(norm, text, denylist_patterns)
                if isinstance(hits, list):
                    findings.extend(hits)
    staged_denylist = getattr(mod, "_scan_staged_diff_for_denylist", None)
    if callable(staged_denylist):
        hits = staged_denylist(repo_root, denylist_patterns)
        if isinstance(hits, list):
            findings.extend(hits)
    return findings


def _execute_step(repo_root: Path, step: dict[str, Any]) -> dict[str, Any]:
    """Execute a single gate step subprocess and return its structured result dict."""
    cmd: list[str] = step["command"]
    use_shell = bool(step.get("shell", False))
    run_target: str | list[str] = cmd[0] if (use_shell and len(cmd) == 1) else cmd
    t0 = time.monotonic()
    step_env = step.get("env")
    if isinstance(step_env, dict) and step_env:
        proc = subprocess.run(
            run_target,
            cwd=str(repo_root),
            env={**os.environ, **step_env},
            shell=use_shell,
            check=False,
        )
    else:
        proc = subprocess.run(
            run_target,
            cwd=str(repo_root),
            shell=use_shell,
            check=False,
        )
    elapsed = round(time.monotonic() - t0, 3)
    return {
        "name": step["name"],
        "command": cmd,
        "exit_code": proc.returncode,
        "passed": proc.returncode == 0,
        "duration_seconds": elapsed,
        "dry_run": False,
    }


def run_fast_gate(
    repo_root: Path,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    force_all: bool = False,
    *,
    elegance: bool = False,
    elegance_strict: bool = False,
    baseline: str | None = None,
    run_tests: bool = False,
    test_timeout: float = 60.0,
    pre_pr_parity: bool = False,
    write_pre_pr_receipt_flag: bool | None = None,
    full_audit: bool = False,
) -> dict[str, Any]:
    """Run (or dry-run) the local Fast gate sequence and return a structured receipt."""
    workflow_meta = parse_ci_workflow(repo_root / ".github" / "workflows" / "ci.yml")
    resolved_base = resolve_base_ref(repo_root, base_ref)
    changed_files = collect_changed_files(repo_root, resolved_base)
    should_write_receipt = (
        bool(pre_pr_parity)
        if write_pre_pr_receipt_flag is None
        else bool(write_pre_pr_receipt_flag)
    )
    external_mode: str | None = None
    external_advisory = False
    if not _has_ci_router(repo_root):
        external_steps = resolve_external_repo_verify_steps(repo_root)
        if external_steps:
            external_mode = "external_repo_configured_verify"
            selection = {
                "full_matrix_required": False,
                "reason": "External repository without scripts/ci_router.py; running repo-configured verification commands from .ops/fractalpus.json.",
                "changed_files": changed_files,
                "pytest_targets": [],
                "external_repo": True,
                "mode": external_mode,
            }
            pytest_targets = []
            steps = external_steps
        else:
            external_mode = "external_repo_no_ci_router"
            external_advisory = True
            selection = {
                "full_matrix_required": False,
                "reason": "External repository without scripts/ci_router.py and no custom verification command configured; emitting advisory_external_repo receipt.",
                "changed_files": changed_files,
                "pytest_targets": [],
                "external_repo": True,
                "mode": external_mode,
            }
            pytest_targets = []
            steps = []
    elif pre_pr_parity:
        if not force_all and not changed_files:
            selection = select_pre_pr_impacted_tests(repo_root, base_ref=resolved_base)
            pytest_targets = _merge_invariant_and_targets(
                repo_root,
                list(selection.get("selected_tests") or []),
            )
        else:
            selection = select_tests_with_pcp_rule(repo_root, changed_files, force_all=force_all)
            raw_targets = list(selection.get("pytest_targets") or ["tests"])
            if not force_all and (
                selection.get("full_matrix_required")
                or selection.get("fallback_full_suite")
                or raw_targets == ["tests"]
            ):
                # Rev-30 Anti-TDD-Theater: keep local pre-PR parity focused on
                # fast invariants + changed unit tests unless --all is passed.
                raw_targets = discover_changed_unit_tests(repo_root, changed_files)
            pytest_targets = _merge_invariant_and_targets(
                repo_root,
                raw_targets,
            )
        if not force_all:
            keep_packaging = should_run_packaging_hygiene(
                changed_files
            ) or _test_file_depends_on_changed(
                repo_root, PACKAGING_HYGIENE_TEST, changed_files
            )
            if not keep_packaging:
                pytest_targets = [t for t in pytest_targets if t != PACKAGING_HYGIENE_TEST]
            elif (
                (repo_root / PACKAGING_HYGIENE_TEST).is_file()
                and PACKAGING_HYGIENE_TEST not in pytest_targets
                and "tests" not in pytest_targets
            ):
                pytest_targets.append(PACKAGING_HYGIENE_TEST)
        steps = build_pre_pr_parity_steps(
            repo_root,
            pytest_targets,
            base_ref=resolved_base,
            head_ref="HEAD",
            full_audit=full_audit,
        )
    else:
        selection = select_tests_with_pcp_rule(repo_root, changed_files, force_all=force_all)
        pytest_targets = list(selection.get("pytest_targets") or ["tests"])
        steps = build_fast_gate_steps(repo_root, pytest_targets, base_ref=resolved_base)

    total_start = time.monotonic()
    step_results: list[dict[str, Any]] = []
    all_passed = True
    probe_failed = False

    if dry_run:
        for step in steps:
            step_results.append(
                {
                    "name": step["name"],
                    "command": step["command"],
                    "exit_code": 0,
                    "passed": True,
                    "duration_seconds": 0.0,
                    "dry_run": True,
                }
            )
    elif pre_pr_parity and not external_mode:
        t_hyg = time.monotonic()
        raw_changed_for_hygiene = list(changed_files)
        for discovered_path in discover_changed_files(repo_root, base_ref=resolved_base):
            norm_path = normalize_repo_path(discovered_path, strip_whitespace=False)
            if norm_path and norm_path not in raw_changed_for_hygiene:
                raw_changed_for_hygiene.append(norm_path)
        hygiene_findings = _check_changed_paths_hygiene(repo_root, raw_changed_for_hygiene)
        if hygiene_findings:
            step_results.append(
                {
                    "name": "changed_path_hygiene",
                    "command": ["_check_changed_paths_hygiene", *raw_changed_for_hygiene],
                    "exit_code": 1,
                    "passed": False,
                    "duration_seconds": round(time.monotonic() - t_hyg, 3),
                    "dry_run": False,
                    "findings": hygiene_findings,
                }
            )
            all_passed = False
            probe_failed = True
        static_steps = [s for s in steps if s["name"] != "pytest"]
        pytest_steps = [s for s in steps if s["name"] == "pytest"]
        if not probe_failed and static_steps:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(static_steps)
            ) as executor:
                futures = [
                    executor.submit(_execute_step, repo_root, step)
                    for step in static_steps
                ]
                static_results = [fut.result() for fut in futures]
            step_results.extend(static_results)
            if any(not res["passed"] for res in static_results):
                all_passed = False
                probe_failed = True
        if not probe_failed:
            for step in pytest_steps:
                res = _execute_step(repo_root, step)
                if not res["passed"]:
                    all_passed = False
                step_results.append(res)
    else:
        for step in steps:
            res = _execute_step(repo_root, step)
            if not res["passed"]:
                all_passed = False
            step_results.append(res)
            if step["name"] == "null_work_probe" and not res["passed"]:
                probe_failed = True
                break
            if pre_pr_parity and step["name"] != "pytest" and not res["passed"]:
                probe_failed = True
                break

    elegance_summary: dict[str, Any] | None = None
    if not probe_failed and (elegance or elegance_strict):
        cmd = [sys.executable, "-m", "fractalpus.elegance_gate"]
        if elegance_strict:
            cmd.append("--strict")
        if dry_run:
            step_results.append(
                {
                    "name": "elegance_gate",
                    "command": cmd,
                    "exit_code": 0,
                    "passed": True,
                    "duration_seconds": 0.0,
                    "dry_run": True,
                }
            )
        else:
            from fractalpus.elegance_gate import audit_changed_elegance

            t0 = time.monotonic()
            audit = audit_changed_elegance(repo_root, strict=elegance_strict)
            elapsed = round(time.monotonic() - t0, 3)
            ok = bool(audit.get("ok", True))
            exit_code = 0 if ok else 1
            if not ok:
                all_passed = False
            elegance_summary = {
                "elegance_score": audit.get("elegance_score", 100),
                "p1_count": audit.get("p1_count", 0),
                "p2_count": audit.get("p2_count", 0),
                "files_checked": len(audit.get("files", [])),
                "strict": elegance_strict,
                "ok": ok,
            }
            if baseline:
                baseline_info = load_elegance_baseline(repo_root, baseline, changed_files)
                elegance_summary = apply_elegance_baseline(elegance_summary, baseline_info)
            step_results.append(
                {
                    "name": "elegance_gate",
                    "command": cmd,
                    "exit_code": exit_code,
                    "passed": exit_code == 0,
                    "duration_seconds": elapsed,
                    "dry_run": False,
                }
            )

    run_tests_summary: dict[str, Any] | None = None
    if run_tests and not dry_run and not probe_failed:
        run_tests_summary = run_changed_unit_tests(
            repo_root,
            changed_files,
            timeout_seconds=test_timeout,
        )
        if not run_tests_summary["ok"]:
            all_passed = False

    total_duration = round(time.monotonic() - total_start, 3)
    requested_base = base_ref or ""
    raw_total = selection.get("total_tests")
    raw_ratio = selection.get("selection_ratio")
    receipt_mode = "dry_run" if dry_run else (external_mode or "fast_gate")
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "mode": receipt_mode,
        "repo_root": str(repo_root),
        "requested_base_ref": requested_base,
        "base_ref": resolved_base,
        "base_ref_fallback": bool(requested_base.strip() and resolved_base != requested_base.strip()),
        "workflow": workflow_meta,
        "changed_files": changed_files,
        "pytest_targets": pytest_targets,
        "selected_tests": (
            list(pytest_targets)
            if pre_pr_parity
            else list(selection.get("selected_tests") or pytest_targets)
        ),
        "total_tests": len(pytest_targets) if raw_total is None else int(raw_total),
        "selection_ratio": 0.0 if raw_ratio is None else float(raw_ratio),
        "full_suite": bool(selection.get("full_matrix_required", selection.get("fallback_full_suite", False))),
        "fail_closed_reason": selection.get("fail_closed_reason"),
        "kill_switch_active": bool(selection.get("kill_switch_active", False)),
        "selection_reasons": dict(selection.get("selection_reasons") or {}),
        "graph_hash": str(selection.get("graph_hash", "")),
        "cache_key": str(selection.get("cache_key", "")),
        "cache_hit": bool(selection.get("cache_hit", False)),
        "deleted_tests": list(selection.get("deleted_tests") or []),
        "selection_reason": selection.get("reason") or selection.get("rationale", ""),
        "xdist_available": has_xdist(),
        "dry_run": dry_run,
        "ok": all_passed,
        "passed": all_passed,
        "status": "dry_run" if dry_run else ("pass" if all_passed else "fail"),
        "total_duration_seconds": total_duration,
        "steps": step_results,
    }
    if external_advisory:
        receipt["advisory"] = True
        receipt["source"] = "advisory_external_repo"
    if elegance_summary is not None:
        receipt["elegance"] = elegance_summary
    if run_tests_summary is not None:
        receipt["run_tests"] = run_tests_summary
    if should_write_receipt and all_passed and not dry_run:
        head_sha = resolve_head_sha(repo_root)
        if head_sha is not None:
            receipt_source = (
                "advisory_external_repo"
                if external_advisory
                else ("external-repo-verify" if external_mode else "ci-local")
            )
            extra_fields: dict[str, Any] = {"ok": True, "sha": head_sha}
            if external_mode:
                extra_fields["mode"] = external_mode
            if external_advisory:
                extra_fields["advisory"] = True
            receipt_path = write_pre_pr_receipt(
                repo_root,
                head_sha,
                all_passed=True,
                base_ref=resolved_base,
                source=receipt_source,
                checks=[
                    {
                        "name": s["name"],
                        "exit_code": s["exit_code"],
                        "passed": s["passed"],
                        "duration_seconds": s["duration_seconds"],
                    }
                    for s in step_results
                ],
                selected_tests=pytest_targets,
                extra_fields=extra_fields,
            )
            receipt["head_sha"] = head_sha
            receipt["sha"] = head_sha
            receipt["pre_pr_receipt_path"] = str(receipt_path)
    if not dry_run:
        _emit_ci_local_ledger_receipts(
            repo_root,
            passed=all_passed,
            total_duration_seconds=total_duration,
            step_results=step_results,
            pre_pr_parity=pre_pr_parity,
        )
    return receipt


def _emit_ci_local_ledger_receipts(
    repo_root: Path,
    *,
    passed: bool,
    total_duration_seconds: float,
    step_results: list[dict[str, Any]],
    pre_pr_parity: bool,
) -> None:
    """Emit honest live_execution capability_ledger.jsonl receipts for ci_local & wiring gate."""
    ops_dir = Path(repo_root) / ".ops"
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "organ:ci_local",
            phase="pre_pr" if pre_pr_parity else "ci_local",
            invoked=True,
            effective=bool(passed),
            latency_ms=round(total_duration_seconds * 1000.0, 3),
            detail={
                "mode": "pre_pr_parity" if pre_pr_parity else "fast_gate",
                "steps_executed": len(step_results),
                "passed": bool(passed),
            },
            ops_dir=ops_dir,
            kind="ci_gate",
        )
        wiring_step = next(
            (s for s in step_results if s.get("name") == "organ_wiring_gate"),
            None,
        )
        if wiring_step is not None:
            exit_code = int(wiring_step.get("exit_code", 1))
            record_organ_activation(
                "organ:must_be_wired_gate",
                phase="pre_pr" if pre_pr_parity else "ci_local",
                invoked=True,
                effective=exit_code in (0, 1),
                latency_ms=round(float(wiring_step.get("duration_seconds", 0.0)) * 1000.0, 3),
                detail={
                    "source": "ci_local",
                    "passed": bool(wiring_step.get("passed", False)),
                    "exit_code": exit_code,
                },
                ops_dir=ops_dir,
                kind="ci_gate",
            )
    except Exception:
        return


def run_pre_pr_parity(
    repo_root: Path,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    force_all: bool = False,
    write_receipt: bool = True,
    full_audit: bool = False,
) -> dict[str, Any]:
    """Run the fast pre-PR parity gate (or full 10-step audit when full_audit=True)."""
    return run_fast_gate(
        repo_root=repo_root,
        base_ref=base_ref,
        dry_run=dry_run,
        force_all=force_all,
        pre_pr_parity=True,
        write_pre_pr_receipt_flag=write_receipt,
        full_audit=full_audit,
    )


def _format_human_summary(receipt: dict[str, Any]) -> str:
    lines = [
        f"Fast Gate Local ({'DRY-RUN' if receipt['dry_run'] else ('PASS' if receipt['passed'] else 'FAIL')})",
        f"Base ref: {receipt['base_ref']} | Changed files: {len(receipt['changed_files'])}",
        f"Pytest targets: {' '.join(receipt['pytest_targets'])}",
        f"Reason: {receipt['selection_reason']}",
        "Steps:",
    ]
    for step in receipt["steps"]:
        cmd_str = " ".join(step["command"])
        lines.append(
            f"  - {step['name']}: exit={step['exit_code']} ({step['duration_seconds']:.3f}s) | {cmd_str}"
        )
    if "elegance" in receipt:
        el = receipt["elegance"]
        mode = "strict" if el.get("strict") else "warn"
        status = "OK" if el.get("ok") else "FAIL"
        delta_suffix = ""
        if "delta_str" in el:
            delta_suffix = f" | delta={el['delta_str']} (baseline={el.get('baseline_score')})"
        lines.append(
            f"Elegance ({mode}): {status} | score={el.get('elegance_score')} | "
            f"files={el.get('files_checked')} | p1={el.get('p1_count')} | p2={el.get('p2_count')}"
            f"{delta_suffix}"
        )
    if "run_tests" in receipt and isinstance(receipt["run_tests"], dict):
        lines.append(format_run_tests_summary(receipt["run_tests"]))
    if "comparison" in receipt and isinstance(receipt["comparison"], dict):
        lines.append(format_comparison_summary(receipt["comparison"]))
    lines.append(f"Total duration: {receipt['total_duration_seconds']:.3f}s")
    return "\n".join(lines)


def format_github_step_summary(data: dict[str, Any]) -> str:
    """Format a concise Markdown summary table for GitHub Actions step summaries."""
    base_ref = data.get("base_ref", "unknown")
    changed_files = data.get("changed_files")
    if isinstance(changed_files, list):
        changed_count = len(changed_files)
    else:
        changed_count = data.get("changed_count", 0)

    selected_tests = data.get("selected_tests")
    if selected_tests is None:
        selected_tests = data.get("pytest_targets") or []
    tests_str = ", ".join(f"`{t}`" for t in selected_tests) if selected_tests else "(none)"

    fallback = (
        data["fallback_full_suite"]
        if "fallback_full_suite" in data
        else data.get("full_matrix_required", False)
    )

    lines = [
        "### Fractalpus CI-Local Summary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Base ref | `{base_ref}` |",
        f"| Changed files | {changed_count} |",
        f"| Selected tests | {tests_str} |",
        f"| Fallback full suite | `{bool(fallback)}` |",
    ]
    if "elegance" in data and isinstance(data["elegance"], dict):
        el = data["elegance"]
        mode = "strict" if el.get("strict") else "warn"
        status = "OK" if el.get("ok") else "FAIL"
        lines.append(
            f"| Elegance ({mode}) | {status} (score={el.get('elegance_score')}, "
            f"files={el.get('files_checked')}, p1={el.get('p1_count')}, p2={el.get('p2_count')}) |"
        )
        if "delta_str" in el:
            base_score = el.get("baseline_score")
            base_label = str(base_score) if base_score is not None else "n/a"
            src = el.get("baseline_source", "")
            lines.extend(
                [
                    "",
                    "| Metric | Current | Baseline | Delta |",
                    "| --- | --- | --- | --- |",
                    f"| Elegance score | {el.get('elegance_score')} | {base_label} | `{el['delta_str']}` |",
                ]
            )
            if src:
                lines.append(f"\n_Baseline source: `{src}`_")
    if "run_tests" in data and isinstance(data["run_tests"], dict):
        rt = data["run_tests"]
        rt_total = rt.get("total", 0)
        rt_status = "SKIP" if rt_total == 0 else ("PASS" if rt.get("ok") else "FAIL")
        lines.append(
            f"| Changed unit tests | {rt_status} (total={rt_total}, "
            f"passed={rt.get('passed', 0)}, failed={rt.get('failed', 0)}, "
            f"timed_out={rt.get('timed_out', 0)}) |"
        )
    if "comparison" in data and isinstance(data["comparison"], dict):
        comp = data["comparison"]
        if comp.get("error"):
            lines.append(f"| Receipt comparison | ERROR ({comp['error']}) |")
        elif comp.get("regressed"):
            lines.append(f"| Receipt comparison | REGRESSED ({len(comp.get('regressions') or [])}) |")
        else:
            lines.append("| Receipt comparison | OK |")
    return "\n".join(lines) + "\n"


def write_github_step_summary(summary_arg: str, markdown: str) -> bool:
    """Append Markdown summary to summary_arg or $GITHUB_STEP_SUMMARY, failing soft."""
    target = summary_arg or os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not target:
        print(
            "Warning: --github-summary requested but neither PATH nor GITHUB_STEP_SUMMARY is set.",
            file=sys.stderr,
        )
        return False
    try:
        with Path(target).open("a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n")
    except OSError as exc:
        print(f"Warning: failed to write GitHub step summary to {target}: {exc}", file=sys.stderr)
        return False
    return True


def write_json_receipt(output_path: str | Path, payload: dict[str, Any]) -> bool:
    """Persist structured JSON receipt to output_path, creating parent dirs and failing soft."""
    target = Path(output_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"Warning: failed to write JSON receipt to {target}: {exc}", file=sys.stderr)
        return False
    return True


def run_self_test() -> int:
    """Deterministic offline self-test."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        (tmp_root / "tests").mkdir()
        (tmp_root / "scripts").mkdir()
        (tmp_root / "pcp" / "levels").mkdir(parents=True)
        (tmp_root / "pcp" / "levels" / "L0.md").write_text("# L0\n", encoding="utf-8")
        (tmp_root / "tests" / "test_other.py").write_text("", encoding="utf-8")
        for t in PCP_REGRESSION_TESTS:
            (tmp_root / t).write_text("", encoding="utf-8")
        (tmp_root / "scripts" / "ci_router.py").write_text(
            "def select_impacted_tests(repo_root, changed_files):\n"
            "    return {'full_matrix_required': False, 'reason': 'stub', 'pytest_targets': ['tests/test_other.py']}\n",
            encoding="utf-8",
        )

        sel = select_tests_with_pcp_rule(tmp_root, ["pcp/levels/L0.md"])
        for pcp_test in PCP_REGRESSION_TESTS:
            assert pcp_test in sel["pytest_targets"], f"Missing PCP test {pcp_test}"

        steps = build_fast_gate_steps(tmp_root, [PCP_REGRESSION_TESTS[0]])
        assert len(steps) == 8, f"Expected 8 steps, got {len(steps)}"
        assert any(s["name"] == "organ_wiring_gate" for s in steps), "Missing organ_wiring_gate step"

        pre_pr_steps = build_pre_pr_parity_steps(tmp_root, [PCP_REGRESSION_TESTS[0]])
        assert len(pre_pr_steps) == 5, f"Expected 5 fast pre-PR parity steps, got {len(pre_pr_steps)}"
        assert pre_pr_steps[-1]["name"] == "pytest", "Expected pytest to run last after fast static gates"
        assert [s["name"] for s in pre_pr_steps] == [
            "oss_shield",
            "immutable_rails",
            "tdd_slop_guard",
            "organ_wiring_gate",
            "pytest",
        ]

        full_audit_steps = build_pre_pr_parity_steps(
            tmp_root, [PCP_REGRESSION_TESTS[0]], full_audit=True
        )
        assert len(full_audit_steps) == 11, (
            f"Expected 11 full-audit pre-PR parity steps, got {len(full_audit_steps)}"
        )
        assert full_audit_steps[-1]["name"] == "pytest"
        assert any(s["name"] == "public_hygiene" for s in full_audit_steps)
        assert any(s["name"] == "borax_stub_audit" for s in full_audit_steps)
        assert any(s["name"] == "anti_theater_guard" for s in full_audit_steps)

        fallback_steps = build_fast_gate_steps(tmp_root, ["tests/test_nonexistent_deleted.py"])
        assert fallback_steps[-1]["command"][-1] == "tests", (
            f"Expected missing target fallback to 'tests', got {fallback_steps[-1]['command']}"
        )

        repo_root = Path(__file__).resolve().parent.parent
        for pcp_test in PCP_REGRESSION_TESTS:
            assert (repo_root / pcp_test).is_file(), f"PCP regression test missing in repo: {pcp_test}"
        ci_yml = repo_root / ".github" / "workflows" / "ci.yml"
        if ci_yml.is_file():
            wf = parse_ci_workflow(ci_yml)
            assert wf["exists"] is True, "Expected .github/workflows/ci.yml to exist"

    print("ci_local self-test: OK")
    return 0


def build_json_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, deterministic single-line JSON summary dict."""
    passed = bool(data.get("passed", data.get("status") in ("pass", "dry_run")))
    stages: list[dict[str, Any]] = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        exit_code = s["exit_code"] if "exit_code" in s else s.get("returncode")
        step_passed = (
            (exit_code == 0)
            if exit_code is not None
            else bool(s.get("passed", False))
        )
        stages.append(
            {
                "name": str(s.get("name", "")),
                "passed": step_passed,
                "exit_code": exit_code,
                "duration_seconds": round(float(s.get("duration_seconds", 0.0) or 0.0), 3),
            }
        )
    return {
        "schema_version": data.get("schema_version", RECEIPT_SCHEMA_VERSION),
        "passed": passed,
        "status": "pass" if passed else "fail",
        "total_duration_seconds": round(float(data.get("total_duration_seconds", 0.0) or 0.0), 3),
        "stages": stages,
    }


def format_compact_summary(receipt: dict[str, Any]) -> str:
    """Format a compact summary with aggregate stats, omitting command lines and passing step details."""
    if receipt.get("dry_run"):
        status = "DRY-RUN"
    elif receipt.get("passed", receipt.get("status") == "pass"):
        status = "PASS"
    else:
        status = "FAIL"

    base_ref = receipt.get("base_ref", "unknown")
    changed_files = receipt.get("changed_files")
    changed_count = len(changed_files) if isinstance(changed_files, list) else int(receipt.get("changed_count", 0) or 0)
    targets = receipt.get("pytest_targets")
    if targets is None:
        targets = receipt.get("selected_tests") or []
    targets_count = len(targets) if isinstance(targets, list) else 0
    total_dur = float(receipt.get("total_duration_seconds", 0.0) or 0.0)

    lines = [
        f"Fast Gate Local Summary ({status})",
        f"Base: {base_ref} | Changed: {changed_count} | Targets: {targets_count} | Duration: {total_dur:.3f}s",
    ]

    steps = [s for s in (receipt.get("steps") or []) if isinstance(s, dict)]
    dry_run_count = 0
    passed_count = 0
    failed_steps: list[dict[str, Any]] = []
    for step in steps:
        if step.get("dry_run"):
            dry_run_count += 1
        elif step.get("exit_code", 0 if step.get("passed") else 1) == 0:
            passed_count += 1
        else:
            failed_steps.append(step)

    failed_count = len(failed_steps)
    if dry_run_count:
        lines.append(
            f"Steps: {len(steps)} (DRY-RUN={dry_run_count}, PASS={passed_count}, FAIL={failed_count})"
        )
    else:
        lines.append(f"Steps: {len(steps)} (PASS={passed_count}, FAIL={failed_count})")

    if failed_steps:
        lines.append("Failed steps:")
        for step in failed_steps:
            name = step.get("name", "unknown")
            exit_code = step.get("exit_code", 1)
            dur = float(step.get("duration_seconds", 0.0) or 0.0)
            lines.append(f"  - {name}: exit={exit_code} ({dur:.3f}s)")

    return "\n".join(lines)


def format_table_summary(data: dict[str, Any]) -> str:
    """Render a compact aligned-column table summary for per-stage results."""
    rows: list[tuple[str, str, str, str]] = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        stage = str(s.get("name", ""))
        status = (
            "DRY-RUN"
            if s.get("dry_run")
            else ("PASS" if s.get("exit_code", 0 if s.get("passed") else 1) == 0 else "FAIL")
        )
        duration = f"{float(s.get('duration_seconds', 0.0) or 0.0):.3f}s"
        if "exit_code" in s and s["exit_code"] is not None:
            detail = f"exit={s['exit_code']}"
        elif "returncode" in s and s["returncode"] is not None:
            detail = f"rc={s['returncode']}"
        else:
            detail = "-"
        rows.append((stage, status, duration, detail))

    headers = ("STAGE", "STATUS", "DURATION", "DETAIL")
    overall = (
        "DRY-RUN"
        if data.get("dry_run")
        else ("PASS" if bool(data.get("passed", data.get("status") == "pass")) else "FAIL")
    )
    total_dur = float(data.get("total_duration_seconds", 0.0) or 0.0)

    if not rows:
        return f"(no stages)\nTotal: {overall} | {total_dur:.3f}s"

    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(4)
    ]
    fmt = f"{{:<{widths[0]}}}  {{:<{widths[1]}}}  {{:>{widths[2]}}}  {{:<{widths[3]}}}"
    lines = [
        fmt.format(*headers),
        "  ".join("-" * w for w in widths),
    ]
    for r in rows:
        lines.append(fmt.format(*r))
    lines.append(f"Total: {overall} | {total_dur:.3f}s")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Fractalpus Fast gate locally.")
    parser.add_argument("--self-test", action="store_true", help="Run deterministic offline self-test.")
    parser.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    parser.add_argument("--repo", default=".", help="Repository root path (default: .).")
    parser.add_argument("--dry-run", action="store_true", help="Print selected tests and commands without running.")
    parser.add_argument("--all", action="store_true", help="Force full tests suite.")
    parser.add_argument("--changed", action="store_true", help="Select affected tests via incremental AST import graph.")
    parser.add_argument("--elegance", action="store_true", help="Run AST elegance audit on changed Python files (warning-only).")
    parser.add_argument("--elegance-strict", action="store_true", help="Run AST elegance audit and fail the gate on P1 findings.")
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="REF_OR_JSON",
        help="Optional baseline git ref or JSON file path for elegance delta (+/-) scoring.",
    )
    parser.add_argument(
        "--run-tests",
        action="store_true",
        help="Run changed tests/test_*.py files in isolated subprocesses with per-file timeout.",
    )
    parser.add_argument(
        "--test-timeout",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="Per-file timeout in seconds for --run-tests (default: 60).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit a compact summary with aggregate stats, omitting command lines and passing step details.",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Emit compact single-line deterministic JSON summary.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "table"),
        default="text",
        help="Output format for non-JSON summaries (default: text).",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        metavar="PATH",
        help="Write structured JSON receipt to PATH (creates parent directories).",
    )
    parser.add_argument(
        "--compare-receipt",
        default=None,
        metavar="PATH",
        help="Compare generated receipt against a saved schema_version=1.0 JSON receipt at PATH.",
    )
    parser.add_argument(
        "--compare-summary",
        action="store_true",
        help="Print deterministic Markdown comparison summary when --compare-receipt is set.",
    )
    parser.add_argument(
        "--pre-pr-parity",
        "--pre-pr",
        dest="pre_pr_parity",
        action="store_true",
        help="Run the 4 fast diff-scoped pre-PR gates concurrently plus scoped pytest (<15s typical; writes SHA-bound receipt on pass).",
    )
    parser.add_argument(
        "--full-audit",
        action="store_true",
        help="With --pre-pr-parity, also run the 5 heavy whole-repo/self-test audit gates (nightly/release opt-in).",
    )
    parser.add_argument(
        "--write-pre-pr-receipt",
        action="store_true",
        help="Write a SHA-bound pre-PR receipt under .ops/pre_pr_receipts/ when all checks pass.",
    )
    parser.add_argument(
        "--github-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown summary to PATH (defaults to $GITHUB_STEP_SUMMARY when omitted).",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    repo_root = Path(args.repo).resolve()
    if args.changed:
        from fractalpus import incremental_ci

        resolved_base = resolve_base_ref(repo_root, args.base)
        requested_base = args.base or ""
        changed, base_ref_error = incremental_ci.discover_changed_files_checked(
            repo_root, resolved_base
        )
        changed = [path for path in changed if not _is_ops_runtime_path(path)]
        select_kwargs: dict[str, Any] = {"force_all": args.all}
        if base_ref_error is not None:
            select_kwargs["base_ref_error"] = base_ref_error
        selection = incremental_ci.select_affected_tests(
            repo_root,
            changed,
            **select_kwargs,
        )
        payload = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "mode": "dry_run" if args.dry_run else "select_only",
            "repo_root": str(repo_root),
            "requested_base_ref": requested_base,
            "base_ref": resolved_base,
            "base_ref_fallback": bool(requested_base.strip() and resolved_base != requested_base.strip()),
            "steps": [],
            "dry_run": bool(args.dry_run),
            **selection,
        }
        exit_code = 0
        if args.elegance or args.elegance_strict:
            from fractalpus.elegance_gate import audit_changed_elegance

            audit = audit_changed_elegance(repo_root, strict=args.elegance_strict)
            ok = bool(audit.get("ok", True))
            if not ok:
                exit_code = 1
            elegance_summary: dict[str, Any] = {
                "elegance_score": audit.get("elegance_score", 100),
                "p1_count": audit.get("p1_count", 0),
                "p2_count": audit.get("p2_count", 0),
                "files_checked": len(audit.get("files", [])),
                "strict": args.elegance_strict,
                "ok": ok,
            }
            if args.baseline:
                baseline_info = load_elegance_baseline(repo_root, args.baseline, changed)
                elegance_summary = apply_elegance_baseline(elegance_summary, baseline_info)
            payload["elegance"] = elegance_summary
        if args.run_tests and not args.dry_run:
            rt_summary = run_changed_unit_tests(
                repo_root,
                selection["selected_tests"],
                timeout_seconds=args.test_timeout,
            )
            payload["run_tests"] = rt_summary
            if not rt_summary["ok"]:
                exit_code = 1
        payload["passed"] = exit_code == 0
        payload["status"] = "dry_run" if args.dry_run else ("pass" if exit_code == 0 else "fail")
        if args.compare_receipt:
            payload, comp_ok = apply_receipt_comparison(payload, args.compare_receipt)
            if not comp_ok:
                exit_code = 1
        if args.output_json:
            write_json_receipt(args.output_json, payload)
        if args.github_summary is not None:
            write_github_step_summary(args.github_summary, format_github_step_summary(payload))
        if args.json_summary:
            print(json.dumps(build_json_summary(payload), separators=(",", ":"), sort_keys=True))
        elif args.json:
            print(json.dumps(payload, indent=2))
        elif args.summary:
            print(format_compact_summary(payload))
        elif args.format == "table":
            print(format_table_summary(payload))
        else:
            print(f"Incremental CI Selector | Base ref: {resolved_base} | Changed: {len(changed)}")
            print(f"Fallback full suite: {selection['fallback_full_suite']}")
            print(f"Rationale: {selection['rationale']}")
            if selection["selected_tests"]:
                print("Selected tests:")
                for test_path in selection["selected_tests"]:
                    print(f"  - {test_path}")
            else:
                print("Selected tests: (none)")
            if "elegance" in payload:
                el = payload["elegance"]
                mode = "strict" if el.get("strict") else "warn"
                status = "OK" if el.get("ok") else "FAIL"
                delta_suffix = ""
                if "delta_str" in el:
                    delta_suffix = f" | delta={el['delta_str']} (baseline={el.get('baseline_score')})"
                print(
                    f"Elegance ({mode}): {status} | score={el.get('elegance_score')} | "
                    f"files={el.get('files_checked')} | p1={el.get('p1_count')} | p2={el.get('p2_count')}"
                    f"{delta_suffix}"
                )
            if "run_tests" in payload:
                print(format_run_tests_summary(payload["run_tests"]))
            if "comparison" in payload:
                if args.compare_summary:
                    print(format_comparison_markdown(payload["comparison"]), end="")
                else:
                    print(format_comparison_summary(payload["comparison"]))
        return exit_code

    receipt = run_fast_gate(
        repo_root=repo_root,
        base_ref=args.base,
        dry_run=args.dry_run,
        force_all=args.all,
        elegance=args.elegance,
        elegance_strict=args.elegance_strict,
        baseline=args.baseline,
        run_tests=args.run_tests,
        test_timeout=args.test_timeout,
        pre_pr_parity=args.pre_pr_parity,
        write_pre_pr_receipt_flag=True if args.write_pre_pr_receipt else None,
        full_audit=args.full_audit,
    )
    comp_ok = True
    if args.compare_receipt:
        receipt, comp_ok = apply_receipt_comparison(receipt, args.compare_receipt)
    if args.output_json:
        write_json_receipt(args.output_json, receipt)
    if args.github_summary is not None:
        write_github_step_summary(args.github_summary, format_github_step_summary(receipt))
    if args.json_summary:
        print(json.dumps(build_json_summary(receipt), separators=(",", ":"), sort_keys=True))
    elif args.json:
        print(json.dumps(receipt, indent=2))
    elif args.summary:
        print(format_compact_summary(receipt))
    elif args.format == "table":
        print(format_table_summary(receipt))
    elif args.compare_summary and "comparison" in receipt:
        print(format_comparison_markdown(receipt["comparison"]), end="")
    else:
        print(_format_human_summary(receipt))

    return 0 if (receipt["passed"] and comp_ok) else 1


if __name__ == "__main__":
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    raise SystemExit(main())
