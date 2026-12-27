"""Shared constants, context dataclass, and pure helpers for organ probes.

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads — never reads or logs ``JEV_API_KEY``).
"""

from __future__ import annotations

import ast
import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VERDICTS: tuple[str, ...] = (
    "ACTIVE_LIVE",           # L1+L2+L3+L4 pass
    "ACTIVE_DEFAULT",        # L1+L2+L3 pass; fresh repo with no L4 receipts yet
    "SHADOW_ONLY",           # FAIL — config or runtime stuck in shadow/dry-run mode
    "FLAG_GATED",            # FAIL — only fires when manual CLI flag/env override passed
    "BYPASSED",              # FAIL — static role_overrides/pin or budget bypasses organ
    "HALF_WIRED",            # FAIL — imported statically, default path never invokes or throws
    "CLI_ONLY_SHELFWARE",    # FAIL (strict) — imported only by CLI/scripts, zero runtime/hook/bus callers
    "INEFFECTIVE_SHELFWARE", # FAIL (strict) — wired in runtime, but produces no effective work/outcome
    "UNIT_ONLY_UNWIRED",     # FAIL (strict) — imported only by tests or zero non-test callers
    "DORMANT",               # WARN (FAIL in strict_live=True) — active in config, zero receipts after real waves
    "OPTIONAL_UNMERGED",     # SKIP — optional_until_merged organ not yet on current branch
)

FAILING_VERDICTS: frozenset[str] = frozenset(
    {"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}
)

STRICT_FAILING_VERDICTS: frozenset[str] = FAILING_VERDICTS | {
    "CLI_ONLY_SHELFWARE",
    "INEFFECTIVE_SHELFWARE",
    "UNIT_ONLY_UNWIRED",
}

EFFECTIVE_WORK_FAILING_VERDICTS: frozenset[str] = STRICT_FAILING_VERDICTS | {
    "INEFFECTIVE_SHELFWARE",
}

STRICT_LIVE_FAILING_VERDICTS: frozenset[str] = STRICT_FAILING_VERDICTS | {"DORMANT"}

_VERDICT_PRECEDENCE: dict[str, int] = {
    "BYPASSED": 6,
    "SHADOW_ONLY": 5,
    "FLAG_GATED": 4,
    "UNIT_ONLY_UNWIRED": 3,
    "CLI_ONLY_SHELFWARE": 2,
    "INEFFECTIVE_SHELFWARE": 2,
    "HALF_WIRED": 1,
}

_DISABLED_MODES: frozenset[str] = frozenset(
    {"shadow", "off", "disabled", "dry_run", "dry-run"}
)


def _load_shipped_config_for_defaults() -> dict[str, Any]:
    """Load shipped ``fractalpus.config.json`` for dynamic constant derivation."""
    cfg_path = Path(__file__).resolve().parent.parent.parent / "fractalpus.config.json"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _discover_pcp_role_stems() -> tuple[str, ...]:
    """Discover role stems from shipped ``pcp/roles/*.md``."""
    roles_dir = Path(__file__).resolve().parent.parent.parent / "pcp" / "roles"
    if not roles_dir.is_dir():
        return ()
    try:
        return tuple(p.stem for p in sorted(roles_dir.glob("*.md")) if p.is_file())
    except OSError:
        return ()


def _derive_safety_rail_keys(shipped_cfg: dict[str, Any]) -> tuple[str, ...]:
    """Derive ``block_*`` boolean safety rail keys from shipped config."""
    rails = shipped_cfg.get("safety_rails")
    if not isinstance(rails, dict):
        return ()
    return tuple(
        k
        for k, v in rails.items()
        if isinstance(k, str) and k.startswith("block_") and isinstance(v, bool)
    )


def _derive_l1_demoting_override_roles(
    shipped_cfg: dict[str, Any],
    role_stems: tuple[str, ...],
) -> tuple[str, ...]:
    """Derive L1 leadership/architect/coordinator role stems dynamically."""
    roles: list[str] = []
    cos_cfg = shipped_cfg.get("chief_of_staff")
    if isinstance(cos_cfg, dict):
        cos_role = cos_cfg.get("role")
        if isinstance(cos_role, str) and cos_role.strip():
            roles.append(cos_role.strip())
    interactive_cfg = shipped_cfg.get("interactive_defaults")
    if isinstance(interactive_cfg, dict):
        interactive_role = interactive_cfg.get("role")
        if (
            isinstance(interactive_role, str)
            and interactive_role.strip() in role_stems
            and interactive_role.strip() not in roles
        ):
            roles.append(interactive_role.strip())
    for stem in role_stems:
        low = stem.lower()
        if (
            "chief" in low
            or "architect" in low
            or "coord" in low
            or "lead" in low
            or "plan" in low
        ):
            if stem not in roles:
                roles.append(stem)
    return tuple(roles)


def _derive_l2_demoting_override_roles(role_stems: tuple[str, ...]) -> tuple[str, ...]:
    """Derive L2 execution/integration role stems dynamically from ``pcp/roles/*.md``."""
    roles: list[str] = []
    for stem in role_stems:
        low = stem.lower()
        if "build" in low or "integrat" in low:
            if stem not in roles:
                roles.append(stem)
    return tuple(roles)


def _derive_demoting_targets(shipped_cfg: dict[str, Any]) -> frozenset[str]:
    """Derive low-tier demoting targets dynamically from shipped config."""
    targets: set[str] = set()
    models_cfg = shipped_cfg.get("models")
    if isinstance(models_cfg, dict):
        for key in models_cfg:
            if isinstance(key, str):
                low_key = key.strip().lower()
                if "worker" in low_key or "subagent" in low_key:
                    targets.add(low_key)
        allowed_child = models_cfg.get("allowed_child_models")
        if isinstance(allowed_child, list):
            for item in allowed_child:
                if isinstance(item, str) and item.strip().lower().endswith("-low"):
                    targets.add(item.strip().lower())
    gears_cfg = shipped_cfg.get("gears")
    if isinstance(gears_cfg, dict):
        for gear_val in gears_cfg.values():
            if not isinstance(gear_val, dict):
                continue
            gear_models = gear_val.get("models")
            if not isinstance(gear_models, dict):
                continue
            for val in gear_models.values():
                if isinstance(val, str) and val.strip().lower().endswith("-low"):
                    targets.add(val.strip().lower())
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip().lower().endswith("-low"):
                            targets.add(item.strip().lower())
    return frozenset(targets)


_SHIPPED_DEFAULTS_CFG: dict[str, Any] = _load_shipped_config_for_defaults()
_PCP_ROLE_STEMS: tuple[str, ...] = _discover_pcp_role_stems()

_L1_DEMOTING_OVERRIDE_ROLES: tuple[str, ...] = _derive_l1_demoting_override_roles(
    _SHIPPED_DEFAULTS_CFG, _PCP_ROLE_STEMS
)

_L2_DEMOTING_OVERRIDE_ROLES: tuple[str, ...] = _derive_l2_demoting_override_roles(
    _PCP_ROLE_STEMS
)

_DEMOTING_TARGETS: frozenset[str] = _derive_demoting_targets(_SHIPPED_DEFAULTS_CFG)

_SAFETY_RAIL_KEYS: tuple[str, ...] = _derive_safety_rail_keys(_SHIPPED_DEFAULTS_CFG)

# Rev 32 halved shift budget ceilings
_REV32_MAX_YELLOW_STEPS = 150
_REV32_MAX_RED_STEPS = 200
_REV32_MAX_PCP_COMPACTIONS = 1
_REV32_MAX_RED_COMPACTIONS = 2
_REV32_MAX_L0_YELLOW_TURNS = 50
_REV32_MAX_L0_RED_TURNS = 60
_REV32_MAX_DEFAULT_YELLOW_TURNS = 30
_REV32_MAX_DEFAULT_RED_TURNS = 40


@dataclass(frozen=True)
class OrganProbeContext:
    """Immutable context passed to discovered organ probe evaluators."""

    spec: dict[str, Any]
    repo_root: Path
    package_root: Path
    shipped_cfg: dict[str, Any]
    active_cfg: dict[str, Any]
    init_res: dict[str, Any] | None
    has_prior_waves: bool
    config_override: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _code_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _package_root() -> Path:
    try:
        from .._paths import get_plugin_root

        return get_plugin_root().resolve()
    except Exception:
        return _code_root()


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    return _package_root()


def _make_level(
    status: str,
    detail: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "detail": detail,
        "evidence": dict(evidence) if evidence else {},
    }


def _read_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data, None
        return None, f"{path.name} is not a JSON object"
    except FileNotFoundError:
        return None, None
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Failed to read {path}: {exc}"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, val in override.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(val, dict)
        ):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _load_configs(
    repo_root: Path,
    package_root: Path,
    config_override: dict[str, Any] | None,
    shipped_config_override: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """Return ``(shipped_cfg, active_cfg, sources)``."""
    sources: dict[str, str] = {}

    if shipped_config_override is not None:
        shipped_cfg = copy.deepcopy(shipped_config_override)
        sources["shipped"] = "override"
    else:
        shipped_path = package_root / "fractalpus.config.json"
        if not shipped_path.is_file():
            shipped_path = repo_root / "fractalpus.config.json"
        loaded, err = _read_json_safe(shipped_path)
        if err:
            sources["shipped_error"] = err
        shipped_cfg = loaded or {}
        sources["shipped"] = str(shipped_path) if shipped_path.is_file() else "missing"

    if config_override is not None:
        active_cfg = _deep_merge(shipped_cfg, config_override)
        sources["active"] = "override"
    else:
        active_path = repo_root / ".ops" / "fractalpus.json"
        loaded_active, err_active = _read_json_safe(active_path)
        if err_active:
            sources["active_error"] = err_active
        if loaded_active is not None:
            active_cfg = _deep_merge(shipped_cfg, loaded_active)
            sources["active"] = str(active_path)
        else:
            active_cfg = copy.deepcopy(shipped_cfg)
            sources["active"] = sources["shipped"]

    return shipped_cfg, active_cfg, sources


def _is_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _has_nonempty_match(directory: Path, pattern: str = "*") -> list[str]:
    if not directory.is_dir():
        return []
    hits: list[str] = []
    try:
        for entry in sorted(directory.glob(pattern)):
            if _is_nonempty_file(entry):
                hits.append(entry.name)
    except OSError:
        return []
    return hits


def _has_prior_wave_receipts(repo_root: Path) -> bool:
    ops = repo_root / ".ops"
    return _is_nonempty_file(ops / "routing_ledger.jsonl")


def _find_repo_file(repo_root: Path, package_root: Path, rel: str) -> Path | None:
    candidate = repo_root / rel
    if candidate.is_file():
        return candidate
    if package_root != repo_root:
        fallback = package_root / rel
        if fallback.is_file():
            return fallback
    code_root = _code_root()
    if code_root != repo_root and code_root != package_root:
        code_fallback = code_root / rel
        if code_fallback.is_file():
            return code_fallback
    return None


def _syntax_check_file(path: Path) -> tuple[bool, str | None]:
    try:
        source = path.read_text(encoding="utf-8", errors="strict")
        ast.parse(source, filename=str(path))
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _ensure_import_path(root: Path) -> bool:
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        return True
    return False


def _is_low_tier_model(model: str) -> bool:
    lower = model.strip().lower()
    return "low" in lower or lower in _DEMOTING_TARGETS


def _pick_higher_verdict(current: str | None, candidate: str) -> str:
    if current is None:
        return candidate
    if _VERDICT_PRECEDENCE.get(candidate, 0) > _VERDICT_PRECEDENCE.get(current, 0):
        return candidate
    return current


def _rm_readonly_handler(func: Any, path: str, _exc_info: Any) -> None:
    """Windows-safe rmtree handler that clears read-only attributes and retries."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    try:
        func(path)
    except OSError:
        pass


def _safe_rmtree(path: Path) -> None:
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(
            path,
            onexc=lambda fn, p, _e: _rm_readonly_handler(fn, p, None),
        )
    else:
        shutil.rmtree(path, onerror=_rm_readonly_handler)


# ---------------------------------------------------------------------------
# Level 3: Shared isolated downstream `fractalpus init` probe
# ---------------------------------------------------------------------------

def _run_shared_downstream_init(package_root: Path) -> dict[str, Any]:
    """Run ``python -m fractalpus init <temp_dir>`` once in an isolated temp git repo."""
    tmp_dir_str = tempfile.mkdtemp(prefix="fractalpus_audit_init_")
    tmp_dir = Path(tmp_dir_str)
    result: dict[str, Any] = {
        "ran": True,
        "ok": False,
        "exit_code": None,
        "error": None,
        "generated_config": None,
        "gitignore_text": "",
        "files_present": {},
    }
    try:
        # Initialize a minimal empty git repo in the temp directory.
        git_init = subprocess.run(
            ["git", "init", "-q"],
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if git_init.returncode != 0:
            result["error"] = f"git init failed (rc={git_init.returncode}): {git_init.stderr.strip()}"
            return result

        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        pkg_str = str(package_root)
        env["PYTHONPATH"] = f"{pkg_str}{os.pathsep}{existing_pp}" if existing_pp else pkg_str

        proc = subprocess.run(
            [sys.executable, "-B", "-m", "fractalpus", "init", str(tmp_dir)],
            cwd=str(package_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        result["exit_code"] = proc.returncode
        cfg_path = tmp_dir / ".ops" / "fractalpus.json"
        gi_path = tmp_dir / ".gitignore"

        result["files_present"] = {
            "ops_config": cfg_path.is_file(),
            "gitignore": gi_path.is_file(),
            "agents_md": (tmp_dir / "AGENTS.md").is_file(),
        }

        if cfg_path.is_file():
            loaded, err = _read_json_safe(cfg_path)
            if err:
                result["error"] = err
            else:
                result["generated_config"] = loaded

        if gi_path.is_file():
            try:
                result["gitignore_text"] = gi_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                result["gitignore_text"] = ""

        if proc.returncode == 0 and isinstance(result["generated_config"], dict):
            result["ok"] = True
        else:
            stderr_snip = (proc.stderr or "").strip()[:300]
            stdout_snip = (proc.stdout or "").strip()[:200]
            result["error"] = (
                result["error"]
                or f"fractalpus init rc={proc.returncode}"
                + (f": {stderr_snip}" if stderr_snip else "")
                + (f" | {stdout_snip}" if stdout_snip and not stderr_snip else "")
            )
    except subprocess.TimeoutExpired:
        result["error"] = "fractalpus init timed out after 30s"
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _safe_rmtree(tmp_dir)
    return result


def _l3_level_from_shared(
    init_res: dict[str, Any] | None,
    check_fn: Any = None,
) -> dict[str, Any]:
    if init_res is None:
        return _make_level("skip", "Downstream fractalpus init skipped (--no-init).", {})
    if not init_res.get("ok"):
        return _make_level(
            "fail",
            f"Downstream fractalpus init failed: {init_res.get('error') or 'unknown error'}",
            {
                "exit_code": init_res.get("exit_code"),
                "files_present": init_res.get("files_present", {}),
            },
        )
    if check_fn is not None:
        return check_fn(init_res)
    return _make_level(
        "pass",
        "Downstream fractalpus init succeeded and generated .ops/fractalpus.json.",
        {
            "exit_code": init_res.get("exit_code"),
            "files_present": init_res.get("files_present", {}),
        },
    )


# ---------------------------------------------------------------------------
# Verdict rollup helper
# ---------------------------------------------------------------------------

def _rollup_organ(
    spec: dict[str, Any],
    levels: dict[str, dict[str, Any]],
    *,
    has_prior_waves: bool,
    l1_verdict: str | None = None,
    l2_verdict: str | None = None,
    l3_verdict: str | None = None,
    reason_override: str | None = None,
    remediation_override: str | None = None,
) -> dict[str, Any]:
    l1 = levels["l1_config_default_on"]
    l2 = levels["l2_zero_flag_runtime"]
    l3 = levels["l3_downstream_init"]
    l4 = levels["l4_ops_receipts"]

    failing_verdict: str | None = None
    reasons: list[str] = []

    if l2["status"] == "fail":
        failing_verdict = _pick_higher_verdict(failing_verdict, l2_verdict or "HALF_WIRED")
        reasons.append(f"L2: {l2['detail']}")
    if l1["status"] == "fail":
        failing_verdict = _pick_higher_verdict(failing_verdict, l1_verdict or "BYPASSED")
        reasons.append(f"L1: {l1['detail']}")
    if l3["status"] == "fail":
        failing_verdict = _pick_higher_verdict(failing_verdict, l3_verdict or "HALF_WIRED")
        reasons.append(f"L3: {l3['detail']}")

    if failing_verdict is not None:
        verdict = failing_verdict
        reason = reason_override or "; ".join(reasons)
        remediation = remediation_override or _default_remediation(spec["id"], verdict)
    elif l4["status"] == "pass":
        verdict = "ACTIVE_LIVE"
        reason = reason_override or "All required activation levels and live .ops/ receipts passed."
        remediation = remediation_override or ""
    else:
        if has_prior_waves:
            verdict = "DORMANT"
            reason = reason_override or f"Active in config/runtime, but no live receipts found ({l4['detail']})."
            remediation = remediation_override or (
                f"Exercise {spec['id']} on a live wave so .ops/ receipts are recorded."
            )
        else:
            verdict = "ACTIVE_DEFAULT"
            reason = reason_override or "Active by default in config/runtime; fresh repo has no L4 receipts yet."
            remediation = remediation_override or ""

    return {
        "id": spec["id"],
        "name": spec["name"],
        "verdict": verdict,
        "required": bool(spec["required"]),
        "optional_until_merged": bool(spec["optional_until_merged"]),
        "levels": levels,
        "reason": reason,
        "remediation": remediation,
    }


def _default_remediation(organ_id: str, verdict: str) -> str:
    if organ_id == "auto_transmission":
        if verdict == "SHADOW_ONLY":
            return (
                "Set adaptive_routing.mode to an active mode (not 'shadow'/disabled) "
                "in fractalpus.config.json and .ops/fractalpus.json."
            )
        if verdict == "BYPASSED":
            return (
                "Remove static L1/L2-demoting models.role_overrides (e.g. 'chief_of_staff': 'worker'), "
                "keep gear_state.auto_transmission enabled, and ensure route_model_for_role('L1', 'chief_of_staff') "
                "stays in the Rev 29 L1 tier range."
            )
    if organ_id == "holdout_arena_shift_budgets":
        return (
            "Update shift_budgets in fractalpus.config.json and .ops/fractalpus.json to Rev 64 ceilings "
            "(yellow_steps<=450, red_steps<=600, pcp_rotation_compactions<=1, red_compactions<=2, "
            "L0 yellow_turns<=120/red_turns<=150/yellow_steps<=700/red_steps<=900, default yellow_turns<=60/red_turns<=75)."
        )
    return f"Investigate and fix {organ_id} ({verdict}) so L1/L2/L3 activation levels pass with zero manual flags."
