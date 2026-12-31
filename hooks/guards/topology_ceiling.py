"""PreToolUse guard enforcing L0->L1->L2->L3 launch hierarchy and L4+ ceiling."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import (
    _extract_command_text,
    _get_config_loader,
    _is_command_tool,
    _is_invoke_subagent,
    _is_swarm_add,
)
from ._paths import _glob_top_level_pkg, _matches_any_glob
from ._responses import _build_l4_block_message
from ._roles import _resolve_shift_card_dict
from ._shell import (
    _DEPTH_LEVEL_RE,
    _iter_bus_launch_events,
    _iter_bus_launch_level_values,
)
from ._topology import _DEFAULT_TOPOLOGY, _normalize_level
from .lease_escalation import _deny_with_lease_escalation


def _detect_forbidden_depth_launch(cmd_text: str) -> str | None:
    """Return offending level token when a command attempts to launch depth > L3 (L4+)."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) > 3:
            return val
    return None


_NO_GH_ISSUE_FLAG_RE = re.compile(r"(?:^|\s)--no-gh-issue(?=$|\s|=)", re.IGNORECASE)
_READ_ONLY_FLAG_RE = re.compile(r"(?:^|\s)--read-only(?=$|\s|=)", re.IGNORECASE)
_CHIEF_OF_STAFF_ROLE_RE = re.compile(
    r"(?:^|\s)--role(?:=|\s+)[\"']?chief_of_staff[\"']?(?=$|\s)",
    re.IGNORECASE,
)
_EMERGENCY_NO_GH_ISSUE_INLINE_RE = re.compile(
    r"(?:\$env:)?FRACTALPUS_EMERGENCY_NO_GH_ISSUE\s*=\s*[\"']?1[\"']?(?=$|[\s;&|])",
    re.IGNORECASE,
)


def _has_configured_github_repo(ws_root: Path | None) -> bool:
    """Return True when `github.repo` is configured for `ws_root`."""
    if ws_root is None:
        return False
    try:
        cfg_loader = _get_config_loader()
        cfg = cfg_loader.load_config(str(ws_root))
        if isinstance(cfg, dict):
            gh = cfg.get("github")
            if isinstance(gh, dict):
                repo = gh.get("repo")
                if isinstance(repo, str) and repo.strip():
                    return True
    except Exception:
        pass
    return False


def _is_emergency_no_gh_issue_set(cmd_text: str) -> bool:
    if os.environ.get("FRACTALPUS_EMERGENCY_NO_GH_ISSUE", "").strip() == "1":
        return True
    return bool(_EMERGENCY_NO_GH_ISSUE_INLINE_RE.search(cmd_text or ""))


def _detect_illegal_tier_launch(
    caller_level: str,
    cmd_text: str,
    *,
    allow_l1_to_l3: bool = False,
    has_github_repo: bool = False,
    emergency_no_gh_issue: bool = False,
) -> tuple[str, str] | None:
    """Enforce exact tier-adjacency launch physics and V16 structural launch gates.

    Returns `(error_code, reason)` on violation, or `None` when allowed.
    Checks L4+ depth > L3 at ANY level first.
    """
    if not cmd_text:
        return None
    blocked_l4 = _detect_forbidden_depth_launch(cmd_text)
    if blocked_l4 is not None:
        return ("L4_FORBIDDEN", _build_l4_block_message(blocked_l4))

    caller = _normalize_level(caller_level)
    events = _iter_bus_launch_events(cmd_text)
    if not events:
        return None

    for ev in events:
        subcmd = str(ev["subcmd"])
        is_rotate = bool(ev["is_rotate"])
        is_help = bool(ev.get("is_help"))
        is_sniper = bool(ev.get("is_sniper")) or subcmd == "launch-sniper"
        raw_levels = list(ev["levels"])

        if is_help:
            continue

        if caller in ("L3", "worker"):
            target_desc = f"--level {raw_levels[0]}" if raw_levels else f"`{subcmd}`"
            return (
                "TIER_LAUNCH_FORBIDDEN_AT_LEAF",
                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {caller} must not call bus `{subcmd}` "
                f"(attempted {target_desc}). {caller} delegates strictly via "
                '`swarm{action:"add", workspace:"inherit"}` or `invoke_subagent`.',
            )

        if caller == "L0" and is_sniper:
            return (
                "L0_SNIPER_FORBIDDEN",
                "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L0 cannot call `launch-sniper` directly "
                "(L0 spawns ONLY L1s: `L0 -> L1 -> L2 -> L3 -> /swarm`). "
                "Replace with: `fractalpus bus launch-one --level L1 ...`."
                ' Fix (1 line): `fractalpus bus launch-one --level L1 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
            )

        if (
            has_github_repo
            and caller in ("L0", "L1", "L2")
            and subcmd in ("launch", "launch-one")
            and not is_rotate
            and _NO_GH_ISSUE_FLAG_RE.search(cmd_text)
            and not _CHIEF_OF_STAFF_ROLE_RE.search(cmd_text)
            and not _READ_ONLY_FLAG_RE.search(cmd_text)
            and not (emergency_no_gh_issue or _is_emergency_no_gh_issue_set(cmd_text))
        ):
            return (
                "NO_GH_ISSUE_FORBIDDEN",
                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: `--no-gh-issue` is forbidden on `bus {subcmd}` "
                f"at {caller} when `github.repo` is configured. "
                "Bind `--epic <N> --issue <M>` (exempt: `rotate-shift`, `--role chief_of_staff`, "
                "`--read-only`, or `FRACTALPUS_EMERGENCY_NO_GH_ISSUE=1`).",
            )

        for raw_val in raw_levels:
            m = _DEPTH_LEVEL_RE.match(raw_val)
            if not m:
                continue
            target_num = int(m.group("num"))
            target_lbl = f"L{target_num}"

            if caller == "L0" and target_num in (2, 3):
                return (
                    "TIER_SKIP_L0",
                    f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L0 cannot launch `--level {target_lbl}` "
                    f"via `{subcmd}` (tier-skipping is forbidden). "
                    "Replace with: `fractalpus bus launch-one --level L1 ...` "
                    "(or `fractalpus bus launch --manifest <MANIFEST.json>` targeting L1; "
                    "`--level L0` is allowed for shift rotation)."
                    ' Fix (1 line): `fractalpus bus launch-one --level L1 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                )

            if caller == "L1":
                if target_num == 0 or (target_num == 3 and not allow_l1_to_l3):
                    return (
                        "TIER_ADJACENCY_L1",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L1 cannot launch `--level {target_lbl}` "
                        f"via `{subcmd}`. "
                        "Replace with: `fractalpus bus launch-one --level L2 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or `--level L1` with `rotate-shift`)."
                        ' Fix (1 line): `fractalpus bus launch-one --level L2 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                    )
                if target_num == 1 and not is_rotate:
                    return (
                        "TIER_ADJACENCY_L1",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L1 cannot launch `--level L1` "
                        f"via `{subcmd}` without `rotate-shift`. "
                        "Replace with: `fractalpus bus launch-one --level L2 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or pass `rotate-shift` for shift rotation)."
                        ' Fix (1 line): `fractalpus bus launch-one --level L2 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                    )

            if caller == "L2":
                if target_num in (0, 1):
                    return (
                        "TIER_ADJACENCY_L2",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L2 cannot launch `--level {target_lbl}` "
                        f"via `{subcmd}`. "
                        "Replace with: `fractalpus bus launch-one --level L3 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or `--level L2` with `rotate-shift`)."
                        ' Fix (1 line): `fractalpus bus launch-one --level L3 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                    )
                if target_num == 2 and not is_rotate:
                    return (
                        "TIER_ADJACENCY_L2",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L2 cannot launch `--level L2` "
                        f"via `{subcmd}` without `rotate-shift`. "
                        "Replace with: `fractalpus bus launch-one --level L3 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or pass `rotate-shift` for shift rotation)."
                        ' Fix (1 line): `fractalpus bus launch-one --level L3 --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                    )

    return None


def _is_legal_child_launch(
    caller_level: str,
    cmd_text: str,
    *,
    allow_l1_to_l3: bool = False,
) -> bool:
    """Return True if `cmd_text` launches a legal direct child (`L1->L2`, `L1->L3` when allowed, `L2->L3`, `launch-sniper`, or `launch --manifest`)."""
    caller = _normalize_level(caller_level)
    if caller == "L1":
        expected_nums = {2, 3} if allow_l1_to_l3 else {2}
    elif caller == "L2":
        expected_nums = {3}
    else:
        return False
    for ev in _iter_bus_launch_events(cmd_text):
        if ev["is_rotate"] or ev.get("is_help"):
            continue
        if ev["is_sniper"] and not ev["levels"]:
            return True
        if ev["subcmd"] == "launch" and not ev["levels"] and ev.get("has_manifest"):
            return True
        for raw_val in ev["levels"]:
            m = _DEPTH_LEVEL_RE.match(raw_val)
            if m and int(m.group("num")) in expected_nums:
                return True
    return False


def _detect_l3_launch(cmd_text: str) -> bool:
    """Return True when a command launches an L3 conversation via org_bus."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) == 3:
            return True
    return False


def _is_l3_delegation_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    l2_enforce_mode: str = "nudge",
) -> tuple[bool, bool]:
    """Return `(is_delegation, is_verifier)` for an L2 tool call.

    In `strict` mode, ONLY `org_bus` `--level L3` launches count as L3 delegations
    (`invoke_subagent` and `swarm:add` do NOT unlock direct L2 edits).
    """
    strict = str(l2_enforce_mode or "nudge").strip().lower() == "strict"
    if not strict:
        if _is_swarm_add(tool_name, args):
            label = " ".join(str(args.get(k) or "") for k in ("name", "Role", "role")).lower()
            return (True, "verif" in label or "skeptic" in label)
        if _is_invoke_subagent(tool_name):
            label = " ".join(str(args.get(k) or "") for k in ("Role", "role", "name")).lower()
            return (True, "verif" in label or "skeptic" in label)
    if _is_command_tool(tool_name):
        cmd_text = _extract_command_text(args)
        if _detect_l3_launch(cmd_text):
            low = cmd_text.lower()
            return (True, "verif" in low or "skeptic" in low)
    return (False, False)


def _is_strict_org_bus_law(law_val: str) -> bool:
    """Return True when `law_val` mandates `org_bus:` exclusively (no `swarm:` option)."""
    parts = [p.strip().lower() for p in str(law_val or "").split("|") if p.strip()]
    if not parts:
        return False
    return any(p.startswith("org_bus:") for p in parts) and not any(p.startswith("swarm:") for p in parts)


def _is_adaptive_sprint_allowed(
    payload: dict[str, Any],
    ws_root: Path | None,
    topo: dict[str, Any],
    product_targets: list[str],
) -> bool:
    """Return True iff `topology.adaptive_depth` is True and caller is a safe single-pkg Sprint."""
    if topo.get("adaptive_depth") is not True:
        return False
    card = _resolve_shift_card_dict(payload, ws_root)
    raw_tier = payload.get("execution_tier")
    if raw_tier is None and isinstance(card, dict):
        raw_tier = card.get("execution_tier")
    if str(raw_tier or "").strip().lower() != "sprint":
        return False

    raw_globs = payload.get("owned_globs")
    if not isinstance(raw_globs, list) and isinstance(card, dict):
        raw_globs = card.get("owned_globs")
    if not isinstance(raw_globs, list):
        return False
    owned_globs = [str(g).strip() for g in raw_globs if isinstance(g, str) and str(g).strip()]
    if not owned_globs or len(owned_globs) > 15:
        return False

    pkgs: set[str] = set()
    for g in owned_globs:
        pkg = _glob_top_level_pkg(g)
        if pkg is None:
            return False
        pkgs.add(pkg)
    if len(pkgs) != 1:
        return False

    high_risk_globs = list(topo.get("high_risk_globs") or _DEFAULT_TOPOLOGY["high_risk_globs"])
    sprint_max_files = int(topo.get("sprint_max_files") or _DEFAULT_TOPOLOGY["sprint_max_files"])
    if len(product_targets) > sprint_max_files:
        return False
    for g in owned_globs:
        if _matches_any_glob(g, high_risk_globs, ws_root):
            return False
    for target in product_targets:
        if _matches_any_glob(target, high_risk_globs, ws_root):
            return False
        if not _matches_any_glob(target, owned_globs, ws_root):
            return False
    return True


@register_guard(priority=30, phases=("PreToolUse",))
def check_illegal_tier_launch(ctx: GuardContext) -> dict[str, Any] | None:
    if not ctx.is_cmd:
        return None
    tier_block = _detect_illegal_tier_launch(
        ctx.level,
        ctx.cmd_text,
        allow_l1_to_l3=(ctx.velocity_tier == "M"),
        has_github_repo=_has_configured_github_repo(ctx.ws_root),
    )
    if tier_block is not None:
        _tier_code, tier_reason = tier_block
        return _deny_with_lease_escalation(
            tier_reason,
            ctx.harness,
            ws_root=ctx.ws_root,
            payload=ctx.payload,
            level=ctx.level,
            active_leases=ctx.active_leases,
            lease_error=ctx.lease_error,
        )
    return None
