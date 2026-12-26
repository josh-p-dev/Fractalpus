"""PreToolUse guard for subagent allowlist, direct edits, swarm_add, L3 solo-builder, and L2 delegation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import (
    _ALLOWED_COORDINATOR_SUBAGENT_TYPES,
    _extract_subagent_type,
    _is_command_tool,
    _is_invoke_subagent,
    _is_swarm_add,
)
from ._paths import (
    _candidate_paths,
    _classify_concern_bucket,
    _is_critical_governance_path,
    _matches_any_glob,
    _path_is_within,
    _resolve_allowed_coordinator_dirs,
    _resolve_target_path,
    _strip_extended_length_prefix,
    is_allowed_coordinator_path,
)
from ._responses import (
    _allow_response,
    _build_l2_soft_limit_zero_block_message,
    _build_l2_strict_block_message,
    _build_l2_strict_swarm_add_block_message,
    _deny_response,
    _target_level_for,
    build_guard_message,
)
from ._roles import _resolve_is_sniper, _resolve_shift_card_dict, _resolve_sniper_context
from ._state import _modify_l2_state
from ._topology import _HARD_BLOCK_SWARM_ADD_LEVELS
from .lease_escalation import _deny_with_lease_escalation
from .topology_ceiling import (
    _is_adaptive_sprint_allowed,
    _is_l3_delegation_call,
    _is_strict_org_bus_law,
)

_L2_RUNTIME_CLOSEOUT_BASENAMES: frozenset[str] = frozenset({
    "deliverable.md",
    "done.json",
    "shift_handoff.md",
    "shift_handoff.json",
})
_L2_RUNTIME_BRIEF_SUFFIX = "_brief.md"


def _is_l2_closeout_artifact_name(filename: str) -> bool:
    """Return True if ``filename`` is an L2 coordinator closeout or brief artifact."""
    low = filename.strip().lower()
    if low in _L2_RUNTIME_CLOSEOUT_BASENAMES:
        return True
    return low.endswith(_L2_RUNTIME_BRIEF_SUFFIX) and len(low) > len(_L2_RUNTIME_BRIEF_SUFFIX)


def _resolve_worktree_ops_runtime_dir(ws_root: Path | None) -> Path | None:
    """Resolve ``paths.ops_runtime_dir`` from the main repo when ``ws_root`` is a git worktree."""
    if ws_root is None:
        return None
    git_pointer = ws_root / ".git"
    if not git_pointer.is_file():
        return None
    try:
        raw = git_pointer.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not raw.lower().startswith("gitdir:"):
        return None
    gitdir_str = raw.split(":", 1)[1].strip()
    if not gitdir_str:
        return None
    gitdir = _resolve_target_path(gitdir_str, ws_root)
    if gitdir is None:
        return None
    # Typical git worktree pointer: <main_repo>/.git/worktrees/<slot>
    main_repo: Path | None = None
    for parent in (gitdir, *gitdir.parents):
        if parent.name == ".git":
            main_repo = parent.parent
            break
    if main_repo is None:
        return None
    cfg_path = main_repo / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    paths_cfg = data.get("paths")
    if not isinstance(paths_cfg, dict):
        return None
    raw_dir = paths_cfg.get("ops_runtime_dir")
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    return _resolve_target_path(raw_dir, main_repo)


def _is_in_antigravity_brain_scratch(resolved: Path) -> bool:
    """Return True if ``resolved`` lies under ``.gemini/antigravity/brain/<cid>/scratch/**``."""
    parts = [part.lower() for part in resolved.parts]
    # Need at least: ..., ".gemini", "antigravity", "brain", "<cid>", "scratch", "<file>"
    for idx in range(len(parts) - 5):
        if (
            parts[idx] == ".gemini"
            and parts[idx + 1] == "antigravity"
            and parts[idx + 2] == "brain"
            and parts[idx + 3] not in ("", ".", "..")
            and parts[idx + 4] == "scratch"
        ):
            return True
    return False


def _is_allowed_coordinator_runtime_artifact(
    path_str: str,
    ws_root: Path | None,
    allowed_dirs: list[Path],
) -> bool:
    """Allow L1/L2 coordinators to write briefs, scratch, and closeout artifacts in ops runtime dirs.

    Allowed targets:
    - In-repo ``.ops/briefs/**``
    - ``.gemini/antigravity/brain/<cid>/scratch/**`` (outside ``ws_root``)
    - Configured ``<ops_runtime_dir>/briefs/**`` and ``<ops_runtime_dir>/runs/**``
    - Configured ``<ops_runtime_dir>/{deliverable.md,DONE.json,SHIFT_HANDOFF.{md,json},*_brief.md}``
    - External ``*/runs/<slot>/**/{deliverable.md,DONE.json,SHIFT_HANDOFF.{md,json},*_brief.md}``
    - External ``*/briefs/**/*.{md,json}``

    Repo source, test, and config files inside ``ws_root`` remain strictly blocked.
    """
    resolved = _resolve_target_path(path_str, ws_root)
    if resolved is None:
        return False
    if ws_root is not None and _path_is_within(resolved, ws_root):
        return _path_is_within(resolved, ws_root / ".ops" / "briefs")

    if _is_in_antigravity_brain_scratch(resolved):
        return True

    extra_dirs: list[Path] = list(allowed_dirs)
    env_runtime = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_runtime:
        env_resolved = _resolve_target_path(env_runtime, ws_root)
        if env_resolved is not None and env_resolved.parent != env_resolved:
            extra_dirs.append(env_resolved)
    wt_runtime = _resolve_worktree_ops_runtime_dir(ws_root)
    if wt_runtime is not None and wt_runtime.parent != wt_runtime:
        extra_dirs.append(wt_runtime)

    for runtime_dir in extra_dirs:
        if ws_root is not None and _path_is_within(ws_root, runtime_dir):
            continue
        if _path_is_within(resolved, runtime_dir / "briefs") or _path_is_within(
            resolved, runtime_dir / "runs"
        ):
            return True
        if _path_is_within(resolved, runtime_dir) and _is_l2_closeout_artifact_name(resolved.name):
            return True

    # External slot closeout pattern: <external>/runs/<slot>/.../<closeout_artifact>
    ancestor_parts = [part.lower() for part in resolved.parts[:-2]]
    if "runs" in ancestor_parts and _is_l2_closeout_artifact_name(resolved.name):
        return True

    # External brief pattern: <external>/briefs/.../*.{md,json}
    brief_ancestors = [part.lower() for part in resolved.parts[:-1]]
    if "briefs" in brief_ancestors and resolved.name.lower().endswith((".md", ".json")):
        return True

    return False


@register_guard(priority=60, phases=("PreToolUse",))
def check_invoke_subagent_allowlist(ctx: GuardContext) -> dict[str, Any] | None:
    tool_name = ctx.tool_name or ""
    level = ctx.level
    if _is_invoke_subagent(tool_name):
        is_l2_sniper_sub = level == "L2" and _resolve_is_sniper(ctx.payload, ctx.ws_root)
        if level in ("L0", "L1") or (level == "L2" and not is_l2_sniper_sub):
            sub_type = _extract_subagent_type(ctx.args)
            if sub_type not in _ALLOWED_COORDINATOR_SUBAGENT_TYPES:
                next_lvl = _target_level_for(level, ctx.topo)
                allowlist_str = ", ".join(sorted(_ALLOWED_COORDINATOR_SUBAGENT_TYPES))
                shown_type = sub_type or "<omitted>"
                return _deny_with_lease_escalation(
                    f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} must not call "
                    f'`invoke_subagent(TypeName="{shown_type}")`. '
                    f"Allowed coordinator subagent types: {allowlist_str} "
                    "(research/custom subagents are L3 leaf-only). "
                    "For multi-investigator fan-out (e.g. `/exorcise` Phase 2 or `/research-plan`), use "
                    "`fractalpus bus launch --manifest <manifest.json>`, or for a single scout use "
                    f"`fractalpus bus launch-one --level {next_lvl} --role researcher ...`.",
                    ctx.harness,
                    ws_root=ctx.ws_root,
                    payload=ctx.payload,
                    level=level,
                    active_leases=ctx.active_leases,
                    lease_error=ctx.lease_error,
                )
    return None


@register_guard(priority=70, phases=("PreToolUse",))
def check_edits_swarm_and_l2_delegation(ctx: GuardContext) -> dict[str, Any] | None:
    tool_name = ctx.tool_name or ""
    args = ctx.args
    payload = ctx.payload
    ws_root = ctx.ws_root
    topo = ctx.topo
    harness = ctx.harness
    level = ctx.level
    is_direct_edit = ctx.is_direct_edit
    extracted_targets = ctx.extracted_targets
    sniper_max_files = ctx.sniper_max_files

    if is_direct_edit and level in ctx.forbid_edit_levels:
        allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
        allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
        if not extracted_targets:
            msg = build_guard_message(
                level, "direct_edit", f"{tool_name} (missing target path)", topo
            )
            return _deny_with_lease_escalation(
                msg, harness, ws_root=ws_root, payload=payload,
                level=level, active_leases=ctx.active_leases, lease_error=ctx.lease_error,
            )
        if level == "L1":
            l1_is_sniper, l1_sniper_files = _resolve_sniper_context(payload, ws_root)
            if l1_is_sniper:
                l1_product_targets: list[str] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(target, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
                        continue
                    if _is_allowed_coordinator_runtime_artifact(target, ws_root, allowed_dirs):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        l1_product_targets.append(norm_target)
                if not l1_product_targets:
                    return _allow_response(harness)
                if l1_sniper_files:
                    for norm_target in l1_product_targets:
                        if not _matches_any_glob(norm_target, l1_sniper_files, ws_root):
                            return _deny_response(
                                f"HARD BLOCK: Sniper L1 edit '{norm_target}' is not in declared sniper_files.",
                                harness,
                            )

                    def _track_l1_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = list(st.get("edited_files") or [])
                        for norm_target in l1_product_targets:
                            if norm_target not in edited_files:
                                edited_files.append(norm_target)
                        if len(edited_files) > sniper_max_files:
                            return False, (
                                f"HARD BLOCK: Sniper L1 edit cap exceeded ({len(edited_files)} > {sniper_max_files} files). "
                                "Delegate via `fractalpus bus launch-one --level L2`."
                            )
                        st["edited_files"] = edited_files
                        return True, None

                    _, l1_sniper_deny = _modify_l2_state(payload, _track_l1_sniper_edit)
                    if l1_sniper_deny is not None:
                        return _deny_response(l1_sniper_deny, harness)
                    return _allow_response(harness)
                for norm_target in l1_product_targets:
                    if _is_critical_governance_path(norm_target, ws_root):
                        return _deny_response(
                            f"HARD BLOCK: Legacy sniper L1 edit denied on critical governance/hook file '{norm_target}'.",
                            harness,
                        )

        if ctx.velocity_tier == "S":
            card = _resolve_shift_card_dict(payload, ws_root)
            raw_globs = payload.get("owned_globs")
            if not isinstance(raw_globs, list) and isinstance(card, dict):
                raw_globs = card.get("owned_globs")
            allowed_sniper_globs = [
                str(g).strip() for g in (raw_globs or []) if isinstance(g, str) and str(g).strip()
            ]
            if not allowed_sniper_globs:
                _, sniper_files = _resolve_sniper_context(payload, ws_root)
                allowed_sniper_globs = sniper_files
            product_targets: list[str] = []
            for target in extracted_targets:
                if is_allowed_coordinator_path(target, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
                    continue
                if _is_allowed_coordinator_runtime_artifact(target, ws_root, allowed_dirs):
                    continue
                cands = _candidate_paths(target, ws_root)
                norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                if norm_target:
                    product_targets.append(norm_target)
            if (
                allowed_sniper_globs
                and len(product_targets) <= sniper_max_files
                and all(
                    _matches_any_glob(nt, allowed_sniper_globs, ws_root)
                    and not _is_critical_governance_path(nt, ws_root)
                    for nt in product_targets
                )
            ):
                return _allow_response(harness)

        for target in extracted_targets:
            if is_allowed_coordinator_path(target, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
                continue
            if level in ("L1", "L2") and _is_allowed_coordinator_runtime_artifact(
                target, ws_root, allowed_dirs
            ):
                continue
            return _deny_response(build_guard_message(level, "direct_edit", target, topo), harness)
        return _allow_response(harness)

    if _is_swarm_add(tool_name, args):
        l2_sprint_ok = level == "L2" and _is_adaptive_sprint_allowed(payload, ws_root, topo, [])
        if level in _HARD_BLOCK_SWARM_ADD_LEVELS:
            return _deny_response(build_guard_message(level, "swarm_add", "swarm:add", topo), harness)
        if _is_strict_org_bus_law(ctx.law_val) and not l2_sprint_ok:
            return _deny_response(build_guard_message(level, "swarm_add", "swarm:add", topo), harness)
        if level == "L2" and ctx.l2_mode == "strict" and not l2_sprint_ok:
            return _deny_response(_build_l2_strict_swarm_add_block_message(topo), harness)

    if level == "L3":
        if _is_swarm_add(tool_name, args) or _is_invoke_subagent(tool_name):
            def _inc_l3_sub(st: dict[str, Any]) -> tuple[bool, None]:
                st["subagent_spawns"] = int(st.get("subagent_spawns") or 0) + 1
                return True, None

            _modify_l2_state(payload, _inc_l3_sub)
        elif is_direct_edit and extracted_targets:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            l3_product_targets: list[str] = []
            for target in extracted_targets:
                if is_allowed_coordinator_path(target, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
                    continue
                if _is_allowed_coordinator_runtime_artifact(target, ws_root, allowed_dirs):
                    continue
                cands = _candidate_paths(target, ws_root)
                norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                if norm_target:
                    l3_product_targets.append(norm_target)
            if l3_product_targets:
                def _track_l3_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                    edited_files = list(st.get("edited_files") or [])
                    for norm_target in l3_product_targets:
                        if norm_target not in edited_files:
                            edited_files.append(norm_target)
                    st["edited_files"] = edited_files
                    if len(edited_files) >= 3 and int(st.get("subagent_spawns") or 0) == 0:
                        return True, (
                            f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L3 solo-builder attempted "
                            f"{len(edited_files)} distinct product files ({', '.join(edited_files[:5])}) "
                            "with `subagent_spawns=0`. "
                            'Fan out atomic workers first via `swarm{action:"add", workspace:"inherit"}` '
                            "or `invoke_subagent`."
                        )
                    return True, None

                _, l3_deny = _modify_l2_state(payload, _track_l3_edit)
                if l3_deny is not None:
                    return _deny_response(l3_deny, harness)

    if level == "L2" and ctx.l2_mode != "off":
        if _is_command_tool(tool_name):
            is_del, is_verif = (False, False)
        else:
            is_del, is_verif = _is_l3_delegation_call(tool_name, args, l2_enforce_mode=ctx.l2_mode)
        if is_del:
            def _inc_del(st: dict[str, Any]) -> tuple[bool, None]:
                st["l3_delegations"] = int(st.get("l3_delegations") or 0) + 1
                st["pending_nudge"] = False
                if is_verif:
                    st["verifier_spawned"] = True
                return True, None

            _modify_l2_state(payload, _inc_del)
        elif is_direct_edit and extracted_targets:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            soft_limit = int(topo.get("l2_direct_edit_soft_limit", 2))
            product_targets = []
            for target in extracted_targets:
                if is_allowed_coordinator_path(target, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
                    continue
                if _is_allowed_coordinator_runtime_artifact(target, ws_root, allowed_dirs):
                    continue
                cands = _candidate_paths(target, ws_root)
                norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                if norm_target:
                    product_targets.append(norm_target)
            if product_targets:
                if _is_adaptive_sprint_allowed(payload, ws_root, topo, product_targets):
                    return _allow_response(harness)
                is_sniper, sniper_files = _resolve_sniper_context(payload, ws_root)
                if is_sniper:
                    if sniper_files:
                        for norm_target in product_targets:
                            if not _matches_any_glob(norm_target, sniper_files, ws_root):
                                return _deny_response(
                                    f"HARD BLOCK: Sniper L2 edit '{norm_target}' is not in declared sniper_files.",
                                    harness,
                                )
                    else:
                        for norm_target in product_targets:
                            if _is_critical_governance_path(norm_target, ws_root):
                                return _deny_response(
                                    f"HARD BLOCK: Legacy sniper L2 edit denied on critical governance/hook file '{norm_target}'.",
                                    harness,
                                )
                    effective_cap = sniper_max_files if sniper_files else min(3, sniper_max_files)

                    def _track_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = list(st.get("edited_files") or [])
                        concern_buckets = list(st.get("concern_buckets") or [])
                        for norm_target in product_targets:
                            if norm_target not in edited_files:
                                edited_files.append(norm_target)
                            bucket = _classify_concern_bucket(norm_target)
                            if bucket and bucket not in concern_buckets:
                                concern_buckets.append(bucket)
                        if len(edited_files) > effective_cap:
                            return False, (
                                f"HARD BLOCK: Sniper L2 edit cap exceeded ({len(edited_files)} > {effective_cap} files). "
                                "Delegate via `fractalpus bus launch-one --level L3`."
                            )
                        st["edited_files"] = edited_files
                        st["concern_buckets"] = concern_buckets
                        return True, None

                    _, sniper_deny = _modify_l2_state(payload, _track_sniper_edit)
                    if sniper_deny is not None:
                        return _deny_response(sniper_deny, harness)
                    return _allow_response(harness)

                if ctx.l2_mode == "strict" and soft_limit == 0:
                    return _deny_response(
                        _build_l2_soft_limit_zero_block_message(product_targets[0], topo),
                        harness,
                    )

                def _track_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                    edited_files = list(st.get("edited_files") or [])
                    concern_buckets = list(st.get("concern_buckets") or [])
                    for norm_target in product_targets:
                        if norm_target not in edited_files:
                            edited_files.append(norm_target)
                        bucket = _classify_concern_bucket(norm_target)
                        if bucket and bucket not in concern_buckets:
                            concern_buckets.append(bucket)
                    st["edited_files"] = edited_files
                    st["concern_buckets"] = concern_buckets
                    crossed = (
                        len(edited_files) >= soft_limit or len(concern_buckets) >= 2
                    ) and int(st.get("l3_delegations") or 0) == 0
                    if crossed:
                        if not (len(edited_files) <= 2 and _resolve_is_sniper(payload, ws_root)):
                            if ctx.l2_mode == "strict":
                                return True, _build_l2_strict_block_message(st, topo)
                            if ctx.l2_mode == "nudge":
                                st["pending_nudge"] = True
                    return True, None

                _, deny_msg = _modify_l2_state(payload, _track_edit)
                if deny_msg is not None:
                    return _deny_response(deny_msg, harness)
    return None
