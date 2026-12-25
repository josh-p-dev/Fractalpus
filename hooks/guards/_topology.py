"""Topology config loading, workspace root resolution, and caller level inference."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from ._context import _extract_caller_id, _get_config_loader, _get_pcp_engine


_DEFAULT_TOPOLOGY: dict[str, Any] = {
    "fanout_law": {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "org_bus:L3|swarm:worker",
        "L3": "swarm:subagent",
    },
    "enforce_topology_hook": True,
    "forbid_direct_code_edits_at": ["L0", "L1"],
    "allowed_coordinator_edit_globs": [
        ".ops/**",
        "**/SHIFT_HANDOFF.*",
        "**/deliverable.md",
        "**/DONE.json",
        "**/*_brief.md",
    ],
    "max_parallel_l1": None,
    "max_parallel_l2_per_l1": None,
    "max_workers_per_l2": None,
    "max_parallel_l3_per_l2": None,
    "max_subagents_per_l3": None,
    "l2_direct_edit_soft_limit": 2,
    "l2_enforce_mode": "nudge",
    "adaptive_depth": False,
    "sprint_max_files": 3,
    "sniper_max_files": 10,
    "direct_l1_cos_ops": True,
    "readonly_exempt_roles": [
        "researcher",
        "investigator",
        "skeptic",
        "verifier",
        "architect",
        "reviewer",
        "planner",
    ],
    "high_risk_globs": [
        "hooks/**",
        ".github/workflows/**",
        "scripts/org_bus.py",
        "scripts/pcp_engine.py",
        "scripts/config_loader.py",
        "fractalpus.config.json",
        ".ops/fractalpus.json",
    ],
}


_VALID_L2_ENFORCE_MODES: frozenset[str] = frozenset({"off", "nudge", "strict"})


_HARD_BLOCK_SWARM_ADD_LEVELS: frozenset[str] = frozenset({"L0", "L1"})


_PROMPT_LEVEL_CONTRACT_RE = re.compile(
    r"##\s+Level\s+Contract\s+(?:\u2014|\u00e2\u20ac\u201d|\u2013|--|-)\s+`(L[0-3])`",
    re.IGNORECASE,
)


_PLUGIN_CONFIG_PATH = Path(__file__).resolve().parents[2] / "fractalpus.config.json"
_USER_CONFIG_PATH = Path.home() / ".config" / "fractalpus" / "config.json"
_TOPOLOGY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _stat_mtime_ns(path: Path) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _clone_topology(topo: dict[str, Any]) -> dict[str, Any]:
    out = dict(topo)
    out["fanout_law"] = dict(topo["fanout_law"])
    out["forbid_direct_code_edits_at"] = list(topo["forbid_direct_code_edits_at"])
    out["allowed_coordinator_edit_globs"] = list(topo["allowed_coordinator_edit_globs"])
    out["high_risk_globs"] = list(topo["high_risk_globs"])
    if isinstance(topo.get("readonly_exempt_roles"), list):
        out["readonly_exempt_roles"] = list(topo["readonly_exempt_roles"])
    return out


def _load_topology(ws_root: Path | None) -> dict[str, Any]:
    """Load effective topology settings via `config_loader.resolve_topology`."""
    cwd_arg = str(ws_root) if ws_root is not None else None
    cfg_loader = _get_config_loader()
    load_fn = getattr(cfg_loader, "load_config", None)
    resolver = getattr(cfg_loader, "resolve_topology", None)
    cache_key = (
        cwd_arg,
        id(cfg_loader),
        id(load_fn),
        id(resolver),
        _stat_mtime_ns(_PLUGIN_CONFIG_PATH),
        _stat_mtime_ns(_USER_CONFIG_PATH),
        _stat_mtime_ns(ws_root / ".ops" / "fractalpus.json") if ws_root is not None else None,
        _stat_mtime_ns(ws_root / "fractalpus.config.json") if ws_root is not None else None,
    )
    cached = _TOPOLOGY_CACHE.get(cache_key)
    if cached is not None:
        return _clone_topology(cached)
    raw: dict[str, Any] = {}
    raw_cfg_topo: dict[str, Any] = {}
    raw_cfg_adaptive: dict[str, Any] = {}
    try:
        cfg = cfg_loader.load_config(cwd_arg)
        if isinstance(cfg, dict):
            topo = cfg.get("topology")
            if isinstance(topo, dict):
                raw_cfg_topo = topo
            adaptive = cfg.get("adaptive_topology")
            if isinstance(adaptive, dict):
                raw_cfg_adaptive = adaptive
    except Exception:
        raw_cfg_topo = {}
        raw_cfg_adaptive = {}

    if callable(resolver):
        try:
            loaded = resolver(cwd=cwd_arg)
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}
    else:
        raw = dict(raw_cfg_topo)

    merged = dict(_DEFAULT_TOPOLOGY)
    merged["fanout_law"] = dict(_DEFAULT_TOPOLOGY["fanout_law"])
    merged["forbid_direct_code_edits_at"] = list(_DEFAULT_TOPOLOGY["forbid_direct_code_edits_at"])
    merged["allowed_coordinator_edit_globs"] = list(_DEFAULT_TOPOLOGY["allowed_coordinator_edit_globs"])
    merged["high_risk_globs"] = list(_DEFAULT_TOPOLOGY["high_risk_globs"])
    merged["readonly_exempt_roles"] = list(_DEFAULT_TOPOLOGY["readonly_exempt_roles"])

    if isinstance(raw_cfg_topo.get("fanout_law"), dict):
        for k, v in raw_cfg_topo["fanout_law"].items():
            key = str(k).strip().upper()
            if key == "L3" and isinstance(v, str) and v.strip():
                merged["fanout_law"][key] = v.strip()
    if isinstance(raw.get("fanout_law"), dict):
        for k, v in raw["fanout_law"].items():
            merged["fanout_law"][str(k).upper()] = str(v)
    if isinstance(raw.get("enforce_topology_hook"), bool):
        merged["enforce_topology_hook"] = raw["enforce_topology_hook"]
    if isinstance(raw.get("forbid_direct_code_edits_at"), list):
        merged["forbid_direct_code_edits_at"] = [
            _normalize_level(item) for item in raw["forbid_direct_code_edits_at"]
        ]
    if isinstance(raw.get("allowed_coordinator_edit_globs"), list):
        merged["allowed_coordinator_edit_globs"] = [
            str(g) for g in raw["allowed_coordinator_edit_globs"] if isinstance(g, str) and g.strip()
        ]
    for int_key in (
        "max_parallel_l1",
        "max_parallel_l2_per_l1",
        "max_workers_per_l2",
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
    ):
        has_key = int_key in raw or int_key in raw_cfg_topo
        val = raw.get(int_key) if int_key in raw else raw_cfg_topo.get(int_key)
        if has_key and val is None:
            merged[int_key] = None
        elif isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            merged[int_key] = None if val == 0 else val
    raw_soft = raw_cfg_topo.get("l2_direct_edit_soft_limit")
    if isinstance(raw_soft, int) and not isinstance(raw_soft, bool) and raw_soft >= 0:
        merged["l2_direct_edit_soft_limit"] = raw_soft
    else:
        val_soft = raw.get("l2_direct_edit_soft_limit")
        if isinstance(val_soft, int) and not isinstance(val_soft, bool) and val_soft >= 0:
            merged["l2_direct_edit_soft_limit"] = val_soft
    for _candidate_sniper_max in (
        raw_cfg_topo.get("sniper_max_files"),
        raw.get("sniper_max_files"),
        raw_cfg_adaptive.get("sniper_max_files"),
    ):
        if (
            isinstance(_candidate_sniper_max, int)
            and not isinstance(_candidate_sniper_max, bool)
            and _candidate_sniper_max >= 1
        ):
            merged["sniper_max_files"] = _candidate_sniper_max
            break
    raw_direct_l1_cos_ops = raw_cfg_adaptive.get("direct_l1_cos_ops")
    if isinstance(raw_direct_l1_cos_ops, bool):
        merged["direct_l1_cos_ops"] = raw_direct_l1_cos_ops
    mode_val = raw.get("l2_enforce_mode") if "l2_enforce_mode" in raw else raw_cfg_topo.get("l2_enforce_mode")
    if isinstance(mode_val, str):
        norm_mode = mode_val.strip().lower()
        if norm_mode in _VALID_L2_ENFORCE_MODES:
            merged["l2_enforce_mode"] = norm_mode
    ad_val = raw.get("adaptive_depth") if "adaptive_depth" in raw else raw_cfg_topo.get("adaptive_depth")
    if isinstance(ad_val, bool):
        merged["adaptive_depth"] = ad_val
    hr_val = raw.get("high_risk_globs") if "high_risk_globs" in raw else raw_cfg_topo.get("high_risk_globs")
    if isinstance(hr_val, list):
        merged["high_risk_globs"] = [
            str(g).strip() for g in hr_val if isinstance(g, str) and g.strip()
        ]
    merged_exempt: list[str] = []
    seen_exempt: set[str] = set()
    for role_source in (
        _DEFAULT_TOPOLOGY["readonly_exempt_roles"],
        raw_cfg_topo.get("readonly_exempt_roles"),
        raw.get("readonly_exempt_roles"),
    ):
        if isinstance(role_source, (list, tuple)):
            for role_item in role_source:
                if isinstance(role_item, str):
                    norm_role = role_item.strip().lower()
                    if norm_role and norm_role not in seen_exempt:
                        seen_exempt.add(norm_role)
                        merged_exempt.append(norm_role)
    merged["readonly_exempt_roles"] = merged_exempt
    if len(_TOPOLOGY_CACHE) > 32:
        _TOPOLOGY_CACHE.clear()
    _TOPOLOGY_CACHE[cache_key] = merged
    return _clone_topology(merged)


def _normalize_level(raw: Any) -> str:
    """Normalize arbitrary level string to `L0`, `L1`, `L2`, `L3`, or `worker` (fail-closed to `L0`)."""
    text = str(raw or "").strip().lower()
    if text in ("l0", "level-0", "level_0", "level0", "level 0", "0"):
        return "L0"
    if text in ("l1", "level-1", "level_1", "level1", "level 1", "1"):
        return "L1"
    if text in ("l2", "level-2", "level_2", "level2", "level 2", "2"):
        return "L2"
    if text in ("l3", "level-3", "level_3", "level3", "level 3", "3"):
        return "L3"
    if text in ("worker", "swarm", "swarm_worker"):
        return "worker"
    return "L0"


def _resolve_workspace_root(payload: dict[str, Any]) -> Path | None:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    loaded_pcp = globals().get("pcp_engine")
    if loaded_pcp is not None:
        try:
            resolved = loaded_pcp.resolve_workspace_root(cwd, ws_paths)
            if resolved is not None:
                return Path(resolved)
        except Exception:
            pass
    else:
        candidates: list[Path] = []
        if cwd and cwd.strip():
            candidates.append(Path(cwd))
        if isinstance(ws_paths, list):
            for item in ws_paths:
                if isinstance(item, str) and item.strip():
                    candidates.append(Path(item))
        if not candidates:
            try:
                candidates.append(Path.cwd())
            except OSError:
                pass
        for start in candidates:
            try:
                cur = start.resolve()
            except OSError:
                continue
            if cur.is_file():
                cur = cur.parent
            for anc in (cur, *cur.parents):
                if (anc / ".ops").is_dir() or (anc / ".git").exists():
                    return anc
        if candidates:
            try:
                return candidates[0].resolve()
            except OSError:
                pass
    if cwd and cwd.strip():
        return Path(cwd)
    return None


def _is_explicit_subagent_payload(payload: dict[str, Any]) -> bool:
    """Return True only when payload explicitly identifies a Mode B leaf subagent/worker."""
    for flag in ("isSubagent", "is_subagent", "isWorker", "is_worker", "subagent"):
        if payload.get(flag) is True:
            return True
    for key in ("callerType", "caller_type", "agentType", "agent_type"):
        val = str(payload.get(key) or "").strip().lower()
        if val in ("subagent", "worker", "swarm_worker", "invoke_subagent", "self"):
            return True
    for key in ("subagentType", "subagent_type"):
        val = str(payload.get(key) or "").strip().lower()
        if val:
            return True
    return False


def _extract_level_contract_from_payload(payload: dict[str, Any]) -> str | None:
    """Extract level from prompt/message `## Level Contract — `L<0-3>`` header on cold start."""
    texts: list[str] = []
    for key in (
        "prompt",
        "message",
        "userMessage",
        "user_message",
        "input",
        "initialPrompt",
        "lastUserMessage",
    ):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        for entry in msgs:
            if not isinstance(entry, dict):
                continue
            for mkey in ("content", "text"):
                mval = entry.get(mkey)
                if isinstance(mval, str) and mval.strip():
                    texts.append(mval)
                elif isinstance(mval, list):
                    for part in mval:
                        if isinstance(part, dict):
                            ptxt = part.get("text")
                            if isinstance(ptxt, str) and ptxt.strip():
                                texts.append(ptxt)
    for text in texts:
        m = _PROMPT_LEVEL_CONTRACT_RE.search(text)
        if m:
            return _normalize_level(m.group(1))
    return None


def resolve_caller_level(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve caller level from payload keys, environment, or PCP shift card."""
    for key in ("level", "pcpLevel", "shiftLevel"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _normalize_level(val)

    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return _normalize_level(val)

    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None

    def _call_resolve_shift_card() -> tuple[dict[str, Any] | None, str]:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        if isinstance(result, tuple):
            c = result[0] if len(result) > 0 else None
            s = str(result[1]) if len(result) > 1 else ""
        else:
            c = result
            s = ""
        return (c if isinstance(c, dict) else None), s

    try:
        card, source = _call_resolve_shift_card()
        if source != "interactive_default" and card is not None and card.get("level"):
            return _normalize_level(card.get("level"))
    except Exception:
        return "L0"

    # Cold-start race fix: on invocationNum == 0 with a non-empty conversationId,
    # perform ONE bounded 40ms retry before inspecting prompt/message fallback.
    if conv_id:
        try:
            inv_num = int(payload.get("invocationNum") or 0)
        except (ValueError, TypeError):
            inv_num = 1
        if inv_num == 0:
            time.sleep(0.04)
            try:
                retry_card, retry_source = _call_resolve_shift_card()
                if retry_source != "interactive_default" and retry_card is not None and retry_card.get("level"):
                    return _normalize_level(retry_card.get("level"))
            except Exception:
                return "L0"
            fallback_lvl = _extract_level_contract_from_payload(payload)
            if fallback_lvl is not None:
                return fallback_lvl

    # Mode B leaf subagent handling (ONLY when caller has no shift card of its own).
    # Fail closed to L0 for unknown top-level conversations and L0/L1/unknown parents.
    parent_cid = ""
    for p_key in ("parentConversationId", "parent_conversation_id", "parent_cid", "parentId"):
        p_val = payload.get(p_key)
        if isinstance(p_val, str) and p_val.strip():
            parent_cid = p_val.strip()
            break
    if parent_cid:
        try:
            p_result = _get_pcp_engine().resolve_shift_card(
                conversation_id=parent_cid,
                artifact_dir=None,
                cwd=cwd,
                workspace_paths=ws_paths,
            )
            if isinstance(p_result, tuple):
                p_card = p_result[0] if len(p_result) > 0 else None
                p_source = str(p_result[1]) if len(p_result) > 1 else ""
            else:
                p_card = p_result
                p_source = ""
            if (p_source == "interactive_default" or not isinstance(p_card, dict)) and art_path is not None:
                cand_arts: list[Path] = [art_path]
                sibling_art = art_path.parent / parent_cid
                if sibling_art != art_path and sibling_art.is_dir():
                    cand_arts.append(sibling_art)
                for cand_art in cand_arts:
                    retry_result = _get_pcp_engine().resolve_shift_card(
                        conversation_id=parent_cid,
                        artifact_dir=cand_art,
                        cwd=cwd,
                        workspace_paths=ws_paths,
                    )
                    if isinstance(retry_result, tuple):
                        r_card = retry_result[0] if len(retry_result) > 0 else None
                        r_source = str(retry_result[1]) if len(retry_result) > 1 else ""
                    else:
                        r_card = retry_result
                        r_source = ""
                    if (
                        r_source != "interactive_default"
                        and isinstance(r_card, dict)
                        and r_card.get("conversation_id") in (None, "", parent_cid)
                    ):
                        p_card = r_card
                        p_source = r_source
                        break
            if p_source != "interactive_default" and isinstance(p_card, dict) and p_card.get("level"):
                parent_lvl = _normalize_level(p_card.get("level"))
                if parent_lvl in ("L2", "L3"):
                    return "worker"
        except Exception:
            return "L0"
        return "L0"

    if _is_explicit_subagent_payload(payload):
        return "worker"

    return "L0"
