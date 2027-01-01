"""Constants, timeouts, role/level classifiers, and brief-text helpers for bus launch."""
from __future__ import annotations

import copy
import os
import pathlib
import re
import sys
import threading
from typing import Any

_PUSH_CLOSEOUT_MARKER = "## Closeout Protocol (PUSH — NEVER POLL)"
_READ_ONLY_SCOUT_ROLES = frozenset(
    {"researcher", "verifier", "skeptic", "taste_critic"}
)
_COORDINATOR_LEVELS = frozenset({"l0", "l1"})
_COORDINATOR_ROLES = frozenset({"coordinator", "chief_of_staff", "cos", "l0", "l1"})
_WORKTREE_POOL_META_KEYS = (
    "selected_volume",
    "spilled_over",
    "worktree_root",
    "worktree_path",
    "shared_cargo_target_dir",
    "blood_cache_dir",
    "blood_db_path",
    "env_vars",
    "reused_pool",
    "saved_ms",
)
_ROUTE_LOCK = threading.Lock()
_DEFAULT_PRE_DISPATCH_TIMEOUT_S = 12.0
_DEFAULT_HANDOFF_TIMEOUT_S = 45.0
_DEFAULT_BATCH_LAUNCH_TIMEOUT_S = 120.0
_DEFAULT_PREFLIGHT_CONES_TIMEOUT_S = 15.0
_PREFLIGHT_CONE_EXCLUDED_DIRS = frozenset(
    {
        ".ops",
        ".worktrees",
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        "dist",
        "build",
    }
)
_L0_LEVEL_TOKENS = frozenset({"l0", "0", "level0", "level-0", "level_0"})


def _is_coordinator_lane(level: str, role: str) -> bool:
    """Return True when the lane is an L0/L1 coordinator rather than an L2/L3 coder."""
    return (
        str(level or "").strip().lower() in _COORDINATOR_LEVELS
        or str(role or "").strip().lower() in _COORDINATOR_ROLES
    )


def _discover_dynamic_roles(repo_root: pathlib.Path | None = None) -> frozenset[str]:
    """Derive allowed roles dynamically from repo-local and plugin role directories."""
    roles: set[str] = set()
    plugin_root = pathlib.Path(__file__).resolve().parents[2]
    try:
        from fractalpus.roles.registry import discover_roles

        discovered = discover_roles(repo_root=repo_root, plugin_root=plugin_root)
        for rid in discovered:
            clean = str(rid or "").strip().lower()
            if clean and clean.replace("_", "").replace("-", "").isalnum():
                roles.add(clean)
    except (ImportError, OSError, ValueError):
        # Best-effort fallback to direct directory scan below.
        roles.update()
    search_roots: list[pathlib.Path] = []
    if repo_root is not None:
        search_roots.append(pathlib.Path(repo_root))
    search_roots.append(plugin_root)
    for root in search_roots:
        for rel in (
            pathlib.Path(".ops") / "roles",
            pathlib.Path(".fractalpus") / "roles",
            pathlib.Path(".ops") / "pcp" / "roles",
            pathlib.Path("pcp") / "roles",
        ):
            roles_dir = root / rel
            if not roles_dir.is_dir():
                continue
            for md_path in sorted(roles_dir.glob("*.md")):
                stem = md_path.stem.strip().lower()
                if stem and stem.replace("_", "").replace("-", "").isalnum():
                    roles.add(stem)
    return frozenset(roles)


def _resolve_preflight_cones_timeout_s(override: float | None = None) -> float:
    """Resolve the fail-open timeout budget for ``_run_preflight_architect_cones``."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_PREFLIGHT_CONES_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S


def _filter_preflight_cone_globs(
    globs: list[str] | tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Filter out excluded noise dirs and bare/overbroad recursive ``/**`` globs.

    Returns ``(kept, pruned)``.
    """
    kept: list[str] = []
    pruned: list[str] = []
    for raw in globs or ():
        orig = str(raw or "").strip()
        if not orig:
            continue
        norm = orig.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.lstrip("/")
        if not norm:
            pruned.append(orig)
            continue
        parts = [p for p in norm.split("/") if p]
        lower_parts = {p.lower() for p in parts}
        if lower_parts & _PREFLIGHT_CONE_EXCLUDED_DIRS:
            pruned.append(orig)
            continue
        is_bare_recursive = norm in ("**", "**/*", "*", "*/**") or all(
            re.fullmatch(r"[*?]+", p) for p in parts
        )
        if is_bare_recursive:
            pruned.append(orig)
            continue
        if norm.endswith("/**"):
            prefix = norm[:-3].rstrip("/")
            if not prefix or "*" in prefix or "?" in prefix:
                pruned.append(orig)
                continue
        kept.append(orig)
    return kept, pruned


def _resolve_handoff_timeout_s(override: float | None = None) -> float:
    """Resolve the bounded timeout budget for ``--handoff-from-cid`` synthesis."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_HANDOFF_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_HANDOFF_TIMEOUT_S


def _resolve_batch_launch_timeout_s(override: float | None = None) -> float:
    """Resolve the bounded wall-clock timeout budget for ``cmd_launch`` worker RPCs."""
    if override is not None:
        return max(1.0, float(override))
    raw = str(os.environ.get("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return _DEFAULT_BATCH_LAUNCH_TIMEOUT_S


def _get_pre_dispatch_timeout_s(override: float | None = None) -> float:
    """Resolve the fail-open wall-clock timeout budget for parallel pre-dispatch stages."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_PRE_DISPATCH_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_PRE_DISPATCH_TIMEOUT_S


def _append_push_closeout_mandate(brief_text: str, *, parent_cid: str = "") -> str:
    """Append the PUSH-DON'T-POLL closeout mandate idempotently to a launch brief."""
    if _PUSH_CLOSEOUT_MARKER in brief_text:
        return brief_text
    clean_parent = str(parent_cid or "").strip()
    if clean_parent and clean_parent.lower() != "human":
        recipient_expr = f'Recipient="{clean_parent}"'
    else:
        recipient_expr = "Recipient=<parent_cid>"
    mandate = (
        f"{_PUSH_CLOSEOUT_MARKER}\n"
        f"- On completion or blocker, immediately PUSH your receipt via `send_message({recipient_expr}, Message=...)` after writing `DONE.json`.\n"
        "- NEVER run polling `fractalpus bus watch` loops; parents end their turn cleanly with zero polling processes and wake reactively on `send_message`."
    )
    return f"{brief_text.rstrip()}\n\n{mandate}\n"


def _is_worktree_pool_disabled(args: Any = None, *, env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """Return True if worktree pool spillover is disabled via CLI flag or env var."""
    if bool(getattr(args, "no_worktree_pool", False)):
        return True
    env_map = os.environ if env is None else env
    return str(env_map.get("FRACTALPUS_DISABLE_WORKTREE_POOL", "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _extract_worktree_pool_metadata(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract canonical worktree pool metadata subset from a resolved plan."""
    if not isinstance(plan, dict) or not plan:
        return None
    meta: dict[str, Any] = {}
    for key in _WORKTREE_POOL_META_KEYS:
        if key in plan:
            meta[key] = copy.deepcopy(plan[key])
    return meta or None


def _emit_worktree_pool_spillover_notice(
    plan: dict[str, Any] | None,
    *,
    repo_root: str | pathlib.Path | None = None,
    spillover_warning: bool = False,
) -> None:
    """Emit a concise [worktree-pool] spillover line to stderr."""
    if not isinstance(plan, dict) or not plan:
        return
    env_vars = plan.get("env_vars") if isinstance(plan.get("env_vars"), dict) else {}
    selected_volume = str(plan.get("selected_volume") or "").strip()
    repo_volume = str(plan.get("repo_volume") or repo_root or "").strip()
    cargo_target = str(plan.get("shared_cargo_target_dir") or env_vars.get("CARGO_TARGET_DIR") or "").strip()
    blood_cache = str(plan.get("blood_cache_dir") or env_vars.get("BLOOD_CACHE_DIR") or "").strip()
    prefix = "[worktree-pool] SPILLOVER WARNING:" if spillover_warning else "[worktree-pool]"
    print(
        f"{prefix} {repo_volume} -> {selected_volume} | "
        f"CARGO_TARGET_DIR={cargo_target} | BLOOD_CACHE_DIR={blood_cache}",
        file=sys.stderr,
        flush=True,
    )


def _is_l0_launch_args(args: Any) -> bool:
    """Return True when launch-one args target an L0 conversation."""
    raw_lvl = str(getattr(args, "level", "") or "").strip().lower()
    if raw_lvl in _L0_LEVEL_TOKENS:
        return True
    if bool(getattr(args, "allow_l0_model", False)):
        return True
    raw_goal = getattr(args, "goal", None)
    return raw_goal is not None and raw_goal is not False


def _default_l0_title(goal: Any) -> str:
    """Synthesize a crisp default [L0] conversation title from ``--goal``."""
    if isinstance(goal, str) and goal.strip():
        collapsed = re.sub(r"\s+", " ", goal.strip())
        if len(collapsed) > 72:
            clipped = collapsed[:69].rstrip()
            space_idx = clipped.rfind(" ")
            if space_idx >= 32:
                clipped = clipped[:space_idx].rstrip()
            collapsed = f"{clipped}..."
        return f"[L0] {collapsed}"
    return "[L0] Fractalpus Project Lead"


def _synthesize_l0_bootstrap_brief(*, goal: Any = None, parent_cid: str = "") -> str:
    """Synthesize a clean L0 kickoff brief when ``--brief-file`` is omitted."""
    clean_parent = str(parent_cid or "").strip()
    if clean_parent and clean_parent.lower() != "human":
        ack_line = (
            f'- Immediately send `[HANDOFF_ACK]` to bootstrap parent `{clean_parent}` '
            f'via `send_message(Recipient="{clean_parent}", '
            'Message="[HANDOFF_ACK] Pinned [L0] online and taking ownership.")`.'
        )
    else:
        ack_line = "- Confirm startup cleanly to the user once you have oriented."
    if isinstance(goal, str) and goal.strip():
        return (
            "# Fractalpus [L0] Mission Brief\n\n"
            "## Mission Goal\n"
            f"{goal.strip()}\n\n"
            "## L0 Bootstrap Protocol\n"
            f"{ack_line}\n"
            "- Read `.ops/CURRENT.md` and `.ops/MISSION.json` if present to orient on live state.\n"
            "- Plan the mission cleanly, align with the user on any ambiguities, and fan out parallel L1 workstreams.\n"
        )
    return (
        "# Fractalpus [L0] Project Lead — Bootstrap Brief\n\n"
        "## L0 Bootstrap Protocol\n"
        f"{ack_line}\n"
        "- Read `.ops/CURRENT.md` and `.ops/MISSION.json` if present to orient on live state.\n"
        "- **Existing repository with code/history:** Run `/recover-intent` and parallel read-only scouts "
        "to map real state vs. gaps, then run `/grill-me` with the user to lock exact vision before writing code.\n"
        "- **Empty / greenfield repository:** Run `/grill-me` with the user to capture vision, architecture, "
        "and definition of done before writing code.\n"
        "- Once aligned, fan out parallel L1 workstreams to deliver the mission end-to-end.\n"
    )
