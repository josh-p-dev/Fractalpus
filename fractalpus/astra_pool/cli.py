"""Standalone Astra pool CLI and adapter for Fractalpus bus launch manifests."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence

from fractalpus._paths import load_plugin_script
from fractalpus.astra_pool.dispatcher import (
    AstraMissionSpec,
    audit_pr_worktree,
    run_astra_pool,
    validate_disjoint_missions,
    validate_output_path,
)
from fractalpus.smartscripts.dag import resolve_adaptive_concurrency


_READ_ONLY_MODES = frozenset({"audit", "review"})


def _resolve_manifest_path(manifest_path: str | Path, repo_root: str | Path | None) -> Path:
    raw = Path(manifest_path)
    if raw.is_absolute():
        return raw.resolve()
    if raw.is_file():
        return raw.resolve()
    if repo_root is not None:
        return (Path(repo_root) / raw).resolve()
    return raw.resolve()


def _resolve_mission_mode(entry: dict[str, Any], valid_modes: Sequence[str]) -> str:
    raw_mode = entry.get("mode")
    read_only = entry.get("read_only")
    if read_only is not None and not isinstance(read_only, bool):
        raise ValueError(f"{entry.get('slot')!r}: read_only must be a boolean")
    if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
        return "audit" if read_only else "challenger"
    if not isinstance(raw_mode, str):
        raise ValueError(f"Unsupported Astra mission mode: {raw_mode!r}")
    mode = raw_mode.strip().lower()
    if mode not in valid_modes:
        raise ValueError(f"Unsupported Astra mission mode: {raw_mode!r}")
    if read_only is True and mode not in _READ_ONLY_MODES:
        raise ValueError(
            f"{entry.get('slot')!r}: read_only=True is incompatible with writable mode {mode!r}"
        )
    return mode


def _parse_depends_on(entry: dict[str, Any]) -> list[str]:
    raw_deps = entry.get("depends_on")
    if raw_deps is None:
        return []
    if not isinstance(raw_deps, (list, tuple)):
        raise ValueError(f"{entry.get('slot')!r}: depends_on must be a list of slot names")
    return list(raw_deps)


def _prompt(entry: dict[str, Any], root: Path, manifest_dir: Path) -> str:
    brief = entry.get("brief_file")
    if brief:
        for directory in (root, manifest_dir):
            path = directory / brief
            if path.is_file():
                return path.read_text(encoding="utf-8-sig")
    return entry.get("brief_markdown") or entry.get("prompt") or entry.get("title") or ""


def dispatch_bus_manifest_to_astra(
    manifest_path: str | Path, *, repo_root: str | Path | None = None,
    dry_run: bool = False, effort: str = "high", slot: str = "", wave_id: str = "",
    max_concurrency: int | None = None,
) -> dict[str, Any]:
    """Translate selected bus lanes and validate all ownership before dispatch."""
    path = _resolve_manifest_path(manifest_path, repo_root)
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = data.get("conversations", data.get("missions")) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Expected a conversations or missions array")
    if repo_root is not None:
        root = Path(repo_root).resolve()
    else:
        manifest_root = data.get("repo_root")
        if isinstance(manifest_root, str) and manifest_root.strip():
            candidate = Path(manifest_root.strip())
            root = (candidate if candidate.is_absolute() else (path.parent / candidate)).resolve()
        else:
            root = Path.cwd().resolve()
    if wave_id:
        effective_wave_id = wave_id
    else:
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        raw_wave = data.get("wave_id") or data.get("wave") or metadata.get("wave_id") or ""
        effective_wave_id = str(raw_wave).strip()
    portable = load_plugin_script("invoke_astra_portable")
    specs = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Expected an object for each mission")
        if slot and entry.get("slot") != slot:
            continue
        mode = _resolve_mission_mode(entry, portable.VALID_MODES)
        raw_cwd = entry.get("cwd") or entry.get("worktree_path") or "."
        cwd_path = Path(raw_cwd)
        resolved_cwd = cwd_path.resolve() if cwd_path.is_absolute() else (root / cwd_path).resolve()
        specs.append(AstraMissionSpec(
            slot=entry.get("slot"), mode=mode,
            cwd=resolved_cwd,
            owned_globs=entry.get("owned_globs") or [],
            prompt=_prompt(entry, root, path.parent), effort=entry.get("effort") or effort,
            timeout_s=entry.get("timeout_s", 480), output_path=entry.get("output_path"),
            model=entry.get("model") or portable.DEFAULT_MODEL,
            depends_on=_parse_depends_on(entry),
        ))
    if slot and not specs:
        raise ValueError(f"No mission for slot {slot!r}")
    validate_disjoint_missions(specs)
    for spec in specs:
        validate_output_path(spec, root)
    return run_astra_pool(
        specs, repo_root=root, dry_run=dry_run, max_concurrency=max_concurrency,
        wave_id=effective_wave_id,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fractalpus.astra_pool.cli")
    parser.add_argument("--json", action="store_true")
    actions = parser.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status", help="Show Codex availability and local capacity")
    audit = actions.add_parser("audit-pr", help="Audit a worktree's branch diff read-only")
    audit.add_argument("--cwd", type=Path, default=Path.cwd())
    audit.add_argument("--base", default="origin/main")
    audit.add_argument("--model")
    audit.add_argument("--timeout-s", type=int, default=480)
    audit.add_argument("--source-pr", default="#0")
    audit.add_argument("--no-compile-scars", dest="compile_scars", action="store_false")
    run = actions.add_parser("run", help="Dispatch a bus or pool manifest")
    run.add_argument("--manifest", dest="manifest_path", type=Path, required=True)
    run.add_argument("--repo-root", type=Path)
    run.add_argument("--slot", default="")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--max-concurrency", type=int)
    for action in (audit, run):
        action.add_argument("--effort", default="high")
        action.add_argument("--wave-id", default="")
    for action in (status, audit, run):
        action.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return parser


def _status() -> dict[str, Any]:
    portable = load_plugin_script("invoke_astra_portable")
    try:
        exe = str(portable.discover_codex_exe())
    except FileNotFoundError:
        exe = None
    return dict(ok=True, codex_available=bool(exe), codex_exe=exe, **resolve_adaptive_concurrency())


def main(argv: Sequence[str] | None = None) -> int:
    args = vars(build_parser().parse_args(argv))
    action = args.pop("action")
    as_json = args.pop("json")
    try:
        if action == "audit-pr":
            report = audit_pr_worktree(**args)
        elif action == "run":
            report = dispatch_bus_manifest_to_astra(**args)
        else:
            report = _status()
    except (OSError, ValueError, TypeError) as exc:
        report = {"ok": False, "error": str(exc)}
    print(json.dumps(report, indent=None if as_json else 2))
    passed = report["ok"] and (action != "audit-pr" or report.get("verdict") == "PASS")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
