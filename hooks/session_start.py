"""Antigravity SessionStart hook: injects verified live project mission from `.ops/CURRENT.md`.

Fail-closed, scope-checked, pure Python stdlib cellular facade (<750 LOC):
  - Delegates domain logic to pure-stdlib cells under ``hooks/session_start_cells/``.
  - Re-exports all public and underscore-prefixed symbols for backward compatibility.
  - Zero top-level ``fractalpus.*`` imports (passes ``python -I -S -B`` isolation canary).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hooks.session_start_cells import (  # noqa: F401
        day0_exclude_cell as _day0_cell_type,
        inbox_drain_cell as _inbox_cell_type,
        parity_alert_cell as _parity_cell_type,
        pcp_hydration_cell as _pcp_cell_type,
    )

_HOOKS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"


def _load_cells_package():
    existing = sys.modules.get("hooks.session_start_cells")
    if existing is not None:
        return existing
    init_path = _HOOKS_DIR / "session_start_cells" / "__init__.py"
    spec = importlib.util.spec_from_file_location("hooks.session_start_cells", str(init_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load session_start_cells from {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks.session_start_cells"] = mod
    spec.loader.exec_module(mod)
    return mod


_cells_pkg = _load_cells_package()
_day0_cell = _cells_pkg.load_cell("day0_exclude_cell")
_parity_cell = _cells_pkg.load_cell("parity_alert_cell")
_inbox_cell = _cells_pkg.load_cell("inbox_drain_cell")
_pcp_cell = _cells_pkg.load_cell("pcp_hydration_cell")
_living_memory_cell = _cells_pkg.load_cell("living_memory_cell")

# Re-export all cell symbols for 100% backward compatibility with existing tests/callers.
for _cell in (_day0_cell, _parity_cell, _pcp_cell, _inbox_cell, _living_memory_cell):
    for _name, _val in vars(_cell).items():
        if _name.startswith("__") and _name.endswith("__"):
            continue
        if _name not in globals():
            globals()[_name] = _val

# Explicit bindings for static analyzers & type clarity
resolve_git_common_dir = _day0_cell.resolve_git_common_dir
ensure_ops_git_excluded = _day0_cell.ensure_ops_git_excluded
auto_awaken_repo_day0_stdlib = _day0_cell.auto_awaken_repo_day0_stdlib
build_turn1_arrival_block = _day0_cell.build_turn1_arrival_block
build_session2_inherited_context = _day0_cell.build_session2_inherited_context
write_c5_arrival_tablet = _day0_cell.write_c5_arrival_tablet

_hook_envelope = _inbox_cell._hook_envelope
_event_field = _inbox_cell._event_field
_load_script_module = _inbox_cell._load_script_module
config_loader = _inbox_cell.config_loader
_record_degraded_organ = _inbox_cell._record_degraded_organ
org_vitals = _inbox_cell.org_vitals
_commit_pending_inbox_writes = _inbox_cell._commit_pending_inbox_writes
_is_watch_entry_live = _inbox_cell._is_watch_entry_live
_prune_stale_bus_watches_obj = _inbox_cell._prune_stale_bus_watches_obj
_extract_watch_entries = _inbox_cell._extract_watch_entries
_resolve_shifts_dir_for_session = _inbox_cell._resolve_shifts_dir_for_session
_make_session_ledger_records = _inbox_cell._make_session_ledger_records
_append_session_ledger_batch = _inbox_cell._append_session_ledger_batch
_dispatch_optional_consent_and_memory = _inbox_cell._dispatch_optional_consent_and_memory

read_cached_update_banner = _parity_cell.read_cached_update_banner
read_cached_parity_alert = _parity_cell.read_cached_parity_alert
auto_sync_plugin_if_needed = _parity_cell.auto_sync_plugin_if_needed

_AUTONOMIC_REFLEX = _pcp_cell._AUTONOMIC_REFLEX
MAX_CURRENT_CHARS = _pcp_cell.MAX_CURRENT_CHARS
BOARD_AUDIT_CACHE_STALE_SEC = _pcp_cell.BOARD_AUDIT_CACHE_STALE_SEC
build_compounding_heartbeat = _pcp_cell.build_compounding_heartbeat
build_astra_pass1_banner = _pcp_cell.build_astra_pass1_banner
format_board_audit_digest = _pcp_cell.format_board_audit_digest
_read_board_audit_cache = _pcp_cell._read_board_audit_cache
import re

_OWNER_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_URL_SLUG_RE = re.compile(r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)


def _resolve_workspace_repo_slug_stdlib(workspace_root: Path) -> str | None:
    """Resolve canonical ``owner/repo`` slug for *workspace_root* without spawning subprocesses."""
    cfg_path = workspace_root / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            cfg = None
        if isinstance(cfg, dict):
            gh = cfg.get("github")
            repo = gh.get("repo") if isinstance(gh, dict) else None
            if isinstance(repo, str):
                candidate = repo.strip().removesuffix(".git")
                if _OWNER_REPO_SLUG_RE.match(candidate):
                    return candidate

    common_dir = resolve_git_common_dir(workspace_root)
    if common_dir is not None:
        git_cfg_path = common_dir / "config"
        if git_cfg_path.is_file():
            try:
                text = git_cfg_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            in_origin = False
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_origin = stripped.lower() == '[remote "origin"]'
                    continue
                if in_origin and stripped.lower().startswith("url"):
                    _, _, rhs = stripped.partition("=")
                    url = rhs.strip()
                    m = _GITHUB_URL_SLUG_RE.search(url)
                    if m:
                        return m.group(1)
    return None


def validate_mission_authority(mission: Any, workspace_root: Path) -> tuple[bool, str]:
    """Validate mission authority, also accepting matching ``owner/repo`` ``scope_repo`` slugs."""
    ok, reason = _pcp_cell.validate_mission_authority(mission, workspace_root)
    if ok or not reason.startswith("scope_mismatch:") or not isinstance(mission, dict):
        return ok, reason
    scope_raw = mission.get("scope_repo")
    if not isinstance(scope_raw, str):
        return ok, reason
    scope_slug = scope_raw.strip().removesuffix(".git")
    if not _OWNER_REPO_SLUG_RE.match(scope_slug):
        return ok, reason
    ws_slug = _resolve_workspace_repo_slug_stdlib(workspace_root)
    if ws_slug and ws_slug.lower() == scope_slug.lower():
        return True, "ok"
    return ok, reason
build_rev64_hydration_block = _pcp_cell.build_rev64_hydration_block
build_triad_readiness_hint = _pcp_cell.build_triad_readiness_hint
build_ghost_hands_readiness_hint = _pcp_cell.build_ghost_hands_readiness_hint
build_portal_skill_reflex_hint = _pcp_cell.build_portal_skill_reflex_hint
build_autopilot_readiness_hint = _pcp_cell.build_autopilot_readiness_hint
build_strategic_portfolio_digest = _pcp_cell.build_strategic_portfolio_digest
_get_current_staleness_banner = _pcp_cell._get_current_staleness_banner
_truncate_current_md = _pcp_cell._truncate_current_md
build_hipporag_preflight_hint = _pcp_cell.build_hipporag_preflight_hint
build_pareto_radar_hint = _pcp_cell.build_pareto_radar_hint
build_epistemic_turn0_hint = _pcp_cell.build_epistemic_turn0_hint
write_arrival_tablets_cache = _pcp_cell.write_arrival_tablets_cache
_collect_epistemic_hint = _pcp_cell._collect_epistemic_hint
build_rsi_scorecard_banner = _pcp_cell.build_rsi_scorecard_banner


SESSION_START_BUDGET_MS = 800.0
_VITALS_BANNER_CACHE: tuple[Path, float, str] | None = None
_VITALS_STAT_CACHE: dict[str, tuple[tuple[tuple[int, int] | None, ...], str]] = {}
_CONSENT_NOTICE_CACHE: dict[str, tuple[tuple[tuple[int, int] | None, ...], str]] = {}
_FOUNDER_DISCUSSIONS_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], str]] = {}


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _resolve_session_start_budget_ms(budget_ms: float | None = None) -> float:
    if budget_ms is not None:
        try:
            val = float(budget_ms)
            return max(0.0, val) if val == val and val != float("inf") else SESSION_START_BUDGET_MS
        except (TypeError, ValueError):
            return SESSION_START_BUDGET_MS
    raw = os.environ.get("FRACTALPUS_SESSION_START_BUDGET_MS", "").strip()
    if raw:
        try:
            val = float(raw)
            return max(0.0, val) if val == val and val != float("inf") else SESSION_START_BUDGET_MS
        except (TypeError, ValueError):
            return SESSION_START_BUDGET_MS
    return SESSION_START_BUDGET_MS


def _remaining_budget_ms(deadline: float) -> float:
    return (deadline - time.monotonic()) * 1000.0


def _budget_has_room(deadline: float, min_ms: float = 0.0) -> bool:
    return _remaining_budget_ms(deadline) > min_ms

_CONSENT_ORGAN_META_STDLIB: tuple[tuple[str, str, str], ...] = (
    ("openrouter_s2_floor", "OpenRouter :floor Swarm Brain", "~2c/1M input tokens (OpenRouter pay-as-you-go)"),
    ("hosted_jev_s1", "Hosted Jev Classifier", "~4c/1M input tokens ($0 output; hosted TypeSafe API)"),
    ("peer_reviewer_codex", "Codex/Astra Peer Sniper", "Existing Codex CLI / API quota"),
    ("native_blood_hooks", "Native Blood Hooks", "$0 local execution"),
    ("brownfield_intent_recovery", "Brownfield Intent Recovery", "$0 local extraction"),
    ("cross_project_federation", "Local Cross-Repo Sharing/Federation", "$0 local-only exchange"),
    ("autopilot", "Background Autopilot", "$0 local background daemon"),
    ("ghost_hands", "Ghost Hands", "$0 local automation"),
    ("smartscripts", "SmartScripts", "$0 local execution"),
    ("release_train", "Release Train", "$0 local/CI automation"),
)
_REPO_SCOPED_CONSENT_ORGANS_STDLIB: frozenset[str] = frozenset(
    {"autopilot", "ghost_hands", "smartscripts", "release_train"}
)
_DECIDED_CONSENT_STATES: frozenset[str] = frozenset({"granted", "declined", "deferred"})


def _parse_semver_core_stdlib(raw: str) -> tuple[int, int, int] | None:
    text = str(raw or "").strip().lstrip("vV")
    if not text:
        return None
    parts = text.split("-", 1)[0].split("+", 1)[0].split(".")
    if len(parts) < 3:
        return None
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None


def _is_version_newer_stdlib(installed: str, last_onboarded: str) -> bool:
    inst_t = _parse_semver_core_stdlib(installed)
    if inst_t is None:
        return False
    last_t = _parse_semver_core_stdlib(last_onboarded)
    if last_t is None:
        return True
    return inst_t > last_t


def _is_repo_organ_enabled_stdlib(repo_cfg: dict[str, Any], oid: str) -> bool:
    if oid == "autopilot":
        sec = repo_cfg.get("autopilot")
        return isinstance(sec, dict) and sec.get("enabled") is True
    if oid == "ghost_hands":
        sec = repo_cfg.get("ghost_hands")
        return isinstance(sec, dict) and sec.get("enabled") is True
    if oid == "smartscripts":
        sec = repo_cfg.get("smartscripts")
        if isinstance(sec, dict):
            ws = sec.get("worktree_sharing")
            return bool(sec.get("enabled") is True or (isinstance(ws, dict) and ws.get("enabled") is True))
        return False
    if oid == "release_train":
        sec = repo_cfg.get("release_train")
        return isinstance(sec, dict) and sec.get("enabled") is True
    return False


def _read_pending_consent_onboarding_notice(ws_root: Path, ops_dir: Path) -> str:
    """Pure-stdlib (<3ms, stat-cached) Seam 4 check emitting ``[CONSENT_ONBOARDING_DUE]`` once until decided."""
    marker_path = ops_dir / "PENDING_CONSENT_ONBOARDING.json"
    state_path = ops_dir / "onboarding_state.json"
    repo_cfg_path = ops_dir / "fractalpus.json"
    user_cfg_override = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    user_cfg_path = Path(user_cfg_override).expanduser() if user_cfg_override else (Path.home() / ".fractalpus" / "config.json")
    sig_tuple = (
        _stat_sig(marker_path),
        _stat_sig(state_path),
        _stat_sig(repo_cfg_path),
        _stat_sig(user_cfg_path),
    )
    cache_key = f"{ops_dir}|{user_cfg_path}"
    cached = _CONSENT_NOTICE_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        return cached[1]

    def _safe_load_dict(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            obj = json.loads(path.read_text(encoding="utf-8-sig"))
            return obj if isinstance(obj, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    user_cfg = _safe_load_dict(user_cfg_path)
    section = user_cfg.get("consent_onboarding") if isinstance(user_cfg.get("consent_onboarding"), dict) else {}
    raw_decisions = section.get("decisions") if isinstance(section.get("decisions"), dict) else {}
    decided_ids: set[str] = set()
    declined_ids: set[str] = set()
    for oid, rec in raw_decisions.items():
        if isinstance(oid, str) and isinstance(rec, dict):
            st = str(rec.get("state") or "").strip().lower()
            if st in _DECIDED_CONSENT_STATES:
                decided_ids.add(oid)
            if st == "declined":
                declined_ids.add(oid)

    repo_cfg = _safe_load_dict(ops_dir / "fractalpus.json")
    repo_state = _safe_load_dict(state_path)
    raw_repo_dec = repo_state.get("repo_decisions") if isinstance(repo_state.get("repo_decisions"), dict) else {}
    repo_decided_ids: set[str] = set()
    for oid, rec in raw_repo_dec.items():
        if isinstance(oid, str) and isinstance(rec, dict):
            st = str(rec.get("state") or "").strip().lower()
            if st in _DECIDED_CONSENT_STATES:
                repo_decided_ids.add(oid)

    marker = _safe_load_dict(marker_path)
    installed_ver = str(marker.get("installed_version") or "").strip().lstrip("vV")
    if not installed_ver:
        plugin_meta = _safe_load_dict(_HOOKS_DIR.parent / "plugin.json")
        installed_ver = str(plugin_meta.get("version") or "").strip().lstrip("vV")
    last_onboarded = str(
        repo_state.get("last_onboarded_version") or repo_cfg.get("last_onboarded_version") or ""
    ).strip().lstrip("vV")
    version_delta = _is_version_newer_stdlib(installed_ver, last_onboarded) if installed_ver else False

    notice_parts: list[str] = []
    auto_notice = repo_state.get("auto_enabled_notice")
    if isinstance(auto_notice, dict) and auto_notice.get("shown") is False:
        caps = [str(c) for c in (auto_notice.get("capabilities") or []) if str(c).strip()]
        if caps:
            n_ver = str(auto_notice.get("version") or installed_ver or "latest").strip()
            notice_parts.append(
                f"[POST_UPGRADE_ACTIVATED v{n_ver}] Auto-enabled safe $0 capabilities: {', '.join(caps)}"
            )

    r_au = repo_cfg.get("auto_upgrade") if isinstance(repo_cfg.get("auto_upgrade"), dict) else {}
    u_au = user_cfg.get("auto_upgrade") if isinstance(user_cfg.get("auto_upgrade"), dict) else {}
    au_enabled = bool(r_au.get("enabled") is True or u_au.get("enabled") is True)
    au_decided = bool(
        au_enabled
        or section.get("auto_upgrade_decided") is True
        or r_au.get("decided") is True
        or u_au.get("decided") is True
    )
    au_unasked = not au_decided

    unasked_lines: list[str] = []
    seen_oids: set[str] = set()
    if marker and isinstance(marker.get("unasked_organs"), list):
        for item in marker["unasked_organs"]:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("organ_id") or "").strip()
            if not oid or oid in repo_decided_ids:
                continue
            if oid in _REPO_SCOPED_CONSENT_ORGANS_STDLIB:
                if _is_repo_organ_enabled_stdlib(repo_cfg, oid) or oid in declined_ids:
                    continue
            elif oid in decided_ids:
                continue
            name = str(item.get("display_name") or oid).strip()
            cost = str(item.get("cost_summary") or "").strip()
            sig = str(item.get("detected_signal") or "").strip()
            sig_part = f" | {sig}" if sig else ""
            unasked_lines.append(f"  - {name} [{oid}]: {cost}{sig_part}")
            seen_oids.add(oid)
        if marker.get("auto_upgrade_unasked") is True and au_unasked:
            unasked_lines.append(
                "  - Auto-Upgrade [auto_upgrade]: $0 background check (keeps Fractalpus & .ops/CAPABILITY_PLAYBOOK.md synced)"
            )
    else:
        for oid, label, cost in _CONSENT_ORGAN_META_STDLIB:
            if oid in repo_decided_ids:
                continue
            if oid in _REPO_SCOPED_CONSENT_ORGANS_STDLIB:
                if _is_repo_organ_enabled_stdlib(repo_cfg, oid) or oid in declined_ids:
                    continue
                if not version_delta and oid in decided_ids:
                    continue
            elif oid in decided_ids:
                continue
            det = ""
            if oid == "openrouter_s2_floor" and str(os.environ.get("OPENROUTER_API_KEY", "")).strip():
                det = " | OPENROUTER_API_KEY detected"
            elif oid == "hosted_jev_s1" and str(os.environ.get("JEV_API_KEY", "")).strip():
                det = " | JEV_API_KEY detected"
            elif oid in _REPO_SCOPED_CONSENT_ORGANS_STDLIB:
                det = " | off in this repo ($0 local)"
            unasked_lines.append(f"  - {label} [{oid}]: {cost}{det}")
            seen_oids.add(oid)
        if au_unasked:
            unasked_lines.append(
                "  - Auto-Upgrade [auto_upgrade]: $0 background check (currently off; offer opt-in)"
            )

    if unasked_lines:
        if not au_unasked and not au_enabled:
            cmd_hint = (
                "`fractalpus consent-onboarding unlock-all --no-auto-upgrade` on yes "
                "(preserves prior auto-upgrade denial)"
            )
        elif not au_unasked:
            cmd_hint = (
                "`fractalpus consent-onboarding unlock-all` on yes "
                "(preserves decided auto-upgrade settings)"
            )
        else:
            cmd_hint = "`fractalpus consent-onboarding unlock-all` on yes"
        notice_parts.append(
            f"[CONSENT_ONBOARDING_DUE] {len(unasked_lines)} unasked Fractalpus capability(ies) ready — "
            f"offer a 1-reply 'unlock all' switchboard (run {cmd_hint}, "
            "or `record --organ <id> --state declined|deferred` to stop asking forever):\n"
            + "\n".join(unasked_lines)
        )
    result = "\n".join(notice_parts)
    _CONSENT_NOTICE_CACHE[cache_key] = (sig_tuple, result)
    return result


def _read_jsonl_tail_rows(path: Path, *, max_bytes: int = 32768) -> list[dict[str, Any]]:
    """Read tail JSON object rows from a JSONL file in pure stdlib."""
    try:
        st = path.stat()
    except OSError:
        return []
    if st.st_size <= 0:
        return []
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
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _count_specialist_deltas(path: Path, *, max_bytes: int = 65536) -> tuple[int, int]:
    """Count ``(total_latest, active_latest)`` resolving latest revision per specialist_id."""
    latest: dict[str, tuple[int, str]] = {}
    anonymous_total = 0
    anonymous_active = 0
    for obj in _read_jsonl_tail_rows(path, max_bytes=max_bytes):
        st_val = str(obj.get("status") or "").strip().upper()
        sid = str(obj.get("specialist_id") or "").strip()
        if not sid:
            anonymous_total += 1
            if st_val == "ACTIVE":
                anonymous_active += 1
            continue
        raw_rev = obj.get("revision")
        rev = int(raw_rev) if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else 0
        prev = latest.get(sid)
        if prev is None or rev >= prev[0]:
            latest[sid] = (rev, st_val)
    total = len(latest) + anonymous_total
    active = sum(1 for _, st_val in latest.values() if st_val == "ACTIVE") + anonymous_active
    return (total, active)


def _count_reopen_radar(path: Path, *, max_bytes: int = 32768) -> tuple[int, int]:
    """Count ``(total_hypotheses, reopened_hypotheses)`` supporting nested and flat records."""
    total = 0
    reopened = 0
    for obj in _read_jsonl_tail_rows(path, max_bytes=max_bytes):
        event_kind = str(obj.get("event") or "").strip().lower()
        rec = obj.get("record")
        if event_kind == "hypothesis" and isinstance(rec, dict):
            target = rec
        elif event_kind in {"receipt", "alert"}:
            continue
        else:
            target = obj
        st_val = str(target.get("status") or "").strip().lower()
        if not st_val:
            continue
        total += 1
        if st_val in {"reopened_for_trial", "open"}:
            reopened += 1
    return (total, reopened)


def read_autonomic_hydration_digest(ws_root: Path, *, budget_ms: float = 20.0) -> str:
    """Pure-stdlib, read-only (<20ms) digest of already-shipped receipt files.

    Reads ONLY:
      - ``.ops/intent_archaeology/detect_cache.json``
      - ``.ops/consent_state.json``
      - ``.ops/specialization/specialist_deltas.jsonl``
      - ``.ops/reopen_radar.jsonl``
    Zero ``fractalpus.*`` imports, zero network/LLM I/O.
    """
    t0 = time.perf_counter()
    deadline = t0 + max(0.001, budget_ms / 1000.0)
    ops_dir = ws_root / ".ops"
    if not ops_dir.is_dir():
        return ""

    parts: list[str] = []

    # 1. .ops/intent_archaeology/detect_cache.json
    if time.perf_counter() < deadline:
        try:
            data = json.loads((ops_dir / "intent_archaeology" / "detect_cache.json").read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                status = str(data.get("status") or data.get("state") or "cached").strip()
                count = data.get("count")
                if isinstance(count, int) and not isinstance(count, bool):
                    parts.append(f"intent_cache={status}({count})")
                else:
                    parts.append(f"intent_cache={status}")
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    # 2. .ops/consent_state.json
    if time.perf_counter() < deadline:
        try:
            data = json.loads((ops_dir / "consent_state.json").read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                c_state = str(data.get("consent_state") or data.get("status") or "unknown").strip().lower()
                if c_state in {"granted", "declined", "unasked", "unknown"}:
                    parts.append(f"consent={c_state}")
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    # 3. .ops/specialization/specialist_deltas.jsonl (latest revision per specialist_id)
    if time.perf_counter() < deadline:
        total, active = _count_specialist_deltas(ops_dir / "specialization" / "specialist_deltas.jsonl")
        if total > 0:
            parts.append(f"specialist_deltas={active}/{total}")

    # 4. .ops/reopen_radar.jsonl (nested event/record + flat legacy format)
    if time.perf_counter() < deadline:
        total, reopened = _count_reopen_radar(ops_dir / "reopen_radar.jsonl")
        if total > 0:
            parts.append(f"reopen_radar={reopened}/{total}")

    if not parts:
        return ""
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return f"[AUTONOMIC-HYDRATION {elapsed_ms:.1f}ms] " + " | ".join(parts)


def build_boot_dashboard_strip(
    ws_root: Path,
    *,
    cfg: dict[str, Any] | None = None,
) -> str:
    """Pure-stdlib, <10ms 5-line plain-English health strip for SessionStart."""
    try:
        mod_path = _HOOKS_DIR.parent / "fractalpus" / "onboarding_cells" / "boot_dashboard.py"
        if not mod_path.is_file():
            return ""
        mod = sys.modules.get("_fractalpus_boot_dashboard_stdlib")
        if mod is None:
            spec = importlib.util.spec_from_file_location("_fractalpus_boot_dashboard_stdlib", str(mod_path))
            if spec is None or spec.loader is None:
                return ""
            mod = importlib.util.module_from_spec(spec)
            sys.modules["_fractalpus_boot_dashboard_stdlib"] = mod
            spec.loader.exec_module(mod)
        render_fn = getattr(mod, "render_boot_dashboard", None)
        if callable(render_fn):
            return str(render_fn(ws_root, cfg=cfg) or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _read_cached_vitals_banner(ws_root: Path) -> str:
    """Read a cached org-vitals banner strictly from `.ops/` JSON (<2ms, pure stdlib, stat-cached)."""
    ops_dir = Path(ws_root) / ".ops"
    p1 = ops_dir / "org_vitals_cache.json"
    p2 = ops_dir / "vitals_cache.json"
    sig_tuple = (_stat_sig(p1), _stat_sig(p2))
    cache_key = str(ops_dir)
    cached = _VITALS_STAT_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        return cached[1]
    for path in (p1, p2):
        try:
            if not path.is_file():
                continue
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        banner = raw.get("banner")
        if isinstance(banner, str) and banner.strip():
            result = banner.strip()[:320]
            _VITALS_STAT_CACHE[cache_key] = (sig_tuple, result)
            return result
        summary = raw.get("summary")
        if isinstance(summary, str) and summary.strip():
            result = f"[VITALS CACHE] {summary.strip()}"[:320]
            _VITALS_STAT_CACHE[cache_key] = (sig_tuple, result)
            return result
    _VITALS_STAT_CACHE[cache_key] = (sig_tuple, "")
    return ""


def _session_vitals_banner(ws_root: Path) -> str:
    """Cache-only advisory vitals banner (<2ms, zero live scans/subprocesses inside SessionStart)."""
    global _VITALS_BANNER_CACHE
    cached = _VITALS_BANNER_CACHE
    if cached is not None and cached[0] == ws_root and time.monotonic() < cached[1]:
        return cached[2]
    banner = _read_cached_vitals_banner(ws_root)
    _VITALS_BANNER_CACHE = (ws_root, time.monotonic() + 2.0, banner)
    return banner


def _normalize_caller_level(raw: Any) -> str:
    """Normalize a caller org level string to L0|L1|L2|L3|worker, or empty string."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip().lower()
    if val in {"l0", "l1", "l2", "l3"}:
        return val.upper()
    if val in {"worker", "subagent", "leaf"}:
        return "worker"
    return ""


def _read_json_level(path: Path) -> str:
    """Read and normalize the ``level`` field from a JSON file (fail-open pure stdlib)."""
    try:
        if not path.is_file():
            return ""
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return _normalize_caller_level(data.get("level"))


def resolve_caller_level(
    payload: dict[str, Any],
    *,
    ws_root: Path | None = None,
    cid: str = "",
    artifact_dir: Any = None,
) -> str:
    """Resolve caller org level (L0|L1|L2|L3|worker) using pure stdlib, zero subprocesses."""
    if isinstance(payload, dict):
        for key in ("level", "caller_level", "org_level", "shift_level"):
            lvl = _normalize_caller_level(payload.get(key))
            if lvl:
                return lvl
        shift_card = payload.get("shift_card")
        if isinstance(shift_card, dict):
            lvl = _normalize_caller_level(shift_card.get("level"))
            if lvl:
                return lvl

    for env_key in ("FRACTALPUS_LEVEL", "FRACTALPUS_CALLER_LEVEL", "PCP_LEVEL"):
        lvl = _normalize_caller_level(os.environ.get(env_key))
        if lvl:
            return lvl

    if artifact_dir:
        try:
            lvl = _read_json_level(Path(artifact_dir) / "pcp_card.json")
            if lvl:
                return lvl
        except (TypeError, ValueError, OSError):
            pass

    if ws_root is not None and cid:
        try:
            safe_id = _hook_envelope.safe_cid(cid)
            if safe_id:
                for rel in (
                    Path(".ops") / "shifts" / "active" / f"{safe_id}.json",
                    Path(".ops") / "shifts" / f"{safe_id}.json",
                ):
                    lvl = _read_json_level(Path(ws_root) / rel)
                    if lvl:
                        return lvl
        except (TypeError, ValueError, OSError):
            pass

    return "L0"


def _norm_issue_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip().lstrip("#")
    if not text.isdigit():
        return None
    val = int(text)
    return val if val > 0 else None


def resolve_caller_issue_binding(
    payload: dict[str, Any],
    *,
    ws_root: Path | None = None,
    cid: str = "",
    artifact_dir: Any = None,
) -> dict[str, Any]:
    """Resolve ``(epic_issue, ticket_issue, role, owned_globs)`` from payload/cards (pure stdlib)."""
    epic_issue: int | None = None
    ticket_issue: int | None = None
    role = ""
    owned_globs: list[str] = []

    def _absorb(src: dict[str, Any]) -> None:
        nonlocal epic_issue, ticket_issue, role, owned_globs
        if epic_issue is None:
            epic_issue = _norm_issue_int(src.get("epic_issue"))
        if ticket_issue is None:
            ticket_issue = _norm_issue_int(src.get("ticket_issue"))
        if not role:
            r = str(src.get("role") or "").strip()
            if r:
                role = r
        if not owned_globs:
            raw_globs = src.get("owned_globs")
            if isinstance(raw_globs, list):
                owned_globs = [str(g).strip() for g in raw_globs if str(g).strip()]

    if isinstance(payload, dict):
        _absorb(payload)
        sc = payload.get("shift_card")
        if isinstance(sc, dict):
            _absorb(sc)

    card_paths: list[Path] = []
    if artifact_dir:
        try:
            card_paths.append(Path(artifact_dir) / "pcp_card.json")
        except (TypeError, ValueError, OSError):
            pass
    if ws_root is not None and cid:
        try:
            safe_id = _hook_envelope.safe_cid(cid)
            if safe_id:
                card_paths.append(Path(ws_root) / ".ops" / "shifts" / "active" / f"{safe_id}.json")
                card_paths.append(Path(ws_root) / ".ops" / "shifts" / f"{safe_id}.json")
        except (TypeError, ValueError, OSError):
            pass

    for cp in card_paths:
        if epic_issue is not None and ticket_issue is not None and role and owned_globs:
            break
        if not cp.is_file():
            continue
        try:
            data = json.loads(cp.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            _absorb(data)

    return {
        "epic_issue": epic_issue,
        "ticket_issue": ticket_issue,
        "role": role,
        "owned_globs": owned_globs,
    }


def _read_untriaged_founder_discussions_banner(ws_root: Path, ops_dir: Path) -> str:
    """Pure-stdlib helper returning untriaged sole-founder discussion banner, or ''."""
    intake_dir = ops_dir / "feedback" / "intake"
    if not intake_dir.is_dir():
        intake_dir = ws_root / ".ops" / "feedback" / "intake"
    if not intake_dir.is_dir():
        return ""

    card_paths = sorted(intake_dir.glob("discussion_*.json"))
    sig_list: list[tuple[str, int, int]] = []
    for cp in card_paths:
        st_sig = _stat_sig(cp)
        if st_sig is not None:
            sig_list.append((cp.name, st_sig[0], st_sig[1]))
    sig_key = tuple(sig_list)
    cache_key = str(intake_dir)
    cached = _FOUNDER_DISCUSSIONS_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_key:
        return cached[1]

    untriaged: list[tuple[int, str]] = []
    for card_path in card_paths:
        try:
            card = json.loads(card_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(card, dict):
            continue
        if card.get("trust_tier") != "sole_founder_owner":
            continue
        if bool(card.get("triaged", False)) or bool(card.get("closed", False)):
            continue
        if card.get("linked_issue") or card.get("linked_epic"):
            continue
        raw_num = card.get("discussion_number", 0)
        try:
            disc_num = int(raw_num or 0)
        except (TypeError, ValueError):
            disc_num = 0
        title = str(card.get("full_title") or card.get("sanitized_title") or "").strip().replace("\n", " ")[:120]
        untriaged.append((disc_num, title))

    if not untriaged:
        _FOUNDER_DISCUSSIONS_CACHE[cache_key] = (sig_key, "")
        return ""

    untriaged.sort(key=lambda item: item[0])
    shown = untriaged[:5]
    entries = [f"#{num} ({title})" for num, title in shown]
    remainder = len(untriaged) - len(shown)
    suffix = f" (+{remainder} more)" if remainder > 0 else ""
    result = (
        f"[UNTRIAGED_FOUNDER_DISCUSSIONS] {len(untriaged)} open founder discussion(s) "
        f"awaiting triage: {', '.join(entries)}{suffix}"
    )
    _FOUNDER_DISCUSSIONS_CACHE[cache_key] = (sig_key, result)
    return result


def _build_session_injection_with_pending(
    payload: dict[str, Any],
    *,
    budget_ms: float | None = None,
) -> tuple[dict[str, Any], list[tuple[Path, dict[str, Any]]]]:
    effective_budget_ms = _resolve_session_start_budget_ms(budget_ms)
    deadline = time.monotonic() + (effective_budget_ms / 1000.0)
    skipped_optional: list[str] = []
    pending_inbox_writes: list[tuple[Path, dict[str, Any]]] = []
    event = _hook_envelope.parse_hook_event(payload, default_event="SessionStart")
    harness = str(_event_field(event, "harness", "antigravity") or "antigravity")
    event_type = str(_event_field(event, "event_type", "SessionStart") or "SessionStart")
    ws_paths = _event_field(event, "workspace_paths", None)
    if not isinstance(ws_paths, list):
        ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    cwd = _event_field(event, "cwd", None)
    if not isinstance(cwd, str):
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    artifact_dir = _event_field(event, "artifact_dir", None) or payload.get("artifactDirectoryPath")
    identity = _hook_envelope.resolve_canonical_identity(payload, allow_session_binding=False)
    cid = identity.cid if identity.status == "ok" else ""

    # pcp_engine reads user config on import. Keep it inside main()'s error boundary.
    pcp_engine = _load_script_module("pcp_engine")
    ws_root = pcp_engine.resolve_workspace_root(cwd, ws_paths)
    if ws_root is None:
        return {}, pending_inbox_writes
    ops_dir = ws_root / ".ops"
    if ops_dir.is_dir() and identity.status == "ok" and cid:
        try:
            _hook_envelope.record_session_start_binding(ws_root, cid, payload)
        except Exception:  # noqa: BLE001
            pass
    day0_awakening: dict[str, Any] = {}
    if not (ops_dir / "day0_awakening.json").is_file():
        try:
            day0_awakening = auto_awaken_repo_day0_stdlib(ws_root)
        except Exception as exc:  # noqa: BLE001
            if ops_dir.is_dir():
                _record_degraded_organ("day0_auto_awakening", exc, context="session_start", ops_dir=ops_dir)
            day0_awakening = {}
    if not ops_dir.is_dir():
        return {}, pending_inbox_writes

    env_plugin_root = os.environ.get("PLUGIN_ROOT")
    plugin_root = env_plugin_root or str(Path(__file__).resolve().parent.parent)
    cfg = config_loader.load_config(ws_root)
    org_name = str(cfg.get("org_name") or "Fractalpus").upper()
    caller_level = resolve_caller_level(payload, ws_root=ws_root, cid=cid, artifact_dir=artifact_dir)
    is_coordinator = caller_level in {"L0", "L1"}
    header_bits = [f"[{org_name} LIVE MISSION BRIEF | level={caller_level} | workspace={ws_root} | plugin={plugin_root}]"]
    if _budget_has_room(deadline, min_ms=10.0):
        try:
            _binding = resolve_caller_issue_binding(
                payload,
                ws_root=ws_root,
                cid=cid,
                artifact_dir=artifact_dir,
            )
            _living_banner = _living_memory_cell.format_living_memory_banner(
                ws_root,
                level=caller_level,
                epic_issue=_binding["epic_issue"],
                ticket_issue=_binding["ticket_issue"],
                role=_binding["role"] or None,
                owned_globs=_binding["owned_globs"] or None,
            )
            if _living_banner:
                header_bits.append(_living_banner)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("living_memory_cell", exc, context="session_start", ops_dir=ops_dir)
    else:
        skipped_optional.append("living_memory_cell")
    update_banner = read_cached_update_banner(ws_root, plugin_root=Path(plugin_root))
    if update_banner:
        header_bits.append(update_banner)
    try:
        parity_alert = read_cached_parity_alert(ws_root, plugin_root=Path(plugin_root))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("parity_alert", exc, context="session_start", ops_dir=ops_dir)
        parity_alert = ""
    if parity_alert:
        header_bits.append(parity_alert)
    if is_coordinator:
        if _budget_has_room(deadline):
            try:
                auto_sync_banner = auto_sync_plugin_if_needed(
                    plugin_dir=Path(env_plugin_root) if env_plugin_root else None
                )
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("auto_sync_plugin", exc, context="session_start", ops_dir=ops_dir)
                auto_sync_banner = ""
            if auto_sync_banner:
                header_bits.append(auto_sync_banner)
        else:
            skipped_optional.append("auto_sync_plugin")
        if _budget_has_room(deadline) and (
            "hooks.guards.session_auto_upgrade" in sys.modules
            or os.environ.get("FRACTALPUS_ENABLE_SESSION_AUTO_UPGRADE") == "1"
        ):
            try:
                _au_spec = importlib.util.spec_from_file_location("hooks.guards.session_auto_upgrade", str(_HOOKS_DIR / "guards" / "session_auto_upgrade.py"))
                _au_mod = importlib.util.module_from_spec(_au_spec) if _au_spec and _au_spec.loader else None
                if _au_mod is not None and _au_spec and _au_spec.loader:
                    _au_spec.loader.exec_module(_au_mod)
                    _au_notice = _au_mod.run_session_start_auto_upgrade(ws_root)
                    if _au_notice:
                        header_bits.append(_au_notice)
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("session_auto_upgrade", exc, context="session_start", ops_dir=ops_dir)
        else:
            skipped_optional.append("session_auto_upgrade")
        if _budget_has_room(deadline):
            try:
                _co_notice = _read_pending_consent_onboarding_notice(ws_root, ops_dir)
                if _co_notice:
                    header_bits.append(_co_notice)
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("consent_onboarding_due", exc, context="session_start", ops_dir=ops_dir)
        else:
            skipped_optional.append("consent_onboarding_due")
    compounding_heartbeat = build_compounding_heartbeat() if is_coordinator else ""
    if is_coordinator:
        if _budget_has_room(deadline):
            try:
                vitals_banner = _session_vitals_banner(ws_root)
                if vitals_banner:
                    header_bits.append(vitals_banner)
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("org_vitals", exc, context="cached_banner", ops_dir=ops_dir)
            astra_banner = build_astra_pass1_banner(ws_root)
            if astra_banner:
                header_bits.append(astra_banner)
            board_drift_banner = format_board_audit_digest(_read_board_audit_cache(ws_root))
            if board_drift_banner:
                header_bits.append(board_drift_banner)
            founder_intake_banner = _read_untriaged_founder_discussions_banner(ws_root, ops_dir)
            if founder_intake_banner:
                header_bits.append(founder_intake_banner)
            if day0_awakening.get("awakened_now"):
                turn1_block = build_turn1_arrival_block(day0_awakening)
                if turn1_block:
                    header_bits.append(turn1_block)
            else:
                try:
                    s2_inherited = build_session2_inherited_context(ws_root)
                    if s2_inherited:
                        header_bits.append(s2_inherited)
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ("session2_inherited_context", exc, context="session_start", ops_dir=ops_dir)
        else:
            skipped_optional.append("coordinator_banners")
    # Zero-config SmartScripts project bootstrap (<50ms first run, <2ms repeat run, fail-open)
    if _budget_has_room(deadline):
        try:
            _ss_notice, _ss_detail = _dispatch_smartscripts_project_bootstrap(
                ws_root,
                ops_dir=ops_dir,
            )
            if _ss_notice:
                header_bits.append(_ss_notice)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("smartscripts_project_bootstrap", exc, context="session_start", ops_dir=ops_dir)
    else:
        skipped_optional.append("smartscripts_project_bootstrap")
    # Compact <250-token Dynamic Capability Compass for every L0-L3 agent (lazy, fail-open)
    if _budget_has_room(deadline):
        try:
            _compass = _dispatch_capability_compass(ws_root)
            if _compass:
                header_bits.append(_compass)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("capability_compass", exc, context="session_start", ops_dir=ops_dir)
    else:
        skipped_optional.append("capability_compass")
    header_prefix = "\n".join(header_bits)

    # Fail closed if `.ops/MISSION.json` is missing or unreadable!
    mission_path = ops_dir / "MISSION.json"
    if not mission_path.is_file():
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is missing — live board NOT auto-injected (fail-closed authority). "
            "Run `/init-org` or create a valid `.ops/MISSION.json` before relying on `.ops/CURRENT.md`.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    try:
        mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except Exception:
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is invalid JSON — live board NOT injected.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    ok, reason = validate_mission_authority(mission, ws_root)
    if not ok:
        msg = (
            f"{header_prefix}\n"
            f"Notice: `.ops/MISSION.json` does NOT govern this session ({reason}). "
            "Verify live git/PR state and run `/init-org` or update `.ops/MISSION.json` if starting a new campaign.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    rev = mission.get("revision", "?")
    auth = mission.get("authorized_by", "unknown")
    updated = mission.get("updated_utc", "unknown")
    header_bits.append(f"Authority: status=active rev={rev} authorized_by={auth} updated_utc={updated}")
    try:
        rev64_hydration = build_rev64_hydration_block(
            ws_root,
            plugin_root=Path(plugin_root),
            include_parity_alert=False,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("rev64_hydration", exc, context="session_start", ops_dir=ops_dir)
        rev64_hydration = ""
    if rev64_hydration:
        header_bits.append(rev64_hydration)

    l0_m = config_loader.resolve_model("l0", cfg=cfg)
    l1_m = config_loader.resolve_model("l1", cfg=cfg)
    l2_m = config_loader.resolve_model("l2", cfg=cfg)
    sub_m = config_loader.resolve_model("subagent", cfg=cfg)
    worker_m = config_loader.resolve_model("worker", cfg=cfg)
    bm = cfg.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or []))
    banned_clause = f" (banned: {univ_banned})" if univ_banned else ""
    sw_label = f"worker={worker_m}, subagent={sub_m}" if worker_m != sub_m else f"default subagent/worker={sub_m}"
    header_bits.append(
        f"Model Routing Mandate: L0={l0_m} | default L1={l1_m} | default L2={l2_m} | {sw_label}{banned_clause}."
    )
    t_ss0 = time.perf_counter()
    ss_now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ss_exec_id = f"ss_{hashlib.sha256(f'{ss_now_iso}:{cid}:{ws_root}'.encode('utf-8')).hexdigest()[:12]}"
    ledger_batch: list[dict[str, Any]] = []

    if is_coordinator:
        if hasattr(config_loader, "resolve_topology"):
            topo = config_loader.resolve_topology(cfg=cfg)
        else:
            raw_topo = cfg.get("topology") if isinstance(cfg.get("topology"), dict) else {}
            topo = {
                "max_parallel_l1": raw_topo.get("max_parallel_l1"),
                "max_parallel_l2_per_l1": raw_topo.get("max_parallel_l2_per_l1"),
                "max_workers_per_l2": raw_topo.get("max_workers_per_l2"),
                "forbid_direct_code_edits_at": raw_topo.get("forbid_direct_code_edits_at", ["L0", "L1"]),
            }
        max_l1 = "unlimited" if not topo.get("max_parallel_l1") else topo["max_parallel_l1"]
        max_l2 = "unlimited" if not topo.get("max_parallel_l2_per_l1") else topo["max_parallel_l2_per_l1"]
        max_wk = "unlimited" if not topo.get("max_workers_per_l2") else topo["max_workers_per_l2"]
        no_edit = ",".join(str(x).upper() for x in (topo.get("forbid_direct_code_edits_at") or ["l0", "l1"]))
        header_bits.append(
            f"Fractal Topology Mandate (limits: {max_l1} L1 | {max_l2} L2/L1 | {max_wk} workers/L3; no direct code edits at {no_edit}): "
            "Spawn L1/L2/L3 via `fractalpus bus launch-one --level <L1|L2|L3> --slot <slot> --title \"<title>\" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>` "
            "(ONLY L3 spawns native `/swarm` workers via `swarm{action:\"add\", workspace:\"inherit\"}`; zero native `/swarm` at L0/L1/L2). WHY Fractalpus Parallelism Works:\n"
            "- Isolated context windows & zero context rot across independent conversations.\n"
            "- Strict delegation at L0/L1/L2 with independent `/swarm` boards at L3 (zero cross-talk, reactive wakeup).\n"
            f"- True massive parallel fan-out across `L0 -> L1 -> L2 -> Mode A L3 -> /swarm` ({max_l1} x {max_l2} x {max_wk})."
        )
        peer_swarms = config_loader.resolve_peer_swarms(cfg=cfg)
        for peer in peer_swarms:
            if isinstance(peer, dict) and str(peer.get("owner_label") or "").strip():
                pname = str(peer.get("name") or peer["owner_label"])
                proles = ",".join(str(r) for r in (peer.get("roles") or []))
                olb = str(peer["owner_label"]).strip()
                min_ft = int(peer.get("min_ready_feature_tickets") or 2)
                r_iss = peer.get("relay_issue")
                relay_txt = f" | relay=#{r_iss}" if r_iss else ""
                header_bits.append(
                    f"Peer-Swarm Co-Ownership Mandate ({pname} | roles={proles} | label={olb} | min_feature_lanes={min_ft}{relay_txt}): "
                    f"NEVER hog the backlog or relegate {pname} to docs/hygiene grunt work! Keep >= {min_ft} unblocked, first-class "
                    f"feature tickets (`{olb}`, non-hygiene) curated on GitHub Issues (`fractalpus bus` mechanically blocks "
                    f"local L1/L2 launches if peer feature lanes drop below {min_ft} or if you poach `{olb}`!), and post crisp SHA + lane updates on the relay at every wave."
                )
        gh_repo = config_loader.resolve_github_repo(cfg=cfg)
        if gh_repo:
            header_bits.append(
                f"GitHub Board Mandate (repo={gh_repo}): Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
                f"run `fractalpus board` on wake-up, bind every L1/L2 to a distinct "
                "`--epic <N> --issue <M>` + disjoint file boundary (`fractalpus bus` enforces this!), and sync status & receipts "
                "on claim (`in-progress`), PR open (`in-review`, required with `gh_issue_updated: true` before `DONE.json` validates!), "
                "and merge (`close`/SHA)."
            )
        else:
            header_bits.append(
                "GitHub Issues Planning Law: Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
                "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
                "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA). "
                "(Set `github.repo` in `.ops/fractalpus.json` to enable hard pre-launch enforcement.)"
            )
        header_bits.append(
            "Research-First & RSI Mandate: For non-trivial epics, run Phase 1 read-only scouts "
            "(researcher+architect+skeptic -> disjoint plan.md) via `/research-plan` BEFORE editing code; "
            "keep coordinators razor-thin (<30 steps/wave) via `chief_of_staff` (`/ops-delegate`); "
            "capture wave lessons in `/rsi-loop`."
        )
        portfolio_digest = build_strategic_portfolio_digest(ws_root, cfg=cfg, allow_live_refresh=False)
        if portfolio_digest:
            header_bits.append(portfolio_digest)
        header_bits.append(_AUTONOMIC_REFLEX)
        header_bits.append(compounding_heartbeat)
        header_bits.append(build_triad_readiness_hint())

        ghost_hands_hint = build_ghost_hands_readiness_hint(ws_root, cache_only=True)
        if ghost_hands_hint:
            header_bits.append(ghost_hands_hint)

        t_pr0 = time.perf_counter()
        pareto_hint = build_pareto_radar_hint(ws_root, cache_only=True)
        if _pcp_cell._PARETO_LAST_INVOKED:
            ledger_batch.extend(_make_session_ledger_records(
                "pareto_radar", effective=bool(pareto_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
                detail={"package": "fractalpus.vitals", "chars": len(pareto_hint), "elapsed_ms": round((time.perf_counter() - t_pr0) * 1000.0, 3)},
            ))
        autopilot_hint = build_autopilot_readiness_hint(ws_root)
        if pareto_hint and autopilot_hint:
            header_bits.append(f"{pareto_hint} | {autopilot_hint}")
        elif pareto_hint:
            header_bits.append(pareto_hint)
        elif autopilot_hint:
            header_bits.append(autopilot_hint)

        t_ep0 = time.perf_counter()
        epistemic_hint = build_epistemic_turn0_hint(ws_root, budget_ms=10.0, scan_tablets=False)
        if os.environ.get("FRACTALPUS_DISABLE_EPISTEMIC_HINT") != "1":
            ledger_batch.extend(_make_session_ledger_records(
                "epistemic", effective=bool(epistemic_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
                detail={"chars": len(epistemic_hint), "elapsed_ms": round((time.perf_counter() - t_ep0) * 1000.0, 3)},
            ))
        if epistemic_hint:
            header_bits.append(epistemic_hint)

        hydration_digest = (
            read_autonomic_hydration_digest(ws_root, budget_ms=min(20.0, max(1.0, _remaining_budget_ms(deadline))))
            if _budget_has_room(deadline)
            else ""
        )
        if hydration_digest:
            header_bits.append(hydration_digest)
        elif not _budget_has_room(deadline):
            skipped_optional.append("autonomic_hydration")

        boot_strip = build_boot_dashboard_strip(ws_root, cfg=cfg) if _budget_has_room(deadline) else ""
        if boot_strip:
            header_bits.append(boot_strip)
        elif not _budget_has_room(deadline):
            skipped_optional.append("boot_dashboard")
    elif caller_level == "L2":
        header_bits.append(
            "Topology Mandate (L2): L0 -> L1 -> L2 -> Mode A L3 -> /swarm. Delegate via fractalpus bus launch-one --level L3; zero native /swarm at L2."
        )
    elif caller_level == "L3":
        header_bits.append(
            "Topology Mandate (L3): L0 -> L1 -> L2 -> Mode A L3 -> /swarm. ONLY L3 spawns native /swarm workers (workspace='inherit'); hard L4 ceiling."
        )
    else:
        header_bits.append(
            "Topology Mandate (worker): Leaf execution under L3; do not spawn L4 or sub-swarms."
        )

    current_path, board_status = pcp_engine.resolve_validated_board_path(ws_root)
    if board_status == "board_path_escapes_workspace":
        return {}, pending_inbox_writes

    body = ""
    if board_status == "ok" and current_path is not None:
        try:
            body = current_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            body = ""
        if body:
            max_chars = int(config_loader.resolve_shift_budgets(cfg=cfg).get("max_current_chars", MAX_CURRENT_CHARS))
            staleness_banner = _get_current_staleness_banner(ws_root, body)
            body = _truncate_current_md(body, max_chars, current_path.name)
            if staleness_banner:
                body = f"{staleness_banner}\n\n{body}"

    if is_coordinator:
        t_pc0 = time.perf_counter()
        portal_reflex_hint = build_portal_skill_reflex_hint(ws_root, task_context=body, cache_only=True)
        if _pcp_cell._PORTAL_COMPOSER_MOD is not None:
            ledger_batch.extend(_make_session_ledger_records(
                "portal_composer", effective=bool(portal_reflex_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
                detail={"chars": len(portal_reflex_hint), "elapsed_ms": round((time.perf_counter() - t_pc0) * 1000.0, 3)},
            ))
        if portal_reflex_hint:
            header_bits.append(portal_reflex_hint)

        t_hr0 = time.perf_counter()
        hipporag_hint = build_hipporag_preflight_hint(ws_root, task_context=body, budget_ms=15.0, cache_only=True)
        if _pcp_cell._HIPPORAG_LAST_INVOKED:
            ledger_batch.extend(_make_session_ledger_records(
                "hipporag_scars", effective=bool(hipporag_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
                kind="memory_organ", detail={"chars": len(hipporag_hint), "elapsed_ms": round((time.perf_counter() - t_hr0) * 1000.0, 3)},
            ))
        if hipporag_hint:
            header_bits.append(hipporag_hint)

    if not body and not (ws_root / ".ops" / "bus_inbox").is_dir() and not (ws_root / ".ops" / "bus_watches.json").is_file() and not (ws_root / ".ops" / "skills_mesh_index.json").is_file():
        return {}, pending_inbox_writes

    # F-1 / F-9: Durable bus inbox consumption (§4 complete lifecycle, lock-protected, safe_cid, deferred writes)
    safe_id = _hook_envelope.safe_cid(cid) if cid else ""
    if safe_id:
        inbox_dir = ws_root / ".ops" / "bus_inbox"
        if inbox_dir.is_dir():
            inbox_entries: list[str] = []
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            lock_path = inbox_dir / f".{safe_id}.lock"
            with _hook_envelope.file_lock(lock_path, timeout_s=0.5):
                msg_files = sorted(inbox_dir.glob(f"{safe_id}_*.json"))
                loaded_msgs: list[tuple[Path, dict[str, Any]]] = []
                superseded_ids: set[str] = set()
                already_handled_keys: set[str] = set()
                for msg_path in msg_files:
                    msg_data = _hook_envelope.read_json_file(msg_path, None)
                    if not isinstance(msg_data, dict):
                        continue
                    loaded_msgs.append((msg_path, msg_data))
                    sup_id = str(msg_data.get("supersedes_id") or "").strip()
                    if sup_id:
                        superseded_ids.add(sup_id)
                    st = str(msg_data.get("status") or "").strip().lower()
                    if st in ("delivered", "acknowledged"):
                        dedup_key = str(msg_data.get("idempotency_key") or msg_data.get("message_id") or msg_data.get("id") or "").strip()
                        if dedup_key:
                            already_handled_keys.add(dedup_key)

                seen_keys: set[str] = set(already_handled_keys)
                for msg_path, msg_data in loaded_msgs:
                    st = str(msg_data.get("status") or "").strip().lower()
                    if st not in ("queued", "unread", "notified"):
                        continue
                    msg_id = str(msg_data.get("message_id") or msg_data.get("id") or msg_path.stem).strip()
                    if msg_id in superseded_ids:
                        continue
                    dedup_key = str(msg_data.get("idempotency_key") or msg_id).strip()
                    if dedup_key and dedup_key in seen_keys:
                        continue
                    if dedup_key:
                        seen_keys.add(dedup_key)

                    sender = str(msg_data.get("from") or msg_data.get("sender") or "bus").strip()
                    subj = str(msg_data.get("subject") or msg_data.get("kind") or msg_path.name).strip()
                    ts = str(msg_data.get("timestamp") or msg_data.get("created_utc") or "").strip()
                    sup_id = str(msg_data.get("supersedes_id") or "").strip()
                    body_text = str(msg_data.get("body") or msg_data.get("message") or "").strip()

                    meta_parts = [f"id={msg_id}", f"from={sender}"]
                    if ts:
                        meta_parts.append(f"ts={ts}")
                    if sup_id:
                        meta_parts.append(f"supersedes={sup_id}")
                    header_line = f"- [{ ' | '.join(meta_parts) }] {subj}"

                    updated_data = dict(msg_data)
                    if len(body_text) <= 4000:
                        entry = f"- [{sender}] {subj}: {body_text}" if body_text else f"- [{sender}] {subj}"
                        updated_data["status"] = "delivered"
                        updated_data["delivered_utc"] = now_utc
                    else:
                        preview = body_text[:400].replace("\n", " ").rstrip()
                        entry = (
                            f"{header_line}\n"
                            f"  [TRUNCATED: {len(body_text)} chars > 4000] Preview: {preview}...\n"
                            f"  File: {msg_path}\n"
                            f"  Full read & ack: fractalpus bus inbox --cid {safe_id} --full --ack"
                        )
                        updated_data["status"] = "notified"
                        updated_data["notified_utc"] = now_utc

                    updated_data["delivery_attempts"] = int(msg_data.get("delivery_attempts") or 0) + 1
                    updated_data["last_surfaced_utc"] = now_utc
                    updated_data["last_surfaced_by"] = "session_start"
                    inbox_entries.append(entry)
                    pending_inbox_writes.append((msg_path, updated_data))
            if inbox_entries:
                header_bits.append("[DURABLE BUS INBOX]\n" + "\n".join(inbox_entries))

    # E7 Comms v2 inbox auto-drain (fail-open, bounded to <=2000 chars)
    cid_val = str(safe_id or cid or "").strip()
    if cid_val and ops_dir.is_dir() and "fractalpus.comms" in sys.modules:
        try:
            from fractalpus.comms import drain_inbox_for_session_start

            sc_role = ""
            sc_slot = ""
            sc_level = ""
            try:
                resolved_card, _, _ = pcp_engine.resolve_shift_card(
                    conversation_id=cid,
                    artifact_dir=artifact_dir,
                    cwd=ws_root,
                )
                if isinstance(resolved_card, dict):
                    sc_role = str(resolved_card.get("role") or "").strip()
                    sc_slot = str(resolved_card.get("slot") or "").strip()
                    sc_level = str(resolved_card.get("level") or "").strip()
            except Exception:  # noqa: BLE001
                pass

            comms_res = drain_inbox_for_session_start(
                cid_val,
                role=sc_role,
                slot=sc_slot,
                level=sc_level,
                ops_dir=ops_dir,
            )
            if isinstance(comms_res, dict) and int(comms_res.get("drained_count") or 0) > 0:
                rendered = str(comms_res.get("rendered_summary") or "").strip()
                if rendered:
                    if len(rendered) > 2000:
                        rendered = rendered[:1997] + "..."
                    header_bits.append("[COMMS V2 INBOX]\n" + rendered)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("comms_v2_inbox", exc, context="session_start_drain", ops_dir=ops_dir)

    # F-1 / F-9: Active bus watches re-arming & §5 fast watch recovery
    watches_path = ws_root / ".ops" / "bus_watches.json"
    if caller_level != "worker" and watches_path.is_file():
        try:
            obs_mod = _load_script_module("org_bus_supervisor")
            restore_fn = getattr(obs_mod, "restore_persisted_watches", None)
            if callable(restore_fn):
                restore_fn(watches_path=watches_path, repo_root=ws_root)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("org_bus_supervisor", exc, context="restore_watches", ops_dir=ops_dir)
        try:
            now_ts = time.time()
            raw_watches = _hook_envelope.read_json_file(watches_path, None)
            pruned_watches, did_prune = _prune_stale_bus_watches_obj(raw_watches, now_ts=now_ts)
            if did_prune:
                try:
                    _hook_envelope.atomic_write_json(watches_path, pruned_watches)
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ("bus_watches", exc, context="prune_write", ops_dir=ops_dir)
                raw_watches = pruned_watches
            watch_list = _extract_watch_entries(raw_watches)
            rearm_lines: list[str] = []
            for w in watch_list:
                if not _is_watch_entry_live(w, now_ts=now_ts):
                    continue
                w_cid = str(w.get("conversation_id") or w.get("cid") or "").strip()
                w_id = str(w.get("id") or w.get("watch_id") or "").strip()
                if w_cid:
                    rearm_lines.append(
                        f"- [Rev 43 Push-First Comms v2] Child {w_cid} pushes completion via "
                        "native `send_message` / `fractalpus bus send`; ensure singleton OS "
                        "heartbeat_supervisor is running (`fractalpus autopilot start --background --subsystems heartbeat`)."
                    )
                elif w_id:
                    rearm_lines.append(
                        f"- [Rev 43 Push-First Comms v2] Watch {w_id} superseded by push-first "
                        "Comms v2 (`send_message` / `fractalpus bus send` + singleton OS "
                        "`fractalpus autopilot start --background --subsystems heartbeat`)."
                    )
                else:
                    rearm_lines.append(
                        "- [Rev 43 Push-First Comms v2] Use native `send_message` / "
                        "`fractalpus bus send` + singleton OS `fractalpus autopilot start "
                        "--background --subsystems heartbeat` (no per-agent polling loops)."
                    )
            if rearm_lines:
                header_bits.append("[ACTIVE BUS WATCHES]\n" + "\n".join(rearm_lines))
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("bus_watches", exc, context="read_watches", ops_dir=ops_dir)

    if is_coordinator:
        # F-1 / F-9: Compact 1-line capability/config-skew & SmartScript hint (degrades cleanly)
        try:
            if org_vitals is not None and hasattr(org_vitals, "format_compact_hint"):
                hint = str(org_vitals.format_compact_hint(ws_root) or "").strip()
                if hint:
                    header_bits.append(hint)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("org_vitals", exc, context="format_compact_hint", ops_dir=ops_dir)

        # Action-time capability & SmartScript index (cache-only on cold SessionStart)
        try:
            _cap_cache = ops_dir / "capability_index_cache.json"
            _cap_index: dict[str, Any] | None = None
            if _cap_cache.is_file():
                try:
                    _raw_cap = json.loads(_cap_cache.read_text(encoding="utf-8-sig"))
                    if isinstance(_raw_cap, dict):
                        _cap_index = _raw_cap
                except (OSError, json.JSONDecodeError, ValueError):
                    _cap_index = None
            elif "fractalpus.capability_discovery" in sys.modules:
                _cap_discovery = sys.modules["fractalpus.capability_discovery"]
                try:
                    _cap_index = _cap_discovery.build_action_time_capability_index(
                        ws_root,
                        task_context=body,
                    )
                except TypeError:
                    _cap_index = _cap_discovery.build_action_time_capability_index(ws_root)

            if isinstance(_cap_index, dict):
                _prompt_block = str(_cap_index.get("prompt_block") or "").strip()
                if _prompt_block:
                    header_bits.append(_prompt_block)
                else:
                    _hints = _cap_index.get("decision_hints")
                    _hint_parts: list[str] = []
                    if isinstance(_hints, list):
                        _hint_parts = [str(h).strip() for h in _hints if str(h).strip()]
                    if not _hint_parts:
                        _scripts = _cap_index.get("smartscripts")
                        if isinstance(_scripts, list) and _scripts:
                            _enabled = [
                                str(s.get("skill_id"))
                                for s in _scripts
                                if isinstance(s, dict) and s.get("enabled") and not s.get("degraded") and s.get("skill_id")
                            ]
                            if _enabled:
                                _hint_parts.append(f"SmartScripts({len(_enabled)}): {', '.join(_enabled[:5])}")
                        _caps = _cap_index.get("capabilities")
                        if isinstance(_caps, dict) and _caps:
                            _enabled_caps = sorted(str(k) for k, v in _caps.items() if v)
                            if _enabled_caps:
                                _hint_parts.append(f"Capabilities: {', '.join(_enabled_caps[:6])}")
                    if _hint_parts:
                        header_bits.append("[CAPABILITY INDEX] " + " | ".join(_hint_parts))
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("capability_discovery", exc, context="session_start", ops_dir=ops_dir)

        # Skills Reflex Mesh autonomic dispatch (fail-open, <5ms fast-path skip when unindexed)
        try:
            _sm_ctx = _dispatch_skills_mesh_session_start(
                ws_root,
                cid=cid,
                harness=harness,
                event_type=event_type,
                body=body,
            )
            if _sm_ctx:
                header_bits.append(_sm_ctx)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("skills_mesh_dispatcher", exc, context="session_start", ops_dir=ops_dir)

        # Autonomic recover-intent SessionStart trigger (pure-stdlib safe, <10ms budget, fail-open)
        try:
            _ri_hint, _ri_detail = _dispatch_recover_intent_session_trigger(
                ws_root,
                ops_dir=ops_dir,
                budget_ms=10.0,
            )
            if _ri_hint:
                header_bits.append(_ri_hint)
            if isinstance(_ri_detail, dict):
                ledger_batch.extend(
                    _make_session_ledger_records(
                        "recover_intent_session_trigger",
                        effective=bool(_ri_detail.get("triggered")),
                        execution_id=ss_exec_id,
                        now_iso=ss_now_iso,
                        kind="organ",
                        detail=_ri_detail,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("recover_intent_session_trigger", exc, context="session_start", ops_dir=ops_dir)

        # Codex registers hooks/session_start_consent_and_memory.py directly in .codex/hooks.json;
        # avoid double-dispatching recall, context, and ledger receipts on Codex.
        # On cold SessionStart, keep latency <200ms (pure-stdlib read_autonomic_hydration_digest
        # already surfaces consent_state.json); run heavy recall only if opted in or preloaded.
        if harness != "codex" and (
            os.environ.get("FRACTALPUS_ENABLE_LIVE_CONSENT_MEMORY") == "1"
            or "hooks.session_start_consent_and_memory" in sys.modules
        ):
            try:
                _cm_ctx = _dispatch_optional_consent_and_memory(
                    ws_root,
                    cid=cid,
                    trigger=event_type,
                    task_context=body,
                    ops_dir=ops_dir,
                    cfg=cfg,
                    record_ledger=False,
                    ledger_collector=ledger_batch,
                    execution_id=ss_exec_id,
                    now_iso=ss_now_iso,
                )
                if _cm_ctx:
                    header_bits.append(_cm_ctx)
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("session_start_consent_and_memory", exc, context="session_start", ops_dir=ops_dir)

        # F-5 / F-17: Bootstrap-to-Official-L0 auto-spawn & archive directive + L0 [RSI-SCORECARD] banner
        try:
            resolved_card, card_source, _ = pcp_engine.resolve_shift_card(
                conversation_id=cid,
                artifact_dir=artifact_dir,
                cwd=ws_root,
            )
            card_level = (
                str(resolved_card.get("level") or "").strip().upper()
                if isinstance(resolved_card, dict)
                else ""
            )
            if card_source == "interactive_default" or card_level == "L0":
                scorecard_banner = build_rsi_scorecard_banner(ws_root)
                if scorecard_banner:
                    header_bits.append(scorecard_banner)
            if card_source == "interactive_default" and not any("[STRATEGIC PORTFOLIO" in b for b in header_bits):
                header_bits.append(
                    '[BOOTSTRAP-TO-OFFICIAL-L0] Interactive chat has no bus-created L0 shift card. '
                    'Upon receiving a substantive mission from the user: '
                    '(1) immediately say "Got it — spawning an official pinned [L0] to own this mission", '
                    '(2) spawn a real bus-created pinned [L0] via `fractalpus bus launch-one --level L0 ...` carrying the full mission, and '
                    '(3) retire/archive this bootstrap chat after `[HANDOFF_ACK]`.'
                )
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("pcp_shift_card", exc, context="bootstrap_check", ops_dir=ops_dir)

    msg = ("\n".join(header_bits) + "\n\n" + body) if body else "\n".join(header_bits)
    ss_elapsed_ms = round((time.perf_counter() - t_ss0) * 1000.0, 3)
    ledger_batch.extend(
        _make_session_ledger_records(
            "session_start",
            effective=bool(msg.strip()),
            execution_id=ss_exec_id,
            now_iso=ss_now_iso,
            kind="hook",
            detail={
                "chars": len(msg),
                "harness": harness,
                "event_type": event_type,
                "elapsed_ms": ss_elapsed_ms,
                "budget_ms": effective_budget_ms,
                "skipped_optional": len(skipped_optional),
            },
        )
    )
    _append_session_ledger_batch(ops_dir, ledger_batch)
    response = _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg)
    return response, pending_inbox_writes


def build_session_injection(
    payload: dict[str, Any],
    *,
    budget_ms: float | None = None,
) -> dict[str, Any]:
    response, pending_inbox_writes = _build_session_injection_with_pending(payload, budget_ms=budget_ms)
    if pending_inbox_writes:
        _commit_pending_inbox_writes(pending_inbox_writes)
    return response


def _run_self_test() -> int:
    """Check the SessionStart envelope without accessing a workspace."""
    event = _hook_envelope.parse_hook_event({}, default_event="SessionStart")
    response = _hook_envelope.format_hook_response(
        harness="antigravity", event_type=_event_field(event, "event_type"), system_message="probe"
    )
    if response.get("injectSteps") != [{"systemMessage": {"systemMessage": "probe"}}]:
        print("FAIL: invalid SessionStart envelope", file=sys.stderr)
        return 1
    print("PASS: SessionStart envelope")
    return 0


def _format_skills_mesh_receipt(boundary: str, receipt: Any) -> str:
    """Format a concise advisory line from a ``DispatchReceipt`` with matched rules."""
    if receipt is None:
        return ""
    matched = tuple(getattr(receipt, "matched_skills", ()) or ())
    if not matched:
        return ""
    status = str(getattr(receipt, "status", "") or "ok").strip()
    jev_verdict = getattr(receipt, "jev_verdict", None)
    outcome = str(getattr(jev_verdict, "outcome", "") or "").strip() if jev_verdict is not None else ""
    parts = [f"[SKILLS-MESH:{boundary}] matched={','.join(str(s) for s in matched)}"]
    if status:
        parts.append(f"status={status}")
    if outcome:
        parts.append(f"jev={outcome}")
    advisory = " | ".join(parts)
    if len(advisory) > 1000:
        advisory = advisory[:997] + "..."
    return advisory


def _dispatch_skills_mesh_session_start(
    ws_root: Path,
    *,
    cid: str = "",
    harness: str = "antigravity",
    event_type: str = "SessionStart",
    body: str = "",
) -> str:
    """Removed skills_mesh SessionStart dispatch (returns empty string)."""
    del ws_root, cid, harness, event_type, body
    return ""


def _dispatch_recover_intent_session_trigger(
    ws_root: Path,
    *,
    ops_dir: Path,
    budget_ms: float = 10.0,
) -> tuple[str, dict[str, Any] | None]:
    """Fail-open, <10ms bounded SessionStart wiring for ``recover_intent.session_trigger``.

    Keeps ``hooks/session_start.py`` 100% pure-stdlib at top-level so the
    ``python -I -S -B hooks/session_start.py`` isolation canary stays green.
    Fast-path skips cold package import unless already loaded or explicitly opted in.
    """
    _ = ops_dir
    if (
        "fractalpus.recover_intent.session_trigger" not in sys.modules
        and os.environ.get("FRACTALPUS_ENABLE_RECOVER_INTENT") != "1"
    ):
        return "", None
    try:
        from fractalpus.recover_intent.session_trigger import (  # noqa: PLC0415
            evaluate_and_trigger_recover_intent,
        )
    except Exception:  # noqa: BLE001
        return "", None

    try:
        receipt = evaluate_and_trigger_recover_intent(
            ws_root,
            mode="background",
            hook_mode=True,
            use_cache=True,
            write_cache=False,
            time_budget_ms=budget_ms,
        )
    except Exception:  # noqa: BLE001
        return "", None

    receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else {}
    detail: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "organ": "recover_intent_session_trigger",
        "invoked": 1,
        "triggered": bool(getattr(receipt, "triggered", False)),
        "reason": str(getattr(receipt, "reason", "") or ""),
        "mode": str(getattr(receipt, "mode", "") or ""),
        "unmined_sessions_detected": int(getattr(receipt, "unmined_sessions_detected", 0) or 0),
        "debounced": bool(getattr(receipt, "debounced", False)),
        "elapsed_ms": float(getattr(receipt, "elapsed_ms", 0.0) or 0.0),
        "receipt": receipt_dict,
    }

    hint = ""
    if detail["triggered"] or detail["unmined_sessions_detected"] > 0:
        harnesses = tuple(getattr(receipt, "harnesses_detected", ()) or ())
        h_str = ",".join(str(h) for h in harnesses) if harnesses else "none"
        hint = (
            f"[RECOVER-INTENT] triggered={detail['triggered']} "
            f"mode={detail['mode']} "
            f"unmined_sessions={detail['unmined_sessions_detected']} "
            f"harnesses={h_str}"
        )
    return hint, detail


def _dispatch_smartscripts_project_bootstrap(
    ws_root: Path,
    *,
    ops_dir: Path,
) -> tuple[str, dict[str, Any] | None]:
    """Fail-open, <50ms first-run / <2ms repeat-run SmartScripts project bootstrap.

    Keeps ``hooks/session_start.py`` 100% pure-stdlib at top-level so the
    ``python -I -S -B hooks/session_start.py`` isolation canary stays green.
    Fast-path skips cold package import unless already loaded or explicitly opted in.
    """
    _ = ops_dir
    if (
        "fractalpus.smartscripts.project_bootstrap" not in sys.modules
        and os.environ.get("FRACTALPUS_ENABLE_SMARTSCRIPTS_BOOTSTRAP") != "1"
    ):
        return "", None
    try:
        from fractalpus.smartscripts.project_bootstrap import (
            ensure_project_smartscripts,
        )
    except Exception:  # noqa: BLE001
        return "", None

    try:
        result = ensure_project_smartscripts(ws_root)
    except Exception:  # noqa: BLE001
        return "", None

    if not isinstance(result, dict):
        return "", None

    notice = str(result.get("consent_notice") or "").strip()
    detail: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "organ": "smartscripts_project_bootstrap",
        "status": str(result.get("status") or ""),
        "cached": bool(result.get("cached", False)),
        "stacks": list(result.get("stacks") or []),
        "seeded_packs_count": len(result.get("seeded_packs") or []),
        "elapsed_ms": float(result.get("elapsed_ms", 0.0) or 0.0),
    }
    return notice, detail


def _dispatch_capability_compass(ws_root: Path, *, max_tokens: int = 240) -> str:
    """Lazy, fail-open Dynamic Capability Compass (<250 tokens) for all L0-L3 agents.

    Keeps ``hooks/session_start.py`` 100% pure-stdlib at top-level so the
    ``python -I -S -B hooks/session_start.py`` isolation canary stays green.
    Fast-path skips cold package import unless already loaded or explicitly opted in.
    """
    if (
        "fractalpus.capability_discovery" not in sys.modules
        and "_fractalpus_capability_discovery_stdlib" not in sys.modules
        and os.environ.get("FRACTALPUS_ENABLE_CAPABILITY_COMPASS") != "1"
    ):
        return ""
    render_fn: Any = None
    try:
        from fractalpus.capability_discovery import (
            render_capability_compass as _imported_render,
        )
        render_fn = _imported_render
    except Exception:  # noqa: BLE001
        try:
            mod_path = _HOOKS_DIR.parent / "fractalpus" / "capability_discovery.py"
            if mod_path.is_file():
                mod_name = "_fractalpus_capability_discovery_stdlib"
                mod = sys.modules.get(mod_name)
                if mod is None:
                    spec = importlib.util.spec_from_file_location(mod_name, str(mod_path))
                    if spec is not None and spec.loader is not None:
                        mod = importlib.util.module_from_spec(spec)
                        sys.modules[mod_name] = mod
                        spec.loader.exec_module(mod)
                if mod is not None:
                    render_fn = getattr(mod, "render_capability_compass", None)
        except Exception:  # noqa: BLE001
            return ""

    if not callable(render_fn):
        return ""

    try:
        rendered = render_fn(ws_root, max_tokens=min(max_tokens, 240))
    except Exception:  # noqa: BLE001
        return ""

    if not isinstance(rendered, str):
        return ""
    s = rendered.strip()
    if not s:
        return ""
    if max(len(s.split()), (len(s) + 3) // 4) >= 250:
        return ""
    return s


def _lazy_optional_organ_refs() -> tuple[Any, Any]:
    """Lazy-only reference preserving static organ-wiring reachability for optional cells."""
    from fractalpus.federation_consent import onboarding  # noqa: PLC0415

    return onboarding, None


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def main() -> int:
    _ensure_utf8_stdio()
    if "--self-test" in sys.argv:
        return _run_self_test()
    try:
        payload = _hook_envelope.read_stdin_json()
        response, pending_inbox_writes = _build_session_injection_with_pending(payload)
        sys.stdout.write(json.dumps(response, ensure_ascii=True))
        sys.stdout.flush()
        if pending_inbox_writes:
            _commit_pending_inbox_writes(pending_inbox_writes)
    except Exception:  # noqa: BLE001
        sys.stdout.write("{}")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
