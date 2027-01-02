"""Worktree pool resolution, cold-start shift cards, and Ghost Hands lane leases."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _resolve_lane_worktree_pool(
    repo_root: str | pathlib.Path | None,
    *,
    slot: str = "default",
    worker_id: str = "",
    execution_id: str = "",
    disabled: bool = False,
) -> dict[str, Any] | None:
    """Allocate only for spillover or an explicitly configured pool."""
    if disabled or not repo_root:
        return None
    from fractalpus.bus.worktree_pool import resolve_worktree_pool_plan
    from fractalpus.infra.volume_pool import POOL_ROOT_OVERRIDE_ENV

    # A coordinator's cache overrides must not pin children to its volume.
    env = os.environ.copy()
    for key in ("CARGO_TARGET_DIR", "BLOOD_CACHE_DIR"):
        env.pop(key, None)
    plan = resolve_worktree_pool_plan(
        repo_root, slot=slot, worker_id=worker_id or uuid.uuid4().hex,
        execution_id=execution_id, env=env, record_telemetry=False,
    )
    if plan.get("spilled_over") or env.get(POOL_ROOT_OVERRIDE_ENV, "").strip():
        return plan
    return None


def _run_git_for_sniper(cmd: list[str], *, run_cmd: Any = None) -> tuple[int, str, str]:
    if run_cmd is not None:
        res = run_cmd(cmd)
        if isinstance(res, tuple) and len(res) == 3:
            return int(res[0]), str(res[1] or ""), str(res[2] or "")
        return (
            int(getattr(res, "returncode", 1)),
            str(getattr(res, "stdout", "") or ""),
            str(getattr(res, "stderr", "") or ""),
        )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")


def _provision_sniper_worktree(
    repo_root: str | pathlib.Path | None,
    *,
    slot: str = "sniper",
    base_ref: str | None = None,
    run_cmd: Any = None,
) -> dict[str, Any] | None:
    """Auto-provision a clean linked git worktree for a 1-hop sniper launch.

    Fails open (returns ``None``) if ``repo_root`` is not a git repository or
    has no commits yet, so non-git directories never crash launch.
    """
    if not repo_root:
        return None
    root_path = pathlib.Path(repo_root).expanduser().resolve()
    if not root_path.exists():
        return None

    rc, out, _ = _run_git_for_sniper(
        ["git", "-C", str(root_path), "rev-parse", "--show-toplevel"],
        run_cmd=run_cmd,
    )
    if rc != 0 or not out.strip():
        return None
    top_level = pathlib.Path(out.strip()).resolve()

    resolved_base = str(base_ref or "").strip()
    if not resolved_base:
        for candidate in ("origin/main", "HEAD"):
            c_rc, _, _ = _run_git_for_sniper(
                ["git", "-C", str(top_level), "rev-parse", "--verify", "--quiet", candidate],
                run_cmd=run_cmd,
            )
            if c_rc == 0:
                resolved_base = candidate
                break
    if not resolved_base:
        return None

    safe_slot = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(slot or "sniper")).strip("-.").lower()[:48] or "sniper"
    dest_path = top_level.parent / f"{top_level.name}-wt-sniper-{safe_slot}"
    branch_name = f"sniper/{safe_slot}"
    if dest_path.exists():
        suffix = uuid.uuid4().hex[:6]
        dest_path = top_level.parent / f"{top_level.name}-wt-sniper-{safe_slot}-{suffix}"
        branch_name = f"sniper/{safe_slot}-{suffix}"

    # Fast path: claim a pre-warmed worktree from the speculative pool before falling back to full checkout.
    try:
        from fractalpus.bus.speculative_worktree_prewarmer import claim_prewarmed_slot

        claimed = claim_prewarmed_slot(
            top_level,
            branch=branch_name,
            target_slot=str(slot or "sniper"),
            base_ref=resolved_base,
            run_cmd=run_cmd,
        )
    except (ImportError, OSError, RuntimeError, ValueError):
        claimed = None
    if isinstance(claimed, dict) and str(claimed.get("worktree_path") or "").strip():
        return {
            "worktree_path": str(claimed["worktree_path"]),
            "branch": str(claimed.get("branch") or branch_name),
            "base_ref": str(claimed.get("base_ref") or resolved_base),
            "repo_root": str(top_level),
            "slot": str(slot or "sniper"),
            "auto_provisioned": True,
            "prewarmed": True,
            "slot_id": str(claimed.get("slot_id") or ""),
            "shell_exports": {"powershell": "", "bash": ""},
        }

    wt_rc, _, _ = _run_git_for_sniper(
        ["git", "-C", str(top_level), "worktree", "add", "-B", branch_name, str(dest_path), resolved_base],
        run_cmd=run_cmd,
    )
    if wt_rc != 0:
        # Retry once with a unique suffix in case the branch is already checked out in another worktree.
        suffix = uuid.uuid4().hex[:6]
        dest_path = top_level.parent / f"{top_level.name}-wt-sniper-{safe_slot}-{suffix}"
        branch_name = f"sniper/{safe_slot}-{suffix}"
        wt_rc, _, _ = _run_git_for_sniper(
            ["git", "-C", str(top_level), "worktree", "add", "-B", branch_name, str(dest_path), resolved_base],
            run_cmd=run_cmd,
        )
        if wt_rc != 0:
            return None

    return {
        "worktree_path": str(dest_path),
        "branch": branch_name,
        "base_ref": resolved_base,
        "repo_root": str(top_level),
        "slot": str(slot or "sniper"),
        "auto_provisioned": True,
        "shell_exports": {"powershell": "", "bash": ""},
    }


def validate_sniper_files_for_root(
    sniper_files: list[str],
    repo_root: pathlib.Path | str | None,
) -> list[str]:
    """Validate normalized sniper target files against ``repo_root``."""
    effective_root = (
        pathlib.Path(repo_root) if repo_root else pathlib.Path.cwd()
    ).expanduser().resolve()
    validated: list[str] = []
    for raw_sf in sniper_files:
        sf = str(raw_sf or "").strip().replace("\\", "/")
        if not sf:
            continue
        sf_path = pathlib.PurePosixPath(sf)
        if sf_path.is_absolute() or re.match(r"^[a-zA-Z]:", sf):
            raise ValueError(f"Sniper target file must be repo-relative, not absolute: {sf}")
        if ".." in sf_path.parts:
            raise ValueError(f"Sniper target file must not contain '..' traversal: {sf}")
        candidate = (effective_root / sf).resolve()
        if not candidate.is_relative_to(effective_root):
            raise ValueError(
                f"Sniper target file escapes repo_root ({effective_root}): {sf}"
            )
        if not any(ch in sf for ch in ("*", "?", "[")) and not candidate.exists():
            raise ValueError(
                f"Sniper target file does not exist under repo_root ({effective_root}): {sf}"
            )
        validated.append(sf)
    return validated


def _write_cold_start_shift_card(
    ob: Any,
    *,
    conversation_id: str,
    level: str,
    role: str,
    slot: str = "",
    title: str = "",
    parent_conversation_id: str = "",
    workspace_root: pathlib.Path | str | None = None,
    shifts_dir: str = "",
    no_central_index: bool = False,
    sniper: bool = False,
    owned_globs: list[str] | tuple[str, ...] | None = None,
    **extra_card_fields: Any,
) -> list[pathlib.Path]:
    """Write a minimal shift card to `<shifts_dir>/active/<cid>.json` immediately after CreateConversation.

    Ensures Turn 0 hooks (`resolve_caller_level`) read the accurate level/role even
    before full PCP card minting, hash rendering, and routing receipts complete.
    Fail-open so a card write warning never aborts an already-created conversation.
    """
    cid = str(conversation_id or "").strip()
    if not cid:
        return []
    targets: list[pathlib.Path] = []
    if shifts_dir:
        targets.append(pathlib.Path(shifts_dir))
    if not no_central_index:
        ws = pathlib.Path(workspace_root) if workspace_root else pathlib.Path.cwd()
        targets.append(ws / ".ops" / "shifts")
        try:
            resolve_sd = getattr(getattr(ob, "pcp_engine", None), "resolve_shifts_dir", None)
            if callable(resolve_sd):
                resolved = resolve_sd(ws_root=ws, explicit_shifts_dir=shifts_dir or None)
                if resolved is not None:
                    targets.append(pathlib.Path(resolved))
        except Exception:
            pass
    card: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": cid,
        "level": str(level or "").strip().upper(),
        "role": str(role or "").strip().lower(),
        "slot": str(slot or "").strip(),
        "title": str(title or "").strip(),
        "parent_conversation_id": str(parent_conversation_id or "").strip(),
        "status": "active",
        "cold_start": True,
        "sniper": bool(sniper),
        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if workspace_root:
        card["workspace_root"] = str(workspace_root)
    if owned_globs is not None:
        card["owned_globs"] = [str(g) for g in owned_globs]
    for extra_key, extra_val in extra_card_fields.items():
        if extra_val is None or extra_key in card:
            continue
        try:
            json.dumps(extra_val)
        except (TypeError, ValueError):
            continue
        card[extra_key] = extra_val
    written: list[pathlib.Path] = []
    seen: set[str] = set()
    atomic_write = getattr(ob, "_atomic_write_json", None)
    for sd in targets:
        try:
            key = os.path.normcase(os.path.abspath(str(sd)))
        except OSError:
            key = str(sd)
        if key in seen:
            continue
        seen.add(key)
        try:
            if sd.name.lower() == "active":
                out_path = sd / f"{cid}.json"
            else:
                try:
                    from fractalpus.bus.self_cleaning_lease import (
                        active_shift_card_path,
                    )

                    out_path = active_shift_card_path(sd, cid)
                except Exception:
                    out_path = sd / "active" / f"{cid}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if callable(atomic_write):
                atomic_write(out_path, card)
            else:
                tmp = out_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
                tmp.replace(out_path)
            written.append(out_path)
        except Exception:
            pass
    return written


def _worker_setup(plan: dict[str, Any]) -> str:
    # CreateConversation transports text only. Scope setup to each worker shell.
    path = plan["worktree_path"]
    ps_path = path.replace("'", "''")
    sh_path = shlex.quote(path)
    exports = plan.get("shell_exports") or {}
    ps_exp = str(exports.get("powershell") or "").strip()
    sh_exp = str(exports.get("bash") or "").strip()
    ps_body = f"Set-Location -LiteralPath '{ps_path}' -ErrorAction Stop" + (f"\n{ps_exp}" if ps_exp else "")
    sh_body = f"cd -- {sh_path} || exit 1" + (f"\n{sh_exp}" if sh_exp else "")
    return (
        "Use this workspace and environment for every command. Run the setup for your shell first.\n"
        f"```powershell\n{ps_body}\n```\n"
        f"```bash\n{sh_body}\n```\n"
    )


def _format_lane_pool_brief_section(plan: dict[str, Any] | None) -> str:
    """Format a concise Markdown worktree/cache pool section for a lane brief."""
    if not isinstance(plan, dict) or not plan:
        return ""
    try:
        from fractalpus.bus.worktree_pool import format_pool_brief_section

        rendered = format_pool_brief_section(plan)
        if isinstance(rendered, str) and rendered.strip():
            return rendered.strip()
    except ImportError:
        pass
    except Exception:
        pass

    env_vars = plan.get("env_vars") if isinstance(plan.get("env_vars"), dict) else {}
    selected_volume = str(plan.get("selected_volume") or "").strip()
    worktree_path = str(plan.get("worktree_path") or plan.get("worktree_root") or "").strip()
    branch = str(plan.get("branch") or "").strip()
    cargo_target = str(plan.get("shared_cargo_target_dir") or env_vars.get("CARGO_TARGET_DIR") or "").strip()
    blood_cache = str(plan.get("blood_cache_dir") or env_vars.get("BLOOD_CACHE_DIR") or "").strip()
    blood_db = str(plan.get("blood_db_path") or env_vars.get("BLOOD_DB_PATH") or "").strip()

    lines = ["## Worktree & Shared Cache Pool"]
    if selected_volume:
        lines.append(f"- `selected_volume`: `{selected_volume}`")
    if worktree_path:
        lines.append(f"- `worktree_path`: `{worktree_path}`")
    if branch:
        lines.append(f"- `branch`: `{branch}`")
    if cargo_target:
        lines.append(f"- `CARGO_TARGET_DIR`: `{cargo_target}`")
    if blood_cache:
        lines.append(f"- `BLOOD_CACHE_DIR`: `{blood_cache}`")
    if blood_db:
        lines.append(f"- `blood_db_path`: `{blood_db}`")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def allocate_ghost_hands_lane_lease(
    slot: str,
    *,
    surface: str = "hybrid",
    lane_id: str = "",
) -> dict[str, str]:
    """Allocate deterministic, isolated per-lane Ghost Hands lease identifiers."""
    eff_slot = str(slot or "lane")
    eff_surface = str(surface or "hybrid")
    eff_lane = str(lane_id or eff_slot or "default")
    safe_slot = re.sub(r"[^a-zA-Z0-9_-]+", "-", eff_slot).strip("-").lower()[:24] or "lane"
    digest = hashlib.sha256(f"{eff_slot}:{eff_lane}:{eff_surface}".encode()).hexdigest()[:8]
    return {
        "ghost_hands_lease_id": f"gh-{safe_slot}-{digest}",
        "hdesk_name": f"Fractalpus_GH_{safe_slot}_{digest}",
        "tab_group_id": f"gh-tab-{safe_slot}-{digest}",
        "surface": eff_surface,
    }


_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|;\s+|\n+")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_MD_FENCE_LINE_RE = re.compile(r"^\s*```")
_BOILERPLATE_MANAGED_START_RE = re.compile(r"<!--\s*FRACTALPUS:MANAGED:START\s*-->", re.IGNORECASE)
_BOILERPLATE_MANAGED_END_RE = re.compile(r"<!--\s*FRACTALPUS:MANAGED:END\s*-->", re.IGNORECASE)
_BOILERPLATE_HEADING_RE = re.compile(
    r"^(?:"
    r"pre[-\s]?dispatch\s+binding"
    r"|situational\s+capability\s+hints?"
    r"|capability\s+hints?"
    r"|level\s+contract"
    r"|role\s+lens"
    r"|pre[-\s]?flight\s+organism\s+context"
    r"|closeout\s+protocol"
    r"|worktree\s*&\s*shared\s+cache\s+pool"
    r"|ghost\s+hands\s+auto[-\s]?route"
    r"|smart\s*scripts?"
    r"|org\s+constitution"
    r"|organs?\s+by\s+reflex"
    r"|cheat[-\s]?cards?"
    r"|system\s+constitution"
    r"|fractalpus\s+(?:org\s+os|managed|constitution)"
    r")(?:\b|[\s:&—–-])",
    re.IGNORECASE,
)
_BOILERPLATE_LINE_RE = re.compile(
    r"(?:"
    r"\breal-computer-parallel-browser-research\b"
    r"|\bsmart\s*scripts?\s*\(\$0\)\s*:"
    r"|\borgans?\s+by\s+reflex\b"
    r"|\bfractalpus:managed:(?:start|end)\b"
    r")",
    re.IGNORECASE,
)
_EXEMPT_ROLE_RE = re.compile(
    r"(?<![a-z0-9])(?:chief[\s_-]+of[\s_-]+staff|cos|researcher|auditor|verifier|skeptic)(?![a-z0-9])",
    re.IGNORECASE,
)
_EXCLUSION_CLAUSE_RE = re.compile(
    r"\b(?:do\s+not\s+touch|hard\s+boundaries|strict\s+owned\s+files"
    r"|non[-\s]?browser|no\s+browser|without\s+browser"
    r"|no\s+gui|non[-\s]?gui|headless\s+only|cli[-\s]?only"
    r"|no\s+desktop|not\s+a\s+gui)\b",
    re.IGNORECASE,
)
_URL_OR_REPO_PATH_RE = re.compile(
    r"(https?://\S+)|(?<![:/\w])(?:[\w.-]+/)+[\w.*?-]+"
)
_CLI_FLAG_RE = re.compile(r"(?<!\w)--[a-zA-Z0-9][a-zA-Z0-9_-]*")

_EXPLICIT_GHOST_HANDS_RE = re.compile(r"\bghost[\s_-]+hands\b", re.IGNORECASE)
_DESKTOP_APP_RE = re.compile(
    r"\b(?:blender|reaper|photoshop|figma|obs|audacity|ableton|excel|powerpoint"
    r"|keynote|premiere|after\s+effects|davinci|illustrator|gimp|inkscape"
    r"|logic\s+pro|fl\s+studio|pro\s+tools|vscode|cursor|slack|discord"
    r"|spotify|finder|explorer)\b",
    re.IGNORECASE,
)
_DESKTOP_VERB_RE = re.compile(
    r"\b(?:open(?:s|ed|ing)?|launch(?:es|ed|ing)?|click(?:s|ed|ing)?"
    r"|drag(?:s|ged|ging)?|driv(?:e|es|ing)|automat(?:e|es|ed|ing)"
    r"|render(?:s|ed|ing)?|record(?:s|ed|ing)?|captur(?:e|es|ed|ing)"
    r"|typ(?:e|es|ed|ing)|press(?:es|ed|ing)?|hover(?:s|ed|ing)?"
    r"|scroll(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
_DESKTOP_TARGET_RE = re.compile(
    r"\b(?:window|dialog|viewport|timeline|canvas|desktop|screen|gui|app"
    r"|menu|button|toolbar)s?\b",
    re.IGNORECASE,
)
_BROWSER_VERB_RE = re.compile(
    r"\b(?:open(?:s|ed|ing)?|launch(?:es|ed|ing)?|navigat(?:e|es|ed|ing)"
    r"|brows(?:e|es|ed|ing)|click(?:s|ed|ing)?|fill(?:s|ed|ing)?"
    r"|submit(?:s|ted|ting)?|automat(?:e|es|ed|ing)|driv(?:e|es|ing)"
    r"|smoke[-\s]?test(?:s|ed|ing)?|captur(?:e|es|ed|ing)"
    r"|screenshot(?:s|ted|ting)?|record(?:s|ed|ing)?|hover(?:s|ed|ing)?"
    r"|scroll(?:s|ed|ing)?|render(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
_BROWSER_TARGET_RE = re.compile(
    r"(?:https?://|\b(?:chrome|chromium|edge|firefox|safari|browser"
    r"|web\s+app|webapp|website|webpage|checkout|sign-?up|log-?in"
    r"|form|ui|viewport|localhost|visual\s+qa|playwright|tab)s?\b)",
    re.IGNORECASE,
)


def _strip_injected_boilerplate(text: str) -> str:
    """Strip Fractalpus injected boilerplate sections and cheat-card lines before intent parsing."""
    raw = str(text or "")
    if not raw:
        return ""
    kept_lines: list[str] = []
    skip_level = 0
    in_managed_block = False
    in_fence = False

    for line in raw.splitlines():
        if _BOILERPLATE_MANAGED_START_RE.search(line):
            in_managed_block = True
            continue
        if in_managed_block:
            if _BOILERPLATE_MANAGED_END_RE.search(line):
                in_managed_block = False
            continue

        if _MD_FENCE_LINE_RE.match(line):
            in_fence = not in_fence
            if not skip_level:
                kept_lines.append(line)
            continue

        if not in_fence:
            heading = _MD_HEADING_RE.match(line)
            if heading:
                level = len(heading.group(1))
                title = heading.group(2).strip()
                if _BOILERPLATE_HEADING_RE.search(title):
                    skip_level = level
                    continue
                if skip_level and level <= skip_level:
                    skip_level = 0
            elif skip_level:
                continue
        elif skip_level:
            continue

        if _BOILERPLATE_LINE_RE.search(line):
            continue
        kept_lines.append(line)

    return "\n".join(kept_lines).strip()


def _strip_non_intent_text(text: str) -> str:
    """Strip code blocks, exclusion clauses, repo paths/globs, and CLI flags before GUI intent classification."""
    cleaned = _FENCED_CODE_RE.sub(" ", str(text or ""))
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)

    kept_lines: list[str] = []
    for line in cleaned.splitlines():
        clauses = re.split(r"(?<=[.!?])\s+|;\s+", line)
        kept_clauses = [c.strip() for c in clauses if c.strip() and not _EXCLUSION_CLAUSE_RE.search(c)]
        if kept_clauses:
            joined = kept_clauses[0]
            for next_clause in kept_clauses[1:]:
                sep = " " if joined.endswith((".", "!", "?", ";")) else "; "
                joined = f"{joined}{sep}{next_clause}"
            kept_lines.append(joined)
    cleaned = "\n".join(kept_lines)

    cleaned = _URL_OR_REPO_PATH_RE.sub(lambda m: m.group(1) or " ", cleaned)
    cleaned = _CLI_FLAG_RE.sub(" ", cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _is_exempt_role(
    *,
    role: str = "",
    tags: list[str] | tuple[str, ...] = (),
    slot: str = "",
    title: str = "",
) -> bool:
    """Return True when role metadata identifies an exempt non-GUI role."""
    parts = [
        str(role or ""),
        " ".join(str(t) for t in (tags or ()) if str(t).strip()),
        str(slot or ""),
        str(title or ""),
    ]
    return any(_EXEMPT_ROLE_RE.search(p) for p in parts if p.strip())


def _has_clause_verb_target_pair(text: str) -> bool:
    """Return True when an interactive actuation verb and target appear in the same clause."""
    for clause in _CLAUSE_SPLIT_RE.split(text):
        c = clause.strip()
        if not c:
            continue
        if _DESKTOP_VERB_RE.search(c) and _DESKTOP_TARGET_RE.search(c):
            return True
        if _BROWSER_VERB_RE.search(c) and _BROWSER_TARGET_RE.search(c):
            return True
    return False


def _has_genuine_gui_intent(
    sanitized_text: str,
    reflex: dict[str, Any],
    *,
    exempt_role: bool = False,
) -> bool:
    """Require explicit Ghost Hands opt-in, a recognized desktop app, or a same-clause verb+target pair."""
    del reflex
    text = str(sanitized_text or "").strip()
    if not text:
        return False
    if _EXPLICIT_GHOST_HANDS_RE.search(text):
        return True
    if exempt_role:
        if _DESKTOP_APP_RE.search(text) and _DESKTOP_VERB_RE.search(text):
            return True
        return _has_clause_verb_target_pair(text)
    if _DESKTOP_APP_RE.search(text):
        return True
    return _has_clause_verb_target_pair(text)


def enrich_lane_with_ghost_hands_context(
    *,
    prompt_text: str,
    title: str = "",
    tags: list[str] | tuple[str, ...] = (),
    slot: str = "lane",
    lane_id: str = "",
    role: str = "",
) -> tuple[str, dict[str, Any]]:
    """Classify Ghost Hands intent for a lane and attach an isolated lease section if matched."""
    try:
        from fractalpus.do_router import classify_ghost_hands_intent

        stripped_prompt = _strip_injected_boilerplate(prompt_text)
        tag_text = " ".join(str(t) for t in (tags or ()) if str(t).strip())
        combined = "\n".join(
            part
            for part in (str(title or "").strip(), tag_text, stripped_prompt[:800])
            if part
        )
        sanitized = _strip_non_intent_text(combined)
        if not sanitized:
            return "", {}
        exempt = _is_exempt_role(role=role, tags=tags, slot=slot, title=title)
        reflex = classify_ghost_hands_intent(sanitized, use_s1=False)
        if not isinstance(reflex, dict) or not reflex.get("matched"):
            return "", {}
        if not _has_genuine_gui_intent(sanitized, reflex, exempt_role=exempt):
            return "", {}
        surface = str(reflex.get("surface") or "hybrid")
        reason = str(reflex.get("reason") or "")
        preview_recommended = bool(reflex.get("preview_recommended", True))
        lease = _lf().allocate_ghost_hands_lane_lease(slot, surface=surface, lane_id=lane_id)
        gh_meta: dict[str, Any] = {
            "ghost_hands_auto_routed": True,
            "ghost_hands_surface": surface,
            "ghost_hands_reason": reason,
            "ghost_hands_preview_recommended": preview_recommended,
            **lease,
        }
        lines = [
            "### Ghost Hands Auto-Route & Isolated Lane Lease",
            f"- surface={surface}, preview_recommended={preview_recommended}, reason={reason}",
            (
                f"- lease_id={lease['ghost_hands_lease_id']}, "
                f"hdesk_name={lease['hdesk_name']}, "
                f"tab_group_id={lease['tab_group_id']}"
            ),
        ]
        hint = str(reflex.get("hint") or "").strip()
        if hint:
            lines.append(f"- {hint}")
        return "\n".join(lines), gh_meta
    except Exception:
        return "", {}
