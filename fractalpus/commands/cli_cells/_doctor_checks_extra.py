"""Extended health checks invoked by ``doctor_checks_cell._run_doctor_checks``."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _VALID_L2_ENFORCE_MODES,
    _cli_attr,
    _find_banned_substring,
    _get_models_dict,
    _load_effective_config,
    _load_script_module,
    _with_l3_model_defaults,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

AddCheckFn = Callable[[str, str, str], None]

_LANG_TO_EXEC: dict[str, str] = {
    "rust": "rustc", "python": "python", "typescript": "node", "javascript": "node",
    "go": "go", "java": "java", "csharp": "dotnet", "c#": "dotnet", "ruby": "ruby",
    "php": "php", "kotlin": "java", "elixir": "elixir", "zig": "zig",
}


def _collect_remediation_cmds(items: list[str]) -> list[str]:
    cmds: list[str] = []
    for text in items:
        m_tier = re.search(r"\bmodels\.([a-z0-9_]+)\b", str(text))
        if m_tier:
            hint = f"fractalpus models set --{m_tier.group(1)} <allowed_model>"
            if hint not in cmds:
                cmds.append(hint)
    return cmds


def _is_nonneg_int_or_none(val: Any) -> bool:
    return val is None or (isinstance(val, int) and not isinstance(val, bool) and val >= 0)


def _check_config_contradictions(eff_cfg: dict[str, Any], plugin_root: Path, add_check: AddCheckFn) -> None:
    cfg_loader = _cli_attr("_load_script_module", _load_script_module)("config_loader", plugin_root=plugin_root)
    validate_eff_fn = getattr(cfg_loader, "validate_effective_config", None) if cfg_loader is not None else None
    if not (callable(validate_eff_fn) and isinstance(eff_cfg, dict)):
        return
    raw_res = validate_eff_fn(eff_cfg)
    if isinstance(raw_res, dict):
        is_ok = bool(raw_res.get("ok", True))
        errors = [str(e) for e in (raw_res.get("errors") or [])]
        issues = list(errors)
        remed_sources = list(errors)
        for c in raw_res.get("contradictions") or []:
            if isinstance(c, dict):
                c_path = str(c.get("path") or "")
                issues.append(f"{c_path}: {c.get('model')} ({c.get('reason')})")
                remed_sources.append(c_path)
            else:
                issues.append(str(c))
                remed_sources.append(str(c))
        warn_items = [str(w) for w in list(raw_res.get("warnings") or []) + list(raw_res.get("provenance_issues") or [])]
        if not is_ok or issues:
            remed_cmds = _collect_remediation_cmds(remed_sources)
            suffix = f" (remediate: {'; '.join(remed_cmds)})" if remed_cmds else ""
            add_check("config_contradictions", "FAIL", f"{len(issues)} config contradiction(s): {'; '.join(issues[:5])}{suffix}")
        elif warn_items:
            add_check("config_contradictions", "WARN", f"{len(warn_items)} config warning(s): {'; '.join(warn_items[:5])}")
        else:
            add_check("config_contradictions", "PASS", "no tier/role/gear vs banned_models contradictions")
        return

    cfg_contradictions = [str(x) for x in (raw_res or [])]
    if cfg_contradictions:
        remed_cmds = _collect_remediation_cmds(cfg_contradictions)
        suffix = f" (remediate: {'; '.join(remed_cmds)})" if remed_cmds else ""
        add_check("config_contradictions", "FAIL", f"{len(cfg_contradictions)} config contradiction(s): {'; '.join(cfg_contradictions[:5])}{suffix}")
    else:
        add_check("config_contradictions", "PASS", "no tier/role/gear vs banned_models contradictions")


def _check_topology_and_l3(repo_dir: Path, plugin_root: Path, add_check: AddCheckFn) -> dict[str, Any] | None:
    """Validate effective config contradictions, topology schema, and L3 model tiers."""
    load_eff = _cli_attr("_load_effective_config", _load_effective_config)
    eff_cfg: dict[str, Any] | None = None
    try:
        eff_cfg = load_eff(repo_dir=repo_dir)
        _check_config_contradictions(eff_cfg, plugin_root, add_check)
        topo = eff_cfg.get("topology")
        topo_errors: list[str] = []
        l3_summary: list[str] = []
        if not isinstance(topo, dict):
            topo_errors.append("missing or non-object 'topology'")
        else:
            if not isinstance(topo.get("fanout_law"), dict):
                topo_errors.append("fanout_law must be an object")
            if not isinstance(topo.get("enforce_topology_hook"), bool):
                topo_errors.append("enforce_topology_hook must be a boolean")
            if not isinstance(topo.get("forbid_direct_code_edits_at"), list):
                topo_errors.append("forbid_direct_code_edits_at must be a list")
            if not isinstance(topo.get("allowed_coordinator_edit_globs"), list):
                topo_errors.append("allowed_coordinator_edit_globs must be a list")
            for k in ("max_parallel_l1", "max_parallel_l2_per_l1", "max_workers_per_l2"):
                if not _is_nonneg_int_or_none(topo.get(k)):
                    topo_errors.append(f"{k} must be null, 0 (unlimited), or a positive integer")
            for k in ("max_parallel_l3_per_l2", "max_subagents_per_l3", "l2_direct_edit_soft_limit"):
                if k not in topo:
                    l3_summary.append(f"{k}=unset")
                    continue
                v = topo[k]
                if k == "l2_direct_edit_soft_limit":
                    if not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
                        topo_errors.append(f"{k} must be a non-negative integer (>= 0)")
                    else:
                        l3_summary.append(f"{k}={v}")
                elif not _is_nonneg_int_or_none(v):
                    topo_errors.append(f"{k} must be null, 0 (unlimited), or a positive integer")
                else:
                    l3_summary.append(f"{k}={'unlimited' if not v else v}")
            if "l2_enforce_mode" in topo:
                mv = topo["l2_enforce_mode"]
                if not (isinstance(mv, str) and mv.strip().lower() in _VALID_L2_ENFORCE_MODES):
                    topo_errors.append(f"l2_enforce_mode must be one of {'|'.join(_VALID_L2_ENFORCE_MODES)}")
                else:
                    l3_summary.append(f"l2_enforce_mode={mv.strip().lower()}")
            else:
                l3_summary.append("l2_enforce_mode=unset")
        if topo_errors:
            add_check("topology_config", "FAIL", "; ".join(topo_errors))
        else:
            add_check("topology_config", "PASS", f"effective topology config valid ({', '.join(l3_summary)})")
    except Exception as exc:
        add_check("topology_config", "FAIL", f"error loading topology config: {exc}")

    try:
        if eff_cfg is None:
            eff_cfg = load_eff(repo_dir=repo_dir)
        raw_models = eff_cfg.get("models")
        l3_errors: list[str] = []
        l3_model_summary: list[str] = []
        if not isinstance(raw_models, dict):
            l3_errors.append("missing or non-object 'models'")
        else:
            fallback_map = _with_l3_model_defaults(_get_models_dict(eff_cfg))
            for tier in ("l3", "l3_subagent"):
                if tier in raw_models:
                    val = raw_models[tier]
                    if not isinstance(val, str) or not val.strip():
                        l3_errors.append(f"models.{tier} must be a non-empty string")
                    else:
                        cleaned = val.strip()
                        hit = _find_banned_substring(cleaned, eff_cfg, allow_l0=False)
                        if hit is not None:
                            l3_errors.append(
                                f"models.{tier}={cleaned!r} matches banned substring {hit!r} "
                                f"(remediate: fractalpus models set --{tier} <allowed_model>)"
                            )
                        else:
                            l3_model_summary.append(f"{tier}={cleaned}")
                else:
                    fb = fallback_map.get(tier, "")
                    l3_model_summary.append(f"{tier}={fb} (fallback)" if fb else f"{tier}=unset")
        if l3_errors:
            add_check("l3_models", "FAIL", "; ".join(l3_errors))
        else:
            add_check("l3_models", "PASS", f"effective L3 models valid ({', '.join(l3_model_summary)})")
    except Exception as exc:
        add_check("l3_models", "FAIL", f"error validating L3 models: {exc}")

    return eff_cfg


def _check_repo_toolchains(repo_dir: Path, eff_cfg: dict[str, Any] | None, add_check: AddCheckFn) -> dict[str, list[str]]:
    """Advisory check of detected repo toolchain binaries."""
    repo_profile = eff_cfg.get("repo_profile") if (eff_cfg and isinstance(eff_cfg.get("repo_profile"), dict)) else None
    raw_cmds: list[str] = []
    detected_bins_set: set[str] = set()
    if repo_profile is None:
        if any((repo_dir / m).is_file() for m in ("pyproject.toml", "setup.py", "setup.cfg")):
            detected_bins_set.add("python")
        if (repo_dir / "Cargo.toml").is_file():
            detected_bins_set.add("rustc")
        if any((repo_dir / m).is_file() for m in ("package.json", "tsconfig.json")):
            detected_bins_set.add("node")
        if (repo_dir / "go.mod").is_file():
            detected_bins_set.add("go")
    if isinstance(repo_profile, dict):
        prof_cmds = repo_profile.get("commands")
        if isinstance(prof_cmds, dict):
            for key in ("test", "lint", "typecheck", "build"):
                if isinstance(prof_cmds.get(key), list):
                    raw_cmds.extend(str(v).strip() for v in prof_cmds[key] if str(v).strip())
        for lang in repo_profile.get("languages") or []:
            mapped = _LANG_TO_EXEC.get(lang.strip().lower()) if isinstance(lang, str) else None
            if mapped:
                detected_bins_set.add(mapped)
        for pkg in repo_profile.get("packages") or []:
            if not isinstance(pkg, dict):
                continue
            pkg_lang = pkg.get("language")
            mapped = _LANG_TO_EXEC.get(pkg_lang.strip().lower()) if isinstance(pkg_lang, str) else None
            if mapped:
                detected_bins_set.add(mapped)
            pkg_cmds = pkg.get("commands")
            if isinstance(pkg_cmds, dict):
                for key in ("test", "lint", "typecheck", "build"):
                    vals = pkg_cmds.get(key)
                    if isinstance(vals, str) and vals.strip():
                        raw_cmds.append(vals.strip())
                    elif isinstance(vals, list):
                        raw_cmds.extend(str(v).strip() for v in vals if isinstance(v, str) and v.strip())
            elif isinstance(pkg_cmds, list):
                raw_cmds.extend(str(v).strip() for v in pkg_cmds if isinstance(v, str) and v.strip())

    for cmd_str in raw_cmds:
        s = cmd_str.strip()
        if not s or s.startswith("(") or s.startswith("cd "):
            continue
        head = s.split()[0]
        if ("/" in head or "\\" in head) and not (head.startswith("./") or head.startswith(".\\")):
            continue
        detected_bins_set.add(head)

    detected_bins = sorted(detected_bins_set)
    found_bins: list[str] = []
    missing_bins: list[str] = []
    for bin_name in detected_bins:
        if bin_name.startswith("./") or bin_name.startswith(".\\"):
            (found_bins if (repo_dir / bin_name).is_file() else missing_bins).append(bin_name)
        elif "/" in bin_name or "\\" in bin_name:
            continue
        elif shutil.which(bin_name) is not None:
            found_bins.append(bin_name)
        else:
            missing_bins.append(bin_name)

    if not detected_bins:
        add_check("repo_toolchains", "PASS", "no repo toolchain commands detected")
    elif not missing_bins:
        add_check("repo_toolchains", "PASS", f"all detected toolchains available ({', '.join(found_bins)})")
    else:
        add_check("repo_toolchains", "WARN", f"missing optional toolchain(s): {', '.join(missing_bins)} (found: {', '.join(found_bins) or 'none'})")
    return {"detected": detected_bins, "found": found_bins, "missing": missing_bins}


def _check_accelerators(plugin_root: Path, add_check: AddCheckFn) -> dict[str, dict[str, str]]:
    """Advisory check for optional JEV and Astra accelerators (offline-safe)."""
    load_script = _cli_attr("_load_script_module", _load_script_module)
    jev_status, jev_detail = "degraded_offline_safe", "JEV_API_KEY not configured (offline-safe)"
    # The adapter gives a nonempty environment override strict precedence.
    # Only import its transport stack for file, local-config or registry lookup.
    raw_key = os.environ.get("JEV_API_KEY", "")
    jev_key_present = bool(raw_key.replace("\ufeff", "").strip())
    jev_mod = None if raw_key else load_script("jev_adapter", plugin_root=plugin_root)
    if jev_key_present:
        jev_detail = "configured via env"
    elif jev_mod is not None and callable(getattr(jev_mod, "resolve_api_key", None)):
        try:
            _jev_key, jev_src = jev_mod.resolve_api_key()
            jev_key_present = bool(_jev_key)
            if jev_key_present:
                jev_detail = f"configured via {jev_src}"
        except Exception as exc:
            jev_status, jev_detail = "degraded", f"JEV configuration check failed ({type(exc).__name__})"

    if jev_key_present:
        try:
            from fractalpus.jev_features import extract_topology_features

            if callable(extract_topology_features):
                jev_status = "ready"
            else:
                jev_status, jev_detail = "degraded", "fractalpus.jev_features.extract_topology_features is not callable"
        except Exception as exc:  # noqa: BLE001
            jev_status, jev_detail = "degraded", f"fractalpus.jev_features import failed: {exc}"

    astra_status, astra_detail = "degraded_offline_safe", "codex executable not found (offline-safe)"
    # Resolve common installs without loading the dispatcher and its policy,
    # scar-harvesting and PCP dependencies just to locate an executable.
    from fractalpus.capability_discovery import _discover_harness_binary_extra

    codex_found = bool(_discover_harness_binary_extra("codex") or shutil.which("codex"))
    if not codex_found:
        astra_mod = load_script("invoke_astra_portable", plugin_root=plugin_root)
        discover = getattr(astra_mod, "discover_codex_exe", None)
        if callable(discover):
            try:
                codex_found = bool(discover())
            except FileNotFoundError:
                pass
            except Exception as exc:
                astra_status, astra_detail = "degraded", f"Codex discovery failed: {exc}"
    if codex_found:
        astra_status, astra_detail = "ready", "codex executable available"

    add_check(
        "accelerators",
        "PASS" if (jev_status == "ready" and astra_status == "ready") else "WARN",
        f"jev={jev_status}, astra={astra_status} (optional; offline-safe)",
    )
    return {
        "jev": {"status": jev_status, "detail": jev_detail},
        "astra": {"status": astra_status, "detail": astra_detail},
    }


_PIP_DEBRIS_DIR_RE = re.compile(
    r"^(?:"
    r"~+ractalpus-.*\.(?:dist-info|egg-info)"
    r"|~-fractalpus-.*\.(?:dist-info|egg-info)"
    r"|~[~%\-=+#@!0-9].+"
    r"|~[^/\\]+\.(?:dist-info|egg-info)"
    r")$",
    re.IGNORECASE,
)
_SKIP_DEBRIS_WALK_DIRS = frozenset({
    "__pycache__",
    ".git",
    "_plugin_root",
    "target",
    "node_modules",
    ".venv",
})


def _is_pip_debris_dirname(name: str) -> bool:
    return len(name) >= 2 and name.startswith("~") and _PIP_DEBRIS_DIR_RE.match(name) is not None


def _scan_dir_pip_debris(
    target_dir: Path,
    *,
    prefix: str,
    add_fn: Callable[[str], None],
) -> None:
    """Bounded depth-1 ``os.scandir`` pass for ``~*`` pip temp directories."""
    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                if entry.name in _SKIP_DEBRIS_WALK_DIRS:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _is_pip_debris_dirname(entry.name):
                    add_fn(f"{prefix}{entry.name}")
    except OSError:
        return


def _collect_pip_debris(plugins_dir: Path, installed_pkg_dir: Path | None) -> list[str]:
    debris: list[str] = []
    seen_labels: set[str] = set()

    def _add(label: str) -> None:
        if label not in seen_labels:
            seen_labels.add(label)
            debris.append(label)

    # Depth-1 scan over plugins_dir and installed_pkg_dir.parent (site-packages).
    seen_top_dirs: set[str] = set()
    top_candidates: tuple[Path | None, ...] = (
        plugins_dir,
        installed_pkg_dir.parent if installed_pkg_dir is not None else None,
    )
    for cand in top_candidates:
        if cand is None:
            continue
        key = os.path.normcase(os.path.normpath(str(cand)))
        if key in seen_top_dirs:
            continue
        try:
            if not cand.is_dir() or cand.is_symlink():
                continue
        except OSError:
            continue
        seen_top_dirs.add(key)
        _scan_dir_pip_debris(cand, prefix="", add_fn=_add)

    # Depth-1 scan over installed_pkg_dir and plugins_dir/fractalpus (no recursive walk).
    seen_pkg_dirs: set[str] = set()
    for cand in (installed_pkg_dir, plugins_dir / "fractalpus"):
        if cand is None:
            continue
        key = os.path.normcase(os.path.normpath(str(cand)))
        if key in seen_pkg_dirs:
            continue
        try:
            if not cand.is_dir() or cand.is_symlink():
                continue
        except OSError:
            continue
        seen_pkg_dirs.add(key)
        _scan_dir_pip_debris(cand, prefix="fractalpus/", add_fn=_add)

    return sorted(debris)


def _check_wheel_plugin_parity(plugin_root: Path, plugins_dir: Path, add_check: AddCheckFn) -> None:
    """Check wheel-vs-plugin version parity and leftover ~* pip temp debris."""
    wheel_ver = ""
    installed_pkg_dir: Path | None = None
    try:
        import fractalpus as _fp

        cand = getattr(_fp, "__version__", None)
        if isinstance(cand, str) and cand.strip():
            wheel_ver = cand.strip()
        fp_file = getattr(_fp, "__file__", None)
        if isinstance(fp_file, str) and fp_file:
            installed_pkg_dir = Path(fp_file).resolve().parent
    except Exception:  # noqa: BLE001
        pass
    if not wheel_ver:
        try:
            import importlib.metadata as _im

            wheel_ver = _im.version("fractalpus").strip()
        except Exception:  # noqa: BLE001
            wheel_ver = ""

    debris = _collect_pip_debris(plugins_dir, installed_pkg_dir)

    plugin_ver = _cli_attr("get_plugin_version", get_plugin_version)(plugin_root)
    pyproject_ver = ""
    pyproject_path = plugin_root / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            m = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', pyproject_path.read_text(encoding="utf-8-sig"))
            if m:
                pyproject_ver = m.group(1).strip()
        except OSError:
            pyproject_ver = ""

    parity_errors: list[str] = []
    if debris:
        parity_errors.append(f"leftover ~* temp debris in {plugins_dir}: {', '.join(debris)}")
    if wheel_ver and plugin_ver and wheel_ver != plugin_ver:
        parity_errors.append(f"wheel={wheel_ver} != plugin.json={plugin_ver}")
    if wheel_ver and pyproject_ver and wheel_ver != pyproject_ver:
        parity_errors.append(f"wheel={wheel_ver} != pyproject.toml={pyproject_ver}")

    if parity_errors:
        add_check("wheel_plugin_parity", "FAIL", "; ".join(parity_errors))
    else:
        add_check("wheel_plugin_parity", "PASS", f"wheel={wheel_ver or 'unknown'}, plugin={plugin_ver or 'unknown'} (no ~* debris)")


def _check_vitals_and_hygiene(repo_dir: Path, add_check: AddCheckFn) -> None:
    """Advisory Meta-RSI vitals and registry/worktree hygiene checks."""
    vitals_mod = None
    v_report: dict[str, Any] | None = None
    try:
        vitals_mod = _cli_attr("_load_script_module", _load_script_module)("org_vitals")
        run_fast_fn = getattr(vitals_mod, "run_fast_vitals", None) if vitals_mod is not None else None
        run_vitals_fn = run_fast_fn if callable(run_fast_fn) else (getattr(vitals_mod, "run_vitals", None) if vitals_mod is not None else None)
        if not callable(run_vitals_fn):
            add_check("vitals", "WARN", "advisory: org_vitals module unavailable")
        else:
            v_report = run_vitals_fn(repo_root=repo_dir, fast_local_only=True)
            if not isinstance(v_report, dict):
                add_check("vitals", "WARN", "advisory: org_vitals returned unexpected report type")
                v_report = None
            else:
                v_status = str(v_report.get("status", "")).strip().lower()
                v_health = str(v_report.get("health_state", "unknown")).strip() or "unknown"
                alarm_list = v_report.get("alarms") if isinstance(v_report.get("alarms"), list) else []
                borax_ck = (v_report.get("checks") or {}).get("borax_stub_audit") if isinstance(v_report.get("checks"), dict) else None
                borax_note = ", borax_stub_audit=skipped(fast)" if isinstance(borax_ck, dict) and borax_ck.get("status") == "skipped" else ""
                timed_out = [
                    name for name, row in (v_report.get("checks") or {}).items()
                    if isinstance(row, dict) and str(row.get("status")).upper() == "TIMED_OUT"
                ]
                if timed_out:
                    add_check("vitals", "TIMED_OUT", f"vitals timed out: {', '.join(timed_out)}")
                elif v_status == "ok" and not alarm_list and v_health not in {"degraded", "telemetry_unknown"}:
                    add_check("vitals", "PASS", f"health={v_health}, alarms=0{borax_note} (advisory)")
                else:
                    codes = [str(a.get("code", "")).strip() for a in alarm_list[:3] if isinstance(a, dict) and str(a.get("code", "")).strip()]
                    suffix = f" ({', '.join(codes)})" if codes else ""
                    add_check("vitals", "WARN", f"advisory: health={v_health}, alarms={len(alarm_list)}{suffix}{borax_note}")
    except Exception as exc:  # noqa: BLE001
        add_check("vitals", "WARN", f"advisory: vitals check error ({type(exc).__name__}: {exc})")

    try:
        cached_hygiene = (
            (v_report.get("checks") or {}).get("registry_worktree_hygiene")
            if isinstance(v_report, dict) and isinstance(v_report.get("checks"), dict)
            else None
        )
        if isinstance(cached_hygiene, dict) and cached_hygiene.get("status") not in (None, "TIMED_OUT"):
            h_report: Any = cached_hygiene
        else:
            hygiene_fn = getattr(vitals_mod, "check_registry_worktree_hygiene", None) if vitals_mod is not None else None
            if not callable(hygiene_fn):
                add_check("registry_worktree_hygiene", "WARN", "advisory: org_vitals.check_registry_worktree_hygiene unavailable")
                return
            h_report = hygiene_fn(repo_root=repo_dir, fast_local_only=True)
        if not isinstance(h_report, dict):
            add_check("registry_worktree_hygiene", "WARN", "advisory: check_registry_worktree_hygiene returned unexpected report type")
        else:
            h_status = str(h_report.get("status", "")).strip().lower()
            stale_cnt = int(h_report.get("stale_registry_count", 0) or 0)
            corrupt_cnt = int(h_report.get("corrupt_registry_count", 0) or 0)
            orphaned_cnt = int(h_report.get("orphaned_worktree_count", 0) or 0)
            h_alarms = h_report.get("alarms") if isinstance(h_report.get("alarms"), list) else []
            if h_status == "ok" and stale_cnt == 0 and corrupt_cnt == 0 and orphaned_cnt == 0 and not h_alarms:
                add_check("registry_worktree_hygiene", "PASS", "stale=0, corrupt=0, orphaned=0 (advisory)")
            else:
                add_check("registry_worktree_hygiene", "WARN", f"advisory: stale={stale_cnt}, corrupt={corrupt_cnt}, orphaned={orphaned_cnt}")
    except Exception as exc:  # noqa: BLE001
        add_check("registry_worktree_hygiene", "WARN", f"advisory: hygiene check error ({type(exc).__name__}: {exc})")


def _check_peer_reviewers(repo_dir: Path, plugin_root: Path, add_check: AddCheckFn) -> None:
    """Advisory check for optional external peer reviewers."""
    try:
        pr_mod = _cli_attr("_load_script_module", _load_script_module)("peer_reviewer", plugin_root=plugin_root)
        detect_fn = getattr(pr_mod, "detect_peer_reviewers", None) if pr_mod is not None else None
        if callable(detect_fn):
            pr_info = detect_fn(cwd=repo_dir)
            if isinstance(pr_info, dict) and isinstance(pr_info.get("providers"), dict) and pr_info.get("ok", True):
                providers = pr_info["providers"]
                enabled_names = [n for n, d in providers.items() if isinstance(d, dict) and d.get("enabled")]
                avail_names = [n for n, d in providers.items() if isinstance(d, dict) and d.get("available")]
                if enabled_names:
                    status = "PASS" if set(enabled_names) <= set(avail_names) else "WARN"
                    add_check("peer_reviewers", status, f"enabled: {', '.join(enabled_names)} (available: {', '.join(avail_names) or 'none'})")
                else:
                    add_check("peer_reviewers", "PASS", f"optional peer reviewers disabled (available: {', '.join(avail_names) or 'none'})")
            else:
                add_check("peer_reviewers", "WARN", "peer_reviewer returned an invalid report")
        else:
            add_check("peer_reviewers", "WARN", "optional peer_reviewer module unavailable")
    except Exception as exc:  # noqa: BLE001
        add_check("peer_reviewers", "WARN", f"optional peer_reviewer check failed ({type(exc).__name__}: {exc})")


def _check_claude_p_sniper(repo_dir: Path, eff_cfg: dict[str, Any] | None, add_check: AddCheckFn) -> None:
    """Advisory check for local headless `claude -p` cross-family PR sniper."""
    try:
        from fractalpus.onboarding.consent_discovery import (
            _is_claude_sniper_enabled,
            discover_local_claude_cli,
            format_claude_sniper_what_how_why,
        )

        del repo_dir
        claude_path = discover_local_claude_cli()
        enabled = _is_claude_sniper_enabled(eff_cfg)
        if enabled and claude_path:
            add_check("claude_p_sniper", "PASS", f"enabled and ready (binary={claude_path})")
        elif enabled and not claude_path:
            add_check(
                "claude_p_sniper",
                "WARN",
                "enabled in config but local `claude` CLI not found (install Claude Code CLI or disable)",
            )
        elif claude_path:
            add_check(
                "claude_p_sniper",
                "PASS",
                f"(Recommended) local `claude` CLI detected at {claude_path}; disabled pending consent. "
                f"Enable: fractalpus peer-review enable claude-code. "
                f"{format_claude_sniper_what_how_why().replace(chr(10), ' | ')}",
            )
        else:
            add_check("claude_p_sniper", "PASS", "optional; local `claude` CLI not detected (zero API calls)")
    except Exception as exc:  # noqa: BLE001
        add_check("claude_p_sniper", "WARN", f"claude_p_sniper check error ({type(exc).__name__}: {exc})")


_DUAL_CLI_FIX_HINTS: dict[str, str] = {
    "claude": "npm install -g @anthropic-ai/claude-code (or ensure claude is in PATH)",
    "codex": "npm install -g @openai/codex (or ensure codex is in PATH)",
}


def _standard_cli_candidate_paths(name: str) -> list[Path]:
    """Return safe OS standard candidate paths for ``name`` without network access."""
    home = Path.home()
    dirs: list[Path] = [
        home / ".local" / "bin",
        home / ".npm-global" / "bin",
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
    ]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        dirs.append(Path(appdata) / "npm")
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        programs = Path(local_appdata) / "Programs"
        dirs.extend((programs / name, programs / "nodejs"))

    suffixes = ("", ".cmd", ".exe", ".bat") if os.name == "nt" else ("",)
    candidates: list[Path] = []
    for base in dirs:
        for suf in suffixes:
            candidates.append(base / f"{name}{suf}")
    return candidates


def _discover_cli_binary(name: str) -> str | None:
    """Auto-discover ``claude`` or ``codex`` offline across PATH and standard OS locations."""
    found = shutil.which(name)
    if found:
        return found

    try:
        from fractalpus.capability_discovery import _discover_harness_binary_extra

        extra = _discover_harness_binary_extra(name)
        if extra:
            return str(extra)
    except Exception:  # noqa: BLE001
        pass

    if name == "claude":
        try:
            from fractalpus.onboarding.consent_discovery import discover_local_claude_cli

            local_claude = discover_local_claude_cli()
            if local_claude:
                return str(local_claude)
        except Exception:  # noqa: BLE001
            pass

    for cand in _standard_cli_candidate_paths(name):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _probe_cli_version(binary_path: str) -> tuple[bool, str, str]:
    """Probe ``binary_path --version`` offline with bounded timeout and graceful fallback."""
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **headless_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "", "timeout after 5s"
    except OSError as exc:
        return False, "", str(exc)

    if proc.returncode == 0:
        raw = (proc.stdout or proc.stderr or "").strip()
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        version = lines[0] if lines else "unknown"
        return True, version, "ok"
    return False, "", f"exit {proc.returncode}"


def _check_dual_cli_diagnostics(
    repo_dir: Path,
    eff_cfg: dict[str, Any] | None,
    add_check: AddCheckFn,
) -> dict[str, dict[str, Any]]:
    """Strictly offline dual-CLI (``claude`` + ``codex``) discovery and readiness check."""
    del repo_dir, eff_cfg
    cli_names = ("claude", "codex")

    def _probe_one(cli_name: str) -> tuple[dict[str, Any], str | None, str | None]:
        fix_hint = _DUAL_CLI_FIX_HINTS[cli_name]
        binary_path = _discover_cli_binary(cli_name)
        if not binary_path:
            return (
                {
                    "name": cli_name,
                    "found": False,
                    "path": None,
                    "ready": False,
                    "version": "",
                    "status": "missing",
                    "detail": f"{cli_name} binary not found; fix: {fix_hint}",
                    "fix_hint": fix_hint,
                    "offline": True,
                },
                None,
                f"{cli_name}=missing (fix: {fix_hint})",
            )

        ok, version, reason = _probe_cli_version(binary_path)
        if ok:
            return (
                {
                    "name": cli_name,
                    "found": True,
                    "path": binary_path,
                    "ready": True,
                    "version": version,
                    "status": "ready",
                    "detail": f"{cli_name} ready ({version})",
                    "fix_hint": "",
                    "offline": True,
                },
                f"{cli_name}={version}",
                None,
            )
        return (
            {
                "name": cli_name,
                "found": True,
                "path": binary_path,
                "ready": False,
                "version": "",
                "status": "not_ready",
                "detail": f"{cli_name} found at {binary_path} but --version failed ({reason}); fix: {fix_hint}",
                "fix_hint": fix_hint,
                "offline": True,
            },
            None,
            f"{cli_name}=not_ready({reason}; fix: {fix_hint})",
        )

    outcomes: dict[str, tuple[dict[str, Any], str | None, str | None]] = {}
    errors: dict[str, Exception] = {}

    def _worker(cli_name: str) -> None:
        try:
            outcomes[cli_name] = _probe_one(cli_name)
        except Exception as exc:  # noqa: BLE001
            errors[cli_name] = exc

    threads = [
        threading.Thread(target=_worker, args=(cli_name,), name=f"dual-cli-{cli_name}", daemon=True)
        for cli_name in cli_names
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if errors:
        raise next(iter(errors.values()))

    results: dict[str, dict[str, Any]] = {}
    ready_names: list[str] = []
    missing_or_unready: list[str] = []
    for cli_name in cli_names:
        entry, ready_label, warn_label = outcomes[cli_name]
        results[cli_name] = entry
        if ready_label is not None:
            ready_names.append(ready_label)
        if warn_label is not None:
            missing_or_unready.append(warn_label)

    if not missing_or_unready:
        add_check("dual_cli", "PASS", f"both CLIs ready ({', '.join(ready_names)}; offline)")
    else:
        parts = ready_names + missing_or_unready
        add_check("dual_cli", "WARN", f"{'; '.join(parts)} (offline)")
    return results


class _ExtraCheck:
    """A single invocation, with results published only after the worker finishes."""

    def __init__(self, fn: Callable[..., Any], *args: Any):
        self.rows: list[tuple[str, str, str]] = []
        self.result: Any = None
        self.error: Exception | None = None
        self.started = time.monotonic()
        self.finished = 0.0

        def record(name: str, status: str, detail: str) -> None:
            self.rows.append((name, status, detail))

        def run() -> None:
            try:
                self.result = fn(*args, record)
            except Exception as exc:
                self.error = exc
            finally:
                self.finished = time.monotonic()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()


# The legacy callback takes only (name, status, detail). Keep timing and
# prefetch state local to this invocation, including concurrent CLI callers.
_pending: ContextVar[dict[tuple[Any, ...], _ExtraCheck] | None] = ContextVar("doctor_pending", default=None)
_durations: ContextVar[dict[str, float] | None] = ContextVar("doctor_durations", default=None)


@contextmanager
def _prefetch_checks(repo_dir: Path):
    root = _cli_attr("find_plugin_root", find_plugin_root)()
    jobs = {
        (fn, *args): _ExtraCheck(fn, *args)
        for fn, args in (
            (_check_vitals_and_hygiene, (repo_dir,)),
            (_check_peer_reviewers, (repo_dir, root)),
        )
    }
    timings: dict[str, float] = {}
    token = _pending.set(jobs)
    timer_token = _durations.set(timings)
    try:
        yield timings
    finally:
        _durations.reset(timer_token)
        _pending.reset(token)


def _run_doctor_extra_checks(
    repo_dir: Path,
    plugin_root: Path,
    plugins_dir: Path,
    eff_cfg_for_checks: dict[str, Any] | None,
    add_check: AddCheckFn,
) -> tuple[dict[str, list[str]], dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    """Run second-half doctor checks concurrently with daemon-thread per-check timeouts."""
    timeout_s = float(os.environ.get("FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S", "5.0"))
    specs = (
        ("repo_toolchains", _check_repo_toolchains, (repo_dir, eff_cfg_for_checks)),
        ("accelerators", _check_accelerators, (plugin_root,)),
        ("dual_cli", _check_dual_cli_diagnostics, (repo_dir, eff_cfg_for_checks)),
        ("wheel_plugin_parity", _check_wheel_plugin_parity, (plugin_root, plugins_dir)),
        ("vitals", _check_vitals_and_hygiene, (repo_dir,)),
        ("peer_reviewers", _check_peer_reviewers, (repo_dir, plugin_root)),
        ("claude_p_sniper", _check_claude_p_sniper, (repo_dir, eff_cfg_for_checks)),
    )
    pending = _pending.get()
    timings = _durations.get()
    jobs = {}
    for name, fn, args in specs:
        job = pending.pop((fn, *args), None) if pending and name in ("vitals", "peer_reviewers") else None
        jobs[name] = job or _ExtraCheck(fn, *args)

    completed: dict[str, Any] = {}
    for name, job in jobs.items():
        deadline = job.started + timeout_s
        job.thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if job.thread.is_alive() or job.finished > deadline:
            rows = [(name, "TIMED_OUT", f"timed out after {timeout_s:.1f}s")]
        elif job.error is not None:
            rows = [(name, "WARN", f"check error ({type(job.error).__name__}: {job.error})")]
        else:
            rows = job.rows
            completed[name] = job.result
        for label, status, detail in rows:
            if timings is not None:
                timings[label] = round((min(job.finished or deadline, deadline) - job.started) * 1000, 3)
            add_check(label, status, detail)

    repo_toolchains = completed.get("repo_toolchains")
    if not isinstance(repo_toolchains, dict):
        repo_toolchains = {"detected": [], "found": [], "missing": []}
    accelerators = completed.get("accelerators")
    if not isinstance(accelerators, dict):
        accelerators = {}
    dual_cli = completed.get("dual_cli")
    if not isinstance(dual_cli, dict):
        dual_cli = {}
    return repo_toolchains, accelerators, dual_cli
