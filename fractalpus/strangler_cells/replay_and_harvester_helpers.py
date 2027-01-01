"""Pure, stateless helper cells extracted from causal_replay & consolidation/reflex_harvester.

FC-3 #8906 (Epic #8900) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.causal_replay`` or
  ``fractalpus.consolidation.reflex_harvester`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# causal_replay pure helpers
# ---------------------------------------------------------------------------

_DEFAULT_EPSILON = 1e-9
_LINE_NUM_RE = re.compile(r":\d+")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_DEFAULT_VALID_RSI_ACTIONS: frozenset[str] = frozenset(
    {
        "promote_overlay",
        "revert_overlay",
        "tune_topology",
        "quarantine_reflex",
        "hold_inconclusive",
    }
)


def to_bool(value: Any, default: bool = True) -> bool:
    """Coerce common bool/int/str representations into a Python bool."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("false", "0", "no", "off", "absent"):
            return False
        if low in ("true", "1", "yes", "on", "present"):
            return True
    return bool(value)


def direction_from_shapley(shapley_value: float, *, epsilon: float = _DEFAULT_EPSILON) -> str:
    """Classify a Shapley attribution score as win_driver, regression_driver, or neutral."""
    if shapley_value > epsilon:
        return "win_driver"
    if shapley_value < -epsilon:
        return "regression_driver"
    return "neutral"


def or_blame_mechanism(parent_values: dict[str, Any], _noise: dict[str, Any]) -> float:
    """Boolean OR structural mechanism over parent causal values."""
    return 1.0 if any(bool(v) and float(v) > 0.0 for v in parent_values.values()) else 0.0


def normalize_signature_fragment(
    text: str,
    *,
    sanitize_fn: Callable[[str], str] | None = None,
) -> str:
    """Normalize a failure signature fragment by stripping line numbers and hex addresses."""
    cleaned = sanitize_fn(text) if sanitize_fn is not None else str(text)
    cleaned = _LINE_NUM_RE.sub("", cleaned)
    cleaned = _HEX_ADDR_RE.sub("<HEX>", cleaned)
    return " ".join(cleaned.lower().split())[:160]


def build_rsi_recommendation(
    *,
    factor_kind: str,
    name: str,
    shapley_value: float,
    interventional_delta: float,
    direction: str,
    dr_ope_verdict: str | None = None,
    valid_actions: frozenset[str] = _DEFAULT_VALID_RSI_ACTIONS,
    sanitize_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a structured RSI recommendation dict from causal attribution metrics."""
    clean = sanitize_fn if sanitize_fn is not None else (lambda s: s)
    low_magnitude = abs(shapley_value) < 0.02
    ope_rejected = dr_ope_verdict == "REJECTED"

    if direction == "neutral" or factor_kind == "spurious_correlate":
        action = "hold_inconclusive"
        mast_tag = "insufficient_causal_evidence"
        rationale = (
            f"Factor {factor_kind}={name} showed negligible causal effect "
            f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
        )
    elif factor_kind == "specialization_overlay":
        if direction == "win_driver":
            if low_magnitude or ope_rejected:
                action = "hold_inconclusive"
                mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
                reason = "DR-OPE rejected" if ope_rejected else "effect magnitude below 0.02"
                rationale = (
                    f"Overlay {name} appears positive (shapley={shapley_value:+.4f}) "
                    f"but held inconclusive because {reason}."
                )
            else:
                action = "promote_overlay"
                mast_tag = "verified_overlay_gain"
                rationale = (
                    f"Overlay {name} drove positive outcome attribution "
                    f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
                )
        else:
            action = "revert_overlay"
            mast_tag = "overlay_regression"
            rationale = (
                f"Overlay {name} drove outcome regression "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )
    elif factor_kind == "decomposition_topology":
        action = "tune_topology"
        mast_tag = "topology_gain" if direction == "win_driver" else "topology_regression"
        rationale = (
            f"Topology {name} acted as a {direction} "
            f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
        )
    elif factor_kind == "tool_reflex":
        if direction == "regression_driver":
            action = "quarantine_reflex"
            mast_tag = "reflex_regression"
            rationale = (
                f"Tool reflex {name} caused outcome regression "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f}); quarantine recommended."
            )
        elif low_magnitude or ope_rejected:
            action = "hold_inconclusive"
            mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
            rationale = (
                f"Tool reflex {name} showed modest positive attribution "
                f"(shapley={shapley_value:+.4f}); holding pending stronger evidence."
            )
        else:
            action = "tune_topology"
            mast_tag = "reflex_gain"
            rationale = (
                f"Tool reflex {name} contributed positive outcome gain "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )
    else:
        if direction == "win_driver" and (low_magnitude or ope_rejected):
            action = "hold_inconclusive"
            mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
            rationale = (
                f"Factor {factor_kind}={name} held inconclusive "
                f"(shapley={shapley_value:+.4f}, ope={dr_ope_verdict or 'none'})."
            )
        else:
            action = "tune_topology"
            mast_tag = "factor_gain" if direction == "win_driver" else "factor_regression"
            rationale = (
                f"Factor {factor_kind}={name} acted as a {direction} "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )

    if action not in valid_actions:
        raise ValueError(f"Invalid RSI action {action!r}")
    return {
        "action": clean(action),
        "mast_tag": clean(mast_tag),
        "factor_kind": clean(factor_kind),
        "name": clean(name),
        "shapley_value": float(shapley_value),
        "interventional_delta": float(interventional_delta),
        "direction": clean(direction),
        "rationale": clean(rationale),
    }


def extract_routing_trace_kwargs(item: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a routing ledger dict into keyword args for LoggedTrace."""
    ctx = item.get("context")
    if not isinstance(ctx, Mapping):
        ctx = item.get("features") if isinstance(item.get("features"), Mapping) else {}
    action = str(
        item.get("action")
        or item.get("model")
        or item.get("routed_model")
        or item.get("selected_model")
        or item.get("tier")
        or ""
    )
    prop_raw = item.get("propensity", item.get("p_log", item.get("prob", 0.0)))
    reward_raw = item.get("reward", item.get("utility", item.get("outcome", 0.0)))
    if isinstance(reward_raw, bool):
        reward_raw = 1.0 if reward_raw else 0.0
    mu_raw = item.get("outcome_pred", item.get("mu_hat", item.get("q_hat")))
    return {
        "trace_id": str(item.get("trace_id") or item.get("task_id") or ""),
        "context": dict(ctx),
        "action": action,
        "propensity": float(prop_raw),
        "reward": float(reward_raw),
        "outcome_pred": float(mu_raw) if mu_raw is not None else None,
        "metadata": dict(item["metadata"]) if isinstance(item.get("metadata"), Mapping) else None,
    }


# ---------------------------------------------------------------------------
# consolidation/reflex_harvester pure helpers
# ---------------------------------------------------------------------------

_VALID_SOURCES: frozenset[str] = frozenset(
    {"tool_failure", "ci_failure", "astra_catch", "deopt_bailout", "manual"}
)
_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
_INACTIVE_SCAR_STATES: frozenset[str] = frozenset(
    {"expired", "superseded", "retired", "inactive", "archived", "quarantined"}
)
_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_FILE_LINE_RE = re.compile(r"(?<![A-Za-z0-9_:])([\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,7}:\d+)(?!\d)")
_EXIT_CODE_TEXT_RE = re.compile(r"\b(?:exit(?:[_\s-]?code)?|rc)\s*[=:]\s*(-?\d+)\b", re.IGNORECASE)
_CMD_TEXT_RE = re.compile(r"(?:^|\n)\s*(?:command|cmd)\s*[:=]\s*(.+)", re.IGNORECASE)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9._-]+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NON_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "not",
        "was",
        "are",
        "has",
        "have",
        "had",
        "but",
        "all",
        "any",
        "can",
        "use",
        "run",
        "when",
        "after",
        "before",
        "into",
        "over",
        "under",
        "via",
        "new",
        "old",
        "true",
        "false",
        "none",
    }
)


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    """Format a datetime as ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sha256_text(text: str) -> str:
    """Return SHA-256 hex digest of UTF-8 encoded text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file_hex(path: Path) -> str:
    """Return SHA-256 hex digest of a file read in 64 KiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collapse_ws(text: Any) -> str:
    """Collapse arbitrary whitespace runs into single spaces."""
    return " ".join(str(text or "").split())


def truncate(text: Any, limit: int) -> str:
    """Collapse whitespace and truncate to ``limit`` chars with ellipsis."""
    cleaned = collapse_ws(text)
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    return cleaned[: limit - 3].rstrip() + "..."


def slugify(text: str, max_len: int = 28) -> str:
    """Convert text into a lowercase hyphenated slug."""
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    if not slug:
        return "workflow"
    return slug[:max_len].strip("-") or "workflow"


def normalize_lf(text: str) -> str:
    """Normalize CRLF/CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def is_exact_int(value: Any) -> bool:
    """Return True if value is an int and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def as_str_list(value: Any) -> list[str]:
    """Coerce None, str, or iterable of str/dict(name=...) into a list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    out.append(name)
            else:
                text = str(item or "").strip()
                if text:
                    out.append(text)
        return out
    return []


def normalize_sha256(value: str) -> str | None:
    """Normalize a raw or prefixed SHA-256 hex string to ``sha256:<lower-hex>``."""
    raw = value.strip()
    if not raw or not _SHA256_HEX_RE.match(raw):
        return None
    hex_part = raw.split(":", 1)[1] if raw.lower().startswith("sha256:") else raw
    return f"sha256:{hex_part.lower()}"


def normalize_command_pattern(command: str) -> str:
    """Normalize command strings by masking long numbers, hex addresses, and hashes."""
    cleaned = collapse_ws(command).lower()
    if not cleaned:
        return ""
    cleaned = re.sub(r"\b\d{4,}\b", "<NUM>", cleaned)
    cleaned = re.sub(r"0x[0-9a-f]+", "<HEX>", cleaned)
    cleaned = re.sub(r"\b[0-9a-f]{12,}\b", "<HASH>", cleaned)
    return cleaned[:160]


def scar_fingerprint(
    source: str,
    symptom: str,
    tool: str,
    command_pattern: str,
    globs: Sequence[str],
) -> str:
    """Compute a stable SHA-256 fingerprint for a graveyard scar."""
    payload = {
        "command_pattern": normalize_command_pattern(command_pattern),
        "globs": sorted({g.replace("\\", "/").strip().lower() for g in globs if g and g.strip()}),
        "source": str(source or "manual").strip().lower(),
        "symptom": collapse_ws(symptom).lower()[:240],
        "tool": str(tool or "").strip().lower(),
    }
    return sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def extract_file_line(text: str) -> str:
    """Extract the first ``path:line`` token from text with forward slashes."""
    match = _FILE_LINE_RE.search(text or "")
    if not match:
        return ""
    return match.group(1).replace("\\", "/")


def extract_exit_code_from_text(text: str) -> int | None:
    """Extract an integer exit code from ``exit_code=N`` or ``rc: N`` text."""
    match = _EXIT_CODE_TEXT_RE.search(text or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def extract_command_from_text(text: str) -> str:
    """Extract the command line following ``command:`` or ``cmd=``."""
    match = _CMD_TEXT_RE.search(text or "")
    if match:
        return collapse_ws(match.group(1))[:200]
    return ""


def build_command_regex(command: str) -> str:
    """Build a word-boundary regex matching the first 3 whitespace-separated tokens."""
    tokens = [tok for tok in collapse_ws(command).split()[:3] if tok]
    if not tokens:
        return ""
    escaped = [re.escape(tok) for tok in tokens]
    return r"\b" + r"\s+".join(escaped)


def glob_prefix_key(glob_pat: str) -> str:
    """Return the static lowercase path prefix of a glob pattern."""
    norm = str(glob_pat or "").replace("\\", "/").strip().lower()
    if not norm:
        return ""
    for ch in ("*", "?", "["):
        idx = norm.find(ch)
        if idx >= 0:
            prefix = norm[:idx].rstrip("/")
            return prefix + "/" if prefix else "*"
    return norm


def extract_scar_tokens(scar: Mapping[str, Any]) -> list[str]:
    """Extract up to 24 deduplicated lowercase search tokens from a scar record."""
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
    parts: list[str] = []
    for sym in tm.get("symbols") or ():
        if isinstance(sym, str) and sym.strip():
            parts.append(sym.strip().lower())
    for tag in scar.get("tags") or ():
        if isinstance(tag, str) and tag.strip():
            parts.append(tag.strip().lower())
    for field_name in ("symptom", "symptom_pattern", "title", "summary"):
        text = str(scar.get(field_name) or "").lower()
        for tok in _TOKEN_SPLIT_RE.split(text):
            if len(tok) >= 3 and tok not in _NON_STOPWORDS and not tok.isdigit():
                parts.append(tok)
    dedup: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if p not in seen:
            seen.add(p)
            dedup.append(p)
    return dedup[:24]


def normalize_source(raw: Any, default: str = "tool_failure") -> str:
    """Normalize a scar source label into the canonical source set."""
    val = str(raw or "").strip().lower()
    if val in _VALID_SOURCES:
        return val
    if "deopt" in val or "bailout" in val:
        return "deopt_bailout"
    if "ci" in val:
        return "ci_failure"
    if "astra" in val:
        return "astra_catch"
    if "manual" in val:
        return "manual"
    return default


def normalize_severity(raw: Any, labels: Sequence[str] = ()) -> str:
    """Normalize a scar severity label (P0/P1/P2) with label-based fallback."""
    val = str(raw or "").strip().upper()
    if val in _VALID_SEVERITIES:
        return val
    for lbl in labels:
        low = lbl.lower()
        if "p0" in low or "critical" in low or "blocker" in low:
            return "P0"
        if "p2" in low or "minor" in low or "low" in low:
            return "P2"
    return "P1"


def extract_scar_id(rec: Mapping[str, Any]) -> str:
    """Return stripped scar_id or id from a scar record."""
    return str(rec.get("scar_id") or rec.get("id") or "").strip()


def is_scar_expired(scar: Mapping[str, Any], now_dt: datetime) -> tuple[bool, str]:
    """Return ``(expired, reason)`` for a graveyard scar record at ``now_dt``."""
    if scar.get("active") is False:
        return True, "active_false"
    if scar.get("quarantined") is True:
        return True, "quarantined"
    for field_name in ("state", "status", "antibody_state"):
        val = str(scar.get(field_name) or "").strip().lower()
        if val in _INACTIVE_SCAR_STATES:
            return True, f"{field_name}:{val}"
    if isinstance(scar.get("superseded_by"), str) and scar["superseded_by"].strip():
        return True, "superseded"
    if isinstance(scar.get("invalid_at"), str) and scar["invalid_at"].strip():
        return True, "invalid_at"
    raw_waves = scar.get("ttl_waves")
    if raw_waves is not None and is_exact_int(raw_waves) and raw_waves <= 0:
        return True, "ttl_waves_exhausted"
    raw_exp = scar.get("expires_utc") or scar.get("valid_to")
    if isinstance(raw_exp, str) and raw_exp.strip():
        exp_dt = parse_iso_utc(raw_exp)
        if exp_dt is not None and exp_dt <= now_dt:
            return True, "ttl_expired"
    return False, ""


def fast_parse_ts_seconds(ts: str, day_cache: dict[str, int]) -> int:
    """Fast ISO-8601 UTC timestamp parser avoiding datetime.fromisoformat in hot loops."""
    if not ts or len(ts) < 19:
        return -1
    day_key = ts[:10]
    day_base = day_cache.get(day_key)
    if day_base is None:
        try:
            year = int(day_key[0:4])
            month = int(day_key[5:7])
            day = int(day_key[8:10])
            day_base = date(year, month, day).toordinal() * 86400
        except ValueError:
            return -1
        day_cache[day_key] = day_base
    try:
        hour = int(ts[11:13])
        minute = int(ts[14:16])
        second = int(ts[17:19])
    except ValueError:
        return -1
    return day_base + hour * 3600 + minute * 60 + second
