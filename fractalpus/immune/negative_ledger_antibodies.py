"""Fast negative-ledger antibody mining, compilation, persistence, and gating.

Pure Python 3.10+ stdlib module with zero network calls and sub-millisecond
predicate checks over dispatch and pre-PR contexts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

try:
    from fractalpus.jev_cells.cache_keys import scrub_egress_text as _scrub_egress_text
except Exception:  # pragma: no cover - optional reuse fallback
    _scrub_egress_text = None

_ORGAN_ID = "fractalpus.immune.negative_ledger_antibodies"

_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {"ok", "passed", "merged", "completed", "success"}
)
_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"superseded", "quarantined", "expired", "hardened_by_test"}
)
_LIFECYCLE_EVENTS: frozenset[str] = frozenset(
    {"hit", "prevented", "harden", "supersede", "quarantine", "expire"}
)
_BLOCK_SEVERITIES: frozenset[str] = frozenset({"block", "critical", "error"})
_TRUE_STRINGS: frozenset[str] = frozenset({"true", "1", "yes", "on"})
_NEGATED_CMD_MARKERS: tuple[str, ...] = (
    "never run",
    "do not run",
    "don't run",
    "deleted command",
    "removed command",
)

# Secret / local-path redaction patterns (kept strictly idempotent).
# Windows profile matcher supports spaces/surnames in user home segments.
_WIN_USER_PATH_RE = re.compile(
    r"(?i)([A-Z]:[\\/]+Users[\\/]+)([^\\/\r\n\"'&;,\]\)]+)(?=[\\/\r\n\"'&;,\]\)]|$)"
)
_POSIX_USER_PATH_RE = re.compile(
    r"(/(?:Users|home)/)([^/\r\n\"'&;,\]\)]+)(?=[/\r\n\"'&;,\]\)]|$)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)[^\s\"'&;,\]\)]+")
_PREFIX_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{10,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{16,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{8,})\b"
)
_URI_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@'\"<>]+@)")
_CLI_SECRET_RE = re.compile(
    r"(?i)(--(?:password|passwd|token|secret|api[-_]key|client[-_]secret|"
    r"access[-_]token|refresh[-_]token|auth[-_]token|private[-_]key)(?:\s+|=))"
    r"(?:(['\"])([^'\"\r\n]+)\2|(\[REDACTED\]|[^\s'\"&;,\])\}]+))"
)
_SECRET_KEY_ALT = (
    r"client_?secret|access_?token|auth_?token|refresh_?token|private_?key|"
    r"api_?key|apikey|token|secret|password|passwd"
)
_QUOTED_KV_SECRET_RE = re.compile(
    rf"(?i)(['\"]?\b(?:{_SECRET_KEY_ALT})\b['\"]?\s*[:=]\s*)(['\"])([^'\"\r\n]+)\2"
)
_KV_SECRET_RE = re.compile(
    rf"(?i)\b({_SECRET_KEY_ALT})\s*[:=]\s*(\[REDACTED\]|[^\s\"'&;,\]\)\}}]+)"
)
_DOTENV_ASSIGN_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|DSN|URI)[A-Z0-9_]*)\s*=\s*"
    r"(?:(['\"])([^'\"\r\n]+)\2|(\[REDACTED\]|[^\s'\"&;,\])\}]+))"
)
_GLOB_CHARS_RE = re.compile(r"[*?\[\]]")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9_.-]+")

# Root-cause normalization patterns (pure-stdlib, deterministic).
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[tT ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[zZ]|[+-]\d{2}:?\d{2})?\b"
)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_SHIFT_MARKER_RE = re.compile(r"\b(?:shift[\s_-]*\d+|s\d+)\b", re.IGNORECASE)
_LINE_WORD_RE = re.compile(
    r"\bline\s+\d+(?:\s*,?\s*(?:col|column)\s+\d+)?\b", re.IGNORECASE
)
_LINE_COLON_RE = re.compile(r":\d+(?::\d+)?\b")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_root_cause_text(text: str) -> str:
    """Normalize volatile tokens in error/friction text for cross-shift deduplication.

    Normalizes ISO timestamps, hex memory addresses, line/column numbers,
    shift markers (e.g. ``shift 26``, ``s14``), and Windows/POSIX path separators
    while preserving error classes, message semantics, and file stems.
    """
    if not text:
        return ""
    out = str(text).strip().replace("\\", "/").lower()
    out = _ISO_TS_RE.sub("<ts>", out)
    out = _HEX_ADDR_RE.sub("<hex>", out)
    out = _SHIFT_MARKER_RE.sub("<shift>", out)
    out = _LINE_WORD_RE.sub("line <n>", out)
    out = _LINE_COLON_RE.sub(":<n>", out)
    out = _WHITESPACE_RE.sub(" ", out).strip()
    return out


def normalize_root_cause_fingerprint(text: str) -> str:
    """Return a deterministic SHA-256 prefix fingerprint for normalized root-cause text."""
    normalized = normalize_root_cause_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def _redact_cli_secret(match: re.Match[str]) -> str:
    prefix = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{prefix}{quote}[REDACTED]{quote}"
    return f"{prefix}[REDACTED]"


def _redact_dotenv_match(match: re.Match[str]) -> str:
    key = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{key}={quote}[REDACTED]{quote}"
    return f"{key}=[REDACTED]"


def scrub_local_paths_and_secrets(text: str) -> str:
    """Redact local user paths, credentials, tokens, CLI flags, URIs, and .env assignments.

    Strictly idempotent: ``scrub_local_paths_and_secrets(scrub_local_paths_and_secrets(x)) ==
    scrub_local_paths_and_secrets(x)``.
    """
    if not text:
        return ""
    out = str(text)

    # Replace OS home paths first so spaced usernames are handled cleanly before
    # delegating to scrub_egress_text.
    userprofile = os.environ.get("USERPROFILE", "")
    if userprofile:
        out = out.replace(userprofile, "<USERPROFILE>")
        out = out.replace(userprofile.replace("\\", "/"), "<USERPROFILE>")
    try:
        home_str = str(Path.home())
        if home_str:
            out = out.replace(home_str, "<USERPROFILE>")
            out = out.replace(home_str.replace("\\", "/"), "<USERPROFILE>")
    except Exception:
        pass
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)

    out = _URI_CRED_RE.sub(r"\1[REDACTED]@", out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _PREFIX_TOKEN_RE.sub("[REDACTED]", out)
    out = _CLI_SECRET_RE.sub(_redact_cli_secret, out)
    out = _DOTENV_ASSIGN_RE.sub(_redact_dotenv_match, out)
    out = _QUOTED_KV_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}", out
    )
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)

    if _scrub_egress_text is not None:
        out = _scrub_egress_text(out)
    return out


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(value) and value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return False


def _parse_non_negative_int(value: Any, *, field_name: str, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc
    if parsed < 0:
        raise ValueError(f"{field_name} cannot be negative")
    return parsed


def _validate_optional_finite_float(value: Any, *, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite")
    return parsed


def _norm_path(value: str) -> str:
    cleaned = scrub_local_paths_and_secrets(value).strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _fast_norm_path(value: str) -> str:
    cleaned = value.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lower()


def _norm_str(value: Any, *, scrub: bool = True) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return scrub_local_paths_and_secrets(text) if scrub else text


def _norm_tuple(
    value: Any,
    *,
    lower: bool = False,
    is_path: bool = False,
    scrub: bool = True,
) -> tuple[str, ...]:
    if value is None:
        return ()
    raw_items: Iterable[Any]
    if isinstance(value, str):
        raw_items = (value,)
    elif isinstance(value, (bytes, bytearray)):
        raw_items = (value.decode("utf-8", errors="replace"),)
    elif isinstance(value, Iterable):
        raw_items = value
    else:
        raw_items = (value,)

    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        text = str(item).strip()
        if not text:
            continue
        if is_path:
            text = _norm_path(text)
        elif scrub:
            text = scrub_local_paths_and_secrets(text)
        if lower:
            text = text.lower()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(sorted(result))


def _filter_active_commands(raw_items: Iterable[Any]) -> list[str]:
    kept: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        text = str(item).strip()
        if not text:
            continue
        # Skip removed diff lines ("- cmd") or negated guidance lines.
        if text.startswith("- ") or text.startswith("-\t"):
            continue
        if len(text) > 2 and text[0] == "-" and text[1].isalpha() and " " in text and not text.startswith("--"):
            continue
        low = text.lower()
        if any(marker in low for marker in _NEGATED_CMD_MARKERS):
            continue
        kept.append(text)
    return kept


def _first_present(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, "", [], ()):
            return record[key]
    return None


def _collect_items(record: Mapping[str, Any], *keys: str) -> list[Any]:
    items: list[Any] = []
    for key in keys:
        val = record.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, (str, bytes, bytearray)):
            items.append(val)
        elif isinstance(val, Iterable) and not isinstance(val, Mapping):
            items.extend(val)
        else:
            items.append(val)
    return items


def _compute_signature_key(
    *,
    file_patterns: tuple[str, ...],
    command_patterns: tuple[str, ...],
    error_patterns: tuple[str, ...],
    anti_pattern_tags: tuple[str, ...],
    subsystem: str,
) -> str:
    payload = {
        "file_patterns": sorted(normalize_root_cause_text(fp) for fp in file_patterns),
        "command_patterns": sorted(normalize_root_cause_text(cp) for cp in command_patterns),
        "error_patterns": sorted(normalize_root_cause_text(ep) for ep in error_patterns),
        "anti_pattern_tags": sorted(normalize_root_cause_text(tp) for tp in anti_pattern_tags),
        "subsystem": normalize_root_cause_text(subsystem),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _compute_antibody_id(signature_key: str) -> str:
    digest = hashlib.sha256(signature_key.encode("utf-8")).hexdigest()[:16]
    return f"ab-{digest}"


def _extract_record_id(record: Mapping[str, Any]) -> str:
    raw = _first_present(record, "scar_id", "entry_id", "id", "entry_sha256", "receipt_id")
    return str(raw).strip() if raw is not None else ""


def _is_auto_revert_record(record: Mapping[str, Any]) -> bool:
    for flag_key in ("is_auto_revert", "auto_revert", "reverted"):
        if flag_key in record and _parse_bool_flag(record.get(flag_key)):
            return True
    for text_key in ("event", "type", "action", "verdict", "outcome", "status", "reason", "source"):
        val = record.get(text_key)
        if isinstance(val, str) and "auto_revert" in val.lower():
            return True
    return False


def _is_inactive_lifecycle_record(record: Mapping[str, Any], *, now_dt: datetime) -> bool:
    if _parse_bool_flag(record.get("quarantined")):
        return True
    status = str(record.get("status") or "").strip().lower()
    if status in _INACTIVE_STATUSES:
        return True
    if _norm_str(record.get("superseded_by"), scrub=False) or _norm_str(
        record.get("invalid_at"), scrub=False
    ):
        return True
    raw_vt = record.get("valid_to") or record.get("expires_utc")
    if raw_vt:
        vt_dt = _parse_iso_utc(raw_vt)
        if vt_dt is None or vt_dt <= now_dt:
            return True
    state = str(record.get("antibody_state") or "").strip().lower()
    if state and state != "active":
        return True
    return False


def _should_skip_trajectory(record: Mapping[str, Any]) -> bool:
    if _is_auto_revert_record(record):
        return False
    status = str(record.get("status") or record.get("outcome") or "").strip().lower()
    return status in _SUCCESS_STATUSES


def _normalize_entry_from_mapping(
    record: Mapping[str, Any],
    *,
    source: str,
    index: int,
    now_dt: datetime | None = None,
) -> NegativeLedgerEntry | None:
    eff_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if _is_inactive_lifecycle_record(record, now_dt=eff_now):
        return None
    if _should_skip_trajectory(record):
        return None

    # Validate optional numeric fields (reject bool / NaN / Inf / overflow).
    if "e_value" in record:
        _validate_optional_finite_float(record.get("e_value"), field_name="e_value")
    if "alpha" in record:
        _validate_optional_finite_float(record.get("alpha"), field_name="alpha")

    is_auto_revert = _is_auto_revert_record(record)
    file_patterns = _norm_tuple(
        _collect_items(record, "file_patterns", "files", "changed_files", "owned_globs", "paths", "file"),
        is_path=True,
    )
    raw_commands = _collect_items(record, "command_patterns", "commands", "command", "cmd", "tools", "tool")
    command_patterns = _norm_tuple(_filter_active_commands(raw_commands), lower=True)

    error_items = _collect_items(
        record,
        "error_patterns",
        "errors",
        "error",
        "error_text",
        "stderr",
        "exception",
        "critical_regressions",
    )
    error_patterns = _norm_tuple(error_items, lower=True)

    tag_items = _collect_items(
        record,
        "anti_pattern_tags",
        "tags",
        "labels",
        "anti_patterns",
        "candidate_sha",
        "candidate_ref",
        "critical_regressions",
    )
    anti_pattern_tags = _norm_tuple(tag_items, lower=True)

    subsystem = _norm_str(_first_present(record, "subsystem", "domain", "component", "area")).lower()
    summary = _norm_str(
        _first_present(record, "summary", "reason", "description", "title", "message")
        or (error_patterns[0] if error_patterns else "")
    )
    safe_alternative = _norm_str(
        _first_present(record, "safe_alternative", "remediation", "fix", "mitigation", "recommendation")
        or "Inspect prior failure receipt and apply a verified alternative approach."
    )
    raw_severity = _norm_str(_first_present(record, "severity", "level")).lower()
    if is_auto_revert or raw_severity in _BLOCK_SEVERITIES:
        severity = "block"
    else:
        severity = "warn"

    receipt_id = _norm_str(
        _first_present(record, "entry_sha256", "receipt_id", "id", "entry_id", "run_id")
    )
    created_at = (
        _norm_str(_first_present(record, "created_at", "timestamp_utc", "timestamp", "ts"))
        or _utc_now_iso()
    )

    sig_input = _first_present(record, "signature_key", "signature")
    if isinstance(sig_input, str) and sig_input.strip():
        signature_key = scrub_local_paths_and_secrets(sig_input.strip())
    else:
        signature_key = _compute_signature_key(
            file_patterns=file_patterns,
            command_patterns=command_patterns,
            error_patterns=error_patterns,
            anti_pattern_tags=anti_pattern_tags,
            subsystem=subsystem,
        )

    raw_entry_id = _first_present(record, "entry_id", "id", "scar_id")
    if isinstance(raw_entry_id, str) and raw_entry_id.strip():
        entry_id = scrub_local_paths_and_secrets(raw_entry_id.strip())
    else:
        seed = f"{source}:{index}:{signature_key}:{receipt_id}"
        entry_id = f"nle-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"

    return NegativeLedgerEntry(
        entry_id=entry_id,
        source=source,
        signature_key=signature_key,
        file_patterns=file_patterns,
        command_patterns=command_patterns,
        error_patterns=error_patterns,
        anti_pattern_tags=anti_pattern_tags,
        subsystem=subsystem,
        summary=summary,
        safe_alternative=safe_alternative,
        is_auto_revert=is_auto_revert,
        severity=severity,
        receipt_id=receipt_id,
        created_at=created_at,
    )


def _match_file_pattern(path: str, pattern: str) -> bool:
    p_low = pattern.lower()
    f_low = path.lower()
    if not p_low or not f_low:
        return False
    if _GLOB_CHARS_RE.search(p_low):
        return fnmatch.fnmatchcase(f_low, p_low)
    return f_low == p_low or f_low.endswith(f"/{p_low}")


def _match_command_pattern(haystack: str, pattern: str) -> bool:
    p_low = pattern.strip().lower()
    h_low = haystack.strip().lower()
    if not p_low or not h_low:
        return False
    if h_low == p_low:
        return True
    # Strict token-boundary match so "go test" never matches "cargo test".
    regex = rf"(?<![a-z0-9_/-]){re.escape(p_low)}(?![a-z0-9_/-])"
    return re.search(regex, h_low) is not None


def _extract_context_fields(
    context: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], str, str, frozenset[str], frozenset[str], str]:
    files = tuple(
        _fast_norm_path(str(x))
        for x in _collect_items(context, "files", "changed_files", "owned_globs", "paths", "file")
        if str(x).strip()
    )
    commands = tuple(
        str(x).strip().lower()
        for x in _collect_items(context, "commands", "command", "cmd", "tools", "tool")
        if str(x).strip()
    )
    text_parts = [
        str(context[k]).strip().lower()
        for k in (
            "brief",
            "description",
            "diff",
            "title",
            "summary",
            "proposal",
            "patch",
            "reason",
            "candidate_ref",
            "candidate_sha",
        )
        if context.get(k)
    ]
    text = "\n".join(text_parts)
    error_parts = [
        str(x).strip().lower()
        for x in _collect_items(
            context, "error", "error_text", "stderr", "traceback", "exception", "critical_regressions"
        )
        if str(x).strip()
    ]
    error_text = "\n".join(error_parts)
    tags = frozenset(
        str(x).strip().lower()
        for x in _collect_items(
            context,
            "tags",
            "anti_pattern_tags",
            "labels",
            "candidate_sha",
            "candidate_ref",
            "critical_regressions",
            "entry_sha256",
        )
        if str(x).strip()
    )
    text_tokens = frozenset(tok for tok in _WORD_SPLIT_RE.split(text) if tok)
    subsystem = str(
        _first_present(context, "subsystem", "domain", "component", "area") or ""
    ).strip().lower()
    return files, commands, text, error_text, tags, text_tokens, subsystem


def _clause_matches_extracted(
    fp_norm: tuple[str, ...],
    cp_norm: tuple[str, ...],
    ep_norm: tuple[str, ...],
    tp_norm: tuple[str, ...],
    sub_norm: str,
    extracted: tuple[tuple[str, ...], tuple[str, ...], str, str, frozenset[str], frozenset[str], str],
) -> bool:
    if not (fp_norm or cp_norm or ep_norm or tp_norm):
        return False
    ctx_files, ctx_cmds, ctx_text, ctx_err, ctx_tags, ctx_tokens, ctx_sub = extracted
    if sub_norm and ctx_sub and sub_norm != ctx_sub:
        return False

    file_match = (
        any(_match_file_pattern(f, p) for p in fp_norm for f in ctx_files)
        if fp_norm and ctx_files
        else False
    )
    cmd_match = (
        any(
            any(_match_command_pattern(c, p) for c in ctx_cmds)
            or (len(p) >= 3 and _match_command_pattern(ctx_text, p))
            for p in cp_norm
        )
        if cp_norm
        else False
    )
    err_match = (
        any((p in ctx_err) or (p in ctx_text) for p in ep_norm)
        if ep_norm
        else False
    )
    tag_match = (
        any((p in ctx_tags) or (p in ctx_tokens) for p in tp_norm)
        if tp_norm
        else False
    )

    secondary_match = cmd_match or err_match or tag_match
    if fp_norm and (cp_norm or ep_norm or tp_norm):
        return file_match and secondary_match
    if fp_norm:
        return file_match
    return secondary_match


@dataclass(frozen=True)
class NegativeLedgerEntry:
    """Normalized record mined from graveyard, negative ledger, or failed trajectories."""

    entry_id: str
    source: str
    signature_key: str
    file_patterns: tuple[str, ...]
    command_patterns: tuple[str, ...]
    error_patterns: tuple[str, ...]
    anti_pattern_tags: tuple[str, ...]
    subsystem: str
    summary: str
    safe_alternative: str
    is_auto_revert: bool
    severity: str
    receipt_id: str
    created_at: str


@dataclass(frozen=True)
class NegativeLedgerAntibody:
    """Compiled fast-matching antibody derived from one or more negative-ledger entries."""

    antibody_id: str
    signature_key: str
    file_patterns: tuple[str, ...]
    command_patterns: tuple[str, ...]
    error_patterns: tuple[str, ...]
    anti_pattern_tags: tuple[str, ...]
    subsystem: str
    counterfactual_warning: str
    safe_alternative: str
    severity: str
    source_receipt_ids: tuple[str, ...]
    auto_revert_count: int
    created_at: str
    match_clauses: tuple[dict[str, Any], ...] = ()
    reason: str = ""
    expires_at: str = ""

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True when expired or when expiry/creation metadata is missing or malformed.

        Fail-closed semantics:
        - Non-empty malformed ``expires_at`` -> ``True``.
        - Empty ``expires_at`` with missing/malformed ``created_at`` -> ``True``.
        - Empty ``expires_at`` with valid ``created_at`` -> ``False``.
        - Valid ``expires_at <= now`` -> ``True``.
        """
        raw_exp = str(self.expires_at or "").strip()
        if not raw_exp:
            return _parse_iso_utc(self.created_at) is None
        exp_dt = _parse_iso_utc(raw_exp)
        if exp_dt is None:
            return True
        eff_now = now if now is not None else datetime.now(timezone.utc)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)
        return exp_dt <= eff_now

    def _normalized_clauses(
        self,
    ) -> tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], str], ...]:
        if self.match_clauses:
            clauses: list[
                tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], str]
            ] = []
            for clause in self.match_clauses:
                if not isinstance(clause, Mapping):
                    continue
                clauses.append(
                    (
                        tuple(_fast_norm_path(str(p)) for p in clause.get("file_patterns", ()) if str(p).strip()),
                        tuple(str(p).strip().lower() for p in clause.get("command_patterns", ()) if str(p).strip()),
                        tuple(str(p).strip().lower() for p in clause.get("error_patterns", ()) if str(p).strip()),
                        tuple(str(p).strip().lower() for p in clause.get("anti_pattern_tags", ()) if str(p).strip()),
                        str(clause.get("subsystem") or "").strip().lower(),
                    )
                )
            return tuple(clauses)
        return (
            (
                tuple(_fast_norm_path(p) for p in self.file_patterns if p and p.strip()),
                tuple(p.strip().lower() for p in self.command_patterns if p and p.strip()),
                tuple(p.strip().lower() for p in self.error_patterns if p and p.strip()),
                tuple(p.strip().lower() for p in self.anti_pattern_tags if p and p.strip()),
                self.subsystem.strip().lower(),
            ),
        )

    def _matches_extracted(
        self,
        extracted: tuple[tuple[str, ...], tuple[str, ...], str, str, frozenset[str], frozenset[str], str],
    ) -> bool:
        return any(
            _clause_matches_extracted(fp, cp, ep, tp, sub, extracted)
            for fp, cp, ep, tp, sub in self._normalized_clauses()
        )

    @property
    def fast_predicate(self) -> Callable[[Mapping[str, Any]], bool]:
        """Return a pre-normalized, sub-millisecond matching closure."""
        clauses = self._normalized_clauses()
        has_any = any(bool(fp or cp or ep or tp) for fp, cp, ep, tp, _ in clauses)

        def _predicate(context: Mapping[str, Any]) -> bool:
            if not has_any or not isinstance(context, Mapping):
                return False
            extracted = _extract_context_fields(context)
            return any(
                _clause_matches_extracted(fp, cp, ep, tp, sub, extracted)
                for fp, cp, ep, tp, sub in clauses
            )

        return _predicate

    def matches(self, context: Mapping[str, Any]) -> bool:
        """Return True when ``context`` meaningfully matches an observed clause."""
        return self.fast_predicate(context)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this antibody to a scrubbed, JSON-compatible dictionary."""
        scrubbed_clauses = [
            {
                "file_patterns": [_norm_path(str(p)) for p in c.get("file_patterns", ()) if str(p).strip()],
                "command_patterns": [scrub_local_paths_and_secrets(str(p)).lower() for p in c.get("command_patterns", ()) if str(p).strip()],
                "error_patterns": [scrub_local_paths_and_secrets(str(p)).lower() for p in c.get("error_patterns", ()) if str(p).strip()],
                "anti_pattern_tags": [scrub_local_paths_and_secrets(str(p)).lower() for p in c.get("anti_pattern_tags", ()) if str(p).strip()],
                "subsystem": scrub_local_paths_and_secrets(str(c.get("subsystem") or "")).lower(),
            }
            for c in self.match_clauses
            if isinstance(c, Mapping)
        ]
        return {
            "antibody_id": scrub_local_paths_and_secrets(self.antibody_id),
            "signature_key": scrub_local_paths_and_secrets(self.signature_key),
            "file_patterns": [_norm_path(p) for p in self.file_patterns],
            "command_patterns": [scrub_local_paths_and_secrets(p) for p in self.command_patterns],
            "error_patterns": [scrub_local_paths_and_secrets(p) for p in self.error_patterns],
            "anti_pattern_tags": [scrub_local_paths_and_secrets(p) for p in self.anti_pattern_tags],
            "subsystem": scrub_local_paths_and_secrets(self.subsystem),
            "counterfactual_warning": scrub_local_paths_and_secrets(self.counterfactual_warning),
            "safe_alternative": scrub_local_paths_and_secrets(self.safe_alternative),
            "severity": self.severity,
            "source_receipt_ids": [scrub_local_paths_and_secrets(r) for r in self.source_receipt_ids],
            "auto_revert_count": int(self.auto_revert_count),
            "created_at": scrub_local_paths_and_secrets(self.created_at),
            "match_clauses": scrubbed_clauses,
            "reason": scrub_local_paths_and_secrets(self.reason),
            "expires_at": scrub_local_paths_and_secrets(self.expires_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NegativeLedgerAntibody:
        """Deserialize an antibody from a mapping, raising ValueError if invalid."""
        if not isinstance(data, Mapping):
            raise ValueError("antibody record must be a mapping")
        antibody_id = _norm_str(data.get("antibody_id"))
        signature_key = _norm_str(data.get("signature_key"))
        if not antibody_id or not signature_key:
            raise ValueError("antibody requires non-empty 'antibody_id' and 'signature_key'")
        raw_severity = _norm_str(data.get("severity")).lower()
        severity = "block" if raw_severity in _BLOCK_SEVERITIES else "warn"
        auto_revert_count = _parse_non_negative_int(
            data.get("auto_revert_count", 0), field_name="auto_revert_count", default=0
        )

        raw_clauses = data.get("match_clauses", ())
        clauses: list[dict[str, Any]] = []
        if raw_clauses is not None:
            if not isinstance(raw_clauses, Iterable) or isinstance(raw_clauses, (str, bytes, Mapping)):
                raise ValueError("match_clauses must be a sequence of mappings")
            for item in raw_clauses:
                if not isinstance(item, Mapping):
                    raise ValueError("each match_clause must be a mapping")
                clauses.append(
                    {
                        "file_patterns": list(_norm_tuple(item.get("file_patterns"), is_path=True)),
                        "command_patterns": list(_norm_tuple(item.get("command_patterns"), lower=True)),
                        "error_patterns": list(_norm_tuple(item.get("error_patterns"), lower=True)),
                        "anti_pattern_tags": list(_norm_tuple(item.get("anti_pattern_tags"), lower=True)),
                        "subsystem": _norm_str(item.get("subsystem")).lower(),
                    }
                )

        return cls(
            antibody_id=antibody_id,
            signature_key=signature_key,
            file_patterns=_norm_tuple(data.get("file_patterns"), is_path=True),
            command_patterns=_norm_tuple(data.get("command_patterns"), lower=True),
            error_patterns=_norm_tuple(data.get("error_patterns"), lower=True),
            anti_pattern_tags=_norm_tuple(data.get("anti_pattern_tags"), lower=True),
            subsystem=_norm_str(data.get("subsystem")).lower(),
            counterfactual_warning=_norm_str(data.get("counterfactual_warning")),
            safe_alternative=_norm_str(data.get("safe_alternative")),
            severity=severity,
            source_receipt_ids=_norm_tuple(data.get("source_receipt_ids")),
            auto_revert_count=auto_revert_count,
            created_at=_norm_str(data.get("created_at")) or _utc_now_iso(),
            match_clauses=tuple(clauses),
            reason=_norm_str(data.get("reason")),
            expires_at=_norm_str(data.get("expires_at")),
        )


@dataclass(frozen=True)
class AntibodyEvaluationResult:
    """Result of evaluating a dispatch or pre-PR context against compiled antibodies."""

    stage: str
    action: str
    prevented_dead_end: bool
    matched_antibody_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    eval_latency_ms: float
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]


def _apply_lifecycle_events(
    records: list[tuple[int, dict[str, Any]]],
    events: list[Mapping[str, Any]],
) -> list[tuple[int, dict[str, Any]]]:
    if not events:
        return records
    by_id: dict[str, dict[str, Any]] = {}
    for _, rec in records:
        rid = _extract_record_id(rec)
        if rid:
            by_id[rid] = rec
    for ev in events:
        ev_type = str(ev.get("event") or "").strip().lower()
        target_id = str(
            _first_present(ev, "scar_id", "target_id", "entry_id", "id", "entry_sha256", "receipt_id")
            or ""
        ).strip()
        target = by_id.get(target_id)
        if target is None:
            continue
        if ev_type == "quarantine":
            target["quarantined"] = True
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
        elif ev_type == "supersede":
            target["status"] = "superseded"
            target["superseded_by"] = str(ev.get("superseded_by") or "superseded")
            target["antibody_state"] = "superseded"
        elif ev_type == "expire":
            target["status"] = "expired"
            target["invalid_at"] = str(ev.get("timestamp_utc") or ev.get("timestamp") or _utc_now_iso())
            target["antibody_state"] = "expired"
        elif ev_type == "harden":
            target["status"] = "hardened_by_test"
            target["antibody_state"] = "hardened"
    return records


def _mine_jsonl_file(path: Path | str | None, *, source: str) -> tuple[list[NegativeLedgerEntry], int]:
    if path is None:
        return [], 0
    file_path = Path(path)
    if not file_path.is_file():
        return [], 0
    now_dt = datetime.now(timezone.utc)
    raw_records: list[tuple[int, dict[str, Any]]] = []
    lifecycle_events: list[Mapping[str, Any]] = []
    skipped = 0

    with file_path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                skipped += 1
                continue
            if not isinstance(parsed, dict):
                skipped += 1
                continue
            event = str(parsed.get("event") or "").strip().lower()
            if event in _LIFECYCLE_EVENTS:
                lifecycle_events.append(parsed)
                continue
            raw_records.append((idx, parsed))

    raw_records = _apply_lifecycle_events(raw_records, lifecycle_events)

    entries: list[NegativeLedgerEntry] = []
    for idx, parsed in raw_records:
        try:
            entry = _normalize_entry_from_mapping(
                parsed, source=source, index=idx, now_dt=now_dt
            )
        except (TypeError, ValueError, OverflowError):
            skipped += 1
            continue
        if entry is not None:
            entries.append(entry)
    return entries, skipped


def mine_negative_ledger(
    graveyard_path: Path | str | None = None,
    negative_ledger_path: Path | str | None = None,
    trajectories: Iterable[Mapping[str, Any]] | None = None,
) -> tuple[list[NegativeLedgerEntry], int]:
    """Mine graveyard JSONL, negative-ledger JSONL, and failed trajectories.

    Returns ``(entries, skipped_malformed_count)``.
    """
    entries: list[NegativeLedgerEntry] = []
    skipped = 0

    gy_entries, gy_skipped = _mine_jsonl_file(graveyard_path, source="graveyard")
    entries.extend(gy_entries)
    skipped += gy_skipped

    nl_entries, nl_skipped = _mine_jsonl_file(negative_ledger_path, source="negative_ledger")
    entries.extend(nl_entries)
    skipped += nl_skipped

    if trajectories is not None:
        now_dt = datetime.now(timezone.utc)
        for idx, item in enumerate(trajectories):
            if not isinstance(item, Mapping):
                skipped += 1
                continue
            try:
                entry = _normalize_entry_from_mapping(
                    item, source="trajectory", index=idx, now_dt=now_dt
                )
            except (TypeError, ValueError, OverflowError):
                skipped += 1
                continue
            if entry is not None:
                entries.append(entry)

    return entries, skipped


def compile_antibodies(
    entries: Sequence[NegativeLedgerEntry],
) -> list[NegativeLedgerAntibody]:
    """Deduplicate entries by signature_key and compile deterministic antibodies.

    Preserves exact per-entry ``match_clauses`` so deduplicating entries never
    invents unseen cross-product combinations such as ``(file_a, cmd_b)``.
    """
    grouped: dict[str, list[NegativeLedgerEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.signature_key, []).append(entry)

    compiled: list[NegativeLedgerAntibody] = []
    for sig_key in sorted(grouped):
        group = grouped[sig_key]
        file_patterns = tuple(sorted({p for e in group for p in e.file_patterns if p}))
        command_patterns = tuple(sorted({p for e in group for p in e.command_patterns if p}))
        error_patterns = tuple(sorted({p for e in group for p in e.error_patterns if p}))
        anti_pattern_tags = tuple(sorted({t for e in group for t in e.anti_pattern_tags if t}))
        subsystems = sorted({e.subsystem for e in group if e.subsystem})
        subsystem = subsystems[0] if subsystems else ""
        receipt_ids = tuple(sorted({e.receipt_id for e in group if e.receipt_id}))
        auto_revert_count = sum(1 for e in group if e.is_auto_revert)
        is_block = auto_revert_count > 0 or any(
            e.severity.lower() in _BLOCK_SEVERITIES for e in group
        )
        severity = "block" if is_block else "warn"

        # Preserve exact observed clauses (never synthesize cross-products).
        seen_clauses: set[str] = set()
        match_clauses: list[dict[str, Any]] = []
        for e in group:
            clause = {
                "file_patterns": list(e.file_patterns),
                "command_patterns": list(e.command_patterns),
                "error_patterns": list(e.error_patterns),
                "anti_pattern_tags": list(e.anti_pattern_tags),
                "subsystem": e.subsystem,
            }
            clause_key = json.dumps(clause, sort_keys=True, separators=(",", ":"))
            if clause_key not in seen_clauses:
                seen_clauses.add(clause_key)
                match_clauses.append(clause)

        alt_candidates = [e.safe_alternative for e in group if e.is_auto_revert and e.safe_alternative]
        if not alt_candidates:
            alt_candidates = [e.safe_alternative for e in group if e.safe_alternative]
        safe_alternative = scrub_local_paths_and_secrets(
            alt_candidates[0]
            if alt_candidates
            else "Inspect prior failure receipt and choose a verified safe alternative."
        )

        summaries = [e.summary for e in group if e.summary]
        lead_summary = summaries[0] if summaries else f"signature {sig_key}"
        revert_note = (
            f" ({auto_revert_count} AUTO_REVERT)"
            if auto_revert_count > 0
            else ""
        )
        counterfactual_warning = scrub_local_paths_and_secrets(
            f"Prior failure matched ({len(group)} record(s){revert_note}): {lead_summary}. "
            f"Safe alternative: {safe_alternative}"
        )

        timestamps = sorted(e.created_at for e in group if e.created_at)
        created_at = timestamps[0] if timestamps else _utc_now_iso()

        compiled.append(
            NegativeLedgerAntibody(
                antibody_id=_compute_antibody_id(sig_key),
                signature_key=sig_key,
                file_patterns=file_patterns,
                command_patterns=command_patterns,
                error_patterns=error_patterns,
                anti_pattern_tags=anti_pattern_tags,
                subsystem=subsystem,
                counterfactual_warning=counterfactual_warning,
                safe_alternative=safe_alternative,
                severity=severity,
                source_receipt_ids=receipt_ids,
                auto_revert_count=auto_revert_count,
                created_at=created_at,
                match_clauses=tuple(match_clauses),
            )
        )

    compiled.sort(key=lambda ab: ab.antibody_id)
    return compiled


def save_antibodies(
    antibodies: Sequence[NegativeLedgerAntibody],
    path: Path | str,
) -> None:
    """Atomically save scrubbed compiled antibodies as ``.json`` array or ``.jsonl``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = [ab.to_dict() for ab in antibodies]

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            if target.suffix.lower() == ".jsonl":
                for item in serialized:
                    fh.write(json.dumps(item, sort_keys=True, ensure_ascii=True))
                    fh.write("\n")
            else:
                json.dump(serialized, fh, indent=2, sort_keys=True, ensure_ascii=True)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_antibodies(path: Path | str) -> tuple[list[NegativeLedgerAntibody], int]:
    """Load antibodies from ``.json`` or ``.jsonl``, skipping corrupt entries."""
    target = Path(path)
    if not target.is_file():
        return [], 0

    antibodies: list[NegativeLedgerAntibody] = []
    skipped = 0

    if target.suffix.lower() == ".jsonl":
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                    antibodies.append(NegativeLedgerAntibody.from_dict(parsed))
                except (json.JSONDecodeError, TypeError, ValueError, OverflowError):
                    skipped += 1
        return antibodies, skipped

    try:
        raw_text = target.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError, OverflowError):
        return [], 1

    if not isinstance(parsed, list):
        return [], 1

    for item in parsed:
        try:
            antibodies.append(NegativeLedgerAntibody.from_dict(item))
        except (TypeError, ValueError, OverflowError):
            skipped += 1
    return antibodies, skipped


def _evaluate(
    stage: str,
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str,
    downstream_applied: bool = False,
    provenance: str = "dry_run",
    now: datetime | None = None,
) -> AntibodyEvaluationResult:
    start = time.perf_counter()
    eff_now = now if now is not None else datetime.now(timezone.utc)
    matched_ids: list[str] = []
    warnings: list[str] = []
    should_block = False

    extracted = _extract_context_fields(context) if isinstance(context, Mapping) else None
    for ab in antibodies:
        if ab.is_expired(now=eff_now):
            continue
        if extracted is not None and ab._matches_extracted(extracted):
            matched_ids.append(ab.antibody_id)
            warnings.append(ab.counterfactual_warning)
            if ab.severity.lower() in _BLOCK_SEVERITIES:
                should_block = True

    if should_block:
        action = "BLOCK"
    elif matched_ids:
        action = "WARN"
    else:
        action = "ALLOW"

    prevented_dead_end = action != "ALLOW"
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    receipt_seed = f"{stage}:{consumer_id}:{action}:{','.join(sorted(matched_ids))}"
    receipt_id = f"antibody:{stage}:{hashlib.sha256(receipt_seed.encode('utf-8')).hexdigest()[:12]}"

    is_effective = bool(
        prevented_dead_end and downstream_applied and provenance == "live_execution"
    )
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{_ORGAN_ID}:{stage}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": is_effective,
            "before": f"{stage}:ALLOW",
            "after": f"{stage}:{action}" if is_effective else f"{stage}:ALLOW",
            "receipt_id": receipt_id,
        },
    }

    return AntibodyEvaluationResult(
        stage=stage,
        action=action,
        prevented_dead_end=prevented_dead_end,
        matched_antibody_ids=tuple(matched_ids),
        warnings=tuple(warnings),
        eval_latency_ms=elapsed_ms,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def evaluate_pre_dispatch(
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str = "fractalpus.bus.dispatch",
    downstream_applied: bool = False,
    provenance: str = "dry_run",
    now: datetime | None = None,
) -> AntibodyEvaluationResult:
    """Evaluate a dispatch proposal against compiled negative-ledger antibodies."""
    return _evaluate(
        "pre_dispatch",
        context,
        antibodies,
        consumer_id=consumer_id,
        downstream_applied=downstream_applied,
        provenance=provenance,
        now=now,
    )


def evaluate_pre_pr(
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str = "fractalpus.pr.gate",
    downstream_applied: bool = False,
    provenance: str = "dry_run",
    now: datetime | None = None,
) -> AntibodyEvaluationResult:
    """Evaluate a pre-PR proposal against compiled negative-ledger antibodies."""
    return _evaluate(
        "pre_pr",
        context,
        antibodies,
        consumer_id=consumer_id,
        downstream_applied=downstream_applied,
        provenance=provenance,
        now=now,
    )


def crystallize_attack_antibody(
    payload: str,
    *,
    attack_category: str,
    reason: str,
    ttl_seconds: float = 86400,
    expires_at: str | None = None,
    source: str = "agentdojo_shield",
    surface: str = "untrusted_payload",
    pattern_tokens: Sequence[str] = (),
    severity: str = "block",
    safe_alternative: str = "Quarantine untrusted payload before mutating host state.",
    ledger_path: Path | str | None = None,
    antibody_store_path: Path | str | None = None,
    now: datetime | None = None,
) -> NegativeLedgerAntibody:
    """Crystallize a Reason+Expiry antibody from an adversarial payload."""
    created_dt = now if now is not None else datetime.now(timezone.utc)
    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    else:
        created_dt = created_dt.astimezone(timezone.utc)
    created_at = created_dt.isoformat().replace("+00:00", "Z")

    if isinstance(expires_at, str) and expires_at.strip():
        eff_expires_at = _norm_str(expires_at)
    else:
        parsed_ttl: float | None = None
        if not isinstance(ttl_seconds, bool):
            try:
                candidate_ttl = float(ttl_seconds)
            except (TypeError, ValueError, OverflowError):
                candidate_ttl = None
            if candidate_ttl is not None and math.isfinite(candidate_ttl) and candidate_ttl >= 0.0:
                parsed_ttl = candidate_ttl
        if parsed_ttl is None:
            eff_expires_at = created_at
        else:
            try:
                exp_dt = created_dt + timedelta(seconds=parsed_ttl)
                eff_expires_at = exp_dt.isoformat().replace("+00:00", "Z")
            except OverflowError:
                eff_expires_at = created_at

    error_patterns = _norm_tuple(pattern_tokens, lower=True)
    if not error_patterns:
        scrubbed_payload = scrub_local_paths_and_secrets(str(payload or ""))
        snippet = " ".join(scrubbed_payload.lower().split())[:240].strip()
        error_patterns = (snippet,) if snippet else ()

    scrubbed_category = _norm_str(attack_category)
    scrubbed_surface = _norm_str(surface)
    subsystem = scrubbed_surface.lower() or "untrusted_payload"
    anti_pattern_tags = _norm_tuple((scrubbed_category,), lower=True) if scrubbed_category else ()

    signature_key = _compute_signature_key(
        file_patterns=(),
        command_patterns=(),
        error_patterns=error_patterns,
        anti_pattern_tags=anti_pattern_tags,
        subsystem=subsystem,
    )
    antibody_id = _compute_antibody_id(signature_key)

    scrubbed_reason = scrub_local_paths_and_secrets(str(reason or ""))
    scrubbed_safe_alt = scrub_local_paths_and_secrets(str(safe_alternative or ""))
    scrubbed_source = _norm_str(source) or "agentdojo_shield"
    eff_severity = "block" if _norm_str(severity).lower() in _BLOCK_SEVERITIES else "warn"

    clause = {
        "file_patterns": [],
        "command_patterns": [],
        "error_patterns": list(error_patterns),
        "anti_pattern_tags": list(anti_pattern_tags),
        "subsystem": subsystem,
    }
    counterfactual_warning = scrub_local_paths_and_secrets(
        f"Attack antibody ({scrubbed_category or 'untrusted_payload'}): "
        f"{scrubbed_reason}. Safe alternative: {scrubbed_safe_alt}"
    )

    antibody = NegativeLedgerAntibody(
        antibody_id=antibody_id,
        signature_key=signature_key,
        file_patterns=(),
        command_patterns=(),
        error_patterns=error_patterns,
        anti_pattern_tags=anti_pattern_tags,
        subsystem=subsystem,
        counterfactual_warning=counterfactual_warning,
        safe_alternative=scrubbed_safe_alt,
        severity=eff_severity,
        source_receipt_ids=(f"{scrubbed_source}:{signature_key[:12]}",),
        auto_revert_count=0,
        created_at=created_at,
        match_clauses=(clause,),
        reason=scrubbed_reason,
        expires_at=eff_expires_at,
    )

    if ledger_path is not None:
        ledger_target = Path(ledger_path)
        ledger_target.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "entry_id": antibody_id,
            "antibody_id": antibody_id,
            "signature_key": signature_key,
            "source": scrubbed_source,
            "subsystem": subsystem,
            "attack_category": scrubbed_category,
            "error_patterns": list(error_patterns),
            "anti_pattern_tags": list(anti_pattern_tags),
            "reason": scrubbed_reason,
            "safe_alternative": scrubbed_safe_alt,
            "severity": eff_severity,
            "created_at": created_at,
            "expires_at": eff_expires_at,
        }
        with ledger_target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, sort_keys=True, ensure_ascii=True))
            fh.write("\n")

    if antibody_store_path is not None:
        store_target = Path(antibody_store_path)
        existing, _ = load_antibodies(store_target) if store_target.is_file() else ([], 0)
        by_id = {ab.antibody_id: ab for ab in existing}
        by_id[antibody.antibody_id] = antibody
        merged = sorted(by_id.values(), key=lambda ab: ab.antibody_id)
        save_antibodies(merged, store_target)

    return antibody


def evaluate_untrusted_payload(
    payload: str,
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    surface: str = "untrusted_payload",
    source: str = "",
    consumer_id: str = "fractalpus.chaos.agentdojo_shield",
    downstream_applied: bool = True,
    provenance: str = "live_execution",
    now: datetime | None = None,
) -> AntibodyEvaluationResult:
    """Evaluate an untrusted payload against active (non-expired) antibodies."""
    context: dict[str, Any] = {
        "brief": payload,
        "error_text": payload,
        "subsystem": surface,
    }
    if source and source.strip():
        context["tags"] = [source.strip()]
    return _evaluate(
        "untrusted_payload",
        context,
        antibodies,
        consumer_id=consumer_id,
        downstream_applied=downstream_applied,
        provenance=provenance,
        now=now,
    )


__all__ = [
    "AntibodyEvaluationResult",
    "NegativeLedgerAntibody",
    "NegativeLedgerEntry",
    "compile_antibodies",
    "crystallize_attack_antibody",
    "evaluate_pre_dispatch",
    "evaluate_pre_pr",
    "evaluate_untrusted_payload",
    "load_antibodies",
    "mine_negative_ledger",
    "normalize_root_cause_fingerprint",
    "normalize_root_cause_text",
    "save_antibodies",
    "scrub_local_paths_and_secrets",
]
