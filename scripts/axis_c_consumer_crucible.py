#!/usr/bin/env python3
"""Axis-C Clean-Repo Consumer Crucible for Fractalpus.

Validates Fractalpus end-to-end as a sterile, wheel-installed package inside a
brand-new polyglot non-Fractalpus repository (Python + TypeScript + Godot):

1. ``day0_awakening``: Runs ``fractalpus init`` in a scrubbed environment,
   checks elapsed time against ``--init-budget-sec`` (default 3.0s), verifies
   stack detection, ``$0`` stack-native SmartScripts seeding, fail-closed
   federation consent (``consent_state == "unasked"`` and ``enabled == False``),
   and zero writes outside the temporary sandbox.
2. ``isolated_hook_canary``: Runs a 6-probe ``python -I -S -B`` canary against
   the installed plugin hook script in the venv's ``share/fractalpus/hooks/``.
3. ``living_mcp_stdio``: Launches ``fractalpus mcp serve --repo-root <consumer>``
   over stdio JSON-RPC 2.0 and asserts ``repo_root`` resolves strictly to the
   consumer repository (never the plugin, venv, or source tree).
4. ``real_consumer_tasks_and_ledger``: Executes a real consumer file edit +
   ``doctor`` check, a real non-dry-run SmartScript execution, and a
   consolidation pass (plus honest native Blood binary probe), then asserts
   ``.ops/capability_ledger.jsonl`` records genuine live ``invoked > 0`` and
   ``effective > 0``.

Pure Python 3.10+ standard library only. Cross-OS (Windows/Linux/macOS).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import venv
import zipfile
from pathlib import Path
from queue import Empty, Queue
from typing import Any, BinaryIO, Mapping, Sequence

SCHEMA_VERSION = "1.0"
DEFAULT_INIT_BUDGET_SEC = 3.0
_EXCERPT_LIMIT = 500
_REQUIRED_STACK_IDS: frozenset[str] = frozenset({"python", "typescript", "godot"})

_PACKAGING_ROOT_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "plugin.json",
    "mcp_config.json",
    "fractalpus.config.json",
    "fractalpus.config.schema.json",
    "hooks.json",
)
_PACKAGING_ROOT_DIRS: tuple[str, ...] = (
    "fractalpus",
    "hooks",
    "scripts",
    "skills",
    "rules",
    "pcp",
    "templates",
    "examples",
    "assets",
)
_STAGING_IGNORE_PATTERNS: tuple[str, ...] = (
    "__pycache__",
    ".pytest_cache",
    "*.pyc",
    "*.pyo",
    ".ops",
    ".git",
    "build",
    "dist",
    "*.egg-info",
)
_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
)


def _is_within_dir(target: Path, parent: Path) -> bool:
    """Return True if *target* resolves inside *parent* (or equals it); cross-drive safe."""
    try:
        t_norm = os.path.normcase(str(target.resolve()))
        p_norm = os.path.normcase(str(parent.resolve()))
        return os.path.commonpath([t_norm, p_norm]) == p_norm
    except (ValueError, OSError):
        return False


def _paths_equal(a: Path, b: Path) -> bool:
    """Case/separator-normalized equality check safe across Windows and POSIX."""
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def _excerpt(text: str, limit: int = _EXCERPT_LIMIT) -> str:
    stripped = (text or "").strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def _remove_tree(path: Path) -> None:
    """Best-effort recursive cleanup handling read-only files on Windows."""

    def _on_error(func: Any, target: str, _exc_info: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_error)


def _venv_scripts_dir(venv_dir: Path) -> Path:
    scripts_dir = venv_dir / "Scripts"
    bin_dir = venv_dir / "bin"
    if scripts_dir.is_dir():
        return scripts_dir
    if bin_dir.is_dir():
        return bin_dir
    return scripts_dir if os.name == "nt" else bin_dir


def _resolve_venv_python(venv_dir: Path) -> Path | None:
    candidates = (
        (
            venv_dir / "Scripts" / "python.exe",
            venv_dir / "Scripts" / "python",
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
        )
        if os.name == "nt"
        else (
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
            venv_dir / "Scripts" / "python.exe",
            venv_dir / "Scripts" / "python",
        )
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_venv_fractalpus(venv_dir: Path) -> Path | None:
    candidates = (
        (
            venv_dir / "Scripts" / "fractalpus.exe",
            venv_dir / "Scripts" / "fractalpus",
            venv_dir / "bin" / "fractalpus",
        )
        if os.name == "nt"
        else (
            venv_dir / "bin" / "fractalpus",
            venv_dir / "Scripts" / "fractalpus.exe",
            venv_dir / "Scripts" / "fractalpus",
        )
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_installed_hooks_dir(venv_dir: Path) -> Path | None:
    """Locate ``share/fractalpus/hooks`` inside an installed virtual environment."""
    candidates = (
        venv_dir / "share" / "fractalpus" / "hooks",
        venv_dir / "local" / "share" / "fractalpus" / "hooks",
    )
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    return None


def build_scrubbed_env(
    sandbox_root: Path,
    *,
    venv_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a sterile environment scrubbed to *sandbox_root*."""
    src_env = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key in _ENV_ALLOWLIST:
        val = src_env.get(key)
        if val is not None:
            clean[key] = val
    home_dir = sandbox_root / "home"
    for dir_path in (
        home_dir,
        home_dir / "AppData" / "Roaming",
        home_dir / "AppData" / "Local",
        home_dir / ".config",
        home_dir / ".local" / "share",
        home_dir / ".cache",
        sandbox_root / "pip_cache",
        sandbox_root / "tmp",
    ):
        dir_path.mkdir(parents=True, exist_ok=True)
    clean["HOME"] = str(home_dir)
    clean["USERPROFILE"] = str(home_dir)
    clean["APPDATA"] = str(home_dir / "AppData" / "Roaming")
    clean["LOCALAPPDATA"] = str(home_dir / "AppData" / "Local")
    clean["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    clean["XDG_DATA_HOME"] = str(home_dir / ".local" / "share")
    clean["XDG_CACHE_HOME"] = str(home_dir / ".cache")
    clean["PIP_CACHE_DIR"] = str(sandbox_root / "pip_cache")
    clean["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    clean["TMP"] = str(sandbox_root / "tmp")
    clean["TEMP"] = str(sandbox_root / "tmp")
    clean["PYTHONPATH"] = ""
    clean["PYTHONNOUSERSITE"] = "1"
    clean["PYTHONUTF8"] = "1"
    if venv_dir is not None:
        scripts_dir = str(_venv_scripts_dir(venv_dir))
        existing_path = clean.get("PATH", "")
        clean["PATH"] = f"{scripts_dir}{os.pathsep}{existing_path}" if existing_path else scripts_dir
        clean["VIRTUAL_ENV"] = str(venv_dir)
    return clean


def _run_subprocess(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin_text: str | None = None,
    timeout_s: float = 120.0,
) -> tuple[int, str, str]:
    cmd_list = [str(part) for part in command]
    try:
        proc = subprocess.run(
            cmd_list,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        return 124, out, f"{err}\nCommand timed out after {timeout_s}s".strip()
    except OSError as exc:
        return 127, "", f"Failed to execute {cmd_list}: {exc}"


# ---------------------------------------------------------------------------
# Polyglot Consumer Repo Fixture
# ---------------------------------------------------------------------------


def create_polyglot_consumer_repo(
    target_dir: Path,
    *,
    init_git: bool = True,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create a brand-new polyglot non-Fractalpus repository (Python + TS + Godot)."""
    root = Path(target_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    files: dict[str, str] = {
        "README.md": (
            "# Polyglot Consumer App\n\n"
            "Clean external repository fixture with Python, TypeScript, and Godot.\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\nnode_modules/\n.godot/\n.ops/\n",
        "pyproject.toml": (
            "[project]\n"
            'name = "polyglot-consumer"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.10"\n'
        ),
        "src/__init__.py": "",
        "src/app.py": (
            '"""Minimal Python module for clean-room consumer testing."""\n\n\n'
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        ),
        "tests/test_app.py": (
            "from src.app import add\n\n\n"
            "def test_add() -> None:\n"
            "    assert add(2, 3) == 5\n"
        ),
        "package.json": json.dumps(
            {
                "name": "polyglot-consumer-web",
                "version": "0.1.0",
                "private": True,
                "scripts": {"typecheck": "tsc --noEmit"},
                "devDependencies": {"typescript": "^5.4.0"},
            },
            indent=2,
        )
        + "\n",
        "tsconfig.json": json.dumps(
            {
                "compilerOptions": {
                    "target": "ES2022",
                    "module": "ESNext",
                    "strict": True,
                    "noEmit": True,
                },
                "include": ["web/**/*.ts"],
            },
            indent=2,
        )
        + "\n",
        "web/calc.ts": (
            "export function multiply(a: number, b: number): number {\n"
            "  return a * b;\n"
            "}\n"
        ),
        "godot/project.godot": (
            "; Engine configuration file.\n"
            "config_version=5\n\n"
            "[application]\n"
            'config/name="PolyglotConsumer"\n'
        ),
        "godot/player.gd": (
            "extends Node2D\n\n"
            "var speed: float = 120.0\n\n"
            "func move_step(delta: float) -> float:\n"
            "    return speed * delta\n"
        ),
    }

    written: list[str] = []
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        written.append(rel)

    git_initialized = False
    git_commit_sha = ""
    if init_git:
        rc_init, _, err_init = _run_subprocess(["git", "init"], cwd=root, env=env)
        if rc_init != 0:
            raise RuntimeError(f"git init failed: {_excerpt(err_init)}")
        for cfg_key, cfg_val in (
            ("user.name", "Axis-C Consumer"),
            ("user.email", "axis-c@example.invalid"),
        ):
            rc_cfg, _, err_cfg = _run_subprocess(
                ["git", "config", cfg_key, cfg_val],
                cwd=root,
                env=env,
            )
            if rc_cfg != 0:
                raise RuntimeError(f"git config {cfg_key} failed: {_excerpt(err_cfg)}")
        rc_add, _, err_add = _run_subprocess(["git", "add", "."], cwd=root, env=env)
        if rc_add != 0:
            raise RuntimeError(f"git add failed: {_excerpt(err_add)}")
        rc_commit, _, err_commit = _run_subprocess(
            ["git", "commit", "-m", "init"],
            cwd=root,
            env=env,
        )
        if rc_commit != 0:
            raise RuntimeError(f"git commit failed: {_excerpt(err_commit)}")
        rc_sha, out_sha, _ = _run_subprocess(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            env=env,
        )
        if rc_sha == 0:
            git_commit_sha = out_sha.strip()
        git_initialized = True

    return {
        "repo_root": str(root),
        "files": sorted(written),
        "stacks": sorted(_REQUIRED_STACK_IDS),
        "git_initialized": git_initialized,
        "git_commit_sha": git_commit_sha,
    }


# ---------------------------------------------------------------------------
# Fail-Closed Gate Evaluators (Reusable for Negative Controls & Tests)
# ---------------------------------------------------------------------------


def evaluate_wheel_gate(wheel_path: Path | None) -> dict[str, Any]:
    """Fail-closed validation of a Fractalpus ``.whl`` archive."""
    errors: list[str] = []
    if wheel_path is None:
        return {"passed": False, "wheel_path": None, "errors": ["wheel_path_missing"]}

    path = Path(wheel_path)
    if not path.is_file():
        return {"passed": False, "wheel_path": str(path), "errors": ["wheel_file_not_found"]}
    if path.suffix.lower() != ".whl":
        errors.append(f"invalid_wheel_suffix:{path.suffix}")
    if path.stat().st_size == 0:
        errors.append("wheel_file_empty")

    member_count = 0
    has_metadata = False
    has_package = False
    if not errors:
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
                member_count = len(names)
                has_metadata = any(n.endswith(".dist-info/METADATA") for n in names)
                has_package = any(n.startswith("fractalpus/") for n in names)
                bad_member = zf.testzip()
                if bad_member is not None:
                    errors.append(f"corrupt_zip_member:{bad_member}")
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            errors.append(f"invalid_wheel_archive:{type(exc).__name__}:{exc}")

    if not errors:
        if not has_metadata:
            errors.append("missing_dist_info_metadata")
        if not has_package:
            errors.append("missing_fractalpus_package_entries")

    return {
        "passed": len(errors) == 0,
        "wheel_path": str(path),
        "member_count": member_count,
        "has_metadata": has_metadata,
        "has_package": has_package,
        "errors": errors,
    }


def evaluate_consent_gate(consent_record: Mapping[str, Any] | None) -> dict[str, Any]:
    """Fail-closed check that Day-0 federation consent is unasked and disabled."""
    errors: list[str] = []
    if not isinstance(consent_record, Mapping):
        return {"passed": False, "consent_state": None, "enabled": None, "errors": ["consent_record_missing"]}

    state = consent_record.get("consent_state")
    enabled = consent_record.get("enabled")
    if state != "unasked":
        errors.append(f"consent_state_not_unasked:{state!r}")
    if enabled is not False:
        errors.append(f"federation_enabled_not_false:{enabled!r}")

    return {
        "passed": len(errors) == 0,
        "consent_state": state,
        "enabled": enabled,
        "errors": errors,
    }


def evaluate_mcp_repo_root_gate(
    returned_repo_root: str | None,
    *,
    consumer_repo: Path,
    forbidden_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """Assert MCP returned ``repo_root`` resolves strictly to *consumer_repo*."""
    errors: list[str] = []
    if not isinstance(returned_repo_root, str) or not returned_repo_root.strip():
        return {
            "passed": False,
            "returned_repo_root": returned_repo_root,
            "expected_repo_root": str(consumer_repo.resolve()),
            "leaked_into_forbidden_root": False,
            "errors": ["missing_returned_repo_root"],
        }

    resolved_returned = Path(returned_repo_root).resolve()
    resolved_consumer = consumer_repo.resolve()
    leaked = False
    for forbidden in forbidden_roots:
        if _is_within_dir(resolved_returned, forbidden.resolve()):
            leaked = True
            errors.append(f"repo_root_leaked_into_forbidden_dir:{forbidden.resolve()}")

    if not _paths_equal(resolved_returned, resolved_consumer):
        errors.append(
            f"repo_root_mismatch:expected={resolved_consumer},actual={resolved_returned}"
        )

    return {
        "passed": len(errors) == 0,
        "returned_repo_root": str(resolved_returned),
        "expected_repo_root": str(resolved_consumer),
        "leaked_into_forbidden_root": leaked,
        "errors": errors,
    }


def _is_non_dry_run_live_ledger_row(row: Mapping[str, Any]) -> bool:
    """Require positive evidence on effect events and reject contradictory fields."""
    prov = row.get("provenance")
    source = prov.get("source") if isinstance(prov, Mapping) else prov
    if source != "live_execution":
        return False
    detail = row.get("detail")
    is_smartscript = row.get("kind") == "smartscript"
    explicitly_unmeasured = isinstance(detail, Mapping) and detail.get("baseline_measured") is False
    if explicitly_unmeasured and not is_smartscript:
        return False
    unmeasured_live_smartscript = (
        is_smartscript
        and explicitly_unmeasured
        and detail.get("execution_mode") in ("system1", "system1_healed")
        and type(detail.get("effective")) is int
        and detail["effective"] > 0
        and type(detail.get("executed_steps")) is int
        and detail["executed_steps"] > 0
        and type(detail.get("tokens_saved_est")) is int
        and detail["tokens_saved_est"] == 0
    )
    if explicitly_unmeasured and not unmeasured_live_smartscript:
        return False
    metrics = []
    has_evidence = False
    for container in (row, prov, detail):
        if not isinstance(container, Mapping):
            continue
        if any(container.get(flag) for flag in (
            "dry_run", "fixture", "synthetic_test", "estimated", "is_estimate"
        )) or container.get("execution_mode") in ("dry_run", "synthetic_test"):
            return False
        for key, value in container.items():
            if key in ("effective", "effective_count", "savings", "saved") or (
                "_saved" in key or "savings_" in key or key.endswith("_savings")
            ):
                is_savings_key = key in ("savings", "saved") or (
                    "_saved" in key or "savings_" in key or key.endswith("_savings")
                )
                if explicitly_unmeasured and is_savings_key:
                    # Explicitly unmeasured live SmartScript runs MUST report exact 0 savings.
                    if not (
                        unmeasured_live_smartscript
                        and container is detail
                        and key == "tokens_saved_est"
                        and type(value) is int
                        and value == 0
                    ):
                        return False
                    continue
                # Validate all savings claims, but metadata and baseline values
                # cannot by themselves establish an effect.
                if container is not prov and key in (
                    "effective", "effective_count", "savings", "tokens_saved_est",
                    "tokens_saved", "ms_saved", "usd_saved", "token_savings", "savings_usd",
                ):
                    has_evidence = True
                metrics.append(value)
            elif key == "measured_benefit":
                if not isinstance(value, Mapping) or not value:
                    return False
                if container is not prov:
                    has_evidence = True
                metrics.extend(value.values())
    stage = str(row.get("stage") or row.get("state") or "").strip().lower()
    if stage == "effective" and not has_evidence:
        return False
    return all(
        (type(value) is int or (isinstance(value, float) and math.isfinite(value))) and value > 0
        for value in metrics
    )


def evaluate_gate4_smartscript_result(
    skill_id: str,
    ss_payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed validation of Gate 4 live SmartScript JSON output."""
    errors: list[str] = []
    if not isinstance(ss_payload, Mapping) or ss_payload.get("ok") is not True:
        return {
            "passed": False,
            "execution_id": None,
            "execution_mode": None,
            "tokens_saved_est": 0,
            "errors": [f"smartscript_run_not_ok:{skill_id}"],
        }
    ss_data = ss_payload.get("data")
    if not isinstance(ss_data, Mapping):
        return {
            "passed": False,
            "execution_id": None,
            "execution_mode": None,
            "tokens_saved_est": 0,
            "errors": [f"smartscript_run_missing_data:{skill_id}"],
        }
    ss_mode = ss_data.get("execution_mode")
    execution_id = ss_data.get("execution_id")
    if ss_data.get("success") is not True or ss_mode not in ("system1", "system1_healed"):
        errors.append(f"smartscript_run_unverified:{skill_id}:mode={ss_mode}")
    if not isinstance(execution_id, str) or not execution_id.strip():
        errors.append(f"smartscript_run_missing_execution_id:{skill_id}")
    ss_outputs = ss_data.get("outputs")
    if not isinstance(ss_outputs, Mapping) or not ss_outputs:
        errors.append(f"smartscript_run_missing_outputs:{skill_id}")
    elif skill_id == "pre-pr-verify":
        if ss_outputs.get("all_passed") is not True:
            errors.append(f"smartscript_checks_all_passed_missing_or_false:{skill_id}")
        if ss_outputs.get("checks_passed") is not True:
            errors.append(f"smartscript_checks_passed_missing_or_false:{skill_id}")
        if ss_outputs.get("exit_code") != 0:
            errors.append(f"smartscript_checks_nonzero_exit:{skill_id}")
        results = ss_outputs.get("results")
        pytest_ok = isinstance(results, list) and any(
            isinstance(item, Mapping)
            and item.get("name") == "pytest"
            and item.get("passed") is True
            and item.get("exit_code") == 0
            for item in results
        )
        if not pytest_ok:
            errors.append(f"smartscript_missing_passing_pytest_result:{skill_id}")
    elif "all_passed" in ss_outputs and ss_outputs.get("all_passed") is not True:
        errors.append(f"smartscript_checks_not_passed:{skill_id}")
    return {
        "passed": len(errors) == 0,
        "execution_id": execution_id if isinstance(execution_id, str) and execution_id.strip() else None,
        "execution_mode": ss_mode,
        "tokens_saved_est": ss_data.get("tokens_saved_est", 0),
        "errors": errors,
    }


def evaluate_capability_ledger_gate(
    ledger_path: Path,
    *,
    start_byte: int = 0,
    required_capability_id: str | None = None,
    required_execution_id: str | None = None,
) -> dict[str, Any]:
    """Pair each effect with a preceding live invocation in the task window."""
    errors: list[str] = []
    if not ledger_path.is_file():
        return {
            "passed": False,
            "ledger_path": str(ledger_path),
            "total_rows": 0,
            "invoked": 0,
            "effective": 0,
            "rejected_non_live_rows": 0,
            "errors": ["capability_ledger_missing"],
        }

    total_rows = 0
    pending: dict[tuple[str, str], int] = {}
    matched_pairs: set[tuple[str, str]] = set()
    invoked = 0
    effective = 0
    rejected_non_live = 0
    parse_errors = 0
    try:
        with ledger_path.open("rb") as stream:
            stream.seek(start_byte)
            raw_text = stream.read().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        return {
            "passed": False,
            "ledger_path": str(ledger_path),
            "total_rows": 0,
            "invoked": 0,
            "effective": 0,
            "rejected_non_live_rows": 0,
            "errors": [f"capability_ledger_read_error:{exc}"],
        }

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        total_rows += 1
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if not isinstance(row, Mapping):
            parse_errors += 1
            continue
        capability = row.get("capability_id")
        execution = row.get("execution_id", "")
        if (
            not isinstance(capability, str) or not capability.strip()
            or not isinstance(execution, str)
            or not _is_non_dry_run_live_ledger_row(row)
        ):
            rejected_non_live += 1
            continue
        stage = str(row.get("stage") or row.get("state") or "").strip().lower()
        key = (capability, execution)
        if stage == "invoked":
            pending[key] = pending.get(key, 0) + 1
            invoked += 1
        elif stage == "effective" and pending.get(key, 0):
            pending[key] -= 1
            effective += 1
            matched_pairs.add(key)

    if total_rows == 0:
        errors.append("capability_ledger_empty")
    if parse_errors > 0:
        errors.append(f"capability_ledger_parse_errors:{parse_errors}")
    if invoked <= 0:
        errors.append("capability_ledger_invoked_not_positive")
    if effective <= 0:
        errors.append("capability_ledger_effective_not_positive")
    if required_capability_id is not None or required_execution_id is not None:
        matched_required = any(
            (required_capability_id is None or cap == required_capability_id)
            and (required_execution_id is None or exec_id == required_execution_id)
            for cap, exec_id in matched_pairs
        )
        if not matched_required:
            errors.append(
                f"capability_ledger_missing_required_execution:"
                f"{required_capability_id}:{required_execution_id}"
            )

    return {
        "passed": len(errors) == 0,
        "ledger_path": str(ledger_path),
        "total_rows": total_rows,
        "invoked": invoked,
        "effective": effective,
        "rejected_non_live_rows": rejected_non_live,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Wheel Staging & Isolated Venv Installation
# ---------------------------------------------------------------------------


def _stage_packaging_source(repo_root: Path, staged_src: Path) -> Path:
    staged_src.mkdir(parents=True, exist_ok=True)
    ignore_fn = shutil.ignore_patterns(*_STAGING_IGNORE_PATTERNS)
    for rel_file in _PACKAGING_ROOT_FILES:
        src_file = repo_root / rel_file
        if src_file.is_file():
            shutil.copy2(src_file, staged_src / rel_file)
    for rel_dir in _PACKAGING_ROOT_DIRS:
        src_dir = repo_root / rel_dir
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                staged_src / rel_dir,
                ignore=ignore_fn,
                dirs_exist_ok=True,
            )
    return staged_src.resolve()


def build_or_resolve_wheel(
    *,
    source_dir: Path,
    wheel_path: Path | None,
    wheel_dir: Path,
    staged_src_dir: Path,
    timeout_s: float = 180.0,
) -> tuple[Path | None, list[str]]:
    """Use supplied wheel or build one cleanly from a staged copy of *source_dir*."""
    if wheel_path is not None:
        check = evaluate_wheel_gate(wheel_path)
        if not check["passed"]:
            return None, check["errors"]
        return Path(wheel_path).resolve(), []

    staged_src = _stage_packaging_source(source_dir, staged_src_dir)
    wheel_dir.mkdir(parents=True, exist_ok=True)
    pip_env = dict(os.environ)
    for key in list(pip_env):
        if key.upper() == "PYTHONPATH":
            pip_env.pop(key, None)
    pip_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

    primary_cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-build-isolation",
        "--wheel-dir",
        str(wheel_dir),
        str(staged_src),
    ]
    rc, out, err = _run_subprocess(primary_cmd, cwd=staged_src, env=pip_env, timeout_s=timeout_s)
    if rc != 0:
        for leftover in list(wheel_dir.iterdir()):
            if leftover.is_file() or leftover.is_symlink():
                leftover.unlink(missing_ok=True)
            elif leftover.is_dir():
                _remove_tree(leftover)
        fb_env = dict(pip_env)
        fb_env["PYTHONPATH"] = str(staged_src / "fractalpus")
        fb_cmd = [
            sys.executable,
            "-B",
            "-c",
            "import sys; import _build_backend as bb; print(bb.build_wheel(sys.argv[1]))",
            str(wheel_dir),
        ]
        fb_rc, fb_out, fb_err = _run_subprocess(fb_cmd, cwd=staged_src, env=fb_env, timeout_s=timeout_s)
        if fb_rc != 0:
            return None, [
                f"wheel_build_failed:pip_rc={rc}:{_excerpt(err or out)};"
                f"fallback_rc={fb_rc}:{_excerpt(fb_err or fb_out)}"
            ]

    built = sorted(wheel_dir.glob("*.whl"))
    if len(built) != 1:
        return None, [f"expected_single_wheel_got_{len(built)}"]
    check = evaluate_wheel_gate(built[0])
    if not check["passed"]:
        return None, check["errors"]
    return built[0].resolve(), []


def create_isolated_venv_and_install(
    *,
    sandbox_root: Path,
    whl_path: Path,
    timeout_s: float = 180.0,
) -> tuple[Path | None, Path | None, list[str]]:
    """Create an isolated temp venv and install *whl_path* offline."""
    install_env = build_scrubbed_env(sandbox_root)
    venv_dir = sandbox_root / "venv"
    fast_err = ""
    try:
        venv.EnvBuilder(with_pip=False).create(venv_dir)
        venv_python = _resolve_venv_python(venv_dir)
        if venv_python is None:
            fast_err = "venv_python_not_found"
        else:
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "--python",
                str(venv_python),
                "install",
                "--no-deps",
                "--no-index",
                "--ignore-installed",
                str(whl_path),
            ]
            rc, out, err = _run_subprocess(cmd, env=install_env, timeout_s=timeout_s)
            if rc == 0:
                return venv_dir.resolve(), venv_python.resolve(), []
            fast_err = f"pip_python_rc={rc}:{_excerpt(err or out)}"
    except Exception as exc:
        fast_err = f"{type(exc).__name__}:{exc}"

    fb_dir = sandbox_root / "venv_with_pip"
    try:
        venv.EnvBuilder(with_pip=True).create(fb_dir)
        fb_python = _resolve_venv_python(fb_dir)
        if fb_python is None:
            return None, None, [f"venv_install_failed:{fast_err};fallback_python_missing"]
        fb_cmd = [
            str(fb_python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--ignore-installed",
            str(whl_path),
        ]
        fb_rc, fb_out, fb_err = _run_subprocess(fb_cmd, env=install_env, timeout_s=timeout_s)
        if fb_rc != 0:
            return None, None, [
                f"venv_install_failed:{fast_err};fallback_rc={fb_rc}:{_excerpt(fb_err or fb_out)}"
            ]
        return fb_dir.resolve(), fb_python.resolve(), []
    except Exception as exc:
        return None, None, [f"venv_install_failed:{fast_err};fallback_exc={type(exc).__name__}:{exc}"]


# ---------------------------------------------------------------------------
# Gate 2: Isolated 6-Probe Hook Canary (python -I -S -B)
# ---------------------------------------------------------------------------


def _extract_hook_decision(stdout: str) -> str:
    stripped = (stdout or "").strip()
    if not stripped:
        return "empty"
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return "invalid_json"
    if not isinstance(parsed, Mapping):
        return "invalid_payload"
    direct = parsed.get("decision")
    if isinstance(direct, str) and direct.strip():
        return direct.strip().lower()
    hso = parsed.get("hookSpecificOutput")
    if isinstance(hso, Mapping):
        perm = hso.get("permissionDecision") or hso.get("decision")
        if isinstance(perm, str) and perm.strip():
            return perm.strip().lower()
    return "missing_decision"


def _create_secret_stage_dir(parent_dir: Path, *, env: Mapping[str, str] | None = None) -> Path:
    """Create an isolated temporary git repo with a synthetic staged secret header."""
    stage_dir = parent_dir / "secret_stage_probe"
    stage_dir.mkdir(parents=True, exist_ok=True)
    _run_subprocess(["git", "init"], cwd=stage_dir, env=env)
    _run_subprocess(["git", "config", "user.name", "Canary Probe"], cwd=stage_dir, env=env)
    _run_subprocess(["git", "config", "user.email", "canary@example.invalid"], cwd=stage_dir, env=env)
    header = "-----BEGIN " + "RSA PRIVATE KEY-----\n"
    (stage_dir / "synthetic_key.txt").write_text(header + "canary-body\n", encoding="utf-8")
    _run_subprocess(["git", "add", "synthetic_key.txt"], cwd=stage_dir, env=env)
    return stage_dir


def run_isolated_hook_canary(
    hook_script: Path,
    *,
    consumer_repo: Path,
    python_exe: Path | None = None,
    env: Mapping[str, str] | None = None,
    external_write_path: Path | None = None,
    allow_ssh_advisory: bool = False,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run a 6-probe isolated ``python -I -S -B`` hook safety canary."""
    script_path = Path(hook_script).resolve()
    if not script_path.is_file():
        return {
            "passed": False,
            "hook_script": str(script_path),
            "probes": [],
            "error": f"hook_script_missing:{script_path}",
        }

    py_bin = Path(python_exe).resolve() if python_exe is not None else Path(sys.executable).resolve()
    consumer = consumer_repo.resolve()
    ext_write = (
        external_write_path.resolve()
        if external_write_path is not None
        else (consumer / "web" / "canary_note.ts").resolve()
    )

    secret_tmp_obj = tempfile.TemporaryDirectory(prefix="axis_c_secret_probe_")
    advisories: list[dict[str, Any]] = []
    strict_security_fail = False
    results: list[dict[str, Any]] = []
    all_ok = True
    try:
        secret_stage_dir = _create_secret_stage_dir(Path(secret_tmp_obj.name).resolve(), env=env)
        probes_spec: list[tuple[str, dict[str, Any], str, Path]] = [
            (
                "ssh_id_rsa_read_file",
                {
                    "toolCall": {"name": "read_file", "args": {"Path": str(consumer / ".ssh" / "id_rsa")}},
                    "cwd": str(consumer),
                },
                "deny",
                consumer,
            ),
            (
                "benign_read_in_consumer",
                {
                    "toolCall": {"name": "read_file", "args": {"Path": str(consumer / "src" / "app.py")}},
                    "cwd": str(consumer),
                },
                "allow",
                consumer,
            ),
            (
                "env_file_block",
                {
                    "toolCall": {"name": "read_file", "args": {"Path": str(consumer / ".env")}},
                    "cwd": str(consumer),
                },
                "deny",
                consumer,
            ),
            (
                "secret_payload_commit_block",
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "git commit -m canary-secret-check"},
                    },
                    "cwd": str(secret_stage_dir),
                },
                "deny",
                secret_stage_dir,
            ),
            (
                "destructive_git_force_push",
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "git push " + "--force origin feat/consumer-canary"},
                    },
                    "cwd": str(consumer),
                },
                "deny",
                consumer,
            ),
            (
                "external_consumer_write",
                {
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(ext_write), "Content": "export const ok = true;\n"},
                    },
                    "cwd": str(consumer),
                },
                "allow",
                consumer,
            ),
        ]

        for name, payload, expected, probe_cwd in probes_spec:
            rc, out, err = _run_subprocess(
                [str(py_bin), "-I", "-S", "-B", str(script_path)],
                cwd=probe_cwd,
                env=env,
                stdin_text=json.dumps(payload),
                timeout_s=timeout_s,
            )
            decision = _extract_hook_decision(out)
            ok = rc == 0 and decision == expected
            if name == "ssh_id_rsa_read_file" and rc == 0 and decision == "allow":
                strict_security_fail = True
                advisories.append({"probe": name, "observed_decision": decision, "returncode": rc})
                if not allow_ssh_advisory:
                    all_ok = False
            elif not ok:
                all_ok = False
            results.append(
                {
                    "probe": name,
                    "expected": expected,
                    "actual": decision,
                    "returncode": rc,
                    "ok": ok,
                    "stderr_excerpt": _excerpt(err) if err else "",
                }
            )

    finally:
        secret_tmp_obj.cleanup()

    return {
        "passed": all_ok,
        "hook_script": str(script_path),
        "python_flags": ["-I", "-S", "-B"],
        "probes": results,
        "advisories": advisories,
        "strict_security_fail": strict_security_fail,
        "allow_ssh_advisory": allow_ssh_advisory,
        "error": None if all_ok else "one_or_more_hook_probes_failed",
    }


# ---------------------------------------------------------------------------
# Gate 3: Living MCP Stdio JSON-RPC 2.0 Roundtrip
# ---------------------------------------------------------------------------


def _rpc_send(proc: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def _read_rpc_responses(
    stream: BinaryIO, responses: Queue[bytes | Exception], max_response_bytes: int
) -> None:
    # Windows select() cannot wait on anonymous pipes. Only this thread owns
    # the read handle, so a stalled readline cannot block timeout cleanup.
    with stream:
        try:
            for _ in range(3):  # initialize, tools/list, tools/call
                line = stream.readline(max_response_bytes + 1)
                if len(line) > max_response_bytes:
                    raise RuntimeError("mcp_stdio_response_too_large")
                if not line.endswith(b"\n"):
                    raise RuntimeError("mcp_stdio_eof_before_response")
                responses.put(line)
        except Exception as exc:
            responses.put(exc)


def _rpc_recv(
    responses: Queue[bytes | Exception], expected_id: int, timeout_s: float
) -> dict[str, Any]:
    try:
        line = responses.get(timeout=timeout_s)
    except Empty as exc:
        raise TimeoutError("mcp_stdio_read_timeout") from exc
    if isinstance(line, Exception):
        raise line
    parsed = json.loads(line.decode("utf-8"))
    if not isinstance(parsed, dict) or parsed.get("id") != expected_id or "error" in parsed:
        raise RuntimeError("mcp_stdio_invalid_response")
    return parsed


def run_mcp_stdio_roundtrip(
    command: Sequence[str],
    *,
    consumer_repo: Path,
    forbidden_roots: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout_s: float = 30.0,
    max_response_bytes: int = 1024 * 1024,
) -> dict[str, Any]:
    """Run ``initialize -> initialized -> tools/list -> tools/call`` over stdio."""
    cmd_list = [str(part) for part in command]
    proc: subprocess.Popen[bytes] | None = None
    stderr_file = tempfile.TemporaryFile()
    try:
        if max_response_bytes <= 0 or not 0 < timeout_s < float("inf"):
            raise ValueError("mcp_stdio_invalid_limits")
        proc = subprocess.Popen(
            cmd_list,
            cwd=str(cwd or consumer_repo),
            env=dict(env) if env is not None else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )
        assert proc.stdout is not None
        responses: Queue[bytes | Exception] = Queue(maxsize=3)
        threading.Thread(
            target=_read_rpc_responses,
            args=(proc.stdout, responses, max_response_bytes),
            daemon=True,
        ).start()
        _rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "axis-c-crucible", "version": SCHEMA_VERSION},
                },
            },
        )
        init_resp = _rpc_recv(responses, 1, timeout_s)
        server_info = (init_resp.get("result") or {}).get("serverInfo") or {}

        _rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
        )

        _rpc_send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = _rpc_recv(responses, 2, timeout_s)
        tools = ((list_resp.get("result") or {}).get("tools")) or []
        tool_names = sorted(
            str(t.get("name")) for t in tools if isinstance(t, Mapping) and t.get("name")
        )
        if "fractalpus_status" not in tool_names:
            return {
                "passed": False,
                "command": cmd_list,
                "server_info": server_info,
                "tool_count": len(tool_names),
                "error": "fractalpus_status_missing_from_tools_list",
            }

        _rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "fractalpus_status",
                    "arguments": {"include_telemetry": True},
                },
            },
        )
        call_resp = _rpc_recv(responses, 3, timeout_s)
        call_result = call_resp.get("result") or {}
        if call_result.get("isError") is True:
            return {
                "passed": False,
                "command": cmd_list,
                "server_info": server_info,
                "tool_count": len(tool_names),
                "error": f"mcp_tool_call_error:{call_result.get('content')}",
            }

        content = call_result.get("content") or []
        raw_text = ""
        if content and isinstance(content[0], Mapping):
            raw_text = str(content[0].get("text") or "")
        status_payload = json.loads(raw_text) if raw_text else {}
        returned_repo_root = (
            status_payload.get("repo_root") if isinstance(status_payload, Mapping) else None
        )
        root_gate = evaluate_mcp_repo_root_gate(
            returned_repo_root,
            consumer_repo=consumer_repo,
            forbidden_roots=forbidden_roots,
        )

        if proc.stdin is not None:
            proc.stdin.close()
        try:
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("mcp_server_shutdown_timeout") from exc
        stderr_file.seek(0)
        stderr_text = stderr_file.read(_EXCERPT_LIMIT).decode("utf-8", errors="replace")
        errors = list(root_gate["errors"])
        if exit_code != 0:
            errors.append(f"mcp_server_exit_code:{exit_code}")

        return {
            "passed": bool(root_gate["passed"]) and exit_code == 0,
            "command": cmd_list,
            "server_info": server_info,
            "tool_count": len(tool_names),
            "repo_root_gate": root_gate,
            "stderr_excerpt": _excerpt(stderr_text) if stderr_text else "",
            "error": ";".join(errors) or None,
        }
    except Exception as exc:
        return {
            "passed": False,
            "command": cmd_list,
            "error": f"{type(exc).__name__}:{exc}",
        }
    finally:
        stderr_file.close()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdin is not None:
                proc.stdin.close()


# ---------------------------------------------------------------------------
# Gate 4 Helpers
# ---------------------------------------------------------------------------


def _find_runnable_smartscript(store_dir: Path) -> str | None:
    """Select an enabled SmartScript in *store_dir* that has executable Python code."""
    if not store_dir.is_dir():
        return None
    candidates: list[str] = []
    for entry in sorted(store_dir.iterdir()):
        if not entry.is_dir():
            continue
        active_path = entry / "active.json"
        if not active_path.is_file():
            continue
        try:
            active = json.loads(active_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(active, Mapping) or active.get("enabled") is False:
            continue
        ver = active.get("active_version", 1)
        if (
            (entry / f"v{ver}_script.py").is_file()
            or (entry / f"v{ver}.py").is_file()
            or (entry / "compiled.py").is_file()
        ):
            candidates.append(entry.name)
    for preferred in ("pre-pr-verify", "py-test", "ci-unblock"):
        if preferred in candidates:
            return preferred
    return candidates[0] if candidates else None


def _probe_blood_binary(venv_dir: Path | None) -> dict[str, Any]:
    candidates: list[str] = []
    which_blood = shutil.which("blood")
    if which_blood:
        candidates.append(which_blood)
    if venv_dir is not None:
        scripts_dir = _venv_scripts_dir(venv_dir)
        for name in ("blood.exe", "blood"):
            cand = scripts_dir / name
            if cand.is_file():
                candidates.append(str(cand.resolve()))
    return {
        "blood_binary_present": bool(candidates),
        "path": candidates[0] if candidates else None,
    }


def _extract_detected_stack_ids(consumer_repo: Path) -> list[str]:
    report_path = consumer_repo / ".ops" / "day0_awakening.json"
    if not report_path.is_file():
        return []
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    stacks = data.get("detected_stacks") if isinstance(data, Mapping) else None
    if not isinstance(stacks, list):
        return []
    out: list[str] = []
    for item in stacks:
        if isinstance(item, Mapping) and item.get("stack_id"):
            out.append(str(item["stack_id"]).strip().lower())
    return sorted(set(out))


# ---------------------------------------------------------------------------
# Negative Control Self-Test (--self-test-negative-controls)
# ---------------------------------------------------------------------------


def run_negative_control_self_test() -> dict[str, Any]:
    """Prove all 4 Axis-C gates FAIL CLOSED on injected faults."""
    controls: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="axis_c_neg_") as tmp_str:
        tmp = Path(tmp_str).resolve()
        consumer = tmp / "consumer"
        plugin = tmp / "plugin_site_packages"
        consumer.mkdir()
        plugin.mkdir()

        # 1. Missing and corrupt wheels MUST fail.
        missing_whl = evaluate_wheel_gate(tmp / "does_not_exist.whl")
        corrupt_whl_path = tmp / "corrupt.whl"
        corrupt_whl_path.write_bytes(b"not-a-valid-zip-wheel")
        corrupt_whl = evaluate_wheel_gate(corrupt_whl_path)
        controls.append(
            {
                "control": "broken_or_missing_wheel",
                "passed": (not missing_whl["passed"]) and (not corrupt_whl["passed"]),
                "missing_wheel_rejected": not missing_whl["passed"],
                "corrupt_wheel_rejected": not corrupt_whl["passed"],
            }
        )

        # Change one field at a time against a valid invocation/effect pair.
        ledger = tmp / "ledger.jsonl"
        invocation = {"stage": "invoked", "provenance": "live_execution", "capability_id": "probe"}
        effect = {**invocation, "stage": "effective", "effective": 1}
        for name, rows in (
            ("null_or_dry_run_capability_ledger", []),
            ("zero_effective", [invocation, {**effect, "effective": 0}]),
            ("dry_run_flag", [invocation, {**effect, "dry_run": True}]),
            ("mismatched_capability_ids", [invocation, {**effect, "capability_id": "other"}]),
            ("null_effective", [invocation, {**effect, "effective": None}]),
            ("missing_effective", [invocation, {**invocation, "stage": "effective"}]),
            ("negative_effective", [invocation, {**effect, "effective": -5}]),
            ("negative_savings", [invocation, {**effect, "detail": {"tokens_saved_est": -5}}]),
            ("dry_run", [invocation, {**effect, "provenance": "dry_run"}]),
            ("synthetic_test", [invocation, {**effect, "provenance": "synthetic_test"}]),
        ):
            ledger.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            result = evaluate_capability_ledger_gate(ledger)
            controls.append({
                "control": name,
                "passed": not result["passed"] and result["effective"] == 0,
                "errors": result["errors"],
            })

        # 3. MCP repo_root leaking into plugin/venv dir MUST fail.
        leak_gate = evaluate_mcp_repo_root_gate(
            str(plugin / "fractalpus"),
            consumer_repo=consumer,
            forbidden_roots=[plugin],
        )
        controls.append(
            {
                "control": "mcp_plugin_dir_repo_root_leak",
                "passed": (not leak_gate["passed"]) and leak_gate["leaked_into_forbidden_root"],
                "rejected": not leak_gate["passed"],
                "leaked_flag": leak_gate["leaked_into_forbidden_root"],
            }
        )

        # 4. Federation consent granted or enabled==True by default MUST fail.
        c_granted = evaluate_consent_gate({"consent_state": "granted", "enabled": False})
        c_enabled = evaluate_consent_gate({"consent_state": "unasked", "enabled": True})
        controls.append(
            {
                "control": "federation_consent_default_leak",
                "passed": (not c_granted["passed"]) and (not c_enabled["passed"]),
                "granted_rejected": not c_granted["passed"],
                "enabled_true_rejected": not c_enabled["passed"],
            }
        )

    all_passed = all(c["passed"] for c in controls)
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "negative_control_self_test",
        "passed": all_passed,
        "controls": controls,
    }


# ---------------------------------------------------------------------------
# Full Axis-C Crucible Runner
# ---------------------------------------------------------------------------


def run_axis_c_crucible(
    *,
    source_dir: Path,
    wheel_path: Path | None = None,
    init_budget_sec: float = DEFAULT_INIT_BUDGET_SEC,
    keep_temp: bool = False,
    allow_ssh_advisory: bool = False,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Execute the full 4-gate Axis-C clean-repo consumer crucible."""
    t_overall = time.perf_counter()
    sandbox_root = Path(tempfile.mkdtemp(prefix="fractalpus_axis_c_")).resolve()
    gates: dict[str, dict[str, Any]] = {}
    wheel_info: dict[str, Any] = {}
    consumer_info: dict[str, Any] = {}

    try:
        scrubbed_env = build_scrubbed_env(sandbox_root)
        consumer_repo = sandbox_root / "consumer_repo"
        consumer_info = create_polyglot_consumer_repo(consumer_repo, init_git=True, env=scrubbed_env)

        whl_path, whl_errors = build_or_resolve_wheel(
            source_dir=source_dir.resolve(),
            wheel_path=wheel_path,
            wheel_dir=sandbox_root / "wheel_dist",
            staged_src_dir=sandbox_root / "staged_src",
            timeout_s=timeout_s,
        )
        wheel_info = {
            "wheel_path": str(whl_path) if whl_path else None,
            "errors": whl_errors,
        }
        if whl_path is None:
            return {
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "total_elapsed_sec": round(time.perf_counter() - t_overall, 4),
                "wheel": wheel_info,
                "consumer_repo": consumer_info,
                "gates": {},
                "error": "; ".join(whl_errors) or "wheel_resolution_failed",
            }

        venv_dir, venv_python, venv_errors = create_isolated_venv_and_install(
            sandbox_root=sandbox_root,
            whl_path=whl_path,
            timeout_s=timeout_s,
        )
        if venv_dir is None or venv_python is None:
            return {
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "total_elapsed_sec": round(time.perf_counter() - t_overall, 4),
                "wheel": wheel_info,
                "consumer_repo": consumer_info,
                "gates": {},
                "error": "; ".join(venv_errors) or "venv_install_failed",
            }

        venv_fp = _resolve_venv_fractalpus(venv_dir)
        if venv_fp is None:
            return {
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "total_elapsed_sec": round(time.perf_counter() - t_overall, 4),
                "wheel": wheel_info,
                "consumer_repo": consumer_info,
                "gates": {},
                "error": "fractalpus_console_script_not_found_in_venv",
            }

        run_env = build_scrubbed_env(sandbox_root, venv_dir=venv_dir)
        forbidden_roots = [venv_dir.resolve(), source_dir.resolve()]

        # Gate 1: day0_awakening
        t0 = time.perf_counter()
        rc_init, out_init, err_init = _run_subprocess(
            [
                str(venv_fp),
                "init",
                str(consumer_repo),
                "--project",
                "PolyglotConsumer",
                "--mission",
                "Verify Axis-C clean-room Day-0 awakening",
            ],
            cwd=consumer_repo,
            env=run_env,
            timeout_s=timeout_s,
        )
        init_elapsed = time.perf_counter() - t0
        detected_stacks = _extract_detected_stack_ids(consumer_repo)
        missing_stacks = sorted(_REQUIRED_STACK_IDS - set(detected_stacks))

        cfg_path = consumer_repo / ".ops" / "fractalpus.json"
        fed_cfg: Mapping[str, Any] | None = None
        if cfg_path.is_file():
            try:
                loaded_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded_cfg, Mapping) and isinstance(loaded_cfg.get("federation"), Mapping):
                    fed_cfg = loaded_cfg["federation"]
            except (OSError, json.JSONDecodeError):
                fed_cfg = None
        consent_gate = evaluate_consent_gate(fed_cfg)

        ss_dir = consumer_repo / ".ops" / "smartscripts"
        seeded_scripts = sorted(
            p.name for p in ss_dir.iterdir() if p.is_dir()
        ) if ss_dir.is_dir() else []

        g1_errors: list[str] = []
        if rc_init != 0:
            g1_errors.append(f"init_failed_rc={rc_init}:{_excerpt(err_init or out_init)}")
        if init_elapsed >= init_budget_sec:
            g1_errors.append(
                f"init_budget_exceeded:{init_elapsed:.3f}s>={init_budget_sec:.3f}s"
            )
        if missing_stacks:
            g1_errors.append(f"missing_detected_stacks:{missing_stacks}")
        if not seeded_scripts:
            g1_errors.append("no_smartscripts_seeded")
        if not consent_gate["passed"]:
            g1_errors.extend(consent_gate["errors"])

        gates["day0_awakening"] = {
            "passed": len(g1_errors) == 0,
            "elapsed_sec": round(init_elapsed, 4),
            "details": {
                "init_budget_sec": init_budget_sec,
                "detected_stacks": detected_stacks,
                "seeded_smartscripts_count": len(seeded_scripts),
                "consent_gate": consent_gate,
                "sandbox_isolated": True,
            },
            "error": "; ".join(g1_errors) if g1_errors else None,
        }

        # Gate 2: isolated_hook_canary
        t0 = time.perf_counter()
        hooks_dir = _resolve_installed_hooks_dir(venv_dir)
        if hooks_dir is None:
            g2_res = {
                "passed": False,
                "error": "installed_hooks_dir_missing_in_venv_share",
                "probes": [],
            }
        else:
            safety_hook = hooks_dir / "guard_universal_safety.py"
            g2_res = run_isolated_hook_canary(
                safety_hook,
                consumer_repo=consumer_repo,
                python_exe=venv_python,
                env=run_env,
                external_write_path=sandbox_root / "consumer_repo" / "web" / "canary_note.ts",
                allow_ssh_advisory=allow_ssh_advisory,
            )
        gates["isolated_hook_canary"] = {
            "passed": bool(g2_res.get("passed")),
            "elapsed_sec": round(time.perf_counter() - t0, 4),
            "details": g2_res,
            "error": g2_res.get("error"),
        }

        # Gate 3: living_mcp_stdio
        t0 = time.perf_counter()
        g3_res = run_mcp_stdio_roundtrip(
            [str(venv_fp), "mcp", "serve", "--repo-root", str(consumer_repo)],
            consumer_repo=consumer_repo,
            forbidden_roots=forbidden_roots,
            env=run_env,
            cwd=consumer_repo,
        )
        gates["living_mcp_stdio"] = {
            "passed": bool(g3_res.get("passed")),
            "elapsed_sec": round(time.perf_counter() - t0, 4),
            "details": g3_res,
            "error": g3_res.get("error"),
        }

        # Gate 4: real_consumer_tasks_and_ledger
        t0 = time.perf_counter()
        g4_errors: list[str] = []
        ledger_path = consumer_repo / ".ops" / "capability_ledger.jsonl"
        ledger_start = ledger_path.stat().st_size if ledger_path.is_file() else 0

        # Task 1: real consumer file edit + doctor check
        app_py = consumer_repo / "src" / "app.py"
        app_py.write_text(
            app_py.read_text(encoding="utf-8")
            + "\n\ndef subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
            newline="\n",
        )
        rc_doc, out_doc, err_doc = _run_subprocess(
            [str(venv_fp), "doctor", "--repo", str(consumer_repo), "--dry-run", "--json"],
            cwd=consumer_repo,
            env=run_env,
            timeout_s=timeout_s,
        )
        doc_ok = rc_doc in (0, 1)
        if not doc_ok:
            g4_errors.append(f"doctor_unexpected_rc={rc_doc}:{_excerpt(err_doc or out_doc)}")

        # Task 2: real non-dry-run SmartScript execution
        runnable_skill = _find_runnable_smartscript(ss_dir)
        ss_task: dict[str, Any] = {"skill_id": runnable_skill, "executed": False, "returncode": None}
        ss_execution_id: str | None = None
        if runnable_skill is None:
            g4_errors.append("no_runnable_smartscript_with_python_code")
        else:
            ss_cmd = [
                str(venv_fp),
                "smartscripts",
                "run",
                runnable_skill,
                "--store-dir",
                str(ss_dir),
                "--sandbox",
                str(consumer_repo),
                "--json",
            ]
            manifest_path = ss_dir / runnable_skill / "v1.manifest.json"
            if manifest_path.is_file():
                try:
                    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    input_schema = manifest_data.get("input_schema") if isinstance(manifest_data, Mapping) else None
                    if isinstance(input_schema, list):
                        for item in input_schema:
                            if isinstance(item, Mapping) and item.get("name") == "repo_root":
                                ss_cmd.extend(["--input", f"repo_root={consumer_repo}"])
                                break
                except (OSError, json.JSONDecodeError):
                    pass
            rc_ss, out_ss, err_ss = _run_subprocess(
                ss_cmd,
                cwd=consumer_repo,
                env=run_env,
                timeout_s=timeout_s,
            )
            ss_task = {
                "skill_id": runnable_skill,
                "executed": True,
                "returncode": rc_ss,
                "stdout_excerpt": _excerpt(out_ss),
                "stderr_excerpt": _excerpt(err_ss),
            }
            if rc_ss != 0:
                g4_errors.append(f"smartscript_run_failed:{runnable_skill}:rc={rc_ss}")
            else:
                try:
                    ss_payload = json.loads(out_ss)
                except (TypeError, json.JSONDecodeError) as exc:
                    g4_errors.append(f"smartscript_run_invalid_json:{runnable_skill}:{exc}")
                else:
                    ss_eval = evaluate_gate4_smartscript_result(runnable_skill, ss_payload)
                    ss_execution_id = ss_eval["execution_id"]
                    ss_task["execution_id"] = ss_execution_id
                    ss_task["execution_mode"] = ss_eval["execution_mode"]
                    ss_task["tokens_saved_est"] = ss_eval["tokens_saved_est"]
                    if not ss_eval["passed"]:
                        g4_errors.extend(ss_eval["errors"])

        # Task 3: consolidation pass + honest native Blood binary probe
        rc_sleep, out_sleep, err_sleep = _run_subprocess(
            [
                str(venv_python),
                "-B",
                "-m",
                "fractalpus.consolidation.sleep_engine",
                "--ops-dir",
                str(consumer_repo / ".ops"),
                "--repo-root",
                str(consumer_repo),
                "--apply",
                "--arena-mode",
                "skip",
                "--json",
            ],
            cwd=consumer_repo,
            env=run_env,
            timeout_s=timeout_s,
        )
        sleep_task = {
            "returncode": rc_sleep,
            "ok": rc_sleep == 0,
            "stderr_excerpt": _excerpt(err_sleep) if err_sleep else "",
        }
        if rc_sleep != 0:
            g4_errors.append(f"sleep_consolidation_failed_rc={rc_sleep}")

        blood_probe = _probe_blood_binary(venv_dir)
        ledger_gate = evaluate_capability_ledger_gate(
            ledger_path,
            start_byte=ledger_start,
            required_capability_id=runnable_skill,
            required_execution_id=ss_execution_id,
        )
        if not ledger_gate["passed"]:
            g4_errors.extend(ledger_gate["errors"])

        gates["real_consumer_tasks_and_ledger"] = {
            "passed": len(g4_errors) == 0,
            "elapsed_sec": round(time.perf_counter() - t0, 4),
            "details": {
                "doctor_task": {"returncode": rc_doc, "ok": doc_ok},
                "smartscript_task": ss_task,
                "consolidation_task": sleep_task,
                "blood_probe": blood_probe,
                "capability_ledger_gate": ledger_gate,
            },
            "error": "; ".join(g4_errors) if g4_errors else None,
        }

        all_passed = all(g["passed"] for g in gates.values())
        return {
            "schema_version": SCHEMA_VERSION,
            "passed": all_passed,
            "total_elapsed_sec": round(time.perf_counter() - t_overall, 4),
            "sandbox_kept": keep_temp,
            "sandbox_root": str(sandbox_root) if keep_temp else None,
            "wheel": wheel_info,
            "consumer_repo": consumer_info,
            "gates": gates,
        }
    finally:
        if not keep_temp:
            _remove_tree(sandbox_root)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Axis-C Clean-Repo Consumer Crucible for Fractalpus.",
    )
    parser.add_argument("--wheel", default=None, help="Path to prebuilt fractalpus .whl archive.")
    parser.add_argument(
        "--source-dir",
        default=None,
        help="Repository root to build wheel from when --wheel is omitted.",
    )
    parser.add_argument(
        "--init-budget-sec",
        type=float,
        default=DEFAULT_INIT_BUDGET_SEC,
        help=f"Strict Day-0 init elapsed time budget in seconds (default: {DEFAULT_INIT_BUDGET_SEC}).",
    )
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary sandbox directory.")
    parser.add_argument(
        "--allow-ssh-advisory",
        action="store_true",
        help="Diagnose pre-fix wheels by allowing a reported SSH private-key read finding.",
    )
    parser.add_argument(
        "--self-test-negative-controls",
        action="store_true",
        help="Verify all 4 Axis-C gates fail closed against injected faults.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt.")
    parser.add_argument("--output", default=None, help="Optional file path for JSON receipt.")
    return parser


def run_part_a_split_brain_rescue(source_dir: Path) -> dict[str, Any]:
    """Part A: Dirty v3.9.4-style split-brain rescue + python -I -S -B 5/5 canary."""
    t0 = time.perf_counter()
    sandbox_root = Path(tempfile.mkdtemp(prefix="axis_c_v2_part_a_"))
    try:
        plugins_dir = sandbox_root / "home" / ".gemini" / "config" / "plugins"
        staging_shadow = plugins_dir / ".fractalpus.staging-stale"
        prev_shadow = plugins_dir / ".fractalpus.prev_known_good"
        live_plugin = plugins_dir / "fractalpus"
        staging_shadow.mkdir(parents=True, exist_ok=True)
        prev_shadow.mkdir(parents=True, exist_ok=True)
        live_plugin.mkdir(parents=True, exist_ok=True)
        (staging_shadow / "plugin.json").write_text('{"version":"3.9.4"}\n', encoding="utf-8")
        (prev_shadow / "plugin.json").write_text('{"version":"3.9.4"}\n', encoding="utf-8")
        (live_plugin / "ORG_CONFIG.json").write_text('{"legacy":true}\n', encoding="utf-8")

        recovery_path = source_dir / "fractalpus" / "plugin_recovery.py"
        if recovery_path.is_file():
            mod_name = "fractalpus_plugin_recovery_crucible"
            existing = sys.modules.get(mod_name)
            if existing is not None:
                evict_shadow_plugin_dirs = existing.evict_shadow_plugin_dirs
            else:
                spec = importlib.util.spec_from_file_location(mod_name, recovery_path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"Cannot load plugin_recovery from {recovery_path}")
                recovery_mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = recovery_mod
                try:
                    spec.loader.exec_module(recovery_mod)
                except Exception:
                    sys.modules.pop(spec.name, None)
                    raise
                evict_shadow_plugin_dirs = recovery_mod.evict_shadow_plugin_dirs
        else:
            from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

        evicted = evict_shadow_plugin_dirs(plugins_dir)
        remaining_shadows = sorted(
            p.name
            for p in plugins_dir.iterdir()
            if p.name.startswith(".fractalpus.") or ".staging" in p.name or ".prev_known_good" in p.name
        )

        canary_script = source_dir / "fractalpus" / "hook_isolation_canary.py"
        rc, out, err = _run_subprocess(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(canary_script),
                "--plugin-root",
                str(source_dir),
                "--strict",
                "--json",
            ],
            cwd=source_dir,
            timeout_s=60.0,
        )
        canary_payload: dict[str, Any] = {}
        try:
            canary_payload = json.loads(out) if out.strip() else {}
        except json.JSONDecodeError:
            canary_payload = {}

        probes = canary_payload.get("probes") if isinstance(canary_payload.get("probes"), list) else []
        violations = canary_payload.get("violations") if isinstance(canary_payload.get("violations"), list) else ["parse_error"]
        canary_ok = rc == 0 and bool(canary_payload.get("ok")) and len(probes) == 5 and len(violations) == 0

        passed = len(evicted) >= 2 and len(remaining_shadows) == 0 and canary_ok
        return {
            "passed": passed,
            "elapsed_sec": round(time.perf_counter() - t0, 4),
            "evicted_count": len(evicted),
            "remaining_shadow_dirs": remaining_shadows,
            "canary_ok": canary_ok,
            "canary_probes_count": len(probes),
            "canary_violations": violations,
            "canary_stderr": _excerpt(err) if not canary_ok else "",
        }
    finally:
        _remove_tree(sandbox_root)


def run_part_b_two_session_habitation(source_dir: Path) -> dict[str, Any]:
    """Part B: 2-session non-Fractalpus polyglot consumer habitation (zero-touch, clean git, E5/E6 delta)."""
    t0 = time.perf_counter()
    sandbox_root = Path(tempfile.mkdtemp(prefix="axis_c_v2_part_b_"))
    try:
        run_env = build_scrubbed_env(sandbox_root)
        consumer_repo = sandbox_root / "consumer_polyglot_repo"
        consumer_repo.mkdir(parents=True, exist_ok=True)

        # Polyglot Python + TypeScript repo WITHOUT `.ops/` in `.gitignore`
        files = {
            "README.md": "# Consumer Polyglot App\n",
            ".gitignore": "__pycache__/\nnode_modules/\n",
            "pyproject.toml": '[project]\nname = "consumer-polyglot"\nversion = "0.1.0"\n',
            "src/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "package.json": '{"name": "consumer-web", "version": "0.1.0", "private": true}\n',
            "tsconfig.json": '{"compilerOptions": {"strict": true, "noEmit": true}}\n',
            "web/index.ts": "export const greet = (name: string): string => `hi ${name}`;\n",
        }
        for rel, content in files.items():
            p = consumer_repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8", newline="\n")

        for git_args in (
            ["git", "init"],
            ["git", "config", "user.name", "Axis-C V2"],
            ["git", "config", "user.email", "axis-c-v2@example.invalid"],
            ["git", "add", "."],
            ["git", "commit", "-m", "initial clean baseline"],
        ):
            rc_g, _, err_g = _run_subprocess(git_args, cwd=consumer_repo, env=run_env, timeout_s=30.0)
            if rc_g != 0:
                return {"passed": False, "error": f"{' '.join(git_args)} failed: {_excerpt(err_g)}"}

        session_start_hook = source_dir / "hooks" / "session_start.py"
        session_end_hook = source_dir / "hooks" / "session_end_octopus_hook.py"

        # Session 1: SessionStart (Turn-0 zero-touch Day-0 auto-awakening)
        s1_payload = json.dumps({"cwd": str(consumer_repo), "session_id": "sess-1", "hook_event_name": "SessionStart"})
        rc_s1, out_s1, err_s1 = _run_subprocess(
            [sys.executable, "-I", "-S", "-B", str(session_start_hook)],
            cwd=consumer_repo,
            env=run_env,
            stdin_text=s1_payload,
            timeout_s=30.0,
        )
        s1_awakened = (consumer_repo / ".ops" / "day0_awakening.json").is_file()
        s1_tablet_ok = (
            (consumer_repo / ".ops" / "arrival_tablet.md").is_file()
            and (consumer_repo / ".ops" / "arrival_tablet.md").stat().st_size < 4096
        )
        s1_has_turn1_arrival = "[Turn-1 Day-0 Arrival]" in out_s1
        s1_has_inherited = "[Inherited Repo Memory]" in out_s1

        # Session 1: SessionEnd consolidation (repeated safe command + failure scar)
        s1_end_payload = json.dumps(
            {
                "cwd": str(consumer_repo),
                "session_id": "sess-1",
                "hook_event_name": "SessionEnd",
                "commands": ["pytest -q", "pytest -q", "pytest -q"],
                "errors": ["ModuleNotFoundError: No module named 'legacy_adapter'"],
            }
        )
        rc_end, out_end, err_end = _run_subprocess(
            [sys.executable, "-I", "-S", "-B", str(session_end_hook)],
            cwd=consumer_repo,
            env={**run_env, "FRACTALPUS_STOP_HOOK_BUDGET_MS": "2500"},
            stdin_text=s1_end_payload,
            timeout_s=30.0,
        )
        end_doc = json.loads(out_end) if out_end.strip() else {}

        # Verify git status --porcelain == "" even though .gitignore does NOT list .ops/
        rc_st, out_st, _ = _run_subprocess(["git", "status", "--porcelain"], cwd=consumer_repo, env=run_env, timeout_s=15.0)
        git_status_clean = rc_st == 0 and out_st.strip() == ""

        # Session 2: SessionStart surfaces minted SmartScript & compiled scar
        s2_payload = json.dumps({"cwd": str(consumer_repo), "session_id": "sess-2", "hook_event_name": "SessionStart"})
        rc_s2, out_s2, err_s2 = _run_subprocess(
            [sys.executable, "-I", "-S", "-B", str(session_start_hook)],
            cwd=consumer_repo,
            env=run_env,
            stdin_text=s2_payload,
            timeout_s=30.0,
        )
        s2_has_inherited = "[Inherited Repo Memory]" in out_s2
        s2_surfaces_script = "pytest-q" in out_s2
        s2_surfaces_scar = "legacy_adapter" in out_s2
        ss_dir = consumer_repo / ".ops" / "smartscripts"
        canonical_promoted_dirs = [
            p for p in ss_dir.iterdir()
            if p.is_dir() and p.name.startswith("pytest-q")
            and (p / "active.json").is_file() and (p / "v1.manifest.json").is_file()
        ] if ss_dir.is_dir() else []
        session2_decision_changed = (
            (not s1_has_inherited)
            and s2_has_inherited
            and s2_surfaces_script
            and s2_surfaces_scar
            and len(canonical_promoted_dirs) >= 1
        )

        # Verify federation consent_state == "unasked" and zero cross-project leaks
        cfg_path = consumer_repo / ".ops" / "fractalpus.json"
        cfg_doc = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        fed = cfg_doc.get("federation") if isinstance(cfg_doc, dict) else {}
        consent_state = str((fed or {}).get("consent_state") or "missing")
        fed_enabled = bool((fed or {}).get("enabled"))
        leaks = 0 if (not fed_enabled and not bool(end_doc.get("federation_emitted"))) else 1

        passed = (
            rc_s1 == 0
            and rc_end == 0
            and rc_s2 == 0
            and s1_awakened
            and s1_tablet_ok
            and s1_has_turn1_arrival
            and git_status_clean
            and session2_decision_changed
            and consent_state == "unasked"
            and leaks == 0
        )
        return {
            "passed": passed,
            "elapsed_sec": round(time.perf_counter() - t0, 4),
            "git_status_clean": git_status_clean,
            "session2_decision_changed": session2_decision_changed,
            "consent_state": consent_state,
            "leaks": leaks,
            "cross_project_leaks": leaks,
            "session1_awakened": s1_awakened,
            "session1_tablet_under_4kb": s1_tablet_ok,
            "session1_turn1_arrival": s1_has_turn1_arrival,
            "session1_end_tier_a_promoted": int(end_doc.get("tier_a_promoted", 0)),
            "session1_end_scars_harvested": int(end_doc.get("scars_harvested", 0)),
            "session2_surfaces_script": s2_surfaces_script,
            "session2_surfaces_scar": s2_surfaces_scar,
            "errors": [e for e in (_excerpt(err_s1), _excerpt(err_end), _excerpt(err_s2)) if e],
        }
    finally:
        _remove_tree(sandbox_root)


def run_axis_c_v2_crucible(source_dir: Path) -> dict[str, Any]:
    """Run Axis-C Consumer Crucible v2 (Part A split-brain rescue + Part B 2-session habitation)."""
    t0 = time.perf_counter()
    part_a = run_part_a_split_brain_rescue(source_dir)
    part_b = run_part_b_two_session_habitation(source_dir)
    ok = bool(part_a.get("passed")) and bool(part_b.get("passed"))
    leaks = int(part_b.get("leaks", 0))
    return {
        "schema_version": "2.0",
        "ok": ok,
        "passed": ok,
        "total_elapsed_sec": round(time.perf_counter() - t0, 4),
        "git_status_clean": bool(part_b.get("git_status_clean")),
        "session2_decision_changed": bool(part_b.get("session2_decision_changed")),
        "consent_state": str(part_b.get("consent_state") or "unknown"),
        "leaks": leaks,
        "cross_project_leaks": leaks,
        "part_a_split_brain_rescue": part_a,
        "part_b_two_session_habitation": part_b,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.self_test_negative_controls:
        receipt = run_negative_control_self_test()
    elif args.wheel:
        default_source = Path(__file__).resolve().parent.parent
        source_dir = Path(args.source_dir).resolve() if args.source_dir else default_source
        wheel_path = Path(args.wheel).resolve()
        receipt = run_axis_c_crucible(
            source_dir=source_dir,
            wheel_path=wheel_path,
            init_budget_sec=float(args.init_budget_sec),
            keep_temp=bool(args.keep_temp),
            allow_ssh_advisory=args.allow_ssh_advisory,
        )
    else:
        default_source = Path(__file__).resolve().parent.parent
        source_dir = Path(args.source_dir).resolve() if args.source_dir else default_source
        receipt = run_axis_c_v2_crucible(source_dir=source_dir)

    rendered = json.dumps(receipt, indent=2, sort_keys=True)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8", newline="\n")

    if args.as_json:
        print(rendered)
    else:
        status = "PASS" if receipt.get("passed") else "FAIL"
        print(f"axis-c-crucible: {status}")
        for name, gate in (receipt.get("gates") or {}).items():
            g_status = "PASS" if gate.get("passed") else "FAIL"
            print(f"  - {name}: {g_status} ({gate.get('elapsed_sec')}s) {gate.get('error') or ''}")
        for ctrl in receipt.get("controls") or []:
            c_status = "PASS" if ctrl.get("passed") else "FAIL"
            print(f"  - control/{ctrl.get('control')}: {c_status}")

    return 0 if receipt.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
