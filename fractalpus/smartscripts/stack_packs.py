"""Stack-Aware 3-Gear Composable SmartScript Packs for Fractalpus.

Pure Python 3.10+ stdlib with ARMOR anti-flattening 3-gear envelopes
(S0 deterministic + S1 hosted Jev calibrated gating + S2 DeepSeek
reasoning/healing + programmatic subscription harnesses ``codex_astra`` /
``gemini_cli``) and honest fail-closed ``depot://`` tier receipts.
Provides:
- Self-registering Godot stack adapter cell (``ensure_godot_adapter_registered``).
- Deterministic repository stack detection (``detect_repo_stacks``).
- 5 stack-aware SmartScript pack specifications (``STACK_PACK_SPECS``) and
  direct CLI/Python execution (``execute_stack_pack``, ``main``).
- SHA-256-sealed manifest/script materialization with idempotent & stale
  built-in refresh semantics (``build_stack_pack_manifest``,
  ``materialize_stack_packs``).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from fractalpus import capability_discovery
from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    SkillCondition,
    _utc_now_iso,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.fleet_ops import _seed_manifest_payload
from fractalpus.smartscripts.pack_loader import load_declarative_packs_in_category
from fractalpus.stack_profiler import profile_repo
from fractalpus.stack_profiler.adapters import (
    RepoSnapshot,
    StackDetection,
    get_registered_adapters,
    register_stack_adapter,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

__all__ = [
    "CANONICAL_STACK_ORDER",
    "PYTHON_MANIFEST_FILENAMES",
    "STACK_PACK_DEPOT_URIS",
    "STACK_PACK_S2_MODEL",
    "STACK_PACK_SPECS",
    "STACK_PACK_SUBSCRIPTION_HARNESSES",
    "STACK_TO_PACK_SKILL_ID",
    "StackPackSpec",
    "build_stack_pack_manifest",
    "build_stack_pack_three_gear_envelope",
    "detect_repo_stacks",
    "ensure_godot_adapter_registered",
    "execute_stack_pack",
    "main",
    "materialize_stack_packs",
    "resolve_stack_pack_tier_receipt",
]

STACK_PACK_S2_MODEL = "deepseek-v4.1-flash-1214:floor"
STACK_PACK_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("codex_astra", "gemini_cli")
STACK_PACK_DEPOT_URIS: tuple[str, ...] = (
    "depot://meta/do",
    "depot://meta/smartscript-composer",
    "depot://hunter/three_gear_shift_pulse",
)
_CLOUD_KEY_ENV_NAMES: tuple[str, ...] = (
    "JEV_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
)


def build_stack_pack_three_gear_envelope() -> dict[str, Any]:
    """Return the canonical 3-gear ARMOR anti-flattening envelope for stack packs."""
    return {
        "cognitive_architecture": "three_gear_composable",
        "s0": {"engine": "blood_or_python_deterministic", "role": "structural_validation"},
        "s1": {"model": MODEL_SLUG_JEV_1_16_0, "role": "calibrated_gating"},
        "s2": {"model": STACK_PACK_S2_MODEL, "role": "reasoning_and_healing"},
        "subscription_harnesses": list(STACK_PACK_SUBSCRIPTION_HARNESSES),
        "depot_uris": list(STACK_PACK_DEPOT_URIS),
        "armor_envelope": {
            "anti_flattening": True,
            "require_honest_tier_receipt": True,
            "allow_offline_s0_only_as_live": False,
        },
    }


def resolve_stack_pack_tier_receipt(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed, honest tier receipt for stack pack execution."""
    source = os.environ if env is None else env
    available_keys = [name for name in _CLOUD_KEY_ENV_NAMES if str(source.get(name, "")).strip()]
    available_harnesses = [
        harness
        for harness, binary in (("codex_astra", "codex"), ("gemini_cli", "gemini"))
        if shutil.which(binary) is not None
    ]
    tiers_available: list[str] = ["s0_deterministic"]
    if "JEV_API_KEY" in available_keys:
        tiers_available.append("s1_jev")
    if "OPENROUTER_API_KEY" in available_keys:
        tiers_available.append("s2_deepseek")
    if available_harnesses:
        tiers_available.append("subscription_harness")

    online = bool(
        "JEV_API_KEY" in available_keys
        or "OPENROUTER_API_KEY" in available_keys
        or "GEMINI_API_KEY" in available_keys
        or available_harnesses
    )
    return {
        "depot_uris": list(STACK_PACK_DEPOT_URIS),
        "online": online,
        "mode": "online_three_gear" if online else "offline_fail_closed",
        "available_keys": available_keys,
        "available_harnesses": available_harnesses,
        "tiers_available": tiers_available,
        "tiers_executed": ["s0_deterministic"],
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": STACK_PACK_S2_MODEL,
        "fail_closed_reason": (
            None
            if online
            else "No live cloud API keys (JEV_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY) "
            "or subscription harnesses (codex_astra, gemini_cli) detected; S1/S2 not fabricated."
        ),
    }

CANONICAL_STACK_ORDER: tuple[str, ...] = (
    "python",
    "rust",
    "typescript",
    "godot",
    "blood",
)

PYTHON_MANIFEST_FILENAMES: tuple[str, ...] = tuple(
    getattr(
        capability_discovery,
        "FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P",
        ("pyproject.toml", "requirements.txt", "setup.cfg", "setup.py"),
    )
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
    }
)

_GODOT_CONFIG_VERSION_RE = re.compile(r"^\s*config_version\s*=\s*\d+", re.MULTILINE)
_GODOT_APPLICATION_RE = re.compile(r"^\s*\[application\]\s*$", re.MULTILINE)
_GODOT_CONFIG_NAME_RE = re.compile(r"^\s*config/name\s*=\s*.+", re.MULTILINE)


# ---------------------------------------------------------------------------
# 1. Self-registering Godot Stack Adapter
# ---------------------------------------------------------------------------


def _detect_godot_adapter(snapshot: RepoSnapshot) -> StackDetection | None:
    project_files = snapshot.find_files_named("project.godot")
    export_files = snapshot.find_files_named("export_presets.cfg")
    gd_files = snapshot.files_matching_ext(".gd")
    tscn_files = snapshot.files_matching_ext(".tscn")

    if not (project_files or export_files or gd_files or tscn_files):
        return None

    evidence: list[str] = []
    seen: set[str] = set()
    for group in (project_files, export_files, gd_files, tscn_files):
        for rel in group:
            if rel not in seen:
                seen.add(rel)
                evidence.append(rel)
                if len(evidence) >= 5:
                    break
        if len(evidence) >= 5:
            break

    confidence = 0.96 if project_files else 0.8
    return StackDetection(
        stack_id="godot",
        display_name="Godot",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["godot --headless --quit --path ."],
        test_commands=["godot --headless --quit --path ."],
        verify_commands=["godot --headless --quit --path ."],
        lint_commands=[],
        risk_globs=["project.godot", "export_presets.cfg"],
        owned_globs=["**/*.gd", "**/*.tscn", "**/*.tres"],
        domain_cartridges=["godot-game"],
        smartscripts=["stack-godot-headless-verify"],
        recommended_specialists=["godot-builder"],
    )


def ensure_godot_adapter_registered() -> None:
    """Idempotently register the Godot stack adapter cell."""
    existing_ids = {a.stack_id for a in get_registered_adapters()}
    if "godot" not in existing_ids:
        register_stack_adapter("godot", display_name="Godot", priority=42)(
            _detect_godot_adapter
        )


# Register immediately on module import.
ensure_godot_adapter_registered()


# ---------------------------------------------------------------------------
# 2. Stack Detection
# ---------------------------------------------------------------------------


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def detect_repo_stacks(repo_root: Path | str) -> list[str]:
    """Detect supported stack pack keys for *repo_root* in canonical order."""
    if not isinstance(repo_root, (Path, str)):
        raise ValueError("repo_root must be a Path or non-empty string")  # noqa: TRY004
    if isinstance(repo_root, str) and not repo_root.strip():
        raise ValueError("repo_root must be a non-empty string")
    ensure_godot_adapter_registered()
    root = Path(repo_root)
    report = profile_repo(root)

    detected: set[str] = set()
    for det in getattr(report, "stacks", ()):
        sid = str(getattr(det, "stack_id", "")).strip().lower()
        if sid == "python":
            detected.add("python")
        elif sid == "rust":
            detected.add("rust")
        elif sid in {"typescript", "nextjs"}:
            detected.add("typescript")
        elif sid == "godot":
            detected.add("godot")
        elif sid == "blood":
            detected.add("blood")

    # Zero SSOT scar drift: also detect Python if any canonical manifest exists at root.
    if "python" not in detected and root.is_dir():
        for manifest_name in PYTHON_MANIFEST_FILENAMES:
            if (root / manifest_name).is_file():
                detected.add("python")
                break

    return [stack for stack in CANONICAL_STACK_ORDER if stack in detected]


# ---------------------------------------------------------------------------
# 3. Stack Pack Specifications
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StackPackSpec:
    """Frozen specification for a built-in 3-gear stack verification SmartScript."""

    skill_id: str
    stack: str
    workflow_name: str
    description: str
    supports_prune: bool = False


def _load_stack_pack_specs() -> dict[str, StackPackSpec]:
    raw_specs = load_declarative_packs_in_category("stack")
    specs: dict[str, StackPackSpec] = {}
    for key, data in raw_specs.items():
        if not isinstance(data, dict):
            raise ValueError(f"stack pack entry for {key!r} must be a dict")  # noqa: TRY004
        skill_id = _require_non_empty_str(data.get("skill_id"), "skill_id")
        if skill_id != key:
            raise ValueError(f"stack pack skill_id {skill_id!r} != map key {key!r}")
        stack = _require_non_empty_str(data.get("stack"), "stack")
        workflow_name = _require_non_empty_str(data.get("workflow_name"), "workflow_name")
        description = _require_non_empty_str(data.get("description"), "description")
        supports_prune = data.get("supports_prune", False)
        if "supports_prune" in data and not isinstance(supports_prune, bool):
            raise ValueError(f"supports_prune for {key!r} must be a bool")
        specs[key] = StackPackSpec(
            skill_id=skill_id,
            stack=stack,
            workflow_name=workflow_name,
            description=description,
            supports_prune=supports_prune,
        )
    return specs


STACK_PACK_SPECS: dict[str, StackPackSpec] = _load_stack_pack_specs()

STACK_TO_PACK_SKILL_ID: dict[str, str] = {
    spec.stack: spec.skill_id for spec in STACK_PACK_SPECS.values()
}


# ---------------------------------------------------------------------------
# 4. Safe Subprocess & Atomic I/O Helpers
# ---------------------------------------------------------------------------


def _run_cmd(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float = 120.0,
) -> tuple[int, str, str]:
    """Run an explicit argv list with shell=False."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        return 1, "", f"invalid timeout_s: {timeout_s!r}"
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout_s,
            **windows_silent_subprocess_kwargs(),
        )
        return int(proc.returncode), proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"command timed out after {timeout_s}s: {exc}"
    except OSError as exc:
        return 1, "", f"os error: {exc}"


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    return _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _iter_repo_files(root: Path, suffix: str) -> list[Path]:
    """Walk *root* skipping standard ignored directories, returning sorted paths."""
    found: list[Path] = []
    norm_suffix = suffix.lower()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname.lower().endswith(norm_suffix):
                found.append(base / fname)
    return found


def _is_contained_non_escaping_path(target: Path, resolved_root: Path) -> bool:
    """Return True iff *target* and all its symlink/resolved components stay within *resolved_root*."""
    try:
        if target.is_symlink():
            return False
        # Walk parents up to repo_root to ensure no intermediate symlink escapes.
        cur = target
        while True:
            if cur.is_symlink():
                return False
            if cur.resolve() == resolved_root:
                break
            parent = cur.parent
            if parent == cur:
                return False
            cur = parent
        resolved_target = target.resolve()
        return resolved_target.is_relative_to(resolved_root) and resolved_target != resolved_root
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 5. Stack Pack Executors
# ---------------------------------------------------------------------------


def _exec_python_verify(root: Path, *, dry_run: bool) -> dict[str, Any]:
    manifests = [
        name for name in PYTHON_MANIFEST_FILENAMES if (root / name).is_file()
    ]
    py_files = _iter_repo_files(root, ".py")
    if not manifests and not py_files:
        return {
            "ok": False,
            "skill_id": "stack-python-verify",
            "stack": "python",
            "status": "no_python_files_or_manifests",
            "manifests": manifests,
            "py_files_checked": 0,
            "error": "No Python manifests or .py files found in repo_root",
        }

    syntax_errors: list[dict[str, str]] = []
    for py_path in py_files:
        try:
            if dry_run:
                compile(py_path.read_bytes(), str(py_path), "exec")
            else:
                py_compile.compile(str(py_path), doraise=True)
        except (py_compile.PyCompileError, SyntaxError) as exc:
            syntax_errors.append(
                {
                    "file": str(py_path.relative_to(root)).replace("\\", "/"),
                    "error": str(exc),
                }
            )

    if syntax_errors:
        return {
            "ok": False,
            "skill_id": "stack-python-verify",
            "stack": "python",
            "status": "syntax_error",
            "manifests": manifests,
            "py_files_checked": len(py_files),
            "syntax_errors": syntax_errors,
        }

    test_files: list[str] = []
    for py_path in py_files:
        rel = str(py_path.relative_to(root)).replace("\\", "/")
        name = py_path.name
        is_test_name = name.startswith("test_") or name.endswith("_test.py")
        in_root_or_tests = "/" not in rel or rel.startswith("tests/")
        if is_test_name and in_root_or_tests:
            test_files.append(rel)

    if dry_run:
        return {
            "ok": True,
            "skill_id": "stack-python-verify",
            "stack": "python",
            "status": "dry_run",
            "manifests": manifests,
            "py_files_checked": len(py_files),
            "test_files_found": len(test_files),
            "pytest_ran": False,
        }

    if not test_files:
        return {
            "ok": True,
            "skill_id": "stack-python-verify",
            "stack": "python",
            "status": "manifest_and_syntax_verified",
            "manifests": manifests,
            "py_files_checked": len(py_files),
            "test_files_found": 0,
            "pytest_ran": False,
        }

    rc, out, err = _run_cmd([sys.executable, "-m", "pytest", "-q"], cwd=root)
    return {
        "ok": rc == 0,
        "skill_id": "stack-python-verify",
        "stack": "python",
        "status": "pytest_passed" if rc == 0 else "pytest_failed",
        "manifests": manifests,
        "py_files_checked": len(py_files),
        "test_files_found": len(test_files),
        "pytest_ran": True,
        "exit_code": rc,
        "stdout": out[-2000:],
        "stderr": err[-2000:],
    }


def _exec_rust_cargo_verify(root: Path, *, dry_run: bool) -> dict[str, Any]:
    cargo_toml = root / "Cargo.toml"
    if not cargo_toml.is_file():
        return {
            "ok": False,
            "skill_id": "stack-rust-cargo-verify",
            "stack": "rust",
            "status": "missing_cargo_toml",
            "error": "Cargo.toml not found",
        }

    try:
        content = cargo_toml.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "skill_id": "stack-rust-cargo-verify",
            "stack": "rust",
            "status": "unreadable_cargo_toml",
            "error": str(exc),
        }

    if not content.strip():
        return {
            "ok": False,
            "skill_id": "stack-rust-cargo-verify",
            "stack": "rust",
            "status": "empty_cargo_toml",
            "error": "Cargo.toml is empty",
        }

    if dry_run:
        return {
            "ok": True,
            "skill_id": "stack-rust-cargo-verify",
            "stack": "rust",
            "status": "dry_run",
            "cargo_toml": True,
        }

    cargo_bin = shutil.which("cargo")
    if not cargo_bin:
        return {
            "ok": True,
            "skill_id": "stack-rust-cargo-verify",
            "stack": "rust",
            "status": "manifest_verified_cargo_absent",
            "cargo_toml": True,
        }

    commands_run: list[dict[str, Any]] = []
    for subcmd in ("check", "test"):
        rc, out, err = _run_cmd([cargo_bin, subcmd], cwd=root)
        commands_run.append(
            {
                "cmd": f"cargo {subcmd}",
                "exit_code": rc,
                "stdout": out[-1000:],
                "stderr": err[-1000:],
            }
        )
        if rc != 0:
            return {
                "ok": False,
                "skill_id": "stack-rust-cargo-verify",
                "stack": "rust",
                "status": f"cargo_{subcmd}_failed",
                "commands": commands_run,
            }

    return {
        "ok": True,
        "skill_id": "stack-rust-cargo-verify",
        "stack": "rust",
        "status": "cargo_verified",
        "commands": commands_run,
    }


def _detect_node_package_manager(root: Path, pkg_data: dict[str, Any] | None) -> str:
    if (root / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (root / "bun.lockb").is_file() or (root / "bun.lock").is_file():
        return "bun"
    if (root / "yarn.lock").is_file():
        return "yarn"
    if isinstance(pkg_data, dict):
        pm = str(pkg_data.get("packageManager", "")).strip().lower()
        for candidate in ("pnpm", "bun", "yarn", "npm"):
            if pm.startswith(candidate):
                return candidate
    return "npm"


def _exec_node_ts_verify(root: Path, *, dry_run: bool) -> dict[str, Any]:
    pkg_path = root / "package.json"
    tsconfig_path = root / "tsconfig.json"

    if not pkg_path.is_file() and not tsconfig_path.is_file():
        return {
            "ok": False,
            "skill_id": "stack-node-ts-verify",
            "stack": "typescript",
            "status": "missing_manifests",
            "error": "Neither package.json nor tsconfig.json found",
        }

    pkg_data: dict[str, Any] | None = None
    if pkg_path.is_file():
        try:
            loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("package.json root must be a JSON object")  # noqa: TRY004
            pkg_data = loaded
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "skill_id": "stack-node-ts-verify",
                "stack": "typescript",
                "status": "invalid_package_json",
                "error": str(exc),
            }

    tsconfig_valid = False
    if tsconfig_path.is_file():
        try:
            loaded_ts = json.loads(tsconfig_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_ts, dict):
                raise ValueError("tsconfig.json root must be a JSON object")  # noqa: TRY004
            tsconfig_valid = True
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "skill_id": "stack-node-ts-verify",
                "stack": "typescript",
                "status": "invalid_tsconfig_json",
                "error": str(exc),
            }

    pm = _detect_node_package_manager(root, pkg_data)
    if dry_run:
        return {
            "ok": True,
            "skill_id": "stack-node-ts-verify",
            "stack": "typescript",
            "status": "dry_run",
            "package_manager": pm,
            "has_package_json": pkg_data is not None,
            "has_tsconfig_json": tsconfig_valid,
        }

    pm_bin = shutil.which(pm)
    node_modules = root / "node_modules"
    scripts = pkg_data.get("scripts", {}) if isinstance(pkg_data, dict) else {}
    if not isinstance(scripts, dict):
        scripts = {}

    if not pm_bin or not node_modules.is_dir():
        return {
            "ok": True,
            "skill_id": "stack-node-ts-verify",
            "stack": "typescript",
            "status": "manifest_verified_offline",
            "package_manager": pm,
            "has_package_json": pkg_data is not None,
            "has_tsconfig_json": tsconfig_valid,
            "node_modules_present": node_modules.is_dir(),
        }

    commands_run: list[dict[str, Any]] = []
    for script_name in ("typecheck", "test"):
        if script_name in scripts and str(scripts[script_name]).strip():
            argv = [pm_bin, "run", script_name]
            rc, out, err = _run_cmd(argv, cwd=root)
            commands_run.append(
                {
                    "cmd": " ".join(argv),
                    "exit_code": rc,
                    "stdout": out[-1000:],
                    "stderr": err[-1000:],
                }
            )
            if rc != 0:
                return {
                    "ok": False,
                    "skill_id": "stack-node-ts-verify",
                    "stack": "typescript",
                    "status": f"{script_name}_failed",
                    "package_manager": pm,
                    "commands": commands_run,
                }

    return {
        "ok": True,
        "skill_id": "stack-node-ts-verify",
        "stack": "typescript",
        "status": "verified" if commands_run else "manifest_verified",
        "package_manager": pm,
        "commands": commands_run,
    }


def _exec_godot_headless_verify(root: Path, *, dry_run: bool) -> dict[str, Any]:
    project_file = root / "project.godot"
    if not project_file.is_file():
        return {
            "ok": False,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "missing_project_godot",
            "error": "project.godot not found",
        }

    try:
        text = project_file.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "unreadable_project_godot",
            "error": str(exc),
        }

    if not text.strip():
        return {
            "ok": False,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "empty_project_godot",
            "error": "project.godot is empty",
        }

    has_config_version = bool(_GODOT_CONFIG_VERSION_RE.search(text))
    has_app_section = bool(_GODOT_APPLICATION_RE.search(text))
    has_config_name = bool(_GODOT_CONFIG_NAME_RE.search(text))

    if not (has_config_version or has_app_section or has_config_name):
        return {
            "ok": False,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "invalid_project_godot",
            "error": "project.godot missing config_version, [application], or config/name",
        }

    gd_files = [str(p.relative_to(root)).replace("\\", "/") for p in _iter_repo_files(root, ".gd")]
    tscn_files = [str(p.relative_to(root)).replace("\\", "/") for p in _iter_repo_files(root, ".tscn")]

    if dry_run:
        return {
            "ok": True,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "dry_run",
            "has_config_version": has_config_version,
            "has_application_section": has_app_section,
            "gd_count": len(gd_files),
            "tscn_count": len(tscn_files),
        }

    godot_bin = shutil.which("godot") or shutil.which("godot4")
    if not godot_bin:
        return {
            "ok": False,
            "skill_id": "stack-godot-headless-verify",
            "stack": "godot",
            "status": "godot_absent",
            "error": "Headless verification requires godot or godot4 on PATH",
            "has_config_version": has_config_version,
            "has_application_section": has_app_section,
            "gd_count": len(gd_files),
            "tscn_count": len(tscn_files),
        }

    rc, out, err = _run_cmd(
        [godot_bin, "--headless", "--quit", "--path", str(root)],
        cwd=root,
    )
    return {
        "ok": rc == 0,
        "skill_id": "stack-godot-headless-verify",
        "stack": "godot",
        "status": "godot_headless_verified" if rc == 0 else "godot_headless_failed",
        "has_config_version": has_config_version,
        "has_application_section": has_app_section,
        "gd_count": len(gd_files),
        "tscn_count": len(tscn_files),
        "exit_code": rc,
        "stdout": out[-1000:],
        "stderr": err[-1000:],
    }


def _exec_blood_verify_prune(
    root: Path,
    *,
    dry_run: bool,
    prune: bool,
) -> dict[str, Any]:
    has_workspace = (root / "workspace.blood").is_file()
    has_package = (root / "package.blood").is_file()
    has_native_dir = (root / "fractalpus-native").is_dir()
    blood_files = _iter_repo_files(root, ".blood")

    if not (has_workspace or has_package or has_native_dir or blood_files):
        return {
            "ok": False,
            "skill_id": "stack-blood-verify-prune",
            "stack": "blood",
            "status": "no_blood_files",
            "error": "No workspace.blood, package.blood, *.blood, or fractalpus-native/ found",
        }

    pruned_paths: list[str] = []
    rejected_prune_paths: list[str] = []

    if dry_run:
        return {
            "ok": True,
            "skill_id": "stack-blood-verify-prune",
            "stack": "blood",
            "status": "dry_run",
            "blood_files_count": len(blood_files),
            "pruned_paths": pruned_paths,
        }

    commands_run: list[dict[str, Any]] = []
    blood_bin = shutil.which("blood")
    if blood_bin:
        for subcmd in ("check", "lint", "test"):
            rc, out, err = _run_cmd([blood_bin, subcmd], cwd=root)
            commands_run.append(
                {
                    "cmd": f"blood {subcmd}",
                    "exit_code": rc,
                    "stdout": out[-1000:],
                    "stderr": err[-1000:],
                }
            )
            if rc != 0:
                return {
                    "ok": False,
                    "skill_id": "stack-blood-verify-prune",
                    "stack": "blood",
                    "status": f"blood_{subcmd}_failed",
                    "commands": commands_run,
                    "pruned_paths": pruned_paths,
                }

    if prune:
        resolved_root = root.resolve()
        for rel_target in (".blood/cache", ".blood/tmp"):
            target = root / rel_target
            if not target.exists() and not target.is_symlink():
                continue
            if not _is_contained_non_escaping_path(target, resolved_root):
                rejected_prune_paths.append(rel_target)
                return {
                    "ok": False,
                    "skill_id": "stack-blood-verify-prune",
                    "stack": "blood",
                    "status": "prune_path_containment_rejected",
                    "rejected_prune_paths": rejected_prune_paths,
                    "error": f"Refused to prune path escaping repo_root or symlink: {rel_target}",
                }
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            pruned_paths.append(rel_target)

    status = "blood_verified" if blood_bin else "manifest_verified_blood_absent"
    return {
        "ok": True,
        "skill_id": "stack-blood-verify-prune",
        "stack": "blood",
        "status": status,
        "blood_files_count": len(blood_files),
        "commands": commands_run,
        "pruned_paths": pruned_paths,
    }


def execute_stack_pack(
    skill_id: str,
    repo_root: Path | str,
    *,
    dry_run: bool = False,
    prune: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a built-in 3-gear stack verification SmartScript pack."""
    if not isinstance(skill_id, str) or not skill_id.strip():
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "invalid_skill_id",
            "error": "skill_id must be a non-empty string",
        }
    if not isinstance(repo_root, (Path, str)) or (
        isinstance(repo_root, str) and not repo_root.strip()
    ):
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "invalid_repo_root",
            "error": "repo_root must be a Path or non-empty string",
        }
    if not isinstance(dry_run, bool) or not isinstance(prune, bool):
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "invalid_flag",
            "error": "dry_run and prune must be booleans",
        }
    if skill_id not in STACK_PACK_SPECS:
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "unknown_skill_id",
            "error": f"Unknown stack pack skill_id: {skill_id}",
        }

    root = Path(repo_root)
    if not root.exists() or not root.is_dir():
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "invalid_repo_root",
            "error": f"repo_root does not exist or is not a directory: {repo_root}",
        }

    if skill_id == "stack-python-verify":
        result = _exec_python_verify(root, dry_run=dry_run)
    elif skill_id == "stack-rust-cargo-verify":
        result = _exec_rust_cargo_verify(root, dry_run=dry_run)
    elif skill_id == "stack-node-ts-verify":
        result = _exec_node_ts_verify(root, dry_run=dry_run)
    elif skill_id == "stack-godot-headless-verify":
        result = _exec_godot_headless_verify(root, dry_run=dry_run)
    elif skill_id == "stack-blood-verify-prune":
        result = _exec_blood_verify_prune(root, dry_run=dry_run, prune=prune)
    else:
        return {
            "ok": False,
            "skill_id": skill_id,
            "status": "unhandled_skill_id",
            "error": f"Unhandled stack pack skill_id: {skill_id}",
        }

    result["three_gear_envelope"] = build_stack_pack_three_gear_envelope()
    result["tier_receipt"] = resolve_stack_pack_tier_receipt(env=env)
    return result


# ---------------------------------------------------------------------------
# 6. SHA-256-Sealed Materialization
# ---------------------------------------------------------------------------


def build_stack_pack_manifest(
    skill_id: str,
    *,
    version: int = 1,
) -> tuple[SmartScriptManifest, str]:
    """Build and SHA-256-seal a ``SmartScriptManifest`` and its generated Python script."""
    _require_non_empty_str(skill_id, "skill_id")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError(f"version must be an int >= 1, got {version!r}")
    if skill_id not in STACK_PACK_SPECS:
        raise ValueError(f"Unknown stack pack skill_id: {skill_id}")

    spec = STACK_PACK_SPECS[skill_id]
    input_schema: list[InputParamSpec] = [
        InputParamSpec(name="repo_root", param_type="str", required=True),
        InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
    ]
    if spec.supports_prune:
        input_schema.append(
            InputParamSpec(name="prune", param_type="bool", required=False, default=False)
        )

    preconditions = [
        SkillCondition(
            name="repo_root_non_empty",
            field_path="inputs.repo_root",
            operator="non_empty",
        )
    ]
    postconditions = [
        SkillCondition(
            name="exit_code_zero",
            field_path="outputs.exit_code",
            operator="equals",
            expected=0,
        )
    ]

    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="stack_packs.exec",
        params={
            "argv": [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.smartscripts.stack_packs",
                "exec",
                spec.skill_id,
                "--repo-root",
                "{{repo_root}}",
                "--dry-run={{dry_run}}",
                *(["--prune={{prune}}"] if spec.supports_prune else []),
            ]
        },
        expected_exit_code=0,
    )

    script_filename = f"v{int(version)}_script.py"
    manifest = SmartScriptManifest(
        skill_id=spec.skill_id,
        workflow_name=spec.workflow_name,
        version=int(version),
        schema_version="2.0",
        input_schema=input_schema,
        preconditions=preconditions,
        steps=[step],
        postconditions=postconditions,
        source_trajectory_ids=[f"stack_pack:{spec.skill_id}:v{int(version)}"],
        provenance="seeded",
        verified_run_count=0,
        enabled=True,
        degraded=False,
        compiled_at_utc=_utc_now_iso(),
        script_filename=script_filename,
    )

    script_source = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def materialize_stack_packs(
    repo_root: Path | str,
    store_dir: Path | str | None = None,
    *,
    stacks: Sequence[str] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Materialize SHA-256-sealed stack SmartScript packs into *store_dir*."""
    if not isinstance(repo_root, (Path, str)) or (
        isinstance(repo_root, str) and not repo_root.strip()
    ):
        raise ValueError("repo_root must be a Path or non-empty string")
    if store_dir is not None and (
        not isinstance(store_dir, (Path, str))
        or (isinstance(store_dir, str) and not store_dir.strip())
    ):
        raise ValueError("store_dir must be a Path, non-empty string, or None")
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be a bool")  # noqa: TRY004
    if stacks is not None:
        if isinstance(stacks, (str, bytes)):
            raise ValueError("stacks must be a sequence of non-empty strings, not str/bytes")
        for s in stacks:
            _require_non_empty_str(s, "stacks item")
    root = Path(repo_root)
    base_store = Path(store_dir) if store_dir is not None else (root / ".ops" / "smartscripts")

    if stacks is None:
        target_stacks = detect_repo_stacks(root)
    else:
        requested = {str(s).strip().lower() for s in stacks}
        target_stacks = [s for s in CANONICAL_STACK_ORDER if s in requested]

    materialized: list[str] = []
    refreshed: list[str] = []
    skipped: list[str] = []

    for stack in target_stacks:
        skill_id = STACK_TO_PACK_SKILL_ID.get(stack)
        if not skill_id:
            continue

        skill_dir = base_store / skill_id
        manifest_path = skill_dir / "v1.manifest.json"
        script_path = skill_dir / "v1_script.py"
        active_path = skill_dir / "active.json"

        fresh_manifest, fresh_script = build_stack_pack_manifest(skill_id, version=1)

        if not overwrite and (
            active_path.exists() or script_path.exists() or any(skill_dir.glob("v*.manifest.json"))
        ):
            # Refresh only an intact, enabled built-in v1. Never reconstruct an
            # unreadable pointer or overwrite the operator's rollback history.
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
                if not isinstance(active_data, dict) or active_data.get("active_version") != 1:
                    skipped.append(skill_id)
                    continue
                existing = SmartScriptManifest.load(manifest_path)
                integrity_ok, _ = existing.verify_integrity(script_path)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                skipped.append(skill_id)
                continue
            if (
                not integrity_ok
                or not existing.enabled
                or existing.rollback_disabled
                or existing.degraded
                or existing.skill_id != skill_id
                or existing.version != 1
                or existing.source_trajectory_ids != fresh_manifest.source_trajectory_ids
            ):
                skipped.append(skill_id)
                continue

            # The generated script embeds its build time. Compare like-for-like
            # so a later init doesn't count an unchanged pack as refreshed.
            comparable = replace(fresh_manifest, compiled_at_utc=existing.compiled_at_utc)
            if existing.script_sha256 == _sha256_hex(generate_script_source(comparable)):
                skipped.append(skill_id)
                continue
            _atomic_write_text(script_path, fresh_script)
            _atomic_write_json(manifest_path, _seed_manifest_payload(fresh_manifest))
            refreshed.append(skill_id)
            continue

        # Fresh materialization (or overwrite=True).
        _atomic_write_text(script_path, fresh_script)
        _atomic_write_json(manifest_path, _seed_manifest_payload(fresh_manifest))
        _atomic_write_json(
            active_path,
            {"skill_id": skill_id, "active_version": 1, "versions": [1]},
        )
        materialized.append(skill_id)

    return {
        "repo_root": str(root),
        "store_dir": str(base_store),
        "detected_stacks": target_stacks,
        "materialized": materialized,
        "refreshed": refreshed,
        "skipped": skipped,
    }


# ---------------------------------------------------------------------------
# 7. CLI Entrypoint
# ---------------------------------------------------------------------------


def _parse_bool(value: str) -> bool:
    normalized = value.casefold()
    if normalized in {"true", "false"}:
        return normalized == "true"
    raise argparse.ArgumentTypeError("expected true or false")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts.stack_packs",
        description="Execute Fractalpus 3-gear stack-aware SmartScript packs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exec_parser = sub.add_parser("exec", help="Execute a stack SmartScript pack.")
    exec_parser.add_argument("skill_id", help="Stack pack skill ID to execute.")
    exec_parser.add_argument("--repo-root", required=True, help="Target repository root path.")
    exec_parser.add_argument(
        "--dry-run", nargs="?", const=True, default=False, type=_parse_bool,
        help="Run in dry-run mode.",
    )
    exec_parser.add_argument(
        "--prune",
        nargs="?", const=True, default=False, type=_parse_bool,
        help="Prune stale cache/tmp artifacts (stack-blood-verify-prune only).",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "exec":
        result = execute_stack_pack(
            args.skill_id,
            args.repo_root,
            dry_run=args.dry_run,
            prune=args.prune,
        )
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0 if result.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
