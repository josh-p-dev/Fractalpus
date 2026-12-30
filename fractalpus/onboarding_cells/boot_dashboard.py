"""Pure-stdlib, <10ms One-Screen Plain-English Boot Dashboard.

Shared by both ``fractalpus status`` and ``hooks/session_start.py``.
Zero top-level ``fractalpus.*`` imports, zero network calls, zero subprocesses —
safe under ``python -I -S -B``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _count_nonempty_lines(path: Path, *, max_bytes: int = 32768) -> int:
    """Fast bounded count of non-empty lines in a JSONL file (<2ms)."""
    try:
        st = path.stat()
    except OSError:
        return 0
    if st.st_size <= 0:
        return 0
    try:
        with path.open("rb") as fh:
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
                raw = fh.read().decode("utf-8", errors="ignore")
                nl = raw.find("\n")
                raw = raw[nl + 1 :] if nl != -1 else ""
            else:
                raw = fh.read().decode("utf-8-sig", errors="ignore")
    except OSError:
        return 0
    return sum(1 for ln in raw.splitlines() if ln.strip())


def _count_epistemic_memory(ops_dir: Path) -> int:
    mem_dir = ops_dir / "epistemic_memory"
    if not mem_dir.is_dir():
        return 0
    total = 0
    try:
        for child in mem_dir.iterdir():
            if child.is_file() and child.suffix.lower() == ".jsonl":
                total += _count_nonempty_lines(child)
            elif child.is_file() and child.suffix.lower() == ".json":
                total += 1
    except OSError:
        return total
    return total


def _default_user_config_path() -> Path:
    return Path.home() / ".fractalpus" / "config.json"


def collect_boot_dashboard_state(
    repo_root: str | Path,
    *,
    cfg: Mapping[str, Any] | None = None,
    user_config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect plain-English ON/OFF capability state & 1-command fixes (<10ms)."""
    root = Path(repo_root).expanduser().resolve()
    ops_dir = root / ".ops"
    eff_cfg: Mapping[str, Any] = (
        cfg if isinstance(cfg, Mapping) else _read_json_dict(ops_dir / "fractalpus.json")
    )
    u_path = Path(user_config_path).expanduser() if user_config_path is not None else _default_user_config_path()
    u_cfg = _read_json_dict(u_path)

    profile = str(eff_cfg.get("autonomy_profile") or "balanced").strip() or "balanced"

    # 1. Native Hooks
    nh_sec = eff_cfg.get("native_hooks") if isinstance(eff_cfg.get("native_hooks"), Mapping) else {}
    hooks_sec = eff_cfg.get("hooks") if isinstance(eff_cfg.get("hooks"), Mapping) else {}
    native_hooks_on = bool(
        nh_sec.get("enabled") is True
        or hooks_sec.get("native_enabled") is True
        or (root / ".codex" / "hooks.json").is_file()
    )

    # 2. SmartScripts (worktree sharing or active adhoc guard)
    ss_sec = eff_cfg.get("smartscripts") if isinstance(eff_cfg.get("smartscripts"), Mapping) else {}
    ws_sec = ss_sec.get("worktree_sharing") if isinstance(ss_sec.get("worktree_sharing"), Mapping) else {}
    adhoc_sec = eff_cfg.get("adhoc_interceptor") if isinstance(eff_cfg.get("adhoc_interceptor"), Mapping) else {}
    ss_adhoc = ss_sec.get("adhoc_interceptor") if isinstance(ss_sec.get("adhoc_interceptor"), Mapping) else {}
    adhoc_mode = str(adhoc_sec.get("mode") or ss_adhoc.get("mode") or "off").strip().lower()
    smartscripts_on = bool(ws_sec.get("enabled") is True or adhoc_mode in {"advisory", "enforce"})

    # 3. Auto-Upgrade (repo .ops/fractalpus.json overrides user ~/.fractalpus/config.json)
    au_repo = eff_cfg.get("auto_upgrade") if isinstance(eff_cfg.get("auto_upgrade"), Mapping) else {}
    au_user = u_cfg.get("auto_upgrade") if isinstance(u_cfg.get("auto_upgrade"), Mapping) else {}
    if isinstance(au_repo.get("enabled"), bool):
        auto_upgrade_on = bool(au_repo["enabled"])
    else:
        auto_upgrade_on = bool(au_user.get("enabled") is True)

    # 4. Ghost Hands
    gh_sec = eff_cfg.get("ghost_hands") if isinstance(eff_cfg.get("ghost_hands"), Mapping) else {}
    gh_sec = eff_cfg.get("ghost_hands") if isinstance(eff_cfg.get("ghost_hands"), Mapping) else {}
    ghost_hands_on = bool(gh_sec.get("enabled") is True or gh_sec.get("enabled") is True)

    # 5. Autopilot
    ap_sec = eff_cfg.get("autopilot") if isinstance(eff_cfg.get("autopilot"), Mapping) else {}
    autopilot_on = bool(ap_sec.get("enabled") is True)

    # 6. Memory (graveyard + reopen-radar + epistemic_memory)
    graveyard_count = _count_nonempty_lines(ops_dir / "graveyard.jsonl")
    reopen_count = _count_nonempty_lines(ops_dir / "reopen_radar.jsonl")
    epistemic_count = _count_epistemic_memory(ops_dir)
    memory_total = graveyard_count + reopen_count + epistemic_count
    memory_on = memory_total > 0

    checks: list[tuple[str, bool, str]] = [
        ("Native Hooks", native_hooks_on, "fractalpus upgrade"),
        ("SmartScripts", smartscripts_on, "fractalpus init --autonomy balanced"),
        ("Auto-Upgrade", auto_upgrade_on, "fractalpus upgrade --auto-upgrade"),
        ("Ghost Hands", ghost_hands_on, "fractalpus init --ghost-hands"),
        ("Autopilot", autopilot_on, "fractalpus autopilot start --background"),
        ("Memory", memory_on, "fractalpus reopen-radar status"),
    ]

    active = [name for name, is_on, _fix in checks if is_on]
    dormant = [{"name": name, "fix": fix} for name, is_on, fix in checks if not is_on]

    on_text = ", ".join(active) if active else "(none yet)"
    off_text = ", ".join(item["name"] for item in dormant) if dormant else "(none — all core features active)"
    if dormant:
        fix_parts = [f"{item['name']}: `{item['fix']}`" for item in dormant[:3]]
        if len(dormant) > 3:
            fix_parts.append(f"+{len(dormant) - 3} more (`fractalpus status`)")
        fix_text = " | ".join(fix_parts)
    else:
        fix_text = "(none needed)"

    summary_note = (
        "All core features are active and ready."
        if not dormant
        else f"{len(dormant)} dormant feature(s) can be turned on in one command."
    )
    lines = [
        f"Fractalpus Health Strip (profile: {profile})",
        f"  ON      : {on_text}",
        f"  OFF     : {off_text}",
        f"  Fix     : {fix_text}",
        f"  Summary : {len(active)}/{len(checks)} active | {summary_note}",
    ]

    return {
        "profile": profile,
        "active": active,
        "dormant": dormant,
        "active_count": len(active),
        "total_count": len(checks),
        "memory_counts": {
            "graveyard": graveyard_count,
            "reopen_radar": reopen_count,
            "epistemic_memory": epistemic_count,
            "total": memory_total,
        },
        "lines": lines,
    }


def render_boot_dashboard(
    repo_root: str | Path,
    *,
    cfg: Mapping[str, Any] | None = None,
    user_config_path: str | Path | None = None,
) -> str:
    """Render the crisp 5-line plain-English health strip."""
    state = collect_boot_dashboard_state(
        repo_root,
        cfg=cfg,
        user_config_path=user_config_path,
    )
    return "\n".join(state["lines"])


__all__ = [
    "collect_boot_dashboard_state",
    "render_boot_dashboard",
]
