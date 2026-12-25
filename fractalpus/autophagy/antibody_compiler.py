"""Counterfactual Negative-Ledger Antibody Compiler.

Compiles ``AUTO_REVERT`` receipts from ``.ops/negative_ledger.jsonl`` into
deterministic, expiring pre-launch / pre-PR antibodies so future shifts and
evolution branches do not re-attempt falsified dead ends.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
import json
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Any

from fractalpus.consolidation.autophagy import DEFAULT_AUTOPHAGY_TTL_DAYS
from fractalpus.rsi._io import (
    atomic_write_json,
    file_lock,
    read_jsonl_safe,
    sha256_bytes,
    sha256_canonical_json,
    utc_now_iso,
)

__all__ = [
    "AUTO_REVERT_EVENT_TYPES",
    "Antibody",
    "AntibodyMatch",
    "AntibodyVerdict",
    "CompileResult",
    "DEFAULT_LEDGER_RELPATH",
    "DEFAULT_STORE_RELPATH",
    "DEFAULT_TTL_DAYS",
    "SCHEMA_VERSION",
    "VERDICT_ALLOW",
    "VERDICT_BLOCK",
    "VERDICT_WARN",
    "check_launch_candidate",
    "check_pr_diff",
    "compile_antibodies",
    "compute_diff_hash",
    "extract_files_from_diff",
    "is_antibody_expired",
    "load_antibody_store",
    "main",
    "normalize_patch_tokens",
    "parse_negative_ledger",
    "save_antibody_store",
    "validate_safe_regex",
]

SCHEMA_VERSION = "1.0"
DEFAULT_LEDGER_RELPATH = Path(".ops/negative_ledger.jsonl")
DEFAULT_STORE_RELPATH = Path(".ops/autophagy/antibodies.json")
DEFAULT_TTL_DAYS = DEFAULT_AUTOPHAGY_TTL_DAYS

AUTO_REVERT_EVENT_TYPES: frozenset[str] = frozenset({"AUTO_REVERT", "auto_revert"})

VERDICT_ALLOW = "ALLOW"
VERDICT_WARN = "WARN"
VERDICT_BLOCK = "BLOCK"

_MAX_REGEX_LENGTH = 256
# Rejects nested quantifiers such as (a+)+, (a*)*, (.+)+, (a+){2,}
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*?][^)]*\)[+*?{]")
# Rejects backreferences (\1 .. \9) which can trigger exponential backtracking
_BACKREFERENCE_RE = re.compile(r"\\[1-9]")
# Rejects lookbehind assertions with variable-length quantifiers
_QUANTIFIED_LOOKBEHIND_RE = re.compile(r"\(\?<[=!][^)]*[+*?]")

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?|==|!=|<=|>=|->|=>|[{}()\[\].,:;+\-*/=<>!&|^~%]")
_DIFF_FILE_HEADER_RE = re.compile(r"^(?:\+\+\+|---)\s+(?:[ab]/)?(.+?)(?:\t.*)?$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_posix_path(path: str | Path) -> str:
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return ""
    if any(ch in text for ch in ("*", "?", "[")):
        return text
    return PurePosixPath(text).as_posix()


def _normalize_files(files: Sequence[str | Path] | None) -> tuple[str, ...]:
    if not files:
        return ()
    seen: set[str] = set()
    normalized: list[str] = []
    for item in files:
        norm = _normalize_posix_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    normalized.sort()
    return tuple(normalized)


def compute_diff_hash(diff_text: str) -> str:
    """Return deterministic SHA-256 hex digest of a normalized diff string."""
    normalized = diff_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return sha256_bytes(normalized.encode("utf-8"))


def normalize_patch_tokens(diff_text: str) -> str:
    """Compute a whitespace/comment-insensitive token fingerprint for a patch.

    Extracts added/removed lines from unified diffs (or all lines for raw
    snippets), strips inline ``#`` / ``//`` comments, tokenizes, and returns
    ``tok:<24-hex-sha256>``.
    """
    lines = diff_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    has_diff_markers = any(
        line.startswith(("+++ ", "--- ", "@@ ")) for line in lines
    )
    tokens: list[str] = []
    for line in lines:
        if has_diff_markers:
            if line.startswith(("+++ ", "--- ", "@@ ", "diff --git ", "index ")):
                continue
            if not line.startswith(("+", "-")):
                continue
            prefix = line[0]
            body = line[1:]
        else:
            prefix = ""
            body = line

        stripped = body.strip()
        if not stripped or stripped.startswith(("#", "//")):
            continue
        # Strip trailing line comments outside quotes (best-effort)
        for marker in (" #", " //"):
            idx = stripped.find(marker)
            if idx != -1:
                stripped = stripped[:idx].rstrip()
        line_tokens = _TOKEN_RE.findall(stripped)
        if line_tokens:
            if prefix:
                tokens.append(prefix)
            tokens.extend(line_tokens)

    canonical = " ".join(tokens)
    digest = sha256_bytes(canonical.encode("utf-8"))[:24]
    return f"tok:{digest}"


def extract_files_from_diff(diff_text: str) -> tuple[str, ...]:
    """Extract normalized POSIX file paths from unified diff headers."""
    files: list[str] = []
    for line in diff_text.replace("\r\n", "\n").splitlines():
        match = _DIFF_FILE_HEADER_RE.match(line)
        if not match:
            continue
        candidate = match.group(1).strip()
        if candidate == "/dev/null":
            continue
        files.append(candidate)
    return _normalize_files(files)


def validate_safe_regex(pattern: str | None) -> re.Pattern[str] | None:
    """Compile a regex only if it passes static ReDoS safety checks.

    Returns ``None`` if the pattern is empty, too long, contains catastrophic
    backtracking constructs (nested quantifiers, backreferences, quantified
    lookbehinds), or fails to compile.
    """
    if not pattern or not isinstance(pattern, str):
        return None
    if len(pattern) > _MAX_REGEX_LENGTH:
        return None
    if (
        _NESTED_QUANTIFIER_RE.search(pattern)
        or _BACKREFERENCE_RE.search(pattern)
        or _QUANTIFIED_LOOKBEHIND_RE.search(pattern)
    ):
        return None
    try:
        return re.compile(pattern)
    except re.error:
        return None


@dataclass(frozen=True)
class Antibody:
    """Compiled deterministic antibody derived from an ``AUTO_REVERT`` receipt."""

    antibody_id: str
    source_receipt_id: str
    source_receipt_digest: str
    reason: str
    reverted_at: str
    expires_at: str
    scope_repo: str | None = None
    diff_hash: str | None = None
    patch_signature: str | None = None
    owned_files: tuple[str, ...] = field(default_factory=tuple)
    mutation_operator: str | None = None
    regex_pattern: str | None = None
    severity: str = VERDICT_BLOCK
    compiled_at: str = ""
    receipt_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "antibody_id": self.antibody_id,
            "source_receipt_id": self.source_receipt_id,
            "source_receipt_digest": self.source_receipt_digest,
            "scope_repo": self.scope_repo,
            "reason": self.reason,
            "reverted_at": self.reverted_at,
            "expires_at": self.expires_at,
            "diff_hash": self.diff_hash,
            "patch_signature": self.patch_signature,
            "owned_files": list(self.owned_files),
            "mutation_operator": self.mutation_operator,
            "regex_pattern": self.regex_pattern,
            "severity": self.severity,
            "compiled_at": self.compiled_at,
            "receipt_count": self.receipt_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Antibody:
        owned_raw = data.get("owned_files") or ()
        owned_files = (
            _normalize_files(owned_raw)
            if isinstance(owned_raw, (list, tuple))
            else ()
        )
        severity = str(data.get("severity") or VERDICT_BLOCK).upper()
        if severity not in (VERDICT_BLOCK, VERDICT_WARN):
            severity = VERDICT_BLOCK
        return cls(
            antibody_id=str(data["antibody_id"]),
            source_receipt_id=str(data.get("source_receipt_id") or ""),
            source_receipt_digest=str(data.get("source_receipt_digest") or ""),
            scope_repo=str(data["scope_repo"]) if data.get("scope_repo") else None,
            reason=str(data.get("reason") or "AUTO_REVERT counterfactual dead end"),
            reverted_at=str(data.get("reverted_at") or ""),
            expires_at=str(data.get("expires_at") or ""),
            diff_hash=str(data["diff_hash"]) if data.get("diff_hash") else None,
            patch_signature=(
                str(data["patch_signature"]) if data.get("patch_signature") else None
            ),
            owned_files=owned_files,
            mutation_operator=(
                str(data["mutation_operator"])
                if data.get("mutation_operator")
                else None
            ),
            regex_pattern=(
                str(data["regex_pattern"]) if data.get("regex_pattern") else None
            ),
            severity=severity,
            compiled_at=str(data.get("compiled_at") or ""),
            receipt_count=max(1, int(data.get("receipt_count", 1))),
        )


@dataclass(frozen=True)
class AntibodyMatch:
    """A single matched antibody with provenance and counterfactual explanation."""

    antibody_id: str
    source_receipt_id: str
    source_receipt_digest: str
    match_kind: str
    severity: str
    reason: str
    expires_at: str
    evidence: dict[str, Any]
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "antibody_id": self.antibody_id,
            "source_receipt_id": self.source_receipt_id,
            "source_receipt_digest": self.source_receipt_digest,
            "match_kind": self.match_kind,
            "severity": self.severity,
            "reason": self.reason,
            "expires_at": self.expires_at,
            "evidence": dict(self.evidence),
            "explanation": self.explanation,
        }


@dataclass(frozen=True)
class AntibodyVerdict:
    """Structured pre-launch or pre-PR antibody check result."""

    verdict: str
    matches: tuple[AntibodyMatch, ...]
    checked_count: int
    expired_skipped_count: int
    scope_repo: str | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "matches": [m.to_dict() for m in self.matches],
            "matched_antibody_ids": [m.antibody_id for m in self.matches],
            "checked_count": self.checked_count,
            "expired_skipped_count": self.expired_skipped_count,
            "scope_repo": self.scope_repo,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class CompileResult:
    """Summary of compiling a negative ledger into the antibody store."""

    store_path: str
    ledger_path: str
    total_receipts_read: int
    auto_revert_receipts: int
    compiled_count: int
    active_count: int
    expired_count: int
    deduplicated_count: int
    skipped_malformed: int
    antibodies: tuple[Antibody, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "store_path": self.store_path,
            "ledger_path": self.ledger_path,
            "total_receipts_read": self.total_receipts_read,
            "auto_revert_receipts": self.auto_revert_receipts,
            "compiled_count": self.compiled_count,
            "active_count": self.active_count,
            "expired_count": self.expired_count,
            "deduplicated_count": self.deduplicated_count,
            "skipped_malformed": self.skipped_malformed,
            "antibodies": [ab.to_dict() for ab in self.antibodies],
        }


def is_antibody_expired(
    antibody: Antibody,
    *,
    now: datetime | None = None,
) -> bool:
    """Return ``True`` if the antibody's ``expires_at`` timestamp is in the past."""
    ref_now = (now or _utc_now()).astimezone(timezone.utc)
    exp = _parse_iso_utc(antibody.expires_at)
    if exp is None:
        return True
    return ref_now >= exp


def _is_auto_revert_receipt(record: Mapping[str, Any]) -> bool:
    for key in ("event", "event_type", "action", "verdict", "status", "outcome"):
        val = record.get(key)
        if isinstance(val, str) and val.strip() in AUTO_REVERT_EVENT_TYPES:
            return True
    return False


def parse_negative_ledger(
    ledger_path: Path | str = DEFAULT_LEDGER_RELPATH,
) -> tuple[list[dict[str, Any]], int]:
    """Read ``.ops/negative_ledger.jsonl`` and return ``(auto_revert_receipts, total_read)``.

    Missing files and malformed JSONL lines are handled safely without raising.
    """
    records = read_jsonl_safe(ledger_path)
    auto_reverts = [rec for rec in records if _is_auto_revert_receipt(rec)]
    return auto_reverts, len(records)


def _compile_single_receipt(
    receipt: Mapping[str, Any],
    *,
    now: datetime,
    default_ttl_days: int,
) -> Antibody | None:
    diff_hash = str(receipt["diff_hash"]).strip() if receipt.get("diff_hash") else None
    patch_signature = (
        str(receipt["patch_signature"]).strip()
        if receipt.get("patch_signature")
        else None
    )
    if not patch_signature and isinstance(receipt.get("diff_text"), str) and receipt["diff_text"].strip():
        patch_signature = normalize_patch_tokens(receipt["diff_text"])
    if not diff_hash and isinstance(receipt.get("diff_text"), str) and receipt["diff_text"].strip():
        diff_hash = compute_diff_hash(receipt["diff_text"])

    raw_files = receipt.get("owned_files")
    if isinstance(raw_files, str):
        owned_files = _normalize_files([raw_files])
    elif isinstance(raw_files, Sequence):
        owned_files = _normalize_files(raw_files)
    else:
        owned_files = ()

    mutation_operator = (
        str(receipt["mutation_operator"]).strip()
        if receipt.get("mutation_operator")
        else None
    )

    raw_regex = receipt.get("regex_pattern")
    regex_pattern: str | None = None
    if isinstance(raw_regex, str) and raw_regex.strip():
        if validate_safe_regex(raw_regex.strip()) is not None:
            regex_pattern = raw_regex.strip()

    # Must have at least one actionable matching criterion
    has_file_op = bool(owned_files and mutation_operator)
    if not any((diff_hash, patch_signature, has_file_op, regex_pattern)):
        return None

    scope_repo = (
        str(receipt["scope_repo"]).strip() if receipt.get("scope_repo") else None
    )
    reason = str(receipt.get("reason") or "").strip() or "AUTO_REVERT counterfactual dead end"

    reverted_dt = _parse_iso_utc(
        str(receipt.get("reverted_at") or receipt.get("timestamp") or "")
    ) or now
    expires_dt = _parse_iso_utc(str(receipt.get("expires_at") or ""))
    if expires_dt is None:
        expires_dt = reverted_dt + timedelta(days=max(1, int(default_ttl_days)))

    severity = str(receipt.get("severity") or VERDICT_BLOCK).strip().upper()
    if severity not in (VERDICT_BLOCK, VERDICT_WARN):
        severity = VERDICT_BLOCK

    receipt_digest = sha256_canonical_json(dict(receipt))
    receipt_id = str(
        receipt.get("receipt_id")
        or receipt.get("id")
        or f"rcpt-{receipt_digest[:16]}"
    )

    # Deterministic identity from matching criteria + scope_repo for idempotent deduplication
    identity_payload = {
        "scope_repo": scope_repo,
        "diff_hash": diff_hash,
        "patch_signature": patch_signature,
        "owned_files": list(owned_files),
        "mutation_operator": mutation_operator,
        "regex_pattern": regex_pattern,
    }
    antibody_id = f"ab-{sha256_canonical_json(identity_payload)[:16]}"

    return Antibody(
        antibody_id=antibody_id,
        source_receipt_id=receipt_id,
        source_receipt_digest=receipt_digest,
        scope_repo=scope_repo,
        reason=reason,
        reverted_at=_format_utc(reverted_dt),
        expires_at=_format_utc(expires_dt),
        diff_hash=diff_hash,
        patch_signature=patch_signature,
        owned_files=owned_files,
        mutation_operator=mutation_operator,
        regex_pattern=regex_pattern,
        severity=severity,
        compiled_at=_format_utc(now),
        receipt_count=1,
    )


def _merge_duplicate_antibody(existing: Antibody, incoming: Antibody) -> Antibody:
    """Keep the freshest provenance/expiry while incrementing receipt_count."""
    existing_rev = _parse_iso_utc(existing.reverted_at)
    incoming_rev = _parse_iso_utc(incoming.reverted_at)
    fresher = (
        incoming
        if (incoming_rev is not None and (existing_rev is None or incoming_rev >= existing_rev))
        else existing
    )
    existing_exp = _parse_iso_utc(existing.expires_at)
    incoming_exp = _parse_iso_utc(incoming.expires_at)
    max_exp = fresher.expires_at
    if existing_exp and incoming_exp:
        max_exp = _format_utc(max(existing_exp, incoming_exp))

    severity = (
        VERDICT_BLOCK
        if VERDICT_BLOCK in (existing.severity, incoming.severity)
        else VERDICT_WARN
    )
    return Antibody(
        antibody_id=fresher.antibody_id,
        source_receipt_id=fresher.source_receipt_id,
        source_receipt_digest=fresher.source_receipt_digest,
        scope_repo=fresher.scope_repo,
        reason=fresher.reason,
        reverted_at=fresher.reverted_at,
        expires_at=max_exp,
        diff_hash=fresher.diff_hash,
        patch_signature=fresher.patch_signature,
        owned_files=fresher.owned_files,
        mutation_operator=fresher.mutation_operator,
        regex_pattern=fresher.regex_pattern,
        severity=severity,
        compiled_at=fresher.compiled_at,
        receipt_count=existing.receipt_count + incoming.receipt_count,
    )


def save_antibody_store(
    store_path: Path | str,
    antibodies: Sequence[Antibody],
) -> Path:
    """Atomically persist compiled antibodies as canonical JSON."""
    target = Path(store_path)
    ordered = sorted(antibodies, key=lambda ab: ab.antibody_id)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": utc_now_iso(),
        "count": len(ordered),
        "antibodies": [ab.to_dict() for ab in ordered],
    }
    with file_lock(target):
        return atomic_write_json(target, payload)


def load_antibody_store(
    store_path: Path | str = DEFAULT_STORE_RELPATH,
) -> list[Antibody]:
    """Load persisted antibodies safely; returns empty list if missing/corrupt."""
    target = Path(store_path)
    if not target.exists():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if not isinstance(raw, Mapping):
        return []
    items = raw.get("antibodies")
    if not isinstance(items, list):
        return []
    loaded: list[Antibody] = []
    for item in items:
        if not isinstance(item, Mapping) or not item.get("antibody_id"):
            continue
        try:
            loaded.append(Antibody.from_dict(item))
        except (KeyError, TypeError, ValueError):
            continue
    return loaded


def compile_antibodies(
    ledger_path: Path | str = DEFAULT_LEDGER_RELPATH,
    store_path: Path | str = DEFAULT_STORE_RELPATH,
    *,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_TTL_DAYS,
    persist: bool = True,
) -> CompileResult:
    """Compile ``AUTO_REVERT`` receipts from ``ledger_path`` into ``store_path``.

    Idempotent: repeated runs over the same ledger produce the exact same
    deduplicated antibody set without store bloat.
    """
    ref_now = (now or _utc_now()).astimezone(timezone.utc)
    auto_reverts, total_read = parse_negative_ledger(ledger_path)

    dedup: dict[str, Antibody] = {}
    skipped_malformed = 0
    deduplicated_count = 0

    for receipt in auto_reverts:
        compiled = _compile_single_receipt(
            receipt,
            now=ref_now,
            default_ttl_days=default_ttl_days,
        )
        if compiled is None:
            skipped_malformed += 1
            continue
        if compiled.antibody_id in dedup:
            dedup[compiled.antibody_id] = _merge_duplicate_antibody(
                dedup[compiled.antibody_id], compiled
            )
            deduplicated_count += 1
        else:
            dedup[compiled.antibody_id] = compiled

    ordered = tuple(sorted(dedup.values(), key=lambda ab: ab.antibody_id))
    active_count = sum(1 for ab in ordered if not is_antibody_expired(ab, now=ref_now))
    expired_count = len(ordered) - active_count

    if persist:
        save_antibody_store(store_path, ordered)

    return CompileResult(
        store_path=str(store_path),
        ledger_path=str(ledger_path),
        total_receipts_read=total_read,
        auto_revert_receipts=len(auto_reverts),
        compiled_count=len(ordered),
        active_count=active_count,
        expired_count=expired_count,
        deduplicated_count=deduplicated_count,
        skipped_malformed=skipped_malformed,
        antibodies=ordered,
    )


def _files_overlap(
    candidate_files: Sequence[str],
    antibody_patterns: Sequence[str],
) -> list[str]:
    matched: list[str] = []
    for cfile in candidate_files:
        for pat in antibody_patterns:
            if cfile == pat or fnmatchcase(cfile, pat) or fnmatchcase(pat, cfile):
                if cfile not in matched:
                    matched.append(cfile)
                break
    return matched


def _scope_matches(antibody_scope: str | None, candidate_scope: str | None) -> bool:
    if not antibody_scope:
        return True
    if not candidate_scope:
        return True
    return antibody_scope.strip().lower() == candidate_scope.strip().lower()


def check_launch_candidate(
    *,
    owned_files: Sequence[str | Path] = (),
    mutation_operator: str | None = None,
    patch_signature: str | None = None,
    diff_hash: str | None = None,
    diff_text: str | None = None,
    scope_repo: str | None = None,
    antibodies: Sequence[Antibody] | None = None,
    store_path: Path | str = DEFAULT_STORE_RELPATH,
    now: datetime | None = None,
) -> AntibodyVerdict:
    """Deterministically check a launch candidate against active antibodies."""
    ref_now = (now or _utc_now()).astimezone(timezone.utc)
    pool = list(antibodies) if antibodies is not None else load_antibody_store(store_path)

    norm_files = _normalize_files(owned_files)
    eff_diff_hash = diff_hash.strip() if isinstance(diff_hash, str) and diff_hash.strip() else None
    eff_patch_sig = (
        patch_signature.strip()
        if isinstance(patch_signature, str) and patch_signature.strip()
        else None
    )
    if diff_text and diff_text.strip():
        if not eff_diff_hash:
            eff_diff_hash = compute_diff_hash(diff_text)
        if not eff_patch_sig:
            eff_patch_sig = normalize_patch_tokens(diff_text)
    eff_operator = (
        mutation_operator.strip()
        if isinstance(mutation_operator, str) and mutation_operator.strip()
        else None
    )

    matches: list[AntibodyMatch] = []
    checked_count = 0
    expired_skipped = 0

    for ab in pool:
        if is_antibody_expired(ab, now=ref_now):
            expired_skipped += 1
            continue
        if not _scope_matches(ab.scope_repo, scope_repo):
            continue
        checked_count += 1

        match_kind: str | None = None
        evidence: dict[str, Any] = {}

        if eff_diff_hash and ab.diff_hash and eff_diff_hash == ab.diff_hash:
            match_kind = "diff_hash"
            evidence = {"diff_hash": eff_diff_hash}
        elif (
            eff_patch_sig
            and ab.patch_signature
            and eff_patch_sig == ab.patch_signature
        ):
            match_kind = "patch_signature"
            evidence = {"patch_signature": eff_patch_sig}
        elif (
            eff_operator
            and ab.mutation_operator
            and eff_operator.lower() == ab.mutation_operator.lower()
            and norm_files
            and ab.owned_files
        ):
            overlap = _files_overlap(norm_files, ab.owned_files)
            if overlap:
                match_kind = "file_operator"
                evidence = {
                    "mutation_operator": eff_operator,
                    "matched_files": overlap,
                }
        elif diff_text and ab.regex_pattern:
            compiled_re = validate_safe_regex(ab.regex_pattern)
            if compiled_re is not None:
                found = compiled_re.search(diff_text)
                if found:
                    match_kind = "regex"
                    evidence = {
                        "regex_pattern": ab.regex_pattern,
                        "matched_excerpt": found.group(0)[:120],
                    }

        if match_kind is not None:
            explanation = (
                f"Matched antibody {ab.antibody_id} ({match_kind}) from AUTO_REVERT "
                f"receipt {ab.source_receipt_id}: {ab.reason} (expires {ab.expires_at})"
            )
            matches.append(
                AntibodyMatch(
                    antibody_id=ab.antibody_id,
                    source_receipt_id=ab.source_receipt_id,
                    source_receipt_digest=ab.source_receipt_digest,
                    match_kind=match_kind,
                    severity=ab.severity,
                    reason=ab.reason,
                    expires_at=ab.expires_at,
                    evidence=evidence,
                    explanation=explanation,
                )
            )

    if any(m.severity == VERDICT_BLOCK for m in matches):
        verdict = VERDICT_BLOCK
    elif matches:
        verdict = VERDICT_WARN
    else:
        verdict = VERDICT_ALLOW

    summary = (
        f"{verdict}: {len(matches)} antibody match(es) across {checked_count} active "
        f"({expired_skipped} expired skipped)"
    )
    return AntibodyVerdict(
        verdict=verdict,
        matches=tuple(matches),
        checked_count=checked_count,
        expired_skipped_count=expired_skipped,
        scope_repo=scope_repo,
        summary=summary,
    )


def check_pr_diff(
    diff_text: str,
    *,
    owned_files: Sequence[str | Path] | None = None,
    mutation_operator: str | None = None,
    scope_repo: str | None = None,
    antibodies: Sequence[Antibody] | None = None,
    store_path: Path | str = DEFAULT_STORE_RELPATH,
    now: datetime | None = None,
) -> AntibodyVerdict:
    """Check a unified PR diff against active compiled antibodies."""
    extracted = extract_files_from_diff(diff_text)
    merged_files = _normalize_files(
        list(owned_files or ()) + list(extracted)
    )
    return check_launch_candidate(
        owned_files=merged_files,
        mutation_operator=mutation_operator,
        diff_text=diff_text,
        scope_repo=scope_repo,
        antibodies=antibodies,
        store_path=store_path,
        now=now,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m fractalpus.autophagy.antibody_compiler``."""
    parser = argparse.ArgumentParser(
        prog="antibody-compiler",
        description="Compile negative-ledger AUTO_REVERT receipts into deterministic antibodies and check candidates.",
    )
    sub = parser.add_subparsers(dest="action")

    p_compile = sub.add_parser("compile", help="Compile negative ledger into antibody store")
    p_compile.add_argument("--ledger", default=str(DEFAULT_LEDGER_RELPATH))
    p_compile.add_argument("--store", default=str(DEFAULT_STORE_RELPATH))
    p_compile.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS)
    p_compile.add_argument("--json", action="store_true", dest="as_json")

    p_check = sub.add_parser("check", help="Check launch candidate or PR diff against active antibodies")
    p_check.add_argument("--store", default=str(DEFAULT_STORE_RELPATH))
    p_check.add_argument("--diff-file", default=None)
    p_check.add_argument("--files", default="")
    p_check.add_argument("--operator", default=None)
    p_check.add_argument("--diff-hash", default=None)
    p_check.add_argument("--patch-signature", default=None)
    p_check.add_argument("--scope-repo", default=None)
    p_check.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.action == "compile":
        result = compile_antibodies(
            ledger_path=args.ledger,
            store_path=args.store,
            default_ttl_days=args.ttl_days,
            persist=True,
        )
        if args.as_json:
            print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        else:
            print(
                f"Compiled {result.compiled_count} antibody(ies) "
                f"({result.active_count} active, {result.expired_count} expired, "
                f"{result.deduplicated_count} deduplicated) -> {result.store_path}"
            )
        return 0

    if args.action == "check":
        owned_files = [item.strip() for item in (args.files or "").split(",") if item.strip()]
        if args.diff_file:
            diff_text = Path(args.diff_file).read_text(encoding="utf-8")
            verdict = check_pr_diff(
                diff_text,
                owned_files=owned_files or None,
                mutation_operator=args.operator,
                scope_repo=args.scope_repo,
                store_path=args.store,
            )
        else:
            verdict = check_launch_candidate(
                owned_files=owned_files,
                mutation_operator=args.operator,
                patch_signature=args.patch_signature,
                diff_hash=args.diff_hash,
                scope_repo=args.scope_repo,
                store_path=args.store,
            )
        if args.as_json:
            print(json.dumps(verdict.to_dict(), indent=2, sort_keys=True))
        else:
            print(verdict.summary)
            for match in verdict.matches:
                print(f"  - [{match.severity}] {match.explanation}")
        return 2 if verdict.verdict == VERDICT_BLOCK else 0

    parser.print_help(sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
