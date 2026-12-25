"""Runtime Organ-Wiring & Live-Activation Audit for Fractalpus (Rev 32).

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads — never reads or logs ``JEV_API_KEY``).

Evaluates the 9 core Fractalpus organs across 4 activation levels:
  - L1: Shipped & active config defaults are ON (not shadow/disabled/bypassed).
  - L2: Zero-flag runtime execution invokes the organ without manual flags.
  - L3: Clean downstream ``fractalpus init`` in an isolated temp repo activates it.
  - L4: Live ``.ops/`` receipts confirm real execution on mature repos.
"""

from __future__ import annotations

import argparse
import ast
import copy
import importlib
import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION: str = "1.0"

VERDICTS: tuple[str, ...] = (
    "ACTIVE_LIVE",       # L1+L2+L3+L4 pass
    "ACTIVE_DEFAULT",    # L1+L2+L3 pass; fresh repo with no L4 receipts yet
    "SHADOW_ONLY",       # FAIL — config or runtime stuck in shadow/dry-run mode
    "FLAG_GATED",        # FAIL — only fires when manual CLI flag/env override passed
    "BYPASSED",          # FAIL — static role_overrides/pin or budget bypasses organ
    "HALF_WIRED",        # FAIL — imported statically, default path never invokes or throws
    "DORMANT",           # WARN (FAIL in strict_live=True) — active in config, zero receipts after real waves
    "OPTIONAL_UNMERGED", # SKIP — optional_until_merged organ not yet on current branch
)

FAILING_VERDICTS: frozenset[str] = frozenset(
    {"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}
)

STRICT_LIVE_FAILING_VERDICTS: frozenset[str] = FAILING_VERDICTS | {"DORMANT"}

_VERDICT_PRECEDENCE: dict[str, int] = {
    "BYPASSED": 4,
    "SHADOW_ONLY": 3,
    "FLAG_GATED": 2,
    "HALF_WIRED": 1,
}

_DISABLED_MODES: frozenset[str] = frozenset(
    {"shadow", "off", "disabled", "dry_run", "dry-run"}
)

_L1_DEMOTING_OVERRIDE_ROLES: tuple[str, ...] = (
    "chief_of_staff",
    "architect",
    "lead",
    "planner",
)

_L2_DEMOTING_OVERRIDE_ROLES: tuple[str, ...] = (
    "builder",
    "integrator",
)

_DEMOTING_TARGETS: frozenset[str] = frozenset(
    {"worker", "subagent", "l3_subagent", "gemini-helium-low"}
)

_SAFETY_RAIL_KEYS: tuple[str, ...] = (
    "block_force_push",
    "block_no_verify",
    "block_direct_main_push",
    "block_rm_rf_worktree",
    "block_kill_by_name",
)

# Rev 32 halved shift budget ceilings
_REV32_MAX_YELLOW_STEPS = 150
_REV32_MAX_RED_STEPS = 200
_REV32_MAX_PCP_COMPACTIONS = 1
_REV32_MAX_RED_COMPACTIONS = 2
_REV32_MAX_L0_YELLOW_TURNS = 50
_REV32_MAX_L0_RED_TURNS = 60
_REV32_MAX_DEFAULT_YELLOW_TURNS = 30
_REV32_MAX_DEFAULT_RED_TURNS = 40

ORGANS_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "id": "auto_transmission",
        "name": "Automatic Transmission / Gear Shifting",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "ghost_hands_cul",
        "name": "Ghost Hands / MAX CUL",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "budget_ledger_privacy",
        "name": "BudgetLedger & Privacy Rails",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "specialization_overlays",
        "name": "Emergent Specialization Overlays & Cracked Squads",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "portals_skill_reflexes",
        "name": "Think With Portals & Physics-Not-Wishes Skill Reflexes",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "exorcist",
        "name": "Exorcist (/exorcise)",
        "required": False,
        "optional_until_merged": True,
    },
    {
        "id": "smartscripts_cerebellum",
        "name": "Procedural Cerebellum / SmartScripts",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "immune_guards_living_docs",
        "name": "Pre-PR / Immune Guards & Living Docs Parity",
        "required": True,
        "optional_until_merged": False,
    },
    {
        "id": "holdout_arena_shift_budgets",
        "name": "Holdout Arena & Shift Budgets",
        "required": True,
        "optional_until_merged": False,
    },
)

_ORGANS_BY_ID: dict[str, dict[str, Any]] = {spec["id"]: spec for spec in ORGANS_REGISTRY}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _code_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _package_root() -> Path:
    try:
        from ._paths import get_plugin_root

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
            [sys.executable, "-m", "fractalpus", "init", str(tmp_dir)],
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
            "Update shift_budgets in fractalpus.config.json and .ops/fractalpus.json to Rev 32 halved ceilings "
            "(yellow_steps<=150, red_steps<=200, pcp_rotation_compactions<=1, red_compactions<=2, "
            "L0 yellow_turns<=50/red_turns<=60, default yellow_turns<=30/red_turns<=40)."
        )
    return f"Investigate and fix {organ_id} ({verdict}) so L1/L2/L3 activation levels pass with zero manual flags."


# ---------------------------------------------------------------------------
# Per-organ evaluators
# ---------------------------------------------------------------------------

def _inspect_auto_transmission_cfg(cfg: dict[str, Any], label: str) -> tuple[list[str], list[str], dict[str, int]]:
    shadow_issues: list[str] = []
    bypass_issues: list[str] = []
    fanout_caps: dict[str, int] = {}

    ar = cfg.get("adaptive_routing") if isinstance(cfg.get("adaptive_routing"), dict) else {}
    mode = ar.get("mode")
    if isinstance(mode, bool):
        if not mode:
            shadow_issues.append(f"{label}: adaptive_routing.mode is False")
    elif isinstance(mode, str):
        if mode.strip().lower() in _DISABLED_MODES:
            shadow_issues.append(f"{label}: adaptive_routing.mode={mode!r}")

    gs = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}
    if gs.get("auto_transmission") is False:
        bypass_issues.append(f"{label}: gear_state.auto_transmission is False")

    models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    role_overrides = models.get("role_overrides") if isinstance(models.get("role_overrides"), dict) else {}
    for role in _L1_DEMOTING_OVERRIDE_ROLES + _L2_DEMOTING_OVERRIDE_ROLES:
        target = role_overrides.get(role)
        if isinstance(target, str) and target.strip().lower() in _DEMOTING_TARGETS:
            bypass_issues.append(f"{label}: models.role_overrides[{role!r}]={target!r}")

    gears = cfg.get("gears") if isinstance(cfg.get("gears"), dict) else {}
    for gear_name, gear_spec in gears.items():
        if isinstance(gear_spec, dict):
            cap = gear_spec.get("fanout_cap")
            if isinstance(cap, int) and not isinstance(cap, bool):
                fanout_caps[f"{label}.{gear_name}"] = cap

    return shadow_issues, bypass_issues, fanout_caps


def _audit_auto_transmission(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
    config_override: dict[str, Any] | None,
) -> dict[str, Any]:
    # L1: Inspect BOTH shipped and active config.
    s_shadow, s_bypass, s_caps = _inspect_auto_transmission_cfg(shipped_cfg, "shipped")
    a_shadow, a_bypass, a_caps = _inspect_auto_transmission_cfg(active_cfg, "active")

    shadow_issues = s_shadow + a_shadow
    bypass_issues = s_bypass + a_bypass
    fanout_caps = {**s_caps, **a_caps}

    l1_verdict: str | None = None
    if bypass_issues or shadow_issues:
        # Precedence: BYPASSED > SHADOW_ONLY
        if bypass_issues:
            l1_verdict = "BYPASSED"
        else:
            l1_verdict = "SHADOW_ONLY"
        l1_status = "fail"
        parts = bypass_issues + shadow_issues
        if fanout_caps:
            parts.append(f"non-null fanout_cap warnings: {fanout_caps}")
        l1_detail = "; ".join(parts)
    else:
        l1_status = "pass"
        l1_detail = "Shipped and active configs have auto_transmission enabled without L1/L2 demoting overrides."
        if fanout_caps:
            l1_detail += f" (warn: non-null fanout_caps={fanout_caps})"

    l1 = _make_level(
        l1_status,
        l1_detail,
        {
            "shadow_issues": shadow_issues,
            "bypass_issues": bypass_issues,
            "fanout_caps": fanout_caps,
        },
    )

    # L2: Zero-flag runtime check.
    l2_verdict: str | None = None
    if config_override is not None:
        if config_override.get("_simulate_half_wired"):
            l2_verdict = "HALF_WIRED"
            l2 = _make_level(
                "fail",
                "Simulated half-wired runtime via config_override._simulate_half_wired.",
                {"mode": "config_override"},
            )
        else:
            ov_shadow, ov_bypass, ov_caps = _inspect_auto_transmission_cfg(active_cfg, "override")
            if ov_bypass:
                l2_verdict = "BYPASSED"
                l2 = _make_level(
                    "fail",
                    "Zero-flag routing bypassed under override config: " + "; ".join(ov_bypass),
                    {"mode": "config_override", "bypass_issues": ov_bypass, "fanout_caps": ov_caps},
                )
            elif ov_shadow:
                l2_verdict = "SHADOW_ONLY"
                l2 = _make_level(
                    "fail",
                    "Zero-flag routing stuck in shadow/disabled mode under override config: " + "; ".join(ov_shadow),
                    {"mode": "config_override", "shadow_issues": ov_shadow, "fanout_caps": ov_caps},
                )
            else:
                l2 = _make_level(
                    "pass",
                    "Zero-flag routing clean under override config.",
                    {"mode": "config_override", "fanout_caps": ov_caps},
                )
    else:
        added_pkg = _ensure_import_path(package_root)
        added_repo = False if repo_root == package_root else _ensure_import_path(repo_root)
        try:
            try:
                org_bus = importlib.import_module("scripts.org_bus")
            except ImportError:
                from ._paths import load_plugin_script

                org_bus = load_plugin_script("org_bus", alias="scripts.org_bus")
            route_fn = getattr(org_bus, "route_model_for_role", None)
            if not callable(route_fn):
                l2_verdict = "HALF_WIRED"
                l2 = _make_level(
                    "fail",
                    "scripts.org_bus.route_model_for_role is missing or not callable.",
                    {},
                )
            else:
                probe_cases = (
                    ("L1", "chief_of_staff"),
                    ("L1", "architect"),
                    ("L2", "builder"),
                )
                routed: dict[str, str] = {}
                demoted: list[str] = []
                try:
                    sig_params = inspect.signature(route_fn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                has_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                )
                route_kwargs: dict[str, Any] = {"cwd": repo_root}
                if has_var_kw or "use_jev" in sig_params:
                    route_kwargs["use_jev"] = False
                if has_var_kw or "emit_ledger" in sig_params:
                    route_kwargs["emit_ledger"] = False
                for lvl, role in probe_cases:
                    model = str(route_fn(lvl, role, **route_kwargs) or "").strip()
                    routed[f"{lvl}:{role}"] = model
                    if lvl == "L1" and _is_low_tier_model(model):
                        demoted.append(f"{lvl}:{role}->{model}")
                if demoted:
                    l2_verdict = "BYPASSED"
                    l2 = _make_level(
                        "fail",
                        "Zero-flag route_model_for_role demoted L1 role(s) below tier floor: " + ", ".join(demoted),
                        {"routed": routed, "demoted": demoted},
                    )
                else:
                    l2 = _make_level(
                        "pass",
                        "Zero-flag route_model_for_role kept L1 roles above low tier.",
                        {"routed": routed},
                    )
        except Exception as exc:  # noqa: BLE001
            l2_verdict = "HALF_WIRED"
            l2 = _make_level(
                "fail",
                f"Failed to execute scripts.org_bus.route_model_for_role: {type(exc).__name__}: {exc}",
                {},
            )
        finally:
            if added_repo and str(repo_root) in sys.path:
                sys.path.remove(str(repo_root))
            if added_pkg and str(package_root) in sys.path:
                sys.path.remove(str(package_root))

    # L3: Downstream init config check.
    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        g_shadow, g_bypass, g_caps = _inspect_auto_transmission_cfg(gen, "init")
        if g_bypass or g_shadow:
            return _make_level(
                "fail",
                "Downstream init generated non-active/bypassed auto_transmission config: "
                + "; ".join(g_bypass + g_shadow),
                {"shadow_issues": g_shadow, "bypass_issues": g_bypass, "fanout_caps": g_caps},
            )
        return _make_level(
            "pass",
            "Downstream init generated active auto_transmission defaults.",
            {"fanout_caps": g_caps},
        )

    l3 = _l3_level_from_shared(init_res, _check_l3)

    # L4: Live receipts check.
    ops = repo_root / ".ops"
    receipt_candidates = (
        ops / "routing_ledger.jsonl",
        ops / "gear_state.json",
        ops / "jev_receipts.jsonl",
    )
    found = [p.name for p in receipt_candidates if _is_nonempty_file(p)]
    if found:
        l4 = _make_level("pass", f"Found routing receipt(s): {', '.join(found)}.", {"files": found})
    else:
        l4 = _make_level("missing", "No non-empty routing_ledger.jsonl / gear_state.json / jev_receipts.jsonl.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )


def _audit_ghost_hands_cul(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    s_cul = shipped_cfg.get("cul") if isinstance(shipped_cfg.get("cul"), dict) else {}
    a_cul = active_cfg.get("cul") if isinstance(active_cfg.get("cul"), dict) else {}
    s_en = s_cul.get("enabled")
    a_en = a_cul.get("enabled")

    l1_verdict: str | None = None
    if s_en is False or a_en is False:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled must be True by default (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    elif s_en is not True and a_en is not True:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled is missing or non-boolean True (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    else:
        l1 = _make_level(
            "pass",
            "cul.enabled is True by default in shipped and active config.",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )

    gh_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/ghost_hands.py")
    client_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/culd_client.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/cul/ghost_hands.py", gh_path),
            ("fractalpus/cul/culd_client.py", client_path),
        )
        if p is None
    ]
    if missing:
        l2_verdict = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing CUL runtime file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        errs: list[str] = []
        for p in (gh_path, client_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"CUL syntax check failed: {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_verdict = None
            l2 = _make_level(
                "pass",
                "ghost_hands.py and culd_client.py exist and compile cleanly.",
                {"files": [str(gh_path), str(client_path)]},
            )

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        gen_cul = gen.get("cul") if isinstance(gen.get("cul"), dict) else {}
        if gen_cul.get("enabled") is False:
            return _make_level("fail", "Downstream init disabled cul.enabled.", {"cul_enabled": False})
        return _make_level("pass", "Downstream init preserves cul.enabled default.", {"cul_enabled": gen_cul.get("enabled")})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    found = [p.name for p in (ops / "cul_outcomes.jsonl", ops / "ghost_hands_probe.json") if _is_nonempty_file(p)]
    if found:
        l4 = _make_level("pass", f"Found CUL receipt(s): {', '.join(found)}.", {"files": found})
    else:
        l4 = _make_level("missing", "No non-empty cul_outcomes.jsonl or ghost_hands_probe.json.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )


def _audit_budget_ledger_privacy(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    s_rails = shipped_cfg.get("safety_rails") if isinstance(shipped_cfg.get("safety_rails"), dict) else {}
    a_rails = active_cfg.get("safety_rails") if isinstance(active_cfg.get("safety_rails"), dict) else {}
    bad_rails: list[str] = []
    for key in _SAFETY_RAIL_KEYS:
        if s_rails.get(key) is not True:
            bad_rails.append(f"shipped.safety_rails.{key}={s_rails.get(key)!r}")
        if a_rails.get(key) is not True:
            bad_rails.append(f"active.safety_rails.{key}={a_rails.get(key)!r}")

    gi_path = _find_repo_file(repo_root, package_root, ".gitignore")
    gi_text = ""
    if gi_path is not None:
        try:
            gi_text = gi_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            gi_text = ""
    gi_missing: list[str] = []
    if ".env" not in gi_text:
        gi_missing.append(".env")
    if "*.local.json" not in gi_text:
        gi_missing.append("*.local.json")
    if ".ops/" not in gi_text and ".ops/captures/" not in gi_text:
        gi_missing.append(".ops/ (or .ops/captures/)")

    l1_verdict: str | None = None
    if bad_rails:
        l1_verdict = "BYPASSED"
        l1 = _make_level(
            "fail",
            "Fail-closed safety_rails booleans disabled: " + ", ".join(bad_rails),
            {"bad_rails": bad_rails, "gitignore_missing": gi_missing},
        )
    elif gi_missing:
        l1_verdict = "HALF_WIRED"
        l1 = _make_level(
            "fail",
            ".gitignore missing privacy patterns: " + ", ".join(gi_missing),
            {"bad_rails": [], "gitignore_missing": gi_missing},
        )
    else:
        l1 = _make_level(
            "pass",
            "All fail-closed safety_rails are True and .gitignore covers .env, *.local.json, and .ops/ paths.",
            {"safety_rails_checked": list(_SAFETY_RAIL_KEYS)},
        )

    ledger_path = _find_repo_file(repo_root, package_root, "fractalpus/budget/ledger.py")
    if ledger_path is None:
        l2_verdict: str | None = "HALF_WIRED"
        l2 = _make_level("fail", "Missing fractalpus/budget/ledger.py.", {})
    else:
        ok, err = _syntax_check_file(ledger_path)
        if not ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"budget/ledger.py failed syntax check: {err}", {})
        else:
            l2_verdict = None
            l2 = _make_level("pass", "fractalpus/budget/ledger.py exists and compiles cleanly.", {"file": str(ledger_path)})

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gi = res.get("gitignore_text") or ""
        missing_gi = [pat for pat in (".env", "*.local.json") if pat not in gi]
        if missing_gi:
            return _make_level(
                "fail",
                "Downstream init .gitignore missing patterns: " + ", ".join(missing_gi),
                {"missing": missing_gi},
            )
        return _make_level("pass", "Downstream init .gitignore covers .env and *.local.json.", {})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    ledger_hits = _has_nonempty_match(ops, "budget_ledger*")
    if ledger_hits:
        l4 = _make_level("pass", f"Found budget ledger receipt(s): {', '.join(ledger_hits)}.", {"files": ledger_hits})
    else:
        l4 = _make_level("missing", "No non-empty .ops/budget_ledger* receipt found.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )


def _audit_specialization_overlays(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    sel_path = _find_repo_file(repo_root, package_root, "fractalpus/specialization_selector.py")
    bus_path = _find_repo_file(repo_root, package_root, "scripts/org_bus.py")

    if sel_path is None:
        l1 = _make_level("fail", "Missing fractalpus/specialization_selector.py.", {})
        l1_verdict: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "fractalpus/specialization_selector.py present.", {"file": str(sel_path)})
        l1_verdict = None

    l2_verdict: str | None = None
    if sel_path is None or bus_path is None:
        l2_verdict = "HALF_WIRED"
        l2 = _make_level("fail", "Missing specialization_selector.py or scripts/org_bus.py.", {})
    else:
        ok, err = _syntax_check_file(sel_path)
        if not ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"specialization_selector.py syntax error: {err}", {})
        else:
            try:
                bus_text = bus_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                bus_text = ""
                l2_verdict = "HALF_WIRED"
                l2 = _make_level("fail", f"Could not read scripts/org_bus.py: {exc}", {})
            else:
                if "specialization_selector" in bus_text:
                    l2 = _make_level(
                        "pass",
                        "specialization_selector.py compiles and is wired into scripts/org_bus.py.",
                        {"referenced_in_org_bus": True},
                    )
                else:
                    l2_verdict = "HALF_WIRED"
                    l2 = _make_level(
                        "fail",
                        "specialization_selector is not referenced in scripts/org_bus.py default launch path.",
                        {"referenced_in_org_bus": False},
                    )

    l3 = _l3_level_from_shared(init_res)
    spec_hits = _has_nonempty_match(repo_root / ".ops" / "specialization", "*.jsonl")
    if spec_hits:
        l4 = _make_level("pass", f"Found specialization receipt(s): {', '.join(spec_hits)}.", {"files": spec_hits})
    else:
        l4 = _make_level("missing", "No non-empty .ops/specialization/*.jsonl receipts.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )


def _audit_portals_skill_reflexes(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    portal_path = _find_repo_file(repo_root, package_root, "fractalpus/portal_composer.py")
    hook_path = _find_repo_file(repo_root, package_root, "hooks/session_start.py")

    missing = [
        name
        for name, p in (
            ("fractalpus/portal_composer.py", portal_path),
            ("hooks/session_start.py", hook_path),
        )
        if p is None
    ]
    if missing:
        l1 = _make_level("fail", f"Missing file(s): {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Cannot verify portal/reflex runtime; missing: {', '.join(missing)}.", {"missing": missing})
        l1_verdict: str | None = "HALF_WIRED"
        l2_verdict: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "portal_composer.py and hooks/session_start.py present.", {})
        l1_verdict = None
        errs: list[str] = []
        for p in (portal_path, hook_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_verdict = None
            l2 = _make_level("pass", "portal_composer.py and hooks/session_start.py compile cleanly.", {})

    l3 = _l3_level_from_shared(init_res)

    ops = repo_root / ".ops"
    receipts: list[str] = []
    if _has_nonempty_match(ops / "pheromones", "*"):
        receipts.append("pheromones/")
    if _is_nonempty_file(ops / "cognitive_traces.jsonl"):
        receipts.append("cognitive_traces.jsonl")
    receipts.extend(_has_nonempty_match(ops, "portal*"))
    receipts.extend(_has_nonempty_match(ops, "skill_reflex*"))

    if receipts:
        l4 = _make_level("pass", f"Found portal/reflex receipt(s): {', '.join(receipts)}.", {"files": receipts})
    else:
        l4 = _make_level("missing", "No .ops/pheromones/, cognitive_traces.jsonl, portal*, or skill_reflex* receipts.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )


def _audit_exorcist(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    mod_path = _find_repo_file(repo_root, package_root, "fractalpus/exorcist.py")
    skill_path = _find_repo_file(repo_root, package_root, "skills/exorcise/SKILL.md")

    if mod_path is None and skill_path is None:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "verdict": "OPTIONAL_UNMERGED",
            "required": bool(spec["required"]),
            "optional_until_merged": bool(spec["optional_until_merged"]),
            "levels": {
                "l1_config_default_on": _make_level("skip", "Optional organ not yet merged on branch.", {}),
                "l2_zero_flag_runtime": _make_level("skip", "Neither fractalpus/exorcist.py nor skills/exorcise/SKILL.md exists.", {}),
                "l3_downstream_init": _make_level("skip", "Skipped (optional_until_merged).", {}),
                "l4_ops_receipts": _make_level("skip", "Skipped (optional_until_merged).", {}),
            },
            "reason": "Optional organ exorcist (#1866) not yet merged on this branch.",
            "remediation": "",
        }

    missing = [
        name
        for name, p in (
            ("fractalpus/exorcist.py", mod_path),
            ("skills/exorcise/SKILL.md", skill_path),
        )
        if p is None
    ]
    if missing:
        l1 = _make_level("fail", f"Partial exorcist merge; missing: {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        assert mod_path is not None
        l1 = _make_level("pass", "exorcist.py and skills/exorcise/SKILL.md both present.", {})
        l1_v = None
        ok, err = _syntax_check_file(mod_path)
        if not ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"exorcist.py syntax error: {err}", {})
        else:
            l2_v = None
            l2 = _make_level("pass", "exorcist.py compiles cleanly.", {})

    l3 = _l3_level_from_shared(init_res)
    exo_hits = _has_nonempty_match(repo_root / ".ops", "*exorcis*")
    if exo_hits:
        l4 = _make_level("pass", f"Found exorcist receipt(s): {', '.join(exo_hits)}.", {"files": exo_hits})
    else:
        l4 = _make_level("missing", "No exorcist receipts found in .ops/.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )


def _audit_smartscripts_cerebellum(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    ss_runtime = _find_repo_file(repo_root, package_root, "fractalpus/smartscripts/runtime.py")
    doctor_path = _find_repo_file(repo_root, package_root, "fractalpus/doctor.py")

    if ss_runtime is None:
        l1 = _make_level("fail", "Missing fractalpus/smartscripts/runtime.py.", {})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", "Cannot verify SmartScripts runtime; runtime.py missing.", {})
    else:
        doctor_mentions = False
        if doctor_path is not None:
            try:
                doctor_mentions = "smartscript" in doctor_path.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                doctor_mentions = False
        if doctor_mentions:
            l1 = _make_level("pass", "SmartScripts package present and referenced in fractalpus/doctor.py.", {"doctor_mentions": True})
            l1_v = None
        else:
            l1 = _make_level("fail", "fractalpus/doctor.py does not reference smartscript checks.", {"doctor_mentions": False})
            l1_v = "HALF_WIRED"

        ok, err = _syntax_check_file(ss_runtime)
        if not ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"smartscripts/runtime.py syntax error: {err}", {})
        else:
            l2_v = None
            l2 = _make_level("pass", "fractalpus/smartscripts/runtime.py compiles cleanly.", {"file": str(ss_runtime)})

    l3 = _l3_level_from_shared(init_res)
    ss_hits = _has_nonempty_match(repo_root / ".ops" / "smartscripts", "*")
    if ss_hits:
        l4 = _make_level("pass", f"Found {len(ss_hits)} SmartScript receipt(s) in .ops/smartscripts/.", {"files": ss_hits[:10]})
    else:
        l4 = _make_level("missing", "No non-empty files in .ops/smartscripts/.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )


def _audit_immune_guards_living_docs(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    required_files = (
        "scripts/check_public_hygiene.py",
        "scripts/borax_stub_audit.py",
        "hooks/guard_universal_safety.py",
        "scripts/check_release_parity.py",
        "scripts/sync_living_docs.py",
    )
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for rel in required_files:
        found = _find_repo_file(repo_root, package_root, rel)
        if found is None:
            missing.append(rel)
        else:
            resolved[rel] = found

    if missing:
        l1 = _make_level("fail", f"Missing immune guard / living docs file(s): {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Cannot verify guards; missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "All 5 immune guard and living-docs scripts are present.", {"files": list(required_files)})
        l1_v = None
        errs: list[str] = []
        for rel, path in resolved.items():
            ok, err = _syntax_check_file(path)
            if not ok:
                errs.append(f"{rel}: {err}")
        if errs:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_v = None
            l2 = _make_level("pass", "All 5 immune guard and living-docs scripts compile cleanly.", {"checked": len(resolved)})

    l3 = _l3_level_from_shared(init_res)

    ops = repo_root / ".ops"
    receipt_names = ("wire_audit.jsonl", "observer_witnessed.jsonl", "tier_outcomes.jsonl")
    found_r = [name for name in receipt_names if _is_nonempty_file(ops / name)]
    if found_r:
        l4 = _make_level("pass", f"Found immune/observer receipt(s): {', '.join(found_r)}.", {"files": found_r})
    else:
        l4 = _make_level("missing", "No non-empty wire_audit.jsonl / observer_witnessed.jsonl / tier_outcomes.jsonl.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )


def _check_shift_budgets(cfg: dict[str, Any], label: str) -> list[str]:
    violations: list[str] = []
    sb = cfg.get("shift_budgets")
    if not isinstance(sb, dict):
        return [f"{label}: shift_budgets missing or not an object"]

    checks = (
        ("yellow_steps", _REV32_MAX_YELLOW_STEPS),
        ("red_steps", _REV32_MAX_RED_STEPS),
        ("pcp_rotation_compactions", _REV32_MAX_PCP_COMPACTIONS),
        ("red_compactions", _REV32_MAX_RED_COMPACTIONS),
        ("yellow_turns", _REV32_MAX_DEFAULT_YELLOW_TURNS),
        ("red_turns", _REV32_MAX_DEFAULT_RED_TURNS),
    )
    for key, limit in checks:
        val = sb.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > limit:
            violations.append(f"{label}.shift_budgets.{key}={val} (max {limit})")

    by_level = sb.get("by_level")
    if isinstance(by_level, dict):
        l0_cfg = by_level.get("L0")
        if isinstance(l0_cfg, dict):
            yt = l0_cfg.get("yellow_turns")
            rt = l0_cfg.get("red_turns")
            if isinstance(yt, (int, float)) and not isinstance(yt, bool) and yt > _REV32_MAX_L0_YELLOW_TURNS:
                violations.append(
                    f"{label}.shift_budgets.by_level.L0.yellow_turns={yt} (max {_REV32_MAX_L0_YELLOW_TURNS})"
                )
            if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > _REV32_MAX_L0_RED_TURNS:
                violations.append(
                    f"{label}.shift_budgets.by_level.L0.red_turns={rt} (max {_REV32_MAX_L0_RED_TURNS})"
                )
    return violations


def _audit_holdout_arena_shift_budgets(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    s_violations = _check_shift_budgets(shipped_cfg, "shipped")
    a_violations = _check_shift_budgets(active_cfg, "active")
    violations = s_violations + a_violations

    if violations:
        l1_v: str | None = "BYPASSED"
        l1 = _make_level(
            "fail",
            "Shift budgets exceed Rev 32 halved ceilings: " + "; ".join(violations),
            {"shift_budget_violations": violations},
        )
    else:
        l1_v = None
        l1 = _make_level(
            "pass",
            "Shipped and active shift_budgets comply with Rev 32 halved ceilings.",
            {"shift_budget_violations": []},
        )

    gate_path = _find_repo_file(repo_root, package_root, "fractalpus/holdout_gate.py")
    arena_path = _find_repo_file(repo_root, package_root, "fractalpus/arena/singularity_arena.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/holdout_gate.py", gate_path),
            ("fractalpus/arena/singularity_arena.py", arena_path),
        )
        if p is None
    ]
    if missing:
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing holdout/arena file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        errs: list[str] = []
        for p in (gate_path, arena_path):
            assert p is not None
            ok, err = _syntax_check_file(p)
            if not ok:
                errs.append(f"{p.name}: {err}")
        if errs:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", f"Syntax error(s): {'; '.join(errs)}.", {"errors": errs})
        else:
            l2_v = None
            l2 = _make_level("pass", "holdout_gate.py and arena/singularity_arena.py compile cleanly.", {})

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        g_violations = _check_shift_budgets(gen, "init")
        if g_violations:
            return _make_level(
                "fail",
                "Downstream init shift_budgets exceed Rev 32 halved ceilings: " + "; ".join(g_violations),
                {"shift_budget_violations": g_violations},
            )
        return _make_level("pass", "Downstream init shift_budgets comply with Rev 32 ceilings.", {})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    receipts: list[str] = []
    receipts.extend(_has_nonempty_match(ops, "*holdout*"))
    receipts.extend(_has_nonempty_match(ops, "*arena*"))
    if receipts:
        l4 = _make_level("pass", f"Found holdout/arena receipt(s): {', '.join(receipts)}.", {"files": receipts})
    else:
        l4 = _make_level("missing", "No non-empty holdout/arena receipts in .ops/.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_organ_activation_audit(
    repo_root: Path | str | None = None,
    *,
    strict: bool = False,
    strict_live: bool = False,
    include_downstream_init: bool = True,
    organ_ids: Sequence[str] | None = None,
    config_override: dict[str, Any] | None = None,
    shipped_config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the 4-level Runtime Organ-Wiring & Live-Activation Audit."""
    t0 = time.perf_counter()
    pkg_root = _package_root()
    root = _resolve_repo_root(repo_root)

    shipped_cfg, active_cfg, _sources = _load_configs(
        root,
        pkg_root,
        config_override,
        shipped_config_override,
    )
    has_prior_waves = _has_prior_wave_receipts(root)

    if organ_ids is not None:
        selected_ids = list(organ_ids)
        unknown = [oid for oid in selected_ids if oid not in _ORGANS_BY_ID]
        if unknown:
            raise ValueError(f"Unknown organ id(s): {', '.join(unknown)}")
        specs = tuple(_ORGANS_BY_ID[oid] for oid in selected_ids)
    else:
        specs = ORGANS_REGISTRY

    init_res: dict[str, Any] | None = None
    if include_downstream_init:
        init_res = _run_shared_downstream_init(pkg_root)

    organs: list[dict[str, Any]] = []
    for spec in specs:
        oid = spec["id"]
        if oid == "auto_transmission":
            entry = _audit_auto_transmission(
                spec, root, pkg_root, shipped_cfg, active_cfg, init_res, has_prior_waves, config_override
            )
        elif oid == "ghost_hands_cul":
            entry = _audit_ghost_hands_cul(
                spec, root, pkg_root, shipped_cfg, active_cfg, init_res, has_prior_waves
            )
        elif oid == "budget_ledger_privacy":
            entry = _audit_budget_ledger_privacy(
                spec, root, pkg_root, shipped_cfg, active_cfg, init_res, has_prior_waves
            )
        elif oid == "specialization_overlays":
            entry = _audit_specialization_overlays(
                spec, root, pkg_root, init_res, has_prior_waves
            )
        elif oid == "portals_skill_reflexes":
            entry = _audit_portals_skill_reflexes(
                spec, root, pkg_root, init_res, has_prior_waves
            )
        elif oid == "exorcist":
            entry = _audit_exorcist(
                spec, root, pkg_root, init_res, has_prior_waves
            )
        elif oid == "smartscripts_cerebellum":
            entry = _audit_smartscripts_cerebellum(
                spec, root, pkg_root, init_res, has_prior_waves
            )
        elif oid == "immune_guards_living_docs":
            entry = _audit_immune_guards_living_docs(
                spec, root, pkg_root, init_res, has_prior_waves
            )
        elif oid == "holdout_arena_shift_budgets":
            entry = _audit_holdout_arena_shift_budgets(
                spec, root, pkg_root, shipped_cfg, active_cfg, init_res, has_prior_waves
            )
        else:  # pragma: no cover
            raise ValueError(f"Unhandled organ id: {oid}")
        organs.append(entry)

    counts = {v.lower(): 0 for v in VERDICTS}
    fail_set = STRICT_LIVE_FAILING_VERDICTS if strict_live else FAILING_VERDICTS
    failing_organs: list[str] = []

    for o in organs:
        verdict = o["verdict"]
        key = verdict.lower()
        if key in counts:
            counts[key] += 1
        if verdict in fail_set:
            failing_organs.append(o["id"])

    ok = len(failing_organs) == 0
    exit_code = 0 if ok else 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus.organ_activation_audit",
        "repo_root": str(root),
        "ok": ok,
        "strict": bool(strict),
        "strict_live": bool(strict_live),
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "summary": {
            "total": len(organs),
            "active_live": counts["active_live"],
            "active_default": counts["active_default"],
            "shadow_only": counts["shadow_only"],
            "flag_gated": counts["flag_gated"],
            "bypassed": counts["bypassed"],
            "half_wired": counts["half_wired"],
            "dormant": counts["dormant"],
            "optional_unmerged": counts["optional_unmerged"],
            "failing": len(failing_organs),
        },
        "failing_organs": failing_organs,
        "organs": organs,
    }


def format_human(report: dict[str, Any]) -> str:
    """Render a human-readable summary of an organ activation audit report."""
    s = report.get("summary", {})
    status = "OK" if report.get("ok") else "FAIL"
    lines = [
        f"Organ Activation Audit: {status} (exit_code={report.get('exit_code')}, "
        f"elapsed={report.get('elapsed_ms')}ms)",
        f"Repo: {report.get('repo_root')}",
        (
            f"Summary: total={s.get('total', 0)} active_live={s.get('active_live', 0)} "
            f"active_default={s.get('active_default', 0)} shadow_only={s.get('shadow_only', 0)} "
            f"flag_gated={s.get('flag_gated', 0)} bypassed={s.get('bypassed', 0)} "
            f"half_wired={s.get('half_wired', 0)} dormant={s.get('dormant', 0)} "
            f"optional_unmerged={s.get('optional_unmerged', 0)} failing={s.get('failing', 0)}"
        ),
        "",
    ]
    for o in report.get("organs", []):
        verdict = o.get("verdict", "")
        lines.append(f"  [{verdict:<17}] {o.get('id')} — {o.get('name')}")
        reason = o.get("reason")
        if reason and verdict != "ACTIVE_LIVE":
            lines.append(f"      reason: {reason}")
        remediation = o.get("remediation")
        if remediation:
            lines.append(f"      fix:    {remediation}")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.organ_activation_audit",
        description="Runtime Organ-Wiring & Live-Activation Audit (Rev 32).",
    )
    parser.add_argument("--repo", dest="repo", default=None, help="Target repository root path.")
    parser.add_argument("--strict", action="store_true", help="Fail on any organ in FAILING_VERDICTS.")
    parser.add_argument(
        "--strict-live",
        dest="strict_live",
        action="store_true",
        help="Fail on FAILING_VERDICTS and also DORMANT organs.",
    )
    parser.add_argument(
        "--no-init",
        dest="no_init",
        action="store_true",
        help="Skip isolated downstream `fractalpus init` check (L3).",
    )
    parser.add_argument(
        "--organ",
        dest="organs",
        action="append",
        default=None,
        help="Limit audit to specific organ ID(s); may be repeated.",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    report = run_organ_activation_audit(
        repo_root=args.repo,
        strict=args.strict,
        strict_live=args.strict_live,
        include_downstream_init=not args.no_init,
        organ_ids=args.organs,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human(report))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
