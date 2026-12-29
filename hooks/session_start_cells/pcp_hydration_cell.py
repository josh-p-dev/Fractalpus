"""PCP/Rev64 hydration, shift capsule, backlog, scars, epistemic, and portfolio helpers.

Pure Python 3.10+ stdlib only. Zero top-level ``fractalpus.*`` imports.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"

def _load_sibling_cell(cell_name: str):
    pkg = sys.modules.get("hooks.session_start_cells")
    if pkg is None:
        init_path = Path(__file__).resolve().parent / "__init__.py"
        spec = importlib.util.spec_from_file_location("hooks.session_start_cells", str(init_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load {cell_name}")
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["hooks.session_start_cells"] = pkg
        spec.loader.exec_module(pkg)
    return pkg.load_cell(cell_name)


_parity_cell = _load_sibling_cell("parity_alert_cell")
_inbox_cell = _load_sibling_cell("inbox_drain_cell")
read_cached_parity_alert = _parity_cell.read_cached_parity_alert
_hook_envelope = _inbox_cell._hook_envelope
_record_degraded_organ = _inbox_cell._record_degraded_organ
_load_script_module = _inbox_cell._load_script_module
config_loader = _inbox_cell.config_loader

MAX_CURRENT_CHARS = 4096
_BASELINE_COMMENT_RE = re.compile(r"<!--\s*fractalpus:baseline=([0-9a-fA-F]{7,40})\s*-->")
_BASELINE_MAIN_RE = re.compile(r"\bmain\s*@\s*([0-9a-fA-F]{7,40})\b")
_GUARDRAILS_HEADER_RE = re.compile(
    r"(?im)^#{1,6}\s+.*(?:guardrail|invariant|hard\s+lock|safety\s+rail).*$"
)


def parse_current_baseline_sha(body: str) -> str | None:
    """Parse baseline commit SHA from `CURRENT.md` (`<!-- fractalpus:baseline=<sha> -->` or `main @ <sha>`)."""
    m = _BASELINE_COMMENT_RE.search(body)
    if m:
        return m.group(1)
    m = _BASELINE_MAIN_RE.search(body)
    if m:
        return m.group(1)
    return None


def _resolve_git_dir(ws_root: Path) -> Path | None:
    """Resolve the `.git` directory for `ws_root` (supports normal repos and linked worktrees)."""
    dot_git = ws_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            raw = text[len("gitdir:") :].strip()
            git_dir = Path(raw)
            if not git_dir.is_absolute():
                git_dir = (ws_root / git_dir).resolve()
            return git_dir if git_dir.is_dir() else None
    return None


def _read_git_head_log(ws_root: Path) -> list[tuple[str, str]]:
    """Return `(sha, message)` entries from `.git/logs/HEAD` in oldest-to-newest order (pure Python)."""
    git_dir = _resolve_git_dir(ws_root)
    if git_dir is None:
        return []
    candidates = [git_dir / "logs" / "HEAD"]
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            common_dir = (git_dir / rel).resolve() if rel else None
            if common_dir is not None:
                candidates.append(common_dir / "logs" / "HEAD")
        except OSError:
            pass
    log_path = next((p for p in candidates if p.is_file()), None)
    if log_path is None:
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[tuple[str, str]] = []
    for line in lines:
        if "\t" not in line:
            continue
        meta, msg = line.split("\t", 1)
        parts = meta.split()
        if len(parts) < 2:
            continue
        new_sha = parts[1]
        if not new_sha or set(new_sha) == {"0"}:
            continue
        # Strip leading reflog prefix like "commit: " / "commit (initial): "
        if ": " in msg:
            msg = msg.split(": ", 1)[1]
        entries.append((new_sha, msg.strip()))
    return entries


def _get_current_staleness_banner(ws_root: Path, body: str) -> str:
    """Return a staleness banner when `CURRENT.md`'s baseline SHA lags `HEAD`, else empty string.

    Uses pure-Python `.git/logs/HEAD` parsing (zero subprocess/network imports).
    """
    baseline = parse_current_baseline_sha(body)
    if not baseline:
        return ""
    baseline_lc = baseline.lower()
    entries = _read_git_head_log(ws_root)
    if not entries:
        return ""
    behind = 0
    found = False
    for sha, _msg in reversed(entries):
        if sha.lower().startswith(baseline_lc):
            found = True
            break
        behind += 1
    if not found or behind <= 0:
        return ""
    recent_lines = [f"{sha[:7]} {msg}" for sha, msg in reversed(entries[-5:])]
    banner = f"[STALE: {behind} commits behind HEAD]"
    if recent_lines:
        banner = f"{banner}\n" + "\n".join(recent_lines)
    return banner


def _split_guardrails_section(body: str) -> tuple[str, str]:
    """Split bottom guardrails section (if present) from the main `CURRENT.md` body."""
    matches = list(_GUARDRAILS_HEADER_RE.finditer(body))
    if not matches:
        return body, ""
    last = matches[-1]
    return body[: last.start()].rstrip(), body[last.start() :].strip()


def _truncate_at_boundary(text: str, limit: int) -> str:
    """Truncate `text` to at most `limit` chars on a section or newline boundary (never mid-word)."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    window = text[:limit]
    # Prefer cutting at a markdown section boundary (`\n#` or `\n##`).
    section_idx = max(window.rfind("\n## "), window.rfind("\n# "))
    if section_idx > 0:
        return window[:section_idx].rstrip()
    # Next prefer a newline boundary.
    nl_idx = window.rfind("\n")
    if nl_idx > 0:
        return window[:nl_idx].rstrip()
    # Single-line fallback: cut on whitespace so we never slice mid-word.
    ws_idx = window.rfind(" ")
    if ws_idx > 0:
        return window[:ws_idx].rstrip()
    return window.rstrip()


def _truncate_current_md(body: str, max_chars: int, filename: str) -> str:
    """Truncate `CURRENT.md` cleanly at newline/section boundaries while preserving bottom guardrails."""
    if len(body) <= max_chars:
        return body
    marker = f"\n...[truncated at {max_chars} chars; read `{filename}` directly]"
    main_part, guardrails = _split_guardrails_section(body)
    if guardrails:
        # Reserve space for the preserved guardrails section + marker.
        reserved = len(marker) + len(guardrails) + 2
        if reserved < max_chars:
            head_budget = max_chars - reserved
            head = _truncate_at_boundary(main_part, head_budget)
            return f"{head}{marker}\n\n{guardrails}"
        # Guardrails alone are large: truncate main minimally and keep as much of guardrails as fits.
        guardrails_budget = max(0, max_chars - len(marker))
        return f"{_truncate_at_boundary(guardrails, guardrails_budget)}{marker}"
    head = _truncate_at_boundary(body, max_chars)
    return f"{head}{marker}"
PORTFOLIO_CACHE_SCHEMA = "mega_epic_portfolio.v1"
BOARD_AUDIT_CACHE_SCHEMA = "board_audit_cache.v1"
BOARD_AUDIT_CACHE_STALE_SEC = 3600
PORTFOLIO_CACHE_REFRESH_SEC = 1800
PORTFOLIO_CACHE_STALE_SEC = 3600
PORTFOLIO_REFRESH_TIMEOUT_SEC = 2.5
PORTFOLIO_GH_LIMIT = 200
MAX_PORTFOLIO_DIGEST_CHARS = 1200
MATURITY_LADDER = (
    "PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> "
    "LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT"
)

_AUTONOMIC_REFLEX = (
    "Autonomic Fractalpus Reflex: (1) L0->L1->L2->L3->/swarm via `fractalpus bus` — zero native `/swarm` or direct code edits at L0/L1/L2 (ONLY L3 spawns `/swarm`); "
    "(2) offload ops/bookkeeping to `chief_of_staff`; (3) run `/research-plan` before non-trivial builds; "
    "(4) live-sync GitHub Issues (`fractalpus board`); (5) update docs in every code PR; "
    "(6) use compounding engines (symbol_guard, telemetry/graveyard, BudgetLedger, Ghost Hands, Fractalpus)."
)
_COMPOUNDING_HEARTBEAT = (
    "[COMPOUNDING ACTIVE] symbol_guard | dogfood_telemetry/graveyard scars | BudgetLedger | Ghost Hands visual-qa | Fractalpus Org OS"
)


def _read_board_audit_cache(ws_root: Path) -> dict[str, Any] | None:
    """Read `<ws_root>/.ops/board_audit_cache.json` using pure stdlib; return dict or None."""
    cache_path = Path(ws_root) / ".ops" / "board_audit_cache.json"
    try:
        if not cache_path.is_file():
            return None
        data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("board_audit_cache", exc, context="read_cache", ops_dir=Path(ws_root) / ".ops")
        return None
    return data if isinstance(data, dict) else None


def _parse_cache_epoch(cache: dict[str, Any]) -> float | None:
    """Parse epoch seconds from ``generated_at_epoch`` or ISO-8601 ``generated_at``."""
    raw_epoch = cache.get("generated_at_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    raw_iso = cache.get("generated_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        text = raw_iso.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _format_concise_age(age_sec: float) -> str:
    """Format an age in seconds concisely (``<1m``, ``12m``, ``2h``, ``3d``)."""
    if age_sec < 60:
        return "<1m"
    if age_sec < 3600:
        return f"{int(age_sec // 60)}m"
    if age_sec < 86400:
        return f"{int(age_sec // 3600)}h"
    return f"{int(age_sec // 86400)}d"


def format_board_audit_digest(
    cache: dict[str, Any] | None,
    *,
    now_epoch: float | None = None,
    stale_sec: float = BOARD_AUDIT_CACHE_STALE_SEC,
) -> str:
    """Format a concise single-line board drift banner from cached audit counts, or empty string."""
    if not isinstance(cache, dict):
        return ""
    try:
        stale_in_progress = int(cache.get("stale_in_progress") or 0)
        starved_mega_epics = int(cache.get("starved_mega_epics") or 0)
        total_findings = int(cache.get("total_findings") or 0)
    except (TypeError, ValueError):
        return ""
    if stale_in_progress <= 0 and starved_mega_epics <= 0 and total_findings <= 0:
        return ""
    base = (
        f"[BOARD DRIFT] stale_in_progress={stale_in_progress} "
        f"starved_mega_epics={starved_mega_epics} total={total_findings}"
    )
    gen_ts = _parse_cache_epoch(cache)
    if gen_ts is not None:
        now_ts = time.time() if now_epoch is None else float(now_epoch)
        age_sec = max(0.0, now_ts - gen_ts)
        age_txt = _format_concise_age(age_sec)
        stale_flag = " [STALE]" if age_sec > stale_sec else ""
        return f"{base} age={age_txt}{stale_flag} (run: python scripts/org_vitals.py --check-board)"
    return f"{base} (run: python scripts/org_vitals.py --check-board)"


def build_compounding_heartbeat() -> str:
    """Return compact single-line compounding heartbeat (<= 220 chars) naming all 5 engines."""
    return _COMPOUNDING_HEARTBEAT


def build_triad_readiness_hint() -> str:
    """Return 1-line cached 4-System Yin-Yang readiness hint (<0.2ms, zero network calls)."""
    has_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    if not has_key:
        try:
            has_key = (Path.home() / ".fractalpus" / "secrets.json").is_file()
        except OSError:
            has_key = False
    if has_key:
        return "Triad: Blood S0 | Jev S1 | DeepSeek V4.1-1214 S2 (ready)"
    return "Triad: Blood S0 | Jev S1 | DeepSeek V4.1-1214 S2 (set OPENROUTER_API_KEY to unlock $0.02/1M embedded S2)"


_AUTONOMIC_BOOTSTRAP_MOD: Any = None


def _load_autonomic_bootstrap() -> Any:
    """Load `fractalpus.ghost_hands.autonomic_bootstrap` without mutating `sys.path`."""
    global _AUTONOMIC_BOOTSTRAP_MOD
    if _AUTONOMIC_BOOTSTRAP_MOD is not None:
        return _AUTONOMIC_BOOTSTRAP_MOD

    existing_pkg = sys.modules.get("fractalpus.ghost_hands.autonomic_bootstrap")
    if existing_pkg is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing_pkg
        return existing_pkg

    mod_name = "_gh4_autonomic_bootstrap"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing
        return existing

    mod_path = _HOOKS_DIR.parent / "fractalpus" / "ghost_hands" / "autonomic_bootstrap.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _AUTONOMIC_BOOTSTRAP_MOD = mod
                return mod
        except Exception:  # noqa: BLE001
            pass

    try:
        from fractalpus.ghost_hands import autonomic_bootstrap as _mod

        _AUTONOMIC_BOOTSTRAP_MOD = _mod
        return _mod
    except Exception:  # noqa: BLE001
        return None


def _format_ghost_hands_probe_badge(
    data: dict[str, Any],
    *,
    max_age_s: float = 30.0,
) -> str:
    """Format a compact Ghost Hands status badge from a cached probe dict (pure stdlib)."""
    if data.get("schema_version") == "ghost_hands_probe.v1":
        authority = data.get("authority") or {}
        if isinstance(authority, dict) and authority.get("kill_switch_engaged") is True:
            return "[GHOST HANDS PAUSED] Kill-switch engaged (.ops/ghost_hands_kill_switch)"
        if data.get("ready") is False:
            return ""
        epoch: float | None = None
        raw_epoch = data.get("probed_epoch")
        if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
            epoch = float(raw_epoch)
        else:
            raw_utc = data.get("probed_utc")
            if isinstance(raw_utc, str) and raw_utc.strip():
                text = raw_utc.strip()
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                try:
                    dt = datetime.fromisoformat(text)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    epoch = dt.timestamp()
                except ValueError:
                    return ""
        if epoch is not None:
            age = time.time() - epoch
            if age < -5.0 or age > max_age_s:
                return ""
        desktop = data.get("desktop") if isinstance(data.get("desktop"), dict) else {}
        browser = data.get("browser") if isinstance(data.get("browser"), dict) else {}
        raw_tiers = desktop.get("tiers")
        tiers = set(raw_tiers) if isinstance(raw_tiers, (list, tuple, set)) else set()
        platform = str(desktop.get("platform") or "")
        desktop_live = bool(
            desktop.get("native_backend_available")
            or desktop.get("cul_cli_available")
            or desktop.get("culd_available")
        )
        caps: list[str] = []
        if desktop_live:
            if "isolated_hdesk" in tiers and platform == "win32":
                caps.append("Desktop(HDESK+UIA)")
            else:
                caps.append("Desktop")
            if "watchable_os_desktop" in tiers:
                caps.append("Watchable PiP")
        if browser.get("browser_available") or browser.get("cdp_live"):
            caps.append("Browser(CDP)" if browser.get("cdp_live") else "Browser")
        if not caps:
            return ""
        return f"[GHOST HANDS LIVE: {' + '.join(caps)}]"[:220]

    if data.get("ready") is False:
        return ""
    return str(data.get("hint") or data.get("banner") or "").strip()[:220]


def build_ghost_hands_readiness_hint(ws_root: Path | None, *, cache_only: bool = False) -> str:
    """Return compact Ghost Hands readiness hint (<15ms, cached, no socket probe) or empty string."""
    if ws_root is None:
        return ""
    if cache_only and "fractalpus.ghost_hands.autonomic_bootstrap" not in sys.modules:
        ops_dir = Path(ws_root) / ".ops"
        if (ops_dir / "ghost_hands_kill_switch").exists():
            return "[GHOST HANDS PAUSED] Kill-switch engaged (.ops/ghost_hands_kill_switch)"
        data = _read_json_stdlib(ops_dir / "ghost_hands_probe.json")
        if isinstance(data, dict):
            return _format_ghost_hands_probe_badge(data)
        return ""
    mod = _load_autonomic_bootstrap()
    if mod is None:
        return ""
    try:
        res = mod.format_ghost_hands_hint(ws_root, use_cache=True, probe_cdp_socket=False)
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("ghost_hands_bootstrap", exc, context="readiness_hint", ops_dir=Path(ws_root) / ".ops")
        return ""
    return str(res or "").strip()


_PORTAL_COMPOSER_MOD: Any = None


def _load_portal_composer() -> Any:
    """Lazy-load `fractalpus.portal_composer` without mutating `sys.path`."""
    global _PORTAL_COMPOSER_MOD
    if _PORTAL_COMPOSER_MOD is not None:
        return _PORTAL_COMPOSER_MOD

    existing_pkg = sys.modules.get("fractalpus.portal_composer")
    if existing_pkg is not None:
        _PORTAL_COMPOSER_MOD = existing_pkg
        return existing_pkg

    mod_name = "_fractalpus_portal_composer"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _PORTAL_COMPOSER_MOD = existing
        return existing

    mod_path = _HOOKS_DIR.parent / "fractalpus" / "portal_composer.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _PORTAL_COMPOSER_MOD = mod
                return mod
        except Exception:  # noqa: BLE001
            pass

    try:
        from fractalpus import portal_composer as _mod

        _PORTAL_COMPOSER_MOD = _mod
        return _mod
    except Exception:  # noqa: BLE001
        return None


def build_portal_skill_reflex_hint(
    ws_root: Path | None,
    task_context: str = "",
    *,
    cache_only: bool = False,
) -> str:
    """Return a concise 1-line `[PORTAL-REFLEX]` hint (<15ms, zero network/subprocess) or `""`."""
    if ws_root is None:
        return ""
    if cache_only and "fractalpus.portal_composer" not in sys.modules:
        data = _read_json_stdlib(Path(ws_root) / ".ops" / "portal_reflex_cache.json")
        if isinstance(data, dict):
            hint = str(data.get("hint") or data.get("banner") or "").strip()
            if hint:
                return hint[:220]
        return ""
    mod = _load_portal_composer()
    if mod is None:
        return ""
    fn = getattr(mod, "select_autonomic_skill_reflexes", None)
    if not callable(fn):
        return ""
    try:
        capsule = fn(
            repo_root=ws_root,
            task_context=task_context,
            evaluator=None,
            max_skills=2,
            max_combos=1,
            max_chars=240,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("portal_composer", exc, context="skill_reflex", ops_dir=Path(ws_root) / ".ops")
        return ""
    skills = getattr(capsule, "active_skills", ()) or ()
    if not skills:
        return ""
    skill_ids = ",".join(str(getattr(s, "skill_id", "")).strip() for s in skills[:2] if getattr(s, "skill_id", ""))
    if not skill_ids:
        return ""
    reason = " ".join(str(getattr(skills[0], "trigger_reason", "") or "").split())
    line = f"[PORTAL-REFLEX] {skill_ids}: {reason}" if reason else f"[PORTAL-REFLEX] {skill_ids}"
    return line[:220]


_HIPPORAG_SCAR_FILES = (
    "graveyard_scars_index.json",
    "graveyard.jsonl",
    "causal_memory.jsonl",
    "causal_graveyard.json",
    "blackboard_g1.json",
)
_PARETO_RECEIPT_FILES = (
    "routing_ledger.jsonl",
    "tier_outcomes.jsonl",
    "role_outcomes.jsonl",
    "jev_receipts.jsonl",
    "budget_ledger.db",
)


_HIPPORAG_LAST_INVOKED = False
_PARETO_LAST_INVOKED = False


def build_hipporag_preflight_hint(
    ws_root: Path | None,
    *,
    task_context: str = "",
    max_chars: int = 450,
    budget_ms: float = 150.0,
    cache_only: bool = False,
) -> str:
    """Return compact bounded HippoRAG-2 PPR pre-flight scar/clue block (<200ms, zero subprocess)."""
    global _HIPPORAG_LAST_INVOKED
    _HIPPORAG_LAST_INVOKED = False
    if ws_root is None or max_chars <= 0 or budget_ms <= 0.0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""
    if cache_only and "fractalpus.rsi.consult" not in sys.modules:
        data = _read_json_stdlib(ops_dir / "hipporag_scars_cache.json")
        if isinstance(data, dict):
            hint = str(data.get("hint") or data.get("banner") or "").strip()
            if hint:
                return hint[:max_chars]
        return ""
    has_any = any((ops_dir / name).is_file() for name in _HIPPORAG_SCAR_FILES) or (
        ops_dir / "research" / "prior_art_pyramid.jsonl"
    ).is_file()
    if not has_any:
        return ""
    try:
        from fractalpus.rsi.consult import consult_context

        _HIPPORAG_LAST_INVOKED = True
        res = consult_context(
            repo_root=ws_root,
            ops_dir=ops_dir,
            slot="session_start",
            brief_text=str(task_context or "")[:1000],
            max_chars=max_chars,
            budget_ms=min(float(budget_ms), 180.0),
            use_cache=True,
            include_scars=True,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("hipporag_scars", exc, context="session_start_preflight", ops_dir=ops_dir)
        return ""

    if not isinstance(res, dict):
        return ""
    sections = res.get("sections")
    scars_text = str(sections.get("scars") or "").strip() if isinstance(sections, dict) else ""
    if not scars_text:
        return ""
    # Strip markdown heading if present and wrap under compact [HIPPORAG-2 SCARS] tag
    lines = [ln.strip() for ln in scars_text.splitlines() if ln.strip() and not ln.strip().startswith("###")]
    if not lines:
        return ""
    block = "[HIPPORAG-2 SCARS]\n" + "\n".join(lines)
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 3)].rstrip() + "..."
    return block


def build_pareto_radar_hint(
    ws_root: Path | None,
    *,
    budget_ms: float = 50.0,
    cache_only: bool = False,
) -> str:
    """Return compact 1-line `[PARETO-RADAR]` summary when telemetry receipts exist (<50ms, zero subprocess)."""
    global _PARETO_LAST_INVOKED
    _PARETO_LAST_INVOKED = False
    if ws_root is None or budget_ms <= 0.0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""
    if cache_only and "fractalpus.vitals.pareto_radar" not in sys.modules:
        data = _read_json_stdlib(ops_dir / "pareto_radar_cache.json")
        if isinstance(data, dict):
            hint = str(data.get("hint") or data.get("banner") or "").strip()
            if hint:
                return hint[:220]
        return ""
    has_receipts = any((ops_dir / name).is_file() for name in _PARETO_RECEIPT_FILES) or (
        ops_dir / "specialization" / "role_outcomes.jsonl"
    ).is_file()
    if not has_receipts:
        return ""
    try:
        from fractalpus.vitals.pareto_radar import CANONICAL_GEARS, compute_pareto_radar

        _PARETO_LAST_INVOKED = True
        report = compute_pareto_radar(repo_root=ws_root, ops_dir=ops_dir)
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("pareto_radar", exc, context="session_start_vitals", ops_dir=ops_dir)
        return ""
    if not isinstance(report, dict) or report.get("cold_start"):
        return ""

    parts: list[str] = []
    per_gear = report.get("per_gear")
    if isinstance(per_gear, dict):
        frontier = [
            g
            for g in CANONICAL_GEARS
            if isinstance(per_gear.get(g), dict) and per_gear[g].get("pareto_frontier")
        ]
        if frontier:
            parts.append(f"frontier={','.join(frontier)}")
    routing = report.get("routing_summary")
    if isinstance(routing, dict):
        dec = int(routing.get("total_decisions") or 0)
        if dec > 0:
            parts.append(f"routing={dec}")
    jev = report.get("jev_telemetry")
    if isinstance(jev, dict):
        calls = int(jev.get("call_count") or 0)
        if calls > 0:
            j_cost = float(jev.get("total_cost_usd") or 0.0)
            parts.append(f"jev={calls}(${j_cost:.4f})")
    budget = report.get("budget_summary")
    if isinstance(budget, dict):
        spent = float(budget.get("total_spent_usd") or 0.0)
        if spent > 0.0 or int(budget.get("committed_reservations") or 0) > 0:
            parts.append(f"spent=${spent:.4f}")
    if not parts:
        return ""
    line = "[PARETO-RADAR] " + " | ".join(parts)
    return line[:220]


_ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES = 16 * 1024
_RSI_SCORECARD_CACHE_MAX_FILE_BYTES = 32 * 1024


def _read_arrival_tablets_cache(
    ops_dir: Path,
    *,
    max_bytes: int = 4096,
    max_chars: int = 480,
) -> list[str] | None:
    """Read cached C5 Arrival Tablets alerts from ``.ops/arrival_tablets_cache.json`` (<2ms, pure stdlib).

    Returns ``None`` when cache is missing, oversized, or malformed (so callers may
    fall back to bounded live scan), or a list of bounded alert lines (possibly empty
    when all cached tablets are CONFIRMED).
    """
    cache_path = ops_dir / "arrival_tablets_cache.json"
    if not cache_path.is_file():
        return None
    try:
        if cache_path.stat().st_size > _ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES:
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    has_recognized_schema = any(k in raw for k in ("diffs", "alerts", "lines", "banner"))
    if not has_recognized_schema:
        return None

    lines: list[str] = []
    diffs = raw.get("diffs")
    if isinstance(diffs, list):
        for diff in diffs:
            if not isinstance(diff, dict):
                continue
            verdict = str(diff.get("verdict") or "").strip()
            if not verdict or verdict == "CONFIRMED":
                continue
            tid = str(diff.get("tablet_id") or "unknown").strip()
            assumption = " ".join(str(diff.get("falsifies_assumption") or "").split())
            lines.append(f"[EPISTEMIC-TABLET] {tid} ({verdict}): {assumption}"[:200])

    if not lines:
        for key in ("alerts", "lines"):
            items = raw.get(key)
            if isinstance(items, list):
                for item in items:
                    text = " ".join(str(item or "").split())
                    if text:
                        lines.append(text[:200])
                if lines:
                    break

    if not lines:
        banner = raw.get("banner")
        if isinstance(banner, str) and banner.strip():
            lines.append(" ".join(banner.split())[:max_chars])

    bounded: list[str] = []
    used_chars = 0
    used_bytes = 0
    for line in lines:
        sep_chars = 1 if bounded else 0
        line_bytes = len(line.encode("utf-8"))
        if used_chars + sep_chars + len(line) > max_chars:
            rem = max_chars - used_chars - sep_chars
            if rem > 16:
                clipped = line[: rem - 3].rstrip() + "..."
                if used_bytes + sep_chars + len(clipped.encode("utf-8")) <= max_bytes:
                    bounded.append(clipped)
            break
        if used_bytes + sep_chars + line_bytes > max_bytes:
            break
        bounded.append(line)
        used_chars += sep_chars + len(line)
        used_bytes += sep_chars + line_bytes
    return bounded


def write_arrival_tablets_cache(
    ws_root: Path | str,
    report: Any = None,
) -> Path:
    """Atomically write ``.ops/arrival_tablets_cache.json`` from a tablet report or live run."""
    root = Path(ws_root)
    cache_path = root / ".ops" / "arrival_tablets_cache.json"
    if report is None:
        from fractalpus.epistemic.arrival_tablets import run_arrival_tablets

        report = run_arrival_tablets(root)
    if hasattr(report, "to_dict") and callable(report.to_dict):
        payload = report.to_dict()
    elif isinstance(report, dict):
        payload = dict(report)
    else:
        payload = {"alerts": [str(report)]}
    _hook_envelope.atomic_write_json(cache_path, payload)
    return cache_path


def _fmt_scorecard_pct(val: Any) -> str:
    if isinstance(val, bool) or val is None:
        return "n/a"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "n/a"
    if num != num:  # NaN
        return "n/a"
    return f"{round(num * 100.0)}%"


def _fmt_scorecard_min(val: Any) -> str:
    if isinstance(val, bool) or val is None:
        return "n/a"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "n/a"
    if num != num:
        return "n/a"
    if num.is_integer():
        return f"{int(num)}m"
    return f"{num:.1f}m"


def build_rsi_scorecard_banner(
    ws_root: Path | None,
    *,
    max_chars: int = 320,
) -> str:
    """Read ``.ops/rsi/latest_wave_scorecard.json`` (<2ms, pure stdlib) and format <=320-char banner."""
    if ws_root is None or max_chars <= 0:
        return ""
    sc_path = Path(ws_root) / ".ops" / "rsi" / "latest_wave_scorecard.json"
    if not sc_path.is_file():
        return ""
    try:
        if sc_path.stat().st_size > _RSI_SCORECARD_CACHE_MAX_FILE_BYTES:
            return ""
        data = json.loads(sc_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""

    wave_id = str(data.get("wave_id") or "wave").strip() or "wave"
    pass1 = _fmt_scorecard_pct(data.get("pass1_astra_pass_rate"))
    merge_p50 = _fmt_scorecard_min(data.get("median_pr_open_to_merge_min"))
    organ_eff = _fmt_scorecard_pct(data.get("organ_effective_ratio"))
    raw_live = data.get("live_effective_organs_count")
    live_n = int(raw_live) if isinstance(raw_live, int) and not isinstance(raw_live, bool) else 0
    upgrade_lag = _fmt_scorecard_min(data.get("host_self_upgrade_lag_min"))
    raw_fp = data.get("autonomous_reap_false_positive_count")
    false_reaps = int(raw_fp) if isinstance(raw_fp, int) and not isinstance(raw_fp, bool) else 0
    zero_share = _fmt_scorecard_pct(data.get("zero_dollar_smartscript_share"))

    base = (
        f"[RSI-SCORECARD {wave_id}] "
        f"pass1_astra={pass1} | "
        f"pr_merge_p50={merge_p50} | "
        f"organ_eff={organ_eff}({live_n} live) | "
        f"upgrade_lag={upgrade_lag} | "
        f"false_reaps={false_reaps} | "
        f"$0_share={zero_share}"
    )
    autophagy = data.get("autophagy_due")
    if isinstance(autophagy, list):
        names = [str(x).strip() for x in autophagy if str(x).strip()]
        if names:
            suffix = f" | autophagy_due=[{','.join(names[:4])}]"
            if len(base) + len(suffix) <= max_chars:
                base += suffix
    if len(base) > max_chars:
        if max_chars <= 3:
            return base[:max_chars]
        return base[: max_chars - 3].rstrip() + "..."
    return base


def build_epistemic_turn0_hint(
    ws_root: Path | None,
    *,
    budget_ms: float = 5.0,
    max_chars: int = 480,
    lane_context: dict[str, Any] | None = None,
    scan_tablets: bool = False,
) -> str:
    """Wait at most the hint budget for optional Turn-0 alerts.

    Cache-first: reads ``.ops/arrival_tablets_cache.json`` in <2ms via pure stdlib.
    Falls back to bounded live tablet scan only when cache is absent and budget allows.
    A slow optional reader must never hold up exit.
    """
    deadline = time.perf_counter() + budget_ms / 1000
    if ws_root is None or budget_ms <= 0.0 or max_chars <= 0:
        return ""
    if os.environ.get("FRACTALPUS_DISABLE_EPISTEMIC_HINT") == "1":
        return ""
    ops_dir = Path(ws_root) / ".ops"
    radar_path = ops_dir / "capability_radar.jsonl"
    cache_path = ops_dir / "arrival_tablets_cache.json"

    # Fast synchronous path: when arrival_tablets_cache.json exists (<=16KB) and radar is absent,
    # read and parse directly on the main thread (zero threading.Thread spawn) in <1ms.
    has_radar = radar_path.is_file()
    if not has_radar:
        try:
            cache_stat = cache_path.stat()
            cache_ok_size = cache_stat.st_size <= _ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES
        except OSError:
            cache_ok_size = False
        if cache_ok_size:
            cached_lines = _read_arrival_tablets_cache(ops_dir, max_bytes=4096, max_chars=max_chars)
            if cached_lines is not None:
                if not cached_lines:
                    return ""
                block = "\n".join(cached_lines)
                if len(block) > max_chars:
                    block = block[: max(0, max_chars - 3)].rstrip() + "..."
                return block
        if not scan_tablets:
            return ""

    hint = ""

    def collect() -> None:
        nonlocal hint
        try:
            hint = _collect_epistemic_hint(
                ops_dir, radar_path, lane_context, scan_tablets, deadline, max_chars
            )
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("epistemic_turn0_hint", exc, context="turn0_hint", ops_dir=ops_dir)

    # Reserve a millisecond for scheduling and returning to the hook.
    if time.perf_counter() >= deadline - 0.001:
        return ""
    worker = threading.Thread(target=collect, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return ""
    # Windows timed thread joins can round a 4ms wait up to a ~16ms tick.
    # Python's high-resolution sleep keeps these brief checks sub-millisecond.
    while worker.is_alive():
        remaining = deadline - time.perf_counter() - 0.001
        if remaining <= 0:
            return ""
        time.sleep(min(remaining, 0.00025))
    return hint if time.perf_counter() < deadline else ""


def _collect_epistemic_hint(
    ops_dir: Path,
    radar_path: Path,
    lane_context: dict[str, Any] | None,
    scan_tablets: bool,
    deadline: float,
    max_chars: int,
) -> str:
    lines: list[str] = []
    cached_lines = _read_arrival_tablets_cache(ops_dir, max_bytes=4096, max_chars=max_chars)
    if cached_lines is not None:
        lines.extend(cached_lines)
    elif scan_tablets and time.perf_counter() < deadline:
        ws_root = ops_dir.parent
        # 1. C5 Arrival Tablets — bounded fast fallback only when cache is absent.
        try:
            from fractalpus.epistemic.arrival_tablets import run_arrival_tablets
        except ImportError:
            run_arrival_tablets = None  # type: ignore[assignment]

        if callable(run_arrival_tablets):
            try:
                is_fractalpus_repo = (Path(ws_root) / "fractalpus" / "smartscripts").is_dir() or (
                    Path(ws_root) / "fractalpus" / "epistemic"
                ).is_dir()
                report = run_arrival_tablets(ws_root)
                if getattr(report, "checked", 0) > 0:
                    for diff in getattr(report, "diffs", ()):
                        verdict = str(getattr(diff, "verdict", ""))
                        if verdict and verdict != "CONFIRMED":
                            evidence = getattr(diff, "evidence", ()) or ()
                            if (
                                not is_fractalpus_repo
                                and verdict == "BLOCKED_P0"
                                and evidence
                                and all(
                                    "Cannot inspect source:" in str(e)
                                    and "No such file or directory" in str(e)
                                    for e in evidence
                                )
                            ):
                                continue
                            tid = str(getattr(diff, "tablet_id", "unknown"))
                            assumption = " ".join(str(getattr(diff, "falsifies_assumption", "")).split())
                            lines.append(f"[EPISTEMIC-TABLET] {tid} ({verdict}): {assumption}"[:200])
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("epistemic_arrival_tablets", exc, context="turn0_hint", ops_dir=ops_dir)

    if time.perf_counter() < deadline and radar_path.is_file():
        # Radar construction also reads the consequence ledger. Skip oversized
        # inputs before any parser can occupy the GIL past the deadline.
        for name in (
            "active_lane.json",
            "capability_radar.jsonl",
            "capability_radar_consequences.jsonl",
            "reopen_triggers.jsonl",
        ):
            try:
                if (ops_dir / name).stat().st_size > 16 * 1024:
                    return "\n".join(lines)[:max_chars]
            except FileNotFoundError:
                continue
        if time.perf_counter() >= deadline:
            return "\n".join(lines)[:max_chars]
        lane_data = lane_context
        if lane_data is None:
            lane_file = ops_dir / "active_lane.json"
            if lane_file.is_file():
                try:
                    raw_lane = json.loads(lane_file.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_lane, dict):
                        lane_data = raw_lane
                except Exception:  # noqa: BLE001
                    lane_data = None

        if isinstance(lane_data, dict):
            try:
                from fractalpus.epistemic.capability_radar import (
                    ActiveLaneContext,
                    CapabilityRadar,
                )
            except ImportError:
                CapabilityRadar = None  # type: ignore[assignment,misc]
                ActiveLaneContext = None  # type: ignore[assignment,misc]

            if CapabilityRadar is not None and ActiveLaneContext is not None:
                try:
                    reopen_registry = None
                    reopen_path = ops_dir / "reopen_triggers.jsonl"
                    if reopen_path.is_file():
                        try:
                            from fractalpus.epistemic.reopen_triggers import (
                                ReopenTriggerRegistry,
                            )

                            reopen_registry = ReopenTriggerRegistry(reopen_path)
                        except ImportError:
                            reopen_registry = None

                    radar = CapabilityRadar(radar_path)
                    lane = ActiveLaneContext(
                        lane_id=str(lane_data.get("lane_id") or "turn0"),
                        open_files=tuple(str(x) for x in (lane_data.get("open_files") or ())),
                        open_domains=tuple(str(x) for x in (lane_data.get("open_domains") or ())),
                        abstraction_tags=tuple(
                            str(x) for x in (lane_data.get("abstraction_tags") or ())
                        ),
                        open_decision_ids=tuple(
                            str(x) for x in (lane_data.get("open_decision_ids") or ())
                        ),
                        active_implementations=tuple(
                            str(x) for x in (lane_data.get("active_implementations") or ())
                        ),
                    )
                    pings, _ = radar.match_lane(lane, reopen_registry=reopen_registry)
                    for ping in pings[:3]:
                        one_line = " ".join(str(getattr(ping, "one_line_ping", "")).split())
                        if one_line:
                            lines.append(f"[EPISTEMIC-RADAR] {one_line}"[:220])
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ(
                        "epistemic_capability_radar", exc, context="turn0_hint", ops_dir=ops_dir
                    )

    if not lines:
        return ""
    block = "\n".join(lines)
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 3)].rstrip() + "..."
    return block


def build_autopilot_readiness_hint(ws_root: Path | None) -> str:
    """Read `.ops/autopilot_daemon.json` if present (<2ms, pure stdlib, fail-open)."""
    if ws_root is None:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    daemon_path = ops_dir / "autopilot_daemon.json"
    if not daemon_path.is_file():
        return ""
    try:
        raw = json.loads(daemon_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("autopilot_daemon", exc, context="read_status", ops_dir=ops_dir)
        return ""
    if not isinstance(raw, dict):
        return ""
    status = str(raw.get("status") or raw.get("state") or "ready").strip()
    tokens = [f"status={status}"]
    pid = raw.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        tokens.append(f"pid={pid}")
    mode = str(raw.get("mode") or raw.get("gear") or "").strip()
    if mode:
        tokens.append(f"mode={mode}")
    wave = str(raw.get("wave_id") or raw.get("wave") or "").strip()
    if wave:
        tokens.append(f"wave={wave}")
    line = "[AUTOPILOT] " + " ".join(tokens)
    return line[:140]

_CLOSED_BACKLOG_STATES: frozenset[str] = frozenset({
    "closed",
    "done",
    "resolved",
    "merged",
    "completed",
    "cancelled",
    "canceled",
    "retired",
})
_PRIORITY_RANK: dict[str, int] = {"p0": 0, "critical": 0, "p1": 1, "high": 1, "p2": 2, "medium": 2, "p3": 3, "low": 3}

_SCAR_RULE_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("rsi", "compiled_scar_rules.json"),
    ("compiled_scar_rules.json",),
)


def _clamp_line(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[:limit]
    return clean[: limit - 3].rstrip() + "..."


def _read_json_stdlib(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None


def read_latest_shift_capsule_hint(ws_root: Path, *, max_chars: int = 340) -> str:
    """Read newest valid `ShiftCapsuleV1` using pure stdlib (<2ms, fail-open)."""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir() or max_chars <= 0:
        return ""
    candidates: list[tuple[int, Path]] = []
    direct = ops_dir / "shift_capsule.json"
    try:
        if direct.is_file():
            candidates.append((direct.stat().st_mtime_ns, direct))
    except OSError:
        pass
    capsules_dir = ops_dir / "capsules"
    try:
        if capsules_dir.is_dir():
            with os.scandir(capsules_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        if entry.is_file():
                            candidates.append((entry.stat().st_mtime_ns, Path(entry.path)))
                    except OSError:
                        continue
    except OSError:
        pass
    if not candidates:
        return ""
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    capsule: dict[str, Any] | None = None
    for _mtime, path in candidates[:12]:
        data = _read_json_stdlib(path)
        if isinstance(data, dict) and data.get("schema_version") == "shift_capsule/v1":
            capsule = data
            break
    if capsule is None:
        return ""
    cid = str(capsule.get("capsule_id") or "")[:12]
    scope = str(capsule.get("scope_id") or "")
    wave = str(capsule.get("wave_id") or "")
    head = str(capsule.get("git_head_sha") or "")[:12]
    status = str(capsule.get("freshness_status") or "unknown")
    is_expired = status == "expired"
    expiry_raw = capsule.get("expiry_utc")
    if isinstance(expiry_raw, str) and expiry_raw.strip():
        try:
            exp_text = expiry_raw.strip()
            if exp_text.endswith("Z"):
                exp_text = exp_text[:-1] + "+00:00"
            exp_dt = datetime.fromisoformat(exp_text)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp_dt.astimezone(timezone.utc):
                status = "expired"
                is_expired = True
        except ValueError:
            pass
    stale_files = capsule.get("stale_files")
    stale_count = len(stale_files) if isinstance(stale_files, list) else 0
    lines = [
        f"[SHIFT CAPSULE] id={cid} scope={scope} wave={wave} head={head} status={status} stale={stale_count}"
    ]
    if is_expired:
        lines.append("- expired: invariants/receipts omitted until capsule refresh")
    else:
        invariants = capsule.get("invariants")
        if isinstance(invariants, list):
            for inv in invariants:
                if len(lines) >= 3:
                    break
                if isinstance(inv, dict) and not inv.get("stale") and str(inv.get("text") or "").strip():
                    lines.append(f"- inv: {_clamp_line(inv['text'], 96)}")
        if len(lines) < 3:
            receipts = capsule.get("verified_receipts")
            if isinstance(receipts, list):
                for rec in receipts:
                    if len(lines) >= 3:
                        break
                    if isinstance(rec, dict) and not rec.get("stale") and str(rec.get("cmd") or "").strip():
                        ec = rec.get("exit_code", "?")
                        lines.append(f"- rcpt[exit={ec}]: {_clamp_line(rec['cmd'], 76)}")
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = _clamp_line(lines[0], max_chars) if max_chars < 60 else out[: max_chars - 3].rstrip() + "..."
    return out


def read_integration_backlog_hint(
    ws_root: Path,
    *,
    max_items: int = 5,
    max_chars: int = 440,
) -> str:
    """Read top-5 open items from `.ops/integration_backlog.json` (pure stdlib, fail-open)."""
    if max_items <= 0 or max_chars <= 0:
        return ""
    path = Path(ws_root) / ".ops" / "integration_backlog.json"
    data = _read_json_stdlib(path)
    if data is None:
        return ""
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        raw_items = None
        for key in ("items", "obligations", "backlog", "open_items"):
            val = data.get(key)
            if isinstance(val, list):
                raw_items = val
                break
        if raw_items is None:
            return ""
    else:
        return ""

    open_items: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        if item.get("resolved") is True:
            continue
        st = str(item.get("status") or item.get("state") or "open").strip().lower()
        if st in _CLOSED_BACKLOG_STATES:
            continue
        prio_raw = str(item.get("priority") or "").strip().lower()
        rank = _PRIORITY_RANK.get(prio_raw, 3)
        open_items.append((rank, idx, item))

    if not open_items:
        return ""
    open_items.sort(key=lambda t: (t[0], t[1]))
    chosen = [t[2] for t in open_items[:max_items]]
    lines = [f"[INTEGRATION BACKLOG] open={len(open_items)} (top {len(chosen)}):"]
    for item in chosen:
        item_id = str(
            item.get("id")
            or item.get("obligation_id")
            or (f"#{item['issue']}" if item.get("issue") is not None else "item")
        ).strip()
        label = str(
            item.get("title")
            or item.get("summary")
            or item.get("obligation")
            or item.get("description")
            or ""
        ).strip()
        consumer = str(item.get("consumer") or item.get("target_consumer") or "").strip()
        suffix = f" -> {consumer}" if consumer else ""
        lines.append(f"- {item_id}: {_clamp_line(label, 58)}{_clamp_line(suffix, 24)}")
    out = "\n".join(lines)
    if len(out) > max_chars:
        kept: list[str] = [lines[0]]
        used = len(lines[0])
        for line in lines[1:]:
            if used + 1 + len(line) > max_chars:
                break
            kept.append(line)
            used += 1 + len(line)
        out = "\n".join(kept)[:max_chars]
    return out


def _read_tail_jsonl_lines(path: Path, max_bytes: int = 16384) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = chunk.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def read_active_compiled_scars_hint(
    ws_root: Path,
    *,
    max_scars: int = 3,
    max_chars: int = 380,
) -> str:
    """Read active compiled scars (fallback: graveyard index/tail) via pure stdlib."""
    if max_scars <= 0 or max_chars <= 0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""

    current_wave: int | None = None
    mission_data = _read_json_stdlib(ops_dir / "MISSION.json")
    if isinstance(mission_data, dict):
        aw = mission_data.get("active_wave")
        raw_wave = aw.get("wave") if isinstance(aw, dict) else mission_data.get("revision")
        if isinstance(raw_wave, int) and not isinstance(raw_wave, bool):
            current_wave = raw_wave
        elif isinstance(raw_wave, str):
            wm = re.search(r"(?:rev|wave)[_-]?(\d+)", raw_wave, re.IGNORECASE)
            if wm:
                current_wave = int(wm.group(1))
            elif raw_wave.strip().isdigit():
                current_wave = int(raw_wave.strip())

    entries: list[str] = []
    for parts in _SCAR_RULE_CANDIDATES:
        data = _read_json_stdlib(ops_dir.joinpath(*parts))
        raw_rules: list[Any] | None = None
        if isinstance(data, list):
            raw_rules = data
        elif isinstance(data, dict):
            for key in ("rules", "scars", "active_rules"):
                val = data.get(key)
                if isinstance(val, list):
                    raw_rules = val
                    break
        if not raw_rules:
            continue
        for rule in raw_rules:
            if len(entries) >= max_scars:
                break
            if not isinstance(rule, dict):
                continue
            if rule.get("enabled") is False or rule.get("active") is False or rule.get("expired") is True:
                continue
            st = str(rule.get("status") or "active").strip().lower()
            if st in ("expired", "disabled", "retired", "superseded"):
                continue
            created_w = rule.get("created_wave_index")
            ttl_w = rule.get("expires_after_waves")
            if (
                current_wave is not None
                and isinstance(created_w, int)
                and not isinstance(created_w, bool)
                and created_w > 0
                and isinstance(ttl_w, int)
                and not isinstance(ttl_w, bool)
                and ttl_w > 0
                and current_wave > created_w + ttl_w
            ):
                continue
            rid = str(rule.get("rule_id") or rule.get("id") or "scar").strip()
            sev = str(rule.get("severity") or "P1").strip().upper()
            text = str(rule.get("title") or rule.get("reason") or rule.get("pattern_or_ast_predicate") or "").strip()
            if text:
                entries.append(f"- [{sev} {rid[:28]}] {_clamp_line(text, 72)}")
        if entries:
            break

    if not entries:
        idx_data = _read_json_stdlib(ops_dir / "graveyard_scars_index.json")
        raw_idx = (
            idx_data
            if isinstance(idx_data, list)
            else (idx_data.get("scars") or idx_data.get("entries") if isinstance(idx_data, dict) else None)
        )
        if isinstance(raw_idx, list):
            for scar in raw_idx:
                if len(entries) >= max_scars:
                    break
                if not isinstance(scar, dict) or scar.get("expired") is True:
                    continue
                sid = str(scar.get("id") or scar.get("scar_id") or "graveyard").strip()
                text = str(scar.get("title") or scar.get("lesson") or scar.get("summary") or scar.get("symptom") or "").strip()
                if text:
                    entries.append(f"- [{sid[:28]}] {_clamp_line(text, 76)}")

    if not entries:
        grave_path = ops_dir / "graveyard.jsonl"
        if grave_path.is_file():
            for row in _read_tail_jsonl_lines(grave_path):
                if len(entries) >= max_scars:
                    break
                st = str(row.get("status") or "active").strip().lower()
                if st in ("resolved", "retired", "superseded", "expired"):
                    continue
                sid = str(row.get("id") or row.get("scar_id") or row.get("category") or "grave").strip()
                text = str(row.get("lesson") or row.get("title") or row.get("summary") or row.get("reason") or "").strip()
                if text:
                    entries.append(f"- [{sid[:28]}] {_clamp_line(text, 76)}")

    if not entries:
        return ""
    lines = ["[ACTIVE SCARS]", *entries]
    out = "\n".join(lines)
    if len(out) > max_chars:
        kept = [lines[0]]
        used = len(lines[0])
        for line in lines[1:]:
            if used + 1 + len(line) > max_chars:
                break
            kept.append(line)
            used += 1 + len(line)
        out = "\n".join(kept)[:max_chars]
    return out

def build_rev64_hydration_block(
    ws_root: Path,
    *,
    plugin_root: Path | None = None,
    max_chars: int = 1280,
    include_parity_alert: bool = False,
) -> str:
    """Assemble pure-stdlib `<10ms` Rev-64 SessionStart hydration (capsule + backlog + scars)."""
    blocks: list[str] = []
    if include_parity_alert:
        try:
            pa = read_cached_parity_alert(ws_root, plugin_root=plugin_root)
            if pa:
                blocks.append(pa)
        except Exception:  # noqa: BLE001
            pass
    for fn in (
        read_latest_shift_capsule_hint,
        read_integration_backlog_hint,
        read_active_compiled_scars_hint,
    ):
        try:
            part = fn(ws_root)
            if part:
                blocks.append(part)
        except Exception:  # noqa: BLE001
            pass
    if not blocks:
        return ""
    out = "\n".join(blocks)
    if len(out) <= max_chars:
        return out
    kept: list[str] = []
    used = 0
    for block in blocks:
        add = len(block) + (1 if kept else 0)
        if used + add <= max_chars:
            kept.append(block)
            used += add
        else:
            rem = max_chars - used - (1 if kept else 0)
            if rem > 40:
                kept.append(block[: rem - 3].rstrip() + "...")
            break
    return "\n".join(kept)

def _parse_portfolio_epoch(cache_data: dict[str, Any]) -> float | None:
    """Parse UTC epoch seconds from ISO-8601 `fetched_at` or numeric `fetched_at_epoch`."""
    raw_iso = cache_data.get("fetched_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        text = raw_iso.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    raw_epoch = cache_data.get("fetched_at_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    return None


def _normalize_labels(raw_labels: Any) -> list[str]:
    """Normalize labels from list[str] or list[{'name': str}] into lowercase strings."""
    if not isinstance(raw_labels, list):
        return []
    out: list[str] = []
    for entry in raw_labels:
        name: Any = None
        if isinstance(entry, str):
            name = entry
        elif isinstance(entry, dict):
            name = entry.get("name")
        if isinstance(name, str):
            cleaned = name.strip().lower()
            if cleaned:
                out.append(cleaned)
    return out


def _extract_maturity(item: dict[str, Any], labels: list[str]) -> str:
    """Extract maturity stage from explicit field or `maturity:*` label; default PROPOSED."""
    explicit = item.get("maturity")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()
    for lbl in labels:
        if lbl.startswith("maturity:"):
            stage = lbl.split(":", 1)[1].strip().upper()
            if stage:
                return stage
    return "PROPOSED"


def _normalize_mega_epic(raw: Any) -> dict[str, Any] | None:
    """Normalize a single Mega-Epic entry from cache or `gh issue list` output."""
    if not isinstance(raw, dict):
        return None
    number = raw.get("number")
    if type(number) is not int:
        return None
    title = raw.get("title")
    title_str = title.strip() if isinstance(title, str) else ""
    updated = raw.get("updatedAt")
    updated_str = updated.strip() if isinstance(updated, str) else ""
    labels = _normalize_labels(raw.get("labels"))
    maturity = _extract_maturity(raw, labels)
    entry: dict[str, Any] = {
        "number": number,
        "title": title_str,
        "updatedAt": updated_str,
        "labels": labels,
        "maturity": maturity,
    }
    ac = raw.get("active_children")
    if type(ac) is int:
        entry["active_children"] = ac
    return entry


def _is_mega_epic_starved(item: dict[str, Any]) -> bool:
    """An open Mega-Epic is starved iff active_children is explicitly int 0 or `status:starved`."""
    ac = item.get("active_children")
    if type(ac) is int and ac == 0:
        return True
    if "status:starved" in _normalize_labels(item.get("labels")):
        return True
    return False


def _read_portfolio_cache(cache_path: Path, gh_repo: str) -> dict[str, Any] | None:
    """Read `<ws_root>/.ops/mega_epics_cache.json` safely; return None if missing/corrupt/mismatched."""
    try:
        if not cache_path.is_file():
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    cache_repo = raw.get("repo")
    if isinstance(cache_repo, str) and cache_repo.strip():
        if cache_repo.strip().lower() != gh_repo.strip().lower():
            return None
    raw_epics = raw.get("mega_epics")
    if not isinstance(raw_epics, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in raw_epics:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    return {
        "schema": raw.get("schema") or PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": raw.get("fetched_at"),
        "fetched_at_epoch": raw.get("fetched_at_epoch"),
        "repo": gh_repo,
        "truncated": bool(raw.get("truncated")),
        "mega_epics": epics,
    }


def _write_portfolio_cache_atomic(cache_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write cache JSON via temp file in `.ops/` + `os.replace`."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_path.parent),
            prefix=".mega_epics_cache.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
        os.replace(tmp_path, str(cache_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _refresh_mega_epics_from_gh(
    gh_repo: str,
    *,
    timeout: float = PORTFOLIO_REFRESH_TIMEOUT_SEC,
) -> dict[str, Any] | None:
    """Bounded `gh issue list` refresh for open `type:mega-epic` issues; fails open to None."""
    args = [
        "issue", "list",
        "--repo", gh_repo,
        "--label", "type:mega-epic",
        "--state", "open",
        "--limit", str(PORTFOLIO_GH_LIMIT),
        "--json", "number,title,updatedAt,labels",
    ]
    try:
        gh_board = _load_script_module("gh_board")
        try:
            raw_stdout = gh_board.run_gh(args, timeout=timeout)
        except TypeError:
            raw_stdout = gh_board.run_gh(args)
    except Exception:  # noqa: BLE001
        return None
    try:
        parsed = json.loads(raw_stdout)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in parsed:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": now_iso,
        "repo": gh_repo,
        "truncated": len(parsed) >= PORTFOLIO_GH_LIMIT,
        "mega_epics": epics,
    }


def _format_portfolio_digest(
    epics: list[dict[str, Any]],
    *,
    cache_age_sec: float | None,
) -> str:
    """Format `[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]` digest strictly <= 1200 chars."""
    is_stale = cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_STALE_SEC
    starved_nums = [e["number"] for e in epics if _is_mega_epic_starved(e)]

    head_lines = ["[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]"]
    if is_stale:
        age_txt = f"{int(cache_age_sec // 60)}m" if cache_age_sec is not None else "unknown"
        head_lines.append(
            f"[STARVATION ALARM] PORTFOLIO_CACHE_STALE (age={age_txt}; refresh failed or offline)."
        )
    if starved_nums:
        nums_str = ", ".join(f"#{n}" for n in starved_nums[:12])
        head_lines.append(
            f"[STARVATION ALARM] Open Mega-Epic(s) starved (no active children or status:starved): {nums_str}"
        )

    tail_lines: list[str] = []
    if epics:
        tail_lines.append(f"Maturity Ladder: {MATURITY_LADDER}")

    body_lines: list[str] = []
    if not epics:
        body_lines.append("- (none open)")
    else:
        for idx, epic in enumerate(epics):
            num = epic["number"]
            title = epic.get("title") or "(untitled)"
            if len(title) > 72:
                title = title[:69].rstrip() + "..."
            mat = epic.get("maturity") or "PROPOSED"
            if _is_mega_epic_starved(epic):
                status = "STARVED"
            elif type(epic.get("active_children")) is int:
                status = f"active={epic['active_children']}"
            else:
                status = "open"
            candidate = f"- #{num} {title} [{mat}] ({status})"
            remaining = len(epics) - (idx + 1)
            overflow_note = f"- ...(+{remaining} more)" if remaining > 0 else ""
            # Check total length with head + body_lines + candidate + optional overflow + tail
            trial_lines = head_lines + body_lines + [candidate]
            if overflow_note:
                trial_lines.append(overflow_note)
            trial_lines.extend(tail_lines)
            if len("\n".join(trial_lines)) <= MAX_PORTFOLIO_DIGEST_CHARS:
                body_lines.append(candidate)
            else:
                more_cnt = len(epics) - idx
                body_lines.append(f"- ...(+{more_cnt} more)")
                break

    result = "\n".join(head_lines + body_lines + tail_lines)
    if len(result) > MAX_PORTFOLIO_DIGEST_CHARS:
        result = result[: MAX_PORTFOLIO_DIGEST_CHARS - 3].rstrip() + "..."
    return result


def build_strategic_portfolio_digest(
    ws_root: Path,
    cfg: dict[str, Any] | None = None,
    *,
    now_epoch: float | None = None,
    allow_live_refresh: bool = True,
) -> str:
    """Load/refresh `.ops/mega_epics_cache.json` and return portfolio digest ('' on external repos)."""
    if cfg is None:
        cfg = config_loader.load_config(ws_root)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    if not gh_repo:
        return ""

    cache_path = Path(ws_root) / ".ops" / "mega_epics_cache.json"
    now_ts = time.time() if now_epoch is None else float(now_epoch)

    cache_data = _read_portfolio_cache(cache_path, gh_repo)
    cache_age_sec: float | None = None
    if cache_data is not None:
        fetched_ts = _parse_portfolio_epoch(cache_data)
        if fetched_ts is not None:
            cache_age_sec = max(0.0, now_ts - fetched_ts)

    if allow_live_refresh and (
        cache_data is None or cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_REFRESH_SEC
    ):
        refreshed = _refresh_mega_epics_from_gh(gh_repo)
        if refreshed is not None:
            try:
                _write_portfolio_cache_atomic(cache_path, refreshed)
            except Exception:  # noqa: BLE001
                pass
            cache_data = refreshed
            cache_age_sec = 0.0

    if cache_data is None:
        return ""

    return _format_portfolio_digest(cache_data.get("mega_epics") or [], cache_age_sec=cache_age_sec)


def validate_mission_authority(mission: Any, workspace_root: Path) -> tuple[bool, str]:
    pcp_engine = _load_script_module("pcp_engine")
    return pcp_engine.validate_mission_authority(mission, workspace_root)


_ASTRA_DOCS_EXTS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif")
_ASTRA_TIMEOUT_SEC = 1.5


def _is_docs_only_path(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    if norm.startswith("docs/"):
        return True
    return norm.endswith(_ASTRA_DOCS_EXTS)


def _has_local_astra_pass1_receipt(ws_root: Path) -> bool:
    """Return True if a local astra_pass1 receipt artifact exists (offline, fast)."""
    candidates = [
        ws_root / ".ops",
        ws_root / ".ops" / "receipts",
        ws_root,
    ]
    for base in candidates:
        if not base.is_dir():
            continue
        try:
            for p in base.iterdir():
                name = p.name.lower()
                if p.is_file() and (
                    (
                        name.startswith("astra_pass1")
                        and name.endswith(".json")
                        and name != "astra_pass1_status.json"
                    )
                    or name == "sniper_audit.meta.json"
                ):
                    return True
        except OSError:
            continue
    done_path = ws_root / ".ops" / "DONE.json"
    if done_path.is_file():
        try:
            data = json.loads(done_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                for key in ("astra_pass1_receipt", "astra_pass1_verdict"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return True
                ap1 = data.get("astra_pass1")
                if isinstance(ap1, dict):
                    for key in ("verdict", "meta_path", "receipt", "status"):
                        val = ap1.get(key)
                        if isinstance(val, str) and val.strip():
                            return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _read_current_git_branch(ws_root: Path) -> str:
    """Read current branch name from `.git/HEAD` using pure Python (zero subprocess)."""
    git_dir = _resolve_git_dir(ws_root)
    if git_dir is None:
        return ""
    head_path = git_dir / "HEAD"
    try:
        raw = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if raw.startswith("ref: refs/heads/"):
        return raw[len("ref: refs/heads/") :].strip()
    return ""


def _read_cached_changed_files(ws_root: Path) -> list[str]:
    """Read cached changed files from `.ops/DONE.json` or `.ops/astra_pass1_status.json` (pure Python)."""
    for rel in ("DONE.json", "astra_pass1_status.json"):
        p = ws_root / ".ops" / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("files_changed")
        if not isinstance(raw, list):
            raw = data.get("changed_files")
        if isinstance(raw, list):
            files = [str(f).strip() for f in raw if isinstance(f, str) and f.strip()]
            if files:
                return files
    return []


def build_astra_pass1_banner(ws_root: Path) -> str:
    """Return a concise non-blocking 1-line Astra Pass-1 reminder if needed, else '' (zero subprocess)."""
    try:
        branch = _read_current_git_branch(ws_root)
        if not branch or branch in ("main", "master"):
            return ""
        changed = _read_cached_changed_files(ws_root)
        if not changed:
            return ""
        non_docs = [p for p in changed if not _is_docs_only_path(p)]
        if not non_docs:
            return ""
        if _has_local_astra_pass1_receipt(ws_root):
            return ""
        return (
            f"[ASTRA PASS-1 REMINDER] Branch `{branch}` has {len(non_docs)} non-docs file(s) ahead of main "
            "with no astra_pass1 receipt — run 1 Pass-1 audit before PR merge (cap: max_astra_audits_per_pr=1; no Round-2+ loops)."
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("astra_pass1_banner", exc, context="session_start", ops_dir=Path(ws_root) / ".ops")
        return ""
