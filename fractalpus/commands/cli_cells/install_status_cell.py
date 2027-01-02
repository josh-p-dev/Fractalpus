"""CLI cell for ``fractalpus install``, ``status``, and ``fleet``."""
# wiring-exempt: reason=CLI cell registered dynamically via cli_cells.__init__.py expiry=2027-06-30

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._install_helpers import (
    _absolute_no_follow,
    _default_plugins_dir,
    _default_plugins_parent_dir,
    _detect_install_mode,
    _install_plugin_target,
    _read_link_target,
    _same_path,
)
from fractalpus.commands.cli_cells._plugin_detect import (
    _cleanup_stale_staging_dirs,
    _detect_legacy_plugins,
)
from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _get_resolved_role_overrides,
    _import_fractalpus_module,
    _load_effective_config,
    _read_json,
    _read_version_from_plugin_json,
    _try_load_migrations_module,
    find_plugin_root,
    get_plugin_version,
)

PRIORITY = 25


def cmd_install(args: argparse.Namespace) -> int:
    src = _cli_attr("find_plugin_root", find_plugin_root)().resolve()
    dst = (
        _absolute_no_follow(Path(args.target))
        if args.target
        else _cli_attr("_default_plugins_dir", _default_plugins_dir)()
    )
    _cli_attr("_cleanup_stale_staging_dirs", _cleanup_stale_staging_dirs)(dst.parent, dst.name)
    ok, _actual_mode, msg = _cli_attr("_install_plugin_target", _install_plugin_target)(
        src, dst, args.mode, force=bool(args.force)
    )
    if ok:
        print(msg)
        return 0
    print(f"error: {msg}", file=sys.stderr)
    return 1


def _collect_status(repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)().resolve()
    upstream_version = _cli_attr("get_plugin_version", get_plugin_version)(plugin_root)
    installed_path = plugins_dir / "fractalpus"
    install_mode = _detect_install_mode(installed_path)
    install_target = _read_link_target(installed_path) if install_mode in ("junction", "symlink") else None
    installed_version = _read_version_from_plugin_json(installed_path) if install_mode != "not_installed" else None

    up_to_date = False
    if install_mode in ("junction", "symlink") and install_target:
        target_path = Path(install_target)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        if _same_path(target_path, plugin_root):
            up_to_date = True
        else:
            up_to_date = installed_version is not None and installed_version == upstream_version
    elif install_mode == "copy":
        up_to_date = installed_version is not None and installed_version == upstream_version

    # Repo status
    repo_cfg_path: Path | None = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    repo_schema_version: str | None = None
    if repo_cfg_path is not None:
        try:
            rcfg = _read_json(repo_cfg_path)
            raw_sv = rcfg.get("schema_version")
            if raw_sv is not None and str(raw_sv).strip():
                repo_schema_version = str(raw_sv).strip()
        except Exception:
            repo_schema_version = None

    has_legacy_org_config = (repo_dir / ".ops" / "ORG_CONFIG.json").is_file()
    has_local_override = (repo_dir / ".ops" / "fractalpus.local.json").is_file()
    legacy_plugins = _cli_attr("_detect_legacy_plugins", _detect_legacy_plugins)(plugins_dir)
    effective_cfg = _cli_attr("_load_effective_config", _load_effective_config)(repo_dir=repo_dir)
    role_overrides = _cli_attr("_get_resolved_role_overrides", _get_resolved_role_overrides)(effective_cfg)
    from fractalpus.public_api import API_VERSION, FractalpusOrg

    org_status = FractalpusOrg(repo_dir).status()
    living_organs = _collect_living_organs_telemetry(repo_dir)

    return {
        "plugin_root": str(plugin_root),
        "upstream_version": upstream_version,
        "installed_path": str(installed_path),
        "install_mode": install_mode,
        "install_target": install_target,
        "installed_version": installed_version,
        "up_to_date": up_to_date,
        "role_overrides": role_overrides,
        "repo": {
            "path": str(repo_dir),
            "repo_config_path": str(repo_cfg_path) if repo_cfg_path else None,
            "repo_schema_version": repo_schema_version,
            "has_legacy_org_config": has_legacy_org_config,
            "has_local_override": has_local_override,
        },
        "legacy_plugins": legacy_plugins,
        "public_api": {
            "api_version": API_VERSION,
            "initialized": org_status.get("initialized"),
            "schema_version": org_status.get("schema_version"),
            "mission_status": org_status.get("mission_status"),
            "files_present": org_status.get("files_present"),
        },
        "living_organs": living_organs,
    }


def _stat_freshness(path: Path) -> tuple[bool, str | None, float | None]:
    """Fast file-stat helper returning (exists, iso_mtime, age_seconds)."""
    try:
        st = path.stat()
    except OSError:
        return False, None, None
    mtime = float(st.st_mtime)
    iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
    age_s = max(0.0, round(time.time() - mtime, 1))
    return True, iso, age_s


def _count_jsonl_lines_bounded(path: Path, *, max_bytes: int = 262144) -> int:
    """Count non-empty JSONL lines using a bounded tail read (<1ms)."""
    try:
        size = path.stat().st_size
        if size <= 0:
            return 0
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
        return sum(1 for ln in raw.splitlines() if ln.strip())
    except OSError:
        return 0


def _read_json_bounded(path: Path, *, max_bytes: int = 65536) -> dict[str, Any] | None:
    """Read a small JSON object fail-open."""
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _collect_living_organs_telemetry(repo_dir: Path) -> dict[str, Any]:
    """Fast (<200ms), read-only file-stat/JSONL-tail telemetry for Wave 9 living organs."""
    ops = repo_dir / ".ops"

    # 1. routing_economy
    re_path = ops / "routing_economy_state.json"
    re_exists, re_mtime, re_age = _stat_freshness(re_path)
    re_data = _read_json_bounded(re_path) if re_exists else None
    re_mode = str(re_data.get("mode") or "active") if isinstance(re_data, dict) else None
    routing_economy = {
        "status": "active" if re_exists else "cold",
        "state_exists": re_exists,
        "state_path": str(re_path),
        "mode": re_mode,
        "updated_at": re_mtime,
        "age_seconds": re_age,
    }

    # 2. smartscripts (active count + recent hits)
    ss_dir = ops / "smartscripts"
    ss_count = 0
    ss_hits = 0
    ss_mtime: str | None = None
    ss_age: float | None = None
    if ss_dir.is_dir():
        try:
            for entry in ss_dir.iterdir():
                if entry.is_file() and entry.suffix in {".json", ".yaml", ".yml"} and not entry.name.startswith("."):
                    ss_count += 1
        except OSError:
            pass
    for hit_rel in (
        "smartscripts/hits.jsonl",
        "smartscripts/telemetry.jsonl",
        "smartscripts/runs.jsonl",
        "smartscripts_telemetry.jsonl",
    ):
        cand = ops / hit_rel
        ex, mt, age = _stat_freshness(cand)
        if ex:
            ss_hits += _count_jsonl_lines_bounded(cand)
            if ss_mtime is None:
                ss_mtime, ss_age = mt, age
    smartscripts = {
        "status": "active" if (ss_count > 0 or ss_hits > 0) else "idle",
        "active_count": ss_count,
        "recent_hits": ss_hits,
        "updated_at": ss_mtime,
        "age_seconds": ss_age,
    }

    # 3. ghost_hands (live telemetry / binary capability)
    gh_bin = shutil.which("ghost-hands") or shutil.which("ghost_hands")
    gh_tel_path: Path | None = None
    gh_events = 0
    gh_mtime: str | None = None
    gh_age: float | None = None
    for gh_rel in (
        "ghost_hands_live_telemetry.jsonl",
        "ghost_hands/live_telemetry.jsonl",
        "ghost_hands/telemetry.jsonl",
    ):
        cand = ops / gh_rel
        ex, mt, age = _stat_freshness(cand)
        if ex:
            gh_tel_path = cand
            gh_events = _count_jsonl_lines_bounded(cand)
            gh_mtime, gh_age = mt, age
            break
    ghost_hands = {
        "status": "active" if (gh_events > 0 or gh_bin is not None) else "idle",
        "binary_available": gh_bin is not None,
        "binary_path": gh_bin,
        "telemetry_events": gh_events,
        "telemetry_path": str(gh_tel_path) if gh_tel_path else None,
        "updated_at": gh_mtime,
        "age_seconds": gh_age,
    }

    # 4. board_runway (.ops/board_runway_alert.json)
    br_path = ops / "board_runway_alert.json"
    br_exists, br_mtime, br_age = _stat_freshness(br_path)
    br_data = _read_json_bounded(br_path) if br_exists else None
    board_runway = {
        "status": str(br_data.get("status") or br_data.get("level") or "alert") if br_data else ("present" if br_exists else "ok"),
        "alert_present": br_exists,
        "alert_path": str(br_path),
        "summary": str(br_data.get("message") or br_data.get("summary") or "") if br_data else "",
        "updated_at": br_mtime,
        "age_seconds": br_age,
    }

    # 5. release_parity
    rp_exists = False
    rp_mtime: str | None = None
    rp_age: float | None = None
    rp_path_str: str | None = None
    for rp_rel in ("release_parity.json", "release_parity_state.json", "release_parity.jsonl"):
        cand = ops / rp_rel
        ex, mt, age = _stat_freshness(cand)
        if ex:
            rp_exists, rp_mtime, rp_age, rp_path_str = True, mt, age, str(cand)
            break
    release_parity = {
        "status": "active" if rp_exists else "idle",
        "state_exists": rp_exists,
        "path": rp_path_str,
        "updated_at": rp_mtime,
        "age_seconds": rp_age,
    }

    # 6. role_tournament
    rt_exists = False
    rt_mtime: str | None = None
    rt_age: float | None = None
    rt_entries = 0
    rt_path_str: str | None = None
    for rt_rel in ("role_tournament.jsonl", "role_tournament.json", "role_tournament/state.json"):
        cand = ops / rt_rel
        ex, mt, age = _stat_freshness(cand)
        if ex:
            rt_exists, rt_mtime, rt_age, rt_path_str = True, mt, age, str(cand)
            if cand.suffix == ".jsonl":
                rt_entries = _count_jsonl_lines_bounded(cand)
            break
    role_tournament = {
        "status": "active" if rt_exists else "idle",
        "state_exists": rt_exists,
        "entries": rt_entries,
        "path": rt_path_str,
        "updated_at": rt_mtime,
        "age_seconds": rt_age,
    }

    # 7. reopen_radar
    rr_path = ops / "reopen_radar.jsonl"
    rr_exists, rr_mtime, rr_age = _stat_freshness(rr_path)
    rr_entries = _count_jsonl_lines_bounded(rr_path) if rr_exists else 0
    reopen_radar = {
        "status": "active" if rr_exists else "idle",
        "state_exists": rr_exists,
        "entries": rr_entries,
        "path": str(rr_path) if rr_exists else None,
        "updated_at": rr_mtime,
        "age_seconds": rr_age,
    }

    return {
        "routing_economy": routing_economy,
        "smartscripts": smartscripts,
        "ghost_hands": ghost_hands,
        "board_runway": board_runway,
        "release_parity": release_parity,
        "role_tournament": role_tournament,
        "reopen_radar": reopen_radar,
    }


def cmd_status(args: argparse.Namespace) -> int:
    _sr_mod = _import_fractalpus_module("status_reader")
    format_dad = _sr_mod.format_dad
    read_status = _sr_mod.read_status
    dispatch_status_native = getattr(_sr_mod, "dispatch_status_native", None)

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugins_dir = (
        Path(args.plugins_dir).expanduser().resolve()
        if args.plugins_dir
        else _cli_attr("_default_plugins_parent_dir", _default_plugins_parent_dir)()
    )
    info = _cli_attr("_collect_status", _collect_status)(repo_dir=repo_dir, plugins_dir=plugins_dir)
    shifts_dir = getattr(args, "shifts_dir", None)
    if callable(dispatch_status_native):
        v3_status, native_telemetry = dispatch_status_native(repo_dir, shifts_dir=shifts_dir)
    else:
        t0 = time.perf_counter()
        v3_status = read_status(repo_dir)
        native_telemetry = {
            "used_native": False,
            "latency_ms": round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3),
            "fallback_reason": "native_dispatch_unavailable",
        }
    info["status_reader"] = v3_status
    info["native_dispatch"] = native_telemetry
    info["read_ms"] = v3_status.get("read_ms")
    info["schema_version"] = v3_status.get("schema_version")
    boot_dashboard_state: dict[str, Any] | None = None
    try:
        from fractalpus.onboarding_cells.boot_dashboard import collect_boot_dashboard_state

        boot_dashboard_state = collect_boot_dashboard_state(repo_dir)
        info["boot_dashboard"] = boot_dashboard_state
    except Exception:
        boot_dashboard_state = None
    if args.json:
        print(json.dumps(info, indent=2))
        return 0

    if boot_dashboard_state and boot_dashboard_state.get("lines"):
        print("\n".join(boot_dashboard_state["lines"]))
        print("")
    print(format_dad(v3_status))
    print("Fractalpus Status:")
    print(f"  plugin_root       : {info['plugin_root']}")
    print(f"  upstream_version  : {info['upstream_version']}")
    print(f"  installed_path    : {info['installed_path']}")
    print(f"  install_mode      : {info['install_mode']}")
    if info["install_target"]:
        print(f"  install_target    : {info['install_target']}")
    print(f"  installed_version : {info['installed_version'] or '(none)'}")
    print(f"  up_to_date        : {'yes' if info['up_to_date'] else 'no'}")
    nd = info.get("native_dispatch")
    if isinstance(nd, dict):
        lat_ms = float(nd.get("latency_ms") or 0.0)
        if nd.get("used_native"):
            print(f"  native_dispatch   : native ({lat_ms:.2f}ms)")
        else:
            reason = nd.get("fallback_reason") or "native_unavailable"
            print(f"  native_dispatch   : python_fallback ({reason}, {lat_ms:.2f}ms)")
    repo = info["repo"]
    print("Repo:")
    print(f"  path              : {repo['path']}")
    print(f"  config_path       : {repo['repo_config_path'] or '(none)'}")
    print(f"  schema_version    : {repo['repo_schema_version'] or '(unspecified)'}")
    print(f"  legacy_org_config : {'yes' if repo['has_legacy_org_config'] else 'no'}")
    print(f"  local_override    : {'yes' if repo['has_local_override'] else 'no'}")
    legacy = info["legacy_plugins"]
    if legacy:
        print(f"Legacy / Conflicting Plugins ({len(legacy)}):")
        for item in legacy:
            print(f"  - {item['name']} ({item['install_mode']}) - {item['reason']}")
    else:
        print("Legacy / Conflicting Plugins: (none)")
    role_overrides = info.get("role_overrides") or {}
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    organs = info.get("living_organs")
    if isinstance(organs, dict):
        print("Living Organs Telemetry:")
        re_info = organs.get("routing_economy") or {}
        print(
            f"  routing_economy   : {re_info.get('status', 'cold')}"
            + (f" (mode={re_info['mode']})" if re_info.get("mode") else "")
        )
        ss_info = organs.get("smartscripts") or {}
        print(
            f"  smartscripts      : {ss_info.get('status', 'idle')} "
            f"(active={ss_info.get('active_count', 0)}, hits={ss_info.get('recent_hits', 0)})"
        )
        gh_info = organs.get("ghost_hands") or {}
        print(
            f"  ghost_hands       : {gh_info.get('status', 'idle')} "
            f"(binary={'yes' if gh_info.get('binary_available') else 'no'}, "
            f"events={gh_info.get('telemetry_events', 0)})"
        )
        br_info = organs.get("board_runway") or {}
        br_summary = f" - {br_info['summary']}" if br_info.get("summary") else ""
        print(f"  board_runway      : {br_info.get('status', 'ok')}{br_summary}")
        rp_info = organs.get("release_parity") or {}
        rt_info = organs.get("role_tournament") or {}
        rr_info = organs.get("reopen_radar") or {}
        print(
            f"  wave9_organs      : release_parity={rp_info.get('status', 'idle')}, "
            f"role_tournament={rt_info.get('status', 'idle')}, "
            f"reopen_radar={rr_info.get('status', 'idle')} ({rr_info.get('entries', 0)} entries)"
        )
    return 0


def cmd_fleet_list(args: argparse.Namespace) -> int:
    migrations_mod = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)()
    if migrations_mod is None or not callable(getattr(migrations_mod, "list_fleet_repos", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        data = migrations_mod.list_fleet_repos()
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    repos = data.get("repos") or []
    active_repos = [r for r in repos if r.get("exists")]
    stale_repos = [r for r in repos if not r.get("exists")]
    if args.json:
        payload = dict(data)
        payload["active_count"] = len(active_repos)
        payload["missing_count"] = len(stale_repos)
        print(json.dumps(payload, indent=2))
        return 0
    if not repos:
        print(f"Fleet Registry ({data['registry_path']}): 0 repo(s)")
        print("  (no repositories registered)")
        return 0
    print(
        f"Fleet Registry ({data['registry_path']}): "
        f"{len(active_repos)} active, {len(stale_repos)} missing ({len(repos)} total)"
    )
    for item in active_repos:
        print(f"  - {item.get('name', '')}  {item.get('path', '')}  [ok]")
    if stale_repos:
        print(f"Missing / Stale ({len(stale_repos)}):")
        show_all = bool(getattr(args, "all", False))
        shown_stale = stale_repos if show_all else stale_repos[:5]
        for item in shown_stale:
            print(f"  - {item.get('name', '')}  {item.get('path', '')}  [missing]")
        if not show_all and len(stale_repos) > 5:
            print(f"  ... and {len(stale_repos) - 5} more missing (use --all to show all)")
        print("  Hint: prune stale entries with 'fractalpus fleet remove <name|path>'")
    return 0


def cmd_fleet_add(args: argparse.Namespace) -> int:
    migrations_mod = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)()
    if migrations_mod is None or not callable(getattr(migrations_mod, "register_fleet_repo", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    repo_path = Path(args.repo_dir).expanduser().resolve()
    if not repo_path.is_dir():
        msg = f"directory does not exist: {repo_path}"
        if args.json:
            print(json.dumps({"error": msg, "path": str(repo_path)}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        result = migrations_mod.register_fleet_repo(repo_path, name=args.name)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    entry = result.get("entry") or {}
    print(f"{result.get('action', 'updated')}: {entry.get('name', '')} ({entry.get('path', '')}) -> {result.get('registry_path', '')}")
    return 0


def cmd_fleet_remove(args: argparse.Namespace) -> int:
    migrations_mod = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)()
    if migrations_mod is None or not callable(getattr(migrations_mod, "remove_fleet_repo", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        result = migrations_mod.remove_fleet_repo(args.target)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if not result.get("removed"):
        msg = f"repository not found in fleet registry: {args.target}"
        if args.json:
            print(json.dumps({**result, "error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    for entry in result.get("removed_entries") or []:
        print(f"removed: {entry.get('name', '')} ({entry.get('path', '')})")
    return 0


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    skip = skip_cmds or ()
    if "install" not in skip:
        p_install = subparsers.add_parser(
            "install",
            help="Link (symlink/NTFS junction) or copy Fractalpus into the Antigravity plugins directory.",
        )
        p_install.add_argument("--target", help="Override target plugin directory.")
        p_install.add_argument(
            "--mode",
            choices=("link", "junction", "symlink", "copy"),
            default="link",
            help="Install mode: link (default; symlink -> Windows junction -> copy), junction, symlink, or copy.",
        )
        p_install.add_argument("--force", action="store_true", help="Replace existing target directory/link.")
        p_install.set_defaults(func=cmd_install)

    if "status" not in skip:
        p_status = subparsers.add_parser(
            "status",
            help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.",
        )
        p_status.add_argument("--repo", help="Repository directory to inspect (defaults to cwd).")
        p_status.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
        p_status.add_argument("--json", action="store_true", help="Output JSON.")
        p_status.add_argument("--tree", action="store_true", help="Show hierarchical mission and live lane tree.")
        p_status.add_argument("--swarm", action="store_true", help="Show compact swarm summary.")
        p_status.add_argument("--verbose", action="store_true", help="Show source health and schema warnings.")
        p_status.add_argument("--summary", action="store_true", help="Show compact <=2047-byte summary.")
        p_status.add_argument("--watch", action="store_true", help="Poll status until interrupted (TTY only).")
        p_status.add_argument("--interval", type=float, default=None, help="Watch refresh interval in seconds.")
        p_status.add_argument("--shifts-dir", default=None, help="Override shifts directory path.")
        p_status.add_argument("--native", action="store_true", help="Route through the native Blood CLI binary when available.")
        p_status.add_argument("--fast", action="store_true", help="Alias for --native fast-path status.")
        p_status.set_defaults(func=cmd_status)

    if "fleet" not in skip:
        p_fleet = subparsers.add_parser("fleet", help="Manage the multi-repo fleet registry.")
        fleet_sub = p_fleet.add_subparsers(dest="fleet_command", required=True)

        p_f_list = fleet_sub.add_parser("list", help="List registered repositories.")
        p_f_list.add_argument("--all", action="store_true", help="Show all missing/stale entries without truncation.")
        p_f_list.add_argument("--json", action="store_true", help="Output JSON.")
        p_f_list.set_defaults(func=cmd_fleet_list)

        p_f_add = fleet_sub.add_parser("add", help="Register a repository directory in the fleet registry.")
        p_f_add.add_argument("repo_dir", help="Repository directory path.")
        p_f_add.add_argument("--name", help="Optional custom display name (defaults to directory basename).")
        p_f_add.add_argument("--json", action="store_true", help="Output JSON.")
        p_f_add.set_defaults(func=cmd_fleet_add)

        p_f_remove = fleet_sub.add_parser("remove", help="Remove a repository from the fleet registry by path or name.")
        p_f_remove.add_argument("target", help="Repository path or registered name.")
        p_f_remove.add_argument("--json", action="store_true", help="Output JSON.")
        p_f_remove.set_defaults(func=cmd_fleet_remove)


_STATUS_READER_FLAGS: frozenset[str] = frozenset({
    "--tree",
    "--swarm",
    "--verbose",
    "--summary",
    "--watch",
    "--interval",
    "--shifts-dir",
    "--native",
    "--fast",
})


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if raw_argv and raw_argv[0] == "status" and "-h" not in raw_argv[1:] and "--help" not in raw_argv[1:]:
        rest = raw_argv[1:]
        if any(
            arg in _STATUS_READER_FLAGS
            or arg.startswith("--interval=")
            or arg.startswith("--shifts-dir=")
            for arg in rest
        ):
            return None
        p_fast = argparse.ArgumentParser(prog="fractalpus status", add_help=False)
        p_fast.add_argument("--repo", default=None)
        p_fast.add_argument("--plugins-dir", default=None)
        p_fast.add_argument("--json", action="store_true")
        return int(_cli_attr("cmd_status", cmd_status)(p_fast.parse_args(rest)))
    return None


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_install",
    "_collect_status",
    "cmd_status",
    "cmd_fleet_list",
    "cmd_fleet_add",
    "cmd_fleet_remove",
)
