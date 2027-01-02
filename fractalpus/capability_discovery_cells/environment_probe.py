"""Environment probing, binary discovery, repo signal detection, and organ activation."""

from __future__ import annotations

import importlib.util
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

HARNESS_SPECS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "binaries": ("antigravity", "ag"),
        "repo_markers": (".antigravity",),
        "home_markers": (".antigravity", ".gemini/antigravity"),
    },
    "codex": {
        "binaries": ("codex",),
        "repo_markers": (".codex",),
        "home_markers": (".codex",),
    },
    "claude-code": {
        "binaries": ("claude", "claude-code"),
        "repo_markers": (".claude", "CLAUDE.md"),
        "home_markers": (".claude",),
    },
    "cursor": {
        "binaries": ("cursor", "cursor-agent"),
        "repo_markers": (".cursor", ".cursorrules"),
        "home_markers": (".cursor",),
    },
    "windsurf": {
        "binaries": ("windsurf",),
        "repo_markers": (".windsurf", ".windsurfrules"),
        "home_markers": (".codeium/windsurf", ".windsurf"),
    },
    "gemini-cli": {
        "binaries": ("gemini", "gemini-cli"),
        "repo_markers": (".gemini", "GEMINI.md"),
        "home_markers": (".gemini",),
    },
    "opencode": {
        "binaries": ("opencode",),
        "repo_markers": (".opencode", "opencode.json"),
        "home_markers": (".opencode",),
    },
}

TOOLCHAIN_SPECS: dict[str, tuple[str, ...]] = {
    "git": ("git",),
    "gh": ("gh",),
    "python": ("python", "python3"),
    "pytest": ("pytest",),
    "cargo": ("cargo",),
    "node": ("node",),
    "npm": ("npm",),
    "uv": ("uv",),
    "docker": ("docker",),
    "rustc": ("rustc",),
}

PROBE_SECTION_JOIN_TIMEOUT_S = 15.0


def probe_worktree_gc_subsystem(
    repo_root: Path | None = None,
    *,
    find_spec: Callable[[str], Any] = importlib.util.find_spec,
    package_dir: Path | None = None,
) -> dict[str, Any]:
    """Probe wheel-safe availability of the packaged ``fractalpus.worktree_ops`` subsystem."""
    _ = repo_root
    spec = None
    try:
        spec = find_spec("fractalpus.worktree_ops")
    except (ImportError, ValueError, ModuleNotFoundError):
        spec = None
    base_dir = package_dir if package_dir is not None else Path(__file__).resolve().parent.parent
    sibling_exists = (base_dir / "worktree_ops.py").is_file()
    available = spec is not None or sibling_exists
    return {
        "available": available,
        "enabled": available,
        "host_supported": True,
        "reason": "module present" if available else "module not found",
        "module": "fractalpus.worktree_ops",
    }


def detect_repo_signals(
    repo_root: Path,
    *,
    facade: Any,
) -> dict[str, Any]:
    """Detect repository languages, CI workflows, and Fractalpus cartridge markers."""
    workflows_dir = repo_root / ".github" / "workflows"
    workflow_files: list[str] = []
    if workflows_dir.is_dir():
        workflow_files = sorted(
            p.name
            for p in workflows_dir.iterdir()
            if p.is_file() and p.suffix in {".yml", ".yaml"}
        )

    lang_flags = facade._scan_repo_languages(repo_root)
    is_python = lang_flags["python"]
    is_rust = lang_flags["rust"]
    is_node = lang_flags["node_ts"]
    is_go = lang_flags["go"]

    languages: list[str] = []
    if is_python:
        languages.append("python")
    if is_rust:
        languages.append("rust")
    if is_node:
        languages.append("node_ts")
    if is_go:
        languages.append("go")

    resolve_ops_dir = facade._resolve_ops_dir
    has_ops_config = (resolve_ops_dir(repo_root, filename="fractalpus.json") / "fractalpus.json").is_file()
    has_agents_md = (repo_root / "AGENTS.md").is_file()
    has_graveyard = (resolve_ops_dir(repo_root, filename="graveyard.jsonl") / "graveyard.jsonl").is_file()
    has_routing_ledger = (resolve_ops_dir(repo_root, filename="routing_ledger.jsonl") / "routing_ledger.jsonl").is_file()

    return {
        "languages": languages,
        "python": is_python,
        "rust": is_rust,
        "node_ts": is_node,
        "go": is_go,
        "github_actions": bool(workflow_files),
        "workflow_count": len(workflow_files),
        "workflow_files": workflow_files,
        "fractalpus_cartridge": has_ops_config and has_agents_md,
        "has_ops_config": has_ops_config,
        "has_agents_md": has_agents_md,
        "has_graveyard": has_graveyard,
        "has_routing_ledger": has_routing_ledger,
    }


def get_organ_activation_summary(
    repo_root: Path,
    *,
    include_subpackage_wiring: bool = True,
) -> dict[str, Any]:
    """Return a compact JSON-serializable summary of core organ runtime activation."""
    try:
        from fractalpus import organ_activation_audit  # type: ignore[import-not-found]
    except ImportError:
        return {
            "available": False,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": "organ_activation_audit module unavailable",
        }
    try:
        fast_ids: list[str] = []
        if not include_subpackage_wiring:
            fast_ids = [
                str(o["id"])
                for o in getattr(organ_activation_audit, "ORGANS_REGISTRY", ())
                if isinstance(o, dict) and o.get("id") and o.get("id") != "subpackage_wiring_coverage"
            ]
        if fast_ids:
            try:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=Path(repo_root),
                    include_downstream_init=False,
                    organ_ids=fast_ids,
                )
            except TypeError:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=Path(repo_root),
                    include_downstream_init=False,
                )
        else:
            report = organ_activation_audit.run_organ_activation_audit(
                repo_root=Path(repo_root),
                include_downstream_init=False,
            )
    except Exception as exc:  # noqa: BLE001
        return {
            "available": True,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(report, dict):
        return {
            "available": True,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": f"unexpected report type: {type(report).__name__}",
        }
    raw_summary = report.get("summary")
    summary = dict(raw_summary) if isinstance(raw_summary, dict) else {}
    raw_failing = report.get("failing_organs")
    failing_organs = (
        [str(oid) for oid in raw_failing if oid]
        if isinstance(raw_failing, list)
        else []
    )
    elapsed_ms = report.get("elapsed_ms")
    return {
        "available": True,
        "ok": bool(report.get("ok")) if report.get("ok") is not None else None,
        "summary": summary,
        "failing_organs": failing_organs,
        "elapsed_ms": elapsed_ms if isinstance(elapsed_ms, (int, float)) else None,
    }


def fast_which_available(candidates: set[str]) -> set[str]:
    """Return the subset of ``candidates`` found as executables on ``PATH``."""
    if not candidates:
        return set()
    is_windows = os.name == "nt"
    if is_windows:
        target_map: dict[str, set[str]] = {}
        for c in candidates:
            target_map.setdefault(c.lower(), set()).add(c)
        raw_pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        pathext_set = {ext.strip().lower() for ext in raw_pathext.split(os.pathsep) if ext.strip()}
    else:
        target_map = {c: {c} for c in candidates}
        pathext_set = set()

    found: set[str] = set()
    remaining_keys = set(target_map.keys())
    path_dirs = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if is_windows and "NoDefaultCurrentDirectoryInExePath" not in os.environ:
        path_dirs.insert(0, os.getcwd())
    seen_dirs: set[str] = set()

    for raw_dir in path_dirs:
        if not remaining_keys:
            break
        dir_key = raw_dir.lower() if is_windows else raw_dir
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        try:
            with os.scandir(raw_dir) as it:
                for entry in it:
                    name = entry.name
                    if is_windows:
                        low = name.lower()
                        matched_key: str | None = None
                        if low in remaining_keys:
                            matched_key = low
                        else:
                            dot_idx = low.rfind(".")
                            if dot_idx > 0 and low[dot_idx:] in pathext_set and low[:dot_idx] in remaining_keys:
                                matched_key = low[:dot_idx]
                        if matched_key is None:
                            continue
                        try:
                            if entry.is_file():
                                found.update(target_map[matched_key])
                                remaining_keys.discard(matched_key)
                                if not remaining_keys:
                                    return found
                        except OSError:
                            continue
                    elif name in remaining_keys:
                        try:
                            if entry.is_file() and os.access(entry.path, os.X_OK):
                                found.update(target_map[name])
                                remaining_keys.discard(name)
                                if not remaining_keys:
                                    return found
                        except OSError:
                            continue
        except OSError:
            continue
    return found


def discover_harness_binary_extra(name: str) -> str | None:
    """Discover harness binaries outside PATH using peer_reviewer rules."""
    if name == "codex":
        env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
        if env_p and Path(env_p).is_file():
            return Path(env_p).stem if os.name == "nt" else Path(env_p).name
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            codex_bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
            if codex_bin_dir.is_dir():
                try:
                    for p in codex_bin_dir.glob("*/codex.exe"):
                        if p.is_file():
                            return "codex"
                except OSError:
                    pass
    elif name == "claude-code":
        env_p = os.environ.get("CLAUDE_CLI_PATH", "").strip()
        if env_p and Path(env_p).is_file():
            return Path(env_p).stem if os.name == "nt" else Path(env_p).name
    return None


def probe_environment(
    repo_root: Path,
    *,
    probe_bin: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_organ_activation: bool = True,
    include_subpackage_wiring: bool = True,
    facade: Any,
) -> dict[str, Any]:
    """Probe available agent harnesses, developer toolchains, and repo signals.

    Never reads secrets/credentials and never emits absolute machine or home paths.
    """
    t_total = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()

    harness_specs = facade._HARNESS_SPECS
    toolchain_specs = facade._TOOLCHAIN_SPECS
    join_timeout = facade._PROBE_SECTION_JOIN_TIMEOUT_S

    section_elapsed_ms: dict[str, float] = {
        "harnesses": 0.0,
        "toolchains": 0.0,
        "repo_signals": 0.0,
        "repo_config_version": 0.0,
        "subsystems": 0.0,
        "organ_activation": 0.0,
    }
    section_results: dict[str, Any] = {}
    threads: list[tuple[str, threading.Thread]] = []

    def _run_section(name: str, fn: Callable[[], Any]) -> None:
        t0 = time.perf_counter()
        try:
            section_results[name] = fn()
        except Exception as exc:  # noqa: BLE001
            if name == "organ_activation":
                section_results[name] = {
                    "available": True,
                    "ok": None,
                    "summary": {},
                    "failing_organs": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
            else:
                section_results[name] = {"__error__": exc}
        finally:
            section_elapsed_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)

    def _start_section(name: str, fn: Callable[[], Any]) -> None:
        t = threading.Thread(
            target=_run_section,
            args=(name, fn),
            name=f"probe_{name}",
            daemon=True,
        )
        t.start()
        threads.append((name, t))

    _start_section("repo_signals", lambda: facade._detect_repo_signals(root))
    _start_section("repo_config_version", lambda: facade.resolve_repo_config_version(root))
    _start_section("subsystems", lambda: {"worktree_gc": facade.probe_worktree_gc_subsystem(root)})
    if include_organ_activation:
        _start_section(
            "organ_activation",
            lambda: facade.get_organ_activation_summary(
                root,
                include_subpackage_wiring=include_subpackage_wiring,
            ),
        )

    bin_cache: dict[str, str | None] = {}
    fast_found: set[str] | None = None
    if probe_bin is shutil.which:
        all_candidates: set[str] = set()
        for spec in harness_specs.values():
            all_candidates.update(spec["binaries"])
        for candidates in toolchain_specs.values():
            all_candidates.update(candidates)
        fast_found = facade._fast_which_available(all_candidates)

    def _probe_bin_cached(candidate: str) -> bool:
        if fast_found is not None:
            return candidate in fast_found
        if candidate not in bin_cache:
            bin_cache[candidate] = probe_bin(candidate)
        return bool(bin_cache[candidate])

    t_harnesses = time.perf_counter()
    harnesses: dict[str, dict[str, Any]] = {}
    for name, spec in harness_specs.items():
        found_bin: str | None = None
        for candidate in spec["binaries"]:
            if _probe_bin_cached(candidate):
                found_bin = candidate
                break
        if found_bin is None and probe_bin is shutil.which:
            found_bin = facade._discover_harness_binary_extra(name)
        repo_markers = [m for m in spec["repo_markers"] if (root / m).exists()]
        home_markers = [m for m in spec["home_markers"] if (home / m).exists()]
        detected = bool(found_bin or repo_markers or home_markers)
        harnesses[name] = {
            "detected": detected,
            "binary_available": found_bin is not None,
            "binary_name": found_bin,
            "repo_markers": sorted(repo_markers),
            "home_markers_present": sorted(home_markers),
        }
    section_elapsed_ms["harnesses"] = round((time.perf_counter() - t_harnesses) * 1000.0, 2)

    t_toolchains = time.perf_counter()
    toolchains: dict[str, dict[str, Any]] = {}
    for name, candidates in toolchain_specs.items():
        found_bin = None
        for candidate in candidates:
            if _probe_bin_cached(candidate):
                found_bin = candidate
                break
        toolchains[name] = {
            "available": found_bin is not None,
            "binary_name": found_bin,
        }
    section_elapsed_ms["toolchains"] = round((time.perf_counter() - t_toolchains) * 1000.0, 2)

    deadline = time.perf_counter() + join_timeout
    for name, t in threads:
        remaining = max(0.0, deadline - time.perf_counter())
        t.join(timeout=remaining)
        if t.is_alive():
            if name == "organ_activation":
                section_results[name] = {
                    "available": True,
                    "ok": None,
                    "summary": {},
                    "failing_organs": [],
                    "error": f"timed out after {join_timeout:.1f}s",
                }
            elif name == "repo_config_version":
                section_results[name] = {
                    "schema_version": "",
                    "lock_version": "",
                    "lock_schema_version": "",
                }
            elif name == "subsystems":
                section_results[name] = {}
            elif name == "repo_signals":
                section_results[name] = {
                    "languages": [],
                    "python": False,
                    "rust": False,
                    "node_ts": False,
                    "go": False,
                    "github_actions": False,
                    "workflow_count": 0,
                    "workflow_files": [],
                    "fractalpus_cartridge": False,
                    "has_ops_config": False,
                    "has_agents_md": False,
                    "has_graveyard": False,
                    "has_routing_ledger": False,
                }
            section_elapsed_ms[name] = round(
                max(section_elapsed_ms.get(name, 0.0), join_timeout * 1000.0),
                2,
            )

    for key in ("repo_signals", "repo_config_version", "subsystems"):
        val = section_results.get(key)
        if isinstance(val, dict) and "__error__" in val:
            raise val["__error__"]

    repo_signals = section_results["repo_signals"]
    repo_config_version = section_results["repo_config_version"]
    subsystems = section_results["subsystems"]
    detected_harnesses = sorted(k for k, v in harnesses.items() if v["detected"])
    available_toolchains = sorted(k for k, v in toolchains.items() if v["available"])

    organ_activation = (
        section_results["organ_activation"]
        if include_organ_activation
        else {"available": True, "skipped": True, "reason": "fast_mode"}
    )
    elapsed_ms = round((time.perf_counter() - t_total) * 1000.0, 2)

    return {
        "schema_version": "1.0",
        "elapsed_ms": elapsed_ms,
        "section_elapsed_ms": section_elapsed_ms,
        "repo_name": root.name,
        "repo_config_version": repo_config_version,
        "harnesses": harnesses,
        "detected_harnesses": detected_harnesses,
        "toolchains": toolchains,
        "available_toolchains": available_toolchains,
        "repo_signals": repo_signals,
        "subsystems": subsystems,
        "organ_activation": organ_activation,
    }
