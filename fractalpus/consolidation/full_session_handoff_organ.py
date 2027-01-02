"""3-Gear Autonomic Full-Session Lossless Handoff & Behavioral Self-Improvement Organ.

Pure Python 3.10+ stdlib + existing Fractalpus organs:
  - Gear S0: Exact lossless session harvester (reads 100% of transcript.jsonl +
    transcript_full.jsonl with ZERO arbitrary line or char-cap clipping).
  - Gear S2: Uncapped 1M-context OpenRouter ``:floor`` full-session synthesis &
    behavioral self-improvement post-mortem with egress secret/path redaction.
  - Gear S1: Hosted Jev semantic fidelity gate
    (``handoff_capsule_semantic_fidelity_gate``) with up to 1 targeted S2
    repair pass on failing axes.

Zero hardcoded model-slug literals: all model IDs are resolved dynamically from
SSOT modules (``fractalpus.config_loader``, ``fractalpus.budget.ledger``, and
``fractalpus.intel.provider_router``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
)
from fractalpus.capsules.handoff import (
    MAX_HANDOFF_JSON_BYTES,
    MAX_HANDOFF_MD_BYTES,
    reap_orphaned_staleness_locks,
)
from fractalpus.consolidation.handoff_ground_truth import collect_handoff_ground_truth
from fractalpus.consolidation.handoff_s0_fast_fallback import (
    DEFAULT_S2_TIMEOUT_SECONDS,
    FALLBACK_MODE_S0_FAST_LOSSLESS,
    build_s0_fast_lossless_handoff,
)
from fractalpus.consolidation.lossless_handoff_compressor import (
    compute_anchor_digest,
    extract_irreducible_anchors,
)
from fractalpus.epistemic.handoff_fidelity_verifier import HandoffFidelityVerifier
from fractalpus.intel.openrouter_client import (
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
    redact_egress_text,
    resolve_openrouter_key,
)

SCHEMA_VERSION = "FullSessionHandoffV1"
ORGAN_ID = "fractalpus.consolidation.full_session_handoff_organ"
S1_GATE_SCOPE = "handoff_capsule_semantic_fidelity_gate"
FALLBACK_MODE_DETERMINISTIC_S0_LOSSLESS = "deterministic_s0_lossless"
S2_ENRICHMENT_TIMEOUT_SECONDS = 7.0

__all__ = [
    "DEFAULT_S2_TIMEOUT_SECONDS",
    "FALLBACK_MODE_DETERMINISTIC_S0_LOSSLESS",
    "FALLBACK_MODE_S0_FAST_LOSSLESS",
    "MAX_HANDOFF_JSON_BYTES",
    "MAX_HANDOFF_MD_BYTES",
    "ORGAN_ID",
    "S1_GATE_SCOPE",
    "S2_ENRICHMENT_TIMEOUT_SECONDS",
    "SCHEMA_VERSION",
    "cap_handoff_json_payload",
    "cap_handoff_markdown",
    "discover_transcript_dir",
    "harvest_session_s0",
    "load_full_session_records",
    "main",
    "reap_orphaned_staleness_locks",
    "run_shift_rotation_e2e_crucible",
    "synthesize_lossless_shift_handoff",
]


def cap_handoff_markdown(
    markdown: str,
    *,
    max_bytes: int = MAX_HANDOFF_MD_BYTES,
) -> str:
    """Cap rendered SHIFT_HANDOFF markdown cleanly to ``<= max_bytes`` UTF-8 bytes."""
    raw = markdown.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return markdown
    marker = (
        "\n\n---\n"
        f"_Truncated to stay within {max_bytes} byte handoff cap "
        f"(original size: {len(raw)} bytes)._\n"
    )
    marker_bytes = marker.encode("utf-8")
    budget = max(0, max_bytes - len(marker_bytes))
    head = raw[:budget].decode("utf-8", errors="ignore")
    last_nl = head.rfind("\n")
    if last_nl > len(head) // 2:
        head = head[:last_nl]
    capped = head.rstrip() + marker
    while len(capped.encode("utf-8")) > max_bytes and head:
        head = head[:-64]
        capped = head.rstrip() + marker
    return capped


def _json_byte_len(payload: Mapping[str, Any]) -> int:
    return len((json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def cap_handoff_json_payload(
    payload: dict[str, Any],
    *,
    max_bytes: int = MAX_HANDOFF_JSON_BYTES,
) -> dict[str, Any]:
    """Cap SHIFT_HANDOFF JSON payload cleanly to ``<= max_bytes`` UTF-8 bytes."""
    if _json_byte_len(payload) <= max_bytes:
        return payload

    original_bytes = _json_byte_len(payload)
    trimmed = dict(payload)
    trimmed["truncated_for_size_cap"] = True
    trimmed["original_json_bytes"] = original_bytes
    trimmed["size_cap_bytes"] = max_bytes

    if isinstance(trimmed.get("s0"), dict):
        s0_copy = dict(trimmed["s0"])
        for list_key in ("step_index_map", "planner_actions", "tool_errors", "hook_denials", "escaped_detections"):
            val = s0_copy.get(list_key)
            if isinstance(val, list) and val:
                s0_copy[f"{list_key}_original_count"] = len(val)
                s0_copy[list_key] = val[-20:] if list_key != "step_index_map" else val[-25:]
        if isinstance(s0_copy.get("extra_context"), dict) and len(json.dumps(s0_copy["extra_context"], ensure_ascii=False).encode("utf-8")) > 4096:
            s0_copy["extra_context"] = {"truncated": True, "keys": sorted(s0_copy["extra_context"].keys())[:32]}
        trimmed["s0"] = s0_copy

    if _json_byte_len(trimmed) <= max_bytes:
        return trimmed

    # Trim verbose text inside verbatim_user_turns & remaining bulk arrays if still oversized.
    if isinstance(trimmed.get("s0"), dict):
        s0_copy = dict(trimmed["s0"])
        for list_key in ("step_index_map", "planner_actions", "tool_errors", "hook_denials", "escaped_detections"):
            if isinstance(s0_copy.get(list_key), list):
                s0_copy[list_key] = []
        turns = s0_copy.get("verbatim_user_turns")
        if isinstance(turns, list):
            s0_copy["verbatim_user_turns_original_count"] = len(turns)
            compact_turns: list[dict[str, Any]] = []
            for turn in turns[-12:]:
                if isinstance(turn, Mapping):
                    ct = dict(turn)
                    txt = str(ct.get("text") or "")
                    if len(txt) > 512:
                        ct["text"] = txt[:512] + "..."
                    compact_turns.append(ct)
            s0_copy["verbatim_user_turns"] = compact_turns
        s0_copy.pop("anchors", None)
        trimmed["s0"] = s0_copy

    if _json_byte_len(trimmed) > max_bytes and isinstance(trimmed.get("s2"), dict):
        s2_copy = dict(trimmed["s2"])
        for k in ("behavioral_post_mortem", "architectural_decisions", "rejected_dead_ends", "live_state_and_checklist"):
            v = s2_copy.get(k)
            if isinstance(v, list) and len(v) > 8:
                s2_copy[k] = v[:8]
        es = str(s2_copy.get("executive_summary") or "")
        if len(es) > 1024:
            s2_copy["executive_summary"] = es[:1024] + "..."
        trimmed["s2"] = s2_copy

    if _json_byte_len(trimmed) > max_bytes:
        trimmed["s0"] = {
            "transcript_dir": (trimmed.get("s0") or {}).get("transcript_dir") if isinstance(trimmed.get("s0"), Mapping) else None,
            "total_records_harvested": (trimmed.get("s0") or {}).get("total_records_harvested", 0) if isinstance(trimmed.get("s0"), Mapping) else 0,
            "anchor_digest": (trimmed.get("s0") or {}).get("anchor_digest", "") if isinstance(trimmed.get("s0"), Mapping) else "",
            "truncated": True,
        }
    if _json_byte_len(trimmed) > max_bytes and isinstance(trimmed.get("s2"), dict):
        s2_min = dict(trimmed["s2"])
        if isinstance(s2_min.get("preserved_directives"), list):
            s2_min["preserved_directives_original_count"] = len(s2_min["preserved_directives"])
            s2_min["preserved_directives"] = s2_min["preserved_directives"][-8:]
        for k in list(s2_min.keys()):
            if _json_byte_len({**trimmed, "s2": s2_min}) <= max_bytes:
                break
            if isinstance(s2_min.get(k), list) and len(s2_min[k]) > 4:
                s2_min[k] = s2_min[k][-4:]
        if _json_byte_len({**trimmed, "s2": s2_min}) > max_bytes:
            s2_min = {
                "executive_summary": str(s2_min.get("executive_summary") or "")[:512],
                "fallback_mode": s2_min.get("fallback_mode"),
                "fallback_reason": str(s2_min.get("fallback_reason") or "")[:200],
                "truncated": True,
            }
        trimmed["s2"] = s2_min

    return trimmed

# ---------------------------------------------------------------------------
# Compiled patterns
# ---------------------------------------------------------------------------

_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>(.*?)</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)

_MEDIA_PATH_RE = re.compile(
    r"(?:(?:[A-Za-z]:[\\/]|file:///|/)[^\s\"'<>|`\]\)]+?(?:\.(?:png|jpe?g|webp|gif|pdf|mp4|mov|wav|mp3))|"
    r"[^\s\"'<>|`\]\)]*browser_sandbox/[^\s\"'<>|`\]\)]*)",
    re.IGNORECASE,
)

_NONZERO_EXIT_RE = re.compile(
    r"(?:Command exited with code [1-9]\d*|exit(?:ed)?(?: with)? code [1-9]\d*|Traceback \(most recent call last\))",
    re.IGNORECASE,
)

_HOOK_DENIAL_TOKENS: tuple[str, ...] = (
    "BLOCKED",
    "denied",
    "PRE_TOOL_USE",
    "[L1-EXEC GUARD]",
    "L3-MODE-A",
)

_ESCAPED_DETECTION_TOKEN = "HUMAN_INTERVENTION_ESCAPED_DETECTION"

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

_CHILD_REF_RE = re.compile(
    r"(?:launch|subagent|send_message|child|spawn|conversation|cid)",
    re.IGNORECASE,
)

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_MEDIA_KEYS: tuple[str, ...] = ("media", "attachments", "images")

_MANDATORY_SECTIONS: tuple[str, ...] = (
    "## 1. Verbatim Founder Directives, Corrections & Media Ledger",
    "## 2. Predecessor Full-Session Behavioral Self-Improvement Post-Mortem",
    "## 3. Architectural Decisions, Nuance & Rejected Dead-Ends",
    "## 4. Live Fleet / PR / GitHub Board / Daemon / Commit Truth & Exact Turn-1 Execution Checklist",
    "## 5. Indexed Predecessor Transcript & Media Reference Map",
)


# ---------------------------------------------------------------------------
# 1. SSOT Model Resolution (ZERO hardcoded model-slug literals)
# ---------------------------------------------------------------------------


def _resolve_jev_model() -> str:
    """Resolve hosted Jev model ID dynamically from SSOT config/ledger."""
    try:
        from fractalpus import config_loader

        resolve_fn = getattr(config_loader, "resolve_jev_config", None)
        if callable(resolve_fn):
            cfg = resolve_fn()
            if isinstance(cfg, Mapping):
                model = str(cfg.get("model") or "").strip()
                if model:
                    return model
        slug_attr = getattr(config_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug_attr, str) and slug_attr.strip():
            return slug_attr.strip()
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return str(HOSTED_JEV_MODEL_ID).strip()
    return str(HOSTED_JEV_MODEL_ID).strip()


def _resolve_openrouter_model() -> str:
    """Resolve OpenRouter S2 model ID dynamically from SSOT router/ledger."""
    try:
        from fractalpus.intel import provider_router

        rec = getattr(provider_router, "RECOMMENDED_MODEL", None)
        if isinstance(rec, str) and rec.strip():
            return rec.strip()
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    return str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()


def _ensure_floor_suffix(model_id: str) -> str:
    """Append ``:floor`` routing suffix when model_id is non-empty and unqualified."""
    cleaned = str(model_id or "").strip()
    if not cleaned:
        return cleaned
    if ":" not in cleaned:
        return f"{cleaned}:floor"
    return cleaned


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_JSON_ESCAPED_WIN_HOME_RE = re.compile(
    r"[A-Za-z]:\\\\Users\\\\[^\\\\/\s\"']+",
    re.IGNORECASE,
)


def _redact_for_egress(text: str) -> str:
    """Redact secrets and local user-home paths (including JSON-escaped Windows paths)."""
    cleaned = redact_egress_text(text)
    return _JSON_ESCAPED_WIN_HOME_RE.sub("<USER_HOME>", cleaned)


def _extract_record_text(record: Mapping[str, Any]) -> str:
    """Extract primary textual representation of a transcript JSONL record."""
    parts: list[str] = []
    for key in ("content", "text", "message", "output", "error", "stdout", "stderr", "summary"):
        val = record.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, Mapping):
            try:
                parts.append(json.dumps(val, ensure_ascii=False))
            except TypeError:
                parts.append(str(val))
    return "\n".join(parts)


def _extract_tool_names(record: Mapping[str, Any]) -> list[str]:
    """Extract tool names referenced inside a PLANNER_RESPONSE record."""
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            name = raw.strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)

    for key in ("tool_calls", "tools", "actions", "function_calls"):
        items = record.get(key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, Mapping):
                    _add(item.get("name") or item.get("tool") or item.get("tool_name"))
                    fn = item.get("function")
                    if isinstance(fn, Mapping):
                        _add(fn.get("name"))
    _add(record.get("tool_name"))
    _add(record.get("tool"))
    return names


def _extract_media_attachments(record: Mapping[str, Any], scan_text: str) -> list[str]:
    """Detect uploaded media/image attachment paths from structured keys and regex scan."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip().rstrip(".,;:")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)
        elif isinstance(val, Mapping):
            for k in ("path", "file_path", "uri", "url", "src", "name"):
                sub = val.get(k)
                if isinstance(sub, str) and sub.strip():
                    _add(sub)
        elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            for item in val:
                _add(item)

    for key in _MEDIA_KEYS:
        if record.get(key):
            _add(record[key])

    if scan_text:
        for match in _MEDIA_PATH_RE.findall(scan_text):
            _add(match)

    return found


def _extract_user_request_text(raw_content: str) -> str:
    """Extract verbatim inner text from ``<USER_REQUEST>...</USER_REQUEST>`` if present."""
    matches = _USER_REQUEST_RE.findall(raw_content)
    if matches:
        inner_parts = [m.strip("\r\n") for m in matches]
        return "\n\n".join(inner_parts)
    return raw_content


def _step_key_variants(step_index: Any) -> list[Any]:
    """Return int/str lookup variants for matching records across JSONL files."""
    variants: list[Any] = []
    if step_index is None:
        return variants
    variants.append(step_index)
    if isinstance(step_index, int) and not isinstance(step_index, bool):
        variants.append(str(step_index))
    elif isinstance(step_index, str):
        s = step_index.strip()
        if s not in variants:
            variants.append(s)
        if s.isdigit():
            variants.append(int(s))
    return variants


def _normalize_truncated_fields(raw_tf: Any) -> list[str]:
    if not raw_tf:
        return []
    if isinstance(raw_tf, str):
        return [raw_tf.strip()] if raw_tf.strip() else []
    if isinstance(raw_tf, Mapping):
        return [str(k) for k, v in raw_tf.items() if v]
    if isinstance(raw_tf, Sequence) and not isinstance(raw_tf, (bytes, bytearray)):
        return [str(x).strip() for x in raw_tf if str(x).strip()]
    if isinstance(raw_tf, (set, frozenset)):
        return [str(x).strip() for x in raw_tf if str(x).strip()]
    return []


# ---------------------------------------------------------------------------
# 2. Gear S0 — Exact Lossless Session Harvester
# ---------------------------------------------------------------------------


def discover_transcript_dir(
    outgoing_cid: str,
    transcript_dir: Path | str | None = None,
) -> Path | None:
    """Discover the Antigravity logs directory containing ``transcript.jsonl``."""
    if transcript_dir is not None:
        explicit = Path(transcript_dir)
        if explicit.is_dir():
            return explicit

    cid = str(outgoing_cid or "").strip()
    if not cid:
        return None

    candidates: list[Path] = []
    env_app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_app_data:
        candidates.append(
            Path(env_app_data) / "brain" / cid / ".system_generated" / "logs"
        )

    env_brain = os.environ.get("FRACTALPUS_ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_brain:
        candidates.append(Path(env_brain) / cid / ".system_generated" / "logs")

    candidates.append(
        Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs"
    )

    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def load_full_session_records(transcript_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """Load 100% of ``transcript.jsonl`` merged with ``transcript_full.jsonl``.

    Zero line caps and zero character clipping. Malformed lines are skipped safely.
    Returns ``(records, truncated_fields_resolved_count)``.
    """
    t_dir = Path(transcript_dir)
    compact_path = t_dir / "transcript.jsonl"
    full_path = t_dir / "transcript_full.jsonl"

    full_index: dict[Any, dict[str, Any]] = {}
    if full_path.is_file():
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                step_idx = obj.get("step_index")
                for key in _step_key_variants(step_idx):
                    full_index[key] = obj

    records: list[dict[str, Any]] = []
    truncated_resolved_count = 0

    if not compact_path.is_file():
        return records, truncated_resolved_count

    with compact_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            rec["_transcript_line"] = line_no
            rec["_has_full_override"] = False

            tf_list = _normalize_truncated_fields(rec.get("truncated_fields"))
            if tf_list and full_index:
                full_rec: dict[str, Any] | None = None
                for key in _step_key_variants(rec.get("step_index")):
                    if key in full_index:
                        full_rec = full_index[key]
                        break
                if full_rec is not None:
                    resolved_any = False
                    for field_name in tf_list:
                        if field_name in full_rec:
                            rec[field_name] = full_rec[field_name]
                            truncated_resolved_count += 1
                            resolved_any = True
                    if resolved_any:
                        rec["_has_full_override"] = True

            records.append(rec)

    return records, truncated_resolved_count


def harvest_session_s0(
    outgoing_cid: str,
    *,
    transcript_dir: Path | str | None = None,
    extra_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gear S0: Exact lossless session harvester over 100% of predecessor transcript."""
    t0 = time.perf_counter()
    cid = str(outgoing_cid or "").strip()
    cid_lower = cid.lower()

    resolved_dir = discover_transcript_dir(cid, transcript_dir=transcript_dir)
    if resolved_dir is not None:
        records, truncated_resolved_count = load_full_session_records(resolved_dir)
    else:
        records, truncated_resolved_count = [], 0

    verbatim_user_turns: list[dict[str, Any]] = []
    bus_messages: list[dict[str, Any]] = []
    tool_edits: list[dict[str, Any]] = []
    tool_commands: list[dict[str, Any]] = []
    media_ledger: list[str] = []
    media_seen: set[str] = set()
    tool_errors: list[dict[str, Any]] = []
    hook_denials: list[dict[str, Any]] = []
    escaped_detections: list[dict[str, Any]] = []
    planner_actions: list[dict[str, Any]] = []
    active_child_cids: list[str] = []
    child_seen: set[str] = set()
    step_index_map: list[dict[str, Any]] = []
    anchor_corpus_parts: list[str] = []

    for rec in records:
        step_index = rec.get("step_index")
        rec_type = str(rec.get("type") or "")
        source = str(rec.get("source") or "")
        created_at = str(rec.get("created_at") or "")
        status = str(rec.get("status") or "")
        transcript_line = int(rec.get("_transcript_line") or 0)
        has_full_override = bool(rec.get("_has_full_override"))

        step_index_map.append(
            {
                "step_index": step_index,
                "type": rec_type,
                "source": source,
                "created_at": created_at,
                "transcript_line": transcript_line,
                "has_full_override": has_full_override,
            }
        )

        raw_content = rec.get("content")
        raw_content_str = raw_content if isinstance(raw_content, str) else ""
        full_text = _extract_record_text(rec)
        if full_text:
            anchor_corpus_parts.append(full_text)

        # 1) Verbatim Founder USER_INPUT turns (USER + USER_EXPLICIT + empty source)
        src_upper = source.strip().upper()
        if rec_type == "USER_INPUT" and (src_upper in {"USER", "USER_EXPLICIT", ""}):
            extracted_text = _extract_user_request_text(raw_content_str or full_text)
            attachments = _extract_media_attachments(rec, raw_content_str or full_text)
            for att in attachments:
                if att not in media_seen:
                    media_seen.add(att)
                    media_ledger.append(att)
            verbatim_user_turns.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "source": source,
                    "text": extracted_text,
                    "media_attachments": attachments,
                    "has_truncated_resolved": has_full_override,
                    "raw_content_len": len(raw_content_str or full_text),
                }
            )

        # 1b) Inter-agent [Message] bus stream
        if full_text and (
            "[Message]" in full_text
            or src_upper in {"MESSAGE", "BUS", "AGENT", "INTER_AGENT"}
            or "MESSAGE" in rec_type.upper()
        ):
            bus_messages.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "type": rec_type,
                    "source": source,
                    "text": full_text,
                }
            )

        # 1c) Structured tool edits & commands
        t_names = _extract_tool_names(rec)
        for t_name in t_names:
            t_low = t_name.lower()
            if any(k in t_low for k in ("edit_file", "write_file", "replace", "patch")):
                tool_edits.append(
                    {
                        "step_index": step_index,
                        "created_at": created_at,
                        "tool": t_name,
                        "status": status,
                    }
                )
            elif any(k in t_low for k in ("run_command", "shell", "exec", "command")):
                tool_commands.append(
                    {
                        "step_index": step_index,
                        "created_at": created_at,
                        "tool": t_name,
                        "status": status,
                    }
                )

        # 2) Tool errors
        is_status_error = status.upper() == "ERROR"
        has_exit_error = bool(_NONZERO_EXIT_RE.search(full_text)) if full_text else False
        if is_status_error or has_exit_error:
            tool_errors.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "type": rec_type,
                    "status": status,
                    "reason": "status_error" if is_status_error else "exit_or_traceback",
                    "text": full_text,
                }
            )

        # 3) Hook denials
        if full_text and any(tok in full_text for tok in _HOOK_DENIAL_TOKENS):
            matched_tokens = [tok for tok in _HOOK_DENIAL_TOKENS if tok in full_text]
            hook_denials.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "type": rec_type,
                    "tokens": matched_tokens,
                    "text": full_text,
                }
            )

        # 4) Escaped detections
        if full_text and _ESCAPED_DETECTION_TOKEN in full_text:
            escaped_detections.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "type": rec_type,
                    "text": full_text,
                }
            )

        # 5) Planner actions
        if rec_type == "PLANNER_RESPONSE":
            tool_names = _extract_tool_names(rec)
            concise_text = (raw_content_str or full_text).strip()
            planner_actions.append(
                {
                    "step_index": step_index,
                    "created_at": created_at,
                    "tool_names": tool_names,
                    "text": concise_text,
                }
            )

        # 6) Active child CIDs (UUIDs in launch/subagent/send_message references)
        if full_text and _CHILD_REF_RE.search(full_text):
            for match_uuid in _UUID_RE.findall(full_text):
                low = match_uuid.lower()
                if low != cid_lower and low not in child_seen:
                    child_seen.add(low)
                    active_child_cids.append(match_uuid)

    # 7) Reuse lossless_handoff_compressor anchor extraction & SHA-256 digest
    if extra_context:
        try:
            anchor_corpus_parts.append(json.dumps(extra_context, ensure_ascii=False))
        except TypeError:
            anchor_corpus_parts.append(str(extra_context))

    full_corpus = "\n".join(anchor_corpus_parts)
    anchors = extract_irreducible_anchors(full_corpus)
    anchor_digest = compute_anchor_digest(anchors)

    s0_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "schema_version": "SessionHarvestS0V1",
        "outgoing_cid": cid,
        "transcript_dir": str(resolved_dir) if resolved_dir is not None else None,
        "total_records_harvested": len(records),
        "truncated_fields_resolved_count": truncated_resolved_count,
        "verbatim_user_turns": verbatim_user_turns,
        "user_turns": verbatim_user_turns,
        "verbatim_user_turns_total": len(verbatim_user_turns),
        "bus_messages": bus_messages,
        "tool_edits": tool_edits,
        "tool_commands": tool_commands,
        "media_ledger": media_ledger,
        "tool_errors": tool_errors,
        "hook_denials": hook_denials,
        "escaped_detections": escaped_detections,
        "planner_actions": planner_actions,
        "active_child_cids": active_child_cids,
        "anchors": anchors,
        "anchor_digest": anchor_digest,
        "step_index_map": step_index_map,
        "extra_context": dict(extra_context) if isinstance(extra_context, Mapping) else {},
        "s0_ms": s0_ms,
    }


# ---------------------------------------------------------------------------
# 3. Gear S2 — Uncapped 1M-Context OpenRouter :floor Synthesis
# ---------------------------------------------------------------------------


def _build_s2_prompt(
    s0: Mapping[str, Any],
    *,
    repair_feedback: str = "",
) -> str:
    """Build complete, unclipped S2 synthesis prompt from S0 harvest."""
    parts: list[str] = [
        (
            "You are executing Gear S2 (Full-Session Lossless Handoff & Behavioral Self-Improvement Post-Mortem) "
            "for an autonomous Fractalpus shift handoff."
        ),
        "Analyze 100% of the predecessor session below and return STRICT JSON (no extra prose outside JSON) with keys:",
        "- \"executive_summary\": string summarizing the shift outcome and current frontier.",
        (
            "- \"behavioral_post_mortem\": array of objects {\"failure_mode\": str, \"evidence\": str, \"turn_1_upgrade\": str} "
            "derived from actual errors, hook denials, escaped detections, and corrections in this transcript."
        ),
        "- \"architectural_decisions\": array of objects {\"decision\": str, \"rationale\": str}.",
        "- \"rejected_dead_ends\": array of objects {\"path\": str, \"why_rejected\": str}.",
        "- \"live_state_and_checklist\": array of concrete Turn-1 execution checklist strings.",
        "",
        f"OUTGOING_CID: {s0.get('outgoing_cid', '')}",
        f"TOTAL_RECORDS_HARVESTED: {s0.get('total_records_harvested', 0)}",
        f"TRUNCATED_FIELDS_RESOLVED: {s0.get('truncated_fields_resolved_count', 0)}",
        f"ANCHOR_DIGEST: {s0.get('anchor_digest', '')}",
        "",
        "=== ALL VERBATIM FOUNDER TURNS (UNCLIPPED) ===",
    ]

    for idx, turn in enumerate(s0.get("verbatim_user_turns", []), start=1):
        parts.append(
            f"[Turn {idx} | step={turn.get('step_index')} | at={turn.get('created_at')} | "
            f"media={turn.get('media_attachments')}]"
        )
        parts.append(str(turn.get("text", "")))
        parts.append("")

    parts.append("=== TOOL ERRORS ===")
    for err in s0.get("tool_errors", []):
        parts.append(
            f"[step={err.get('step_index')} | status={err.get('status')} | reason={err.get('reason')}] "
            f"{err.get('text', '')}"
        )

    parts.append("")
    parts.append("=== HOOK DENIALS ===")
    for hd in s0.get("hook_denials", []):
        parts.append(
            f"[step={hd.get('step_index')} | tokens={hd.get('tokens')}] {hd.get('text', '')}"
        )

    parts.append("")
    parts.append("=== ESCAPED DETECTIONS ===")
    for ed in s0.get("escaped_detections", []):
        parts.append(f"[step={ed.get('step_index')}] {ed.get('text', '')}")

    parts.append("")
    parts.append("=== PLANNER ACTION ARC ===")
    for pa in s0.get("planner_actions", []):
        tools = ", ".join(pa.get("tool_names") or [])
        parts.append(
            f"[step={pa.get('step_index')} | tools=[{tools}]] {pa.get('text', '')}"
        )

    parts.append("")
    parts.append("=== ACTIVE CHILD CIDS ===")
    parts.append(json.dumps(s0.get("active_child_cids", []), ensure_ascii=False))

    parts.append("")
    parts.append("=== IRREDUCIBLE ANCHORS ===")
    parts.append(json.dumps(s0.get("anchors", {}), ensure_ascii=False))

    extra_ctx = s0.get("extra_context")
    if extra_ctx:
        parts.append("")
        parts.append("=== LIVE EXTRA CONTEXT (FLEET / PR / BOARD / DAEMON / COMMITS) ===")
        parts.append(json.dumps(extra_ctx, ensure_ascii=False, indent=2))

    if repair_feedback:
        parts.append("")
        parts.append("=== TARGETED REPAIR INSTRUCTIONS FROM S1 FIDELITY GATE ===")
        parts.append(repair_feedback)

    return _redact_for_egress("\n".join(parts))


def _parse_s2_response(raw_text: str) -> dict[str, Any]:
    """Parse S2 JSON output with graceful prose-to-structured fallback."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return {
            "executive_summary": "",
            "behavioral_post_mortem": [],
            "architectural_decisions": [],
            "rejected_dead_ends": [],
            "live_state_and_checklist": [],
        }

    candidates: list[str] = [cleaned]
    fence_match = _JSON_FENCE_RE.search(cleaned)
    if fence_match:
        candidates.insert(0, fence_match.group(1).strip())
    brace_start = cleaned.find("{")
    brace_end = cleaned.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(cleaned[brace_start : brace_end + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            return _normalize_s2_payload(parsed)

    # Fallback: wrap prose into executive_summary and extract bullet items
    bullets: list[dict[str, str]] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")) and len(stripped) > 3:
            item = stripped[2:].strip()
            bullets.append(
                {
                    "failure_mode": "Extracted S2 observation",
                    "evidence": item,
                    "turn_1_upgrade": item,
                }
            )
    return {
        "executive_summary": cleaned,
        "behavioral_post_mortem": bullets,
        "architectural_decisions": [],
        "rejected_dead_ends": [],
        "live_state_and_checklist": [],
    }


def _normalize_s2_payload(parsed: Mapping[str, Any]) -> dict[str, Any]:
    def _coerce_list_of_dicts(val: Any, keys: tuple[str, ...]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if not isinstance(val, Sequence) or isinstance(val, (str, bytes)):
            return out
        for item in val:
            if isinstance(item, Mapping):
                out.append({k: str(item.get(k) or "") for k in keys})
            elif isinstance(item, str) and item.strip():
                entry = {k: "" for k in keys}
                entry[keys[0]] = item.strip()
                out.append(entry)
        return out

    raw_checklist = parsed.get("live_state_and_checklist")
    checklist: list[str] = []
    if isinstance(raw_checklist, Sequence) and not isinstance(raw_checklist, (str, bytes)):
        checklist = [str(x).strip() for x in raw_checklist if str(x).strip()]
    elif isinstance(raw_checklist, str) and raw_checklist.strip():
        checklist = [raw_checklist.strip()]

    return {
        "executive_summary": str(parsed.get("executive_summary") or "").strip(),
        "behavioral_post_mortem": _coerce_list_of_dicts(
            parsed.get("behavioral_post_mortem"),
            ("failure_mode", "evidence", "turn_1_upgrade"),
        ),
        "architectural_decisions": _coerce_list_of_dicts(
            parsed.get("architectural_decisions"),
            ("decision", "rationale"),
        ),
        "rejected_dead_ends": _coerce_list_of_dicts(
            parsed.get("rejected_dead_ends"),
            ("path", "why_rejected"),
        ),
        "live_state_and_checklist": checklist,
    }


def _extract_openrouter_content(resp: Any) -> str:
    """Normalize diverse OpenRouter / test-double return shapes to text."""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, Mapping):
        if any(
            k in resp
            for k in (
                "behavioral_post_mortem",
                "architectural_decisions",
                "rejected_dead_ends",
                "executive_summary",
            )
        ):
            return json.dumps(dict(resp), ensure_ascii=False)
        choices = resp.get("choices")
        if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes)) and choices:
            first = choices[0]
            if isinstance(first, Mapping):
                msg = first.get("message")
                if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                    return msg["content"]
                if isinstance(first.get("text"), str):
                    return first["text"]
        for key in ("content", "text", "output"):
            if isinstance(resp.get(key), str):
                return resp[key]
        return json.dumps(dict(resp), ensure_ascii=False)
    for attr in ("content", "text"):
        val = getattr(resp, attr, None)
        if isinstance(val, str):
            return val
    return str(resp)


def _deterministic_s2_fallback(
    s0: Mapping[str, Any],
    reason: str,
    *,
    force_deterministic_mode: bool = False,
) -> dict[str, Any]:
    """Deterministic fallback synthesis when live S2 is disabled, unkeyed, or failed."""
    payload = build_s0_fast_lossless_handoff(s0, reason)
    if force_deterministic_mode:
        payload["fallback_mode"] = FALLBACK_MODE_DETERMINISTIC_S0_LOSSLESS
    return payload


def _run_with_daemon_timeout(
    fn: Callable[[], Any],
    timeout_seconds: float,
) -> tuple[bool, Any, BaseException | None]:
    """Execute ``fn`` in a daemon thread bounded strictly by ``timeout_seconds``."""
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    worker = threading.Thread(target=_runner, name="handoff-s2-bounded", daemon=True)
    worker.start()
    worker.join(timeout=max(0.05, float(timeout_seconds)))
    if worker.is_alive():
        return False, None, None
    if "error" in box:
        return True, None, box["error"]
    return True, box.get("value"), None


def _collect_current_md_snapshot(repo_root: Path | str | None) -> str:
    """Deterministically read ``.ops/CURRENT.md`` snapshot when ``repo_root`` is given."""
    if repo_root is None:
        return ""
    try:
        current_path = Path(repo_root) / ".ops" / "CURRENT.md"
        if current_path.is_file():
            return current_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return ""


def _sanitize_cache_cid(cid: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(cid or "").strip())
    return cleaned or "unknown"


def _try_load_prewarmed_handoff(
    repo_root: Path | str | None,
    cid: str,
    out_path: Path,
) -> dict[str, Any] | None:
    """Hydrate a verified YELLOW prewarm cache in <2s for subsequent RED rotation."""
    if repo_root is None or not cid:
        return None
    cache_dir = Path(repo_root) / ".ops" / "shifts" / "handoff_cache" / _sanitize_cache_cid(cid)
    md_src = cache_dir / "SHIFT_HANDOFF.md"
    json_src = cache_dir / "SHIFT_HANDOFF.json"
    idx_src = cache_dir / "SHIFT_HANDOFF_INDEX.json"
    if not (md_src.is_file() and json_src.is_file() and idx_src.is_file()):
        return None
    try:
        payload = json.loads(json_src.read_text(encoding="utf-8"))
        md_text = md_src.read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not md_text.strip():
        return None
    if str(payload.get("outgoing_cid") or "").strip() != cid:
        return None
    s0_cached = payload.get("s0")
    if not isinstance(s0_cached, dict):
        return None
    receipt = dict(payload.get("receipt") or {}) if isinstance(payload.get("receipt"), Mapping) else {}
    receipt["prewarm_cache_hit"] = True
    payload["receipt"] = receipt

    md_path = out_path / "SHIFT_HANDOFF.md"
    json_path = out_path / "SHIFT_HANDOFF.json"
    index_path = out_path / "SHIFT_HANDOFF_INDEX.json"
    if out_path.resolve() != cache_dir.resolve():
        md_path.write_text(md_text, encoding="utf-8")
        json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        index_path.write_text(idx_src.read_text(encoding="utf-8"), encoding="utf-8")

    return {
        "handoff_md_path": str(md_path),
        "handoff_json_path": str(json_path),
        "handoff_index_path": str(index_path),
        "handoff_markdown": md_text,
        "handoff_payload": payload,
        "receipt": receipt,
    }


_S2_MAP_REDUCE_CHAR_THRESHOLD = 450_000
_S2_MAP_CHUNK_CHARS = 180_000


def _call_s2_single_prompt(
    prompt: str,
    *,
    s2_model: str,
    openrouter_fn: Any = None,
    timeout_seconds: float = S2_ENRICHMENT_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """Send a single bounded S2 prompt via injected openrouter_fn or live OpenRouter HTTP."""
    eff_timeout = max(0.05, float(timeout_seconds))
    messages = [
        {
            "role": "system",
            "content": (
                "You synthesize lossless Fractalpus shift handoffs and concrete behavioral "
                "self-improvement post-mortems. Return valid JSON only."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    provider = {"sort": "price", "allow_fallbacks": True}

    if openrouter_fn is not None:
        def _invoke() -> Any:
            try:
                return openrouter_fn(
                    prompt=prompt,
                    messages=messages,
                    model=s2_model,
                    provider=provider,
                )
            except TypeError:
                return openrouter_fn(prompt)

        completed, raw_resp, err = _run_with_daemon_timeout(_invoke, eff_timeout)
        if not completed:
            return None, f"timeout:{eff_timeout:.1f}s"
        if err is not None:
            return None, f"error:{type(err).__name__}"
        if raw_resp is None:
            return None, "error:empty_response"
        return _extract_openrouter_content(raw_resp), "ok"

    api_key = resolve_openrouter_key()
    if not api_key:
        return None, "skipped_no_key"

    payload = {
        "model": s2_model,
        "messages": messages,
        "provider": provider,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        OPENROUTER_ENDPOINT,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": OPENROUTER_REFERER,
            "X-Title": OPENROUTER_TITLE,
        },
    )
    def _http_call() -> str:
        with urllib_request.urlopen(req, timeout=eff_timeout) as resp:
            resp_raw = resp.read().decode("utf-8", errors="replace")
        resp_obj = json.loads(resp_raw)
        return _extract_openrouter_content(resp_obj)

    completed, http_content, err = _run_with_daemon_timeout(_http_call, eff_timeout)
    if not completed:
        return None, f"timeout:{eff_timeout:.1f}s"
    if err is not None:
        if isinstance(err, TimeoutError):
            return None, f"timeout:{eff_timeout:.1f}s"
        if isinstance(err, urllib_error.URLError) and isinstance(err.reason, TimeoutError):
            return None, f"timeout:{eff_timeout:.1f}s"
        if isinstance(err, (urllib_error.URLError, json.JSONDecodeError, OSError)):
            return None, f"error:{type(err).__name__}"
        return None, f"error:{type(err).__name__}"
    if not isinstance(http_content, str):
        return None, "error:empty_response"
    return http_content, "ok"


def _invoke_s2_synthesis(
    s0: Mapping[str, Any],
    *,
    live_s2: bool,
    openrouter_fn: Any = None,
    repair_feedback: str = "",
    timeout_seconds: float = S2_ENRICHMENT_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], str, str, int]:
    """Execute bounded Gear S2 enrichment with deterministic S0 lossless fallback."""
    s2_model = _ensure_floor_suffix(_resolve_openrouter_model())
    prompt = _build_s2_prompt(s0, repair_feedback=repair_feedback)
    s2_input_chars = len(prompt)
    eff_timeout = max(0.05, min(float(timeout_seconds), S2_ENRICHMENT_TIMEOUT_SECONDS))
    deadline = time.monotonic() + eff_timeout

    if not live_s2:
        return (
            _deterministic_s2_fallback(s0, "disabled", force_deterministic_mode=True),
            "disabled",
            s2_model,
            s2_input_chars,
        )

    # Hierarchical map-reduce is only used when an injected fast openrouter_fn is supplied
    # for large transcripts; live HTTP path executes at most 1 bounded <8s optional S2 call.
    if openrouter_fn is not None and s2_input_chars > _S2_MAP_REDUCE_CHAR_THRESHOLD:
        chunks = [
            prompt[i : i + _S2_MAP_CHUNK_CHARS]
            for i in range(0, s2_input_chars, _S2_MAP_CHUNK_CHARS)
        ]

        def _map_chunk(idx_chunk: tuple[int, str]) -> tuple[int, str | None, str]:
            idx, chunk_text = idx_chunk
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                return idx, None, f"timeout:{eff_timeout:.1f}s"
            map_prompt = (
                f"MAP STAGE chunk {idx + 1}/{len(chunks)} for outgoing CID {s0.get('outgoing_cid', '')}. "
                "Extract key directives, tool errors, decisions, dead ends, and Turn-1 upgrades as JSON.\n\n"
                f"{chunk_text}"
            )
            text_out, status = _call_s2_single_prompt(
                map_prompt,
                s2_model=s2_model,
                openrouter_fn=openrouter_fn,
                timeout_seconds=remaining,
            )
            return idx, text_out, status

        with ThreadPoolExecutor(max_workers=max(1, len(chunks))) as pool:
            map_results = sorted(pool.map(_map_chunk, enumerate(chunks)), key=lambda r: r[0])

        ok_partials = [txt for _, txt, st in map_results if st == "ok" and txt]
        if not ok_partials:
            first_err = map_results[0][2] if map_results else "error:empty_map"
            is_timeout = first_err.startswith("timeout:")
            return (
                _deterministic_s2_fallback(s0, first_err, force_deterministic_mode=is_timeout),
                first_err,
                s2_model,
                s2_input_chars,
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            reason = f"timeout:{eff_timeout:.1f}s"
            return (
                _deterministic_s2_fallback(s0, reason, force_deterministic_mode=True),
                reason,
                s2_model,
                s2_input_chars,
            )

        reduce_prompt = (
            "REDUCE STAGE: Merge the following mapped JSON handoff summaries into one final "
            "lossless JSON object with keys executive_summary, behavioral_post_mortem, "
            "architectural_decisions, rejected_dead_ends, live_state_and_checklist.\n\n"
            + "\n\n---\n\n".join(ok_partials)
        )
        raw_text, status = _call_s2_single_prompt(
            reduce_prompt,
            s2_model=s2_model,
            openrouter_fn=openrouter_fn,
            timeout_seconds=remaining,
        )
        if raw_text is None:
            is_timeout = status.startswith("timeout:")
            return (
                _deterministic_s2_fallback(s0, status, force_deterministic_mode=is_timeout),
                status,
                s2_model,
                s2_input_chars,
            )
        return _parse_s2_response(raw_text), "ok_map_reduce", s2_model, s2_input_chars

    remaining = max(0.05, deadline - time.monotonic())
    raw_text, status = _call_s2_single_prompt(
        prompt,
        s2_model=s2_model,
        openrouter_fn=openrouter_fn,
        timeout_seconds=remaining,
    )
    if raw_text is None:
        force_det = status.startswith("timeout:") or status == "skipped_no_key"
        return (
            _deterministic_s2_fallback(s0, status, force_deterministic_mode=force_det),
            status,
            s2_model,
            s2_input_chars,
        )
    return _parse_s2_response(raw_text), "ok", s2_model, s2_input_chars


# ---------------------------------------------------------------------------
# Deterministic 5-Section Markdown Renderer
# ---------------------------------------------------------------------------


def _render_handoff_markdown(
    s0: Mapping[str, Any],
    s2: Mapping[str, Any],
) -> str:
    """Render all 5 mandatory sections deterministically without clipping verbatim turns."""
    lines: list[str] = [
        f"# Lossless Shift Handoff — `{s0.get('outgoing_cid', '')}`",
        "",
        f"- **Schema:** `{SCHEMA_VERSION}`",
        f"- **Anchor Digest (SHA-256):** `{s0.get('anchor_digest', '')}`",
        f"- **Total Records Harvested:** {s0.get('total_records_harvested', 0)}",
        f"- **Truncated Fields Resolved from `transcript_full.jsonl`:** {s0.get('truncated_fields_resolved_count', 0)}",
        f"- **Verbatim Founder Turns:** {s0.get('verbatim_user_turns_total', 0)}",
    ]
    if s2.get("fallback_mode"):
        lines.append(f"- **Fallback Mode:** `{s2.get('fallback_mode')}`")
        lines.append(f"- **Fallback Reason:** `{s2.get('fallback_reason') or 'unknown'}`")
    lines.append("")

    exec_summary = str(s2.get("executive_summary") or "").strip()
    if exec_summary:
        lines.extend(["> " + exec_summary.replace("\n", "\n> "), ""])

    # Section 1: Verbatim Founder Directives, Corrections & Media Ledger
    lines.extend([_MANDATORY_SECTIONS[0], ""])
    user_turns = s0.get("verbatim_user_turns", [])
    if not user_turns:
        lines.append("_No explicit USER_INPUT turns harvested._")
        lines.append("")
    else:
        for idx, turn in enumerate(user_turns, start=1):
            lines.append(
                f"### Turn {idx} — step `{turn.get('step_index')}` "
                f"(`{turn.get('created_at') or 'unknown-time'}`"
                f"{', full-resolved' if turn.get('has_truncated_resolved') else ''})"
            )
            lines.append("")
            lines.append(str(turn.get("text", "")))
            lines.append("")
            atts = turn.get("media_attachments") or []
            if atts:
                lines.append("Media attachments:")
                for att in atts:
                    lines.append(f"- `{att}`")
                lines.append("")

    media_ledger = s0.get("media_ledger") or []
    if media_ledger:
        lines.append("### Complete Media Ledger")
        lines.append("")
        for att in media_ledger:
            lines.append(f"- `{att}`")
        lines.append("")

    # Section 2: Predecessor Full-Session Behavioral Self-Improvement Post-Mortem
    lines.extend([_MANDATORY_SECTIONS[1], ""])
    post_mortem = s2.get("behavioral_post_mortem") or []
    if post_mortem:
        for idx, item in enumerate(post_mortem, start=1):
            lines.append(f"{idx}. **{item.get('failure_mode') or 'Observation'}**")
            if item.get("evidence"):
                lines.append(f"   - **Evidence:** {item.get('evidence')}")
            if item.get("turn_1_upgrade"):
                lines.append(f"   - **Turn-1 Upgrade:** {item.get('turn_1_upgrade')}")
        lines.append("")
    else:
        lines.append("_No behavioral post-mortem items recorded._")
        lines.append("")

    # Exact S0 error/hook/escaped diagnostics
    tool_errors = s0.get("tool_errors") or []
    hook_denials = s0.get("hook_denials") or []
    escaped_detections = s0.get("escaped_detections") or []
    if tool_errors or hook_denials or escaped_detections:
        lines.append("### Exact S0 Runtime Diagnostics")
        lines.append("")
        if tool_errors:
            lines.append(f"- **Tool Errors ({len(tool_errors)}):**")
            for err in tool_errors:
                lines.append(
                    f"  - step `{err.get('step_index')}` ({err.get('reason')}): {err.get('text', '')}"
                )
        if hook_denials:
            lines.append(f"- **Hook Denials ({len(hook_denials)}):**")
            for hd in hook_denials:
                lines.append(
                    f"  - step `{hd.get('step_index')}` ({', '.join(hd.get('tokens') or [])}): {hd.get('text', '')}"
                )
        if escaped_detections:
            lines.append(f"- **Escaped Detections ({len(escaped_detections)}):**")
            for ed in escaped_detections:
                lines.append(f"  - step `{ed.get('step_index')}`: {ed.get('text', '')}")
        lines.append("")

    # Section 3: Architectural Decisions, Nuance & Rejected Dead-Ends
    lines.extend([_MANDATORY_SECTIONS[2], ""])
    decisions = s2.get("architectural_decisions") or []
    if decisions:
        lines.append("### Architectural Decisions")
        lines.append("")
        for dec in decisions:
            lines.append(f"- **{dec.get('decision') or 'Decision'}:** {dec.get('rationale', '')}")
        lines.append("")
    else:
        lines.append("_No separate architectural decisions synthesized._")
        lines.append("")

    dead_ends = s2.get("rejected_dead_ends") or []
    if dead_ends:
        lines.append("### Rejected Dead-Ends")
        lines.append("")
        for de in dead_ends:
            lines.append(f"- **{de.get('path') or 'Path'}:** {de.get('why_rejected', '')}")
        lines.append("")

    # Section 4: Live Fleet / PR / GitHub Board / Daemon / Commit Truth & Checklist
    lines.extend([_MANDATORY_SECTIONS[3], ""])
    checklist = s2.get("live_state_and_checklist") or []
    if checklist:
        lines.append("### Turn-1 Execution Checklist")
        lines.append("")
        for item in checklist:
            lines.append(f"- [ ] {item}")
        lines.append("")

    active_children = s0.get("active_child_cids") or []
    if active_children:
        lines.append("### Active Child Conversation IDs")
        lines.append("")
        for child_cid in active_children:
            lines.append(f"- `{child_cid}`")
        lines.append("")

    extra_ctx = s0.get("extra_context") or {}
    current_md_snapshot = str(extra_ctx.get("current_md") or "").strip()
    if current_md_snapshot:
        lines.append("### Operational Snapshot (`.ops/CURRENT.md`)")
        lines.append("")
        lines.append(current_md_snapshot)
        lines.append("")
    if extra_ctx:
        lines.append("### Live Fleet / PR / Board / Daemon / Commit Truth")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(extra_ctx, indent=2, ensure_ascii=False))
        lines.append("```")
        lines.append("")

    # Section 5: Indexed Predecessor Transcript & Media Reference Map
    lines.extend([_MANDATORY_SECTIONS[4], ""])
    lines.append(f"- **Transcript Directory:** `{s0.get('transcript_dir') or 'unavailable'}`")
    lines.append(f"- **Total Indexed Steps:** {len(s0.get('step_index_map') or [])}")
    step_map = s0.get("step_index_map") or []
    tp = s2.get("transcript_pointers") if isinstance(s2.get("transcript_pointers"), Mapping) else {}
    first_line = tp.get("first_line")
    last_line = tp.get("last_line")
    if first_line is None or last_line is None:
        line_nums = [
            entry.get("transcript_line")
            for entry in step_map
            if isinstance(entry, Mapping)
            and isinstance(entry.get("transcript_line"), int)
            and not isinstance(entry.get("transcript_line"), bool)
            and entry.get("transcript_line") > 0
        ]
        if line_nums:
            first_line = min(line_nums)
            last_line = max(line_nums)
    if first_line is not None and last_line is not None:
        lines.append(f"- **Transcript Line Range:** `{first_line}`–`{last_line}`")
    lines.append("")
    if step_map:
        lines.append("| Step | Type | Source | Line | Full Override | Created At |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for entry in step_map:
            lines.append(
                f"| `{entry.get('step_index')}` | `{entry.get('type')}` | "
                f"`{entry.get('source')}` | {entry.get('transcript_line')} | "
                f"{'yes' if entry.get('has_full_override') else 'no'} | "
                f"`{entry.get('created_at')}` |"
            )
        lines.append("")

    anchors = s0.get("anchors") or {}
    if anchors:
        lines.append("### Irreducible Anchor Index")
        lines.append("")
        for cat, vals in anchors.items():
            if vals:
                lines.append(f"- **{cat} ({len(vals)}):** " + ", ".join(f"`{v}`" for v in vals))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# 4. Gear S1 — Hosted Jev Semantic Fidelity Gate
# ---------------------------------------------------------------------------


def _count_verbatim_preserved(s0: Mapping[str, Any], handoff_markdown: str) -> tuple[int, int]:
    turns = s0.get("verbatim_user_turns") or []
    total = len(turns)
    preserved = 0
    for turn in turns:
        text = str(turn.get("text", ""))
        if not text or text in handoff_markdown:
            preserved += 1
    return preserved, total


def _extract_jev_call_id(res: Any) -> str | None:
    if res is None:
        return None
    for attr in ("call_id", "request_id"):
        val = getattr(res, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if isinstance(res, Mapping):
        for key in ("call_id", "request_id"):
            val = res.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    raw = getattr(res, "raw_decision", None)
    if isinstance(raw, Mapping):
        for key in ("call_id", "request_id"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif raw is not None:
        for attr in ("call_id", "request_id"):
            val = getattr(raw, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _unwrap_jev_scalar(val: Any) -> Any:
    """Unwrap hosted Jev typed answer envelopes (noul/choice/score)."""
    if isinstance(val, Mapping):
        for key in ("noul", "choice", "score", "probability", "value"):
            if key in val and val[key] is not None:
                return val[key]
    return val


def _extract_s1_answer_map(res: Any) -> dict[str, Any]:
    raw_answer: Any = None
    if isinstance(res, Mapping):
        raw_answer = res.get("answer") if "answer" in res else res
    else:
        raw_answer = getattr(res, "answer", None)
    if not isinstance(raw_answer, Mapping):
        return {}
    nested = raw_answer.get("answers")
    source_map = nested if isinstance(nested, Mapping) else raw_answer
    return {str(k): _unwrap_jev_scalar(v) for k, v in source_map.items()}


def _build_s1_questions() -> list[dict[str, Any]]:
    return [
        {
            "id": "founder_directives_preserved",
            "type": "noul",
            "instructions": (
                "Does the synthesized handoff preserve 100% of the Founder's verbatim directives, "
                "constraints, and corrections from the session harvest?"
            ),
        },
        {
            "id": "active_blockers_preserved",
            "type": "noul",
            "instructions": (
                "Are all active blockers, tool errors, and hook denials from the session harvest "
                "faithfully preserved in the synthesized handoff?"
            ),
        },
        {
            "id": "escaped_detections_addressed",
            "type": "noul",
            "instructions": (
                "Are all HUMAN_INTERVENTION_ESCAPED_DETECTION events (if any) addressed with "
                "concrete Turn-1 behavioral upgrades?"
            ),
        },
        {
            "id": "semantic_fidelity_score",
            "type": "score",
            "instructions": (
                "Rate the overall semantic fidelity and completeness of the synthesized handoff "
                "capsule relative to the full predecessor session."
            ),
            "criteria": [
                "0: Critical Founder directives, blockers, or escaped detections are missing.",
                "1: Major omissions or flattening of nuance.",
                "2: Partial preservation; actionable but incomplete.",
                "3: Strong preservation with minor gaps.",
                "4: Complete lossless preservation with concrete Turn-1 upgrades.",
            ],
        },
        {
            "id": "fidelity_verdict",
            "type": "choice",
            "instructions": (
                "Choose 'pass' if the handoff is faithful and actionable, or 'repair' if any "
                "directive, blocker, or escaped detection is missing or distorted."
            ),
            "criteria": {
                "pass": "Handoff faithfully preserves Founder directives, active blockers, and concrete Turn-1 upgrades.",
                "repair": "One or more directives, blockers, or escaped detections are missing, flattened, or distorted.",
            },
        },
    ]


def _coerce_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _build_s1_state_payload(
    s0: Mapping[str, Any],
    s2: Mapping[str, Any],
    *,
    handoff_markdown: str = "",
) -> dict[str, Any]:
    """Build a crisp Jev-sized state payload covering all directives, blockers & upgrades."""
    empirical = HandoffFidelityVerifier().verify(
        s0=s0,
        handoff_markdown=handoff_markdown,
    )
    user_turns = s0.get("verbatim_user_turns") or []
    directive_digest: list[dict[str, Any]] = []
    for idx, t in enumerate(user_turns, start=1):
        txt = str(t.get("text", "")).strip()
        directive_digest.append(
            {
                "turn": idx,
                "step_index": t.get("step_index"),
                "media_count": len(t.get("media_attachments") or []),
                "directive_excerpt": _redact_for_egress(txt[:600]),
            }
        )

    tool_errors_digest = [
        {
            "step_index": e.get("step_index"),
            "reason": e.get("reason"),
            "excerpt": _redact_for_egress(str(e.get("text", ""))[:300]),
        }
        for e in (s0.get("tool_errors") or [])
    ]
    hook_denials_digest = [
        {
            "step_index": h.get("step_index"),
            "tokens": h.get("tokens") or [],
            "excerpt": _redact_for_egress(str(h.get("text", ""))[:300]),
        }
        for h in (s0.get("hook_denials") or [])
    ]
    escaped_digest = [
        {
            "step_index": e.get("step_index"),
            "excerpt": _redact_for_egress(str(e.get("text", ""))[:400]),
        }
        for e in (s0.get("escaped_detections") or [])
    ]
    pm_digest = [
        {
            "failure_mode": str(p.get("failure_mode") or "")[:200],
            "turn_1_upgrade": str(p.get("turn_1_upgrade") or "")[:300],
        }
        for p in (s2.get("behavioral_post_mortem") or [])
    ]

    return {
        "outgoing_cid": s0.get("outgoing_cid", ""),
        "verbatim_user_turns_total": len(user_turns),
        "verbatim_directives_embedded_in_section_1": empirical.passed,
        "empirical_fidelity": empirical.to_dict(),
        "verbatim_directives": directive_digest,
        "tool_errors_count": len(tool_errors_digest),
        "tool_errors": tool_errors_digest,
        "hook_denials_count": len(hook_denials_digest),
        "hook_denials": hook_denials_digest,
        "escaped_detections_count": len(escaped_digest),
        "escaped_detections": escaped_digest,
        "capsule_executive_summary": _redact_for_egress(str(s2.get("executive_summary") or "")[:2000]),
        "behavioral_post_mortem_count": len(pm_digest),
        "behavioral_post_mortem": pm_digest,
        "architectural_decisions_count": len(s2.get("architectural_decisions") or []),
        "rejected_dead_ends_count": len(s2.get("rejected_dead_ends") or []),
        "live_checklist_count": len(s2.get("live_state_and_checklist") or []),
    }


def _run_s1_fidelity_gate(
    s0: Mapping[str, Any],
    s2: Mapping[str, Any],
    *,
    handoff_markdown: str = "",
    live_s1: bool,
    jev_ask_pack_fn: Any = None,
) -> dict[str, Any]:
    """Run Gear S1 hosted Jev semantic fidelity gate."""
    if not live_s1:
        return {
            "status": "disabled",
            "call_id": None,
            "answers": {},
            "needs_repair": False,
            "repair_reasons": [],
            "passed": True,
        }

    jev_model = _resolve_jev_model()
    questions = _build_s1_questions()
    state_payload = _build_s1_state_payload(s0, s2, handoff_markdown=handoff_markdown)

    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

        res = ask_s1_pack(
            state_payload,
            questions,
            model=jev_model,
            caller_scope=S1_GATE_SCOPE,
            ask_pack_fn=jev_ask_pack_fn,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": f"error:{type(exc).__name__}",
            "call_id": None,
            "answers": {},
            "needs_repair": False,
            "repair_reasons": [],
            "passed": False,
        }

    status = str(getattr(res, "status", None) or (res.get("status") if isinstance(res, Mapping) else "unknown"))
    call_id = _extract_jev_call_id(res)
    answers = _extract_s1_answer_map(res)

    if status == "skipped_no_key":
        return {
            "status": status,
            "call_id": call_id,
            "answers": answers,
            "needs_repair": False,
            "repair_reasons": [],
            "passed": True,
        }

    repair_reasons: list[str] = []
    verdict = str(answers.get("fidelity_verdict") or "").strip().lower()
    if verdict == "repair":
        repair_reasons.append("fidelity_verdict==repair")

    fd_prob = _coerce_float(answers.get("founder_directives_preserved"))
    if fd_prob is not None and fd_prob < 0.70:
        repair_reasons.append(f"founder_directives_preserved={fd_prob:.3f}<0.70")

    ab_prob = _coerce_float(answers.get("active_blockers_preserved"))
    if ab_prob is not None and ab_prob < 0.70:
        repair_reasons.append(f"active_blockers_preserved={ab_prob:.3f}<0.70")

    needs_repair = bool(repair_reasons)
    passed = not needs_repair

    return {
        "status": status,
        "call_id": call_id,
        "answers": answers,
        "needs_repair": needs_repair,
        "repair_reasons": repair_reasons,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# 5. Public API Contract & CLI
# ---------------------------------------------------------------------------


def synthesize_lossless_shift_handoff(
    outgoing_cid: str,
    output_dir: Path | str | None = None,
    *,
    transcript_dir: Path | str | None = None,
    extra_context: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
    live_s2: bool = True,
    live_s1: bool = True,
    jev_ask_pack_fn: Any = None,
    openrouter_fn: Any = None,
    s2_timeout_s: float = S2_ENRICHMENT_TIMEOUT_SECONDS,
    use_prewarm_cache: bool = True,
) -> dict[str, Any]:
    """Run fast bounded (<10s live) lossless handoff: S0 harvest + <=1 optional <8s S2 call."""
    t_start = time.perf_counter()
    cid = str(outgoing_cid or "").strip()

    if output_dir is None:
        out_path = Path.cwd() / ".ops" / "handoffs" / cid
    else:
        out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # Fast RED rotation path: reuse verified YELLOW prewarm S0 cache when available.
    is_live_http_path = openrouter_fn is None and jev_ask_pack_fn is None
    if use_prewarm_cache and is_live_http_path and repo_root is not None and not extra_context:
        cached = _try_load_prewarmed_handoff(repo_root, cid, out_path)
        if cached is not None:
            cached["receipt"]["latency_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
            return cached

    merged_extra: dict[str, Any] = dict(extra_context) if isinstance(extra_context, Mapping) else {}
    if repo_root is not None:
        current_md = _collect_current_md_snapshot(repo_root)
        if current_md:
            merged_extra.setdefault("current_md", current_md)
        try:
            merged_extra.setdefault("ground_truth", collect_handoff_ground_truth(repo_root))
        except (OSError, RuntimeError, TypeError, ValueError):
            merged_extra.setdefault("ground_truth", {})

    # Gear S0: Always-first <1s deterministic lossless harvest.
    s0 = harvest_session_s0(
        cid,
        transcript_dir=transcript_dir,
        extra_context=merged_extra or None,
    )

    eff_s2_timeout = max(0.05, min(float(s2_timeout_s), S2_ENRICHMENT_TIMEOUT_SECONDS))

    # Gear S2: At most 1 single bounded <8s optional enrichment call on live HTTP path.
    s2, s2_status, s2_model, s2_input_chars = _invoke_s2_synthesis(
        s0,
        live_s2=live_s2,
        openrouter_fn=openrouter_fn,
        timeout_seconds=eff_s2_timeout,
    )
    handoff_markdown = _render_handoff_markdown(s0, s2)

    # Skip blocking S1 / repair / re-check round-trips on live HTTP path so total stays <10s.
    effective_live_s1 = bool(live_s1 and not is_live_http_path)

    # Gear S1: Semantic Fidelity Gate (only when test double / injected path is active).
    s1_result = _run_s1_fidelity_gate(
        s0,
        s2,
        handoff_markdown=handoff_markdown,
        live_s1=effective_live_s1,
        jev_ask_pack_fn=jev_ask_pack_fn,
    )

    # Up to 1 targeted S2 repair pass when S1 flags failing axes and injected doubles are active.
    repair_passes = 0
    if s1_result["needs_repair"] and live_s2 and not is_live_http_path:
        repair_passes = 1
        repair_feedback = (
            "The S1 semantic fidelity gate requested repair on the following axes: "
            + ", ".join(s1_result["repair_reasons"])
            + ". Ensure 100% of Founder directives, active blockers, tool errors, hook denials, "
            "and escaped detections are faithfully captured with concrete Turn-1 upgrades."
        )
        s2, s2_status, s2_model, s2_input_chars = _invoke_s2_synthesis(
            s0,
            live_s2=True,
            openrouter_fn=openrouter_fn,
            repair_feedback=repair_feedback,
            timeout_seconds=eff_s2_timeout,
        )
        handoff_markdown = _render_handoff_markdown(s0, s2)
        s1_result = _run_s1_fidelity_gate(
            s0,
            s2,
            handoff_markdown=handoff_markdown,
            live_s1=effective_live_s1,
            jev_ask_pack_fn=jev_ask_pack_fn,
        )

    verbatim_preserved, verbatim_total = _count_verbatim_preserved(s0, handoff_markdown)
    all_verbatim_ok = verbatim_preserved == verbatim_total
    fidelity_passed = bool(all_verbatim_ok and s1_result["passed"])

    latency_ms = round((time.perf_counter() - t_start) * 1000.0, 3)

    receipt: dict[str, Any] = {
        "s0_ms": float(s0["s0_ms"]),
        "jev_call_id": s1_result["call_id"],
        "s2_model": s2_model,
        "s2_input_chars": int(s2_input_chars),
        "verbatim_user_turns_preserved": int(verbatim_preserved),
        "verbatim_user_turns_total": int(verbatim_total),
        "behavioral_upgrades_count": len(s2.get("behavioral_post_mortem") or []),
        "fidelity_passed": fidelity_passed,
        "s1_status": str(s1_result["status"]),
        "s2_status": str(s2_status),
        "fallback_mode": s2.get("fallback_mode") or None,
        "fallback_reason": s2.get("fallback_reason") or "",
        "prewarm_cache_hit": False,
        "repair_passes": int(repair_passes),
        "anchor_digest": str(s0["anchor_digest"]),
        "total_records_harvested": int(s0["total_records_harvested"]),
        "truncated_fields_resolved_count": int(s0["truncated_fields_resolved_count"]),
        "tool_errors_count": len(s0.get("tool_errors") or []),
        "hook_denials_count": len(s0.get("hook_denials") or []),
        "escaped_detections_count": len(s0.get("escaped_detections") or []),
        "latency_ms": float(latency_ms),
    }

    handoff_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "outgoing_cid": cid,
        "s0": {
            "transcript_dir": s0.get("transcript_dir"),
            "total_records_harvested": s0.get("total_records_harvested"),
            "truncated_fields_resolved_count": s0.get("truncated_fields_resolved_count"),
            "verbatim_user_turns": s0.get("verbatim_user_turns"),
            "media_ledger": s0.get("media_ledger"),
            "tool_errors": s0.get("tool_errors"),
            "hook_denials": s0.get("hook_denials"),
            "escaped_detections": s0.get("escaped_detections"),
            "planner_actions": s0.get("planner_actions"),
            "active_child_cids": s0.get("active_child_cids"),
            "anchors": s0.get("anchors"),
            "anchor_digest": s0.get("anchor_digest"),
            "step_index_map": s0.get("step_index_map"),
            "extra_context": s0.get("extra_context"),
        },
        "s2": s2,
        "s1": {
            "status": s1_result["status"],
            "call_id": s1_result["call_id"],
            "answers": s1_result["answers"],
            "repair_reasons": s1_result["repair_reasons"],
            "passed": s1_result["passed"],
        },
        "receipt": receipt,
    }

    if repo_root is not None:
        reap_orphaned_staleness_locks(Path(repo_root) / ".ops")

    md_path = out_path / "SHIFT_HANDOFF.md"
    json_path = out_path / "SHIFT_HANDOFF.json"
    index_path = out_path / "SHIFT_HANDOFF_INDEX.json"
    handoff_markdown = cap_handoff_markdown(handoff_markdown, max_bytes=MAX_HANDOFF_MD_BYTES)
    handoff_payload = cap_handoff_json_payload(handoff_payload, max_bytes=MAX_HANDOFF_JSON_BYTES)
    md_path.write_text(handoff_markdown, encoding="utf-8")
    json_path.write_text(
        json.dumps(handoff_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "ShiftHandoffIndexV1",
                "outgoing_cid": cid,
                "total_steps": len(s0.get("step_index_map") or []),
                "step_index_map": s0.get("step_index_map") or [],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "handoff_md_path": str(md_path),
        "handoff_json_path": str(json_path),
        "handoff_index_path": str(index_path),
        "handoff_markdown": handoff_markdown,
        "handoff_payload": handoff_payload,
        "receipt": receipt,
    }


def run_shift_rotation_e2e_crucible(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Lazily delegate to ``fractalpus.crucibles.shift_rotation_e2e_crucible``."""
    from fractalpus.crucibles.shift_rotation_e2e_crucible import (
        run_shift_rotation_e2e_crucible as _run_crucible,
    )

    return _run_crucible(*args, **kwargs)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.consolidation.full_session_handoff_organ",
        description="3-Gear Autonomic Full-Session Lossless Handoff & Behavioral Self-Improvement Organ",
    )
    parser.add_argument("--cid", default=None, help="Outgoing conversation ID")
    parser.add_argument("--out-dir", default=None, help="Output directory for SHIFT_HANDOFF.{md,json}")
    parser.add_argument("--transcript-dir", default=None, help="Explicit directory containing transcript.jsonl")
    parser.add_argument("--extra-context-json", default=None, help="Path to JSON file with live extra context")
    parser.add_argument("--no-live-s2", action="store_true", help="Disable live OpenRouter S2 call")
    parser.add_argument("--no-live-s1", action="store_true", help="Disable live Jev S1 fidelity gate")
    parser.add_argument(
        "--run-crucible",
        action="store_true",
        help="Run the 4-stage shift-rotation E2E crucible and exit 0/1 based on ok.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    extra_context: dict[str, Any] | None = None
    if args.extra_context_json:
        ctx_path = Path(args.extra_context_json)
        raw_ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
        if isinstance(raw_ctx, dict):
            extra_context = raw_ctx

    if args.run_crucible:
        crucible_kwargs: dict[str, Any] = {
            "transcript_dir": args.transcript_dir,
            "output_dir": args.out_dir,
            "live_s2": not args.no_live_s2,
            "live_s1": not args.no_live_s1,
            "extra_context": extra_context,
        }
        if args.cid:
            crucible_kwargs["outgoing_cid"] = args.cid
        crucible_result = run_shift_rotation_e2e_crucible(**crucible_kwargs)
        print(json.dumps(crucible_result, ensure_ascii=False))
        return 0 if crucible_result.get("ok") else 1

    if not args.cid or not args.out_dir:
        parser.error("--cid and --out-dir are required unless --run-crucible is specified")

    result = synthesize_lossless_shift_handoff(
        args.cid,
        args.out_dir,
        transcript_dir=args.transcript_dir,
        extra_context=extra_context,
        live_s2=not args.no_live_s2,
        live_s1=not args.no_live_s1,
    )
    print(json.dumps(result["receipt"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
