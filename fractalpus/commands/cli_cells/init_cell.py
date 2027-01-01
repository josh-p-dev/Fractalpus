"""CLI cell for ``fractalpus init``."""

from __future__ import annotations

import argparse
import builtins
import datetime as _dt
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.commands.cli_cells._install_helpers import _prompt_with_default
from fractalpus.commands.cli_cells._plugin_detect import (
    _check_unborn_head,
    _run_init_contention_scan,
    _sync_repo_lockfile,
)
from fractalpus.commands.cli_cells._shared import (
    _atomic_write_json,
    _atomic_write_text,
    _cli_attr,
    _deep_merge,
    _detect_github_repo,
    _detect_repo_slug,
    _find_banned_substring,
    _get_models_dict,
    _list_presets,
    _load_base_config,
    _load_script_module,
    _read_json,
    _render_template,
    _resolve_preset_path,
    _try_load_migrations_module,
    _try_load_profiler_module,
    find_plugin_root,
)
from fractalpus.commands.init_autonomy_picker import (
    AUTONOMY_PROFILES,
    DEFAULT_AUTONOMY_PROFILE,
    VALID_ADHOC_MODES,
    apply_autonomy_selection,
    format_autonomy_summary,
    resolve_autonomy_selection,
    run_interactive_autonomy_picker,
)
from fractalpus.infra.subprocess_util import (
    headless_subprocess_kwargs as windows_silent_subprocess_kwargs,
)
from fractalpus.stack_profiler import profile_repo as _profile_stack_repo

PRIORITY = 20

_OPS_GITIGNORE_ENTRIES: tuple[str, ...] = (
    # Runtime directories (v3.5-v3.9+)
    "shifts/",
    "worktrees/",
    "captures/",
    "bus_inbox/",
    "tool_spools/",
    "leases/",
    "pre_pr_receipts/",
    "comms_push_receipts/",
    "routing/",
    "runtime/",
    "specialization/",
    "cache/",
    "capsules/",
    "memory_rollups/",
    "pheromones/",
    # Runtime state & cache files
    "worktree_pool_registry.json",
    "budget_ledger.db",
    "memory_rollup.json",
    "ghost_hands_probe.json",
    "federation_onboarding_state.json",
    "board_audit_cache.json",
    "day0_awakening.json",
    "fleet_registry.json",
    # Local / lock / database / streaming log patterns
    "*.local.json",
    "*.jsonl",
    "*.lock",
    "*.db",
    "*.db-shm",
    "*.db-wal",
)


_GIT_INFO_EXCLUDE_ENTRIES: tuple[str, ...] = (
    ".ops/",
    "worktrees/",
    "*.ghost-hands-capture.png",
    "*.ghost-hands-capture.mp4",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
    "*.local.json",
)


def _resolve_git_info_exclude_path(repo_dir: Path) -> Path | None:
    """Locate ``info/exclude`` for a standard git repo or linked git worktree."""
    dot_git = repo_dir / ".git"
    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("gitdir:"):
                target = stripped[len("gitdir:") :].strip()
                if target:
                    candidate = Path(target)
                    git_dir = candidate if candidate.is_absolute() else (repo_dir / candidate).resolve()
                break
    if git_dir is None or not git_dir.is_dir():
        return None
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            common_rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if common_rel:
                common_path = Path(common_rel)
                common_dir = common_path if common_path.is_absolute() else (git_dir / common_path).resolve()
                if common_dir.is_dir():
                    git_dir = common_dir
        except OSError:
            pass
    return git_dir / "info" / "exclude"


def _ensure_git_info_exclude(repo_dir: Path) -> bool:
    """Idempotently append Fractalpus local-only ignore patterns to ``.git/info/exclude``."""
    exclude_path = _resolve_git_info_exclude_path(repo_dir)
    if exclude_path is None:
        return False
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing_text = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
        existing_lines = {
            ln.strip()
            for ln in existing_text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        }
        missing = [entry for entry in _GIT_INFO_EXCLUDE_ENTRIES if entry not in existing_lines]
        if not missing:
            return False
        prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
        header = "# Fractalpus local-only ignores (managed by fractalpus init)\n" if not existing_text else ""
        _atomic_write_text(exclude_path, existing_text + prefix + header + "\n".join(missing) + "\n")
        return True
    except OSError:
        return False


def _is_interactive_stdin_available() -> bool:
    """Return True when stdin is a real TTY or ``builtins.input`` is monkeypatched by tests."""
    stdin = sys.stdin
    if stdin is not None:
        try:
            if stdin.isatty():
                if sys.platform == "win32":
                    import ctypes
                    import msvcrt

                    try:
                        handle = msvcrt.get_osfhandle(stdin.fileno())
                        mode = ctypes.c_uint()
                        if ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)) != 0:
                            return True
                    except (OSError, ValueError, AttributeError):
                        pass
                else:
                    return True
        except Exception:
            pass
    if getattr(builtins.input, "__module__", None) != "builtins":
        return True
    return False


def _sync_ops_gitignore(ops_dir: Path) -> bool:
    """Idempotently create or append missing runtime ignore entries in ``.ops/.gitignore``."""
    ops_gitignore = ops_dir / ".gitignore"
    if not ops_gitignore.is_file():
        content = (
            "# Fractalpus runtime artifacts (auto-managed by fractalpus init)\n"
            + "\n".join(_OPS_GITIGNORE_ENTRIES)
            + "\n"
        )
        _atomic_write_text(ops_gitignore, content)
        return True

    existing_text = ops_gitignore.read_text(encoding="utf-8")
    existing_lines = {
        ln.strip()
        for ln in existing_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    missing = [entry for entry in _OPS_GITIGNORE_ENTRIES if entry not in existing_lines]
    if not missing:
        return False
    prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
    _atomic_write_text(ops_gitignore, existing_text + prefix + "\n".join(missing) + "\n")
    return True


def _render_stack_pcp_md(
    project_name: str,
    mission_text: str,
    stack_report: Any,
) -> str:
    """Render ``.ops/pcp/project.md`` from universal stack auto-profiler findings."""
    readiness = stack_report.onboarding_hints()
    gh = readiness["ghost_hands"]
    at = readiness["automatic_transmission"]
    mcp = readiness["mcp_server"]
    exo = readiness["exorcise"]

    lines: list[str] = [
        f"# Project PCP Overlay — {project_name}",
        "",
        "## Mission",
        mission_text,
        "",
        "## Detected Stacks & Commands",
    ]
    if stack_report.stacks:
        stack_names = ", ".join(f"{s.display_name} (`{s.stack_id}`)" for s in stack_report.stacks)
        lines.append(f"- **Stacks:** {stack_names} (scanned in `{stack_report.elapsed_ms:.1f} ms`)")
    else:
        lines.append(f"- **Stacks:** None detected yet (cold repo, scanned in `{stack_report.elapsed_ms:.1f} ms`)")

    for kind in ("build", "test", "verify", "lint"):
        cmds = stack_report.recommended_commands.get(kind) or []
        if cmds:
            lines.append(f"- **{kind.title()}:** " + " ; ".join(f"`{c}`" for c in cmds))

    if stack_report.recommended_specialists or stack_report.domain_cartridges or stack_report.smartscripts:
        lines.extend(["", "## Specialists, Domain Cartridges & SmartScripts"])
        if stack_report.recommended_specialists:
            lines.append(
                "- **Recommended Specialists:** "
                + ", ".join(f"`{s}`" for s in stack_report.recommended_specialists)
            )
        if stack_report.domain_cartridges:
            lines.append(
                "- **Domain Cartridges:** "
                + ", ".join(f"`{c}`" for c in stack_report.domain_cartridges)
            )
        if stack_report.smartscripts:
            lines.append(
                "- **SmartScripts:** " + ", ".join(f"`{s}`" for s in stack_report.smartscripts)
            )

    if stack_report.hotspots:
        lines.extend(["", "## Top Amdahl Monolith Hotspots"])
        for h in stack_report.hotspots[:5]:
            lines.append(f"- `{h['path']}` ({h['loc']} LOC — `{h['risk_reason']}`)")

    lines.extend(
        [
            "",
            "## Onboarding Readiness",
            (
                f"- **Ghost Hands:** default-ON (enabled=`{gh['enabled']}`, "
                f"Tier A autonomous=`{gh['tier_a_autonomous']}`, "
                f"Tier B confirm=`{gh['tier_b_require_human_confirm']}`, "
                f"hard privacy rail=`{gh['hard_privacy_rail']}`)"
            ),
            (
                f"- **Automatic Transmission:** JEV_API_KEY configured=`{at['jev_api_key_configured']}` "
                f"(fallback: `{at['fallback']}`) — {at['roi_note']}"
            ),
            f"- **MCP Server:** `{mcp['command']}` (tools: {', '.join(mcp['tools'])})",
        ]
    )
    if exo.get("suggested") and exo.get("hint"):
        lines.append(f"- **Brownfield `/exorcise`:** {exo['hint']}")

    lines.extend(
        [
            "",
            "## Living GitHub Memory",
            "- Track Epics, Sub-Issues, and architecture decisions via `.github/ISSUE_TEMPLATE/` (`epic.yml`, `sub_issue.yml`, `decision.yml`, `config.yml`).",
            "- Use the `living-issue-*` SmartScripts (`living-issue-author`, `living-issue-auditor`, `living-issue-memory-sync`, `living-issue-context-packer`) when authoring, auditing, or syncing issue memory.",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


def _print_stack_auto_profiler_summary(stack_report: Any) -> None:
    """Print concise ``[Stack Auto-Profiler]`` onboarding summary during ``fractalpus init``."""
    readiness = stack_report.onboarding_hints()
    gh = readiness["ghost_hands"]
    at = readiness["automatic_transmission"]
    mcp = readiness["mcp_server"]
    exo = readiness["exorcise"]

    stack_labels = ", ".join(f"{s.display_name} ({s.stack_id})" for s in stack_report.stacks) or "none (cold repo)"
    print(
        f"\n[Stack Auto-Profiler] scanned {stack_report.total_files_scanned} files "
        f"in {stack_report.elapsed_ms:.1f}ms | stacks: {stack_labels}"
    )
    cmd_parts: list[str] = []
    for kind in ("build", "test", "verify"):
        cmds = stack_report.recommended_commands.get(kind) or []
        if cmds:
            cmd_parts.append(f"{kind}={cmds[0]}")
    if cmd_parts:
        print("  commands: " + " | ".join(cmd_parts))
    if stack_report.recommended_specialists or stack_report.domain_cartridges or stack_report.smartscripts:
        print(
            "  archetypes: "
            f"specialists={', '.join(stack_report.recommended_specialists) or 'none'} | "
            f"cartridges={', '.join(stack_report.domain_cartridges) or 'none'} | "
            f"smartscripts={', '.join(stack_report.smartscripts) or 'none'}"
        )
    if stack_report.hotspots:
        hs = ", ".join(f"{h['path']} ({h['loc']} LOC)" for h in stack_report.hotspots[:3])
        print(f"  hotspots: {hs}")
    print(
        f"  ghost-hands: enabled={gh['enabled']} (Tier A autonomous, Tier B confirm, hard privacy rail)"
    )
    print(
        f"  auto-transmission: JEV_API_KEY configured={at['jev_api_key_configured']} "
        f"(fallback={at['fallback']}) — {at['roi_note']}"
    )
    print(f"  mcp: {mcp['hint']}")
    if exo.get("suggested") and exo.get("hint"):
        print(f"  exorcise: {exo['hint']}")


def _seed_starter_roles(
    repo_dir: Path,
    stack_report: Any | None,
) -> tuple[list[str], list[str]]:
    """Non-clobbering starter RoleSpecV1 markdown seeding in ``.ops/roles/``."""
    roles_dir = repo_dir / ".ops" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)

    templates: dict[str, str] = {
        "builder_specialist": (
            "---\n"
            "role_id: builder_specialist\n"
            "version: \"1.0\"\n"
            "state: active\n"
            "max_chars: 800\n"
            "persona_vector: {E: 0.3, A: -0.2, C: 0.8, N: -0.6, O: 0.4}\n"
            "---\n"
            "# Builder Specialist\n"
            "- Implement minimal, scoped changes matching the active brief and owned globs.\n"
            "- Keep code typed, clean, and verified with targeted tests before handoff.\n"
        ),
        "verifier_specialist": (
            "---\n"
            "role_id: verifier_specialist\n"
            "version: \"1.0\"\n"
            "state: active\n"
            "max_chars: 800\n"
            "persona_vector: {E: 0.1, A: -0.5, C: 0.9, N: -0.7, O: 0.2}\n"
            "---\n"
            "# Verifier Specialist\n"
            "- Independently validate claims with real commands, tests, and diffs.\n"
            "- Report concrete pass/fail evidence and flag any untested assumptions.\n"
        ),
    }

    raw_stacks = getattr(stack_report, "stacks", None) if stack_report is not None else None
    if isinstance(raw_stacks, (list, tuple)):
        for stack in raw_stacks:
            sid = str(getattr(stack, "stack_id", "") or "").strip().lower()
            sname = str(getattr(stack, "display_name", sid) or sid).strip()
            safe_id = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in sid).strip("_")
            if not safe_id:
                continue
            role_key = f"{safe_id}_specialist"
            if role_key in templates:
                continue
            templates[role_key] = (
                "---\n"
                f"role_id: {role_key}\n"
                "version: \"1.0\"\n"
                "state: active\n"
                "max_chars: 800\n"
                "persona_vector: {E: 0.2, A: -0.2, C: 0.8, N: -0.6, O: 0.5}\n"
                "---\n"
                f"# {sname} Specialist\n"
                f"- Follow repository conventions and tooling for {sname}.\n"
                "- Prefer minimal diffs and verify changes with the project's test/lint suite.\n"
            )

    wrote: list[str] = []
    kept: list[str] = []
    for role_key, content in templates.items():
        target = roles_dir / f"{role_key}.md"
        if target.exists():
            kept.append(target.name)
            continue
        _atomic_write_text(target, content)
        wrote.append(target.name)
    return wrote, kept


def cmd_init(args: argparse.Namespace) -> int:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    templates_dir = plugin_root / "templates"
    repo_dir = Path(args.repo_dir).expanduser().resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    git_exclude_path = _resolve_git_info_exclude_path(repo_dir)
    _ensure_git_info_exclude(repo_dir)

    is_unborn, _head_detail = _cli_attr("_check_unborn_head", _check_unborn_head)(repo_dir)
    if is_unborn:
        if getattr(args, "bootstrap_main", False):
            boot_proc = subprocess.run(
                ["git", "-C", str(repo_dir), "commit", "--allow-empty", "-m", "chore: initial baseline"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **windows_silent_subprocess_kwargs(),
            )
            if boot_proc.returncode == 0:
                print(f"[INIT] created initial baseline commit in {repo_dir}")
            else:
                print(
                    f"[WARN] --bootstrap-main failed in {repo_dir}: {(boot_proc.stderr or boot_proc.stdout).strip()}",
                    file=sys.stderr,
                )
        else:
            print(
                f"[Init] Fresh repo (0 commits) detected in {repo_dir}; "
                "continuing setup cleanly (make your first commit anytime, or pass --bootstrap-main)."
            )

    detected_gh = _cli_attr("_detect_github_repo", _detect_github_repo)(repo_dir)
    project_name = args.project or repo_dir.name
    mission_text = args.mission or f"Ship reliable, tested progress in {project_name} with Fractalpus."
    preset_name = args.preset or ""
    explicit_gh_repo = (args.github_repo or "").strip()
    worktree_root = (args.worktree_root or "").strip()
    ops_runtime_dir = (args.ops_runtime_dir or "").strip()

    is_interactive = bool(getattr(args, "interactive", False)) and not bool(getattr(args, "yes", False))
    if is_interactive and not _is_interactive_stdin_available():
        print(
            "[Init] Non-interactive terminal detected; using safe defaults. "
            "Use 'fractalpus init --autonomy <careful|balanced|high|ultra-aggro> --yes' "
            "to configure without prompts."
        )
        is_interactive = False
    if is_interactive:
        print(f"Fractalpus interactive setup for {repo_dir}")
        project_name = _prompt_with_default("Project name", project_name)
        mission_default = args.mission or f"Ship reliable, tested progress in {project_name} with Fractalpus."
        mission_text = _prompt_with_default("Mission summary", mission_default)
        gh_default = explicit_gh_repo or detected_gh
        gh_answer = _prompt_with_default("GitHub repo (owner/repo, optional)", gh_default)
        if gh_answer:
            explicit_gh_repo = gh_answer
        worktree_root = _prompt_with_default("Machine-local worktree_root (optional, stored in .ops/fractalpus.local.json)", worktree_root)
        ops_runtime_dir = _prompt_with_default("Machine-local ops_runtime_dir (optional, stored in .ops/fractalpus.local.json)", ops_runtime_dir)
        available_presets = [
            p.stem[len("preset-") :] if p.stem.startswith("preset-") else p.stem
            for p in _list_presets(plugin_root)
        ]
        preset_label = (
            f"Preset ({', '.join(available_presets)}, optional)"
            if available_presets
            else "Preset (optional)"
        )
        preset_answer = _prompt_with_default(preset_label, preset_name)
        preset_name = preset_answer

    autonomy_selection = resolve_autonomy_selection(
        profile=getattr(args, "autonomy", None) or DEFAULT_AUTONOMY_PROFILE,
        autopilot=getattr(args, "autopilot", None),
        auto_upgrade=getattr(args, "auto_upgrade", None),
        release_train=getattr(args, "release_train", None),
        ghost_hands=getattr(args, "ghost_hands", None),
        adhoc_mode=getattr(args, "adhoc_mode", None),
    )

    # 0. Universal <3s stack auto-profiling (default-ON; skip only with --no-profile)
    stack_report: Any | None = None
    if not getattr(args, "no_profile", False):
        try:
            stack_report = _profile_stack_repo(repo_dir)
        except Exception as exc:
            print(f"[WARN] universal stack auto-profiler skipped: {exc}", file=sys.stderr)
            stack_report = None

    # 0b. Optional legacy repo auto-profiling (--auto)
    profiler_mod: Any | None = None
    auto_profile: dict[str, Any] | None = None
    auto_summary: dict[str, Any] | None = None
    if getattr(args, "auto", False):
        profiler_mod = _cli_attr("_try_load_profiler_module", _try_load_profiler_module)()
        if profiler_mod is None or not callable(getattr(profiler_mod, "profile_repo", None)):
            print("error: repo profiler module (scripts/repo_profiler.py) is unavailable", file=sys.stderr)
            return 1
        auto_profile = profiler_mod.profile_repo(repo_dir)
        compact_fn = getattr(profiler_mod, "compact_profile_summary", None)
        if callable(compact_fn):
            auto_summary = compact_fn(auto_profile)
        else:
            mono = auto_profile.get("monorepo") if isinstance(auto_profile.get("monorepo"), dict) else {}
            cmds = auto_profile.get("commands") if isinstance(auto_profile.get("commands"), dict) else {}
            auto_summary = {
                "primary_stack": str(auto_profile.get("primary_stack") or "Generic"),
                "languages": list(auto_profile.get("languages") or []),
                "frameworks": list(auto_profile.get("frameworks") or []),
                "package_managers": list(auto_profile.get("package_managers") or []),
                "commands": {
                    "build": list(cmds.get("build") or []),
                    "test": list(cmds.get("test") or []),
                    "lint": list(cmds.get("lint") or []),
                    "typecheck": list(cmds.get("typecheck") or []),
                },
                "monorepo": {
                    "is_monorepo": bool(mono.get("is_monorepo", False)),
                    "tool": str(mono.get("tool") or ""),
                    "workspaces": list(mono.get("workspaces") or []),
                },
                "packages": list(auto_profile.get("packages") or []),
                "risk_globs": list(auto_profile.get("risk_globs") or []),
            }

    # 1. .ops/fractalpus.json (kept portable — never receives machine-local path overrides)
    cfg_target = ops_dir / "fractalpus.json"
    if preset_name:
        preset_path = _resolve_preset_path(plugin_root, preset_name)
        preset_data = _read_json(preset_path)
        cfg = _deep_merge(_load_base_config(plugin_root), preset_data)
    else:
        preset_data = {}
        cfg = _load_base_config(plugin_root)

    existing_cfg: dict[str, Any] | None = None
    existing_gh: dict[str, Any] = {}
    existing_mt: dict[str, Any] = {}
    auto_detected_applied = False

    if args.force or not cfg_target.is_file():
        if auto_summary is not None:
            if args.force and cfg_target.is_file() and not preset_name:
                try:
                    loaded_existing = _read_json(cfg_target)
                except Exception:
                    loaded_existing = None
                if isinstance(loaded_existing, dict):
                    existing_cfg = loaded_existing
                    if isinstance(existing_cfg.get("github"), dict):
                        existing_gh = existing_cfg["github"]
                    if isinstance(existing_cfg.get("merge_train"), dict):
                        existing_mt = existing_cfg["merge_train"]
                    cfg = _deep_merge(cfg, existing_cfg)
            cfg["repo_profile"] = auto_summary

            mt_section = cfg.get("merge_train")
            if not isinstance(mt_section, dict):
                mt_section = dict(_FALLBACK_DEFAULT_CONFIG.get("merge_train", {}))
            else:
                mt_section = dict(mt_section)
            prof_cmds = auto_profile.get("commands") if isinstance(auto_profile, dict) and isinstance(auto_profile.get("commands"), dict) else {}
            test_cmds = [str(c).strip() for c in (prof_cmds.get("test") or []) if str(c).strip()]
            langs = set((auto_profile.get("languages") or []) if isinstance(auto_profile, dict) else [])
            existing_test_cmd = existing_mt.get("default_test_cmd")
            has_custom_test_cmd = (
                existing_test_cmd is not None
                and str(existing_test_cmd).strip() not in ("", "python -B -m pytest -q")
            )
            if not has_custom_test_cmd:
                if test_cmds:
                    config_loader_mod = _cli_attr("_load_script_module", _load_script_module)("config_loader", plugin_root=plugin_root)
                    chain_fn = (
                        getattr(config_loader_mod, "chain_shell_commands", None)
                        if config_loader_mod is not None
                        else None
                    )
                    if callable(chain_fn):
                        mt_section["default_test_cmd"] = chain_fn(test_cmds, shell="auto")
                    else:
                        cleaned_cmds = [str(c).strip() for c in test_cmds if str(c).strip()]
                        mt_section["default_test_cmd"] = (
                            ""
                            if not cleaned_cmds
                            else (cleaned_cmds[0] if len(cleaned_cmds) == 1 else " && ".join(cleaned_cmds))
                        )
                elif "python" not in langs:
                    mt_section["default_test_cmd"] = ""
            prof_risk_globs = (auto_profile.get("risk_globs") or []) if isinstance(auto_profile, dict) else []
            existing_risk_globs = existing_mt.get("high_risk_globs")
            has_custom_risk_globs = (
                isinstance(existing_risk_globs, list)
                and len(existing_risk_globs) > 0
                and not preset_name
            )
            if prof_risk_globs and not has_custom_risk_globs:
                mt_section["high_risk_globs"] = list(prof_risk_globs)
            cfg["merge_train"] = mt_section

        if stack_report is not None:
            stack_overlay = stack_report.to_init_overlay()
            cfg["stack_profile"] = stack_overlay["stack_profile"]
            if auto_summary is None:
                stack_test_cmds = [
                    str(c).strip()
                    for c in (stack_report.recommended_commands.get("test") or [])
                    if str(c).strip()
                ]
                if stack_test_cmds:
                    mt_section = cfg.get("merge_train")
                    if not isinstance(mt_section, dict):
                        mt_section = dict(_FALLBACK_DEFAULT_CONFIG.get("merge_train", {}))
                    else:
                        mt_section = dict(mt_section)
                    existing_test_cmd = existing_mt.get("default_test_cmd")
                    has_custom_test_cmd = (
                        existing_test_cmd is not None
                        and str(existing_test_cmd).strip() not in ("", "python -B -m pytest -q")
                    )
                    if not has_custom_test_cmd:
                        config_loader_mod = _cli_attr("_load_script_module", _load_script_module)(
                            "config_loader", plugin_root=plugin_root
                        )
                        chain_fn = (
                            getattr(config_loader_mod, "chain_shell_commands", None)
                            if config_loader_mod is not None
                            else None
                        )
                        if callable(chain_fn):
                            mt_section["default_test_cmd"] = chain_fn(stack_test_cmds, shell="auto")
                        else:
                            mt_section["default_test_cmd"] = (
                                stack_test_cmds[0]
                                if len(stack_test_cmds) == 1
                                else " && ".join(stack_test_cmds)
                            )
                    cfg["merge_train"] = mt_section

        gh_section = cfg.get("github")
        if not isinstance(gh_section, dict):
            gh_section = dict(_FALLBACK_DEFAULT_CONFIG["github"])
        if explicit_gh_repo:
            gh_section["repo"] = explicit_gh_repo
        elif not str(gh_section.get("repo") or "").strip() and detected_gh:
            gh_section["repo"] = detected_gh
            auto_detected_applied = True
        elif "repo" not in gh_section:
            gh_section["repo"] = ""
        if auto_detected_applied:
            for gh_flag in ("enforce_issue_binding", "require_sub_issues_per_wave"):
                if preset_name:
                    gh_section.setdefault(gh_flag, True)
                elif gh_flag not in existing_gh:
                    gh_section[gh_flag] = True
        elif not str(gh_section.get("repo") or "").strip():
            preset_gh = preset_data.get("github") if isinstance(preset_data.get("github"), dict) else {}
            if "enforce_issue_binding" not in preset_gh and "enforce_issue_binding" not in existing_gh:
                gh_section["enforce_issue_binding"] = False
            if "require_sub_issues_per_wave" not in preset_gh and "require_sub_issues_per_wave" not in existing_gh:
                gh_section["require_sub_issues_per_wave"] = False
        cfg["github"] = gh_section

        if is_interactive:
            autonomy_selection = run_interactive_autonomy_picker(
                initial=autonomy_selection,
                prompt_fn=_prompt_with_default,
            )
        cfg = apply_autonomy_selection(cfg, autonomy_selection)
        print(format_autonomy_summary(autonomy_selection))

        if getattr(args, "airgap", False):
            cfg["privacy"] = _deep_merge(
                cfg.get("privacy") if isinstance(cfg.get("privacy"), dict) else {},
                {"airgap_mode": True},
            )
            cfg["federated_tablets"] = _deep_merge(
                cfg.get("federated_tablets") if isinstance(cfg.get("federated_tablets"), dict) else {},
                {"export_enabled": False},
            )
            cfg["gear_state"] = _deep_merge(
                cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {},
                {"default": "eco", "min_gear": "eco", "max_gear": "cruise", "scopes": {}},
            )
            cfg["models"] = _deep_merge(
                cfg.get("models") if isinstance(cfg.get("models"), dict) else {},
                {
                    "l0": "gemini-4-neon-xhigh",
                    "l1": "gemini-helium-medium",
                    "l2": "gemini-helium-medium",
                    "l3": "gemini-helium-low",
                    "l3_subagent": "gemini-helium-low",
                    "worker": "gemini-helium-low",
                    "subagent": "gemini-helium-low",
                    "chief_of_staff": "gemini-helium-low",
                },
            )
            cfg["paths"] = _deep_merge(
                cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {},
                {"ops_runtime_dir": ".ops", "shifts_dir": ".ops/shifts"},
            )
        bm_sec = cfg.get("banned_models")
        if not isinstance(bm_sec, dict):
            bm_sec = {}
        bm_sec.setdefault("mode", "merge")
        bm_sec.setdefault("universal_substrings", [])
        bm_sec.setdefault("child_only_substrings", [])
        bm_sec.setdefault("unban_substrings", [])
        bm_sec.setdefault("child_only_unban_substrings", [])
        bm_sec.setdefault("allow_overrides", [])
        cfg["banned_models"] = bm_sec
        schema_ref = cfg.get("$schema")
        if (
            isinstance(schema_ref, str)
            and schema_ref.strip()
            and not schema_ref.startswith(("http://", "https://"))
            and not (cfg_target.parent / schema_ref).is_file()
        ):
            cfg.pop("$schema", None)
        pr_sec = cfg.get("peer_reviewers")
        if isinstance(pr_sec, dict):
            for _pr_cfg in pr_sec.values():
                if isinstance(_pr_cfg, dict) and isinstance(_pr_cfg.get("default_model"), str):
                    _dm = _pr_cfg["default_model"]
                    if _dm and _find_banned_substring(_dm, cfg, allow_l0=False) is not None:
                        _pr_cfg["default_model"] = ""
        _atomic_write_json(cfg_target, cfg)
        print(f"wrote {cfg_target}")
    else:
        cfg = _deep_merge(cfg, _read_json(cfg_target))
        print(f"kept  {cfg_target} (use --force to overwrite)")

    # 1b. Machine-local .ops/fractalpus.local.json (gitignored via *.local.json)
    local_paths: dict[str, str] = {}
    if worktree_root:
        local_paths["worktree_root"] = worktree_root
    if ops_runtime_dir:
        local_paths["ops_runtime_dir"] = ops_runtime_dir
    if local_paths:
        local_target = ops_dir / "fractalpus.local.json"
        local_patch: dict[str, Any] = {"paths": local_paths}
        if args.force or not local_target.is_file():
            local_payload = local_patch
        else:
            try:
                existing_local = _read_json(local_target)
            except Exception as exc:
                print(
                    f"error: cannot merge into invalid JSON {local_target}: {exc} (fix file or pass --force)",
                    file=sys.stderr,
                )
                return 1
            local_payload = _deep_merge(existing_local, local_patch)
        _atomic_write_json(local_target, local_payload)
        print(f"wrote {local_target} (machine-local override; ensure *.local.json is gitignored)")

    # 1c. Always ensure .gitignore covers privacy patterns (.env, *.local.json)
    gitignore_path = repo_dir / ".gitignore"
    existing_gi = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""
    gi_entries = {
        ln.strip() for ln in existing_gi.splitlines() if ln.strip() and not ln.strip().startswith("#")
    }
    gi_additions: list[str] = []
    for required_pat in (".env", "*.local.json", "*.gh-capture.png", "*.gh-capture.mp4"):
        if required_pat not in gi_entries and required_pat not in existing_gi:
            gi_additions.append(required_pat)
    if ".ops/" not in existing_gi and ".ops/captures/" not in existing_gi:
        gi_additions.append(".ops/captures/")
    if local_paths and not gi_entries.intersection(
        {".ops/fractalpus.local.json", "/.ops/fractalpus.local.json", ".ops/"}
    ):
        gi_additions.append(".ops/fractalpus.local.json")
    if gi_additions:
        prefix = "" if (not existing_gi or existing_gi.endswith("\n")) else "\n"
        _atomic_write_text(gitignore_path, existing_gi + prefix + "\n".join(gi_additions) + "\n")

    # 1d. Always ensure .ops/.gitignore covers Fractalpus runtime directories & state files
    _sync_ops_gitignore(ops_dir)

    models = _get_models_dict(cfg)
    now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    repo_slug = explicit_gh_repo or _detect_repo_slug(repo_dir)
    if not repo_slug:
        print(
            "info: no git remote configured; leaving MISSION.json repo empty "
            "(pass --github-repo or set github.repo in .ops/fractalpus.json)"
        )

    tmpl_vars = {
        "PROJECT_NAME": project_name,
        "REPO_SLUG": repo_slug,
        "SCOPE_REPO": ".",
        "MISSION_TEXT": mission_text,
        "CREATED_AT": now_iso,
        "MODEL_L0": models.get("l0", _FALLBACK_DEFAULT_CONFIG["models"]["l0"]),
        "MODEL_L1": models.get("l1", _FALLBACK_DEFAULT_CONFIG["models"]["l1"]),
        "MODEL_L2": models.get("l2", _FALLBACK_DEFAULT_CONFIG["models"]["l2"]),
        "MODEL_WORKER": models.get("worker", _FALLBACK_DEFAULT_CONFIG["models"]["worker"]),
    }

    # 2. .ops/MISSION.json, .ops/CURRENT.md, AGENTS.md
    outputs = [
        (templates_dir / "MISSION.json.tmpl", ops_dir / "MISSION.json", args.force),
        (templates_dir / "CURRENT.md.tmpl", ops_dir / "CURRENT.md", args.force),
        (templates_dir / "AGENTS.project.md.tmpl", repo_dir / "AGENTS.md", args.force),
    ]
    missing_templates = [src for src, _dst, _overwrite in outputs if not src.is_file()]
    if missing_templates:
        missing_str = ", ".join(str(p) for p in missing_templates)
        print(f"error: missing required template(s): {missing_str}", file=sys.stderr)
        return 1
    for src, dst, overwrite in outputs:
        if overwrite or not dst.is_file():
            rendered = _render_template(src.read_text(encoding="utf-8"), tmpl_vars)
            if dst.name == "AGENTS.md":
                if auto_profile is not None and profiler_mod is not None:
                    head, sep, _tail = rendered.partition("## 3. Project-Specific Rules")
                    if sep:
                        rendered = head + profiler_mod.render_agents_project_rules(auto_profile)
                if "<!-- FRACTALPUS:MANAGED:START -->" not in rendered or "<!-- FRACTALPUS:MANAGED:END -->" not in rendered:
                    head, sep, tail = rendered.partition("## 3. Project-Specific Rules")
                    if sep:
                        rendered = (
                            "<!-- FRACTALPUS:MANAGED:START -->\n" + head.rstrip()
                            + "\n<!-- FRACTALPUS:MANAGED:END -->\n\n" + sep + tail
                        )
                    else:
                        rendered = (
                            "<!-- FRACTALPUS:MANAGED:START -->\n" + rendered.rstrip()
                            + "\n<!-- FRACTALPUS:MANAGED:END -->\n"
                        )
            _atomic_write_text(dst, rendered)
            print(f"wrote {dst}")
        else:
            print(f"kept  {dst} (use --force to overwrite)")

    # 2b. .ops/pcp/project.md overlay (Day-1 0-WARN SLO)
    pcp_project_path = ops_dir / "pcp" / "project.md"
    if args.force or not pcp_project_path.is_file():
        if auto_profile is not None and profiler_mod is not None:
            pcp_content = profiler_mod.render_project_pcp_md(auto_profile)
        elif stack_report is not None:
            pcp_content = _render_stack_pcp_md(project_name, mission_text, stack_report)
        else:
            pcp_content = (
                f"# Project PCP Overlay — {project_name}\n\n"
                "## Mission\n"
                f"{mission_text}\n\n"
                "## Project Context\n"
                "- Run `fractalpus stack-profile` or `fractalpus init --auto` to populate stack detection and verification commands.\n"
            )
        _atomic_write_text(pcp_project_path, pcp_content)
        print(f"wrote {pcp_project_path}")
    else:
        print(f"kept  {pcp_project_path} (use --force to overwrite)")

    # 2b-ii. Non-clobbering starter roles in .ops/roles/
    roles_wrote, roles_kept = _seed_starter_roles(repo_dir, stack_report)
    if roles_wrote:
        print(f"wrote .ops/roles/: {', '.join(roles_wrote)}")
    if roles_kept:
        print(f"kept  .ops/roles/: {', '.join(roles_kept)}")

    # 2c. Non-clobbering Living GitHub Memory issue templates (.github/ISSUE_TEMPLATE/)
    try:
        from fractalpus.smartscripts.living_issue_pack_seeder import stamp_living_issue_templates

        tmpl_receipt = stamp_living_issue_templates(repo_dir, force=bool(args.force))
        stamped_files = tmpl_receipt.get("stamped") or []
        skipped_files = tmpl_receipt.get("skipped") or []
        if stamped_files:
            print(f"wrote .github/ISSUE_TEMPLATE/: {', '.join(stamped_files)}")
        if skipped_files:
            print(f"kept  .github/ISSUE_TEMPLATE/: {', '.join(skipped_files)} (use --force to overwrite)")
    except Exception as exc:
        print(f"[WARN] Living GitHub Memory template stamping skipped: {exc}", file=sys.stderr)

    # 3. Optional .codex/ hooks
    if args.codex_hooks:
        codex_dir = repo_dir / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        for src, dst in (
            (templates_dir / "codex_hooks.json", codex_dir / "hooks.json"),
            (templates_dir / "codex_run_hook.py", codex_dir / "run_hook.py"),
        ):
            if not src.is_file():
                print(f"warn: missing codex template {src}", file=sys.stderr)
                continue
            if args.force or not dst.is_file():
                _atomic_write_text(dst, src.read_text(encoding="utf-8"))
                print(f"wrote {dst}")
            else:
                print(f"kept  {dst} (use --force to overwrite)")

    lock_path, lockfile_written = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)(repo_dir, plugin_root)
    if lockfile_written:
        print(f"wrote {lock_path}")

    _mig = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)()
    if _mig is not None and callable(getattr(_mig, "register_fleet_repo", None)):
        try:
            _mig.register_fleet_repo(repo_dir, name=project_name, auto=True)
        except Exception:
            pass

    if stack_report is not None:
        _print_stack_auto_profiler_summary(stack_report)

    # 3b. Consent-gated local `claude` CLI auto-detection (zero silent enablement)
    enable_claude_sniper = bool(getattr(args, "enable_claude_sniper", False))
    try:
        from fractalpus.onboarding.consent_discovery import (
            _is_claude_sniper_enabled,
            discover_local_claude_cli,
            format_claude_sniper_what_how_why,
        )

        if enable_claude_sniper:
            current_cfg = _read_json(cfg_target) if cfg_target.is_file() else cfg
            if not isinstance(current_cfg, dict):
                current_cfg = dict(cfg)
            pr_sec = current_cfg.get("peer_reviewers")
            if not isinstance(pr_sec, dict):
                pr_sec = {}
            cc_sec = pr_sec.get("claude_code")
            if not isinstance(cc_sec, dict):
                cc_sec = {}
            cc_sec["enabled"] = True
            cc_sec["cli"] = "claude"
            cc_sec["consent_granted"] = True
            pr_sec["claude_code"] = cc_sec
            current_cfg["peer_reviewers"] = pr_sec
            _atomic_write_json(cfg_target, current_cfg)
            cfg = current_cfg
            print(f"[Claude Sniper] Enabled claude-code peer reviewer with explicit consent in {cfg_target}")
        elif not _is_claude_sniper_enabled(cfg):
            detected_claude = discover_local_claude_cli()
            if detected_claude:
                print(
                    f"\n[Claude Sniper] (Recommended) Local Claude Code CLI detected at {detected_claude}.\n"
                    f"{format_claude_sniper_what_how_why()}\n"
                    "  Enable: fractalpus peer-review enable claude-code "
                    "(or re-run fractalpus init --enable-claude-sniper)"
                )
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] claude sniper detection skipped: {exc}", file=sys.stderr)

    contention_summary = _cli_attr("_run_init_contention_scan", _run_init_contention_scan)(repo_dir, timeout_s=4.5)
    if contention_summary:
        print(f"\n[Amdahl Contention Scan]\n{contention_summary}")
        if "fractalpus architect plan" not in contention_summary:
            print("Hint: run 'fractalpus architect plan <path>' to decompose contention bottlenecks.")

    # 4. Seam 1: Always sync .ops/CAPABILITY_PLAYBOOK.md & run/defer consent onboarding
    try:
        from fractalpus.commands.cli_cells._shared import get_plugin_version
        from fractalpus.onboarding_cells.auto_consent_flow import run_auto_consent_seam

        installed_ver = ""
        try:
            installed_ver = str(get_plugin_version(plugin_root) or "")
        except Exception:
            installed_ver = ""
        au_explicit = getattr(args, "auto_upgrade", None) is not None
        non_inter = bool(
            getattr(args, "yes", False) or getattr(args, "non_interactive", False)
        )
        no_consent = bool(getattr(args, "no_consent", False))
        consent_seam = run_auto_consent_seam(
            repo_dir,
            seam="init",
            non_interactive=non_inter,
            no_consent=no_consent,
            auto_upgrade_explicit=au_explicit,
            installed_version=installed_ver,
            print_fn=print,
        )
        pb_res = consent_seam.get("playbook") or {}
        if pb_res.get("written"):
            print(f"wrote {pb_res.get('path') or (ops_dir / 'CAPABILITY_PLAYBOOK.md')}")
        marker_res = consent_seam.get("marker") or {}
        if marker_res.get("written"):
            print(
                f"info: consent onboarding deferred ({marker_res.get('unasked_count', 0)} unasked organ(s)); "
                "recorded .ops/PENDING_CONSENT_ONBOARDING.json for your first live session."
            )
    except Exception as exc:
        print(f"[WARN] auto-consent/playbook onboarding skipped: {exc}", file=sys.stderr)

    detected_stacks_label = (
        ", ".join(s.display_name for s in stack_report.stacks)
        if stack_report is not None and getattr(stack_report, "stacks", None)
        else "general"
    )
    exclude_note = "clean .git/info/exclude" if git_exclude_path is not None else "non-git directory"
    print(
        f"\n[Summary] Ready! Profile: {autonomy_selection.profile} | Stack: {detected_stacks_label} | "
        f"Config: .ops/fractalpus.json ({exclude_note})"
    )
    print(
        "[Next Step] Run '/fractalpus' or '/status' to start working "
        "(optional: run '/setup-keys' anytime to add OpenRouter/Jev keys)."
    )
    print(f"Fractalpus initialized in {repo_dir}")
    return 0


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    if skip_cmds and "init" in skip_cmds:
        return
    p_init = subparsers.add_parser("init", help="Adapt a repository with .ops/, AGENTS.md, and optional .codex/ hooks.")
    p_init.add_argument(
        "repo_dir",
        nargs="?",
        default=".",
        help="Target repository directory (defaults to current directory).",
    )
    p_init.add_argument("--project", help="Human-readable project name (defaults to directory name).")
    p_init.add_argument("--mission", help="Initial mission summary.")
    p_init.add_argument("--github-repo", dest="github_repo", help="Override github.repo (owner/repo) in .ops/fractalpus.json.")
    p_init.add_argument("--worktree-root", dest="worktree_root", help="Write machine-local paths.worktree_root into .ops/fractalpus.local.json.")
    p_init.add_argument("--ops-runtime-dir", dest="ops_runtime_dir", help="Write machine-local paths.ops_runtime_dir into .ops/fractalpus.local.json.")
    p_init.add_argument("--interactive", action="store_true", help="Run interactive setup prompts (EOF falls back to defaults).")
    p_init.add_argument("-y", "--yes", action="store_true", default=False, help="Non-interactive mode: accept autonomy and toggle defaults without prompting.")
    p_init.add_argument("--non-interactive", dest="non_interactive", action="store_true", default=False, help="Run non-interactively without prompting on stdin; defer consent switchboard to first live session.")
    p_init.add_argument("--no-consent", dest="no_consent", action="store_true", default=False, help="Skip interactive consent switchboard prompt during init.")
    p_init.add_argument(
        "--autonomy",
        choices=tuple(AUTONOMY_PROFILES.keys()),
        default=None,
        help="Autonomy profile preset (careful, balanced, high, ultra-aggro). Defaults to balanced.",
    )
    p_init.add_argument(
        "--autopilot",
        dest="autopilot",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable background autopilot (rescue/merge/CI automation).",
    )
    p_init.add_argument(
        "--auto-upgrade",
        dest="auto_upgrade",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable background Fractalpus auto-upgrades.",
    )
    p_init.add_argument(
        "--release-train",
        dest="release_train",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable continuous release-train micro-releases.",
    )
    p_init.add_argument(
        "--ghost-hands",
        dest="ghost_hands",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable Ghost Hands browser & desktop automation (syncs ghost_hands.enabled).",
    )
    p_init.add_argument(
        "--adhoc-mode",
        dest="adhoc_mode",
        choices=VALID_ADHOC_MODES,
        default=None,
        help="Set adhoc_interceptor mode (off, advisory, enforce).",
    )
    p_init.add_argument("--auto", action="store_true", help="Auto-profile the repo and tailor .ops/pcp/project.md, AGENTS.md rules, and .ops/fractalpus.json.")
    p_init.add_argument("--no-profile", dest="no_profile", action="store_true", help="Skip default universal <3s stack auto-profiling during init.")
    p_init.add_argument("--preset", help="Optional preset name from examples/ to apply to .ops/fractalpus.json.")
    p_init.add_argument("--airgap", action="store_true", help="Configure airgap privacy mode, default-off tablet export, Helium eco gear, and repo-isolated .ops/ paths.")
    p_init.add_argument("--codex-hooks", action="store_true", help="Also stamp .codex/hooks.json and .codex/run_hook.py.")
    p_init.add_argument(
        "--enable-claude-sniper",
        dest="enable_claude_sniper",
        action="store_true",
        default=False,
        help="Explicitly opt in to headless `claude -p` cross-family PR reviewer (never enabled silently).",
    )
    p_init.add_argument("--bootstrap-main", dest="bootstrap_main", action="store_true", help="If inside a git repo with unborn HEAD (0 commits), create an initial empty baseline commit.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing stamped files.")
    p_init.set_defaults(func=cmd_init)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_run_init_contention_scan",
    "cmd_init",
)
