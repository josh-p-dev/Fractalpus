"""Portable multi-level full-conversation bus for Fractalpus (L0 -> L1 -> L2 & Shift Rotations).

Zero hardcoded project IDs or repository paths!
Spawns REAL top-level interactive Antigravity conversations via `ConversationService/CreateConversation`
(capable of running their own `/swarm` boards and subagents, pinned strictly to configured models
with banned-model enforcement), watches them reactively at zero LLM token cost, validates
shift-handoff / DONE sentinels, and retires completed conversations cleanly.

Project ID resolution order (fail-closed if none found):
  1. Explicit `--project-id` CLI argument
  2. `ANTIGRAVITY_PROJECT_ID` environment variable
  3. `config_loader` (`.ops/fractalpus.json` or legacy `.ops/ORG_CONFIG.json`) -> `antigravity_project_id`
  4. Manifest `project_id` (for `launch` / `watch`)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402
import gh_board  # noqa: E402

_DEFAULT_L3_MODEL = "gemini-helium-medium"
_DEFAULT_L3_SUBAGENT_MODEL = "gemini-helium-medium"
_DEPTH_EXCEEDED_RE = re.compile(r"^(?:l|level[-_\s]?)?([4-9]|\d{2,})$", re.IGNORECASE)
VALID_BUS_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker")
VALID_DELEGATION_MODES: frozenset[str] = frozenset({"direct_sniper", "mode_a", "mode_b", "hybrid", "none"})
VALID_GRAVEYARD_TRUST_TIERS: frozenset[str] = frozenset({"receipt_verified", "unverified_note"})


def normalize_bus_level(raw: str | None, default: str = "l0") -> str:
    """Normalize level (l0|l1|l2|l3|worker) and hard-reject L4+ (depth > 3) with ValueError."""
    val = str(raw or "").strip().lower()
    if not val:
        return default
    m = _DEPTH_EXCEEDED_RE.match(val)
    if m:
        depth = m.group(1)
        raise ValueError(
            f"Unsupported hierarchy depth {raw!r} (L{depth}): Fractalpus strictly caps depth at L3 "
            "(L0 -> L1 -> L2 -> L3). L4+ is forbidden."
        )
    if val in ("0", "l0", "level0", "level-0", "level_0"):
        return "l0"
    if val in ("1", "l1", "level1", "level-1", "level_1"):
        return "l1"
    if val in ("2", "l2", "level2", "level-2", "level_2"):
        return "l2"
    if val in ("3", "l3", "level3", "level-3", "level_3"):
        return "l3"
    if val in ("worker", "swarm", "swarm_worker", "specialist"):
        return "worker"
    return pcp_engine.normalize_level(raw, default=default)


def _format_level_display(norm_lvl: str) -> str:
    return "worker" if norm_lvl == "worker" else norm_lvl.upper()


def _infer_level_and_role(slot: str = "", tags: list[str] | None = None, title: str = "") -> tuple[str, str]:
    inferred_lvl, inferred_role = pcp_engine.infer_level_and_role(slot=slot, tags=tags, title=title)
    slot_l = str(slot or "").lower()
    tags_l = " ".join(str(t) for t in (tags or [])).lower()
    title_l = str(title or "").lower()
    l3_re = re.compile(r"(?:^|[^a-z0-9])(?:l3|level3|level-3|level_3)(?:$|[^a-z0-9])")
    l012_re = re.compile(r"(?:^|[^a-z0-9])(?:l0|l1|l2|level0|level1|level2|level-0|level-1|level-2|level_0|level_1|level_2)(?:$|[^a-z0-9])")
    for txt in (slot_l, tags_l, title_l):
        if l3_re.search(txt):
            return "l3", inferred_role
        if l012_re.search(txt):
            break
    return inferred_lvl, inferred_role


def _resolve_tier_model_safe(
    tier: str,
    *,
    cfg: dict[str, Any] | None = None,
    cwd: pathlib.Path | None = None,
) -> str:
    """Resolve model tier safely with Wave-6A-compatible defaults for l3 / l3_subagent."""
    loaded = cfg if cfg is not None else config_loader.load_config(cwd)
    key = str(tier or "").strip().lower()
    models = loaded.get("models") if isinstance(loaded.get("models"), dict) else {}
    if key == "l3":
        raw = str(models.get("l3") or _DEFAULT_L3_MODEL).strip()
        return config_loader.resolve_model_alias(raw, loaded)
    if key == "l3_subagent":
        raw = str(models.get("l3_subagent") or _DEFAULT_L3_SUBAGENT_MODEL).strip()
        return config_loader.resolve_model_alias(raw, loaded)
    return config_loader.resolve_model(key, cfg=loaded)


# Single-source defaults loaded from fractalpus.config.json (overridable per-user, per-repo, or via env).
_DEFAULT_CFG = config_loader.load_config()
DEFAULT_MODELS_BY_LEVEL: dict[str, str] = {
    "l0": config_loader.resolve_model("l0", cfg=_DEFAULT_CFG),
    "l1": config_loader.resolve_model("l1", cfg=_DEFAULT_CFG),
    "l2": config_loader.resolve_model("l2", cfg=_DEFAULT_CFG),
    "l3": _resolve_tier_model_safe("l3", cfg=_DEFAULT_CFG),
    "worker": config_loader.resolve_model("worker", cfg=_DEFAULT_CFG),
}
ALLOWED_CHILD_MODELS = config_loader.resolve_allowed_models(allow_l0=False, cfg=_DEFAULT_CFG)
ALLOWED_L0_MODELS = config_loader.resolve_allowed_models(allow_l0=True, cfg=_DEFAULT_CFG)
BANNED_MODEL_SUBSTRINGS = config_loader.resolve_banned_substrings(allow_l0=False, cfg=_DEFAULT_CFG)
UNIVERSAL_BANNED_SUBSTRINGS = config_loader.resolve_banned_substrings(allow_l0=True, cfg=_DEFAULT_CFG)
VALID_DONE_STATUSES = frozenset({"completed", "blocked", "handoff_requested"})
VALID_TRIGGER_LEVELS = frozenset({"yellow", "red", "phase_boundary", "emergency_recovery"})
VALID_VERIFICATION_TIERS = frozenset({"unit_verified", "live_verified"})

REQUIRED_DONE_KEYS = ("slot", "status", "conversation_id", "deliverable_path", "completed_utc")
REQUIRED_HANDOFF_KEYS = (
    "schema_version",
    "shift_id",
    "role_level",
    "conversation_id",
    "parent_conversation_id",
    "handoff_utc",
    "trigger_level",
    "trigger_reasons",
    "original_intent_verbatim",
    "verified_receipts",
    "active_state",
    "rejected_paths",
    "unresolved_tensions",
    "first_three_moves",
)


def _find_org_config(start: pathlib.Path | None = None) -> dict[str, Any]:
    return config_loader.load_config(start)


def _enforce_gh_issue_binding(
    *,
    slot: str,
    level: str,
    epic_issue: str,
    ticket_issue: str,
    parent_issue: str = "",
    no_gh_issue: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    """When config declares github.repo (and enforce_issue_binding is true), L1/L2 bind --epic/--issue and L3 binds --issue or --parent-issue."""
    if no_gh_issue:
        return
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2", "l3"):
        return
    gh_cfg = config_loader.resolve_github(cwd=cwd)
    if not gh_cfg.get("enforce_issue_binding", True):
        return
    gh_repo = str(gh_cfg.get("repo") or "").strip()
    if not gh_repo:
        return
    has_epic = bool(str(epic_issue or "").strip())
    has_issue = bool(str(ticket_issue or "").strip())
    has_parent = bool(str(parent_issue or "").strip())
    if norm_lvl == "l3":
        if has_issue or has_parent:
            return
        raise ValueError(
            f"Refusing to launch L3 slot {slot!r} without GitHub Issue binding "
            f"(missing --issue or --parent-issue; `github.repo={gh_repo!r}`). "
            "L3 leaves inherit their parent L2/Epic issue via `--parent-issue <N>` or bind `--issue <M>`, "
            "or pass `--no-gh-issue` strictly for repo-meta chores."
        )
    if not (has_epic and has_issue):
        missing = [name for flag, name in ((has_epic, "--epic"), (has_issue, "--issue")) if not flag]
        raise ValueError(
            f"Refusing to launch {norm_lvl.upper()} slot {slot!r} without GitHub Issue binding "
            f"(missing {' and '.join(missing)}; `github.repo={gh_repo!r}`). "
            "Plan on GitHub Epics & Sub-Issues via `gh_board.py` first and pass `--epic <N> --issue <M>` "
            "(`epic_issue`/`ticket_issue` in manifest; for an L1 Epic owner you may pass `--epic <N> --issue <N>`), "
            "or pass `--no-gh-issue` strictly for repo-meta chores."
        )


def check_peer_swarm_fairness_from_issues(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    peer_swarms: list[dict[str, Any]],
    open_issues: list[dict[str, Any]],
    allow_peer_takeover: bool = False,
) -> None:
    """Mechanically prevent poaching peer-swarm tickets OR starving peer swarms of first-class feature work."""
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2") or not peer_swarms:
        return
    issue_by_num = {str(it.get("number")): it for it in open_issues if isinstance(it, dict)}
    t_num = str(ticket_issue or "").strip()
    if t_num and t_num in issue_by_num and not allow_peer_takeover:
        t_lbs = {lb["name"] for lb in issue_by_num[t_num].get("labels", []) if isinstance(lb, dict) and "name" in lb}
        for peer in peer_swarms:
            owner_lb = str((peer or {}).get("owner_label") or "").strip()
            if owner_lb and owner_lb in t_lbs:
                pname = str(peer.get("name") or owner_lb)
                raise ValueError(
                    f"Refusing to poach peer-swarm ticket #{t_num} (labeled {owner_lb!r} for {pname}) on slot {slot!r}! "
                    "Leave peer feature lanes for the peer swarm, or pass `--allow-peer-takeover` ONLY after explicit Founder reassignment."
                )
    for rep in gh_board.evaluate_peer_swarm_lanes(open_issues, peer_swarms):
        if not rep["healthy"]:
            relay_note = f" and post menu on Relay Issue #{rep['relay_issue']}" if rep.get("relay_issue") else ""
            raise ValueError(
                f"Anti-hogging gate blocked launching {norm_lvl.upper()} slot {slot!r}: peer swarm {rep['name']!r} "
                f"(`{rep['owner_label']}`) has only {rep['feature_count']}/{rep['min_ready_feature_tickets']} open first-class "
                f"feature tickets (hygiene/docs grunt work excluded!). Curate & label `>={rep['min_ready_feature_tickets']}` "
                f"high-agency `{rep['owner_label']}` feature tickets via `gh_board.py`{relay_note} BEFORE spawning more local shifts."
            )


def _enforce_peer_swarm_fairness(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    no_gh_issue: bool = False,
    allow_peer_takeover: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    if no_gh_issue:
        return
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2"):
        return
    cfg = _find_org_config(cwd)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    peers = config_loader.resolve_peer_swarms(cfg=cfg)
    if not gh_repo or not peers:
        return
    issues = json.loads(
        gh_board.run_gh([
            "issue", "list", "-R", gh_repo, "--state", "open", "--limit", "100",
            "--json", "number,title,labels",
        ])
    )
    check_peer_swarm_fairness_from_issues(
        slot=slot,
        level=level,
        ticket_issue=ticket_issue,
        peer_swarms=peers,
        open_issues=issues,
        allow_peer_takeover=allow_peer_takeover,
    )


def resolve_project_id(explicit: str = "", manifest: dict[str, Any] | None = None, cwd: pathlib.Path | None = None) -> str:
    for cand in (
        explicit.strip(),
        os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
        str(_find_org_config(cwd).get("antigravity_project_id") or "").strip(),
        str((manifest or {}).get("project_id") or "").strip(),
    ):
        if cand:
            return cand
    raise RuntimeError(
        "Could not resolve Antigravity project_id. Pass `--project-id`, ensure `ANTIGRAVITY_PROJECT_ID` is set, "
        "or record `antigravity_project_id` in `<repo>/.ops/fractalpus.json` (or legacy `.ops/ORG_CONFIG.json`)."
    )


def call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing in environment.")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {body}") from exc


def send_conversation_message(cid: str, text: str) -> dict[str, Any]:
    """Send a single message to an active conversation via ConversationService.

    Note: Verify the live host RPC method name (`SendMessage`) before relying
    on live cross-conversation notifications; unit tests mock `call_cs` or this helper.
    """
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    if not _is_nonempty_str(text):
        raise ValueError("message text must be a non-empty string.")
    return call_cs(
        "SendMessage",
        {
            "conversationId": clean_cid,
            "message": [{"text": str(text)}],
        },
    )


def resolve_default_model(
    level: str,
    *,
    explicit: str = "",
    cwd: pathlib.Path | None = None,
) -> str:
    norm_lvl = normalize_bus_level(level)
    cfg = config_loader.load_config(cwd)
    if explicit.strip():
        return config_loader.resolve_model_alias(explicit.strip(), cfg)
    return _resolve_tier_model_safe(norm_lvl, cfg=cfg, cwd=cwd)


def validate_child_model(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    cfg = config_loader.load_config(cwd)
    banned, hit = config_loader.is_model_banned(model, allow_l0=allow_l0, cfg=cfg)
    allowed = config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg)
    if banned or model not in allowed:
        reason = f"banned substring {hit!r}" if banned else f"not in allowed list {sorted(allowed)}"
        raise ValueError(
            f"Model {model!r} forbidden ({reason}; allow_l0={allow_l0}; "
            f"L0={config_loader.resolve_model('l0', cfg=cfg)}, "
            f"L1={config_loader.resolve_model('l1', cfg=cfg)}, "
            f"L2={config_loader.resolve_model('l2', cfg=cfg)}, "
            f"L3={_resolve_tier_model_safe('l3', cfg=cfg)}, "
            f"worker={config_loader.resolve_model('worker', cfg=cfg)})."
        )


# --- Region A (Issue #24): owned_globs overlap guards, composable role routing, sniper scope ---

INACTIVE_ENTRY_STATUSES = frozenset({"completed", "retired", "closed", "failed"})
TERMINAL_SHIFT_STATUSES = INACTIVE_ENTRY_STATUSES | frozenset({"done"})
COMPOSABLE_ROLES: tuple[str, ...] = (
    "coordinator",
    "chief_of_staff",
    "researcher",
    "architect",
    "builder",
    "verifier",
    "integrator",
    "skeptic",
)
CHEAP_WORKER_ROLES = frozenset({
    "chief_of_staff",
    "researcher",
    "recon",
    "research",
    "hygiene",
    "docs",
    "chore",
    "triage",
    "scout",
    "verifier",
})
_PCP_ENGINE_ROLE_FALLBACKS: dict[str, str] = {
    "chief_of_staff": "coordinator",
    "integrator": "coordinator",
    "architect": "researcher",
    "verifier": "skeptic",
}
MAX_SNIPER_FILES = 2  # strictly < 3 files


def normalize_owned_glob(pattern: str) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject absolute paths & '..'."""
    import re

    raw = str(pattern or "").strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        raise ValueError(f"owned_glob {pattern!r} must be relative (absolute paths are not allowed).")
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or (seg == "." and not parts):
            continue
        if seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    if "." not in seg:
        return None
    ext = seg.rsplit(".", 1)[1]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Conservative case-insensitive POSIX glob overlap check (fail-closed when unsure)."""
    import fnmatch

    a = normalize_owned_glob(pat_a).lower()
    b = normalize_owned_glob(pat_b).lower()
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    sa = a.split("/")
    sb = b.split("/")
    min_len = min(len(sa), len(sb))
    for i in range(min_len):
        pa, pb = sa[i], sb[i]
        if pa == "**" or pb == "**":
            return True
        ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
        if not ga and not gb:
            if pa != pb:
                return False
        elif ga and not gb:
            if not fnmatch.fnmatchcase(pb, pa):
                return False
        elif gb and not ga:
            if not fnmatch.fnmatchcase(pa, pb):
                return False
        else:
            # Both segments contain wildcards: only reject if both are final segments with distinct literal extensions.
            if i == len(sa) - 1 and i == len(sb) - 1:
                ea, eb = _literal_extension(pa), _literal_extension(pb)
                if ea is not None and eb is not None and ea != eb:
                    return False
    return True


def find_owned_glob_overlaps(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare all active entries declaring non-empty `owned_globs`. Returns conflicting pairs."""
    active: list[tuple[str, list[str]]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        status = str(e.get("status") or "").strip().lower()
        if status in INACTIVE_ENTRY_STATUSES:
            continue
        raw_globs = e.get("owned_globs")
        if not isinstance(raw_globs, list) or not raw_globs:
            continue
        norm_globs = [normalize_owned_glob(str(g)) for g in raw_globs if str(g).strip()]
        if not norm_globs:
            continue
        active.append((str(e.get("slot") or "<unnamed>"), norm_globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(active)):
        slot_a, globs_a = active[i]
        for j in range(i + 1, len(active)):
            slot_b, globs_b = active[j]
            if slot_a == slot_b:
                continue
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        overlaps.append({
                            "slot_a": slot_a,
                            "slot_b": slot_b,
                            "glob_a": ga,
                            "glob_b": gb,
                        })
    return overlaps


def assert_no_owned_glob_overlaps(
    entries: list[dict[str, Any]],
    *,
    allow_overlap: bool = False,
) -> None:
    """Raise ValueError naming conflicting slots and globs unless allow_overlap=True."""
    if allow_overlap:
        return
    overlaps = find_owned_glob_overlaps(entries)
    if overlaps:
        details = "; ".join(
            f"{ov['slot_a']}:{ov['glob_a']} <-> {ov['slot_b']}:{ov['glob_b']}"
            for ov in overlaps
        )
        raise ValueError(
            f"Refusing to launch overlapping owned_globs ({details}). "
            "Partition disjoint files or pass `--allow-glob-overlap` explicitly."
        )


def evaluate_manifest_topology(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect redundant or unscoped overlapping slots in a launch manifest (Brooks's Law check).

    Checks active entries (excluding TERMINAL_SHIFT_STATUSES) for:
      1. Multiple active slots sharing the same (role, issue) without disjoint owned_globs.
      2. More than one active builder slot with empty owned_globs on the same epic or manifest.
      3. Multiple active slots sharing the same (role, epic) with no issue and non-disjoint owned_globs.
    """
    if not isinstance(manifest, dict):
        return []
    raw_entries = manifest.get("conversations")
    if not isinstance(raw_entries, list):
        return []

    def _pair_disjoint(globs_a: list[str], globs_b: list[str]) -> bool:
        if not globs_a or not globs_b:
            return False
        for ga in globs_a:
            for gb in globs_b:
                if globs_may_overlap(ga, gb):
                    return False
        return True

    active_items: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        slot = str(entry.get("slot") or "<unnamed>").strip() or "<unnamed>"
        tags = list(entry.get("tags") or [])
        inferred_lvl, inferred_role = pcp_engine.infer_level_and_role(
            slot=slot,
            tags=tags,
            title=str(entry.get("title") or ""),
        )
        role = normalize_composable_role(str(entry.get("role") or inferred_role))
        epic = str(
            entry.get("epic_issue")
            or manifest.get("epic_issue")
            or entry.get("parent_issue")
            or manifest.get("parent_issue")
            or ""
        ).strip()
        issue = str(entry.get("ticket_issue") or "").strip()
        raw_globs = [str(g) for g in (entry.get("owned_globs") or []) if str(g).strip()]
        if entry.get("sniper") and entry.get("sniper_files"):
            raw_globs.extend(str(g) for g in entry["sniper_files"] if str(g).strip())
        norm_globs: list[str] = []
        for rg in raw_globs:
            try:
                norm_globs.append(normalize_owned_glob(rg))
            except ValueError:
                continue
        active_items.append({
            "slot": slot,
            "level": str(entry.get("level") or inferred_lvl),
            "role": role,
            "epic": epic,
            "issue": issue,
            "owned_globs": list(dict.fromkeys(norm_globs)),
        })

    warnings: list[dict[str, Any]] = []

    by_role_issue: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if item["issue"]:
            by_role_issue.setdefault((item["role"], item["issue"]), []).append(item)
    for (role, issue), grp in by_role_issue.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_issue",
                        "role": role,
                        "issue": issue,
                        "epic": a["epic"] or b["epic"],
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share issue #{issue} without disjoint owned_globs."
                        ),
                    })

    unscoped_builders_by_epic: dict[str, list[dict[str, Any]]] = {}
    for item in active_items:
        if item["role"] == "builder" and not item["owned_globs"]:
            epic_key = item["epic"] or "<manifest>"
            unscoped_builders_by_epic.setdefault(epic_key, []).append(item)
    flagged_unscoped_builder_epics: set[str] = set()
    for epic_key, grp in unscoped_builders_by_epic.items():
        if len(grp) > 1:
            flagged_unscoped_builder_epics.add(epic_key)
            slot_names = [x["slot"] for x in grp]
            scope_desc = f"epic #{epic_key}" if epic_key != "<manifest>" else "this manifest"
            warnings.append({
                "code": "unscoped_parallel_builders",
                "role": "builder",
                "epic": "" if epic_key == "<manifest>" else epic_key,
                "slots": slot_names,
                "message": (
                    f"Brooks's Law warning: {len(grp)} active builder slots "
                    f"({', '.join(slot_names)}) on {scope_desc} have empty owned_globs."
                ),
            })

    by_role_epic: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if item["epic"] and not item["issue"]:
            by_role_epic.setdefault((item["role"], item["epic"]), []).append(item)
    for (role, epic), grp in by_role_epic.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if (
                    role == "builder"
                    and epic in flagged_unscoped_builder_epics
                    and not a["owned_globs"]
                    and not b["owned_globs"]
                ):
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_epic",
                        "role": role,
                        "issue": "",
                        "epic": epic,
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share epic #{epic} without disjoint owned_globs."
                        ),
                    })

    return warnings


def normalize_composable_role(role: str) -> str:
    """Normalize role slug (lowercase, '-'/' ' -> '_', collapse duplicate '_')."""
    import re

    val = str(role or "").strip().lower().replace("-", "_").replace(" ", "_")
    val = re.sub(r"_+", "_", val).strip("_")
    return val or "coordinator"


def _map_role_for_pcp_engine(role: str) -> str:
    norm = normalize_composable_role(role)
    valid_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if norm in valid_roles:
        return norm
    return _PCP_ENGINE_ROLE_FALLBACKS.get(norm, "coordinator")


def route_model_for_role(
    level: str,
    role: str,
    *,
    explicit: str = "",
    tags: list[str] | None = None,
    cwd: pathlib.Path | None = None,
) -> str:
    """Select the cheapest policy-compliant model for (level, role, tags).

    Reads `models.role_overrides` defensively from `config_loader.load_config(cwd)` without
    requiring changes to `config_loader.py`, routes `chief_of_staff` to cheap worker tier even
    at L1 when unconfigured, supports `level='l3'` safely with fallback defaults, and always
    enforces banned-model and child-only rules via `validate_child_model`.
    """
    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    allow_l0 = norm_lvl == "l0"
    cfg = config_loader.load_config(cwd)
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    role_overrides = models_cfg.get("role_overrides") if isinstance(models_cfg.get("role_overrides"), dict) else {}
    norm_overrides = {normalize_composable_role(k): str(v or "").strip() for k, v in role_overrides.items() if str(v or "").strip()}

    if explicit.strip():
        model = config_loader.resolve_model_alias(explicit.strip(), cfg)
    elif norm_role in norm_overrides:
        raw_ov = norm_overrides[norm_role]
        if raw_ov.lower() in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent"):
            model = _resolve_tier_model_safe(raw_ov.lower(), cfg=cfg, cwd=cwd)
        else:
            model = config_loader.resolve_model_alias(raw_ov, cfg)
    elif norm_lvl == "l0":
        model = config_loader.resolve_model("l0", cfg=cfg)
    elif norm_lvl == "l3":
        model = _resolve_tier_model_safe("l3", cfg=cfg, cwd=cwd)
    elif norm_role == "chief_of_staff":
        model = config_loader.resolve_model("worker", cfg=cfg)
    elif norm_lvl == "l1":
        model = config_loader.resolve_model("l1", cfg=cfg)
    elif norm_lvl in ("l2", "worker"):
        norm_tags = {normalize_composable_role(t) for t in (tags or []) if str(t).strip()}
        if norm_role in CHEAP_WORKER_ROLES or bool(norm_tags & CHEAP_WORKER_ROLES):
            model = config_loader.resolve_model("worker", cfg=cfg)
        else:
            model = resolve_default_model(norm_lvl, cwd=cwd)
    else:
        model = resolve_default_model(norm_lvl, cwd=cwd)

    validate_child_model(model, allow_l0=allow_l0, cwd=cwd)
    return model


def build_dry_role_prompt(
    brief_text: str,
    *,
    level: str,
    role: str,
    plugin_root: pathlib.Path | None = None,
) -> str:
    """Zero-boilerplate DRY spawning helper (strictly read-only on `pcp/**`).

    Dynamically loads `<plugin_root>/pcp/levels/<norm_level>.md` and
    `<plugin_root>/pcp/roles/<norm_role>.md` if present on disk; falls back to a concise
    built-in header when a role/level file is missing. Preserves `/swarm` on line 1.
    """
    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    root = pathlib.Path(plugin_root) if plugin_root else pcp_engine.resolve_plugin_root()
    parts: list[str] = []

    level_path = root / "pcp" / "levels" / f"{norm_lvl}.md"
    if level_path.is_file():
        lvl_txt = level_path.read_text(encoding="utf-8-sig").strip()
        if lvl_txt:
            parts.append(lvl_txt)
    else:
        parts.append(
            f"## Level Contract: {norm_lvl.upper()}\n"
            f"Operate strictly within {norm_lvl.upper()} scope, routing, and reporting rules."
        )

    role_path = root / "pcp" / "roles" / f"{norm_role}.md"
    if role_path.is_file():
        role_txt = role_path.read_text(encoding="utf-8-sig").strip()
        if role_txt:
            parts.append(role_txt)
    else:
        parts.append(
            f"## Role Contract: {norm_role}\n"
            f"Execute this shift in the `{norm_role}` role with evidence-first precision."
        )

    header = "\n\n".join(parts).strip()
    if not header:
        return brief_text
    body = brief_text.strip()
    if body.startswith("/swarm"):
        first_nl = body.find("\n")
        if first_nl == -1:
            return f"{body}\n\n{header}\n"
        rest = body[first_nl + 1 :].lstrip()
        return f"{body[:first_nl]}\n\n{header}\n\n{rest}\n" if rest else f"{body[:first_nl]}\n\n{header}\n"
    return f"{header}\n\n{brief_text}"


def validate_sniper_scope(files: list[str], *, max_files: int = MAX_SNIPER_FILES) -> list[str]:
    """Normalize and deduplicate sniper target files. Reject empty or >= 3 files."""
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in files or []:
        norm = normalize_owned_glob(str(raw))
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(norm)
    if not normalized:
        raise ValueError("Sniper mode requires at least 1 target file via `--sniper-file`.")
    if len(normalized) > max_files:
        raise ValueError(
            f"Sniper mode is restricted to <{max_files + 1} files (got {len(normalized)}: {normalized}). "
            "Use a standard L2 shift for broader changes."
        )
    return normalized


def _patch_written_shift_cards(written_cards: list[pathlib.Path], extra: dict[str, Any]) -> None:
    updates = {k: v for k, v in extra.items() if v is not None and v != ""}
    if not updates:
        return
    for cp in written_cards:
        try:
            if not cp.is_file():
                continue
            data = json.loads(cp.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            data.update(updates)
            _atomic_write_json(cp, data)
        except Exception:
            pass


def _verify_returned_model(
    conv: dict[str, Any],
    requested: str,
    *,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    returned = str(
        conv.get("model")
        or conv.get("metadata", {}).get("model")
        or conv.get("state", {}).get("model")
        or ""
    ).strip().lower()
    if not returned:
        return
    banned, _ = config_loader.is_model_banned(returned, allow_l0=allow_l0, cwd=cwd)
    if banned:
        raise RuntimeError(
            f"ConversationService returned banned model {returned!r} (requested {requested!r})."
        )


def create_full_conversation(
    *,
    project_id: str,
    title: str,
    model: str,
    tags: list[str],
    prompt_text: str,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> tuple[dict[str, Any], str]:
    validate_child_model(model, allow_l0=allow_l0, cwd=cwd)
    payload = {
        "projectId": project_id,
        "title": title,
        "model": model,
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    # Never silently downgrade or retry on HTTP 5xx (risks duplicate children or unverified alias routing!)
    resp = call_cs("CreateConversation", payload)
    conv = resp.get("conversation", resp)
    _verify_returned_model(conv, model, allow_l0=allow_l0, cwd=cwd)
    return conv, model


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, indent=2) + "\n")
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _resolve_primary_repo_root(ws_root: pathlib.Path | None) -> pathlib.Path | None:
    """If `ws_root` is a linked git worktree, return the primary repository root via `--git-common-dir`."""
    if ws_root is None:
        return None
    try:
        resolved_ws = ws_root.resolve()
    except OSError:
        return None
    rc, out, _ = _run_cmd_capture(["git", "-C", str(resolved_ws), "rev-parse", "--git-common-dir"])
    if rc != 0 or not out.strip():
        return None
    common_dir = pathlib.Path(out.strip())
    if not common_dir.is_absolute():
        common_dir = (resolved_ws / common_dir)
    try:
        common_dir = common_dir.resolve()
    except OSError:
        return None
    primary_root = common_dir.parent if common_dir.name == ".git" else common_dir
    if not primary_root.exists():
        return None
    if _norm_dedup_path_key(primary_root) == _norm_dedup_path_key(resolved_ws):
        return None
    return primary_root


def _index_shift_card_to_central_dir(
    card: dict[str, Any],
    written_cards: list[pathlib.Path],
    *,
    ws_root: pathlib.Path | None,
    explicit_shifts_dir: str = "",
) -> list[pathlib.Path]:
    """When launching against a git worktree without explicit `--shifts-dir`, ALSO index `<cid>.json` into the primary repo's central shifts dir."""
    cid = str(card.get("conversation_id") or "").strip()
    if not cid or str(explicit_shifts_dir or "").strip():
        return written_cards
    primary_root = _resolve_primary_repo_root(ws_root)
    if primary_root is None:
        return written_cards
    try:
        primary_cfg = config_loader.load_config(primary_root)
        primary_paths = config_loader.resolve_paths(primary_root, cfg=primary_cfg)
        raw_sdir = str(primary_paths.get("shifts_dir") or "").strip()
        raw_ops = str(primary_paths.get("ops_runtime_dir") or "").strip()
        if raw_sdir:
            central_sdir = pathlib.Path(raw_sdir).resolve()
        elif raw_ops:
            central_sdir = (pathlib.Path(raw_ops) / "shifts").resolve()
        else:
            central_sdir = pcp_engine.resolve_shifts_dir(primary_root, org_cfg=primary_cfg).resolve()
    except Exception:
        central_sdir = pcp_engine.resolve_shifts_dir(primary_root).resolve()

    central_card = central_sdir / f"{cid}.json"
    existing_keys = {_norm_dedup_path_key(p) for p in written_cards}
    if _norm_dedup_path_key(central_card) in existing_keys:
        return written_cards
    _atomic_write_json(central_card, card)
    return list(written_cards) + [central_card]


def cmd_launch(args: argparse.Namespace) -> int:
    spec_path = pathlib.Path(args.manifest).resolve()
    manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    proj_id = resolve_project_id(args.project_id, manifest=manifest, cwd=resolved_cwd)
    manifest["project_id"] = proj_id
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()

    # Pre-flight owned_globs overlap check across active + candidate entries before launching any conversation.
    allow_overlap = bool(getattr(args, "allow_glob_overlap", False))
    concurrent_entries: list[dict[str, Any]] = []
    for entry in manifest["conversations"]:
        is_target = not args.slot or entry["slot"] == args.slot
        is_active = bool(entry.get("conversation_id")) and str(entry.get("status") or "").strip().lower() not in TERMINAL_SHIFT_STATUSES
        if is_active or is_target:
            cand_entry = dict(entry)
            if cand_entry.get("sniper") and cand_entry.get("sniper_files"):
                sfiles = validate_sniper_scope(list(cand_entry["sniper_files"]))
                cand_entry["owned_globs"] = list(dict.fromkeys(list(cand_entry.get("owned_globs") or []) + sfiles))
            concurrent_entries.append(cand_entry)
    assert_no_owned_glob_overlaps(concurrent_entries, allow_overlap=allow_overlap)

    topology_warnings = evaluate_manifest_topology({
        "epic_issue": manifest.get("epic_issue", ""),
        "parent_issue": manifest.get("parent_issue", ""),
        "conversations": concurrent_entries,
    })
    if topology_warnings:
        print(json.dumps({"topology_warnings": topology_warnings}), file=sys.stderr, flush=True)
        if bool(getattr(args, "strict_topology", False)):
            return 2

    launched = 0
    for entry in manifest["conversations"]:
        if args.slot and entry["slot"] != args.slot:
            continue
        if entry.get("conversation_id") and not args.force_relaunch:
            print(f"[skip] {entry['slot']} already active -> {entry['conversation_id']}", flush=True)
            continue

        out_dir = pathlib.Path(entry["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        entry["done_sentinel"] = str(entry.get("done_sentinel") or (out_dir / "DONE.json"))
        entry["deliverable_path"] = str(entry.get("deliverable_path") or (out_dir / "deliverable.md"))
        brief_text = pathlib.Path(entry["brief_path"]).read_text(encoding="utf-8")

        tags = list(entry.get("tags") or [])
        inferred_lvl, inferred_role = _infer_level_and_role(
            slot=entry["slot"], tags=tags, title=entry.get("title", ""),
        )
        raw_pcp_level = str(entry.get("level") or inferred_lvl)
        norm_bus_lvl = normalize_bus_level(raw_pcp_level)
        pcp_level = _format_level_display(norm_bus_lvl)
        pcp_role = normalize_composable_role(str(entry.get("role") or inferred_role))
        if entry.get("sniper"):
            sfiles = validate_sniper_scope(list(entry.get("sniper_files") or []))
            entry["sniper_files"] = sfiles
            entry["owned_globs"] = list(dict.fromkeys(list(entry.get("owned_globs") or []) + sfiles))
            if not entry.get("level"):
                norm_bus_lvl = "l2"
                pcp_level = "L2"
            if not entry.get("role"):
                pcp_role = "builder"
        elif entry.get("owned_globs"):
            entry["owned_globs"] = [normalize_owned_glob(str(g)) for g in entry["owned_globs"] if str(g).strip()]

        pcp_engine_role = _map_role_for_pcp_engine(pcp_role)
        valid_pcp_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
        if pcp_role not in valid_pcp_roles and pcp_role not in {normalize_composable_role(t) for t in tags}:
            tags.append(pcp_role)
            entry["tags"] = tags

        parent_issue_val = str(entry.get("parent_issue") or manifest.get("parent_issue") or "").strip()
        raw_epic = str(entry.get("epic_issue") or manifest.get("epic_issue") or "").strip()
        ticket_val = str(entry.get("ticket_issue") or "").strip()
        epic_val = raw_epic or parent_issue_val
        is_l3 = norm_bus_lvl == "l3"
        explicit_no_gh = bool(args.no_gh_issue or entry.get("no_gh_issue") or manifest.get("no_gh_issue"))
        no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))

        if bool(entry.get("auto_role_layer") or manifest.get("auto_role_layer")):
            brief_text = build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)

        resolved_model = route_model_for_role(
            pcp_level,
            pcp_role,
            explicit=str(entry.get("model") or ""),
            tags=tags,
            cwd=resolved_cwd,
        )
        entry["model"] = resolved_model
        _enforce_gh_issue_binding(
            slot=entry["slot"],
            level=pcp_level,
            epic_issue=epic_val,
            ticket_issue=ticket_val,
            parent_issue=parent_issue_val,
            no_gh_issue=no_gh,
            cwd=resolved_cwd,
        )
        _enforce_peer_swarm_fairness(
            slot=entry["slot"],
            level=pcp_level,
            ticket_issue=ticket_val,
            no_gh_issue=no_gh,
            allow_peer_takeover=bool(args.allow_peer_takeover or entry.get("allow_peer_takeover")),
            cwd=resolved_cwd,
        )

        conv, used_model = create_full_conversation(
            project_id=proj_id,
            title=entry["title"],
            model=resolved_model,
            tags=tags,
            prompt_text=brief_text,
            cwd=resolved_cwd,
        )
        cid = conv.get("id")
        if not cid:
            raise RuntimeError(f"CreateConversation returned no id for {entry['slot']}: {conv}")

        # Persist conversation_id IMMEDIATELY before shift-card minting so crashes never orphan children!
        pcp_parent = str(
            entry.get("parent_conversation_id")
            or entry.get("parent_cid")
            or cli_parent_cid
            or manifest.get("parent_conversation_id")
            or manifest.get("parent_cid")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        )
        entry["conversation_id"] = cid
        entry["effective_model_arg"] = used_model
        entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry["status"] = "launched"
        if pcp_parent:
            entry["parent_conversation_id"] = pcp_parent
        if parent_issue_val:
            entry["parent_issue"] = parent_issue_val
        if no_gh:
            entry["no_gh_issue"] = True
        _atomic_write_json(spec_path, manifest)

        # Auto-hand per-shift DRY PCP card bound to this exact conversation_id
        card_out = out_dir / "pcp_card.json"
        card_obj, written_cards = pcp_engine.mint_shift_card(
            conversation_id=cid,
            level=pcp_level,
            role=pcp_engine_role,
            slot=entry["slot"],
            title=entry["title"],
            parent_conversation_id=pcp_parent,
            workspace_root=args.repo_root or None,
            brief_file=str(pathlib.Path(entry["brief_path"]).resolve()),
            child_manifest=str(entry.get("child_manifest") or ""),
            deliverable_path=entry["deliverable_path"],
            done_sentinel=entry["done_sentinel"],
            handoff_file=str(entry.get("handoff_file") or ""),
            epic_issue=epic_val,
            ticket_issue=ticket_val,
            custom_layers=list(entry.get("custom_layers") or []),
            custom_pins=list(entry.get("pcp_pins") or []),
            output_card=card_out,
            shifts_dir=args.shifts_dir or None,
            strict_index=True,
        )
        written_cards = _index_shift_card_to_central_dir(
            card_obj,
            written_cards,
            ws_root=resolved_cwd,
            explicit_shifts_dir=str(args.shifts_dir or ""),
        )
        card_extra: dict[str, Any] = {}
        if pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
            card_extra["level"] = pcp_level
        if pcp_role != pcp_engine_role:
            card_extra["composable_role"] = pcp_role
        if parent_issue_val:
            card_extra["parent_issue"] = parent_issue_val
        if no_gh:
            card_extra["no_gh_issue"] = True
        _patch_written_shift_cards(written_cards, card_extra)

        entry["pcp_level"] = pcp_level
        entry["pcp_role"] = pcp_role
        if pcp_role != pcp_engine_role:
            entry["composable_role"] = pcp_role
        entry["pcp_card_path"] = str(card_out)
        entry["pcp_card_indices"] = [str(p) for p in written_cards]

        launched += 1
        _atomic_write_json(spec_path, manifest)
        run_state = conv.get("state", {}).get("runState", "UNKNOWN")
        print(f"[launched] {entry['slot']} | id={cid} | model={used_model} | pcp={pcp_level}/{pcp_role} | runState={run_state}", flush=True)

    print(f"[done] launched={launched} manifest={spec_path}", flush=True)
    return 0


def cmd_launch_one(args: argparse.Namespace) -> int:
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    proj_id = resolve_project_id(args.project_id, cwd=resolved_cwd)
    out_dir = pathlib.Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    brief_text = pathlib.Path(args.brief_file).read_text(encoding="utf-8")
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    inferred_lvl, inferred_role = _infer_level_and_role(slot=args.slot, tags=tags, title=args.title)
    is_sniper = bool(getattr(args, "sniper", False))
    sniper_files: list[str] = []
    raw_owned_globs = [str(g) for g in (getattr(args, "owned_glob", None) or []) if str(g).strip()]
    owned_globs = [normalize_owned_glob(g) for g in raw_owned_globs]

    if is_sniper:
        sniper_files = validate_sniper_scope(list(getattr(args, "sniper_file", None) or []))
        for sf in sniper_files:
            if sf.lower() not in {g.lower() for g in owned_globs}:
                owned_globs.append(sf)

    raw_pcp_level = args.level or ("L2" if is_sniper else inferred_lvl)
    norm_bus_lvl = normalize_bus_level(raw_pcp_level)
    pcp_level = _format_level_display(norm_bus_lvl)
    pcp_role = normalize_composable_role(args.role or ("builder" if is_sniper else inferred_role))
    pcp_engine_role = _map_role_for_pcp_engine(pcp_role)
    valid_pcp_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if pcp_role not in valid_pcp_roles and pcp_role not in {normalize_composable_role(t) for t in tags}:
        tags.append(pcp_role)

    if args.allow_l0_model and norm_bus_lvl != "l0":
        raise ValueError("--allow-l0-model is strictly restricted to L0 shift rotations (--level L0).")

    # Pre-flight owned_globs overlap check against existing registry entries before creating conversation.
    if owned_globs and args.registry_json:
        reg_path_check = pathlib.Path(args.registry_json).resolve()
        if reg_path_check.is_file():
            reg_existing = json.loads(reg_path_check.read_text(encoding="utf-8-sig"))
            existing_entries = [
                c for c in reg_existing.get("conversations", []) if c.get("slot") != args.slot
            ]
            candidate_entry = {"slot": args.slot, "owned_globs": owned_globs, "status": "launching"}
            assert_no_owned_glob_overlaps(
                existing_entries + [candidate_entry],
                allow_overlap=bool(getattr(args, "allow_glob_overlap", False)),
            )

    if bool(getattr(args, "auto_role_layer", False)):
        brief_text = build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)

    parent_issue_val = str(getattr(args, "parent_issue", "") or "").strip()
    raw_epic = str(args.epic or "").strip()
    raw_issue = str(args.issue or "").strip()
    epic_val = raw_epic or parent_issue_val
    is_l3 = norm_bus_lvl == "l3"
    is_no_gh = bool(args.no_gh_issue or ((not is_l3) and parent_issue_val and not raw_issue))

    resolved_model = route_model_for_role(
        pcp_level,
        pcp_role,
        explicit=args.model,
        tags=tags,
        cwd=resolved_cwd,
    )
    _enforce_gh_issue_binding(
        slot=args.slot,
        level=pcp_level,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        parent_issue=parent_issue_val,
        no_gh_issue=is_no_gh,
        cwd=resolved_cwd,
    )
    _enforce_peer_swarm_fairness(
        slot=args.slot,
        level=pcp_level,
        ticket_issue=raw_issue,
        no_gh_issue=is_no_gh,
        allow_peer_takeover=bool(args.allow_peer_takeover),
        cwd=resolved_cwd,
    )

    conv, used_model = create_full_conversation(
        project_id=proj_id,
        title=args.title,
        model=resolved_model,
        tags=tags,
        prompt_text=brief_text,
        allow_l0=bool(args.allow_l0_model),
        cwd=resolved_cwd,
    )
    cid = conv.get("id")
    if not cid:
        raise RuntimeError(f"CreateConversation returned no id: {conv}")

    # Persist conversation_id into registry_json IMMEDIATELY before shift-card minting (Astra P1 #11!)
    rec: dict[str, Any] = {
        "slot": args.slot,
        "title": args.title,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "tags": tags,
        "conversation_id": cid,
        "output_dir": str(out_dir),
        "done_sentinel": str(out_dir / "DONE.json"),
        "deliverable_path": str(out_dir / "deliverable.md"),
        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if owned_globs:
        rec["owned_globs"] = owned_globs
    if is_sniper:
        rec["sniper"] = True
        rec["sniper_files"] = sniper_files
    if parent_issue_val:
        rec["parent_issue"] = parent_issue_val
    if is_no_gh:
        rec["no_gh_issue"] = True
    if args.registry_json:
        reg_path = pathlib.Path(args.registry_json).resolve()
        reg = json.loads(reg_path.read_text(encoding="utf-8-sig")) if reg_path.is_file() else {"project_id": proj_id, "conversations": []}
        reg["conversations"] = [c for c in reg["conversations"] if c.get("slot") != args.slot] + [rec]
        _atomic_write_json(reg_path, reg)

    pcp_parent = args.parent_cid or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    card_out = out_dir / "pcp_card.json"
    card_obj, written_cards = pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=pcp_level,
        role=pcp_engine_role,
        slot=args.slot,
        title=args.title,
        parent_conversation_id=pcp_parent,
        workspace_root=args.repo_root or None,
        brief_file=str(pathlib.Path(args.brief_file).resolve()),
        child_manifest=args.child_manifest,
        deliverable_path=str(out_dir / "deliverable.md"),
        done_sentinel=str(out_dir / "DONE.json"),
        handoff_file=args.handoff_file,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        custom_layers=list(args.custom_layer or []),
        custom_pins=list(args.pcp_pin or []),
        output_card=card_out,
        shifts_dir=args.shifts_dir or None,
        strict_index=True,
    )
    written_cards = _index_shift_card_to_central_dir(
        card_obj,
        written_cards,
        ws_root=resolved_cwd,
        explicit_shifts_dir=str(args.shifts_dir or ""),
    )
    card_extra: dict[str, Any] = {}
    if pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
        card_extra["level"] = pcp_level
    if pcp_role != pcp_engine_role:
        card_extra["composable_role"] = pcp_role
    if parent_issue_val:
        card_extra["parent_issue"] = parent_issue_val
    if is_no_gh:
        card_extra["no_gh_issue"] = True
    _patch_written_shift_cards(written_cards, card_extra)

    rec["pcp_level"] = pcp_level
    rec["pcp_role"] = pcp_role
    if pcp_role != pcp_engine_role:
        rec["composable_role"] = pcp_role
    rec["pcp_card_path"] = str(card_out)
    rec["pcp_card_indices"] = [str(p) for p in written_cards]
    if args.registry_json:
        reg_path = pathlib.Path(args.registry_json).resolve()
        reg = json.loads(reg_path.read_text(encoding="utf-8-sig")) if reg_path.is_file() else {"project_id": proj_id, "conversations": []}
        reg["conversations"] = [c for c in reg["conversations"] if c.get("slot") != args.slot] + [rec]
        _atomic_write_json(reg_path, reg)

    print(json.dumps(rec), flush=True)
    return 0


def get_conv_state(cid: str) -> str:
    try:
        d = call_cs("GetConversation", {"conversationId": cid})
        c = d.get("conversation", d)
        return str(c.get("state", {}).get("runState", "UNKNOWN")).replace("RUN_STATE_", "")
    except Exception as exc:
        return f"ERR({type(exc).__name__})"


def _check_matching_done_sentinel(dp: pathlib.Path, *, expected_cid: str, expected_slot: str) -> tuple[bool, str]:
    """Verify DONE.json belongs to THIS exact conversation_id & slot and passes strict schema (Astra P0 #2!)."""
    if not dp.is_file():
        return False, "missing"
    errs = validate_json_packet(dp, "done", expected_cid=expected_cid, expected_slot=expected_slot)
    if not errs:
        return True, "DONE"
    if any(e.startswith("conversation_id_mismatch:") for e in errs):
        return False, "STALE_DONE"
    return False, "INVALID_DONE"


def _is_retired_card(card: dict[str, Any]) -> bool:
    """Return True if a shift card or manifest entry represents a retired/archived conversation."""
    if not isinstance(card, dict):
        return False
    status = str(card.get("status") or "").strip().lower()
    return status == "retired" or bool(card.get("retired_utc")) or bool(card.get("archived"))


def _load_shift_cards_map(shifts_dir: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    """Read all valid JSON shift cards in `shifts_dir` into a `{conversation_id: card}` dict."""
    cards_by_cid: dict[str, dict[str, Any]] = {}
    if shifts_dir is not None and shifts_dir.is_dir():
        try:
            card_paths = sorted(shifts_dir.glob("*.json"))
        except OSError:
            card_paths = []
        for cp in card_paths:
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            card_cid = str(card.get("conversation_id") or cp.stem).strip()
            if card_cid:
                cards_by_cid[card_cid] = card
    return cards_by_cid


def _resolve_entry_model(entry: dict[str, Any], card: dict[str, Any]) -> str:
    """Resolve the best available model identifier from a manifest entry or shift card."""
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        for key in ("effective_model_arg", "requested_model", "model"):
            val = str(src.get(key) or "").strip()
            if val:
                return val
    return ""


def _compute_watchdog_zone(steps: int | None, cfg: dict[str, Any] | None = None) -> str:
    """Classify a step count against configured shift budgets (`GREEN`/`YELLOW`/`RED`/`UNKNOWN`)."""
    if steps is None:
        return "UNKNOWN"
    try:
        budgets = config_loader.resolve_shift_budgets(cfg=cfg)
        yellow = float(budgets.get("yellow_steps", 160))
        red = float(budgets.get("red_steps", 280))
    except Exception:
        yellow = 160.0
        red = 280.0
    if steps >= red:
        return "RED"
    if steps >= yellow:
        return "YELLOW"
    return "GREEN"


def _resolve_live_steps(
    cid: str,
    *,
    card: dict[str, Any] | None = None,
    entry: dict[str, Any] | None = None,
) -> int | None:
    """Return observed step count from entry/card or PCP telemetry, or None if unavailable."""
    for src in (entry, card):
        if isinstance(src, dict) and _is_finite_num(src.get("steps")):
            return int(src["steps"])
    if not cid:
        return None
    try:
        telem = load_pcp_telemetry(cid, search_dirs=None)
        if isinstance(telem, dict) and _is_finite_num(telem.get("steps")):
            return int(telem["steps"])
    except Exception:
        return None
    return None


def _build_status_tree(
    manifest: dict[str, Any],
    *,
    shifts_dir: pathlib.Path | None = None,
    include_retired: bool = False,
) -> dict[str, Any]:
    """Build a hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3) from manifest + shift cards."""
    cards_by_cid = _load_shift_cards_map(shifts_dir)

    manifest_parent = str(
        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
    ).strip()

    nodes: dict[str, dict[str, Any]] = {}
    anon_nodes: list[dict[str, Any]] = []

    def _node_from_entry(e: dict[str, Any]) -> dict[str, Any] | None:
        cid = str(e.get("conversation_id") or "").strip()
        card = cards_by_cid.get(cid, {}) if cid else {}
        is_retired = _is_retired_card(e) or _is_retired_card(card)
        if is_retired and not include_retired:
            return None
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        tags = list(e.get("tags") or [])
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = _infer_level_and_role(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, done_state = (
            _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        if done_ok:
            status = "DONE"
        elif e.get("status"):
            status = str(e["status"])
        elif card.get("status"):
            status = str(card["status"])
        elif cid:
            status = get_conv_state(cid)
        else:
            status = "UNLAUNCHED"
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = _resolve_live_steps(cid, card=card, entry=e)
        watchdog_zone = _compute_watchdog_zone(steps)
        model = _resolve_entry_model(e, card)
        return {
            "conversation_id": cid,
            "slot": slot,
            "level": lvl_disp,
            "role": role,
            "model": model,
            "status": status,
            "parent_conversation_id": parent_cid,
            "parent_cid": parent_cid,
            "steps": steps,
            "watchdog_zone": watchdog_zone,
            "retired": is_retired,
            "depth": 0,
            "children": [],
        }

    for e in manifest.get("conversations", []):
        if not isinstance(e, dict):
            continue
        node = _node_from_entry(e)
        if node is None:
            continue
        if node["conversation_id"]:
            nodes[node["conversation_id"]] = node
        else:
            anon_nodes.append(node)

    # Pull in descendant shift cards from shifts_dir (supports discovering L2/L3 cards under manifest L1/L2s).
    added = True
    while added:
        added = False
        for card_cid, card in cards_by_cid.items():
            if card_cid in nodes:
                continue
            is_retired = _is_retired_card(card)
            if is_retired and not include_retired:
                continue
            parent_cid = str(card.get("parent_conversation_id") or "").strip()
            if parent_cid and parent_cid in nodes:
                slot = str(card.get("slot") or "").strip()
                title = str(card.get("title") or "")
                inf_lvl, inf_role = _infer_level_and_role(slot=slot, title=title)
                raw_lvl = str(card.get("level") or inf_lvl).strip()
                try:
                    lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
                except ValueError:
                    lvl_disp = raw_lvl
                role = str(card.get("composable_role") or card.get("role") or inf_role).strip()
                dp = pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
                done_ok, _ = (
                    _check_matching_done_sentinel(dp, expected_cid=card_cid, expected_slot=slot)
                    if dp
                    else (False, "missing")
                )
                status = "DONE" if done_ok else str(card.get("status") or get_conv_state(card_cid))
                eff_parent = parent_cid if parent_cid != card_cid else ""
                steps = _resolve_live_steps(card_cid, card=card, entry=None)
                watchdog_zone = _compute_watchdog_zone(steps)
                model = _resolve_entry_model({}, card)
                nodes[card_cid] = {
                    "conversation_id": card_cid,
                    "slot": slot,
                    "level": lvl_disp,
                    "role": role,
                    "model": model,
                    "status": status,
                    "parent_conversation_id": eff_parent,
                    "parent_cid": eff_parent,
                    "steps": steps,
                    "watchdog_zone": watchdog_zone,
                    "retired": is_retired,
                    "depth": 0,
                    "children": [],
                }
                added = True

    all_nodes = list(nodes.values()) + anon_nodes
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for node in all_nodes:
        parent_cid = node["parent_conversation_id"]
        if parent_cid and parent_cid in nodes and parent_cid != node["conversation_id"]:
            children_map.setdefault(parent_cid, []).append(node)
        else:
            roots.append(node)

    def _sort_key(n: dict[str, Any]) -> tuple[str, str]:
        return (n["slot"], n["conversation_id"])

    roots.sort(key=_sort_key)
    max_depth = 0
    total_nodes = 0
    visited: set[str] = set()

    def _assign(node: dict[str, Any], depth: int) -> None:
        nonlocal max_depth, total_nodes
        cid = node["conversation_id"]
        if cid:
            if cid in visited:
                return
            visited.add(cid)
        node["depth"] = depth
        if depth > max_depth:
            max_depth = depth
        total_nodes += 1
        kids = [
            k for k in sorted(children_map.get(cid, []), key=_sort_key)
            if not k["conversation_id"] or k["conversation_id"] not in visited
        ] if cid else []
        node["children"] = kids
        for kid in kids:
            _assign(kid, depth + 1)

    for root in roots:
        _assign(root, 0)

    # Guard against pure parent cycles with no root: break any unvisited nodes into roots.
    for node in sorted(nodes.values(), key=_sort_key):
        if node["conversation_id"] not in visited:
            roots.append(node)
            _assign(node, 0)

    return {
        "roots": roots,
        "max_depth": max_depth,
        "total_nodes": total_nodes,
    }


def cmd_status(args: argparse.Namespace) -> int:
    raw_manifest = str(getattr(args, "manifest", "") or "").strip()
    include_retired = bool(getattr(args, "include_retired", False))
    if raw_manifest:
        manifest = json.loads(pathlib.Path(raw_manifest).resolve().read_text(encoding="utf-8-sig"))
    else:
        manifest = {"conversations": []}
    shifts_dir = _resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
    )
    cards_by_cid = _load_shift_cards_map(shifts_dir)
    if not raw_manifest:
        entries = [
            card for card in sorted(
                cards_by_cid.values(),
                key=lambda c: (str(c.get("slot") or ""), str(c.get("conversation_id") or "")),
            )
            if include_retired or not _is_retired_card(card)
        ]
        manifest["conversations"] = entries
    if bool(getattr(args, "tree", False)):
        tree = _build_status_tree(manifest, shifts_dir=shifts_dir, include_retired=include_retired)
        print(json.dumps(tree, indent=2), flush=True)
        return 0
    manifest_parent = str(
        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
    ).strip()
    rows = []
    for e in manifest.get("conversations", []):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("conversation_id") or "").strip()
        card = cards_by_cid.get(cid, {}) if cid else {}
        is_retired = _is_retired_card(e) or _is_retired_card(card)
        if is_retired and not include_retired:
            continue
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        tags = list(e.get("tags") or [])
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = _infer_level_and_role(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, done_state = (
            _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        run_state = get_conv_state(cid) if cid else "UNLAUNCHED"
        if done_ok:
            status = "DONE"
        elif e.get("status"):
            status = str(e["status"])
        elif card.get("status"):
            status = str(card["status"])
        else:
            status = run_state
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = _resolve_live_steps(cid, card=card, entry=e)
        rows.append({
            "slot": slot,
            "conversation_id": cid,
            "run_state": run_state,
            "has_done": done_ok,
            "done_state": done_state,
            "model": _resolve_entry_model(e, card),
            "parent_cid": parent_cid,
            "level": lvl_disp,
            "role": role,
            "steps": steps,
            "watchdog_zone": _compute_watchdog_zone(steps),
            "status": status,
            "retired": is_retired,
        })
    print(json.dumps(rows, indent=2), flush=True)
    return 0


def _has_recent_brain_or_swarm_activity(cid: str, *, grace_seconds: float = 900.0) -> bool:
    """Detect active `/swarm` workers or background tasks under `brain/<cid>` while coordinator is IDLE."""
    if not cid:
        return False
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    roots = [pathlib.Path(app_data)] if app_data else []
    roots.append(pathlib.Path.home() / ".gemini" / "antigravity")
    now = time.time()
    for root in roots:
        brain_dir = root / "brain" / cid / ".system_generated"
        swarm_dir = brain_dir / "swarm"
        if not swarm_dir.is_dir():
            continue
        newest = 0.0
        for sub in (swarm_dir, brain_dir / "logs", brain_dir / "tasks"):
            if not sub.is_dir():
                continue
            try:
                newest = max(newest, sub.stat().st_mtime)
                for child in sub.iterdir():
                    try:
                        newest = max(newest, child.stat().st_mtime)
                    except OSError:
                        pass
            except OSError:
                pass
        if newest > 0 and (now - newest) <= grace_seconds:
            return True
    return False


def _safe_cid(conversation_id: str) -> str:
    """Sanitize conversation_id for safe state/sidecar filenames (matches pcp_recovery_hook.py)."""
    cid = str(conversation_id or "default").strip() or "default"
    return "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"


_TELEMETRY_INT_KEYS = ("compactions", "steps", "ops_steps", "strategy_steps")
_TELEMETRY_BOOL_KEYS = ("ci_caught", "ci_failed", "ci_passed")
_STEPS_REASON_RE = re.compile(r"\bsteps\s*=\s*(\d+)\b", re.IGNORECASE)


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _parse_optional_bool(raw: str) -> bool:
    low = str(raw or "").strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    raise argparse.ArgumentTypeError(f"Expected 'true' or 'false', got {raw!r}.")


def _add_telemetry_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--artifact-dir", default="", help="Optional artifact directory for locating scratch/.pcp_state.json")
    parser.add_argument("--steps", type=int, default=None, help="Explicit total steps telemetry override")
    parser.add_argument("--ops-steps", type=int, default=None, help="Explicit ops steps telemetry override")
    parser.add_argument("--strategy-steps", type=int, default=None, help="Explicit strategy steps telemetry override")
    parser.add_argument("--compactions", type=int, default=None, help="Explicit compactions telemetry override")
    parser.add_argument("--ci-caught", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_caught telemetry override")
    parser.add_argument("--ci-failed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_failed telemetry override")
    parser.add_argument("--ci-passed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_passed telemetry override")


def _extract_telemetry_overrides(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        val = getattr(args, key, None)
        if _is_finite_num(val):
            out[key] = int(val)
    for key in _TELEMETRY_BOOL_KEYS:
        val = getattr(args, key, None)
        if isinstance(val, bool):
            out[key] = val
    return out


def _read_json_dict_quiet(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _extract_valid_telemetry(data: dict[str, Any]) -> dict[str, Any]:
    """Extract only real observed telemetry fields (strict anti-fabrication)."""
    out: dict[str, Any] = {}
    for key in ("compactions", "steps"):
        val = data.get(key)
        if _is_finite_num(val):
            out[key] = int(val)
    ops_val = data.get("ops_steps")
    strat_val = data.get("strategy_steps")
    if _is_finite_num(ops_val) and _is_finite_num(strat_val):
        ops_int = int(ops_val)
        strat_int = int(strat_val)
        if ops_int + strat_int > 0:
            out["ops_steps"] = ops_int
            out["strategy_steps"] = strat_int
    for key in _TELEMETRY_BOOL_KEYS:
        val = data.get(key)
        if isinstance(val, bool):
            out[key] = val
    return out


def load_pcp_telemetry(
    conversation_id: str,
    *,
    search_dirs: list[pathlib.Path] | None = None,
    artifact_dir: str = "",
) -> dict[str, Any]:
    """Load real observed PCP recovery telemetry for `conversation_id` (first matching JSON wins)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return {}
    safe_cid = _safe_cid(cid)
    candidates: list[pathlib.Path] = []
    if str(artifact_dir or "").strip():
        candidates.append(pathlib.Path(artifact_dir) / "scratch" / ".pcp_state.json")
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    brain_roots: list[pathlib.Path] = [pathlib.Path(app_data)] if app_data else []
    brain_roots.append(pathlib.Path.home() / ".gemini" / "antigravity")
    for root in brain_roots:
        p = root / "brain" / safe_cid / "scratch" / ".pcp_state.json"
        if p.is_file():
            candidates.append(p)
    candidates.append(pathlib.Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")

    for path in candidates:
        if not path.is_file():
            continue
        data = _read_json_dict_quiet(path)
        if data is None:
            continue
        file_cid = str(data.get("conversation_id") or "").strip()
        if file_cid != cid:
            continue
        return _extract_valid_telemetry(data)

    for d in (search_dirs or []):
        if d is None:
            continue
        sidecar = pathlib.Path(d) / f"manifest_telemetry_{safe_cid}.json"
        if not sidecar.is_file():
            continue
        data = _read_json_dict_quiet(sidecar)
        if data is None:
            continue
        convs = data.get("conversations")
        if not isinstance(convs, list):
            continue
        for entry in convs:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("conversation_id") or "").strip() == cid:
                return _extract_valid_telemetry(entry)
    return {}


def _merge_telemetry(
    target: dict[str, Any],
    source: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Fill missing keys from `source` without clobbering, then apply explicit `overrides`."""
    changed: list[str] = []
    for key, val in source.items():
        if val is None:
            continue
        if key not in target or target[key] is None:
            target[key] = val
            if key not in changed:
                changed.append(key)
    for key, val in (overrides or {}).items():
        if val is None:
            continue
        if key not in target or target[key] != val or type(target[key]) is not type(val):
            target[key] = val
            if key not in changed:
                changed.append(key)
    return changed


def _aggregate_child_telemetry(
    children: list[dict[str, Any]],
    *,
    artifact_dir: str = "",
) -> tuple[dict[str, Any], int]:
    """Aggregate child telemetry across DONE.json + PCP state without fabricating missing metrics."""
    num_buckets: dict[str, list[int]] = {k: [] for k in _TELEMETRY_INT_KEYS}
    bool_buckets: dict[str, list[bool]] = {k: [] for k in _TELEMETRY_BOOL_KEYS}
    children_reported = 0

    for child in children:
        cid = str(child.get("conversation_id") or "").strip()
        raw_dp = str(child.get("done_sentinel") or "").strip()
        done_path = pathlib.Path(raw_dp) if raw_dp else None
        child_tel: dict[str, Any] = {}
        if done_path is not None and done_path.is_file():
            done_data = _read_json_dict_quiet(done_path)
            if done_data is not None:
                done_cid = str(done_data.get("conversation_id") or "").strip()
                if not cid or done_cid == cid:
                    child_tel = _extract_valid_telemetry(done_data)
        search_dirs = [done_path.parent] if done_path is not None else []
        if cid:
            pcp_tel = load_pcp_telemetry(cid, search_dirs=search_dirs, artifact_dir=artifact_dir)
            _merge_telemetry(child_tel, pcp_tel)
        if not child_tel:
            continue
        children_reported += 1
        for key in _TELEMETRY_INT_KEYS:
            if key in child_tel and _is_finite_num(child_tel[key]):
                num_buckets[key].append(int(child_tel[key]))
        for key in _TELEMETRY_BOOL_KEYS:
            if key in child_tel and isinstance(child_tel[key], bool):
                bool_buckets[key].append(child_tel[key])

    agg: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        if num_buckets[key]:
            agg[key] = sum(num_buckets[key])
    if bool_buckets["ci_failed"]:
        agg["ci_failed"] = any(bool_buckets["ci_failed"])
    if bool_buckets["ci_caught"]:
        agg["ci_caught"] = any(bool_buckets["ci_caught"])
    if bool_buckets["ci_passed"]:
        agg["ci_passed"] = all(bool_buckets["ci_passed"])
    return agg, children_reported


def _active_child_conversations(parent_cid: str, shifts_dir: pathlib.Path | None) -> list[str]:
    """Return active child conversation IDs whose shift card names `parent_cid` as parent."""
    pcid = str(parent_cid or "").strip()
    if not pcid or shifts_dir is None or not shifts_dir.is_dir():
        return []
    active: list[str] = []
    try:
        card_paths = sorted(shifts_dir.glob("*.json"))
    except OSError:
        return []
    for card_path in card_paths:
        card = _read_json_dict_quiet(card_path)
        if card is None:
            continue
        if str(card.get("parent_conversation_id") or "").strip() != pcid:
            continue
        status = str(card.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES or bool(card.get("retired_utc")):
            continue
        child_cid = str(card.get("conversation_id") or card_path.stem).strip()
        child_slot = str(card.get("slot") or "").strip()
        raw_dp = str(card.get("done_sentinel") or "").strip()
        if raw_dp:
            dp = pathlib.Path(raw_dp)
            if dp.is_file():
                done_ok, _ = _check_matching_done_sentinel(
                    dp,
                    expected_cid=child_cid,
                    expected_slot=child_slot,
                )
                if done_ok:
                    continue
        if child_cid:
            active.append(child_cid)
    return active


def cmd_watch(args: argparse.Namespace) -> int:
    spec_path = pathlib.Path(args.manifest).resolve()
    manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    entries = [e for e in manifest["conversations"] if e.get("conversation_id")]
    if args.slots:
        wanted = {s.strip() for s in args.slots.split(",") if s.strip()}
        entries = [e for e in entries if e["slot"] in wanted]
    if not entries:
        print("[watch] No launched conversations found in manifest.", flush=True)
        return 1

    raw_shifts_dir = str(getattr(args, "shifts_dir", "") or manifest.get("shifts_dir") or "").strip()
    repo_root_hint = str(manifest.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        shifts_dir: pathlib.Path | None = pathlib.Path(raw_shifts_dir).resolve()
    else:
        try:
            paths_cfg = config_loader.resolve_paths(ws_hint)
            sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
            shifts_dir = pathlib.Path(sdir_cfg).resolve() if sdir_cfg else pcp_engine.resolve_shifts_dir(ws_hint)
        except Exception:
            shifts_dir = pcp_engine.resolve_shifts_dir(ws_hint)
    only_done = bool(getattr(args, "only_done", False))

    seen_running = {e["slot"]: False for e in entries}
    idle_streaks = {e["slot"]: 0 for e in entries}
    t0 = time.monotonic()
    last_line = None
    swarm_grace = getattr(args, "swarm_idle_grace", 900.0)

    while True:
        elapsed = time.monotonic() - t0
        parts, newly_settled, finished_count, idle_no_done = [], [], 0, []
        for e in entries:
            slot, cid = e["slot"], e["conversation_id"]
            st = get_conv_state(cid)
            swarm_busy = (st == "IDLE") and _has_recent_brain_or_swarm_activity(cid, grace_seconds=swarm_grace)
            children_busy = (st == "IDLE") and (not swarm_busy) and bool(_active_child_conversations(cid, shifts_dir))
            if st == "RUNNING" or swarm_busy or children_busy:
                if st == "RUNNING":
                    seen_running[slot] = True
                idle_streaks[slot] = 0
            elif st == "IDLE" and (seen_running[slot] or elapsed >= 20.0):
                idle_streaks[slot] += 1

            raw_dp = str(e.get("done_sentinel") or "").strip()
            if not raw_dp and e.get("output_dir"):
                raw_dp = str(pathlib.Path(e["output_dir"]) / "DONE.json")
            dp = pathlib.Path(raw_dp) if raw_dp else None
            done_ok, done_state = (
                _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
                if dp is not None
                else (False, "missing")
            )

            if done_ok:
                finished_count += 1
                tag = "DONE"
                newly_settled.append((slot, cid, tag))
            elif (not only_done) and idle_streaks[slot] >= 3:
                finished_count += 1
                tag = "IDLE_NO_DONE"
                newly_settled.append((slot, cid, tag))
                idle_no_done.append((slot, cid, done_state))
            else:
                if done_state in ("STALE_DONE", "INVALID_DONE"):
                    tag = done_state
                elif swarm_busy:
                    tag = "swarm_active"
                elif children_busy:
                    tag = "children_active"
                else:
                    tag = "working"
            parts.append(f"{slot}:{st}/{tag}")

        line = " | ".join(parts)
        if line != last_line:
            print(f"[{elapsed:6.1f}s] {line}", flush=True)
            last_line = line

        if args.wake_mode == "all" and finished_count == len(entries):
            if idle_no_done:
                print(f"[WAKE_ALL_INCOMPLETE] Settled with idle_no_done={idle_no_done} all={newly_settled}", flush=True)
                return 3
            print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {newly_settled}", flush=True)
            return 0
        if args.wake_mode == "any" and newly_settled:
            print(f"[WAKE_ANY] Settled: {newly_settled}", flush=True)
            return 0
        if elapsed >= args.max_wait:
            print(f"[TIMEOUT] Reached max_wait={args.max_wait}s ({finished_count}/{len(entries)} settled)", flush=True)
            return 2
        time.sleep(args.interval)


def _stamp_retired_shift_cards(
    cid: str,
    *,
    archived: bool,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
) -> list[str]:
    """Locate and atomically stamp all shift cards associated with `cid` as retired."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    ts = now_utc or _utc_now_iso()
    manifest: dict[str, Any] = {}
    if str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = _read_json_dict_quiet(mp)
            if isinstance(loaded, dict):
                manifest = loaded

    resolved_shifts_dir = _resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
    )

    queue: list[pathlib.Path] = []
    seen_keys: set[str] = set()

    def _enqueue(raw_path: pathlib.Path | str) -> None:
        if isinstance(raw_path, str):
            if not raw_path.strip():
                return
            p = pathlib.Path(raw_path)
        else:
            p = raw_path
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        key = _norm_dedup_path_key(resolved)
        if key not in seen_keys:
            seen_keys.add(key)
            queue.append(resolved)

    def _enqueue_derived_from_record(rec: dict[str, Any]) -> None:
        if _is_nonempty_str(rec.get("pcp_card_path")):
            _enqueue(str(rec["pcp_card_path"]))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if _is_nonempty_str(idx_path):
                    _enqueue(str(idx_path))
        if _is_nonempty_str(rec.get("output_dir")):
            _enqueue(pathlib.Path(str(rec["output_dir"])) / "pcp_card.json")
        if _is_nonempty_str(rec.get("done_sentinel")):
            _enqueue(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if _is_nonempty_str(rec.get("deliverable_path")):
            _enqueue(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")

    if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
        _enqueue(resolved_shifts_dir / f"{clean_cid}.json")
        try:
            card_files = sorted(resolved_shifts_dir.glob("*.json"))
        except OSError:
            card_files = []
        for cp in card_files:
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            if str(card.get("conversation_id") or "").strip() == clean_cid:
                _enqueue(cp)

    for entry in manifest.get("conversations", []):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("conversation_id") or "").strip() != clean_cid:
            continue
        for cand, _ in _collect_deduped_card_paths(entry, clean_cid, resolved_shifts_dir):
            _enqueue(cand)
        _enqueue_derived_from_record(entry)

    updated_paths: list[str] = []
    idx = 0
    while idx < len(queue):
        cp = queue[idx]
        idx += 1
        if not cp.is_file():
            continue
        card = _read_json_dict_quiet(cp)
        if card is None:
            continue
        card_cid = str(card.get("conversation_id") or "").strip()
        if card_cid and card_cid != clean_cid:
            continue
        _enqueue_derived_from_record(card)
        updated_card = dict(card)
        updated_card["status"] = "retired"
        updated_card["retired_utc"] = ts
        updated_card["archived"] = bool(archived)
        updated_card["updated_utc"] = ts
        _atomic_write_json(cp, updated_card)
        updated_paths.append(str(cp))

    return updated_paths


def cmd_retire(args: argparse.Namespace) -> int:
    d = call_cs("GetConversation", {"conversationId": args.conversation_id})
    c = d.get("conversation", d)
    old_title = c.get("annotations", {}).get("title") or c.get("state", {}).get("summary") or args.conversation_id
    prefix = args.prefix or "[SHIFT-ENDED]"
    new_title = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
    old_tags = list(c.get("annotations", {}).get("tags") or c.get("metadata", {}).get("tags") or [])
    if "shift-ended" not in old_tags:
        old_tags.append("shift-ended")
    call_cs(
        "UpdateConversation",
        {
            "conversationId": args.conversation_id,
            "annotations": {
                "title": new_title,
                "pinned": False,
                "archived": bool(args.archive),
                "tags": old_tags,
            },
        },
    )
    now_utc = _utc_now_iso()
    cards_updated = _stamp_retired_shift_cards(
        args.conversation_id,
        archived=bool(args.archive),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        manifest_path=str(getattr(args, "manifest", "") or ""),
        now_utc=now_utc,
    )
    print(
        json.dumps(
            {
                "retired": args.conversation_id,
                "new_title": new_title,
                "archived": bool(args.archive),
                "cards_updated": cards_updated,
                "retired_utc": now_utc,
            }
        ),
        flush=True,
    )
    return 0


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
) -> pathlib.Path | None:
    raw_shifts_dir = str(shifts_dir or manifest.get("shifts_dir") or "").strip()
    repo_root_hint = str(repo_root or manifest.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        return pathlib.Path(raw_shifts_dir).resolve()
    primary_root = _resolve_primary_repo_root(ws_hint)
    effective_hint = primary_root if primary_root is not None else ws_hint
    try:
        paths_cfg = config_loader.resolve_paths(effective_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return pathlib.Path(sdir_cfg).resolve()
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (pathlib.Path(raw_ops) / "shifts").resolve()
        return pcp_engine.resolve_shifts_dir(effective_hint)
    except Exception:
        return pcp_engine.resolve_shifts_dir(effective_hint)


def _norm_dedup_path_key(path: pathlib.Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


def _collect_deduped_card_paths(
    entry: dict[str, Any],
    cid: str,
    shifts_dir: pathlib.Path | None,
) -> list[tuple[pathlib.Path, bool]]:
    """Return deduplicated (resolved_path, explicit) candidate shift card paths for an entry."""
    raw_candidates: list[tuple[pathlib.Path, bool]] = []
    if _is_nonempty_str(entry.get("pcp_card_path")):
        raw_candidates.append((pathlib.Path(str(entry["pcp_card_path"])), True))
    if _is_nonempty_str(entry.get("output_dir")):
        raw_candidates.append((pathlib.Path(str(entry["output_dir"])) / "pcp_card.json", False))
    indices = entry.get("pcp_card_indices")
    if isinstance(indices, list):
        for idx_path in indices:
            if _is_nonempty_str(idx_path):
                raw_candidates.append((pathlib.Path(str(idx_path)), True))
    if shifts_dir is not None and cid:
        raw_candidates.append((shifts_dir / f"{cid}.json", False))

    deduped: list[tuple[pathlib.Path, bool]] = []
    seen_idx: dict[str, int] = {}
    for cand, explicit in raw_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        key = _norm_dedup_path_key(resolved)
        if key in seen_idx:
            if explicit and not deduped[seen_idx[key]][1]:
                deduped[seen_idx[key]] = (resolved, True)
            continue
        seen_idx[key] = len(deduped)
        deduped.append((resolved, explicit))
    return deduped


def _format_rebind_notice(
    *,
    slot: str,
    old_parent_cid: str,
    new_parent_cid: str,
    manifest_path: pathlib.Path | None,
) -> str:
    old_part = f"`{old_parent_cid}`" if old_parent_cid else "(unset)"
    slot_part = f" for slot `{slot}`" if slot else ""
    manifest_part = f"manifest: `{manifest_path}`" if manifest_path is not None else "auto-discovered"
    return (
        f"[L0 REBIND — DO NOT REPLY]\n"
        f"Your parent conversation{slot_part} has rotated from {old_part} to `{new_parent_cid}` "
        f"({manifest_part}).\n"
        f"Update your reply target to `{new_parent_cid}` for all future `send_message` handoffs and closeout reports. "
        f"Do NOT reply to this notice."
    )


def _notify_child_rebind(
    cid: str,
    old_parent_cid: str,
    new_parent_cid: str,
    slot: str,
    manifest_path: pathlib.Path | None,
) -> dict[str, Any]:
    text = _format_rebind_notice(
        slot=slot,
        old_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        manifest_path=manifest_path,
    )
    return send_conversation_message(cid, text)


def _build_manifest_entry_from_card(card: dict[str, Any], cid: str, card_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Extract a clean manifest conversation entry from a shift card."""
    keep_keys = (
        "slot",
        "title",
        "conversation_id",
        "parent_conversation_id",
        "output_dir",
        "done_sentinel",
        "deliverable_path",
        "pcp_level",
        "pcp_role",
        "level",
        "role",
        "composable_role",
        "pcp_card_path",
        "pcp_card_indices",
        "requested_model",
        "effective_model_arg",
        "model",
        "status",
        "tags",
        "gh_epic",
        "gh_issue",
        "owned_globs",
        "archived",
        "retired_utc",
    )
    entry: dict[str, Any] = {}
    for k in keep_keys:
        if k in card and card[k] is not None:
            entry[k] = card[k]
    entry["conversation_id"] = cid
    if card_path is not None and not _is_nonempty_str(entry.get("pcp_card_path")):
        entry["pcp_card_path"] = str(card_path)
    return entry


def rebind_children(
    *,
    manifest_path: str | pathlib.Path = "",
    new_parent_cid: str = "",
    from_parent_cid: str = "",
    out_manifest_path: str | pathlib.Path = "",
    dry_run: bool = False,
    no_notify: bool = False,
    shifts_dir: str = "",
    repo_root: str = "",
    slot: str = "",
) -> tuple[dict[str, Any], int]:
    """Atomically rebind active child conversations and shift cards to a new parent CID."""
    clean_new_parent = str(new_parent_cid or "").strip()
    if not clean_new_parent:
        return {"action": "rebind", "error": "--parent-cid (or --to-parent) must be a non-empty string."}, 2

    clean_from_parent = str(from_parent_cid or "").strip()
    raw_manifest = str(manifest_path or "").strip()
    if not raw_manifest and not clean_from_parent:
        return {"action": "rebind", "error": "Provide --manifest and/or --from-parent."}, 2

    mp: pathlib.Path | None = None
    manifest: dict[str, Any] = {"conversations": []}
    discovered_count = 0
    if raw_manifest:
        mp = pathlib.Path(raw_manifest).resolve()
        if not mp.is_file():
            return {"action": "rebind", "error": f"Manifest not found: {mp}"}, 2
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return {"action": "rebind", "error": f"Failed to read manifest {mp}: {exc}"}, 2
        if not isinstance(manifest, dict) or not isinstance(manifest.get("conversations"), list):
            return {"action": "rebind", "error": f"Manifest must be a JSON object with a 'conversations' list: {mp}"}, 2

    resolved_shifts_dir = _resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
    )
    old_manifest_parent = str(manifest.get("parent_conversation_id") or "").strip()
    slot_filter = str(slot or "").strip()

    if mp is not None:
        all_entries = [e for e in manifest["conversations"] if isinstance(e, dict)]
        if clean_from_parent:
            all_entries = [
                e for e in all_entries
                if (str(e.get("parent_conversation_id") or "").strip() or old_manifest_parent) == clean_from_parent
            ]
        if slot_filter:
            targets = [e for e in all_entries if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found in manifest {mp}"}, 2
        else:
            targets = all_entries
        discovered_count = len(targets)
    else:
        targets = []
        if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
            try:
                card_paths = sorted(resolved_shifts_dir.glob("*.json"))
            except OSError:
                card_paths = []
            seen_cids: set[str] = set()
            for cp in card_paths:
                card = _read_json_dict_quiet(cp)
                if card is None:
                    continue
                if str(card.get("parent_conversation_id") or "").strip() != clean_from_parent:
                    continue
                card_cid = str(card.get("conversation_id") or cp.stem).strip()
                if not card_cid or card_cid in seen_cids:
                    continue
                seen_cids.add(card_cid)
                targets.append(_build_manifest_entry_from_card(card, card_cid, cp))
        if slot_filter:
            targets = [e for e in targets if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found under parent {clean_from_parent!r}"}, 2
        discovered_count = len(targets)

    if clean_from_parent:
        old_parent_summary = clean_from_parent
    elif slot_filter and len(targets) == 1:
        old_parent_summary = str(targets[0].get("parent_conversation_id") or old_manifest_parent).strip()
    else:
        old_parent_summary = old_manifest_parent

    raw_out_manifest = str(out_manifest_path or "").strip()
    out_mp: pathlib.Path | None = pathlib.Path(raw_out_manifest).resolve() if raw_out_manifest else None
    out_manifest_written = False

    now_utc = _utc_now_iso()
    rebound: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    surviving_entries: list[dict[str, Any]] = []
    would_notify: list[str] = []
    notify_errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    manifest_dirty = False
    had_card_write_error = False
    pending_notifications: list[tuple[dict[str, Any], str, str, str]] = []

    for entry in targets:
        e_slot = str(entry.get("slot") or "").strip()
        cid = str(entry.get("conversation_id") or "").strip()
        if not cid:
            skipped.append({"slot": e_slot, "conversation_id": "", "reason": "unlaunched"})
            continue

        e_status = str(entry.get("status") or "").strip().lower()
        if e_status in TERMINAL_SHIFT_STATUSES or bool(entry.get("retired_utc")) or bool(entry.get("archived")):
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "inactive_status"})
            continue

        raw_dp = str(entry.get("done_sentinel") or "").strip()
        if not raw_dp and entry.get("output_dir"):
            raw_dp = str(pathlib.Path(str(entry["output_dir"])) / "DONE.json")
        if raw_dp:
            dp = pathlib.Path(raw_dp)
            if dp.is_file():
                done_ok, _ = _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=e_slot)
                if done_ok:
                    skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "done_sentinel"})
                    continue

        card_candidates = _collect_deduped_card_paths(entry, cid, resolved_shifts_dir)
        card_records: list[tuple[pathlib.Path, dict[str, Any]]] = []
        card_skip_reason = ""
        entry_warnings: list[str] = []
        for cp, explicit in card_candidates:
            if not cp.is_file():
                if explicit:
                    entry_warnings.append(f"Missing shift card for {e_slot or cid}: {cp}")
                continue
            card = _read_json_dict_quiet(cp)
            if card is None:
                entry_warnings.append(f"Unreadable or non-object shift card for {e_slot or cid}: {cp}")
                continue
            card_cid = str(card.get("conversation_id") or "").strip()
            if card_cid and card_cid != cid:
                entry_warnings.append(
                    f"Skipping shift card with mismatched conversation_id ({card_cid!r} != {cid!r}): {cp}"
                )
                continue
            card_status = str(card.get("status") or "").strip().lower()
            if card_status in TERMINAL_SHIFT_STATUSES or bool(card.get("retired_utc")) or bool(card.get("archived")):
                card_skip_reason = "card_retired"
                break
            card_dp = str(card.get("done_sentinel") or "").strip()
            if card_dp and card_dp != raw_dp:
                cdp = pathlib.Path(card_dp)
                if cdp.is_file():
                    c_done_ok, _ = _check_matching_done_sentinel(cdp, expected_cid=cid, expected_slot=e_slot)
                    if c_done_ok:
                        card_skip_reason = "done_sentinel"
                        break
            card_records.append((cp, card))

        if card_skip_reason:
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": card_skip_reason})
            continue
        warnings.extend(entry_warnings)

        # Preserve linked card metadata on surviving entries for --out-manifest.
        surv_entry = dict(entry)
        for _, c_rec in card_records:
            for k in ("pcp_card_path", "pcp_card_indices", "output_dir", "done_sentinel", "deliverable_path", "requested_model", "effective_model_arg", "pcp_level", "pcp_role"):
                if k not in surv_entry and k in c_rec and c_rec[k] is not None:
                    surv_entry[k] = c_rec[k]

        entry_old_parent = str(entry.get("parent_conversation_id") or "").strip()
        entry_effective_old = entry_old_parent or old_manifest_parent or clean_from_parent
        entry_needs_update = entry_old_parent != clean_new_parent
        cards_to_update = [
            (cp, card)
            for cp, card in card_records
            if str(card.get("parent_conversation_id") or "").strip() != clean_new_parent
        ]

        if not entry_needs_update and not cards_to_update:
            unchanged.append({"slot": e_slot, "conversation_id": cid, "reason": "already_bound"})
            surviving_entries.append(surv_entry)
            continue

        if dry_run:
            rec = {
                "slot": e_slot,
                "conversation_id": cid,
                "cards_updated": [str(cp) for cp, _ in cards_to_update],
                "notified": False,
            }
            rebound.append(rec)
            surv_entry["parent_conversation_id"] = clean_new_parent
            surviving_entries.append(surv_entry)
            if not no_notify:
                would_notify.append(cid)
            continue

        if entry_needs_update:
            if entry_old_parent:
                entry["previous_parent_conversation_id"] = entry_old_parent
            elif entry_effective_old and entry_effective_old != clean_new_parent:
                entry["previous_parent_conversation_id"] = entry_effective_old
            entry["parent_conversation_id"] = clean_new_parent
            entry["rebind_utc"] = now_utc
            if mp is not None:
                manifest_dirty = True

        updated_cards: list[str] = []
        for cp, card in cards_to_update:
            updated_card = dict(card)
            card_old_parent = str(updated_card.get("parent_conversation_id") or "").strip()
            if card_old_parent:
                updated_card["previous_parent_conversation_id"] = card_old_parent
            updated_card["parent_conversation_id"] = clean_new_parent
            updated_card["rebind_utc"] = now_utc
            updated_card["updated_utc"] = now_utc
            try:
                _atomic_write_json(cp, updated_card)
                updated_cards.append(str(cp))
            except Exception as exc:
                had_card_write_error = True
                warnings.append(f"Failed to update shift card {cp} for {e_slot or cid}: {exc}")

        surv_entry["parent_conversation_id"] = clean_new_parent
        surv_entry["rebind_utc"] = now_utc
        if entry_effective_old and entry_effective_old != clean_new_parent:
            surv_entry["previous_parent_conversation_id"] = entry_effective_old
        surviving_entries.append(surv_entry)

        rec = {
            "slot": e_slot,
            "conversation_id": cid,
            "cards_updated": updated_cards,
            "notified": False,
        }
        rebound.append(rec)
        if not no_notify:
            pending_notifications.append((rec, cid, entry_effective_old, e_slot))

    if not dry_run:
        if mp is not None:
            should_update_top = (
                not slot_filter
                and old_manifest_parent != clean_new_parent
                and (not clean_from_parent or old_manifest_parent == clean_from_parent)
            )
            if should_update_top:
                if old_manifest_parent:
                    manifest["previous_parent_conversation_id"] = old_manifest_parent
                manifest["parent_conversation_id"] = clean_new_parent
                manifest["rebind_utc"] = now_utc
                manifest_dirty = True
            if manifest_dirty:
                _atomic_write_json(mp, manifest)

        if out_mp is not None:
            proj_id = str(manifest.get("project_id") or "").strip()
            if not proj_id:
                for se in surviving_entries:
                    cand_pid = str(se.get("project_id") or "").strip()
                    if cand_pid:
                        proj_id = cand_pid
                        break
            if not proj_id:
                try:
                    cwd_hint = pathlib.Path(repo_root) if str(repo_root or "").strip() else None
                    proj_id = resolve_project_id(manifest=manifest, cwd=cwd_hint)
                except Exception:
                    proj_id = ""
            out_obj = {
                "project_id": proj_id,
                "parent_conversation_id": clean_new_parent,
                "rebind_utc": now_utc,
                "conversations": surviving_entries,
            }
            _atomic_write_json(out_mp, out_obj)
            out_manifest_written = True

        notify_manifest = mp if mp is not None else out_mp
        for rec, cid, eff_old, e_slot in pending_notifications:
            try:
                _notify_child_rebind(cid, eff_old, clean_new_parent, e_slot, notify_manifest)
                rec["notified"] = True
            except Exception as exc:
                notify_errors.append({
                    "slot": e_slot,
                    "conversation_id": cid,
                    "error": str(exc),
                })

    result = {
        "action": "rebind",
        "manifest": str(mp) if mp is not None else "",
        "old_parent_cid": old_parent_summary,
        "new_parent_cid": clean_new_parent,
        "out_manifest": str(out_mp) if out_mp is not None else "",
        "out_manifest_written": out_manifest_written,
        "discovered_count": discovered_count,
        "dry_run": bool(dry_run),
        "no_notify": bool(no_notify),
        "rebound": rebound,
        "skipped": skipped,
        "unchanged": unchanged,
        "would_notify": would_notify,
        "notify_errors": notify_errors,
        "warnings": warnings,
    }
    exit_code = 1 if (notify_errors or had_card_write_error) else 0
    return result, exit_code


def cmd_rebind(args: argparse.Namespace) -> int:
    to_parent = (
        str(getattr(args, "to_parent", "") or "").strip()
        or str(getattr(args, "parent_cid", "") or "").strip()
    )
    result, rc = rebind_children(
        manifest_path=str(getattr(args, "manifest", "") or ""),
        new_parent_cid=to_parent,
        from_parent_cid=str(getattr(args, "from_parent", "") or ""),
        out_manifest_path=str(getattr(args, "out_manifest", "") or ""),
        dry_run=bool(args.dry_run),
        no_notify=bool(args.no_notify),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    print(json.dumps(result, indent=2), file=stream, flush=True)
    return rc


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _validate_l3_telemetry_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional L3 delegation telemetry fields in DONE.json."""
    errs: list[str] = []
    for key in ("l3_children_count", "l3_subagents_count"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errs.append(f"invalid_{key}:{val!r}")
    if "independent_verifier_used" in data and data["independent_verifier_used"] is not None:
        if not isinstance(data["independent_verifier_used"], bool):
            errs.append(f"invalid_independent_verifier_used:{data['independent_verifier_used']!r}")
    if "delegation_mode" in data and data["delegation_mode"] is not None:
        dm = data["delegation_mode"]
        if not isinstance(dm, str) or not dm.strip() or dm.strip() not in VALID_DELEGATION_MODES:
            errs.append(f"invalid_delegation_mode:{dm!r}")
    return errs


def _validate_honesty_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional Founder v1.2.0 DONE.json honesty ladder and capability-accounting fields."""
    errs: list[str] = []
    if "verification_tier" in data and data["verification_tier"] is not None:
        vt = data["verification_tier"]
        if not isinstance(vt, str) or vt.strip().lower() not in VALID_VERIFICATION_TIERS:
            errs.append(f"invalid_verification_tier:{vt!r}")
    if "activated_live" in data and data["activated_live"] is not None:
        if not isinstance(data["activated_live"], bool):
            errs.append(f"invalid_activated_live:{data['activated_live']!r}")
    if "capability_accounting" in data and data["capability_accounting"] is not None:
        ca = data["capability_accounting"]
        if not isinstance(ca, list):
            errs.append("invalid_capability_accounting:must_be_list")
        else:
            for idx, item in enumerate(ca):
                if not isinstance(item, dict):
                    errs.append(f"invalid_capability_accounting[{idx}]:must_be_object")
                    continue
                if not _is_nonempty_str(item.get("removed_capability")):
                    errs.append(f"invalid_capability_accounting[{idx}]:missing_removed_capability")
                has_new_home = _is_nonempty_str(item.get("new_home"))
                has_retired = _is_nonempty_str(item.get("retired_reason"))
                if not (has_new_home or has_retired):
                    errs.append(
                        f"invalid_capability_accounting[{idx}]:requires_new_home_or_retired_reason"
                    )
    return errs


_SIGNAL_RECEIPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_sha", re.compile(r"(?<![A-Za-z0-9])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}(?![A-Za-z0-9])")),
    ("diff_stat", re.compile(r"\b\d+\s+files?\s+changed\b|\binsertions?\(\+\)|\bdeletions?\(-\)", re.IGNORECASE)),
    ("test_output", re.compile(r"\b\d+\s+passed\b|\bpytest\b|\bPASS:|command exited|\bRan\s+\d+\s+tests?\b", re.IGNORECASE)),
    ("exit_code", re.compile(r"\bexit(?:ed)?(?:\s+(?:with\s+)?code)?\s*[=:]?\s*\d+\b|\brc\s*=\s*\d+\b", re.IGNORECASE)),
    (
        "artifact_path",
        re.compile(
            r"(?:\.json|\.py|\.md|\.toml|\.yml|\.yaml|\.sh|\.ps1)\b(?::\d+|#L\d+)?|file://|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+",
            re.IGNORECASE,
        ),
    ),
)
_THEATER_PROSE_RE = re.compile(
    r"\b(?:successfully completed|seamlessly|excited to|thrilled to|flawless(?:ly)?|"
    r"100%\s+done|everything looks great|comprehensive solution|robust and scalable|"
    r"mission accomplished|rock[- ]solid|effortlessly)\b",
    re.IGNORECASE,
)
_RUNTIME_PATH_HINT_RE = re.compile(
    r"(?:^|[/\\])(?:scripts|hooks|src|bin)[/\\]|(?:\.py|\.sh|\.ps1|\.js|\.ts)\b|\bcli\b",
    re.IGNORECASE,
)


def _inspect_deliverable_signal_first(deliv_path: pathlib.Path | None) -> dict[str, Any]:
    """Check leading 25 non-empty lines of deliverable.md for primary tool receipts."""
    if deliv_path is None or not deliv_path.is_file():
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    try:
        text = deliv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    leading = [ln.strip() for ln in text.splitlines() if ln.strip()][:25]
    if not leading:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    sample = "\n".join(leading)
    categories = [name for name, pat in _SIGNAL_RECEIPT_PATTERNS if pat.search(sample)]
    theater_hits = sorted({m.group(0).lower() for m in _THEATER_PROSE_RE.finditer(sample)})
    return {
        "signal_first": len(categories) > 0,
        "receipt_categories": categories,
        "theater_hits": theater_hits,
    }


def _collect_runtime_path_hints(data: dict[str, Any], sibling_card: pathlib.Path) -> list[str]:
    hints: list[str] = []
    for key in ("files_changed", "changed_files", "owned_globs", "sniper_files"):
        vals = data.get(key)
        if isinstance(vals, list):
            for v in vals:
                if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                    hints.append(str(v))
    if sibling_card.is_file():
        card = _read_json_dict_quiet(sibling_card)
        if card is not None:
            for key in ("owned_globs", "sniper_files"):
                vals = card.get(key)
                if isinstance(vals, list):
                    for v in vals:
                        if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                            hints.append(str(v))
    return list(dict.fromkeys(hints))


def assess_done_honesty(path: pathlib.Path, data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-fatal honesty ladder warnings and signal_first score for DONE.json."""
    warnings: list[str] = []
    raw_tier = data.get("verification_tier")
    norm_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
    activated_live = data.get("activated_live") if isinstance(data.get("activated_live"), bool) else None
    cap_acct = data.get("capability_accounting") if isinstance(data.get("capability_accounting"), list) else []

    runtime_hints = _collect_runtime_path_hints(data, path.parent / "pcp_card.json")
    if norm_tier == "unit_verified":
        if activated_live is False:
            warnings.append(
                "verification_tier is 'unit_verified' and activated_live is false: live runtime path has not been exercised."
            )
        elif runtime_hints:
            sample = ", ".join(runtime_hints[:3])
            warnings.append(
                f"verification_tier is 'unit_verified' alongside runtime/CLI/hook paths ({sample}): verify live execution before closeout."
            )
        else:
            warnings.append(
                "verification_tier is 'unit_verified': unit checks passed, live end-to-end verification not declared."
            )

    if activated_live is False:
        warnings.append(
            "activated_live is false ('Is it on?'): confirm this change is wired and exercised in a real runtime path."
        )

    deliv_raw = data.get("deliverable_path")
    deliv_path = pathlib.Path(str(deliv_raw)) if _is_nonempty_str(deliv_raw) else None
    sig_info = _inspect_deliverable_signal_first(deliv_path)
    signal_first = sig_info["signal_first"]
    if signal_first is False:
        if sig_info["theater_hits"]:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain celebratory prose "
                f"({', '.join(sig_info['theater_hits'][:3])}) without primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )
        else:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain no primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )

    honesty_score = {
        "verification_tier": norm_tier or None,
        "activated_live": activated_live,
        "capability_accounting_count": len(cap_acct),
        "signal_first": signal_first,
        "leading_receipt_categories": sig_info["receipt_categories"],
        "leading_receipt_count": len(sig_info["receipt_categories"]),
        "theater_phrase_hits": sig_info["theater_hits"],
        "warning_count": len(warnings),
    }
    return {
        "warnings": warnings,
        "signal_first": signal_first,
        "honesty_score": honesty_score,
    }


def validate_done_sentinel(
    path: pathlib.Path,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
) -> dict[str, Any]:
    """Full DONE.json validation returning errors, non-fatal honesty warnings, and signal_first score."""
    errs = validate_json_packet(path, "done", expected_cid=expected_cid, expected_slot=expected_slot)
    data = _read_json_dict_quiet(path) if path.is_file() else None
    honesty = assess_done_honesty(path, data) if data is not None else {
        "warnings": [],
        "signal_first": None,
        "honesty_score": None,
    }
    return {
        "valid": len(errs) == 0,
        "file": str(path),
        "kind": "done",
        "errors": errs,
        "warnings": honesty["warnings"],
        "signal_first": honesty["signal_first"],
        "honesty_score": honesty["honesty_score"],
    }
def _is_valid_iso_utc(val: Any) -> bool:
    if not _is_nonempty_str(val):
        return False
    try:
        datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def validate_json_packet(
    path: pathlib.Path,
    kind: str,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
) -> list[str]:
    errs: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return [f"invalid_json: {exc}"]
    if not isinstance(data, dict):
        return ["root must be a JSON object"]
    req = REQUIRED_HANDOFF_KEYS if kind == "handoff" else REQUIRED_DONE_KEYS
    for k in req:
        if k not in data:
            errs.append(f"missing_required_key:{k}")
    if kind == "handoff":
        for k in ("schema_version", "shift_id", "role_level", "conversation_id", "original_intent_verbatim"):
            if not _is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if not _is_valid_iso_utc(data.get("handoff_utc")):
            errs.append("invalid_handoff_utc")
        if str(data.get("trigger_level") or "") not in VALID_TRIGGER_LEVELS:
            errs.append(f"invalid_trigger_level:{data.get('trigger_level')!r}")
        if not isinstance(data.get("trigger_reasons"), list) or not all(_is_nonempty_str(x) for x in data.get("trigger_reasons", [])) or len(data.get("trigger_reasons", [])) < 1:
            errs.append("trigger_reasons must be a non-empty list of strings")
        if not isinstance(data.get("unresolved_tensions"), list):
            errs.append("unresolved_tensions must be a list")
        moves = data.get("first_three_moves")
        if not isinstance(moves, list) or len(moves) < 3 or not all(_is_nonempty_str(m) for m in moves):
            errs.append("first_three_moves must be a list of at least 3 non-empty moves")
    else:
        for k in ("slot", "conversation_id", "deliverable_path"):
            if not _is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if str(data.get("status") or "") not in VALID_DONE_STATUSES:
            errs.append(f"invalid_done_status:{data.get('status')!r}")
        if not _is_valid_iso_utc(data.get("completed_utc")):
            errs.append("invalid_completed_utc")
        if expected_cid and str(data.get("conversation_id") or "") != expected_cid:
            errs.append(f"conversation_id_mismatch:got={data.get('conversation_id')!r},expected={expected_cid!r}")
        if expected_slot and str(data.get("slot") or "") != expected_slot:
            errs.append(f"slot_mismatch:got={data.get('slot')!r},expected={expected_slot!r}")
        deliv = data.get("deliverable_path")
        if _is_nonempty_str(deliv):
            dp = pathlib.Path(str(deliv))
            if not dp.is_file() or dp.stat().st_size == 0:
                errs.append(f"deliverable_missing_or_empty:{deliv}")
        errs.extend(_validate_honesty_fields(data))
        errs.extend(_validate_l3_telemetry_fields(data))
        # Mechanical GitHub Board closeout gate when sibling pcp_card.json binds a GitHub issue/epic
        sibling_card = path.parent / "pcp_card.json"
        if sibling_card.is_file():
            try:
                card_data = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
            except Exception:
                card_data = {}
            if card_data.get("no_gh_issue") is True:
                bound_ticket = ""
            else:
                bound_ticket = str(card_data.get("ticket_issue") or card_data.get("epic_issue") or "").strip()
            if bound_ticket and data.get("gh_issue_updated") is not True:
                errs.append(
                    f"missing_gh_issue_sync:run `gh_board.py transition --issue {bound_ticket} ...` "
                    "and set `\"gh_issue_updated\": true` in DONE.json"
                )
            pr_opened = any(
                _is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("pr_url", "pr_number", "pr")
            )
            has_sha_citation = any(
                _is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("commit_sha", "head_sha", "merge_sha", "sha", "pr_sha", "gh_comment_url")
            )
            if bound_ticket and pr_opened and not has_sha_citation:
                errs.append(
                    f"missing_pr_sha_citation:include `commit_sha`/`head_sha`/`merge_sha`/`sha` "
                    f"(or `gh_comment_url`) when a PR is opened for bound issue #{bound_ticket}"
                )
    return errs


def cmd_validate(args: argparse.Namespace) -> int:
    path = pathlib.Path(args.file)
    if args.kind == "done":
        report = validate_done_sentinel(path)
        if not report["valid"]:
            print(json.dumps(report, indent=2), flush=True)
            return 1
        out: dict[str, Any] = {
            "valid": True,
            "file": args.file,
            "kind": args.kind,
        }
        data = _read_json_dict_quiet(path)
        if data is not None:
            has_honesty_fields = any(
                k in data and data[k] is not None
                for k in ("verification_tier", "activated_live", "capability_accounting")
            )
            honesty_score = report.get("honesty_score") or {}
            has_theater = bool(honesty_score.get("theater_phrase_hits"))
            if has_honesty_fields or report["signal_first"] is True or has_theater:
                out["warnings"] = report["warnings"]
                out["signal_first"] = report["signal_first"]
                out["honesty_score"] = report["honesty_score"]
            cid = str(data.get("conversation_id") or "").strip()
            artifact_dir = str(getattr(args, "artifact_dir", "") or "").strip()
            pcp_tel = load_pcp_telemetry(cid, search_dirs=[path.parent], artifact_dir=artifact_dir)
            overrides = _extract_telemetry_overrides(args)
            changed = _merge_telemetry(data, pcp_tel, overrides)
            if changed:
                _atomic_write_json(path, data)
                out["telemetry_recorded"] = changed
        print(json.dumps(out), flush=True)
        return 0
    errs = validate_json_packet(path, args.kind)
    if errs:
        print(json.dumps({"valid": False, "errors": errs}, indent=2), flush=True)
        return 1
    print(json.dumps({"valid": True, "file": args.file, "kind": args.kind}), flush=True)
    return 0


# ---------------------------------------------------------------------------
# Region B (Issue #25): Blackboard, Safe Worktree Audit & Lifecycle CLIs
# ---------------------------------------------------------------------------

TYPED_BLACKBOARD_KINDS = frozenset({"contract", "blocker", "discovery", "graveyard"})
LEGACY_BLACKBOARD_KINDS = frozenset({"unblock", "warning", "note"})
VALID_BLACKBOARD_KINDS = TYPED_BLACKBOARD_KINDS | LEGACY_BLACKBOARD_KINDS
VALID_BLACKBOARD_STATUSES = frozenset({"open", "resolved", "superseded", "active"})
BLACKBOARD_TYPED_SCHEMAS: dict[str, frozenset[str]] = {
    "contract": frozenset({"boundary", "interface", "owner", "frozen"}),
    "blocker": frozenset({"blocked_slot", "owner", "issue", "workaround"}),
    "discovery": frozenset({"evidence", "file_line", "confidence"}),
    "graveyard": frozenset({
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "falsifying_receipt",
        "boundary_conditions",
        "do_instead",
        "signature",
        "files_touched",
    }),
}


def _has_graveyard_receipt(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    for k in ("falsifying_receipt", "falsified_by"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return True
        if isinstance(v, list) and len(v) > 0:
            return True
    return False


def _validate_blackboard_primitive(val: Any, *, label: str) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Blackboard payload {label} must be a finite number.")
        return val
    if isinstance(val, str):
        if not val.strip():
            raise ValueError(f"Blackboard payload {label} must be a non-empty string.")
        return val
    raise ValueError(
        f"Blackboard payload {label} must be a non-empty string, finite number, or boolean (got {type(val).__name__})."
    )


def _validate_blackboard_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Blackboard payload must be a JSON object dict (got {type(payload).__name__}).")
    cleaned: dict[str, Any] = {}
    for raw_k, raw_v in payload.items():
        if not _is_nonempty_str(raw_k):
            raise ValueError("Blackboard payload keys must be non-empty strings.")
        key = str(raw_k).strip()
        if isinstance(raw_v, list):
            if not raw_v:
                raise ValueError(f"Blackboard payload {key!r} list must not be empty.")
            cleaned[key] = [
                _validate_blackboard_primitive(item, label=f"{key}[{idx}]")
                for idx, item in enumerate(raw_v)
            ]
        else:
            cleaned[key] = _validate_blackboard_primitive(raw_v, label=repr(key))
    return cleaned


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _sanitize_scope_segment(scope: str, *, label: str = "scope") -> str:
    import re

    cleaned = str(scope or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned)
    ):
        raise ValueError(
            f"Invalid {label} {scope!r}: must match [A-Za-z0-9._-]+ with no path separators or '..'."
        )
    return cleaned


def _strip_win_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[len("\\\\?\\UNC\\"):]
    if path_str.startswith("\\\\?\\"):
        return path_str[len("\\\\?\\"):]
    return path_str


def _canonical_path(path: str | pathlib.Path) -> pathlib.Path:
    return pathlib.Path(_strip_win_extended_prefix(str(pathlib.Path(path).resolve())))


def _assert_within_dir(target: pathlib.Path, root: pathlib.Path, *, label: str = "path") -> pathlib.Path:
    resolved_root = _canonical_path(root)
    resolved_target = _canonical_path(target)
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(
            f"Refusing {label} outside root boundary: {resolved_target} is not within {resolved_root}"
        )
    return resolved_target


def resolve_blackboard_dir(
    *,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> pathlib.Path:
    """Order: --blackboard-dir -> <ops_dir>/blackboard -> config ops_runtime_dir/blackboard -> <cwd>/.ops/blackboard."""
    if str(blackboard_dir or "").strip():
        return pathlib.Path(blackboard_dir).resolve()
    if str(ops_dir or "").strip():
        return pathlib.Path(ops_dir).resolve() / "blackboard"
    base_cwd = pathlib.Path(cwd).resolve() if cwd is not None else pathlib.Path.cwd().resolve()
    paths = config_loader.resolve_paths(base_cwd)
    runtime_dir = str(paths.get("ops_runtime_dir") or "").strip()
    if runtime_dir:
        return pathlib.Path(runtime_dir).resolve() / "blackboard"
    return base_cwd / ".ops" / "blackboard"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(val: str) -> datetime | None:
    if not _is_nonempty_str(val):
        return None
    try:
        dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


_BLACKBOARD_SEQ_LOCK = threading.Lock()
_BLACKBOARD_LAST_NS = 0
_BLACKBOARD_SEQ = 0


def _next_blackboard_stamp() -> tuple[int, int]:
    """Return a process-wide strictly increasing (epoch_ns, seq) pair."""
    global _BLACKBOARD_LAST_NS, _BLACKBOARD_SEQ
    now_ns = time.time_ns()
    with _BLACKBOARD_SEQ_LOCK:
        if now_ns <= _BLACKBOARD_LAST_NS:
            now_ns = _BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ += 1
        else:
            _BLACKBOARD_LAST_NS = now_ns
            _BLACKBOARD_SEQ = 0
        return now_ns, _BLACKBOARD_SEQ


def _blackboard_sort_key(data: dict[str, Any], filename: str) -> tuple[str, int, int, int, str]:
    raw_ns = data.get("created_ns")
    has_ns = isinstance(raw_ns, int) and not isinstance(raw_ns, bool)
    raw_seq = data.get("created_seq")
    has_seq = isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
    return (
        str(data.get("created_utc") or ""),
        1 if has_ns else 0,
        raw_ns if has_ns else 0,
        raw_seq if has_seq else 0,
        filename,
    )


def _find_blackboard_entry_file(
    scope_dir: pathlib.Path,
    bb_dir: pathlib.Path,
    entry_id: str,
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    target_id = str(entry_id or "").strip()
    if not target_id or not scope_dir.exists() or not scope_dir.is_dir():
        return None
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        try:
            resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
            if not resolved_fp.is_file():
                continue
            data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("id") or "").strip() == target_id:
            return resolved_fp, data
    return None


def blackboard_supersede(
    *,
    scope: str,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Close an existing blackboard entry in-place (bi-temporal: never delete)."""
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded entry id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty entry id string.")
    if str(invalid_at or "").strip():
        if _parse_iso_utc(invalid_at) is None:
            raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")
        eff_invalid_at = str(invalid_at).strip()
    else:
        eff_invalid_at = _utc_now_iso()

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_old)
    if found is None:
        raise ValueError(f"Blackboard entry {clean_old!r} not found in scope {safe_scope!r}.")
    fp, data = found
    data["invalid_at"] = eff_invalid_at
    data["superseded_by"] = clean_new
    data["status"] = "superseded"
    _atomic_write_json(fp, data)
    return data


def blackboard_post(
    *,
    scope: str,
    kind: str,
    message: str,
    author: str = "",
    key: str = "",
    tags: list[str] | None = None,
    status: str = "",
    payload: dict[str, Any] | None = None,
    strict_schema: bool = False,
    valid_from: str = "",
    invalid_at: str = "",
    superseded_by: str = "",
    trust_tier: str = "",
    receipt_verified: bool | None = None,
    supersedes: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    import secrets

    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    if not _is_nonempty_str(message):
        raise ValueError("Blackboard message must be a non-empty string.")

    raw_status = str(status or "").strip().lower()
    if raw_status:
        if raw_status not in VALID_BLACKBOARD_STATUSES:
            raise ValueError(
                f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
            )
        norm_status = raw_status
    elif norm_kind == "blocker":
        norm_status = "open"
    else:
        norm_status = ""

    clean_payload: dict[str, Any] | None = None
    if payload is not None:
        clean_payload = _validate_blackboard_payload(payload)

    if strict_schema and norm_kind in BLACKBOARD_TYPED_SCHEMAS:
        expected_keys = BLACKBOARD_TYPED_SCHEMAS[norm_kind]
        if not clean_payload or not (set(clean_payload.keys()) & expected_keys):
            raise ValueError(
                f"Blackboard kind {norm_kind!r} with --strict-schema requires payload containing at least one of "
                f"{sorted(expected_keys)}."
            )

    clean_supersedes = str(supersedes or "").strip()
    graveyard_meta: dict[str, Any] = {}
    if norm_kind == "graveyard":
        has_receipt = _has_graveyard_receipt(clean_payload)
        raw_tier = str(trust_tier or "").strip().lower()
        if not raw_tier and clean_payload and isinstance(clean_payload.get("trust_tier"), str):
            raw_tier = str(clean_payload["trust_tier"]).strip().lower()
        if raw_tier:
            if raw_tier not in VALID_GRAVEYARD_TRUST_TIERS:
                raise ValueError(
                    f"Invalid graveyard trust_tier {raw_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
                )
            eff_tier = raw_tier
        elif receipt_verified is True:
            eff_tier = "receipt_verified"
        elif receipt_verified is False:
            eff_tier = "unverified_note"
        else:
            eff_tier = "receipt_verified" if has_receipt else "unverified_note"

        if (eff_tier == "receipt_verified" or receipt_verified is True or strict_schema) and not has_receipt:
            raise ValueError(
                "Graveyard entry requires non-empty receipt evidence (`falsifying_receipt` or `falsified_by`) "
                "when trust_tier='receipt_verified' or --strict-schema is set."
            )
        if receipt_verified is False and eff_tier == "receipt_verified":
            raise ValueError(
                "Conflicting graveyard provenance: trust_tier='receipt_verified' cannot have receipt_verified=False."
            )
        eff_verified = bool(eff_tier == "receipt_verified" and has_receipt)

        raw_vf = str(valid_from or "").strip()
        if not raw_vf and clean_payload and isinstance(clean_payload.get("valid_from"), str):
            raw_vf = str(clean_payload["valid_from"]).strip()
        if raw_vf and _parse_iso_utc(raw_vf) is None:
            raise ValueError(f"Invalid graveyard valid_from timestamp: {raw_vf!r}")

        raw_ia = str(invalid_at or "").strip()
        if not raw_ia and clean_payload and isinstance(clean_payload.get("invalid_at"), str):
            raw_ia = str(clean_payload["invalid_at"]).strip()
        if raw_ia and _parse_iso_utc(raw_ia) is None:
            raise ValueError(f"Invalid graveyard invalid_at timestamp: {raw_ia!r}")

        raw_sb = str(superseded_by or "").strip()
        if not raw_sb and clean_payload and isinstance(clean_payload.get("superseded_by"), str):
            raw_sb = str(clean_payload["superseded_by"]).strip()

        graveyard_meta = {
            "valid_from": raw_vf,  # filled with created_utc below if empty
            "invalid_at": raw_ia or None,
            "superseded_by": raw_sb or None,
            "trust_tier": eff_tier,
            "receipt_verified": eff_verified,
        }

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    if clean_supersedes:
        if _find_blackboard_entry_file(scope_dir, bb_dir, clean_supersedes) is None:
            raise ValueError(
                f"Cannot supersede missing blackboard entry {clean_supersedes!r} in scope {safe_scope!r}."
            )

    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    ts_compact = now.strftime("%Y%m%dT%H%M%SZ")
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    token = secrets.token_hex(4)
    entry_id = f"bb-{ts_compact}-{token}"
    filename = f"{ts_compact}_{created_ns:020d}_{created_seq:06d}_{os.getpid()}_{token}.json"
    target = _assert_within_dir(scope_dir / filename, bb_dir, label="blackboard entry")
    clean_tags = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip()]
    entry: dict[str, Any] = {
        "id": entry_id,
        "scope": safe_scope,
        "kind": norm_kind,
        "author": str(author or "").strip(),
        "key": str(key or "").strip(),
        "message": str(message),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
        "tags": clean_tags,
    }
    if norm_status:
        entry["status"] = norm_status
    if clean_payload is not None:
        entry["payload"] = clean_payload
    if graveyard_meta:
        graveyard_meta["valid_from"] = graveyard_meta["valid_from"] or created_utc
        entry.update(graveyard_meta)
    if clean_supersedes:
        entry["supersedes"] = clean_supersedes
    _atomic_write_json(target, entry)
    if clean_supersedes:
        blackboard_supersede(
            scope=safe_scope,
            old_id=clean_supersedes,
            superseded_by=entry_id,
            invalid_at=created_utc,
            ops_dir=ops_dir,
            blackboard_dir=blackboard_dir,
            cwd=cwd,
        )
    return entry


def blackboard_read(
    *,
    scope: str = "",
    kind: str = "",
    entry_type: str = "",
    status: str = "",
    key: str = "",
    since_utc: str = "",
    limit: int = 0,
    for_injection: bool = False,
    include_superseded: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    since_dt: datetime | None = None
    if str(since_utc or "").strip():
        since_dt = _parse_iso_utc(since_utc)
        if since_dt is None:
            raise ValueError(f"Invalid --since-utc timestamp: {since_utc!r}")
    norm_kind_arg = str(kind or "").strip().lower()
    norm_type_arg = str(entry_type or "").strip().lower()
    if norm_kind_arg and norm_type_arg and norm_kind_arg != norm_type_arg:
        raise ValueError(
            f"Conflicting blackboard filters: --kind={kind!r} vs --type={entry_type!r}."
        )
    norm_kind = norm_kind_arg or norm_type_arg
    if norm_kind and norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind or entry_type!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    norm_status = str(status or "").strip().lower()
    if norm_status and norm_status not in VALID_BLACKBOARD_STATUSES:
        raise ValueError(
            f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
        )
    filter_key = str(key or "").strip()

    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope") if str(scope or "").strip() else ""
    if not bb_dir.exists():
        return []
    if safe_scope:
        scope_dirs = [_assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")]
    else:
        canon_bb = _canonical_path(bb_dir)
        scope_dirs = sorted(
            p for p in bb_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and _canonical_path(p).is_relative_to(canon_bb)
        )

    items: list[tuple[tuple[str, int, int, int, str], dict[str, Any]]] = []
    for sd in scope_dirs:
        if not sd.exists() or not sd.is_dir():
            continue
        for fp in sorted(sd.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
                if not resolved_fp.is_file():
                    continue
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("entry root is not a JSON object")
            except Exception as exc:
                print(f"[blackboard] warning: skipping invalid entry {fp}: {exc}", file=sys.stderr)
                continue
            data_kind = str(data.get("kind") or "").strip().lower()
            data_status = str(data.get("status") or "").strip().lower()
            has_invalid_at = _is_nonempty_str(data.get("invalid_at"))
            has_superseded_by = _is_nonempty_str(data.get("superseded_by"))
            if for_injection:
                if data_kind == "graveyard":
                    if (
                        data.get("receipt_verified") is not True
                        or str(data.get("trust_tier") or "").strip().lower() != "receipt_verified"
                        or has_invalid_at
                        or has_superseded_by
                        or data_status == "superseded"
                    ):
                        continue
            elif not include_superseded and norm_status != "superseded":
                if has_invalid_at or has_superseded_by:
                    continue
            if norm_kind and data_kind != norm_kind:
                continue
            if norm_status and data_status != norm_status:
                continue
            if filter_key and str(data.get("key") or "").strip() != filter_key:
                continue
            if since_dt is not None:
                entry_dt = _parse_iso_utc(str(data.get("created_utc") or ""))
                if entry_dt is None or entry_dt < since_dt:
                    continue
            items.append((_blackboard_sort_key(data, fp.name), data))

    items.sort(key=lambda t: t[0])
    entries = [t[1] for t in items]
    if limit and limit > 0:
        entries = entries[-limit:]
    return entries


def blackboard_clear(
    *,
    scope: str,
    key: str = "",
    dry_run: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    if scope_dir == _canonical_path(bb_dir):
        raise ValueError("Refusing to clear the blackboard root directory directly.")
    if not scope_dir.exists() or not scope_dir.is_dir():
        return {"cleared": 0, "dry_run": bool(dry_run), "scope": safe_scope}
    filter_key = str(key or "").strip()
    cleared = 0
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        if fp.is_symlink():
            continue
        resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
        if not resolved_fp.is_file():
            continue
        if filter_key:
            try:
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict) or str(data.get("key") or "").strip() != filter_key:
                continue
        if not dry_run:
            resolved_fp.unlink()
        cleared += 1
    return {"cleared": cleared, "dry_run": bool(dry_run), "scope": safe_scope}


def cmd_board_post(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
    raw_payload = str(getattr(args, "payload_json", "") or "").strip()
    payload: dict[str, Any] | None = None
    if raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except Exception as exc:
            print(json.dumps({"error": f"Invalid --payload-json: {exc}"}), file=sys.stderr, flush=True)
            return 2
        if not isinstance(parsed, dict):
            print(json.dumps({"error": "--payload-json must decode to a JSON object dict."}), file=sys.stderr, flush=True)
            return 2
        payload = parsed
    try:
        entry = blackboard_post(
            scope=args.scope,
            kind=args.kind,
            message=args.message,
            author=args.author,
            key=args.key,
            tags=tags,
            status=str(getattr(args, "status", "") or ""),
            payload=payload,
            strict_schema=bool(getattr(args, "strict_schema", False)),
            valid_from=str(getattr(args, "valid_from", "") or ""),
            invalid_at=str(getattr(args, "invalid_at", "") or ""),
            superseded_by=str(getattr(args, "superseded_by", "") or ""),
            trust_tier=str(getattr(args, "trust_tier", "") or ""),
            receipt_verified=getattr(args, "receipt_verified", None),
            supersedes=str(getattr(args, "supersedes", "") or ""),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(entry, indent=2), flush=True)
    return 0


def cmd_board_read(args: argparse.Namespace) -> int:
    try:
        entries = blackboard_read(
            scope=args.scope,
            kind=args.kind,
            entry_type=str(getattr(args, "entry_type", "") or ""),
            status=str(getattr(args, "status", "") or ""),
            key=args.key,
            since_utc=args.since_utc,
            limit=args.limit,
            for_injection=bool(getattr(args, "for_injection", False)),
            include_superseded=bool(getattr(args, "include_superseded", False)),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(entries, indent=2), flush=True)
    return 0


def cmd_board_clear(args: argparse.Namespace) -> int:
    res = blackboard_clear(
        scope=args.scope,
        key=args.key,
        dry_run=bool(args.dry_run),
        ops_dir=args.ops_dir,
        blackboard_dir=args.blackboard_dir,
    )
    print(json.dumps(res, indent=2), flush=True)
    return 0


def parse_git_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` output into structured dicts."""
    worktrees: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("path"):
            worktrees.append(cur)
        cur = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur = {
                "path": line[len("worktree "):].strip(),
                "head": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "prunable": False,
            }
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            b = line[len("branch "):].strip()
            if b.startswith("refs/heads/"):
                b = b[len("refs/heads/"):]
            cur["branch"] = b
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
        elif line == "prunable" or line.startswith("prunable "):
            cur["prunable"] = True
    _flush()
    return worktrees


def _norm_resolved_path(path: str | pathlib.Path) -> str:
    return os.path.normcase(str(_canonical_path(path)))


def classify_worktrees(
    worktrees: list[dict[str, Any]],
    *,
    main_repo_root: pathlib.Path,
    active_branches: set[str] | None = None,
    active_paths: set[str] | None = None,
) -> dict[str, Any]:
    """Classify worktrees into `protected`, `active`, and `stale` using Path.resolve() normalization."""
    main_norm = _norm_resolved_path(main_repo_root)
    branches_set = {str(b).strip() for b in (active_branches or set()) if str(b).strip()}
    paths_norm = {_norm_resolved_path(p) for p in (active_paths or set()) if str(p).strip()}
    protected: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []

    for wt in worktrees:
        item = dict(wt)
        raw_path = str(wt.get("path") or "").strip()
        if not raw_path:
            continue
        wt_path = pathlib.Path(raw_path)
        wt_norm = _norm_resolved_path(wt_path)
        exists = wt_path.exists()
        item["resolved_path"] = str(wt_path.resolve())
        item["exists"] = exists
        branch = str(wt.get("branch") or "").strip()

        if wt_norm == main_norm:
            item["reason"] = "main_repo_root"
            protected.append(item)
        elif wt.get("bare"):
            item["reason"] = "bare"
            protected.append(item)
        elif wt.get("prunable"):
            item["reason"] = "prunable"
            stale.append(item)
        elif not exists:
            item["reason"] = "missing_path"
            stale.append(item)
        elif branch and branch in branches_set:
            item["reason"] = "active_branch"
            active.append(item)
        elif wt_norm in paths_norm:
            item["reason"] = "active_path"
            active.append(item)
        else:
            item["reason"] = "untracked_branch_and_path"
            stale.append(item)

    return {
        "main_repo_root": str(pathlib.Path(main_repo_root).resolve()),
        "protected": protected,
        "active": active,
        "stale": stale,
    }


def _run_cmd_capture(cmd: list[str], *, cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
    import subprocess

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except OSError as exc:
        return 127, "", str(exc)


def _extract_active_from_manifest(manifest_path: str) -> tuple[set[str], set[str]]:
    active_branches: set[str] = set()
    active_paths: set[str] = set()
    if not str(manifest_path or "").strip():
        return active_branches, active_paths
    mp = pathlib.Path(manifest_path)
    if not mp.is_file():
        return active_branches, active_paths
    data = json.loads(mp.read_text(encoding="utf-8-sig"))
    for entry in data.get("conversations", []):
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        for bk in ("branch", "git_branch"):
            bv = str(entry.get(bk) or "").strip()
            if bv:
                active_branches.add(bv)
        for pk in ("worktree_path", "worktree"):
            pv = str(entry.get(pk) or "").strip()
            if pv:
                active_paths.add(pv)
    return active_branches, active_paths


def audit_worktrees(
    *,
    repo_root: pathlib.Path,
    apply: bool = False,
    prune: bool = False,
    manifest: str = "",
    run_cmd: Any = None,
) -> tuple[dict[str, Any], int]:
    runner = run_cmd or _run_cmd_capture
    resolved_root = pathlib.Path(repo_root).resolve()
    rc, out, err = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        return {"error": f"git worktree list failed (rc={rc}): {err.strip()}"}, 1
    worktrees = parse_git_worktree_porcelain(out)
    active_branches, active_paths = _extract_active_from_manifest(manifest)
    report = classify_worktrees(
        worktrees,
        main_repo_root=resolved_root,
        active_branches=active_branches,
        active_paths=active_paths,
    )
    report["mode"] = "apply" if apply else ("prune" if prune else "audit")
    report["removed"] = []
    report["errors"] = []
    report["pruned"] = False
    exit_code = 0

    if apply:
        main_norm = _norm_resolved_path(resolved_root)
        for wt in report["stale"]:
            if not wt.get("exists") or wt.get("prunable"):
                continue
            wt_path = pathlib.Path(str(wt["path"]))
            if _norm_resolved_path(wt_path) == main_norm:
                continue
            # Strictly `git worktree remove` without `--force` (never rm -rf / shutil.rmtree).
            r_rc, r_out, r_err = runner(["git", "-C", str(resolved_root), "worktree", "remove", str(wt_path)])
            if r_rc == 0:
                report["removed"].append(str(wt.get("resolved_path") or wt_path))
            else:
                report["errors"].append({
                    "path": str(wt.get("resolved_path") or wt_path),
                    "returncode": r_rc,
                    "stderr": (r_err or r_out).strip(),
                })
                exit_code = 1

    if prune:
        p_rc, p_out, p_err = runner(["git", "-C", str(resolved_root), "worktree", "prune"])
        report["pruned"] = p_rc == 0
        if p_rc != 0:
            report["errors"].append({
                "action": "prune",
                "returncode": p_rc,
                "stderr": (p_err or p_out).strip(),
            })
            exit_code = 1

    return report, exit_code


def cmd_audit_worktrees(args: argparse.Namespace) -> int:
    repo_root = pathlib.Path(args.repo_root).resolve() if args.repo_root else pathlib.Path.cwd().resolve()
    report, rc = audit_worktrees(
        repo_root=repo_root,
        apply=bool(args.apply),
        prune=bool(args.prune),
        manifest=args.manifest,
    )
    print(json.dumps(report, indent=2), flush=True)
    return rc


def collect_live_shift_snapshot(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    gh_repo: str = "",
    manifest_path: pathlib.Path | None = None,
    run_cmd: Any = None,
) -> dict[str, Any]:
    runner = run_cmd or _run_cmd_capture
    resolved_root = pathlib.Path(repo_root).resolve()
    rc_head, out_head, _ = runner(["git", "-C", str(resolved_root), "rev-parse", "--short", "HEAD"])
    git_head = out_head.strip() if rc_head == 0 else "unknown"
    rc_stat, out_stat, _ = runner(["git", "-C", str(resolved_root), "status", "-sb"])
    git_status = out_stat.strip() if rc_stat == 0 else ""
    rc_wt, out_wt, _ = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    worktrees = parse_git_worktree_porcelain(out_wt) if rc_wt == 0 else []

    pr_cmd = ["gh", "pr", "list", "--state", "open", "--json", "number,title,headRefName,url"]
    if gh_repo:
        pr_cmd.extend(["--repo", gh_repo])
    rc_pr, out_pr, _ = runner(pr_cmd)
    open_prs: list[dict[str, Any]] = []
    if rc_pr == 0 and out_pr.strip():
        try:
            parsed = json.loads(out_pr)
            if isinstance(parsed, list):
                open_prs = parsed
        except ValueError:
            open_prs = []

    issue_cmd = ["gh", "issue", "list", "--state", "open", "--limit", "50", "--json", "number,title,labels"]
    if gh_repo:
        issue_cmd.extend(["--repo", gh_repo])
    rc_iss, out_iss, _ = runner(issue_cmd)
    open_issues: list[dict[str, Any]] = []
    if rc_iss == 0 and out_iss.strip():
        try:
            parsed = json.loads(out_iss)
            if isinstance(parsed, list):
                open_issues = parsed
        except ValueError:
            open_issues = []

    children: list[dict[str, Any]] = []
    if manifest_path is not None and manifest_path.is_file():
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except Exception:
            mdata = {}
        for entry in mdata.get("conversations", []):
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("conversation_id") or "").strip()
            slot = str(entry.get("slot") or "").strip()
            raw_dp = str(entry.get("done_sentinel") or "").strip()
            if not raw_dp and entry.get("output_dir"):
                raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
            done_ok = False
            done_state = "missing"
            if raw_dp:
                done_ok, done_state = _check_matching_done_sentinel(
                    pathlib.Path(raw_dp),
                    expected_cid=cid,
                    expected_slot=slot,
                )
            children.append({
                "slot": slot,
                "conversation_id": cid,
                "done_sentinel": raw_dp,
                "done_ok": done_ok,
                "done_state": done_state,
            })

    return {
        "collected_utc": _utc_now_iso(),
        "repo_root": str(resolved_root),
        "ops_dir": str(ops_dir.resolve()) if ops_dir is not None else "",
        "git_head": git_head,
        "git_status": git_status,
        "worktrees": worktrees,
        "open_prs": open_prs,
        "open_issues": open_issues,
        "children": children,
    }


def render_shift_handoff_md(handoff: dict[str, Any]) -> str:
    """Render a validated SHIFT_HANDOFF dict into readable Markdown."""
    lines: list[str] = [
        f"# Shift Handoff — {handoff.get('shift_id', '')}",
        "",
        f"- **Schema Version:** `{handoff.get('schema_version', '')}`",
        f"- **Role / Level:** `{handoff.get('role_level', '')}`",
        f"- **Conversation ID:** `{handoff.get('conversation_id', '')}`",
        f"- **Parent Conversation ID:** `{handoff.get('parent_conversation_id', '')}`",
        f"- **Handoff UTC:** `{handoff.get('handoff_utc', '')}`",
        f"- **Trigger Level:** `{handoff.get('trigger_level', '')}`",
        "",
        "## Trigger Reasons",
    ]
    for r in handoff.get("trigger_reasons") or []:
        lines.append(f"- {r}")
    lines.extend([
        "",
        "## Original Intent (Verbatim)",
        str(handoff.get("original_intent_verbatim") or ""),
        "",
        "## Verified Receipts",
    ])
    receipts = handoff.get("verified_receipts") or []
    if receipts:
        for r in receipts:
            lines.append(f"- {r}")
    else:
        lines.append("- (none recorded)")
    lines.extend([
        "",
        "## Active State",
        "```json",
        json.dumps(handoff.get("active_state") or {}, indent=2),
        "```",
        "",
        "## Rejected Paths",
    ])
    rejected = handoff.get("rejected_paths") or []
    if rejected:
        for r in rejected:
            lines.append(f"- {r}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## Unresolved Tensions"])
    tensions = handoff.get("unresolved_tensions") or []
    if tensions:
        for t in tensions:
            lines.append(f"- {t}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## First Three Moves"])
    for idx, move in enumerate(handoff.get("first_three_moves") or [], start=1):
        lines.append(f"{idx}. {move}")
    lines.append("")
    return "\n".join(lines)


def update_current_md(
    current_path: pathlib.Path,
    *,
    summary_lines: list[str],
    max_chars: int = 4096,
) -> dict[str, Any]:
    """Atomically write `.ops/CURRENT.md`, respecting `max_chars`."""
    budget = max(64, int(max_chars))
    marker = "...(truncated to fit max_chars)\n"
    text = "\n".join(summary_lines).rstrip("\n") + "\n"
    truncated = False
    if len(text) > budget:
        truncated = True
        keep = max(0, budget - len(marker))
        clipped = text[:keep]
        nl_idx = clipped.rfind("\n")
        if nl_idx > 0:
            clipped = clipped[: nl_idx + 1]
        text = clipped + marker
        if len(text) > budget:
            text = text[:budget]
    _atomic_write_text(current_path, text)
    return {"path": str(current_path), "chars": len(text), "truncated": truncated}


def _retire_conversation_quiet(cid: str, *, archive: bool = False, prefix: str = "[SHIFT-ENDED]") -> dict[str, Any]:
    d = call_cs("GetConversation", {"conversationId": cid})
    c = d.get("conversation", d)
    old_title = c.get("annotations", {}).get("title") or c.get("state", {}).get("summary") or cid
    new_title = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
    old_tags = list(c.get("annotations", {}).get("tags") or c.get("metadata", {}).get("tags") or [])
    if "shift-ended" not in old_tags:
        old_tags.append("shift-ended")
    call_cs(
        "UpdateConversation",
        {
            "conversationId": cid,
            "annotations": {
                "title": new_title,
                "pinned": False,
                "archived": bool(archive),
                "tags": old_tags,
            },
        },
    )
    return {"retired": cid, "new_title": new_title, "archived": bool(archive)}


def _run_lifecycle_action(
    *,
    action: str,
    shift_id: str,
    role_level: str,
    conversation_id: str,
    parent_cid: str,
    trigger_level: str,
    trigger_reasons: list[str],
    intent: str,
    next_moves: list[str],
    manifest: str,
    repo_root_arg: str,
    ops_dir_arg: str,
    current_md_arg: str,
    handoff_out_arg: str,
    no_retire: bool,
    dry_run: bool,
    archive: bool,
    artifact_dir: str = "",
    telemetry_overrides: dict[str, Any] | None = None,
) -> int:
    safe_id = _sanitize_scope_segment(shift_id, label="shift_id")
    repo_root = pathlib.Path(repo_root_arg).resolve() if repo_root_arg else pathlib.Path.cwd().resolve()
    cfg = config_loader.load_config(repo_root)
    paths = config_loader.resolve_paths(repo_root, cfg=cfg)
    ops_dir = (
        pathlib.Path(ops_dir_arg).resolve()
        if str(ops_dir_arg or "").strip()
        else pathlib.Path(paths["ops_runtime_dir"]).resolve()
        if str(paths.get("ops_runtime_dir") or "").strip()
        else repo_root / ".ops"
    )
    if str(current_md_arg or "").strip():
        current_md_path = pathlib.Path(current_md_arg)
    else:
        raw_cur = str(paths.get("current_state_path") or ".ops/CURRENT.md").strip()
        cur_p = pathlib.Path(raw_cur)
        current_md_path = cur_p if cur_p.is_absolute() else (repo_root / cur_p)

    if str(handoff_out_arg or "").strip():
        ho_p = pathlib.Path(handoff_out_arg)
        if ho_p.suffix.lower() == ".json":
            handoff_json_path = ho_p
            handoff_md_path = ho_p.with_suffix(".md")
        else:
            handoff_json_path = ho_p / "SHIFT_HANDOFF.json"
            handoff_md_path = ho_p / "SHIFT_HANDOFF.md"
    else:
        handoff_json_path = ops_dir / "shifts" / safe_id / "SHIFT_HANDOFF.json"
        handoff_md_path = handoff_json_path.with_suffix(".md")

    gh_repo = str((cfg.get("github") or {}).get("repo") or cfg.get("github_repo") or "").strip()
    manifest_path = pathlib.Path(manifest).resolve() if str(manifest or "").strip() else None
    snapshot = collect_live_shift_snapshot(
        repo_root=repo_root,
        ops_dir=ops_dir,
        gh_repo=gh_repo,
        manifest_path=manifest_path,
    )

    now_utc = snapshot["collected_utc"]
    effective_cid = str(conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or f"{safe_id}-local").strip()
    clean_reasons = [str(r).strip() for r in trigger_reasons if str(r).strip()]
    if not clean_reasons:
        clean_reasons = [f"{action}:{safe_id}"]
    clean_moves = [str(m).strip() for m in next_moves if str(m).strip()]
    default_moves = [
        f"Review git HEAD `{snapshot['git_head']}` and live status before editing.",
        "Inspect open PRs/issues and remaining unresolved tensions.",
        "Launch next wave or shift from this validated SHIFT_HANDOFF.json.",
    ]
    for dm in default_moves:
        if len(clean_moves) >= 3:
            break
        clean_moves.append(dm)

    done_children = [c for c in snapshot["children"] if c.get("done_ok") and c.get("conversation_id")]
    pending_children = [c for c in snapshot["children"] if not c.get("done_ok")]
    tensions = [
        f"child {c.get('slot') or c.get('conversation_id')} not DONE (state={c.get('done_state')})"
        for c in pending_children
    ]
    receipts = [
        f"git_head={snapshot['git_head']}",
        f"worktrees={len(snapshot['worktrees'])}",
        f"open_prs={len(snapshot['open_prs'])}",
        f"open_issues={len(snapshot['open_issues'])}",
        f"children_done={len(done_children)}/{len(snapshot['children'])}",
    ]

    handoff: dict[str, Any] = {
        "schema_version": "1.0",
        "shift_id": safe_id,
        "role_level": role_level,
        "conversation_id": effective_cid,
        "parent_conversation_id": str(parent_cid or "").strip(),
        "handoff_utc": now_utc,
        "trigger_level": trigger_level,
        "trigger_reasons": clean_reasons,
        "original_intent_verbatim": str(intent or f"{action} {safe_id}").strip(),
        "verified_receipts": receipts,
        "active_state": {
            "git_head": snapshot["git_head"],
            "git_status": snapshot["git_status"],
            "worktrees_count": len(snapshot["worktrees"]),
            "open_prs": [pr.get("number") for pr in snapshot["open_prs"] if isinstance(pr, dict)],
            "open_issues_count": len(snapshot["open_issues"]),
            "children_done": [c.get("slot") for c in done_children],
            "children_pending": [c.get("slot") for c in pending_children],
        },
        "rejected_paths": [],
        "unresolved_tensions": tensions,
        "first_three_moves": clean_moves,
    }

    tel_out: dict[str, Any] = {}
    children_tel_reported = 0
    if action == "close-wave":
        agg_tel, children_tel_reported = _aggregate_child_telemetry(
            snapshot["children"],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, agg_tel, telemetry_overrides)
        if children_tel_reported > 0:
            handoff["active_state"]["telemetry_children_reported"] = children_tel_reported
    else:
        pcp_tel = load_pcp_telemetry(
            effective_cid,
            search_dirs=[handoff_json_path.parent],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, pcp_tel)
        if "steps" not in tel_out and "steps" not in (telemetry_overrides or {}):
            for reason in clean_reasons:
                m = _STEPS_REASON_RE.search(reason)
                if m:
                    tel_out["steps"] = int(m.group(1))
                    break
        _merge_telemetry(tel_out, {}, telemetry_overrides)

    for k, v in tel_out.items():
        if v is not None:
            handoff[k] = v

    if dry_run:
        with tempfile.TemporaryDirectory() as td:
            tmp_hf = pathlib.Path(td) / "SHIFT_HANDOFF.json"
            _atomic_write_json(tmp_hf, handoff)
            handoff_errors = validate_json_packet(tmp_hf, "handoff")
    else:
        _atomic_write_json(handoff_json_path, handoff)
        _atomic_write_text(handoff_md_path, render_shift_handoff_md(handoff))
        handoff_errors = validate_json_packet(handoff_json_path, "handoff")

    retired: list[dict[str, Any]] = []
    would_retire: list[str] = []
    retire_errors: list[dict[str, Any]] = []
    for c in done_children:
        cid = str(c["conversation_id"])
        if dry_run or no_retire:
            would_retire.append(cid)
            continue
        try:
            retired.append(_retire_conversation_quiet(cid, archive=archive))
        except Exception as exc:
            retire_errors.append({"conversation_id": cid, "error": str(exc)})

    current_md_info: dict[str, Any] = {"path": str(current_md_path), "updated": False}
    if not dry_run:
        max_chars = int(config_loader.resolve_shift_budgets(repo_root, cfg=cfg).get("max_current_chars", 4096))
        summary_lines = [
            "# Live Ops Board (`.ops/CURRENT.md`)",
            "",
            f"- **Last Action:** `{action}` (`{safe_id}`)",
            f"- **Updated UTC:** `{now_utc}`",
            f"- **Main HEAD:** `{snapshot['git_head']}`",
            f"- **Worktrees:** `{len(snapshot['worktrees'])}`",
            f"- **Open PRs:** `{len(snapshot['open_prs'])}` | **Open Issues:** `{len(snapshot['open_issues'])}`",
            f"- **Children DONE:** `{len(done_children)}/{len(snapshot['children'])}` | **Retired:** `{len(retired)}`",
            f"- **Handoff JSON:** `{handoff_json_path}`",
            f"- **Handoff MD:** `{handoff_md_path}`",
            "",
            "## First Three Moves",
            *[f"{i}. {m}" for i, m in enumerate(clean_moves[:3], start=1)],
        ]
        meta = update_current_md(current_md_path, summary_lines=summary_lines, max_chars=max_chars)
        current_md_info = {**meta, "updated": True}

    receipt = {
        "action": action,
        "shift_id": safe_id,
        "dry_run": bool(dry_run),
        "no_retire": bool(no_retire),
        "handoff_valid": len(handoff_errors) == 0,
        "handoff_errors": handoff_errors,
        "handoff_json": str(handoff_json_path),
        "handoff_md": str(handoff_md_path),
        "current_md": current_md_info,
        "retired": retired,
        "would_retire": would_retire,
        "retire_errors": retire_errors,
        "telemetry": tel_out,
        "snapshot": snapshot,
    }
    print(json.dumps(receipt, indent=2), flush=True)
    return 0 if (receipt["handoff_valid"] and not retire_errors) else 1


def cmd_close_wave(args: argparse.Namespace) -> int:
    return _run_lifecycle_action(
        action="close-wave",
        shift_id=args.wave,
        role_level="L0",
        conversation_id="",
        parent_cid="",
        trigger_level="phase_boundary",
        trigger_reasons=[f"close-wave:{args.wave}"],
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(args.archive),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
    )


def cmd_rotate_shift(args: argparse.Namespace) -> int:
    norm_role_level = normalize_bus_level(args.role_level)
    return _run_lifecycle_action(
        action="rotate-shift",
        shift_id=args.shift_id,
        role_level=_format_level_display(norm_role_level),
        conversation_id=args.conversation_id,
        parent_cid=args.parent_cid,
        trigger_level=args.trigger_level,
        trigger_reasons=args.trigger_reason,
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(args.archive),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
    )


def _run_self_test() -> int:
    # 1. Model policy enforcement & level defaults
    validate_child_model("gemini-4-neon-high", allow_l0=True)
    validate_child_model("gemini-4-neon-medium")
    validate_child_model("gemini-helium-high")
    validate_child_model("gemini-helium-medium")
    for bad in ("gemini-4-carbon-high", "gemini-4-neon-xhigh", "gemini-4-neon-high", "flash_lite", "claude-opus-4"):
        try:
            validate_child_model(bad)
            raise AssertionError(f"Expected child rejection for {bad}")
        except ValueError:
            pass
    for bad_l0 in ("gemini-4-carbon-high", "gemini-4-neon-xhigh", "flash_lite", "claude-opus-4"):
        try:
            validate_child_model(bad_l0, allow_l0=True)
            raise AssertionError(f"Expected L0 rejection for {bad_l0}")
        except ValueError:
            pass
    # 2. Project ID & default model resolution from legacy .ops/ORG_CONFIG.json + peer-swarm anti-hogging gate
    with tempfile.TemporaryDirectory() as td:
        empty_dir = pathlib.Path(td) / "empty"
        empty_dir.mkdir(parents=True)
        assert resolve_default_model("L0", cwd=empty_dir) == "gemini-4-neon-high"
        assert resolve_default_model("L1", cwd=empty_dir) == "gemini-4-neon-medium"
        assert resolve_default_model("L2", cwd=empty_dir) == "gemini-helium-high"
        assert resolve_default_model("worker", cwd=empty_dir) == "gemini-helium-medium"
        peers = [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2, "relay_issue": 1}]
        starved = [{"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]}]
        try:
            check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=starved)
            raise AssertionError("Expected anti-hogging rejection when peer has <2 first-class feature tickets")
        except ValueError as exc:
            assert "Anti-hogging gate blocked" in str(exc)
        healthy = starved + [
            {"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]},
            {"number": 40, "title": "Auth Refresh", "labels": [{"name": "owner:core-swarm"}, {"name": "feature"}]},
        ]
        check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=healthy)
        try:
            check_peer_swarm_fairness_from_issues(slot="l2_poach", level="L2", ticket_issue="11", peer_swarms=peers, open_issues=healthy)
            raise AssertionError("Expected anti-poaching rejection on owner:partner-swarm ticket")
        except ValueError as exc:
            assert "Refusing to poach peer-swarm ticket #11" in str(exc)
        root = pathlib.Path(td) / "proj"
        (root / ".ops").mkdir(parents=True)
        (root / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({"antigravity_project_id": "proj-uuid-test-123"}), encoding="utf-8"
        )
        old_env = os.environ.pop("ANTIGRAVITY_PROJECT_ID", None)
        try:
            assert resolve_project_id("", cwd=root) == "proj-uuid-test-123"
            # 3. Handoff validator: accepts 3-move handoff, rejects 1-move handoff (Astra P2 #19!)
            hf = root / "SHIFT_HANDOFF.json"
            good_hf = {
                "schema_version": "1.0", "shift_id": "l1-core-shift-1", "role_level": "L1",
                "conversation_id": "cid-1", "parent_conversation_id": "cid-0",
                "handoff_utc": "2026-12-17T22:00:00Z", "trigger_level": "yellow",
                "trigger_reasons": ["phase_boundary"], "original_intent_verbatim": "Ship v1",
                "verified_receipts": [], "active_state": {}, "rejected_paths": [],
                "unresolved_tensions": ["Verify cache TTL"],
                "first_three_moves": ["Verify git status", "Run checkride", "Run Astra red-team"],
            }
            hf.write_text(json.dumps(good_hf), encoding="utf-8")
            assert validate_json_packet(hf, "handoff") == [], validate_json_packet(hf, "handoff")
            hf.write_text(json.dumps(dict(good_hf, first_three_moves=["Only one move"])), encoding="utf-8")
            assert len(validate_json_packet(hf, "handoff")) >= 1

            # 4. DONE validator & stale-DONE guard (Astra P0 #2!)
            deliv = root / "out" / "deliverable.md"
            deliv.parent.mkdir(parents=True, exist_ok=True)
            deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
            dn = root / "out" / "DONE.json"
            # All-null DONE MUST fail!
            dn.write_text(json.dumps({"slot": None, "status": None, "conversation_id": None, "deliverable_path": None, "completed_utc": None}), encoding="utf-8")
            assert len(validate_json_packet(dn, "done")) >= 4
            # Valid DONE for old cid-old MUST report STALE_DONE for replacement cid-new!
            dn.write_text(json.dumps({
                "slot": "l2_a", "status": "completed", "conversation_id": "cid-old",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            ok_old, st_old = _check_matching_done_sentinel(dn, expected_cid="cid-old", expected_slot="l2_a")
            ok_new, st_new = _check_matching_done_sentinel(dn, expected_cid="cid-new", expected_slot="l2_a")
            assert ok_old is True and st_old == "DONE"
            assert ok_new is False and st_new == "STALE_DONE"

            # 5. Auto-PCP shift card mint + lookup by conversation_id
            card, written = pcp_engine.mint_shift_card(
                conversation_id="cid-auto-pcp",
                level="L1",
                role="coordinator",
                slot="l1_demo",
                parent_conversation_id="cid-l0",
                workspace_root=root,
                brief_file=str(root / "brief.md"),
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                custom_pins=["Verify auto-minted shift card"],
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            assert len(written) == 2 and (root / ".ops" / "shifts" / "cid-auto-pcp.json").is_file(), written
            resolved, src, _ = pcp_engine.resolve_shift_card(conversation_id="cid-auto-pcp", cwd=root)
            assert src == "repo_ops_shift_index" and resolved["level"] == "L1" and resolved["custom_pins"] == ["Verify auto-minted shift card"]

            # 6. Mechanical GitHub Issue binding & DONE.json gh_issue_updated + PR/SHA gate
            (root / ".ops" / "ORG_CONFIG.json").write_text(
                json.dumps({"antigravity_project_id": "proj-uuid-test-123", "github_repo": "owner/repo"}),
                encoding="utf-8",
            )
            try:
                _enforce_gh_issue_binding(slot="l1_untracked", level="L1", epic_issue="", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L1 without GitHub issue on github.repo project")
            except ValueError:
                pass
            try:
                _enforce_gh_issue_binding(slot="l2_no_sub", level="L2", epic_issue="17", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L2 with --epic only and missing --issue")
            except ValueError:
                pass
            _enforce_gh_issue_binding(slot="l1_tracked", level="L1", epic_issue="17", ticket_issue="40", cwd=root)
            _enforce_gh_issue_binding(slot="l0_shift4", level="L0", epic_issue="", ticket_issue="", cwd=root)

            pcp_engine.mint_shift_card(
                conversation_id="cid-gh-bound",
                level="L2",
                role="builder",
                slot="l2_gh",
                workspace_root=root,
                epic_issue="17",
                ticket_issue="40",
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            gh_errs = validate_json_packet(dn, "done")
            assert any(e.startswith("missing_gh_issue_sync:") for e in gh_errs), gh_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
            }), encoding="utf-8")
            sha_errs = validate_json_packet(dn, "done")
            assert any(e.startswith("missing_pr_sha_citation:") for e in sha_errs), sha_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
                "head_sha": "abc1234",
            }), encoding="utf-8")
            assert validate_json_packet(dn, "done") == [], validate_json_packet(dn, "done")
        finally:
            if old_env is not None:
                os.environ["ANTIGRAVITY_PROJECT_ID"] = old_env
    print("PASS: portable org_bus self-test verified (model policy, project_id lookup, strict handoff/DONE & stale-DONE guard, auto-PCP shift card).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Portable Fractalpus Multi-Level Full-Conversation Bus")
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_launch = sub.add_parser("launch")
    p_launch.add_argument("--manifest", required=True)
    p_launch.add_argument("--slot", default="")
    p_launch.add_argument("--project-id", default="")
    p_launch.add_argument("--repo-root", default="")
    p_launch.add_argument("--shifts-dir", default="")
    p_launch.add_argument("--parent-cid", default="", help="Default parent conversation ID for manifest entries omitting parent_conversation_id")
    p_launch.add_argument("--force-relaunch", action="store_true")
    p_launch.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_launch.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after Founder reassignment")
    p_launch.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_launch.add_argument("--strict-topology", action="store_true", help="Fail closed (exit 2) when Brooks's Law topology warnings are detected")
    p_launch.set_defaults(func=cmd_launch)

    p_one = sub.add_parser("launch-one")
    p_one.add_argument("--slot", required=True)
    p_one.add_argument("--title", required=True)
    p_one.add_argument("--model", default="", help="Model slug; defaults from .ops/fractalpus.json / level tier (L0=neon-high, L1=neon-medium, L2=helium-high, L3=helium-medium, worker=helium-medium)")
    p_one.add_argument("--tags", default="")
    p_one.add_argument("--brief-file", required=True)
    p_one.add_argument("--output-dir", required=True)
    p_one.add_argument("--registry-json", default="")
    p_one.add_argument("--project-id", default="")
    p_one.add_argument("--level", default="", help="PCP level (L0|L1|L2|L3|worker); inferred from slot/tags if omitted")
    p_one.add_argument("--role", default="", help=f"PCP role ({'|'.join(COMPOSABLE_ROLES)}); inferred if omitted")
    p_one.add_argument("--parent-cid", default="", help="Parent conversation ID for shift card")
    p_one.add_argument("--child-manifest", default="", help="Child manifest path recorded in PCP shift card")
    p_one.add_argument("--handoff-file", default="", help="Incoming shift handoff path recorded in PCP shift card")
    p_one.add_argument("--epic", default="", help="GitHub Epic number recorded in PCP shift card")
    p_one.add_argument("--issue", default="", help="GitHub Ticket number recorded in PCP shift card")
    p_one.add_argument("--parent-issue", default="", help="Parent GitHub Epic number for read-only recon / chief_of_staff fast-path launches without a dedicated --issue")
    p_one.add_argument("--pcp-pin", action="append", default=[], help="Initial PCP pin breadcrumb (repeatable)")
    p_one.add_argument("--custom-layer", action="append", default=[], help="Extra PCP layer path or inline note (repeatable)")
    p_one.add_argument("--repo-root", default="", help="Workspace root for shift card index lookup")
    p_one.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_one.add_argument("--owned-glob", action="append", default=[], help="Repo-relative glob owned by this slot (repeatable; checked against registry for overlaps)")
    p_one.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_one.add_argument("--auto-role-layer", action="store_true", help="Auto-prepend DRY pcp/levels/<level>.md + pcp/roles/<role>.md layers ahead of brief")
    p_one.add_argument("--sniper", action="store_true", help=f"Direct sniper mode for <{MAX_SNIPER_FILES + 1}-file hotfixes (defaults to L2/builder)")
    p_one.add_argument("--sniper-file", action="append", default=[], help=f"Target file for sniper mode (1..{MAX_SNIPER_FILES} files; repeatable)")
    p_one.add_argument("--allow-l0-model", action="store_true", help="Allow L0 model (gemini-4-neon-high) strictly for L0 shift rotation (--level L0 required)")
    p_one.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_one.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after Founder reassignment")
    p_one.set_defaults(func=cmd_launch_one)

    p_sniper = sub.add_parser("launch-sniper", help=f"Launch a direct <{MAX_SNIPER_FILES + 1}-file L2 sniper hotfix conversation (delegates to launch-one)")
    p_sniper.add_argument("--slot", required=True)
    p_sniper.add_argument("--title", required=True)
    p_sniper.add_argument("--model", default="", help="Model slug; defaults from .ops/fractalpus.json (L2=helium-high)")
    p_sniper.add_argument("--tags", default="l2,sniper")
    p_sniper.add_argument("--brief-file", required=True)
    p_sniper.add_argument("--output-dir", required=True)
    p_sniper.add_argument("--registry-json", default="")
    p_sniper.add_argument("--project-id", default="")
    p_sniper.add_argument("--level", default="L2")
    p_sniper.add_argument("--role", default="builder")
    p_sniper.add_argument("--parent-cid", default="")
    p_sniper.add_argument("--child-manifest", default="")
    p_sniper.add_argument("--handoff-file", default="")
    p_sniper.add_argument("--epic", default="")
    p_sniper.add_argument("--issue", default="")
    p_sniper.add_argument("--parent-issue", default="")
    p_sniper.add_argument("--pcp-pin", action="append", default=[])
    p_sniper.add_argument("--custom-layer", action="append", default=[])
    p_sniper.add_argument("--repo-root", default="")
    p_sniper.add_argument("--shifts-dir", default="")
    p_sniper.add_argument("--owned-glob", action="append", default=[])
    p_sniper.add_argument("--allow-glob-overlap", action="store_true")
    p_sniper.add_argument("--auto-role-layer", action="store_true")
    p_sniper.add_argument("--sniper-file", action="append", default=[], required=True, help=f"Target file for sniper hotfix (1..{MAX_SNIPER_FILES} files; repeatable)")
    p_sniper.add_argument("--no-gh-issue", action="store_true")
    p_sniper.add_argument("--allow-peer-takeover", action="store_true")
    p_sniper.set_defaults(func=cmd_launch_one, sniper=True, allow_l0_model=False)

    p_status = sub.add_parser("status")
    p_status.add_argument("--manifest", default="", help="Optional manifest JSON path (omit to scan shifts_dir)")
    p_status.add_argument("--tree", action="store_true", help="Emit hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3) JSON instead of flat array")
    p_status.add_argument("--shifts-dir", default="", help="Override shifts index directory for --tree / bare status lookup")
    p_status.add_argument("--repo-root", default="", help="Workspace root hint for --tree / bare status shift card lookup")
    p_status.add_argument("--include-retired", action="store_true", help="Include retired/archived shift cards in output")
    p_status.set_defaults(func=cmd_status)

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("--manifest", required=True)
    p_watch.add_argument("--slots", default="")
    p_watch.add_argument("--wake-mode", choices=["all", "any"], default="all")
    p_watch.add_argument("--interval", type=float, default=15.0)
    p_watch.add_argument("--max-wait", type=float, default=1800.0)
    p_watch.add_argument("--swarm-idle-grace", type=float, default=900.0, help="Grace window (s) while /swarm workers or background tasks under brain/<cid> remain active")
    p_watch.add_argument("--shifts-dir", default="", help="Override shifts index directory used to detect active child conversations")
    p_watch.add_argument("--only-done", action="store_true", help="Suppress IDLE_NO_DONE early exits and wait until valid DONE.json or --max-wait")
    p_watch.set_defaults(func=cmd_watch)

    p_retire = sub.add_parser("retire")
    p_retire.add_argument("--conversation-id", required=True)
    p_retire.add_argument("--archive", action="store_true")
    p_retire.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_retire.add_argument("--repo-root", default="", help="Optional repository root hint for locating shift cards")
    p_retire.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_retire.add_argument("--manifest", default="", help="Optional manifest JSON path for locating linked shift cards")
    p_retire.set_defaults(func=cmd_retire)

    p_rebind = sub.add_parser("rebind", help="Atomically rebind active child conversations and shift cards to a new parent CID")
    p_rebind.add_argument("--manifest", default="")
    p_rebind.add_argument("--parent-cid", default="")
    p_rebind.add_argument("--from-parent", default="", help="Old parent CID whose live active children should be discovered and rebound")
    p_rebind.add_argument("--to-parent", default="", help="New parent CID (takes precedence over --parent-cid)")
    p_rebind.add_argument("--out-manifest", default="", help="Write a clean ready-to-watch manifest JSON containing surviving live children")
    p_rebind.add_argument("--dry-run", action="store_true")
    p_rebind.add_argument("--no-notify", action="store_true")
    p_rebind.add_argument("--shifts-dir", default="")
    p_rebind.add_argument("--repo-root", default="")
    p_rebind.add_argument("--slot", default="")
    p_rebind.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_rebind.set_defaults(func=cmd_rebind)

    p_val = sub.add_parser("validate")
    p_val.add_argument("--kind", choices=["done", "handoff"], required=True)
    p_val.add_argument("--file", required=True)
    p_val.add_argument("--record-telemetry", action="store_true", help="Record observed PCP telemetry into valid DONE.json (auto-enabled when telemetry exists)")
    _add_telemetry_cli_args(p_val)
    p_val.set_defaults(func=cmd_validate)

    # Region B (Issue #25): Blackboard, Safe Worktree Audit & Lifecycle CLIs
    p_bpost = sub.add_parser("board-post")
    p_bpost.add_argument("--scope", required=True)
    p_bpost.add_argument("--kind", choices=sorted(VALID_BLACKBOARD_KINDS), required=True)
    p_bpost.add_argument("--message", required=True)
    p_bpost.add_argument("--author", default="")
    p_bpost.add_argument("--key", default="")
    p_bpost.add_argument("--tags", default="")
    p_bpost.add_argument("--status", default="", help=f"Optional entry status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bpost.add_argument("--payload-json", default="", help="Optional JSON object dict of typed schema payload fields")
    p_bpost.add_argument("--strict-schema", action="store_true", help="Require typed payload keys for typed blackboard kinds")
    p_bpost.add_argument("--trust-tier", choices=sorted(VALID_GRAVEYARD_TRUST_TIERS), default="", help="Graveyard trust tier (receipt_verified|unverified_note)")
    p_bpost.add_argument("--receipt-verified", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Optional graveyard receipt_verified flag")
    p_bpost.add_argument("--valid-from", default="", help="Optional UTC ISO valid_from timestamp (auto-populated if omitted)")
    p_bpost.add_argument("--invalid-at", default="", help="Optional UTC ISO invalid_at timestamp")
    p_bpost.add_argument("--superseded-by", default="", help="Optional entry ID superseding this entry")
    p_bpost.add_argument("--supersedes", default="", help="Close an existing entry ID in-place (sets invalid_at, superseded_by, status=superseded)")
    p_bpost.add_argument("--ops-dir", default="")
    p_bpost.add_argument("--blackboard-dir", default="")
    p_bpost.set_defaults(func=cmd_board_post)

    p_bread = sub.add_parser("board-read")
    p_bread.add_argument("--scope", default="")
    p_bread.add_argument("--kind", default="")
    p_bread.add_argument("--type", dest="entry_type", default="", help="Alias for --kind")
    p_bread.add_argument("--status", default="", help=f"Filter by status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bread.add_argument("--key", default="")
    p_bread.add_argument("--since-utc", default="")
    p_bread.add_argument("--limit", type=int, default=0, help="Max most-recent entries to return (sorted oldest-first)")
    p_bread.add_argument("--for-injection", action="store_true", help="Strictly exclude unverified or superseded graveyard entries for auto-injection")
    p_bread.add_argument("--include-superseded", action="store_true", help="Include bi-temporally closed/superseded entries")
    p_bread.add_argument("--ops-dir", default="")
    p_bread.add_argument("--blackboard-dir", default="")
    p_bread.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_bread.set_defaults(func=cmd_board_read)

    p_bclear = sub.add_parser("board-clear")
    p_bclear.add_argument("--scope", required=True)
    p_bclear.add_argument("--key", default="")
    p_bclear.add_argument("--dry-run", action="store_true")
    p_bclear.add_argument("--ops-dir", default="")
    p_bclear.add_argument("--blackboard-dir", default="")
    p_bclear.set_defaults(func=cmd_board_clear)

    p_awt = sub.add_parser("audit-worktrees")
    p_awt.add_argument("--repo-root", default="")
    p_awt.add_argument("--apply", action="store_true", help="Remove stale existing worktrees via `git worktree remove` (never --force or rm -rf)")
    p_awt.add_argument("--prune", action="store_true", help="Run `git worktree prune` after audit/apply")
    p_awt.add_argument("--manifest", default="")
    p_awt.add_argument("--json", action="store_true")
    p_awt.set_defaults(func=cmd_audit_worktrees)

    p_cw = sub.add_parser("close-wave")
    p_cw.add_argument("--wave", required=True)
    p_cw.add_argument("--manifest", default="")
    p_cw.add_argument("--repo-root", default="")
    p_cw.add_argument("--ops-dir", default="")
    p_cw.add_argument("--current-md", default="")
    p_cw.add_argument("--handoff-out", default="")
    p_cw.add_argument("--intent", default="")
    p_cw.add_argument("--next-move", action="append", default=[])
    p_cw.add_argument("--no-retire", action="store_true")
    p_cw.add_argument("--dry-run", action="store_true")
    p_cw.add_argument("--archive", action="store_true")
    _add_telemetry_cli_args(p_cw)
    p_cw.set_defaults(func=cmd_close_wave)

    p_rs = sub.add_parser("rotate-shift")
    p_rs.add_argument("--shift-id", required=True)
    p_rs.add_argument("--role-level", choices=["L0", "L1", "L2", "L3"], default="L0")
    p_rs.add_argument("--conversation-id", default="")
    p_rs.add_argument("--parent-cid", default="")
    p_rs.add_argument("--trigger-level", choices=sorted(VALID_TRIGGER_LEVELS), default="yellow")
    p_rs.add_argument("--trigger-reason", action="append", default=[])
    p_rs.add_argument("--intent", default="")
    p_rs.add_argument("--next-move", action="append", default=[])
    p_rs.add_argument("--manifest", default="")
    p_rs.add_argument("--repo-root", default="")
    p_rs.add_argument("--ops-dir", default="")
    p_rs.add_argument("--current-md", default="")
    p_rs.add_argument("--handoff-out", default="")
    p_rs.add_argument("--no-retire", action="store_true")
    p_rs.add_argument("--dry-run", action="store_true")
    p_rs.add_argument("--archive", action="store_true")
    _add_telemetry_cli_args(p_rs)
    p_rs.set_defaults(func=cmd_rotate_shift)

    args = ap.parse_args()
    if args.self_test:
        return _run_self_test()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
