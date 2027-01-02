"""Capabilities & discovery CLI cell."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _deep_merge,
    _emit_output,
    _import_fractalpus_module,
    _load_base_config,
    _load_script_module,
    _read_json,
    _repo_root,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _get_importlib_metadata() -> Any:
    """Lazily resolve ``importlib.metadata`` (honoring any monkeypatched ``_ilm``)."""
    cached = globals().get("_ilm")
    if cached is not None:
        return cached
    import importlib.metadata as ilm

    return ilm


def __getattr__(name: str) -> Any:
    if name == "_ilm":
        return _get_importlib_metadata()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _check_unborn_head(repo_dir: Path) -> tuple[bool, str]:
    """Return ``(is_unborn, detail)`` for a git repository."""
    import subprocess

    try:
        wt = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **headless_subprocess_kwargs(),
        )
        if wt.returncode != 0 or wt.stdout.strip().lower() != "true":
            return False, "not a git work tree"
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **headless_subprocess_kwargs(),
        )
        if head.returncode != 0:
            return True, "unborn HEAD (0 commits)"
        return False, "HEAD commit present"
    except Exception as exc:
        return False, f"git check failed: {exc}"


def _resolve_installed_wheel_version() -> str:
    """Resolve installed ``fractalpus`` wheel version, preferring ``.dist-info`` over stale ``.egg-info``."""
    ilm = _get_importlib_metadata()
    try:
        dist = ilm.distribution("fractalpus")
        ver = str(getattr(dist, "version", "") or "").strip()
        raw_path = getattr(dist, "_path", None)
        path_str = str(raw_path).replace("\\", "/").lower() if raw_path is not None else ""
        if ver and (".dist-info" in path_str or ".egg-info" not in path_str):
            return ver
    except Exception:
        pass

    site_dist_info_vers: list[str] = []
    any_dist_info_vers: list[str] = []
    # Fast direct scan of sys.path entries for fractalpus*.dist-info (avoids
    # iterating every installed distribution's metadata via _ilm.distributions()).
    try:
        seen_dirs: set[str] = set()
        for entry in sys.path:
            if not entry:
                continue
            try:
                p = Path(entry)
                if not p.is_dir():
                    continue
                key = os.path.normcase(str(p))
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)
                p_low = key.replace("\\", "/")
                is_site = "site-packages" in p_low or "dist-packages" in p_low
                with os.scandir(p) as it:
                    for dirent in it:
                        dname = dirent.name
                        dlow = dname.lower()
                        if not (dlow.endswith(".dist-info") and dlow.startswith("fractalpus")):
                            continue
                        if not dirent.is_dir():
                            continue
                        meta_path = Path(dirent.path) / "METADATA"
                        if not meta_path.is_file():
                            continue
                        try:
                            name_val = ""
                            ver_val = ""
                            with meta_path.open("r", encoding="utf-8", errors="replace") as fh:
                                for _ in range(40):
                                    line = fh.readline()
                                    if not line or line in ("\n", "\r\n"):
                                        break
                                    if line.startswith("Name:"):
                                        name_val = line[5:].strip()
                                    elif line.startswith("Version:"):
                                        ver_val = line[8:].strip()
                                    if name_val and ver_val:
                                        break
                            if name_val.lower() == "fractalpus" and ver_val:
                                if is_site:
                                    site_dist_info_vers.append(ver_val)
                                else:
                                    any_dist_info_vers.append(ver_val)
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass

    if site_dist_info_vers:
        return site_dist_info_vers[0]
    if any_dist_info_vers:
        return any_dist_info_vers[0]
    try:
        for dist in ilm.distributions():
            name = ""
            try:
                meta = dist.metadata
                if meta is not None:
                    name = str(meta["Name"] or "").strip()
            except Exception:
                pass
            if not name:
                name = str(getattr(dist, "name", "") or "").strip()
            if name.lower() != "fractalpus":
                continue
            ver = str(getattr(dist, "version", "") or "").strip()
            if not ver:
                continue
            raw_path = getattr(dist, "_path", None)
            path_str = str(raw_path).replace("\\", "/").lower() if raw_path is not None else ""
            if ".dist-info" in path_str:
                if "site-packages" in path_str or "dist-packages" in path_str:
                    site_dist_info_vers.append(ver)
                else:
                    any_dist_info_vers.append(ver)
    except Exception:
        pass

    if site_dist_info_vers:
        return site_dist_info_vers[0]
    if any_dist_info_vers:
        return any_dist_info_vers[0]
    try:
        return ilm.version("fractalpus")
    except Exception:
        return ""


def _validate_repo_health_files(repo_dir: Path) -> list[str]:
    """Strictly validate existing config, lock, and hook JSON files in ``repo_dir``."""
    errors: list[str] = []
    targets = (
        repo_dir / ".ops" / "fractalpus.json",
        repo_dir / ".ops" / "fractalpus.lock.json",
        repo_dir / "hooks.json",
    )
    for target in targets:
        if not target.is_file():
            continue
        try:
            data = json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            errors.append(f"{target.name}: invalid JSON ({exc})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{target.name}: expected JSON object")
    return errors


def _collect_capabilities(repo_dir: Path, plugin_root: Path) -> dict[str, Any]:
    """Collect installed/repo versions, stale-checkout status, subsystems, and Windows env."""
    load_script = _cli_attr("_load_script_module", _load_script_module)
    wheel_ver = _resolve_installed_wheel_version()
    plugin_ver = _cli_attr("get_plugin_version", get_plugin_version)(plugin_root)

    cfg_ops_dir = repo_dir / ".ops"
    lock_ops_dir = repo_dir / ".ops"
    primary_ops_dir: Path | None = None
    used_ops_resolver = False
    try:
        cl_mod = load_script("config_loader", plugin_root=plugin_root)
        resolve_ops_fn = getattr(cl_mod, "resolve_ops_root", None) if cl_mod is not None else None
        if callable(resolve_ops_fn):
            cfg_ops_dir = Path(resolve_ops_fn(repo_dir, filename="fractalpus.json"))
            lock_ops_dir = Path(resolve_ops_fn(repo_dir, filename="fractalpus.lock.json"))
            used_ops_resolver = True
        resolve_primary_fn = getattr(cl_mod, "resolve_primary_repo_root", None) if cl_mod is not None else None
        if callable(resolve_primary_fn):
            primary_root = resolve_primary_fn(repo_dir)
            if primary_root is not None:
                primary_ops_dir = Path(primary_root) / ".ops"
    except Exception:
        pass

    cfg_path = cfg_ops_dir / "fractalpus.json"
    lock_path = lock_ops_dir / "fractalpus.lock.json"
    schema_ver = ""
    lock_ver = ""
    lock_schema_ver = ""
    eff_cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            eff_cfg = _read_json(cfg_path)
            if (
                primary_ops_dir is not None
                and cfg_ops_dir != primary_ops_dir
                and (primary_ops_dir / "fractalpus.json").is_file()
            ):
                primary_cfg = _read_json(primary_ops_dir / "fractalpus.json")
                if isinstance(primary_cfg, dict) and isinstance(eff_cfg, dict):
                    eff_cfg = _deep_merge(primary_cfg, eff_cfg)
            schema_ver = str(eff_cfg.get("schema_version") or "").strip()
        except Exception:
            eff_cfg = {}
    if lock_path.is_file():
        try:
            ldata = _read_json(lock_path)
            lock_ver = str(
                ldata.get("installed_version")
                or ldata.get("lock_version")
                or ldata.get("version")
                or ""
            ).strip()
            lock_schema_ver = str(ldata.get("schema_version") or "").strip()
        except Exception:
            pass
    if not used_ops_resolver and not schema_ver and not lock_ver and not lock_schema_ver:
        try:
            cd_mod = _import_fractalpus_module("capability_discovery")
            resolve_rcv = getattr(cd_mod, "resolve_repo_config_version", None)
            if callable(resolve_rcv):
                rcv = resolve_rcv(repo_dir)
                if isinstance(rcv, dict):
                    schema_ver = str(rcv.get("schema_version") or "").strip()
                    lock_ver = str(rcv.get("lock_version") or "").strip()
                    lock_schema_ver = str(rcv.get("lock_schema_version") or "").strip()
        except Exception:
            pass

    stale_detected = False
    stale_detail = "aligned"
    if lock_ver and plugin_ver and lock_ver != plugin_ver:
        stale_detected = True
        stale_detail = f"lockfile installed_version={lock_ver} != plugin={plugin_ver}"
    elif wheel_ver and plugin_ver and wheel_ver != plugin_ver:
        stale_detected = True
        stale_detail = f"installed wheel={wheel_ver} != plugin checkout={plugin_ver}"
    elif schema_ver and lock_schema_ver and schema_ver != lock_schema_ver:
        stale_detected = True
        stale_detail = f"schema_version mismatch: config={schema_ver} != lock={lock_schema_ver}"

    def _probe_subsystem(candidates: tuple[str, ...]) -> bool:
        search_dirs = [plugin_root / "scripts", plugin_root / "hooks", plugin_root / "fractalpus"]
        fallback_root = _repo_root()
        if fallback_root != plugin_root:
            search_dirs.extend([fallback_root / "scripts", fallback_root / "hooks", fallback_root / "fractalpus"])
        for sdir in search_dirs:
            if any((sdir / c).is_file() for c in candidates):
                return True
        import importlib.util as _ilu

        for c in candidates:
            stem = Path(c).stem
            for mod_name in (f"fractalpus.{stem}", stem):
                try:
                    if _ilu.find_spec(mod_name) is not None:
                        return True
                except (ImportError, ModuleNotFoundError, ValueError):
                    continue
        return False

    subsystem_specs = {
        "org_bus": ("org_bus.py",),
        "pcp": ("pcp_engine.py", "pcp_render.py", "pcp.py"),
        "gh_board": ("gh_board.py",),
        "roadmap_sync": ("roadmap_sync.py",),
        "smartscripts": ("smart_scripts.py", "smartscripts.py"),
        "jev_gates": ("jev_gates.py",),
        "topology_guard": ("topology_guard.py", "fractal_topology_guard.py"),
        "worktree_gc": ("worktree_ops.py", "worktree_gc.py"),
        "peer_reviewers": ("peer_reviewer.py",),
    }

    merged_cfg: dict[str, Any] = {}
    try:
        base_cfg = _load_base_config(plugin_root)
        if isinstance(base_cfg, dict):
            merged_cfg = _deep_merge(base_cfg, eff_cfg) if isinstance(eff_cfg, dict) else dict(base_cfg)
    except Exception:
        merged_cfg = dict(eff_cfg) if isinstance(eff_cfg, dict) else {}

    def _subsystem_enabled(name: str, avail: bool) -> tuple[bool, str]:
        if not avail:
            return False, "script not found"
        sub_map = merged_cfg.get("subsystems")
        if isinstance(sub_map, dict) and name in sub_map:
            entry = sub_map[name]
            if isinstance(entry, bool):
                return entry, "module present" if entry else "disabled in config"
            if isinstance(entry, dict) and "enabled" in entry:
                en = bool(entry["enabled"])
                return en, "module present" if en else "disabled in config"
        section = merged_cfg.get(name)
        if isinstance(section, dict) and "enabled" in section:
            en = bool(section["enabled"])
            return en, "module present" if en else "disabled in config"
        features = merged_cfg.get("features")
        if isinstance(features, dict) and name in features:
            fval = features[name]
            if isinstance(fval, bool):
                return fval, "module present" if fval else "disabled in config"
            if isinstance(fval, dict) and "enabled" in fval:
                en = bool(fval["enabled"])
                return en, "module present" if en else "disabled in config"
        return True, "module present"

    subsystems: dict[str, dict[str, Any]] = {}
    for name, candidates in subsystem_specs.items():
        avail = _probe_subsystem(candidates)
        enabled, reason = _subsystem_enabled(name, avail)
        subsystems[name] = {
            "available": avail,
            "enabled": enabled,
            "host_supported": True,
            "reason": reason,
        }

    peer_reviewers_summary: dict[str, Any] = {
        "available": subsystems["peer_reviewers"]["available"],
        "enabled": False,
        "reason": "peer_reviewer module not present" if not subsystems["peer_reviewers"]["available"] else "disabled",
        "providers": {},
        "invoke_hint": "fractalpus peer-review run --scope pr",
    }
    try:
        pr_mod = load_script("peer_reviewer", plugin_root=plugin_root)
        detect_fn = getattr(pr_mod, "detect_peer_reviewers", None) if pr_mod is not None else None
        if callable(detect_fn):
            pr_info = detect_fn(cwd=repo_dir)
            if isinstance(pr_info, dict):
                providers = pr_info.get("providers") or {}
                enabled_any = bool(
                    pr_info.get("enabled")
                    or any(isinstance(p, dict) and p.get("enabled") for p in providers.values())
                )
                avail_any = bool(
                    subsystems["peer_reviewers"]["available"]
                    or any(isinstance(p, dict) and p.get("available") for p in providers.values())
                )
                peer_reviewers_summary = {
                    "available": avail_any,
                    "enabled": enabled_any,
                    "reason": str(pr_info.get("reason") or ("enabled" if enabled_any else "disabled")),
                    "providers": providers,
                    "invoke_hint": "fractalpus peer-review run --scope pr",
                }
    except Exception:
        pass
    subsystems["peer_reviewers"].update(peer_reviewers_summary)

    import platform as _platform
    import shutil

    is_win = os.name == "nt"
    return {
        "installed_version": {"wheel": wheel_ver, "plugin": plugin_ver},
        "repo_config_version": {
            "schema_version": schema_ver,
            "lock_version": lock_ver,
            "lock_schema_version": lock_schema_ver,
        },
        "stale_checkout_detected": stale_detected,
        "stale_checkout_detail": stale_detail,
        "subsystems": subsystems,
        "peer_reviewers": peer_reviewers_summary,
        "windows_env": {
            "os": _platform.system(),
            "is_windows": is_win,
            "python_utf8": sys.getdefaultencoding(),
            "powershell_hint": (
                "PowerShell 5.1 '>' uses UTF-16LE BOM; use --out <path> for UTF-8 (no BOM)"
                if is_win
                else ""
            ),
            "safe_directory_ok": True,
            "symlinks_supported": hasattr(os, "symlink"),
            "git_available": shutil.which("git") is not None,
        },
    }


def _collect_wiring_backlog_summary(repo_dir: Path) -> dict[str, Any]:
    """Audit subpackage wiring coverage and sync verified effects to the integration backlog."""
    try:
        from fractalpus.organ_probes.subpackage_wiring_coverage import (
            audit_subpackage_wiring,
            sync_wiring_coverage_to_integration_backlog,
        )

        wiring = audit_subpackage_wiring(repo_dir)
        synced = sync_wiring_coverage_to_integration_backlog(repo_dir, wiring=wiring)
        return {
            "ok": True,
            "wiring_counts": wiring.get("counts"),
            "cli_only_shelfware": wiring.get("cli_only_shelfware", []),
            "unit_only_unwired": wiring.get("unit_only_unwired", []),
            "sync": synced,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def _collect_octopus_ledger_mcp_summary(repo_dir: Path) -> dict[str, Any]:
    """Inspect Octopus ledger MCP tools and invoke read-only backlog/effect summaries."""
    try:
        from fractalpus.mcp_server.octopus_ledger_tools import (
            call_octopus_ledger_tool,
            list_octopus_ledger_tools,
        )

        tools = list_octopus_ledger_tools()
        tool_names = [t.get("name") for t in tools if isinstance(t, dict) and t.get("name")]
        backlog = call_octopus_ledger_tool("octopus_integration_backlog", {}, repo_root=repo_dir)
        effects = call_octopus_ledger_tool("octopus_verify_decision_effects", {}, repo_root=repo_dir)
        return {
            "ok": True,
            "tool_names": tool_names,
            "integration_backlog": backlog,
            "decision_effects": effects,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def cmd_capabilities(args: argparse.Namespace) -> int:
    import threading
    import time

    t0 = time.perf_counter()
    _cd_mod = _import_fractalpus_module("capability_discovery")
    probe_environment = _cd_mod.probe_environment

    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    verify_live = bool(getattr(args, "verify_live", False))
    probe_timeout_s = float(os.environ.get("FRACTALPUS_CAPABILITIES_PROBE_TIMEOUT_S", "9.5"))

    results: dict[str, Any] = {}
    errors: dict[str, Exception] = {}
    section_starts: dict[str, float] = {}
    section_elapsed_ms: dict[str, float] = {}

    def _run_daemon(key: str, fn: Any, *fn_args: Any, **fn_kwargs: Any) -> threading.Thread:
        ts = time.perf_counter()
        section_starts[key] = ts

        def _target() -> None:
            try:
                results[key] = fn(*fn_args, **fn_kwargs)
            except Exception as exc:  # noqa: BLE001
                errors[key] = exc
            finally:
                section_elapsed_ms[key] = round((time.perf_counter() - ts) * 1000.0, 3)

        t = threading.Thread(target=_target, daemon=True)
        t.start()
        return t

    def _probe_env_compat() -> Any:
        # When verify_live=True, live_probes already runs organ.runtime_activation
        # and wiring runs audit_subpackage_wiring; skip duplicate execution here.
        try:
            return probe_environment(
                repo_dir,
                include_organ_activation=False,
                include_subpackage_wiring=False,
            )
        except TypeError:
            try:
                return probe_environment(repo_dir, include_subpackage_wiring=False)
            except TypeError:
                return probe_environment(repo_dir)

    threads: dict[str, threading.Thread] = {
        "caps": _run_daemon("caps", _cli_attr("_collect_capabilities", _collect_capabilities), repo_dir, plugin_root),
        "env": _run_daemon("env", _probe_env_compat),
    }
    if verify_live:
        _lp_mod = _import_fractalpus_module("live_probes")
        threads["lp"] = _run_daemon(
            "lp",
            _lp_mod.run_live_probes,
            repo_root=repo_dir,
            include_network=bool(getattr(args, "live_network", False)),
        )
        threads["wiring"] = _run_daemon("wiring", _collect_wiring_backlog_summary, repo_dir)
        threads["mcp"] = _run_daemon("mcp", _collect_octopus_ledger_mcp_summary, repo_dir)

    deadline = time.monotonic() + probe_timeout_s
    for key, t in threads.items():
        rem = max(0.0, deadline - time.monotonic())
        t.join(timeout=rem)
        if key not in section_elapsed_ms and key in section_starts:
            section_elapsed_ms[key] = round((time.perf_counter() - section_starts[key]) * 1000.0, 3)

    if "caps" in errors:
        raise errors["caps"]
    caps_timed_out = False
    if "caps" in results and isinstance(results["caps"], dict):
        payload = results["caps"]
    else:
        caps_timed_out = True
        payload = {
            "ok": False,
            "status": "TIMED_OUT",
            "error": f"_collect_capabilities timed out after {probe_timeout_s:.1f}s",
            "installed_version": {"wheel": "", "plugin": ""},
            "repo_config_version": {
                "schema_version": "",
                "lock_version": "",
                "lock_schema_version": "",
            },
            "stale_checkout_detected": False,
            "stale_checkout_detail": f"TIMED_OUT after {probe_timeout_s:.1f}s",
            "subsystems": {},
            "peer_reviewers": {},
            "windows_env": {},
        }
    if "env" in results:
        payload["capability_discovery"] = results["env"]
    elif "env" in errors:
        payload["capability_discovery"] = {
            "ok": False,
            "status": "FAILED",
            "error": str(errors["env"]),
        }
    else:
        payload["capability_discovery"] = {
            "ok": False,
            "status": "TIMED_OUT",
            "error": f"probe_environment timed out after {probe_timeout_s:.1f}s",
        }
    exit_code = 1 if (caps_timed_out or payload.get("stale_checkout_detected")) else 0

    config_errors = _validate_repo_health_files(repo_dir)
    if config_errors:
        payload["config_errors"] = config_errors
        exit_code = 1

    lp_ok = True
    if verify_live:
        if "lp" in results:
            lp = results["lp"]
        elif "lp" in errors:
            lp = {"ok": False, "status": "FAILED", "summary": {"FAILED": 1}, "probes": [{"id": "live_probes.global", "status": "FAILED", "error": str(errors["lp"])}]}
        else:
            lp = {
                "ok": False,
                "status": "TIMED_OUT",
                "summary": {"TIMED_OUT": 1},
                "probes": [
                    {
                        "id": "live_probes.global",
                        "status": "TIMED_OUT",
                        "error": f"run_live_probes timed out after {probe_timeout_s:.1f}s",
                    }
                ],
            }
        payload["live_probes"] = lp
        summary = (lp.get("summary") if isinstance(lp, dict) else None) or {}
        probes = (lp.get("probes") if isinstance(lp, dict) else None) or []
        mandatory_failures = (lp.get("mandatory_failures") if isinstance(lp, dict) else None) or []
        has_probe_failure = (
            int(summary.get("FAILED", 0) or 0) > 0
            or int(summary.get("TIMED_OUT", 0) or 0) > 0
            or bool(mandatory_failures)
            or any(isinstance(p, dict) and p.get("status") in ("FAILED", "TIMED_OUT") for p in probes)
        )
        lp_ok = bool(lp.get("ok")) if isinstance(lp, dict) and "ok" in lp else (not has_probe_failure)
        if has_probe_failure:
            exit_code = 1

        wc = results.get(
            "wiring",
            {
                "ok": False,
                "status": "TIMED_OUT",
                "error": f"wiring_coverage timed out after {probe_timeout_s:.1f}s",
            },
        )
        if isinstance(wc, dict):
            wc = dict(wc)
            wc["elapsed_ms"] = section_elapsed_ms.get("wiring")
        payload["wiring_coverage"] = wc

        mcp = results.get(
            "mcp",
            {
                "ok": False,
                "status": "TIMED_OUT",
                "error": f"octopus_ledger_mcp timed out after {probe_timeout_s:.1f}s",
            },
        )
        if isinstance(mcp, dict):
            mcp = dict(mcp)
            mcp["elapsed_ms"] = section_elapsed_ms.get("mcp")
        payload["octopus_ledger_mcp"] = mcp

    payload["section_elapsed_ms"] = section_elapsed_ms
    payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)

    out_path = getattr(args, "out", None)
    if getattr(args, "json", False):
        _emit_output(payload, out_path)
    else:
        iv = payload["installed_version"]
        lines = [
            f"Fractalpus capabilities (plugin={iv['plugin']}, wheel={iv['wheel'] or 'uninstalled'})",
            f"Stale checkout: {payload['stale_checkout_detected']} ({payload['stale_checkout_detail']})",
            "Subsystems:",
        ]
        for sname, sinfo in payload["subsystems"].items():
            lines.append(f"  {sname:16s} available={sinfo['available']} enabled={sinfo['enabled']} ({sinfo['reason']})")
        if "live_probes" in payload:
            lines.append(f"Live probes: ok={lp_ok}")
        if "wiring_coverage" in payload:
            wc = payload["wiring_coverage"]
            wc_ok = bool(wc.get("ok")) if isinstance(wc, dict) else False
            wc_status = str(wc.get("status") or "") if isinstance(wc, dict) else ""
            wc_error = str(wc.get("error") or "") if isinstance(wc, dict) else ""
            wc_sync = wc.get("sync") if isinstance(wc, dict) and isinstance(wc.get("sync"), dict) else {}
            open_gaps = wc_sync.get("open_count")
            if open_gaps is None:
                open_gaps = len(wc_sync.get("open_gap_ids") or [])
            wc_line = f"Wiring coverage: ok={wc_ok} open_gaps={open_gaps}"
            if not wc_ok or wc_status == "TIMED_OUT":
                if wc_status:
                    wc_line += f" status={wc_status}"
                if wc_error:
                    wc_line += f" error={wc_error}"
            lines.append(wc_line)
        if "octopus_ledger_mcp" in payload:
            mcp = payload["octopus_ledger_mcp"]
            tool_count = len(mcp.get("tool_names") or []) if isinstance(mcp, dict) else 0
            lines.append(f"Octopus ledger MCP: ok={bool(mcp.get('ok')) if isinstance(mcp, dict) else False} tools={tool_count}")
        _emit_output("\n".join(lines), out_path)
    return exit_code


def cmd_discover(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    _cap_mod = _import_fractalpus_module("capability_discovery", root=plugin_root)
    analyze_primitive_gaps = _cap_mod.analyze_primitive_gaps
    export_harness_bridges = _cap_mod.export_harness_bridges
    probe_environment = _cap_mod.probe_environment

    if args.export_bridges:
        harnesses = (
            [h.strip() for h in args.harnesses.split(",") if h.strip()]
            if args.harnesses
            else None
        )
        result = export_harness_bridges(
            repo_dir,
            harnesses=harnesses,
            dry_run=bool(args.dry_run),
            check=bool(args.check),
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Cross-harness bridge export ({result['mode']}): ok={result['ok']}")
            for action in result.get("actions") or []:
                print(f"  {action['harness']:10s} {action['path']:35s} {action['status']}")
        return int(result.get("exit_code", 0))

    env_probe = probe_environment(repo_dir)
    gaps = analyze_primitive_gaps(repo_dir, env_probe=env_probe)
    payload = {"environment": env_probe, "gaps": gaps}
    out_path = getattr(args, "out", None)
    if args.json:
        _emit_output(payload, out_path)
    else:
        lines = [
            f"Fractalpus discovery for {env_probe['repo_name']}:",
            f"  harnesses : {', '.join(env_probe['detected_harnesses']) or '(none)'}",
            f"  toolchains: {', '.join(env_probe['available_toolchains']) or '(none)'}",
            f"  languages : {', '.join(env_probe['repo_signals']['languages']) or '(none)'}",
            "Primitive gaps:",
        ]
        for g in gaps:
            lines.append(f"  [{g['priority'].upper()}] {g['primitive']:22s} ({g['status']}) -> {g['recommended_command']}")
        _emit_output("\n".join(lines), out_path)
    return 0


def _add_capabilities_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=".", help="Repository directory to inspect (default: .).")
    parser.add_argument("--verify-live", dest="verify_live", action="store_true", help="Run live capability probes via fractalpus.live_probes.")
    parser.add_argument("--live-network", "--include-network", dest="live_network", action="store_true", help="Include live network capability probes.")
    parser.add_argument("--json", action="store_true", help="Output JSON.")
    parser.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")


def register_parser(subparsers: Any, skip_cmds: set[str] | None = None) -> None:
    """Register the ``capabilities`` and ``discover`` subcommands unless skipped."""
    skip = skip_cmds or set()
    if "capabilities" not in skip:
        p_caps = subparsers.add_parser(
            "capabilities",
            help="Report installed/repo versions, stale-checkout status, subsystems, and Windows env.",
        )
        _add_capabilities_args(p_caps)
        p_caps.set_defaults(func=cmd_capabilities)

    if "discover" not in skip:
        p_discover = subparsers.add_parser(
            "discover",
            help="Probe environment harnesses, analyze primitive gaps, or export cross-harness bridges.",
        )
        p_discover.add_argument("--repo", default=".", help="Target repository directory (default: .).")
        p_discover.add_argument("--export-bridges", dest="export_bridges", action="store_true", help="Generate or verify cross-harness bridges.")
        p_discover.add_argument("--harnesses", default=None, help="Comma-separated harness list (e.g., codex,claude,cursor).")
        p_discover.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview bridge actions without writing files.")
        p_discover.add_argument("--check", action="store_true", help="Verify bridge drift; exit 2 if missing or drifted.")
        p_discover.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_discover.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
        p_discover.set_defaults(func=cmd_discover)


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Fast-path dispatch for ``capabilities`` when help flags are absent."""
    if raw_argv and raw_argv[0] == "capabilities" and "-h" not in raw_argv[1:] and "--help" not in raw_argv[1:]:
        p_fast = argparse.ArgumentParser(prog="fractalpus capabilities", add_help=False)
        _add_capabilities_args(p_fast)
        return int(cmd_capabilities(p_fast.parse_args(raw_argv[1:])))
    return None


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_check_unborn_head",
    "_collect_capabilities",
    "cmd_capabilities",
    "cmd_discover",
)
