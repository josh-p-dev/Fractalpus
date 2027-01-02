"""Primitive gap analysis and cross-harness managed bridge exporter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

PRIORITY_ORDER = {"p0": 0, "p1": 1, "p2": 2}

_EXTRA_BRIDGE_ALIASES: dict[str, str] = {
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "windsurf": "windsurf",
}

_DEFAULT_BRIDGE_TARGETS: tuple[str, ...] = (
    "codex",
    "claude",
    "gemini",
    "cursor",
    "windsurf",
    "generic",
)


def _resolve_bridge_target(root: Path, harness: str, facade: Any) -> tuple[Path, str]:
    if harness == "gemini":
        return root / "GEMINI.md", "# GEMINI.md (Fractalpus Bridge)"
    if harness == "windsurf":
        return root / ".windsurfrules", "# Windsurf Rules (Fractalpus Bridge)"
    return facade._bridge_target(root, harness)


def _resolve_requested_targets(
    root: Path,
    harnesses: list[str] | None,
    facade: Any,
) -> list[str]:
    if harnesses is None:
        base = list(facade._resolve_requested_harnesses(root, None))
        if set(base) == {"codex", "claude", "cursor", "generic"}:
            return list(_DEFAULT_BRIDGE_TARGETS)
        probe = facade.probe_environment(root)
        detected = probe.get("detected_harnesses") or []
        for name in detected:
            mapped = _EXTRA_BRIDGE_ALIASES.get(str(name).strip().lower())
            if mapped and mapped not in base:
                if "generic" in base:
                    base.insert(base.index("generic"), mapped)
                else:
                    base.append(mapped)
        return base

    resolved: list[str] = []
    for raw in harnesses:
        key = str(raw).strip().lower()
        extra = _EXTRA_BRIDGE_ALIASES.get(key)
        if extra:
            if extra not in resolved:
                resolved.append(extra)
            continue
        for item in facade._resolve_requested_harnesses(root, [raw]):
            if item not in resolved:
                resolved.append(item)
    return resolved or ["generic"]


def analyze_primitive_gaps(
    repo_root: Path,
    env_probe: dict[str, Any] | None = None,
    *,
    facade: Any,
) -> list[dict[str, Any]]:
    """Identify missing or under-utilized Fractalpus primitives in ``repo_root``."""
    root = Path(repo_root).expanduser().resolve()
    probe = env_probe if isinstance(env_probe, dict) else facade.probe_environment(root)
    signals = (
        probe.get("repo_signals")
        if isinstance(probe.get("repo_signals"), dict)
        else facade._detect_repo_signals(root)
    )
    cfg = facade._read_effective_ops_config(root)
    read_text = facade._read_text_with_bom_detection
    agents_text = ""
    agents_path = root / "AGENTS.md"
    if agents_path.is_file():
        try:
            agents_text = read_text(agents_path).lower()
        except OSError:
            agents_text = ""
    workflow_files = list(signals.get("workflow_files") or [])
    wf_blob = facade._workflow_text_blob(root, workflow_files)
    resolve_ops_dir = facade._resolve_ops_dir
    priority_order = facade._PRIORITY_ORDER
    bridge_start = facade.BRIDGE_START

    gaps: list[dict[str, Any]] = []

    def _add(
        priority: str,
        primitive: str,
        status: str,
        rationale: str,
        evidence: str,
        recommended_command: str,
    ) -> None:
        gaps.append(
            {
                "priority": priority,
                "primitive": primitive,
                "status": status,
                "rationale": rationale,
                "evidence": evidence,
                "recommended_command": recommended_command,
            }
        )

    # 1. oss_shield
    if "oss-shield" in wf_blob or "oss_shield" in wf_blob:
        _add(
            "p2",
            "oss_shield",
            "configured",
            "OSS leakage shield is wired in GitHub Actions workflows.",
            "workflow references oss-shield",
            "fractalpus oss-shield",
        )
    else:
        _add(
            "p0",
            "oss_shield",
            "missing",
            "No CI workflow runs OSS leakage shield checks against secrets or local paths.",
            "not found in .github/workflows/",
            "fractalpus oss-shield",
        )

    # 2. symbol_guard
    if "symbol_guard" in wf_blob or "symbol_guard" in agents_text or (cfg.get("symbol_guard") or {}).get("enabled"):
        _add(
            "p2",
            "symbol_guard",
            "configured",
            "symbol_guard is referenced in repo configuration or workflows.",
            "configured in AGENTS.md/.ops/fractalpus.json/workflows",
            "fractalpus doctor",
        )
    else:
        _add(
            "p1",
            "symbol_guard",
            "under_utilized",
            "No symbol_guard reference found to guard public API signatures across PRs.",
            "not referenced in .ops/fractalpus.json or AGENTS.md",
            "fractalpus doctor",
        )

    # 3. worktree_gc (implemented in fractalpus/worktree_ops.py)
    wt_gc_ops = resolve_ops_dir(root, filename="worktree_gc.json")
    if "worktree" in wf_blob or (wt_gc_ops / "worktree_gc.json").is_file():
        _add(
            "p2",
            "worktree_gc",
            "configured",
            "Worktree garbage collection (fractalpus/worktree_ops.py) is active or configured.",
            "worktree gc configuration present",
            "fractalpus worktree gc --dry-run",
        )
    else:
        _add(
            "p2",
            "worktree_gc",
            "under_utilized",
            "Run periodic worktree garbage collection (fractalpus/worktree_ops.py) to prevent stale checkout buildup.",
            "no worktree gc marker found",
            "fractalpus worktree gc --dry-run",
        )

    # 4. merge_train
    mt_cfg = cfg.get("merge_train") if isinstance(cfg.get("merge_train"), dict) else {}
    if mt_cfg.get("enabled") is True:
        _add(
            "p2",
            "merge_train",
            "configured",
            "Merge train is enabled in .ops/fractalpus.json.",
            "merge_train.enabled=true",
            "fractalpus ship --help",
        )
    else:
        _add(
            "p1",
            "merge_train",
            "missing",
            "Merge train is not enabled in .ops/fractalpus.json for serialized PR verification.",
            "merge_train.enabled not true",
            "fractalpus init --repo .",
        )

    # 5. eval_firewall
    if "eval_firewall" in wf_blob or (cfg.get("eval_firewall") or {}).get("enabled"):
        _add(
            "p2",
            "eval_firewall",
            "configured",
            "Eval firewall is enabled for automated regression gating.",
            "eval_firewall configured",
            "fractalpus ci-local",
        )
    else:
        _add(
            "p1",
            "eval_firewall",
            "under_utilized",
            "Eval firewall is not explicitly configured in repo config or CI.",
            "not found in .ops/fractalpus.json or workflows",
            "fractalpus ci-local",
        )

    # 6. budget_ledger
    budget_ops = resolve_ops_dir(root, filename="budget_ledger.jsonl")
    if (budget_ops / "budget_ledger.jsonl").is_file() or (cfg.get("budget_ledger") or {}).get("enabled"):
        _add(
            "p2",
            "budget_ledger",
            "configured",
            "BudgetLedger telemetry is active in .ops/.",
            ".ops/budget_ledger.jsonl or config present",
            "fractalpus metrics",
        )
    else:
        _add(
            "p2",
            "budget_ledger",
            "under_utilized",
            "No BudgetLedger file detected for cross-wave cost and token tracking.",
            ".ops/budget_ledger.jsonl absent",
            "fractalpus metrics",
        )

    # 7. polyglot_onboard
    languages = list(signals.get("languages") or [])
    if len(languages) > 1 and not signals.get("has_ops_config"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            f"Multi-language repo ({', '.join(languages)}) lacks .ops/fractalpus.json cartridge.",
            f"languages={','.join(languages)}",
            "fractalpus onboard --repo .",
        )
    elif not signals.get("fractalpus_cartridge"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            "Repository is missing core Fractalpus cartridge files (.ops/fractalpus.json and/or AGENTS.md).",
            f"has_ops_config={signals.get('has_ops_config')}, has_agents_md={signals.get('has_agents_md')}",
            "fractalpus onboard --repo .",
        )

    # 8. cross_harness_bridges
    bridge_files = [
        p
        for p in (
            root / ".codex" / "instructions.md",
            root / "CLAUDE.md",
            root / "GEMINI.md",
            root / ".cursor" / "rules" / "fractalpus.mdc",
            root / ".windsurfrules",
        )
        if p.is_file() and bridge_start in read_text(p)
    ]
    if bridge_files:
        _add(
            "p2",
            "cross_harness_bridges",
            "configured",
            f"{len(bridge_files)} managed cross-harness bridge(s) present.",
            ", ".join(p.relative_to(root).as_posix() for p in bridge_files),
            "fractalpus discover --export-bridges --check",
        )
    else:
        _add(
            "p1",
            "cross_harness_bridges",
            "missing",
            "No managed cross-harness bridges found for Codex, Claude Code, Gemini CLI, Cursor, or Windsurf.",
            "no FRACTALPUS:BRIDGE markers in repo",
            "fractalpus discover --export-bridges",
        )

    # 9. gh_visual_qa (Ghost Hands)
    gh_ops = resolve_ops_dir(root, filename="ghost_hands.json")
    gh_cfg = cfg.get("ghost_hands") or {}
    if gh_cfg.get("enabled") or (gh_ops / "ghost_hands.json").is_file():
        _add(
            "p2",
            "gh_visual_qa",
            "configured",
            "Ghost Hands visual QA is configured for desktop/window verification.",
            "ghost_hands config present",
            "fractalpus hands status",
        )
    else:
        _add(
            "p2",
            "gh_visual_qa",
            "under_utilized",
            "Ghost Hands visual QA is not configured (optional unless verifying desktop/GUI apps).",
            "no ghost_hands config in .ops/fractalpus.json",
            "fractalpus hands status",
        )

    gaps.sort(key=lambda item: (priority_order.get(item["priority"], 99), item["primitive"]))
    return gaps


def export_harness_bridges(
    repo_root: Path,
    harnesses: list[str] | None = None,
    *,
    dry_run: bool = False,
    check: bool = False,
    facade: Any,
) -> dict[str, Any]:
    """Generate, preview, or drift-check managed cross-harness bridges."""
    root = Path(repo_root).expanduser().resolve()
    targets = _resolve_requested_targets(root, harnesses, facade)
    read_text = facade._read_text_with_bom_detection

    actions: list[dict[str, Any]] = []
    up_to_date: list[str] = []
    drifted: list[str] = []
    missing: list[str] = []
    generic_ok = True

    for h in targets:
        if h == "generic":
            agents_path = root / "AGENTS.md"
            present = agents_path.is_file()
            generic_ok = present
            rel = "AGENTS.md"
            if present:
                up_to_date.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "up_to_date"})
            else:
                missing.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "missing"})
            continue

        target_path, header = _resolve_bridge_target(root, h, facade)
        rel = target_path.relative_to(root).as_posix()
        existed = target_path.is_file()
        existing_text = read_text(target_path) if existed else ""
        desired_text = facade._merge_managed_block(existing_text, header=header)
        existing_norm = existing_text.replace("\r\n", "\n")
        desired_norm = desired_text.replace("\r\n", "\n")

        if not existed:
            missing.append(rel)
            status = "create"
        elif existing_norm != desired_norm:
            drifted.append(rel)
            status = "update"
        else:
            up_to_date.append(rel)
            status = "up_to_date"

        if status != "up_to_date" and not dry_run and not check:
            facade._atomic_write_text(target_path, desired_norm)
            actions.append({"harness": h, "path": rel, "status": f"written:{status}"})
        else:
            actions.append({"harness": h, "path": rel, "status": status})

    if check:
        has_drift = bool(missing or drifted)
        return {
            "ok": not has_drift,
            "exit_code": 2 if has_drift else 0,
            "mode": "check",
            "harnesses": targets,
            "generic_ok": generic_ok,
            "up_to_date": up_to_date,
            "drifted": drifted,
            "missing": missing,
            "actions": actions,
        }

    return {
        "ok": True,
        "exit_code": 0,
        "mode": "dry_run" if dry_run else "write",
        "harnesses": targets,
        "generic_ok": generic_ok,
        "up_to_date": up_to_date,
        "drifted": drifted,
        "missing": missing,
        "actions": actions,
    }
