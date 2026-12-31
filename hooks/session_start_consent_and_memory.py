"""Fail-closed SessionStart hook combining cone memory and federation onboarding.

This module is pure Python 3.10+ stdlib and safe to run under ``python -I``.
It dynamically imports optional Fractalpus pillars, performs a read-only check
for a Living MCP mount descriptor, and always emits valid JSON with exit code 0.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

_ENVELOPE_MOD: Any = None


def _get_envelope() -> Any:
    """Lazy-load sibling ``hooks/_hook_envelope.py`` without mutating ``sys.path``."""
    global _ENVELOPE_MOD
    if _ENVELOPE_MOD is not None:
        return _ENVELOPE_MOD
    env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    existing = sys.modules.get("hooks._hook_envelope")
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == env_path.resolve():
                _ENVELOPE_MOD = existing
                return existing
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location("hooks._hook_envelope", str(env_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {env_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks._hook_envelope"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("hooks._hook_envelope", None)
        raise
    _ENVELOPE_MOD = mod
    return mod

__all__ = [
    "DEFAULT_HOOK_BUDGET_MS",
    "DEFAULT_MAX_MEMORY_CHARS",
    "DEFAULT_TRIGGER",
    "MCP_DESCRIPTOR_REL_PATHS",
    "SCAR_SSOT_REL_PATH",
    "main",
    "run_session_start_hook",
]

DEFAULT_HOOK_BUDGET_MS = 800.0
DEFAULT_MAX_MEMORY_CHARS = 600
DEFAULT_TRIGGER = "SessionStart"
SCAR_SSOT_REL_PATH = ".ops/graveyard.jsonl"
MCP_DESCRIPTOR_REL_PATHS: tuple[str, ...] = (
    ".ops/living_mcp_descriptor.json",
    ".ops/mcp_server_descriptor.json",
    ".mcp.json",
)
_INACTIVE_SCAR_STATUSES: frozenset[str] = frozenset({
    "retired",
    "inactive",
    "archived",
    "superseded",
    "resolved",
})
_GRAVEYARD_SCARS_CACHE: dict[tuple[str, int, int], tuple[tuple[int, int], str, int]] = {}
_PENDING_NOTICE_CACHE: dict[str, tuple[tuple[tuple[int, int] | None, ...], str]] = {}


def _file_stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _resolve_hook_budget_ms(budget_ms: float | None = None) -> float:
    if budget_ms is not None:
        return _coerce_float(budget_ms, DEFAULT_HOOK_BUDGET_MS)
    import os

    raw = os.environ.get("FRACTALPUS_SESSION_START_BUDGET_MS", "").strip()
    if raw:
        return _coerce_float(raw, DEFAULT_HOOK_BUDGET_MS)
    return DEFAULT_HOOK_BUDGET_MS


def _has_budget(deadline: float, min_ms: float = 0.0) -> bool:
    return (deadline - time.monotonic()) * 1000.0 > min_ms


def _is_initialized_ops_dir(ops_dir: Path) -> bool:
    """Return True if ``ops_dir`` has initialized Fractalpus state (not an MCP-only dir)."""
    if not ops_dir.is_dir():
        return False
    return any(
        (ops_dir / name).is_file()
        for name in ("MISSION.json", "CURRENT.md", "fractalpus.json", "graveyard.jsonl", "capability_ledger.jsonl")
    )


def _log_degraded_organ(
    repo_root: str | Path,
    organ: str,
    exc: BaseException,
    context: str,
    *,
    force: bool = False,
) -> None:
    """Append a structured degraded-organ row to ``.ops/degraded_organs.jsonl`` (fail-open)."""
    try:
        ops_dir = Path(repo_root) / ".ops"
        if not ops_dir.is_dir():
            return
        if not force and not _is_initialized_ops_dir(ops_dir):
            return
        try:
            err_msg = str(_get_envelope().redact_secret_text(str(exc), max_len=240))
        except Exception:
            err_msg = str(exc)[:240]
        entry = {
            "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "organ": str(organ),
            "context": str(context),
            "error_type": type(exc).__name__,
            "error": err_msg,
        }
        with (ops_dir / "degraded_organs.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _read_active_graveyard_scars(
    repo_root: str | Path,
    *,
    max_chars: int = DEFAULT_MAX_MEMORY_CHARS,
    max_scars: int = 3,
) -> tuple[str, int]:
    """Read active scars strictly from canonical ``.ops/graveyard.jsonl`` (pure stdlib, stat-cached)."""
    try:
        scar_path = Path(repo_root) / SCAR_SSOT_REL_PATH
        sig = _file_stat_sig(scar_path)
        if sig is None:
            return "", 0
        cache_key = (str(scar_path), max_chars, max_scars)
        cached = _GRAVEYARD_SCARS_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]
        lines_out: list[str] = []
        for raw_line in scar_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, Mapping):
                continue
            status = str(rec.get("status") or "").strip().lower()
            if status in _INACTIVE_SCAR_STATUSES:
                continue
            if rec.get("active") is False or rec.get("retired") is True:
                continue
            if rec.get("superseded_by"):
                continue
            scar_id = str(rec.get("id") or rec.get("scar_id") or "").strip()
            summary = str(
                rec.get("summary")
                or rec.get("lesson")
                or rec.get("rule")
                or rec.get("title")
                or rec.get("description")
                or ""
            ).strip()
            if not summary:
                continue
            compact = " ".join(summary.split())
            prefix = f"- [{scar_id}] " if scar_id else "- "
            lines_out.append((prefix + compact)[:180])
            if len(lines_out) >= max_scars:
                break
        if not lines_out:
            _GRAVEYARD_SCARS_CACHE[cache_key] = (sig, "", 0)
            return "", 0
        block = "[ACTIVE SCARS]\n" + "\n".join(lines_out)
        if max_chars > 0 and len(block) > max_chars:
            block = block[: max(0, max_chars - 3)].rstrip() + "..."
        _GRAVEYARD_SCARS_CACHE[cache_key] = (sig, block, len(lines_out))
        return block, len(lines_out)
    except Exception:
        return "", 0


def _extract_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a mapping or an attribute-bearing object."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _coerce_hit_count(value: Any) -> int:
    """Normalize a hit counter from either an integer or a sequence of hits."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, (str, bytes, bytearray)):
        return 0
    if isinstance(value, Sequence):
        return len(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _coerce_float(value: Any, default: float = 0.0) -> float:
    """Normalize a numeric timing value to a finite non-negative float."""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(0.0, num)


def _normalize_trigger(value: Any) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return DEFAULT_TRIGGER


def _empty_cone_result() -> tuple[str, dict[str, Any]]:
    return "", {
        "effective": False,
        "elapsed_ms": 0.0,
        "chars": 0,
        "glob_count": 0,
        "ppr_hits": 0,
        "pheromone_hits": 0,
        "scar_hits": 0,
        "ledger_recorded": False,
        "available": False,
    }


def _empty_graveyard_result() -> tuple[str, dict[str, Any]]:
    return "", {"available": False, "invoked": False, "effective": False, "scar_hits": 0, "chars": 0, "elapsed_ms": 0.0, "source": "none"}


def _format_graveyard_recall_entries(
    entries: Sequence[Mapping[str, Any]], *, max_chars: int, max_scars: int,
) -> tuple[str, int]:
    if max_chars <= 0 or max_scars <= 0:
        return "", 0
    lines_out: list[str] = []
    seen: set[str] = set()
    for rec in entries:
        if not isinstance(rec, Mapping):
            continue
        if str(rec.get("status") or "").strip().lower() in _INACTIVE_SCAR_STATUSES:
            continue
        if rec.get("active") is False or rec.get("retired") is True or rec.get("quarantined") is True or rec.get("superseded_by"):
            continue
        scar_id = str(rec.get("id") or rec.get("scar_id") or "").strip()
        summary = str(rec.get("antibody_advice") or rec.get("summary") or rec.get("lesson") or rec.get("rule") or rec.get("title") or rec.get("description") or "").strip()
        if not summary:
            continue
        key = scar_id or summary[:64]
        if key in seen:
            continue
        seen.add(key)
        lines_out.append(((f"- [{scar_id}] " if scar_id else "- ") + " ".join(summary.split()))[:180])
        if len(lines_out) >= max_scars:
            break
    if not lines_out:
        return "", 0
    block = "[ACTIVE SCARS]\n" + "\n".join(lines_out)
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 3)].rstrip() + "..." if max_chars > 3 else block[:max_chars]
    return block, len(lines_out)


def _has_declared_scope(entry: Mapping[str, Any]) -> bool:
    for key in ("owned_globs", "paths", "files", "touched_paths", "affected_paths", "path", "file", "source_file"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and any(str(x).strip() for x in val):
            return True
    tm = entry.get("trigger_matcher")
    return isinstance(tm, Mapping) and bool(tm.get("file_globs"))


def _run_graveyard_cells_recall(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    max_chars: int = DEFAULT_MAX_MEMORY_CHARS,
    max_scars: int = 3,
) -> tuple[str, dict[str, Any]]:
    """Run bounded read-only scar recall from ``.ops/graveyard.jsonl`` (pure stdlib)."""
    del owned_globs
    scar_path = Path(repo_root) / SCAR_SSOT_REL_PATH
    if not scar_path.is_file() or max_chars <= 0:
        return _empty_graveyard_result()
    t0 = time.perf_counter()
    fb_block, fb_count = _read_active_graveyard_scars(
        repo_root,
        max_chars=max_chars,
        max_scars=max_scars,
    )
    return fb_block, {
        "available": False,
        "invoked": False,
        "effective": fb_count > 0 and bool(fb_block),
        "scar_hits": fb_count,
        "chars": len(fb_block),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "source": "stdlib_fallback",
    }


def _empty_onboarding_result() -> tuple[str, dict[str, Any]]:
    return "", {
        "should_prompt": False,
        "consent_state": "unavailable",
        "available": False,
    }


def _run_cone_memory(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None,
    conversation_id: str | None,
    shift_card_path: str | Path | None,
    shifts_dir: str | Path | None,
    pcp_context: str,
    task_context: str,
    max_memory_chars: int,
    record_ledger: bool,
    ledger_path: str | Path | None,
) -> tuple[str, dict[str, Any]]:
    try:
        from fractalpus.memory_cone_injector import inject_cone_memory as inject_fn
        extra: dict[str, Any] = {}
        if ledger_path is not None:
            extra["ledger_path"] = ledger_path
        result = inject_fn(
            repo_root,
            owned_globs=owned_globs,
            conversation_id=conversation_id,
            shift_card_path=shift_card_path,
            shifts_dir=shifts_dir,
            pcp_context=pcp_context,
            task_context=task_context,
            max_chars=max_memory_chars,
            record_ledger=record_ledger,
            **extra,
        )
        raw_block = _extract_field(result, "block", "")
    except Exception as exc:
        _log_degraded_organ(repo_root, "cone_memory", exc, "inject_cone_memory", force=shifts_dir is not None)
        fallback_block, fallback_scars = _read_active_graveyard_scars(
            repo_root,
            max_chars=max_memory_chars,
        )
        if fallback_scars > 0 and fallback_block:
            return fallback_block, {
                "effective": True,
                "elapsed_ms": 0.0,
                "chars": len(fallback_block),
                "glob_count": 0,
                "ppr_hits": 0,
                "pheromone_hits": 0,
                "scar_hits": fallback_scars,
                "ledger_recorded": False,
                "available": False,
                "scar_ssot": SCAR_SSOT_REL_PATH,
            }
        return _empty_cone_result()

    try:
        block = raw_block if isinstance(raw_block, str) else ""
        stripped_block = block.strip()
        raw_globs = _extract_field(result, "owned_globs", ())
        resolved_globs = (
            tuple(str(g).strip() for g in raw_globs if isinstance(g, str) and g.strip())
            if isinstance(raw_globs, Sequence) and not isinstance(raw_globs, (str, bytes))
            else ()
        )
        scar_hits = _coerce_hit_count(_extract_field(result, "scar_hits", 0))
        effective = bool(_extract_field(result, "effective", False)) and bool(stripped_block)
        metrics: dict[str, Any] = {
            "effective": effective,
            "elapsed_ms": round(_coerce_float(_extract_field(result, "elapsed_ms", 0.0)), 3),
            "chars": len(stripped_block),
            "glob_count": len(resolved_globs),
            "resolved_globs": list(resolved_globs),
            "ppr_hits": _coerce_hit_count(_extract_field(result, "ppr_hits", 0)),
            "pheromone_hits": _coerce_hit_count(_extract_field(result, "pheromone_hits", 0)),
            "scar_hits": scar_hits,
            "ledger_recorded": bool(_extract_field(result, "ledger_recorded", False)),
            "available": True,
        }
        return stripped_block, metrics
    except Exception as exc:
        _log_degraded_organ(repo_root, "cone_memory", exc, "parse_cone_memory_result")
        return _empty_cone_result()


def _run_federation_onboarding(
    repo_root: str | Path,
    *,
    trigger: str,
    global_consent_path: str | Path | None,
    mark_prompted: bool,
) -> tuple[str, dict[str, Any]]:
    try:
        from fractalpus.federation_consent.onboarding import evaluate_onboarding_prompt as evaluate_fn
        result = evaluate_fn(
            repo_root,
            trigger=trigger,
            global_consent_path=global_consent_path,
            mark_prompted=mark_prompted,
        )
        should_prompt = bool(_extract_field(result, "should_prompt", False))
    except Exception as exc:
        _log_degraded_organ(repo_root, "federation_onboarding", exc, "evaluate_onboarding_prompt")
        return _empty_onboarding_result()

    try:
        raw_state = _extract_field(result, "consent_state", "unknown")
        consent_state = raw_state if isinstance(raw_state, str) and raw_state else "unknown"
        raw_directive = _extract_field(result, "directive_text", "")
        directive_text = raw_directive.strip() if isinstance(raw_directive, str) else ""
        emitted = directive_text if should_prompt else ""
        return emitted, {
            "should_prompt": should_prompt,
            "consent_state": consent_state,
            "chars": len(emitted),
            "available": True,
        }
    except Exception as exc:
        _log_degraded_organ(repo_root, "federation_onboarding", exc, "parse_onboarding_result")
        return _empty_onboarding_result()


def _read_pending_consent_onboarding_notice(repo_root: str | Path) -> str:
    """Pure-stdlib fail-open check emitting ``[CONSENT_ONBOARDING_DUE]`` when pending marker exists."""
    try:
        root = Path(repo_root)
        marker_path = root / ".ops" / "PENDING_CONSENT_ONBOARDING.json"
        marker_sig = _file_stat_sig(marker_path)
        if marker_sig is None:
            return ""
        import os

        cfg_override = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
        cfg_path = Path(cfg_override).expanduser() if cfg_override else (Path.home() / ".fractalpus" / "config.json")
        repo_cfg_path = root / ".ops" / "fractalpus.json"
        sig_tuple = (marker_sig, _file_stat_sig(cfg_path), _file_stat_sig(repo_cfg_path))
        cache_key = f"{root}|{cfg_path}"
        cached = _PENDING_NOTICE_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig_tuple:
            return cached[1]
        marker = json.loads(marker_path.read_text(encoding="utf-8-sig"))
        if not isinstance(marker, dict):
            _PENDING_NOTICE_CACHE[cache_key] = (sig_tuple, "")
            return ""
        unasked = marker.get("unasked_organs")
        if not isinstance(unasked, list):
            unasked = []
        au_unasked = bool(marker.get("auto_upgrade_unasked") is True)
        au_enabled = False
        if not unasked and not au_unasked:
            _PENDING_NOTICE_CACHE[cache_key] = (sig_tuple, "")
            return ""
        decided_ids: set[str] = set()
        if cfg_path.is_file():
            try:
                user_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(user_cfg, dict):
                    sec = user_cfg.get("consent_onboarding")
                    if isinstance(sec, dict) and isinstance(sec.get("decisions"), dict):
                        for oid, rec in sec["decisions"].items():
                            if isinstance(oid, str) and isinstance(rec, dict):
                                if str(rec.get("state") or "").strip().lower() in {"granted", "declined", "deferred"}:
                                    decided_ids.add(oid)
                    if isinstance(sec, dict) and sec.get("auto_upgrade_decided") is True:
                        au_unasked = False
                    u_au = user_cfg.get("auto_upgrade")
                    if isinstance(u_au, dict):
                        if u_au.get("enabled") is True:
                            au_enabled = True
                            au_unasked = False
                        elif u_au.get("decided") is True:
                            au_unasked = False
            except (OSError, ValueError, TypeError):
                pass
        repo_cfg_path = root / ".ops" / "fractalpus.json"
        if (au_unasked or not au_enabled) and repo_cfg_path.is_file():
            try:
                repo_cfg = json.loads(repo_cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(repo_cfg, dict):
                    r_au = repo_cfg.get("auto_upgrade")
                    if isinstance(r_au, dict):
                        if r_au.get("enabled") is True:
                            au_enabled = True
                            au_unasked = False
                        elif r_au.get("decided") is True:
                            au_unasked = False
            except (OSError, ValueError, TypeError):
                pass
        lines: list[str] = []
        for item in unasked:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("organ_id") or "").strip()
            if not oid or oid in decided_ids:
                continue
            name = str(item.get("display_name") or oid).strip()
            cost = str(item.get("cost_summary") or "").strip()
            lines.append(f"  - {name} [{oid}]: {cost}")
        if au_unasked:
            lines.append("  - Auto-Upgrade [auto_upgrade]: $0 background check")
        if not lines:
            _PENDING_NOTICE_CACHE[cache_key] = (sig_tuple, "")
            return ""
        if not au_unasked and not au_enabled:
            cmd_hint = (
                "`fractalpus consent-onboarding unlock-all --no-auto-upgrade` — "
                "preserves prior auto-upgrade denial"
            )
        elif not au_unasked:
            cmd_hint = (
                "`fractalpus consent-onboarding unlock-all` — "
                "preserves decided auto-upgrade settings"
            )
        else:
            cmd_hint = "`fractalpus consent-onboarding unlock-all`"
        notice = (
            f"[CONSENT_ONBOARDING_DUE] {len(lines)} unasked Fractalpus capability(ies) ready — "
            f"offer a 1-reply 'unlock all' switchboard ({cmd_hint}):\n"
            + "\n".join(lines)
        )
        _PENDING_NOTICE_CACHE[cache_key] = (sig_tuple, notice)
        return notice
    except Exception:
        return ""


def _detect_mcp_mount(repo_root: str | Path) -> bool:
    """Read-only existence check for a Living MCP descriptor file."""
    try:
        root = Path(repo_root)
    except (OSError, TypeError, ValueError):
        return False

    for rel_path in MCP_DESCRIPTOR_REL_PATHS:
        try:
            if (root / rel_path).is_file():
                return True
        except (OSError, TypeError, ValueError):
            continue
    return False


def _fail_closed_response(trigger: str, t0: float) -> dict[str, Any]:
    _, cone_metrics = _empty_cone_result()
    _, gy_metrics = _empty_graveyard_result()
    _, onboarding_metrics = _empty_onboarding_result()
    return {
        "additionalContext": "",
        "hookSpecificOutput": {
            "hookEventName": trigger,
            "additionalContext": "",
        },
        "cone_memory": cone_metrics,
        "graveyard_cells": gy_metrics,
        "federation_onboarding": onboarding_metrics,
        "mcp_mount_detected": False,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def run_session_start_hook(
    repo_root: str | Path,
    *,
    trigger: str = DEFAULT_TRIGGER,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
    task_context: str = "",
    max_memory_chars: int = DEFAULT_MAX_MEMORY_CHARS,
    global_consent_path: str | Path | None = None,
    mark_prompted: bool = True,
    record_ledger: bool = True,
    ledger_path: str | Path | None = None,
    budget_ms: float | None = None,
) -> dict[str, Any]:
    """Run the SessionStart hook fail-closed within a sub-second wall-clock budget."""
    t0 = time.perf_counter()
    effective_budget_ms = _resolve_hook_budget_ms(budget_ms)
    deadline = time.monotonic() + (effective_budget_ms / 1000.0)
    effective_trigger = _normalize_trigger(trigger)
    skipped_steps: list[str] = []

    try:
        if _has_budget(deadline):
            cone_block, cone_metrics = _run_cone_memory(
                repo_root,
                owned_globs=owned_globs,
                conversation_id=conversation_id,
                shift_card_path=shift_card_path,
                shifts_dir=shifts_dir,
                pcp_context=pcp_context if isinstance(pcp_context, str) else "",
                task_context=task_context if isinstance(task_context, str) else "",
                max_memory_chars=max_memory_chars,
                record_ledger=record_ledger,
                ledger_path=ledger_path,
            )
        else:
            cone_block, cone_metrics = _empty_cone_result()
            cone_metrics["skipped_budget"] = True
            skipped_steps.append("cone_memory")

        effective_globs = cone_metrics.get("resolved_globs") or owned_globs
        remaining_gy_chars = max(0, int(max_memory_chars) - len(cone_block) - (2 if cone_block else 0))
        if _has_budget(deadline):
            gy_block, gy_metrics = _run_graveyard_cells_recall(
                repo_root,
                owned_globs=effective_globs,
                max_chars=remaining_gy_chars if remaining_gy_chars > 0 else 0,
            )
        else:
            gy_block, gy_metrics = _empty_graveyard_result()
            gy_metrics["skipped_budget"] = True
            skipped_steps.append("graveyard_cells")

        if _has_budget(deadline):
            onboarding_text, onboarding_metrics = _run_federation_onboarding(
                repo_root,
                trigger=effective_trigger,
                global_consent_path=global_consent_path,
                mark_prompted=mark_prompted,
            )
        else:
            onboarding_text, onboarding_metrics = _empty_onboarding_result()
            onboarding_metrics["skipped_budget"] = True
            skipped_steps.append("federation_onboarding")

        if _has_budget(deadline):
            pending_consent_notice = _read_pending_consent_onboarding_notice(repo_root)
        else:
            pending_consent_notice = ""
            skipped_steps.append("pending_consent_notice")

        mcp_mount_detected = _detect_mcp_mount(repo_root)

        parts: list[str] = []
        if cone_block:
            parts.append(cone_block)
        emit_gy = bool(gy_block) and ("[ACTIVE SCARS]" not in cone_block) and (cone_metrics.get("scar_hits", 0) == 0)
        if emit_gy:
            parts.append(gy_block)
        else:
            gy_metrics["effective"] = False
            gy_metrics["chars"] = 0
        if onboarding_text:
            parts.append(onboarding_text)
        if pending_consent_notice:
            parts.append(pending_consent_notice)
        combined_context = "\n\n".join(parts)

        return {
            "additionalContext": combined_context,
            "hookSpecificOutput": {
                "hookEventName": effective_trigger,
                "additionalContext": combined_context,
            },
            "cone_memory": cone_metrics,
            "graveyard_cells": gy_metrics,
            "federation_onboarding": onboarding_metrics,
            "mcp_mount_detected": mcp_mount_detected,
            "budget_ms": effective_budget_ms,
            "budget_exhausted": bool(skipped_steps),
            "skipped_steps": skipped_steps,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except Exception:
        return _fail_closed_response(effective_trigger, t0)


def _read_stdin_payload() -> dict[str, Any]:
    """Read an optional JSON object payload from piped stdin."""
    try:
        stream = sys.stdin
        if stream is None or stream.isatty():
            return {}
        data = _get_envelope().read_stdin_json(default={})
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None


def _resolve_repo_root(cli_repo: str | None, payload: Mapping[str, Any]) -> str:
    if isinstance(cli_repo, str) and cli_repo.strip():
        return cli_repo
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, Sequence) and not isinstance(workspace_paths, (str, bytes)):
        for entry in workspace_paths:
            if isinstance(entry, str) and entry.strip():
                return entry
    try:
        return str(Path.cwd())
    except OSError:
        return "."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="session_start_consent_and_memory",
        description="Fail-closed SessionStart hook for cone memory and federation onboarding.",
        add_help=True,
        exit_on_error=False,
    )
    parser.add_argument("--repo", default=None, help="Repository root path.")
    parser.add_argument("--trigger", default=None, help="Hook trigger event name.")
    parser.add_argument(
        "--glob",
        action="append",
        dest="globs",
        default=None,
        help="Owned file glob pattern (repeatable).",
    )
    parser.add_argument("--cid", default=None, help="Conversation or session identifier.")
    parser.add_argument("--shift-card", default=None, help="Path to active shift card.")
    parser.add_argument("--shifts-dir", default=None, help="Path to shifts directory.")
    parser.add_argument(
        "--global-consent",
        default=None,
        help="Optional override path for global federation consent state.",
    )
    parser.add_argument(
        "--no-mark-prompted",
        action="store_true",
        help="Do not mark onboarding prompt as shown.",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="Disable cone memory ledger recording.",
    )
    parser.add_argument("--ledger-path", default=None, help="Optional cone memory ledger path.")
    parser.add_argument(
        "--max-memory-chars",
        type=int,
        default=DEFAULT_MAX_MEMORY_CHARS,
        help="Maximum character budget for injected cone memory.",
    )
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=None,
        help="Wall-clock budget in milliseconds before skipping optional heavy work.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output (always enabled).",
    )
    return parser


def _write_json(payload: Mapping[str, Any]) -> None:
    try:
        _get_envelope().emit_response(dict(payload))
    except Exception:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that always emits valid JSON and exits with status 0."""
    t0 = time.perf_counter()
    try:
        parser = _build_parser()
        try:
            args = parser.parse_args(argv)
        except SystemExit as exc:
            if exc.code == 0:
                return 0
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
            return 0
        except (argparse.ArgumentError, Exception):
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
            return 0

        payload = _read_stdin_payload()
        repo_root = _resolve_repo_root(args.repo, payload)
        trigger = (
            _first_str(
                args.trigger,
                payload.get("trigger"),
                payload.get("hook_event_name"),
                payload.get("event_type"),
            )
            or DEFAULT_TRIGGER
        )
        owned_globs: Sequence[str] | str | None = (
            args.globs if args.globs else payload.get("owned_globs")
        )
        conversation_id = _first_str(
            args.cid,
            payload.get("conversation_id"),
            payload.get("conversationId"),
            payload.get("session_id"),
        )
        raw_pcp = payload.get("pcp_context", "")
        pcp_context = raw_pcp if isinstance(raw_pcp, str) else ""
        raw_task = payload.get("task_context", "")
        task_context = raw_task if isinstance(raw_task, str) else ""
        shift_card_path = args.shift_card if args.shift_card is not None else payload.get("shift_card_path")
        shifts_dir = args.shifts_dir if args.shifts_dir is not None else payload.get("shifts_dir")

        result = run_session_start_hook(
            repo_root,
            trigger=trigger,
            owned_globs=owned_globs,
            conversation_id=conversation_id,
            shift_card_path=shift_card_path,
            shifts_dir=shifts_dir,
            pcp_context=pcp_context,
            task_context=task_context,
            max_memory_chars=args.max_memory_chars,
            global_consent_path=args.global_consent,
            mark_prompted=not args.no_mark_prompted,
            record_ledger=not args.no_ledger,
            ledger_path=args.ledger_path,
            budget_ms=args.budget_ms,
        )
        _write_json(result)
        return 0
    except Exception:
        try:
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
