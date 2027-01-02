"""Doctor health-checks cell: ``_run_tool_version``, ``_run_doctor_checks``, ``cmd_doctor``."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._doctor_checks_extra import (
    _check_topology_and_l3,
    _run_doctor_extra_checks,
)
from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _emit_output,
    _get_models_dict,
    _import_fractalpus_module,
    _load_effective_config,
    _load_script_module,
    _read_json,
    _try_load_migrations_module,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _run_tool_version(cmd: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **headless_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            line = (proc.stdout or proc.stderr).strip().splitlines()[0]
            return True, line
        return False, f"exit {proc.returncode}"
    except FileNotFoundError:
        return False, "not found in PATH"
    except Exception as exc:
        return False, str(exc)


def _normalize_lock_version(raw: Any) -> str:
    """Normalize a version string by stripping whitespace and a leading v/V before a digit."""
    text = str(raw or "").strip()
    if len(text) >= 2 and text[0] in ("v", "V") and text[1].isdigit():
        return text[1:]
    return text


def _lazy_plugin_detect_fn(name: str) -> Any:
    def _fallback(*args: Any, **kwargs: Any) -> Any:
        from fractalpus.commands.cli_cells import _plugin_detect

        return getattr(_plugin_detect, name)(*args, **kwargs)

    return _cli_attr(name, _fallback)


def _lazy_install_helper(name: str) -> Any:
    def _fallback(*args: Any, **kwargs: Any) -> Any:
        from fractalpus.commands.cli_cells import _install_helpers

        return getattr(_install_helpers, name)(*args, **kwargs)

    return _cli_attr(name, _fallback)


def _lazy_caps_fn(name: str) -> Any:
    def _fallback(*args: Any, **kwargs: Any) -> Any:
        from fractalpus.commands.cli_cells import doctor_caps_cell

        return getattr(doctor_caps_cell, name)(*args, **kwargs)

    return _cli_attr(name, _fallback)


def _read_latest_trace_epoch(traces_path: Path) -> float | None:
    """Fast tail-read of the newest timestamp in `.ops/cognitive_traces.jsonl`."""
    try:
        size = traces_path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return None
    try:
        with traces_path.open("rb") as fh:
            if size > 8192:
                fh.seek(size - 8192)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(row, dict):
            for key in ("ts_utc", "ts", "timestamp", "utc", "created_at", "time"):
                val = row.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    return float(val)
                if isinstance(val, str) and val.strip():
                    try:
                        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        return dt.timestamp()
                    except ValueError:
                        continue
            break
    try:
        return traces_path.stat().st_mtime
    except OSError:
        return None


def _check_hook_liveness(
    repo_dir: Path,
    plugins_dir: Path,
    plugin_conflicts: list[dict[str, Any]],
) -> tuple[str, str]:
    """Verify hooks are not shadowed by sibling plugin entries and trace heartbeat is not silent."""
    shadow_items = [
        item for item in plugin_conflicts if isinstance(item, dict) and item.get("shadow_conflict")
    ]
    if shadow_items:
        names = ", ".join(str(item.get("name") or item.get("path") or "?") for item in shadow_items)
        return (
            "FAIL",
            f"HOOKS_SHADOWED_OR_SILENT: shadow plugin conflict(s) in {plugins_dir} ({names}); "
            "run 'fractalpus doctor --fix' to evict",
        )

    traces_path = repo_dir / ".ops" / "cognitive_traces.jsonl"
    if not traces_path.is_file():
        return ("PASS", "no .ops/cognitive_traces.jsonl yet (fresh repo or hooks not yet exercised)")

    newest_trace = _read_latest_trace_epoch(traces_path)
    if newest_trace is None:
        return ("PASS", "cognitive_traces.jsonl empty (fresh repo)")

    activity_mtimes: list[float] = []
    for rel in (".ops/CURRENT.md", ".ops/bus_directory.json"):
        act_path = repo_dir / rel
        if act_path.is_file():
            try:
                activity_mtimes.append(act_path.stat().st_mtime)
            except OSError:
                pass
    if activity_mtimes:
        newest_activity = max(activity_mtimes)
        lag_s = newest_activity - newest_trace
        if lag_s > 900.0:
            lag_min = int(lag_s // 60)
            return (
                "FAIL",
                f"HOOKS_SHADOWED_OR_SILENT: .ops/cognitive_traces.jsonl is {lag_min}m behind active "
                ".ops state (>15m); run 'fractalpus doctor --fix' and restart session",
            )
    return ("PASS", "hook heartbeat active and no shadow plugin conflicts")


def _emit_doctor_extra_receipt(repo_dir: Path, checks_count: int) -> dict[str, Any] | None:
    """Emit a fail-open ledger receipt for ``_doctor_checks_extra`` when an ops dir exists."""
    try:
        env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
        target_ops = Path(env_ops) if env_ops else (repo_dir / ".ops")
        if not target_ops.is_dir():
            return None

        from fractalpus.octopus_ledger.emitter import record_organ_activation

        return record_organ_activation(
            "fractalpus.commands.cli_cells._doctor_checks_extra",
            phase="cli",
            invoked=True,
            effective=True,
            provenance="live_execution",
            ops_dir=target_ops,
            decision_contract={
                "producer_id": "fractalpus.commands.cli_cells._doctor_checks_extra",
                "consumer_id": "fractalpus.commands.cli_cells.doctor_checks_cell",
                "activation_mechanism": "doctor_checks_cell._run_doctor_checks",
                "default_on": True,
            },
            decision_effect={
                "claimed_state": "EFFECTIVE",
                "behavioral_delta": {
                    "changed": True,
                    "certified_by": "fractalpus.commands.cli_cells.doctor_checks_cell",
                    "summary": "Executed extended doctor checks",
                    "checks_count": int(checks_count),
                },
            },
        )
    except Exception:
        return None


def _run_doctor_checks(repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    """Run all Fractalpus health checks and return ``{"ok": bool, "checks": list}``."""
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    load_script = _cli_attr("_load_script_module", _load_script_module)
    get_ver = _cli_attr("get_plugin_version", get_plugin_version)
    run_tool = _cli_attr("_run_tool_version", _run_tool_version)
    checks: list[dict[str, str]] = []

    def add_check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. Plugin config
    plugin_cfg_path = plugin_root / "fractalpus.config.json"
    if plugin_cfg_path.is_file():
        try:
            cfg = _read_json(plugin_cfg_path)
            models = _get_models_dict(cfg)
            missing = [k for k in ("l0", "l1", "l2", "worker") if not models.get(k)]
            if missing:
                add_check("plugin_config", "FAIL", f"missing model tiers: {', '.join(missing)}")
            else:
                add_check("plugin_config", "PASS", f"valid ({plugin_cfg_path})")
        except Exception as exc:
            add_check("plugin_config", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("plugin_config", "WARN", f"not found at {plugin_cfg_path}")

    # 2. Repo config (if present)
    repo_cfg_path = next(
        (repo_dir / rel for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json") if (repo_dir / rel).is_file()),
        None,
    )
    if repo_cfg_path:
        try:
            rcfg = _read_json(repo_cfg_path)
            _get_models_dict(rcfg)
            cfg_loader = load_script("config_loader", plugin_root=plugin_root)
            validate_fn = getattr(cfg_loader, "validate_shift_budgets_by_level", None) if cfg_loader is not None else None
            sb_errors = validate_fn(rcfg.get("shift_budgets")) if callable(validate_fn) else []
            if sb_errors:
                add_check("repo_config", "FAIL", f"invalid shift_budgets in {repo_cfg_path}: {'; '.join(sb_errors)}")
            else:
                add_check("repo_config", "PASS", f"valid ({repo_cfg_path})")
        except Exception as exc:
            add_check("repo_config", "FAIL", f"invalid JSON in {repo_cfg_path}: {exc}")
    else:
        add_check("repo_config", "WARN", f"no .ops/fractalpus.json in {repo_dir}")

    # 2b. Machine-local override config (only check when present)
    local_cfg_path = repo_dir / ".ops" / "fractalpus.local.json"
    if local_cfg_path.is_file():
        try:
            _read_json(local_cfg_path)
            add_check("local_config", "PASS", f"valid ({local_cfg_path})")
        except Exception as exc:
            add_check("local_config", "FAIL", f"invalid JSON in {local_cfg_path}: {exc}")

    # 2b2. Config <-> lockfile sync check
    sync_cfg_path = repo_dir / ".ops" / "fractalpus.json"
    sync_lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    has_sync_cfg = sync_cfg_path.is_file()
    has_sync_lock = sync_lock_path.is_file()
    if has_sync_cfg and has_sync_lock:
        try:
            sync_cfg = _read_json(sync_cfg_path)
            sync_lock = _read_json(sync_lock_path)
        except Exception as exc:
            add_check("config_lock_sync", "FAIL", f"invalid JSON in config or lockfile: {exc}")
        else:
            if not isinstance(sync_cfg, dict) or not isinstance(sync_lock, dict):
                bad_parts: list[str] = []
                if not isinstance(sync_cfg, dict):
                    bad_parts.append(f"fractalpus.json ({type(sync_cfg).__name__})")
                if not isinstance(sync_lock, dict):
                    bad_parts.append(f"fractalpus.lock.json ({type(sync_lock).__name__})")
                add_check(
                    "config_lock_sync",
                    "FAIL",
                    f"expected JSON object in {', '.join(bad_parts)}",
                )
            else:
                cfg_sv = str(sync_cfg.get("schema_version") or "").strip()
                lock_sv = str(sync_lock.get("schema_version") or "").strip()
                lock_ver_raw = str(sync_lock.get("installed_version") or "").strip()
                lock_plugin_ver_raw = str(sync_lock.get("plugin_version") or "").strip()
                plugin_ver_raw = str(get_ver(plugin_root) or "").strip()
                lock_ver = _normalize_lock_version(lock_ver_raw)
                lock_plugin_ver = _normalize_lock_version(lock_plugin_ver_raw)
                plugin_ver = _normalize_lock_version(plugin_ver_raw)
                drift_parts: list[str] = []
                if lock_ver and plugin_ver and lock_ver != plugin_ver:
                    drift_parts.append(f"installed_version={lock_ver_raw} vs plugin={plugin_ver_raw}")
                if lock_plugin_ver and plugin_ver and lock_plugin_ver != plugin_ver:
                    drift_parts.append(f"plugin_version={lock_plugin_ver_raw} vs plugin={plugin_ver_raw}")
                if cfg_sv and lock_sv and cfg_sv != lock_sv:
                    add_check(
                        "config_lock_sync",
                        "FAIL",
                        f"schema_version mismatch: fractalpus.json={cfg_sv} vs fractalpus.lock.json={lock_sv}",
                    )
                elif drift_parts:
                    add_check(
                        "config_lock_sync",
                        "WARN",
                        f"version drift: lockfile {sync_lock_path} {', '.join(drift_parts)}; "
                        f"run 'fractalpus doctor --fix --repo \"{repo_dir}\"' or "
                        f"'fractalpus upgrade --repo \"{repo_dir}\"' to sync",
                    )
                else:
                    add_check(
                        "config_lock_sync",
                        "PASS",
                        f"config and lockfile synced (schema={cfg_sv or 'unset'}, "
                        f"version={lock_ver or lock_plugin_ver or plugin_ver})",
                    )
    elif has_sync_cfg != has_sync_lock:
        present_path = sync_cfg_path if has_sync_cfg else sync_lock_path
        missing_path = sync_lock_path if has_sync_cfg else sync_cfg_path
        add_check(
            "config_lock_sync",
            "WARN",
            f"only {present_path} exists ({missing_path} missing); "
            f"run 'fractalpus doctor --fix --repo \"{repo_dir}\"' or "
            f"'fractalpus upgrade --repo \"{repo_dir}\"' to sync",
        )

    # 2c. Duplicate / legacy / corrupt plugin detection (WARN only during cutover)
    migrations_mod = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)()
    filter_legacy = _lazy_plugin_detect_fn("_filter_legacy_plugins")
    detect_legacy = _lazy_plugin_detect_fn("_detect_legacy_plugins")
    detect_corrupt = _lazy_plugin_detect_fn("_detect_corrupt_plugins")
    if migrations_mod is not None and callable(getattr(migrations_mod, "detect_legacy_plugins", None)):
        plugin_conflicts = filter_legacy(list(migrations_mod.detect_legacy_plugins(plugins_dir=plugins_dir) or []))
    else:
        plugin_conflicts = detect_legacy(plugins_dir)
    seen_conflict_keys = {
        (str(item.get("path") or ""), str(item.get("manifest_path") or ""))
        for item in plugin_conflicts
        if isinstance(item, dict)
    }
    for citem in detect_corrupt(plugins_dir):
        key = (str(citem.get("path") or ""), str(citem.get("manifest_path") or ""))
        if key not in seen_conflict_keys:
            plugin_conflicts.append(citem)
            seen_conflict_keys.add(key)
    if plugin_conflicts:
        has_shadow = any(
            isinstance(item, dict) and item.get("shadow_conflict")
            for item in plugin_conflicts
        )
        parts = [
            f"{item.get('name')} ({item.get('manifest_path')}: {item.get('reason')})"
            if item.get("corrupt") and item.get("manifest_path")
            else f"{item.get('name')} ({item.get('path')})"
            for item in plugin_conflicts
        ]
        add_check(
            "plugin_conflicts",
            "FAIL" if has_shadow else "WARN",
            f"conflicting/legacy/corrupt plugin(s) detected: {', '.join(parts)}; "
            + (
                "run 'fractalpus doctor --fix' to evict shadow plugin entries"
                if has_shadow
                else "run 'fractalpus upgrade --migrate-legacy' or follow manual cutover steps"
            ),
        )
    else:
        add_check("plugin_conflicts", "PASS", "no conflicting/legacy plugins detected")

    # 2d. Hook-heartbeat liveness & shadow canary
    hl_status, hl_detail = _check_hook_liveness(repo_dir, plugins_dir, plugin_conflicts)
    add_check("hook_liveness", hl_status, hl_detail)

    # 3. git
    ok_git, git_info = run_tool(["git", "--version"])
    add_check("git", "PASS" if ok_git else "FAIL", git_info)

    # 3b. Unborn HEAD preflight (F-8)
    is_unborn, head_detail = _lazy_caps_fn("_check_unborn_head")(repo_dir)
    if is_unborn:
        add_check(
            "git_head",
            "WARN",
            "unborn HEAD (0 commits); run 'git commit --allow-empty -m \"chore: initial baseline\"' or 'fractalpus init --bootstrap-main'",
        )
    elif head_detail == "HEAD commit present":
        add_check("git_head", "PASS", head_detail)

    # 3c. Compact capability / version-skew check (F-7)
    try:
        caps = _lazy_caps_fn("_collect_capabilities")(repo_dir, plugin_root)
        if caps.get("stale_checkout_detected"):
            add_check("capabilities_skew", "WARN", str(caps.get("stale_checkout_detail") or "version skew detected"))
        else:
            iv = caps.get("installed_version") or {}
            add_check(
                "capabilities_skew",
                "PASS",
                f"plugin={iv.get('plugin') or 'unknown'} wheel={iv.get('wheel') or 'uninstalled'}",
            )
    except Exception as exc:
        add_check("capabilities_skew", "WARN", f"capability probe failed: {exc}")

    # 4. gh CLI
    ok_gh, gh_info = run_tool(["gh", "--version"])
    add_check("gh", "PASS" if ok_gh else "WARN", gh_info)

    # 5. Hooks manifest & scripts
    hooks_json = plugin_root / "hooks.json"
    hooks_raw_text = ""
    if hooks_json.is_file():
        try:
            _read_json(hooks_json)
            hooks_raw_text = hooks_json.read_text(encoding="utf-8")
            add_check("hooks_json", "PASS", f"valid ({hooks_json})")
        except Exception as exc:
            add_check("hooks_json", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("hooks_json", "WARN", f"not found at {hooks_json}")

    # 5b & 5b2. Config contradictions, topology config, L3 models
    eff_cfg_for_checks = _check_topology_and_l3(repo_dir, plugin_root, add_check)

    # 5c. Topology guard hook
    guard_hook = plugin_root / "hooks" / "fractal_topology_guard.py"
    guard_wired = False
    if guard_hook.is_file():
        if "fractal_topology_guard.py" in hooks_raw_text:
            guard_wired = True
        elif hooks_raw_text:
            hooks_dir = plugin_root / "hooks"
            for ref_name in set(re.findall(r"hooks[/\\]([A-Za-z0-9_]+\.py)\b", hooks_raw_text)):
                ref_script = hooks_dir / ref_name
                if not ref_script.is_file():
                    continue
                try:
                    if "fractal_topology_guard" in ref_script.read_text(encoding="utf-8", errors="replace"):
                        guard_wired = True
                        break
                except OSError:
                    continue
    if guard_hook.is_file() and guard_wired:
        add_check("topology_guard_hook", "PASS", f"present and wired ({guard_hook})")
    elif not guard_hook.is_file():
        add_check("topology_guard_hook", "WARN", f"missing ({guard_hook})")
    else:
        add_check("topology_guard_hook", "WARN", "present but not wired in hooks.json")

    # 6. Core runtime scripts
    scripts_dir = plugin_root / "scripts"
    expected_scripts = ("config_loader.py", "org_bus.py", "pcp_engine.py", "gh_board.py")
    missing_scripts = [s for s in expected_scripts if not (scripts_dir / s).is_file()]
    if missing_scripts:
        add_check("core_scripts", "WARN", f"missing: {', '.join(missing_scripts)}")
    else:
        add_check("core_scripts", "PASS", "all core scripts present")

    # 6b. GitHub Issues board pillar (config + gh_board.py)
    gh_script = scripts_dir / "gh_board.py"
    try:
        eff_gh_cfg = _cli_attr("_load_effective_config", _load_effective_config)(repo_dir=repo_dir)
        gh_obj = eff_gh_cfg.get("github")
        gh_errors: list[str] = []
        if not isinstance(gh_obj, dict):
            gh_errors.append("missing or non-object 'github'")
        else:
            if not isinstance(gh_obj.get("repo", ""), str):
                gh_errors.append("github.repo must be a string")
            if not isinstance(gh_obj.get("enforce_issue_binding", True), bool):
                gh_errors.append("github.enforce_issue_binding must be a boolean")
            if not isinstance(gh_obj.get("require_sub_issues_per_wave", True), bool):
                gh_errors.append("github.require_sub_issues_per_wave must be a boolean")
            if not isinstance(gh_obj.get("labels", {}), dict):
                gh_errors.append("github.labels must be an object")
            if not isinstance(gh_obj.get("peer_swarms", []), list):
                gh_errors.append("github.peer_swarms must be a list")
        if gh_errors:
            add_check("github_board", "FAIL", "; ".join(gh_errors))
        elif not gh_script.is_file():
            add_check("github_board", "WARN", f"missing ({gh_script})")
        else:
            gh_repo = str((gh_obj or {}).get("repo") or "").strip()
            enforce_txt = "enforced" if (gh_obj or {}).get("enforce_issue_binding", True) else "optional"
            repo_txt = f"repo={gh_repo}" if gh_repo else "repo=unconfigured"
            status_val = "PASS" if (ok_gh or not gh_repo) else "WARN"
            note = "" if (ok_gh or not gh_repo) else " (gh CLI unavailable)"
            add_check("github_board", status_val, f"gh_board.py ready ({repo_txt}, binding={enforce_txt}){note}")
    except Exception as exc:
        add_check("github_board", "FAIL", f"error loading github config: {exc}")

    # 7. Repo .ops state
    for rel in (".ops/MISSION.json", ".ops/CURRENT.md"):
        p = repo_dir / rel
        if p.is_file():
            add_check(rel, "PASS", f"present ({p})")
        else:
            add_check(rel, "WARN", f"missing ({p})")

    # 8, 9, wheel parity, vitals, hygiene, peer reviewers, dual CLI
    repo_toolchains_summary, accelerators_summary, dual_cli_summary = _run_doctor_extra_checks(
        repo_dir, plugin_root, plugins_dir, eff_cfg_for_checks, add_check
    )
    extra_receipt = _emit_doctor_extra_receipt(repo_dir, len(checks))
    del extra_receipt
    has_fail = any(c["status"] == "FAIL" for c in checks)
    return {
        "ok": not has_fail,
        "checks": checks,
        "repo_toolchains": repo_toolchains_summary,
        "accelerators": accelerators_summary,
        "dual_cli": dual_cli_summary,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    _doc_mod = _import_fractalpus_module("doctor")
    _run_v3_doctor = _doc_mod.run_doctor

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugins_dir = (
        Path(args.plugins_dir).expanduser().resolve()
        if args.plugins_dir
        else _lazy_install_helper("_default_plugins_parent_dir")()
    )
    fixed_actions: list[str] = []
    fix_mode = bool(getattr(args, "fix", False))
    if fix_mode:
        plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
        if (repo_dir / ".ops").is_dir():
            lock_candidate = repo_dir / ".ops" / "fractalpus.lock.json"
            extra_fields: dict[str, Any] | None = None
            if lock_candidate.is_file():
                try:
                    existing_lock = _read_json(lock_candidate)
                except (OSError, ValueError):
                    existing_lock = None
                if isinstance(existing_lock, dict) and "plugin_version" in existing_lock:
                    plugin_ver_raw = str(
                        _cli_attr("get_plugin_version", get_plugin_version)(plugin_root) or ""
                    ).strip()
                    existing_pv_raw = str(existing_lock.get("plugin_version") or "").strip()
                    if (
                        plugin_ver_raw
                        and _normalize_lock_version(existing_pv_raw) != _normalize_lock_version(plugin_ver_raw)
                    ):
                        extra_fields = {"plugin_version": plugin_ver_raw}
            sync_fn = _lazy_plugin_detect_fn("_sync_repo_lockfile")
            if extra_fields:
                lock_path, lockfile_written = sync_fn(repo_dir, plugin_root, extra_fields=extra_fields)
            else:
                lock_path, lockfile_written = sync_fn(repo_dir, plugin_root)
            if lockfile_written:
                synced_lock = _read_json(lock_path)
                synced_parts = [f"installed_version={synced_lock.get('installed_version', '')}"]
                if extra_fields:
                    synced_parts.append(f"plugin_version={synced_lock.get('plugin_version', '')}")
                fixed_actions.append(f"synced {lock_path} {' '.join(synced_parts)}")
        if plugins_dir.is_dir():
            from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

            for evicted in evict_shadow_plugin_dirs(plugins_dir):
                fixed_actions.append(
                    f"evicted shadow plugin entry {evicted['source']} -> {evicted['destination']}"
                )
            for entry in sorted(plugins_dir.iterdir()):
                if not entry.is_dir() or entry.name == "fractalpus":
                    continue
                if entry.name.startswith(".fractalpus.staging-") or (
                    entry.name.startswith(".") and ".staging-" in entry.name
                ):
                    shutil.rmtree(entry, ignore_errors=True)
                    fixed_actions.append(f"removed orphaned staging dir {entry}")

    run_checks = _cli_attr("_run_doctor_checks", _run_doctor_checks)
    if fix_mode:
        v3_report = _run_v3_doctor(repo_dir, fix=True, plugins_dir=plugins_dir)
        result = run_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
    else:
        result = run_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
        v3_report = _run_v3_doctor(repo_dir, fix=False, plugins_dir=plugins_dir)

    checks = list(result.get("checks") or [])
    existing_names = {c.get("name") for c in checks if isinstance(c, dict)}
    status_map = {"ok": "PASS", "fixed": "PASS", "warn": "WARN", "error": "FAIL", "confirm_required": "WARN"}
    for v3c in v3_report.get("checks") or []:
        cid = str(v3c.get("id") or "")
        if not cid or cid in existing_names:
            continue
        raw_st = str(v3c.get("status") or "ok").lower()
        checks.append(
            {
                "name": cid,
                "id": cid,
                "status": status_map.get(raw_st, "WARN"),
                "detail": str(v3c.get("symptom") or ""),
                "remediation": str(v3c.get("remediation") or ""),
            }
        )
    result["checks"] = checks
    result["v3_doctor"] = v3_report
    result["duration_ms"] = v3_report.get("duration_ms")
    if fix_mode:
        result["fixed_actions"] = fixed_actions
    v3_exit_code = int(v3_report.get("exit_code", 0) or 0)
    v3_has_error = (v3_exit_code == 2) or any(
        isinstance(c, dict) and str(c.get("status") or "").lower() == "error"
        for c in (v3_report.get("checks") or [])
    )
    if v3_has_error:
        result["ok"] = False
    ok = bool(result["ok"])
    out_path = getattr(args, "out", None)
    if args.json:
        _emit_output(result, out_path)
    else:
        lines = [f"[{c['status']:4s}] {c['name']:18s} - {c['detail']}" for c in checks]
        for act in fixed_actions:
            lines.append(f"[FIX ] {act}")
        lines.append(f"Result: {'OK' if ok else 'FAIL'}")
        _emit_output("\n".join(lines), out_path)
    return 0 if ok else (2 if v3_has_error else 1)


def register_parser(subparsers: Any, skip_cmds: set[str] | None = None) -> None:
    """Register the ``doctor`` subcommand unless skipped."""
    if skip_cmds and "doctor" in skip_cmds:
        return
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    )
    p_doctor.add_argument("--repo", help="Repository directory to check.")
    p_doctor.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_doctor.add_argument("--fix", action="store_true", help="Auto-fix lockfile version drift and orphaned staging dirs.")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_doctor.set_defaults(func=cmd_doctor)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = ("_run_tool_version", "_run_doctor_checks", "cmd_doctor")
