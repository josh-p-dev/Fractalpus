"""PreToolUse guard for subagent allowlist, direct edits, swarm_add, L3 solo-builder, and L2 delegation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import (
    _ALLOWED_COORDINATOR_SUBAGENT_TYPES,
    _extract_subagent_type,
    _get_config_loader,
    _is_command_tool,
    _is_invoke_subagent,
    _is_swarm_add,
)
from ._paths import (
    _candidate_paths,
    _classify_concern_bucket,
    _is_allowed_l0_plan_artifact,
    _is_critical_governance_path,
    _is_l0_restricted_plan_non_md,
    _matches_any_glob,
    _norm_path_key,
    _path_is_within,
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

_ALLOWED_COORDINATOR_RUNTIME_LEVELS: frozenset[str] = frozenset({"L1", "L2"})
_L2_RUNTIME_CLOSEOUT_BASENAMES: frozenset[str] = frozenset({
    "deliverable.md",
    "done.json",
    "shift_handoff.md",
    "shift_handoff.json",
})
_SNIPER_CLOSEOUT_BASENAMES: frozenset[str] = frozenset({
    "done.json",
    "deliverable.md",
    "pcp_card.json",
    "shift_handoff.json",
    "shift_handoff.md",
})
_L2_RUNTIME_BRIEF_SUFFIX = "_brief.md"
_RUNTIME_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".json", ".txt", ".yaml", ".yml"})


def _collect_declared_sniper_scope(
    payload: dict[str, Any],
    ws_root: Path,
    sniper_files: list[str],
) -> list[str]:
    card = _resolve_shift_card_dict(payload, ws_root)
    raw_globs = payload.get("owned_globs")
    if not isinstance(raw_globs, list) and isinstance(card, dict):
        raw_globs = card.get("owned_globs")
    declared_scope: list[str] = list(sniper_files)
    for g in raw_globs or []:
        if isinstance(g, str) and g.strip() and g.strip() not in declared_scope:
            declared_scope.append(g.strip())
    return declared_scope
_RUNTIME_RUN_EXTENSIONS: frozenset[str] = frozenset({".md", ".json", ".jsonl", ".txt", ".yaml", ".yml"})
_RUNTIME_LEASE_EXTENSIONS: frozenset[str] = frozenset({".claim", ".json", ".lock"})


def _is_l2_closeout_artifact_name(filename: str) -> bool:
    """Return True if ``filename`` is an L2 coordinator closeout or brief artifact."""
    low = filename.strip().lower()
    if low in _L2_RUNTIME_CLOSEOUT_BASENAMES:
        return True
    return low.endswith(_L2_RUNTIME_BRIEF_SUFFIX) and len(low) > len(_L2_RUNTIME_BRIEF_SUFFIX)


def _is_lexical_within(raw_path: Path, base: Path) -> bool:
    """Return True if ``raw_path`` lexically equals or lies inside ``base`` without resolving symlinks."""
    try:
        r = os.path.normcase(os.path.normpath(str(raw_path)))
        b = os.path.normcase(os.path.normpath(str(base)))
    except (OSError, ValueError):
        return False
    b_prefix = b.rstrip("\\/") + os.sep
    return r == b or r.startswith(b_prefix)


def _relative_parts_within(resolved: Path, root: Path) -> list[str] | None:
    """Return case-safe relative path segments when ``resolved`` lies strictly inside ``root``."""
    if not _path_is_within(resolved, root):
        return None
    res_norm = os.path.normcase(os.path.normpath(str(resolved)))
    root_norm = os.path.normcase(os.path.normpath(str(root)))
    if res_norm == root_norm:
        return None
    rel_str = res_norm[len(root_norm.rstrip("\\/")) + 1 :]
    parts = [p for p in rel_str.replace("\\", "/").split("/") if p]
    return parts if parts else None


def _find_git_root(ws_root: Path) -> Path | None:
    """Return the nearest ancestor of ``ws_root`` containing a ``.git`` entry."""
    try:
        cur = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return None
    for anc in (cur, *cur.parents):
        dot_git = anc / ".git"
        if dot_git.exists() or dot_git.is_symlink():
            return anc
    return None


def _resolve_validated_worktree_primary_repo(git_root: Path | None) -> Path | None:
    """Return the primary repo root iff ``git_root`` is a verified linked git worktree.

    Verifies:
    1. ``<git_root>/.git`` is a regular file (not a dir or symlink) with a single ``gitdir:`` line.
    2. ``gitdir`` resolves to an existing directory directly under ``<common_git_dir>/worktrees/``.
    3. ``<gitdir>/commondir`` has a single line resolving to an existing ``.git`` directory whose
       parent is a distinct primary repository with a ``.git`` directory.
    4. ``<gitdir>/gitdir`` backlink has a single line resolving back to ``<git_root>/.git``.
    """
    if git_root is None:
        return None
    try:
        canon_root = git_root.resolve(strict=False)
    except (OSError, ValueError):
        return None
    dot_git = canon_root / ".git"
    if dot_git.is_symlink() or not dot_git.is_file() or dot_git.is_dir():
        return None
    try:
        raw_text = dot_git.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    non_empty_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if len(non_empty_lines) != 1 or not non_empty_lines[0].lower().startswith("gitdir:"):
        return None
    raw_gitdir = non_empty_lines[0].split(":", 1)[1].strip()
    if not raw_gitdir:
        return None
    gitdir_path = _resolve_target_path(raw_gitdir, canon_root)
    if gitdir_path is None or not gitdir_path.is_dir():
        return None

    commondir_file = gitdir_path / "commondir"
    if commondir_file.is_symlink() or not commondir_file.is_file():
        return None
    try:
        commondir_raw = commondir_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    commondir_lines = [line.strip() for line in commondir_raw.splitlines() if line.strip()]
    if len(commondir_lines) != 1:
        return None
    common_git_dir = _resolve_target_path(commondir_lines[0], gitdir_path)
    if common_git_dir is None or not common_git_dir.is_dir() or common_git_dir.name != ".git":
        return None
    primary_root = common_git_dir.parent
    if _norm_path_key(primary_root) == _norm_path_key(canon_root) or not (primary_root / ".git").is_dir():
        return None

    if _norm_path_key(gitdir_path.parent) != _norm_path_key(common_git_dir / "worktrees"):
        return None

    backlink_file = gitdir_path / "gitdir"
    if backlink_file.is_symlink() or not backlink_file.is_file():
        return None
    try:
        backlink_raw = backlink_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    backlink_lines = [line.strip() for line in backlink_raw.splitlines() if line.strip()]
    if len(backlink_lines) != 1:
        return None
    backlink_target = _resolve_target_path(backlink_lines[0], gitdir_path)
    if backlink_target is None or _norm_path_key(backlink_target) != _norm_path_key(dot_git):
        return None

    return primary_root


def _is_valid_runtime_root(
    candidate: Path,
    ws_root: Path | None,
    *,
    airgap_mode: bool = False,
) -> bool:
    """Return True iff ``candidate`` is a canonical, non-broad runtime root."""
    import tempfile

    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, ValueError):
        return False
    if resolved.parent == resolved:
        return False
    try:
        home_resolved = Path.home().resolve(strict=False)
        if _norm_path_key(resolved) == _norm_path_key(home_resolved):
            return False
    except (OSError, RuntimeError, ValueError):
        pass
    try:
        tmp_resolved = Path(tempfile.gettempdir()).resolve(strict=False)
        if _norm_path_key(resolved) == _norm_path_key(tmp_resolved):
            return False
    except (OSError, ValueError):
        pass
    if airgap_mode:
        if ws_root is None or not _path_is_within(resolved, ws_root):
            return False
    if ws_root is not None:
        if _path_is_within(ws_root, resolved):
            return False
        if _path_is_within(resolved, ws_root):
            try:
                canon_ws = ws_root.resolve(strict=False)
            except (OSError, ValueError):
                return False
            ops_dir = canon_ws / ".ops"
            if ops_dir.is_symlink():
                return False
            try:
                ops_resolved = ops_dir.resolve(strict=False)
            except (OSError, ValueError):
                return False
            if os.path.normcase(os.path.normpath(str(ops_resolved))) != os.path.normcase(
                os.path.normpath(str(ops_dir))
            ):
                return False
            if not _path_is_within(resolved, ops_resolved):
                return False
    return True


def _resolve_trusted_coordinator_dirs(
    payload: dict[str, Any],
    ws_root: Path | None,
) -> list[Path]:
    """Resolve trusted runtime roots via config_loader with strict worktree & airgap validation."""
    if ws_root is None:
        return []
    inherit_wt = True
    git_root = _find_git_root(ws_root)
    if git_root is not None:
        dot_git = git_root / ".git"
        is_git_pointer = dot_git.is_symlink() or (dot_git.is_file() and not dot_git.is_dir())
        if is_git_pointer and _resolve_validated_worktree_primary_repo(git_root) is None:
            # Malformed or unverified .git pointer: disable primary-repo worktree inheritance.
            inherit_wt = False

    try:
        cfg_loader = _get_config_loader()
        cfg = cfg_loader.load_config(cwd=str(ws_root), inherit_worktree_config=inherit_wt)
        airgap_mode = bool(cfg_loader.is_airgap_mode(cfg))
        paths = cfg_loader.resolve_paths(cwd=str(ws_root), cfg=cfg)
    except Exception:
        return []
    if not isinstance(paths, dict):
        return []

    try:
        canon_ws = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        canon_ws = ws_root

    trusted: list[Path] = []
    for key in ("ops_runtime_dir", "shifts_dir"):
        raw = paths.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = _strip_extended_length_prefix(raw).strip()
        raw_p = Path(cleaned)
        lexical_abs = raw_p if raw_p.is_absolute() else (canon_ws / raw_p)
        resolved = _resolve_target_path(cleaned, ws_root)
        if resolved is None:
            continue
        # Reject workspace-relative or workspace-.ops paths that escape via symlink/junction.
        if (_is_lexical_within(lexical_abs, ws_root) or _is_lexical_within(lexical_abs, canon_ws)) and not _path_is_within(
            resolved, ws_root
        ):
            continue
        if _is_valid_runtime_root(resolved, ws_root, airgap_mode=airgap_mode):
            trusted.append(resolved)
    return trusted


def _resolve_antigravity_brain_root() -> Path | None:
    """Return the canonical Antigravity brain root (``~/.gemini/antigravity/brain``)."""
    try:
        return (Path.home() / ".gemini" / "antigravity" / "brain").resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_in_antigravity_brain_scratch(resolved: Path, ws_root: Path | None) -> bool:
    """Return True iff ``resolved`` lies under ``<brain_root>/<cid>/scratch/<file...>``."""
    brain_root = _resolve_antigravity_brain_root()
    if brain_root is None or brain_root.parent == brain_root:
        return False
    if ws_root is not None and _path_is_within(ws_root, brain_root):
        return False
    rel_parts = _relative_parts_within(resolved, brain_root)
    if rel_parts is None or len(rel_parts) < 3:
        return False
    cid, subdir = rel_parts[0], rel_parts[1]
    if cid in ("", ".", "..") or subdir.lower() != "scratch":
        return False
    return True


def _is_in_safe_repo_ops_briefs(resolved: Path, ws_root: Path) -> bool:
    """Return True iff ``resolved`` is canonically inside a real (non-symlinked) ``<ws_root>/.ops/briefs/``."""
    try:
        canon_ws = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return False
    ops_dir = canon_ws / ".ops"
    briefs_dir = ops_dir / "briefs"
    if ops_dir.is_symlink() or briefs_dir.is_symlink():
        return False
    try:
        ops_resolved = ops_dir.resolve(strict=False)
        briefs_resolved = briefs_dir.resolve(strict=False)
    except (OSError, ValueError):
        return False
    if os.path.normcase(os.path.normpath(str(ops_resolved))) != os.path.normcase(
        os.path.normpath(str(ops_dir))
    ):
        return False
    if os.path.normcase(os.path.normpath(str(briefs_resolved))) != os.path.normcase(
        os.path.normpath(str(briefs_dir))
    ):
        return False
    if _norm_path_key(resolved) == _norm_path_key(briefs_resolved):
        return False
    return _path_is_within(resolved, briefs_resolved) and resolved.suffix.lower() in _RUNTIME_DOC_EXTENSIONS


def _is_allowed_l0_runtime_lease(
    path_str: str,
    ws_root: Path | None,
    allowed_dirs: list[Path],
    *,
    level: str,
) -> bool:
    """Allow L0 coordinators to write claim leases inside explicitly trusted runtime roots."""
    if str(level or "").strip().upper() != "L0":
        return False
    resolved = _resolve_target_path(path_str, ws_root)
    if resolved is None:
        return False
    if ws_root is not None and _path_is_within(resolved, ws_root):
        return False
    if resolved.suffix.lower() not in _RUNTIME_LEASE_EXTENSIONS:
        return False
    for runtime_dir in allowed_dirs:
        if not _is_valid_runtime_root(runtime_dir, ws_root):
            continue
        canon_rt = runtime_dir.resolve(strict=False)
        rel_parts = _relative_parts_within(resolved, canon_rt)
        if rel_parts is not None and len(rel_parts) >= 2 and rel_parts[0] in ("leases", "cos_pr_leases"):
            return True
    return False


def _is_allowed_coordinator_runtime_artifact(
    path_str: str,
    ws_root: Path | None,
    allowed_dirs: list[Path],
    *,
    level: str,
) -> bool:
    """Allow L1/L2 coordinators to write briefs, scratch, and closeout artifacts in trusted roots.

    Allowed targets (strictly for ``level in ("L1", "L2")``):
    - In-repo non-symlinked ``.ops/briefs/**/*.{md,json,txt,yaml,yml}``
    - Canonical ``~/.gemini/antigravity/brain/<cid>/scratch/**`` (outside ``ws_root``)
    - Explicitly trusted runtime roots from ``allowed_dirs``:
      - ``<runtime_dir>/briefs/**/*.{md,json,txt,yaml,yml}``
      - ``<runtime_dir>/runs/**/*.{md,json,jsonl,txt,yaml,yml}``
      - ``<runtime_dir>/{leases,cos_pr_leases}/**/*.{claim,json,lock}``
      - ``<runtime_dir>/{deliverable.md,DONE.json,SHIFT_HANDOFF.{md,json},*_brief.md}``

    Arbitrary source/code files, unconfigured external paths, and non-L1/L2 levels are denied.
    """
    if str(level or "").strip().upper() not in _ALLOWED_COORDINATOR_RUNTIME_LEVELS:
        return False
    resolved = _resolve_target_path(path_str, ws_root)
    if resolved is None:
        return False
    if ws_root is not None and _path_is_within(resolved, ws_root):
        return _is_in_safe_repo_ops_briefs(resolved, ws_root)

    if _is_in_antigravity_brain_scratch(resolved, ws_root):
        return True

    suffix = resolved.suffix.lower()
    for runtime_dir in allowed_dirs:
        if not _is_valid_runtime_root(runtime_dir, ws_root):
            continue
        canon_rt = runtime_dir.resolve(strict=False)
        rel_parts = _relative_parts_within(resolved, canon_rt)
        if rel_parts is None:
            continue
        top = rel_parts[0]
        if len(rel_parts) == 1 and _is_l2_closeout_artifact_name(resolved.name):
            return True
        if len(rel_parts) >= 2:
            if top == "briefs" and suffix in _RUNTIME_DOC_EXTENSIONS:
                return True
            if top == "runs" and suffix in _RUNTIME_RUN_EXTENSIONS:
                return True
            if top in ("leases", "cos_pr_leases") and suffix in _RUNTIME_LEASE_EXTENSIONS:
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
                    f"`fractalpus bus launch-one --level {next_lvl} --role researcher ...`."
                    f' Fix (1 line): `fractalpus bus launch-one --level {next_lvl} --role researcher --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` (or batch via `fractalpus bus launch --manifest <MANIFEST.json>`).',
                    ctx.harness,
                    ws_root=ctx.ws_root,
                    payload=ctx.payload,
                    level=level,
                    active_leases=ctx.active_leases,
                    lease_error=ctx.lease_error,
                )
    return None


def _is_spillover_worktree_for_repo(candidate: Path, repo_root: Path) -> bool:
    """Return True if ``candidate`` is a verified linked worktree or ``<repo>-worktrees/<hash>`` sibling."""
    primary = _resolve_validated_worktree_primary_repo(candidate)
    if primary is not None and _norm_path_key(primary) == _norm_path_key(repo_root):
        return True
    try:
        c = candidate.resolve(strict=False)
        r = repo_root.resolve(strict=False)
        wt_container = c.parent
        expected_name = f"{r.name}-worktrees"
        if (
            wt_container != c
            and os.path.normcase(wt_container.name) == os.path.normcase(expected_name)
            and _norm_path_key(wt_container.parent) == _norm_path_key(r.parent)
            and c.name not in ("", ".", "..")
        ):
            return True
    except (OSError, ValueError):
        pass
    return False


def _resolve_primary_repo_root(ws_root: Path) -> Path:
    """Resolve the primary repository root for ``ws_root`` (linked worktree or repo subdir)."""
    git_root = _find_git_root(ws_root)
    if git_root is not None:
        primary = _resolve_validated_worktree_primary_repo(git_root)
        if primary is not None:
            return primary
        if (git_root / ".git").is_dir():
            return git_root
    try:
        return ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return ws_root


def _is_broad_worktree_path(resolved: Path, ws_root: Path | None) -> bool:
    """Return True if ``resolved`` is filesystem root, home, temp dir, or encloses ``ws_root``."""
    import tempfile

    if resolved.parent == resolved:
        return True
    try:
        home_resolved = Path.home().resolve(strict=False)
        if _norm_path_key(resolved) == _norm_path_key(home_resolved):
            return True
    except (OSError, RuntimeError, ValueError):
        pass
    try:
        tmp_resolved = Path(tempfile.gettempdir()).resolve(strict=False)
        if _norm_path_key(resolved) == _norm_path_key(tmp_resolved):
            return True
    except (OSError, ValueError):
        pass
    return bool(ws_root is not None and _path_is_within(ws_root, resolved))


def _resolve_configured_worktree_root(ws_root: Path | None) -> Path | None:
    """Resolve configured ``paths.worktree_root`` fail-closed (reject broad/enclosing roots)."""
    if ws_root is None:
        return None
    try:
        paths = _get_config_loader().resolve_paths(cwd=str(ws_root))
    except Exception:
        return None
    if not isinstance(paths, dict):
        return None
    raw = paths.get("worktree_root")
    if not isinstance(raw, str) or not raw.strip():
        return None
    resolved = _resolve_target_path(raw.strip(), ws_root)
    if resolved is None or _is_broad_worktree_path(resolved, ws_root):
        return None
    return resolved


def _resolve_registered_sniper_worktree(
    payload: dict[str, Any] | None,
    ws_root: Path | None,
) -> Path | None:
    """Resolve registered sniper ``worktree_path`` / ``worktreePath`` fail-closed."""
    card = _resolve_shift_card_dict(payload, ws_root) if isinstance(payload, dict) else None
    sources: list[dict[str, Any]] = []
    if isinstance(card, dict):
        sources.append(card)
    if isinstance(payload, dict):
        sources.append(payload)
    for src in sources:
        for key in ("worktree_path", "worktreePath"):
            raw = src.get(key)
            if isinstance(raw, str) and raw.strip():
                resolved = _resolve_target_path(raw.strip(), ws_root)
                if resolved is None or _is_broad_worktree_path(resolved, ws_root):
                    continue
                return resolved
    return None


def _find_spillover_worktree_root_for_path(
    resolved: Path,
    ws_root: Path,
    *,
    payload: dict[str, Any] | None = None,
) -> Path | None:
    """Return the spillover or linked worktree root containing ``resolved`` when tied to ``ws_root``."""
    try:
        canon_ws = ws_root.resolve(strict=False)
        canon_path = resolved.resolve(strict=False)
    except (OSError, ValueError):
        return None
    if _path_is_within(canon_path, canon_ws):
        return canon_ws
    primary_repo = _resolve_primary_repo_root(canon_ws)
    configured_wt_root = _resolve_configured_worktree_root(canon_ws)
    registered_wt = _resolve_registered_sniper_worktree(payload, canon_ws)

    primary_parent = primary_repo.parent
    expected_container = os.path.normcase(f"{primary_repo.name}-worktrees")
    ws_is_linked = _resolve_validated_worktree_primary_repo(canon_ws) is not None
    ws_is_spillover = ws_is_linked or (
        canon_ws.parent != canon_ws
        and os.path.normcase(canon_ws.parent.name) == expected_container
        and _norm_path_key(canon_ws.parent.parent) == _norm_path_key(primary_parent)
    )

    for anc in canon_path.parents:
        if anc == anc.parent:
            break
        # 1. Real .git marker: verify it is a genuine linked worktree of primary_repo.
        if (anc / ".git").exists() or (anc / ".git").is_symlink():
            linked_primary = _resolve_validated_worktree_primary_repo(anc)
            if (
                linked_primary is not None
                and _norm_path_key(linked_primary) == _norm_path_key(primary_repo)
            ):
                return anc
            # Fail-closed: never allow a foreign git repo or spoofed .git file.
            break
        # 2. Legacy sibling <primary_repo.name>-worktrees/<wt_name> (non-git spillover only).
        if (
            not ws_is_spillover
            and anc.parent != anc
            and os.path.normcase(anc.parent.name) == expected_container
            and _norm_path_key(anc.parent.parent) == _norm_path_key(primary_parent)
            and anc.name not in ("", ".", "..")
        ):
            return anc
        # 3. Configured paths.worktree_root/<wt_name>: require explicit registration when non-git.
        if (
            configured_wt_root is not None
            and anc.parent != anc
            and _norm_path_key(anc.parent) == _norm_path_key(configured_wt_root)
            and anc.name not in ("", ".", "..")
        ):
            if registered_wt is not None and _norm_path_key(anc) == _norm_path_key(registered_wt):
                return anc
            continue
        # 4. Explicitly registered sniper worktree_path (no foreign .git marker above it).
        if registered_wt is not None and _norm_path_key(anc) == _norm_path_key(registered_wt):
            return anc
    return None


def _resolve_active_sniper_worktree_root(
    ws_root: Path | None,
    payload: dict[str, Any] | None = None,
) -> Path | None:
    """Return the active spillover worktree root from ``payload['cwd']`` when linked to ``ws_root``."""
    if ws_root is None:
        return None
    try:
        canon_ws = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict):
        raw_cwd = payload.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path = _resolve_target_path(raw_cwd, canon_ws)
            if cwd_path is not None and not _path_is_within(cwd_path, canon_ws):
                wt_root = _find_spillover_worktree_root_for_path(cwd_path, canon_ws, payload=payload)
                if wt_root is not None:
                    return wt_root
    return canon_ws


def _sniper_edit_tracking_key(
    raw_target: str,
    ws_root: Path | None,
    payload: dict[str, Any] | None = None,
) -> str:
    """Return a canonical, case-normalized key for sniper ``edited_files`` deduplication."""
    cleaned = _strip_extended_length_prefix(raw_target).strip()
    if not cleaned:
        return ""
    if ws_root is not None:
        active_root = _resolve_active_sniper_worktree_root(ws_root, payload) or ws_root
        target_path = _resolve_target_path(cleaned, active_root)
        if target_path is not None:
            wt_root = (
                active_root
                if _path_is_within(target_path, active_root)
                else _find_spillover_worktree_root_for_path(target_path, ws_root, payload=payload)
            )
            if wt_root is not None:
                rel = _normalize_rel_path_within(str(target_path), wt_root)
                if rel is not None:
                    return rel
            return os.path.normcase(os.path.normpath(str(target_path))).replace("\\", "/")
    return os.path.normcase(os.path.normpath(cleaned)).replace("\\", "/")


def _normalize_rel_path_within(raw_path: str, root: Path) -> str | None:
    """Return forward-slash canonical relative path (normcase-safe) iff strictly inside ``root``."""
    cleaned = _strip_extended_length_prefix(raw_path).strip()
    if not cleaned:
        return None
    try:
        canon_root = root.resolve(strict=False)
    except (OSError, ValueError):
        return None
    resolved = _resolve_target_path(cleaned, canon_root)
    if resolved is None:
        return None
    if not _path_is_within(resolved, canon_root):
        return None
    if _norm_path_key(resolved) == _norm_path_key(canon_root):
        return None
    parts = _relative_parts_within(resolved, canon_root)
    if not parts:
        return None
    return "/".join(parts)


def _resolve_canonical_within_worktree(raw_path: str, ws_root: Path | None) -> Path | None:
    """Resolve ``raw_path`` canonically and return it iff it lies strictly inside ``ws_root``."""
    if ws_root is None:
        return None
    cleaned = _strip_extended_length_prefix(raw_path).strip()
    if not cleaned:
        return None
    try:
        canon_ws = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return None
    resolved = _resolve_target_path(cleaned, canon_ws)
    if resolved is None:
        return None
    if not _path_is_within(resolved, canon_ws):
        return None
    if _norm_path_key(resolved) == _norm_path_key(canon_ws):
        return None
    return resolved


def _is_sniper_closeout_artifact(
    raw_target: str,
    ws_root: Path | None,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Return True iff ``raw_target`` is a sniper closeout artifact in its own ``output_dir`` or ``.ops/``."""
    cleaned_target = _strip_extended_length_prefix(raw_target).strip()
    if not cleaned_target:
        return False
    basename_low = Path(cleaned_target.replace("\\", "/")).name.strip().lower()
    if basename_low not in _SNIPER_CLOSEOUT_BASENAMES:
        return False

    active_root = _resolve_active_sniper_worktree_root(ws_root, payload) or ws_root
    target_path = _resolve_target_path(cleaned_target, active_root)
    if target_path is None:
        return False

    card = _resolve_shift_card_dict(payload, ws_root) if isinstance(payload, dict) else None
    sources: list[dict[str, Any]] = []
    if isinstance(card, dict):
        sources.append(card)
    if isinstance(payload, dict):
        sources.append(payload)

    for src in sources:
        for dir_key in ("output_dir", "artifact_dir"):
            raw_dir = src.get(dir_key)
            if isinstance(raw_dir, str) and raw_dir.strip():
                resolved_dir = _resolve_target_path(raw_dir.strip(), active_root)
                if resolved_dir is not None and _path_is_within(target_path, resolved_dir):
                    return True
        raw_sentinel = src.get("done_sentinel")
        if isinstance(raw_sentinel, str) and raw_sentinel.strip():
            resolved_sentinel = _resolve_target_path(raw_sentinel.strip(), active_root)
            if resolved_sentinel is not None and (
                _norm_path_key(target_path) == _norm_path_key(resolved_sentinel)
                or _path_is_within(target_path, resolved_sentinel.parent)
            ):
                return True

    candidate_roots: list[Path] = []
    for root_cand in (active_root, ws_root):
        if root_cand is not None:
            candidate_roots.append(root_cand)
            primary = _resolve_validated_worktree_primary_repo(root_cand)
            if primary is not None:
                candidate_roots.append(primary)

    for root in candidate_roots:
        try:
            canon_root = root.resolve(strict=False)
        except (OSError, ValueError):
            continue
        ops_dir = canon_root / ".ops"
        if ops_dir.is_symlink():
            continue
        try:
            ops_resolved = ops_dir.resolve(strict=False)
        except (OSError, ValueError):
            continue
        if os.path.normcase(os.path.normpath(str(ops_resolved))) != os.path.normcase(
            os.path.normpath(str(ops_dir))
        ):
            continue
        if _path_is_within(target_path, ops_resolved):
            return True

    return False


def _is_target_in_declared_sniper_files(
    raw_target: str,
    sniper_files: list[str],
    ws_root: Path | None,
    *,
    payload: dict[str, Any] | None = None,
    allow_globs: bool = False,
) -> bool:
    """Return True iff ``raw_target`` resolves inside the active worktree and matches a declared sniper file."""
    if _is_sniper_closeout_artifact(raw_target, ws_root, payload):
        return True
    if ws_root is None or not sniper_files:
        return False
    cleaned_target = _strip_extended_length_prefix(raw_target).strip()
    if not cleaned_target:
        return False

    active_root = _resolve_active_sniper_worktree_root(ws_root, payload) or ws_root
    target_path = _resolve_target_path(cleaned_target, active_root)
    if target_path is None:
        return False

    target_root: Path | None = None
    if _path_is_within(target_path, active_root):
        target_root = active_root
    else:
        wt_root = _find_spillover_worktree_root_for_path(target_path, ws_root, payload=payload)
        if wt_root is not None:
            target_root = wt_root
    if target_root is None:
        return False

    target_rel = _normalize_rel_path_within(str(target_path), target_root)
    if target_rel is None:
        return False

    entry_roots: list[Path] = [target_root]
    try:
        canon_ws = ws_root.resolve(strict=False)
        if _norm_path_key(canon_ws) != _norm_path_key(target_root):
            entry_roots.append(canon_ws)
    except (OSError, ValueError):
        pass
    ws_git_root = _find_git_root(ws_root)
    ws_primary = _resolve_validated_worktree_primary_repo(ws_git_root)
    if ws_primary is not None and all(_norm_path_key(ws_primary) != _norm_path_key(r) for r in entry_roots):
        entry_roots.append(ws_primary)
    wt_git_root = _find_git_root(target_root)
    wt_primary = _resolve_validated_worktree_primary_repo(wt_git_root)
    if wt_primary is not None and all(_norm_path_key(wt_primary) != _norm_path_key(r) for r in entry_roots):
        entry_roots.append(wt_primary)

    glob_patterns: list[str] = []
    for entry in sniper_files:
        if not isinstance(entry, str):
            continue
        cleaned_entry = _strip_extended_length_prefix(entry).strip()
        if not cleaned_entry:
            continue
        if allow_globs and any(ch in cleaned_entry for ch in ("*", "?", "[")):
            glob_patterns.append(cleaned_entry)
            continue
        for root in entry_roots:
            entry_rel = _normalize_rel_path_within(cleaned_entry, root)
            if entry_rel is not None and entry_rel == target_rel:
                return True
    if glob_patterns:
        return _matches_any_glob(target_rel, glob_patterns, None)
    return False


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
        allowed_dirs = _resolve_trusted_coordinator_dirs(payload, ws_root)
        if not extracted_targets:
            msg = build_guard_message(
                level, "direct_edit", f"{tool_name} (missing target path)", topo
            )
            return _deny_with_lease_escalation(
                msg, harness, ws_root=ws_root, payload=payload,
                level=level, active_leases=ctx.active_leases, lease_error=ctx.lease_error,
            )
        if level == "L0":
            for target in extracted_targets:
                if _is_l0_restricted_plan_non_md(target, ws_root):
                    return _deny_response(
                        build_guard_message(level, "direct_edit", target, topo), harness
                    )
        if level == "L1":
            l1_is_sniper, l1_sniper_files = _resolve_sniper_context(payload, ws_root)
            if l1_is_sniper:
                l1_product_target_pairs: list[tuple[str, str]] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                        continue
                    if _is_allowed_coordinator_runtime_artifact(
                        target, ws_root, allowed_dirs, level=level
                    ):
                        continue
                    if _is_sniper_closeout_artifact(target, ws_root, payload):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        l1_product_target_pairs.append((target, norm_target))
                l1_product_targets = [norm for _, norm in l1_product_target_pairs]
                if not l1_product_targets:
                    return _allow_response(harness)
                if l1_sniper_files:
                    for raw_target, norm_target in l1_product_target_pairs:
                        if not _is_target_in_declared_sniper_files(
                            raw_target,
                            l1_sniper_files,
                            ws_root,
                            payload=payload,
                            allow_globs=True,
                        ):
                            return _deny_response(
                                f"HARD BLOCK: Sniper L1 edit '{norm_target}' is not in declared sniper_files.",
                                harness,
                            )

                    def _track_l1_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = [
                            _sniper_edit_tracking_key(str(f), ws_root, payload)
                            for f in (st.get("edited_files") or [])
                            if f
                        ]
                        for raw_t, norm_target in l1_product_target_pairs:
                            key = _sniper_edit_tracking_key(raw_t, ws_root, payload) or norm_target
                            if key not in edited_files:
                                edited_files.append(key)
                        if sniper_max_files is not None and len(edited_files) > sniper_max_files:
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
        if level == "L2":
            l2_is_sniper, l2_sniper_files = _resolve_sniper_context(payload, ws_root)
            if l2_is_sniper:
                l2_product_target_pairs: list[tuple[str, str]] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                        continue
                    if _is_allowed_coordinator_runtime_artifact(
                        target, ws_root, allowed_dirs, level=level
                    ):
                        continue
                    if _is_sniper_closeout_artifact(target, ws_root, payload):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        l2_product_target_pairs.append((target, norm_target))
                if not l2_product_target_pairs:
                    return _allow_response(harness)
                l2_declared_scope = _collect_declared_sniper_scope(payload, ws_root, l2_sniper_files)
                if not l2_declared_scope:
                    return _deny_response(
                        f"HARD BLOCK: Sniper L2 edit '{l2_product_target_pairs[0][1]}' denied "
                        "(missing/empty declared sniper_files/owned_globs).",
                        harness,
                    )
                for raw_target, norm_target in l2_product_target_pairs:
                    if not _is_target_in_declared_sniper_files(
                        raw_target,
                        l2_declared_scope,
                        ws_root,
                        payload=payload,
                        allow_globs=True,
                    ):
                        return _deny_response(
                            f"HARD BLOCK: Sniper L2 edit '{norm_target}' is not in declared sniper_files/owned_globs.",
                            harness,
                        )

                def _track_l2_forbid_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                    edited_files = [
                        _sniper_edit_tracking_key(str(f), ws_root, payload)
                        for f in (st.get("edited_files") or [])
                        if f
                    ]
                    for raw_t, norm_target in l2_product_target_pairs:
                        key = _sniper_edit_tracking_key(raw_t, ws_root, payload) or norm_target
                        if key not in edited_files:
                            edited_files.append(key)
                    if sniper_max_files is not None and len(edited_files) > sniper_max_files:
                        return False, (
                            f"HARD BLOCK: Sniper L2 edit cap exceeded ({len(edited_files)} > {sniper_max_files} files). "
                            "Delegate via `fractalpus bus launch-one --level L3`."
                        )
                    st["edited_files"] = edited_files
                    return True, None

                _, l2_forbid_sniper_deny = _modify_l2_state(payload, _track_l2_forbid_sniper_edit)
                if l2_forbid_sniper_deny is not None:
                    return _deny_response(l2_forbid_sniper_deny, harness)
                return _allow_response(harness)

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
                if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                    continue
                if _is_allowed_coordinator_runtime_artifact(
                    target, ws_root, allowed_dirs, level=level
                ):
                    continue
                if _strip_extended_length_prefix(target).strip():
                    product_targets.append(target)

            def _is_critical_gov_target(raw_t: str) -> bool:
                if _is_critical_governance_path(raw_t, ws_root):
                    return True
                if ws_root is not None:
                    active_root = _resolve_active_sniper_worktree_root(ws_root, payload) or ws_root
                    target_path = _resolve_target_path(raw_t, active_root)
                    if target_path is not None:
                        wt_root = (
                            active_root
                            if _path_is_within(target_path, active_root)
                            else _find_spillover_worktree_root_for_path(
                                target_path, ws_root, payload=payload
                            )
                        )
                        if wt_root is not None and _is_critical_governance_path(
                            str(target_path), wt_root
                        ):
                            return True
                return False

            if (
                allowed_sniper_globs
                and product_targets
                and (sniper_max_files is None or len(product_targets) <= sniper_max_files)
                and all(
                    _is_target_in_declared_sniper_files(
                        raw_target,
                        allowed_sniper_globs,
                        ws_root,
                        payload=payload,
                        allow_globs=True,
                    )
                    and not _is_critical_gov_target(raw_target)
                    for raw_target in product_targets
                )
            ):
                return _allow_response(harness)

        for target in extracted_targets:
            if _is_allowed_l0_plan_artifact(target, ws_root, level=level):
                continue
            if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                continue
            if _is_allowed_coordinator_runtime_artifact(
                target, ws_root, allowed_dirs, level=level
            ):
                continue
            if _is_allowed_l0_runtime_lease(target, ws_root, allowed_dirs, level=level):
                continue
            return _deny_response(build_guard_message(level, "direct_edit", target, topo), harness)
        return _allow_response(harness)

    if _is_swarm_add(tool_name, args):
        l2_sprint_ok = level == "L2" and _is_adaptive_sprint_allowed(payload, ws_root, topo, [])
        next_lvl = _target_level_for(level, topo)
        fix_hint = (
            f' Fix (1 line): `fractalpus bus launch-one --level {next_lvl} --role builder --slot <slot> --title "<t>" --epic <E> --issue <I> --brief-file <f>` '
            "(or batch via `fractalpus bus launch --manifest <MANIFEST.json>`)."
        )
        if level in _HARD_BLOCK_SWARM_ADD_LEVELS:
            return _deny_response(build_guard_message(level, "swarm_add", "swarm:add", topo) + fix_hint, harness)
        if _is_strict_org_bus_law(ctx.law_val) and not l2_sprint_ok:
            return _deny_response(build_guard_message(level, "swarm_add", "swarm:add", topo) + fix_hint, harness)
        if level == "L2" and ctx.l2_mode == "strict" and not l2_sprint_ok:
            return _deny_response(_build_l2_strict_swarm_add_block_message(topo) + fix_hint, harness)

    if level == "L3":
        if _is_swarm_add(tool_name, args) or _is_invoke_subagent(tool_name):
            def _inc_l3_sub(st: dict[str, Any]) -> tuple[bool, None]:
                st["subagent_spawns"] = int(st.get("subagent_spawns") or 0) + 1
                return True, None

            _modify_l2_state(payload, _inc_l3_sub)
        elif is_direct_edit and extracted_targets:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            l3_is_sniper, l3_sniper_files = _resolve_sniper_context(payload, ws_root)
            if l3_is_sniper:
                l3_sniper_target_pairs: list[tuple[str, str]] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                        continue
                    if _is_sniper_closeout_artifact(target, ws_root, payload):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        l3_sniper_target_pairs.append((target, norm_target))
                if not l3_sniper_target_pairs:
                    return _allow_response(harness)
                declared_scope = _collect_declared_sniper_scope(payload, ws_root, l3_sniper_files)
                if not declared_scope:
                    return _deny_response(
                        f"HARD BLOCK: Direct L3 sniper edit '{l3_sniper_target_pairs[0][1]}' denied "
                        "(missing/empty declared sniper_files/owned_globs).",
                        harness,
                    )
                for raw_target, norm_target in l3_sniper_target_pairs:
                    if not _is_target_in_declared_sniper_files(
                        raw_target,
                        declared_scope,
                        ws_root,
                        payload=payload,
                        allow_globs=True,
                    ):
                        return _deny_response(
                            f"HARD BLOCK: Direct L3 sniper edit '{norm_target}' is outside declared "
                            "sniper_files/owned_globs.",
                            harness,
                        )

                def _track_l3_sniper_edit(st: dict[str, Any]) -> tuple[bool, None]:
                    edited_files = [
                        _sniper_edit_tracking_key(str(f), ws_root, payload)
                        for f in (st.get("edited_files") or [])
                        if f
                    ]
                    for raw_t, norm_target in l3_sniper_target_pairs:
                        key = _sniper_edit_tracking_key(raw_t, ws_root, payload) or norm_target
                        if key not in edited_files:
                            edited_files.append(key)
                    st["edited_files"] = edited_files
                    return True, None

                _modify_l2_state(payload, _track_l3_sniper_edit)
                return _allow_response(harness)

            l3_product_targets: list[str] = []
            for target in extracted_targets:
                if is_allowed_coordinator_path(target, allowed_globs, ws_root):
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
            allowed_dirs = _resolve_trusted_coordinator_dirs(payload, ws_root)
            soft_limit = int(topo.get("l2_direct_edit_soft_limit", 2))
            product_target_pairs: list[tuple[str, str]] = []
            for target in extracted_targets:
                if is_allowed_coordinator_path(target, allowed_globs, ws_root):
                    continue
                if _is_allowed_coordinator_runtime_artifact(
                    target, ws_root, allowed_dirs, level=level
                ):
                    continue
                cands = _candidate_paths(target, ws_root)
                norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                if norm_target:
                    product_target_pairs.append((target, norm_target))
            product_targets = [norm for _, norm in product_target_pairs]
            if product_targets:
                if _is_adaptive_sprint_allowed(payload, ws_root, topo, product_targets):
                    return _allow_response(harness)
                is_sniper, sniper_files = _resolve_sniper_context(payload, ws_root)
                if is_sniper:
                    sniper_product_pairs = [
                        (raw_t, norm_t)
                        for raw_t, norm_t in product_target_pairs
                        if not _is_sniper_closeout_artifact(raw_t, ws_root, payload)
                    ]
                    if not sniper_product_pairs:
                        return _allow_response(harness)
                    sniper_product_targets = [norm for _, norm in sniper_product_pairs]
                    declared_scope = _collect_declared_sniper_scope(payload, ws_root, sniper_files)
                    if not declared_scope:
                        return _deny_response(
                            f"HARD BLOCK: Sniper L2 edit '{sniper_product_targets[0]}' denied "
                            "(missing/empty declared sniper_files/owned_globs).",
                            harness,
                        )
                    for raw_target, norm_target in sniper_product_pairs:
                        if not _is_target_in_declared_sniper_files(
                            raw_target,
                            declared_scope,
                            ws_root,
                            payload=payload,
                            allow_globs=True,
                        ):
                            return _deny_response(
                                f"HARD BLOCK: Sniper L2 edit '{norm_target}' is not in declared sniper_files/owned_globs.",
                                harness,
                            )
                    effective_cap = sniper_max_files

                    def _track_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = [
                            _sniper_edit_tracking_key(str(f), ws_root, payload)
                            for f in (st.get("edited_files") or [])
                            if f
                        ]
                        concern_buckets = list(st.get("concern_buckets") or [])
                        for raw_t, norm_target in sniper_product_pairs:
                            key = _sniper_edit_tracking_key(raw_t, ws_root, payload) or norm_target
                            if key not in edited_files:
                                edited_files.append(key)
                            bucket = _classify_concern_bucket(key)
                            if bucket and bucket not in concern_buckets:
                                concern_buckets.append(bucket)
                        if effective_cap is not None and len(edited_files) > effective_cap:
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
