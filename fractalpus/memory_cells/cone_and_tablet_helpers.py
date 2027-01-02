"""Pure helper cell extracted from memory_cone_injector and federated_tablets.

Pure Python 3.10+ standard-library implementation with zero imports from
``fractalpus.memory_cone_injector`` or ``fractalpus.federated_tablets`` so both
monoliths can import directly from this module without circular dependencies.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

# ---------------------------------------------------------------------------
# Scar Trust Tier Vocabulary & Normalization (from memory_cone_injector.py)
# ---------------------------------------------------------------------------


class ScarTrustTier(str, Enum):
    """Canonical scar trust tiers shared across scar compiler and cone injector."""

    RECEIPT_VERIFIED = "receipt_verified"
    UNVERIFIED_NOTE = "unverified_note"
    LEGACY_UNVERIFIED = "unverified"


CANONICAL_UNVERIFIED_TRUST_TIER: str = ScarTrustTier.UNVERIFIED_NOTE.value
UNVERIFIED_TRUST_TIERS: frozenset[str] = frozenset(
    {
        ScarTrustTier.UNVERIFIED_NOTE.value,
        ScarTrustTier.LEGACY_UNVERIFIED.value,
    }
)


def normalize_scar_trust_tier(raw: Any) -> str:
    """Normalize a raw ``trust_tier`` string into canonical graveyard vocabulary."""
    if raw is None:
        return ""
    norm = str(raw).strip().lower()
    if norm in UNVERIFIED_TRUST_TIERS:
        return CANONICAL_UNVERIFIED_TRUST_TIER
    return norm


def is_unverified_trust_tier(raw: Any) -> bool:
    """Return True when *raw* matches any canonical or legacy unverified tier."""
    return normalize_scar_trust_tier(raw) == CANONICAL_UNVERIFIED_TRUST_TIER


# ---------------------------------------------------------------------------
# Config Budget Parsing (from memory_cone_injector.py)
# ---------------------------------------------------------------------------


def _parse_positive_int(raw: Any) -> int | None:
    """Parse a strictly positive non-bool integer, or return None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text)
        except ValueError:
            return None
        return val if val > 0 else None
    return None


def _extract_max_chars_from_config(cfg: Mapping[str, Any]) -> int | None:
    """Look up cone injection max chars in a config mapping."""
    mem = cfg.get("memory")
    if isinstance(mem, Mapping):
        val = _parse_positive_int(mem.get("max_cone_injection_chars"))
        if val is not None:
            return val
    injector = cfg.get("memory_cone_injector")
    if isinstance(injector, Mapping):
        val = _parse_positive_int(injector.get("max_chars"))
        if val is not None:
            return val
    for key in ("max_cone_injection_chars", "cone_injection_max_chars"):
        val = _parse_positive_int(cfg.get(key))
        if val is not None:
            return val
    return None


# ---------------------------------------------------------------------------
# Path, Glob, & Scope Helpers (from memory_cone_injector.py)
# ---------------------------------------------------------------------------

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GLOB_META_RE = re.compile(r"[*?\[\]]")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_OWNED_GLOBS_LINE_RE = re.compile(r"(?i)^\s*[-*]?\s*owned[_\s-]*globs\s*[:=]\s*(.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+?)\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_FILE_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")


def _normalize_single_glob(raw: str) -> str | None:
    """Normalize a candidate repo-relative POSIX glob or reject unsafe paths."""
    if not raw:
        return None
    text = str(raw).strip().strip("`'\"(),;")
    if not text:
        return None
    # Strip trailing prose after whitespace only if the whole string isn't a path
    if " " in text or "\t" in text:
        return None
    # Reject absolute paths (POSIX root, Windows drive, UNC)
    if text.startswith(("/", "\\\\")) or _WINDOWS_DRIVE_RE.match(text):
        return None
    posix = text.replace("\\", "/")
    if posix.startswith("//"):
        return None
    while posix.startswith("./"):
        posix = posix[2:]
    posix = re.sub(r"/{2,}", "/", posix).strip("/")
    if not posix:
        return None
    parts = posix.split("/")
    if any(part == ".." for part in parts):
        return None
    # Collapse redundant "." segments
    clean_parts = [p for p in parts if p and p != "."]
    if not clean_parts:
        return None
    normalized = "/".join(clean_parts)
    if normalized.startswith("/") or ".." in PurePosixPath(normalized).parts:
        return None
    return normalized


def _split_inline_globs(value: str) -> list[str]:
    """Extract glob candidates from a single line (comma/space/backtick separated)."""
    code_hits = _INLINE_CODE_RE.findall(value)
    if code_hits:
        candidates: list[str] = []
        for item in code_hits:
            for part in item.split(","):
                candidates.append(part.strip())
        return candidates
    cleaned = value.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if isinstance(x, str)]
        except json.JSONDecodeError:
            cleaned = cleaned[1:-1]
    out: list[str] = []
    for chunk in re.split(r"[,;]+", cleaned):
        tok = chunk.strip()
        if not tok:
            continue
        if " " in tok:
            out.extend(tok.split())
        else:
            out.append(tok)
    return out


def _extract_globs_from_markdown(text: str) -> list[str]:
    """Extract globs from ``## ... Owned Globs ...`` sections or ``owned_globs:`` lines."""
    found: list[str] = []
    in_owned_section = False
    section_level = 0
    for line in text.splitlines():
        heading = _MD_HEADING_RE.match(line)
        if heading:
            level = len(line) - len(line.lstrip("#"))
            title = heading.group(1).strip().lower()
            if "owned glob" in title or "owned_glob" in title:
                in_owned_section = True
                section_level = level
                continue
            if in_owned_section and level <= section_level:
                in_owned_section = False
        line_match = _OWNED_GLOBS_LINE_RE.match(line)
        if line_match:
            found.extend(_split_inline_globs(line_match.group(1)))
            continue
        if in_owned_section:
            bullet = _BULLET_RE.match(line)
            if bullet:
                body = bullet.group(1)
                code_hits = _INLINE_CODE_RE.findall(body)
                if code_hits:
                    found.extend(code_hits)
                else:
                    first_tok = body.split()[0] if body.split() else ""
                    if first_tok:
                        found.append(first_tok)
            else:
                code_hits = _INLINE_CODE_RE.findall(line)
                if code_hits:
                    found.extend(code_hits)
    return found


def _safe_cid(cid: str) -> str:
    return _SAFE_CID_RE.sub("_", cid.strip()).strip("._")


def _glob_static_prefix(glob_pat: str) -> str:
    """Return the static leading path prefix before any glob wildcard."""
    parts = glob_pat.split("/")
    static: list[str] = []
    for part in parts:
        if _GLOB_META_RE.search(part):
            break
        static.append(part)
    if static:
        return "/".join(static)
    return ""


def _ancestor_scopes(scope: str) -> list[str]:
    parts = scope.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _paths_overlap(candidate_raw: str, profile: Any) -> bool:
    """Return True if a declared path/glob/scope overlaps the queried cone."""
    norm = _FILE_LINE_SUFFIX_RE.sub("", str(candidate_raw).strip().replace("\\", "/"))
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return False
    norm_low = norm.lower()
    cand_prefix = _glob_static_prefix(norm_low)

    for g in profile.globs:
        g_low = g.lower()
        if norm_low == g_low:
            return True
        if fnmatch.fnmatchcase(norm_low, g_low) or fnmatch.fnmatchcase(g_low, norm_low):
            return True
        g_prefix = _glob_static_prefix(g_low)
        if g_prefix:
            if norm_low == g_prefix or norm_low.startswith(g_prefix + "/"):
                return True
            if g_prefix.startswith(norm_low + "/"):
                return True
        if cand_prefix:
            if g_low == cand_prefix or g_low.startswith(cand_prefix + "/"):
                return True
            if g_prefix and (
                cand_prefix.startswith(g_prefix + "/")
                or g_prefix.startswith(cand_prefix + "/")
            ):
                return True

    for p in profile.prefixes:
        p_low = p.lower()
        if (
            norm_low == p_low
            or norm_low.startswith(p_low + "/")
            or p_low.startswith(norm_low + "/")
        ):
            return True
        if cand_prefix and (
            cand_prefix == p_low
            or cand_prefix.startswith(p_low + "/")
            or p_low.startswith(cand_prefix + "/")
        ):
            return True
    return False


def _extract_declared_scopes(payload: Mapping[str, Any]) -> list[str]:
    """Extract explicit path/glob/scope declarations from a record payload."""
    declared: list[str] = []
    for key in ("globs", "owned_globs"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            declared.append(val.strip())
        elif isinstance(val, (list, tuple)):
            for item in val:
                if item and str(item).strip():
                    declared.append(str(item).strip())
    for key in ("scope", "file_line", "path", "file"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            declared.append(val.strip())
    return declared


# ---------------------------------------------------------------------------
# Formatting, Scoring, & Math Helpers (from memory_cone_injector.py)
# ---------------------------------------------------------------------------


def _trim_word_boundary(text: str, limit: int) -> str:
    """Trim *text* to at most *limit* characters on a word boundary + ``...``."""
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[: max(0, limit)]
    budget = limit - 3
    cut = clean[:budget]
    sp = cut.rfind(" ")
    if sp >= budget // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:.-") + "..."


def _scar_display_summary(rec: Any) -> str:
    """Return preferred display summary for a scar record."""
    advice = rec.payload.get("antibody_advice") or rec.payload.get("do_instead")
    if isinstance(advice, str) and advice.strip():
        return advice.strip()
    return rec.summary


def _extract_noul_probability(raw_answer: Any) -> float | None:
    """Parse a finite ``noul`` probability clamped to ``[0.0, 1.0]``."""
    val: Any = raw_answer
    if isinstance(raw_answer, Mapping):
        val = None
        for key in ("probability", "prob", "yes_probability", "score", "p"):
            if key in raw_answer and raw_answer[key] is not None:
                val = raw_answer[key]
                break
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    prob = float(val)
    if not math.isfinite(prob):
        return None
    if prob < 0.0:
        return 0.0
    if prob > 1.0:
        return 1.0
    return prob


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile over a pre-sorted sequence."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    frac = rank - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


# ---------------------------------------------------------------------------
# Tablet Canonicalization, Validation, & Hygiene Helpers
# (from federated_tablets.py)
# ---------------------------------------------------------------------------


class IntegrityError(ValueError):
    """Raised when bundle schema, timestamp, content hash, or signature validation fails."""


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BUNDLE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ISO_UTC_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d{1,6}))?Z$"
)

_PLACEHOLDER_USERS: frozenset[str] = frozenset({
    "user",
    "username",
    "name",
    "you",
    "your-user",
    "your_user",
    "yourname",
    "runner",
    "runneradmin",
})


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` as deterministic UTF-8 canonical JSON bytes."""
    try:
        encoded = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise IntegrityError(f"Value is not canonical JSON serializable: {exc}") from exc
    return encoded.encode("utf-8")


def compute_bundle_id(unsigned_body: Mapping[str, Any]) -> str:
    """Compute the SHA-256 content-addressed bundle identifier."""
    if not isinstance(unsigned_body, Mapping):
        raise IntegrityError("unsigned_body must be a mapping")
    digest = hashlib.sha256(canonical_json_bytes(dict(unsigned_body))).hexdigest()
    return f"sha256:{digest}"


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: Any, field_name: str) -> datetime:
    """Parse a strict ISO-8601 UTC timestamp ending in ``Z``."""
    if not isinstance(value, str) or not value:
        raise IntegrityError(f"{field_name} must be a non-empty ISO-8601 UTC string ending in 'Z'")
    match = _ISO_UTC_RE.match(value)
    if not match:
        raise IntegrityError(f"{field_name} must be a strict ISO-8601 UTC timestamp ending in 'Z'")
    frac = match.group("frac")
    microsecond = int(frac.ljust(6, "0")) if frac is not None else 0
    try:
        return datetime(
            year=int(match.group("year")),
            month=int(match.group("month")),
            day=int(match.group("day")),
            hour=int(match.group("hour")),
            minute=int(match.group("minute")),
            second=int(match.group("second")),
            microsecond=microsecond,
            tzinfo=timezone.utc,
        )
    except ValueError as exc:
        raise IntegrityError(f"{field_name} is not a valid calendar UTC timestamp: {exc}") from exc


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrityError(f"{field_name} must be a non-empty string")
    return value


def _require_str_list(value: Any, field_name: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise IntegrityError(f"{field_name} must be a list of non-empty strings")
    if not allow_empty and len(value) == 0:
        raise IntegrityError(f"{field_name} must be a non-empty list of non-empty strings")
    result: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise IntegrityError(f"{field_name}[{idx}] must be a non-empty string")
        result.append(item)
    return result


def _validate_signature_shape(signature: Any) -> dict[str, Any]:
    if not isinstance(signature, Mapping):
        raise IntegrityError("signature must be a mapping")
    alg = signature.get("algorithm")
    key_id = signature.get("key_id")
    digest = signature.get("digest")
    if alg != "hmac-sha256":
        raise IntegrityError("signature.algorithm must be 'hmac-sha256'")
    if not isinstance(key_id, str) or not key_id.strip():
        raise IntegrityError("signature.key_id must be a non-empty string")
    if not isinstance(digest, str) or not _HEX64_RE.match(digest):
        raise IntegrityError("signature.digest must be a 64-char lowercase hex string")
    return {"algorithm": "hmac-sha256", "key_id": key_id, "digest": digest}


def _is_placeholder_user(username: str) -> bool:
    if username.startswith("<") and username.endswith(">") and len(username) > 2:
        return True
    return username.strip("<>").lower() in _PLACEHOLDER_USERS


def _is_valid_ipv4_octets(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        try:
            octet = int(part)
        except ValueError:
            return False
        if not (0 <= octet <= 255):
            return False
    return True


def _signature_message_bytes(bundle: Any) -> bytes:
    """Return canonical bytes signed for a detached bundle signature."""
    return canonical_json_bytes({
        "bundle_id": bundle.bundle_id,
        "unsigned_body": bundle.unsigned_body(),
    })


# ---------------------------------------------------------------------------
# Compiled Scar Guard Loading & Cone Merge Helpers (BH-8A #9486)
# ---------------------------------------------------------------------------

DEFAULT_COMPILED_SCAR_GUARDS_RELPATH: str = ".ops/rsi/compiled_scar_guards.json"
_HEX96_RE = re.compile(r"^[0-9a-f]{96}$")


def compute_sha384_hex(payload: Any) -> str:
    """Return deterministic canonical JSON SHA-384 hex digest (96 lowercase hex chars)."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def _normalize_sha384_or_compute(raw_digest: Any, payload: Any) -> str:
    if isinstance(raw_digest, str):
        cand = raw_digest.strip().lower()
        if _HEX96_RE.match(cand):
            return cand
    return compute_sha384_hex(payload)


def load_compiled_scar_guards(
    repo_root_or_path: Path | str | None,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Fail-open loader for ``.ops/rsi/compiled_scar_guards.json`` with SHA-384 provenance."""
    if repo_root_or_path is None:
        return []
    raw_str = str(repo_root_or_path).strip()
    if not raw_str:
        return []
    base = Path(raw_str)
    try:
        if base.is_dir():
            target = base / DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
            source_label = DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
        else:
            target = base
            source_label = target.name or DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
        if not target.is_file():
            return []
        raw_text = target.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return []

    if isinstance(parsed, Mapping):
        raw_guards = parsed.get("guards")
        if not isinstance(raw_guards, list):
            return []
    elif isinstance(parsed, list):
        raw_guards = parsed
    else:
        return []

    results: list[dict[str, Any]] = []
    for entry in raw_guards:
        if not isinstance(entry, Mapping):
            continue
        if not include_inactive and entry.get("active") is False:
            continue
        item = dict(entry)
        sha384 = _normalize_sha384_or_compute(item.get("sha384"), item)
        trust_tier = normalize_scar_trust_tier(
            item.get("trust_tier") or ScarTrustTier.RECEIPT_VERIFIED.value
        )
        item["sha384"] = sha384
        item["trust_tier"] = trust_tier
        item["provenance"] = {
            "source_kind": "compiled_scar_guard",
            "source_path": source_label,
            "sha384": sha384,
            "trust_tier": trust_tier,
        }
        results.append(item)
    return results


def _canonical_cone_entry_id(entry: Mapping[str, Any]) -> str:
    for key in ("guard_id", "issue_id", "decision_id", "id"):
        val = entry.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text.lower()
    return ""


def merge_compiled_guards_and_decisions_for_cone(
    guards: Sequence[Mapping[str, Any]],
    living_decisions: Sequence[Mapping[str, Any]] = (),
    *,
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    """Merge compiled scar guards and living decisions into deduplicated cone entries."""
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _append(raw: Mapping[str, Any], source_kind: str) -> None:
        if not isinstance(raw, Mapping):
            return
        entry = dict(raw)
        cid = _canonical_cone_entry_id(entry)
        if cid:
            if cid in seen_ids:
                return
            seen_ids.add(cid)
        sha384 = _normalize_sha384_or_compute(entry.get("sha384"), entry)
        entry["sha384"] = sha384
        entry["provenance_sha384"] = sha384
        entry["source_kind"] = str(entry.get("source_kind") or source_kind)
        if not isinstance(entry.get("provenance"), Mapping):
            entry["provenance"] = {
                "source_kind": entry["source_kind"],
                "sha384": sha384,
            }
        merged.append(entry)

    for guard in guards:
        _append(guard, "compiled_scar_guard")
    for decision in living_decisions:
        _append(decision, "living_decision")

    if max_items is not None and max_items > 0:
        return merged[:max_items]
    return merged
