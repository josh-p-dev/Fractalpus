"""Lossless handoff compressor and claim-preservation verifier (WN4-05).

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Compresses verbose shift transcripts and ``SHIFT_HANDOFF.json`` payloads into
compact ``CompressedHandoffCapsuleV1`` capsules while guaranteeing 100%
retention of irreducible anchors:
  - founder_rulings
  - uuids
  - commit_shas
  - issue_pr_refs
  - file_paths
  - exit_codes
  - tensions_and_hedges
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "CompressedHandoffCapsuleV1"
VERIFICATION_SCHEMA_VERSION = "LosslessVerificationResultV1"
ORGAN_ID = "fractalpus.consolidation.lossless_handoff_compressor"
DEFAULT_MAX_BYTES = 4096
DEFAULT_BUDGET_MS = 500.0

ANCHOR_CATEGORIES: tuple[str, ...] = (
    "founder_rulings",
    "uuids",
    "commit_shas",
    "issue_pr_refs",
    "file_paths",
    "exit_codes",
    "tensions_and_hedges",
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LosslessCompressionError(ValueError):
    """Base error for lossless handoff compression failures."""


class LosslessAnchorDroppedError(LosslessCompressionError):
    """Raised when one or more irreducible anchors are missing after compression."""

    def __init__(
        self,
        message: str,
        *,
        missing_anchors: dict[str, list[str]] | None = None,
        result: LosslessVerificationResult | None = None,
    ) -> None:
        super().__init__(message)
        self.missing_anchors: dict[str, list[str]] = (
            {k: list(v) for k, v in missing_anchors.items()}
            if missing_anchors
            else {}
        )
        self.result: LosslessVerificationResult | None = result


class BudgetOverflowError(LosslessAnchorDroppedError):
    """Raised when irreducible anchors alone exceed the strict byte budget."""

    def __init__(
        self,
        message: str,
        *,
        required_bytes: int,
        budget_bytes: int,
        missing_anchors: dict[str, list[str]] | None = None,
        result: LosslessVerificationResult | None = None,
    ) -> None:
        super().__init__(
            message,
            missing_anchors=missing_anchors,
            result=result,
        )
        self.required_bytes: int = int(required_bytes)
        self.budget_bytes: int = int(budget_bytes)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class LosslessVerificationResult:
    """Verification report checking 100% retention of irreducible anchors."""

    schema_version: str = VERIFICATION_SCHEMA_VERSION
    passed: bool = False
    source_anchor_count: int = 0
    retained_anchor_count: int = 0
    missing_anchors: dict[str, list[str]] = field(default_factory=dict)
    checked_categories: list[str] = field(default_factory=lambda: list(ANCHOR_CATEGORIES))
    anchor_digest_source: str = ""
    anchor_digest_capsule: str | None = None
    digest_match: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": bool(self.passed),
            "source_anchor_count": int(self.source_anchor_count),
            "retained_anchor_count": int(self.retained_anchor_count),
            "missing_anchors": {k: list(v) for k, v in self.missing_anchors.items()},
            "checked_categories": list(self.checked_categories),
            "anchor_digest_source": str(self.anchor_digest_source),
            "anchor_digest_capsule": self.anchor_digest_capsule,
            "digest_match": bool(self.digest_match),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


@dataclass
class CompressedHandoffCapsuleV1:
    """Compact lossless handoff capsule with verified irreducible anchors."""

    schema_version: str = SCHEMA_VERSION
    anchors: dict[str, list[str]] = field(default_factory=dict)
    distilled_summary: str = ""
    anchor_digest: str = ""
    verification: dict[str, Any] = field(default_factory=dict)
    source_bytes: int = 0
    compressed_bytes: int = 0
    compression_ratio: float = 0.0
    budget_bytes: int = DEFAULT_MAX_BYTES
    within_budget: bool = True
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "anchors": {cat: list(self.anchors.get(cat, [])) for cat in ANCHOR_CATEGORIES},
            "distilled_summary": self.distilled_summary,
            "anchor_digest": self.anchor_digest,
            "verification": dict(self.verification),
            "source_bytes": int(self.source_bytes),
            "compressed_bytes": int(self.compressed_bytes),
            "compression_ratio": float(self.compression_ratio),
            "budget_bytes": int(self.budget_bytes),
            "within_budget": bool(self.within_budget),
            "elapsed_ms": float(self.elapsed_ms),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def byte_size(self) -> int:
        return len(self.to_json().encode("utf-8"))


# ---------------------------------------------------------------------------
# DecisionEffectV1 telemetry helper (fail-open, respects FRACTALPUS_OPS_DIR)
# ---------------------------------------------------------------------------


def _emit_consolidation_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if dry_run or (detail and detail.get("dry_run")):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and (explicit_ops_dir or Path(ops_dir).is_dir()):
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase=f"consolidation:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pre-compiled patterns & structured key sets
# ---------------------------------------------------------------------------

_FOUNDER_KEYS = frozenset(
    {
        "stop_condition",
        "stop_conditions",
        "founder_ruling",
        "founder_rulings",
        "founder_directive",
        "founder_directives",
        "non_negotiable",
        "non_negotiables",
        "rulings",
        "invariants",
    }
)

_COMMIT_KEYS = frozenset(
    {
        "commit",
        "commit_sha",
        "head_sha",
        "base_sha",
        "merge_sha",
        "parent_commit",
        "rev",
        "revision",
        "sha",
    }
)

_ISSUE_PR_KEYS = frozenset(
    {
        "issue",
        "issue_number",
        "pr",
        "pr_number",
        "epic",
        "epic_number",
    }
)

_EXIT_CODE_KEYS = frozenset(
    {
        "exit_code",
        "returncode",
        "return_code",
        "rc",
    }
)

_TENSION_KEYS = frozenset(
    {
        "tensions",
        "unresolved_tensions",
        "disagreements",
        "blockers",
        "open_questions",
        "risks",
        "hedges",
        "falsified",
        "falsified_paths",
        "falsified_hypotheses",
        "rejected_paths",
        "dead_ends",
        "caveats",
        "uncertainties",
        "competing_views",
        "dissent",
    }
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

_HEX_7_40_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")
_HAS_HEX_ALPHA_RE = re.compile(r"[a-fA-F]")

_COMMIT_LABEL_RE = re.compile(
    r"(?i)\b(?:commit_sha|merge_commit|parent_commit|commit|sha1|sha|head|base|revision|rev|tip|hash)"
    r"(?:\s*[:=]\s*|\s+)`?([0-9a-fA-F]{7,40})(?![0-9a-fA-F])"
)

_ISSUE_PR_RE = re.compile(
    r"(?<![A-Za-z0-9_&#])(?:(?:PR|Issue|Closes|Fixes|Part of|Resolves)\s+)?#([1-9]\d{0,6})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_WINDOWS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[A-Za-z0-9._-]+\\)+[A-Za-z0-9._-]+"
)

_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]+"
)

_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.-])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\."
    r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|rs|blood|md|json|jsonl|toml|ya?ml|"
    r"sh|ps1|bat|cmd|sql|txt|cfg|ini|html|css|xml|csv|lock|go|java|c|cpp|h|hpp)\b"
)

_EXIT_CODE_RE = re.compile(
    r"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(-?\d+)\b"
)

_FOUNDER_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\bstop_condition\s*[:=]"
    r"|\bfounder\s+(?:ruling|directive|invariant|decision|mandate)\s*[:=]"
    r"|\bruling\s*[:=]"
    r"|\bnon[- ]negotiable\s*[:=]"
    r"|\[FOUNDER_RULING\]"
    r"|\[STOP_CONDITION\]"
    r")"
)

_TENSION_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:tension|unresolved|disagreement|blocker|blocked by|falsified path|falsified|"
    r"rejected|caveat|hedge|uncertainty|competing view|dissent|open question|unverified|disputed)\s*[:=]"
    r"|\bnot yet verified\b"
    r"|\[(?:TENSION|BLOCKER|FALSIFIED|HEDGE|DISAGREEMENT|UNVERIFIED|OPEN_QUESTION)\]"
    r"|\b(?:remains contested|cannot confirm|hypothesized but|contradicts|needs live verification|might be)\b"
    r")"
)

_TRAILING_PATH_PUNCT = ".,;:!?)'\""

_WS_COLLAPSE_RE = re.compile(r"\s+")
_NOISE_LINE_RE = re.compile(r"^[\s\-_=*~`#|:;,.+]+$")
_BOILERPLATE_SUBSTRINGS = (
    "heartbeat",
    "polling status",
    "waiting for notification",
    "still running",
    "noop tick",
    "debug keepalive",
    "progress update: 0%",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _empty_anchors() -> dict[str, list[str]]:
    return {cat: [] for cat in ANCHOR_CATEGORIES}


def _collapse_ws(text: str) -> str:
    return _WS_COLLAPSE_RE.sub(" ", text).strip()


def _normalize_path_token(raw: str) -> str:
    cleaned = raw.rstrip(_TRAILING_PATH_PUNCT)
    return cleaned


def _is_valid_free_text_sha(token: str) -> bool:
    if not _HEX_7_40_RE.fullmatch(token):
        return False
    if not _HAS_DIGIT_RE.search(token):
        return False
    if len(token) < 12 and not _HAS_HEX_ALPHA_RE.search(token):
        return False
    return True


def _is_valid_structured_sha(token: str) -> bool:
    return bool(_HEX_7_40_RE.fullmatch(token) and _HAS_DIGIT_RE.search(token))


def _mask_uuid_spans(text: str) -> str:
    if "-" not in text:
        return text
    return _UUID_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _source_to_text_and_bytes(
    source: str | bytes | Path | Mapping[str, Any],
) -> tuple[str, int, Any]:
    """Return ``(text_repr, source_bytes, parsed_obj_or_None)``."""
    if isinstance(source, Path):
        raw_bytes = source.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, (bytes, bytearray)):
        raw_bytes = bytes(source)
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, Mapping):
        text = json.dumps(dict(source), ensure_ascii=False, separators=(",", ":"))
        return text, len(text.encode("utf-8")), dict(source)
    if isinstance(source, str):
        return source, len(source.encode("utf-8")), None
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


def _extract_from_free_text(
    text: str,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if not text:
        return

    # 1. UUIDs (extract before masking for SHA scan)
    if "-" in text:
        for match in _UUID_RE.finditer(text):
            val = match.group(0)
            low = val.lower()
            if low not in uuid_seen:
                uuid_seen.add(low)
                uuid_out.append(val)

    # 2. Commit SHAs (mask UUID spans first)
    masked = _mask_uuid_spans(text)
    for match in _COMMIT_LABEL_RE.finditer(masked):
        candidate = match.group(1)
        if _is_valid_free_text_sha(candidate):
            low = candidate.lower()
            if low not in sha_seen:
                sha_seen.add(low)
                sha_out.append(candidate)

    # 3. Issue / PR refs
    if "#" in text:
        for match in _ISSUE_PR_RE.finditer(text):
            num = int(match.group(1))
            if num > 0:
                issue_set.add(num)

    # 4. File paths (Windows, POSIX absolute, relative repo paths)
    if "\\" in text:
        for match in _WINDOWS_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
    if "/" in text:
        for match in _POSIX_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
        for match in _REL_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)

    # 5. Exit codes
    for match in _EXIT_CODE_RE.finditer(text):
        exit_set.add(int(match.group(1)))

    # 6. Line-level founder rulings and tensions/hedges
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _FOUNDER_LINE_RE.search(line):
            normalized = _collapse_ws(line)
            if normalized not in founder_seen:
                founder_seen.add(normalized)
                founder_out.append(normalized)
        if _TENSION_LINE_RE.search(line):
            normalized = _collapse_ws(line)
            if normalized not in tension_seen:
                tension_seen.add(normalized)
                tension_out.append(normalized)


def _walk_structured(
    obj: Any,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key = str(raw_key).strip().lower()

            if key in _FOUNDER_KEYS:
                _collect_verbatim_entries(value, founder_seen, founder_out)
            if key in _TENSION_KEYS:
                _collect_verbatim_entries(value, tension_seen, tension_out)
            if key in _COMMIT_KEYS:
                _collect_structured_shas(value, sha_seen, sha_out)
            if key in _ISSUE_PR_KEYS:
                _collect_structured_issues(value, issue_set)
            if key in _EXIT_CODE_KEYS:
                _collect_structured_exit_codes(value, exit_set)

            _walk_structured(
                value,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _walk_structured(
                item,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, str):
        _extract_from_free_text(
            obj,
            founder_seen=founder_seen,
            founder_out=founder_out,
            uuid_seen=uuid_seen,
            uuid_out=uuid_out,
            sha_seen=sha_seen,
            sha_out=sha_out,
            issue_set=issue_set,
            path_set=path_set,
            exit_set=exit_set,
            tension_seen=tension_seen,
            tension_out=tension_out,
        )


def _collect_verbatim_entries(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cleaned = _collapse_ws(value)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_verbatim_entries(item, seen, out)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(v, str):
                cleaned = _collapse_ws(v)
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(cleaned)
            else:
                _collect_verbatim_entries(v, seen, out)
    elif value is not None and not isinstance(value, bool):
        cleaned = _collapse_ws(str(value))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)


def _collect_structured_shas(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cand = value.strip()
        if _is_valid_structured_sha(cand):
            low = cand.lower()
            if low not in seen:
                seen.add(low)
                out.append(cand)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_shas(item, seen, out)


def _collect_structured_issues(value: Any, issue_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if value > 0:
            issue_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("#"):
            stripped = stripped[1:]
        if stripped.isdigit():
            num = int(stripped)
            if num > 0:
                issue_set.add(num)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_issues(item, issue_set)


def _collect_structured_exit_codes(value: Any, exit_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        exit_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            exit_set.add(int(stripped))
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_exit_codes(item, exit_set)


# ---------------------------------------------------------------------------
# Public API: Extraction & Digest
# ---------------------------------------------------------------------------


def extract_irreducible_anchors(
    source: str | bytes | Path | Mapping[str, Any],
) -> dict[str, list[str]]:
    """Extract all 7 categories of irreducible anchors from ``source``.

    Supports plain text / markdown / JSON / JSONL strings & bytes, ``Path``,
    and ``Mapping`` (e.g. ``SHIFT_HANDOFF.json``).
    """
    text, _size, parsed_obj = _source_to_text_and_bytes(source)

    founder_seen: set[str] = set()
    founder_out: list[str] = []
    uuid_seen: set[str] = set()
    uuid_out: list[str] = []
    sha_seen: set[str] = set()
    sha_out: list[str] = []
    issue_set: set[int] = set()
    path_set: set[str] = set()
    exit_set: set[int] = set()
    tension_seen: set[str] = set()
    tension_out: list[str] = []

    kwargs = dict(
        founder_seen=founder_seen,
        founder_out=founder_out,
        uuid_seen=uuid_seen,
        uuid_out=uuid_out,
        sha_seen=sha_seen,
        sha_out=sha_out,
        issue_set=issue_set,
        path_set=path_set,
        exit_set=exit_set,
        tension_seen=tension_seen,
        tension_out=tension_out,
    )

    if parsed_obj is not None:
        _walk_structured(parsed_obj, **kwargs)
    else:
        stripped = text.strip()
        handled_json = False
        if stripped and stripped[0] in "{[":
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                loaded = None
            if isinstance(loaded, (Mapping, list)):
                _walk_structured(loaded, **kwargs)
                handled_json = True

        if not handled_json:
            lines = text.splitlines()
            if len(lines) > 1 and any(
                ln.lstrip().startswith("{") for ln in lines[:20]
            ):
                parsed_any = False
                for ln in lines:
                    s = ln.strip()
                    if not s:
                        continue
                    if s[0] in "{[":
                        try:
                            item = json.loads(s)
                            _walk_structured(item, **kwargs)
                            parsed_any = True
                            continue
                        except json.JSONDecodeError:
                            pass
                    _extract_from_free_text(ln, **kwargs)
                if not parsed_any:
                    pass
            else:
                _extract_from_free_text(text, **kwargs)

    return {
        "founder_rulings": founder_out,
        "uuids": sorted(uuid_out, key=lambda s: s.lower()),
        "commit_shas": sorted(sha_out, key=lambda s: s.lower()),
        "issue_pr_refs": [f"#{n}" for n in sorted(issue_set)],
        "file_paths": sorted(path_set),
        "exit_codes": [f"exit_code={n}" for n in sorted(exit_set)],
        "tensions_and_hedges": tension_out,
    }


def _normalize_anchors(anchors: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for cat in ANCHOR_CATEGORIES:
        raw = anchors.get(cat, [])
        out[cat] = [str(item) for item in raw]
    return out


def compute_anchor_digest(anchors: Mapping[str, Sequence[str]]) -> str:
    """Compute SHA-256 hex digest of canonicalized anchors JSON."""
    normalized = _normalize_anchors(anchors)
    canonical = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# ---------------------------------------------------------------------------
# Public API: Claim-preservation verification
# ---------------------------------------------------------------------------


def _collect_all_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.append(str(k))
            _collect_all_strings(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_all_strings(item, out)
    elif obj is not None:
        out.append(str(obj))


def _anchor_present_in_text(category: str, anchor: str, haystack: str, haystack_low: str) -> bool:
    if category == "uuids":
        return anchor.lower() in haystack_low
    if category == "commit_shas":
        pat = re.compile(rf"(?<![0-9a-fA-F]){re.escape(anchor)}(?![0-9a-fA-F])", re.IGNORECASE)
        return bool(pat.search(haystack))
    if category == "issue_pr_refs":
        pat = re.compile(rf"(?<![A-Za-z0-9_&#]){re.escape(anchor)}(?![A-Za-z0-9_])")
        return bool(pat.search(haystack))
    if category == "exit_codes":
        code = anchor.split("=", 1)[1] if "=" in anchor else anchor
        pat = re.compile(
            rf"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(?<![\d-]){re.escape(code)}(?!\d)\b"
        )
        return bool(pat.search(haystack))
    return anchor in haystack


def verify_claim_preservation(
    source: str | bytes | Path | Mapping[str, Any],
    capsule: CompressedHandoffCapsuleV1 | Mapping[str, Any] | str | bytes | Path,
    *,
    strict: bool = False,
) -> LosslessVerificationResult:
    """Verify 100% of irreducible anchors extracted from ``source`` exist in ``capsule``."""
    source_anchors = extract_irreducible_anchors(source)
    source_digest = compute_anchor_digest(source_anchors)
    source_count = sum(len(source_anchors[c]) for c in ANCHOR_CATEGORIES)

    structured_anchors: Mapping[str, Any] | None = None
    embedded_digest: str | None = None

    if isinstance(capsule, CompressedHandoffCapsuleV1):
        structured_anchors = capsule.anchors
        embedded_digest = capsule.anchor_digest or None
    elif isinstance(capsule, Mapping) and isinstance(capsule.get("anchors"), Mapping):
        structured_anchors = capsule["anchors"]
        raw_d = capsule.get("anchor_digest")
        embedded_digest = str(raw_d) if raw_d is not None and str(raw_d) else None
    elif isinstance(capsule, (str, bytes, bytearray, Path)):
        text_c, _sz, _parsed = _source_to_text_and_bytes(capsule)
        stripped = text_c.strip()
        if stripped.startswith("{"):
            try:
                maybe_obj = json.loads(stripped)
            except json.JSONDecodeError:
                maybe_obj = None
            if isinstance(maybe_obj, Mapping) and isinstance(maybe_obj.get("anchors"), Mapping):
                structured_anchors = maybe_obj["anchors"]
                raw_d = maybe_obj.get("anchor_digest")
                embedded_digest = str(raw_d) if raw_d is not None and str(raw_d) else None

    missing: dict[str, list[str]] = {}
    retained = 0
    capsule_digest: str | None = None
    digest_match = False

    if structured_anchors is not None:
        normalized_cap = _normalize_anchors(structured_anchors)
        capsule_digest = compute_anchor_digest(normalized_cap)
        if embedded_digest is not None:
            digest_match = (embedded_digest == capsule_digest) and (capsule_digest == source_digest)
        else:
            digest_match = capsule_digest == source_digest

        for cat in ANCHOR_CATEGORIES:
            cap_items = normalized_cap.get(cat, [])
            if cat in ("uuids", "commit_shas"):
                cap_set = {x.lower() for x in cap_items}
                for anchor in source_anchors[cat]:
                    if anchor.lower() in cap_set:
                        retained += 1
                    else:
                        missing.setdefault(cat, []).append(anchor)
            else:
                cap_set = set(cap_items)
                for anchor in source_anchors[cat]:
                    if anchor in cap_set:
                        retained += 1
                    else:
                        missing.setdefault(cat, []).append(anchor)

        passed = (not missing) and (digest_match if source_count > 0 else True)
    else:
        if isinstance(capsule, (str, bytes, bytearray, Path)):
            haystack, _sz, _p = _source_to_text_and_bytes(capsule)
        else:
            parts: list[str] = []
            _collect_all_strings(capsule, parts)
            haystack = "\n".join(parts)
        haystack_low = haystack.lower()

        for cat in ANCHOR_CATEGORIES:
            for anchor in source_anchors[cat]:
                if _anchor_present_in_text(cat, anchor, haystack, haystack_low):
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)
        capsule_digest = None
        digest_match = False
        passed = not missing

    result = LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=passed,
        source_anchor_count=source_count,
        retained_anchor_count=retained,
        missing_anchors=missing,
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=source_digest,
        anchor_digest_capsule=capsule_digest,
        digest_match=digest_match,
    )
    if strict and not result.passed:
        missing_total = sum(len(v) for v in missing.values())
        msg = (
            f"Lossless anchor preservation failed: {missing_total} missing anchor(s), "
            f"digest_match={digest_match}"
        )
        raise LosslessAnchorDroppedError(msg, missing_anchors=missing, result=result)
    return result


# ---------------------------------------------------------------------------
# Public API: Compression
# ---------------------------------------------------------------------------


def _score_summary_line(line: str) -> int:
    low = line.lower()
    if any(b in low for b in _BOILERPLATE_SUBSTRINGS):
        return -10
    score = 0
    if line.startswith("#") or line.startswith("##"):
        score += 4
    for kw in (
        "summary",
        "decision",
        "result",
        "passed",
        "failed",
        "merged",
        "verified",
        "metric",
        "latency",
        "sla",
        "budget",
        "warning",
        "error",
        "next",
        "action",
        "status",
    ):
        if kw in low:
            score += 2
    if any(ch.isdigit() for ch in line):
        score += 1
    if 24 <= len(line) <= 180:
        score += 2
    return score


def _collect_candidate_summary_lines(text: str, limit: int = 120) -> list[str]:
    seen: set[str] = set()
    scored: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = _collapse_ws(raw)
        if len(line) < 12 or len(line) > 260:
            continue
        if _NOISE_LINE_RE.fullmatch(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        s = _score_summary_line(line)
        if s >= 0:
            scored.append((s, idx, line))
    scored.sort(key=lambda t: (-t[0], t[1]))
    top = sorted(scored[:limit], key=lambda t: t[1])
    return [line for _s, _idx, line in top]


def _converge_capsule_metrics(capsule: CompressedHandoffCapsuleV1) -> int:
    for precision in (6, 5, 4, 3, 2, 1, 0):
        seen: set[tuple[int, float]] = set()
        for _ in range(8):
            actual = capsule.byte_size()
            ratio = (
                round(actual / capsule.source_bytes, precision)
                if capsule.source_bytes > 0
                else 1.0
            )
            state = (actual, ratio)
            if capsule.compressed_bytes == actual and capsule.compression_ratio == ratio:
                return actual
            if state in seen:
                break
            seen.add(state)
            capsule.compressed_bytes = actual
            capsule.compression_ratio = ratio
    actual = capsule.byte_size()
    capsule.compressed_bytes = actual
    return actual


def _make_placeholder_verification(
    anchors: dict[str, list[str]],
    digest: str,
) -> dict[str, Any]:
    total = sum(len(anchors[c]) for c in ANCHOR_CATEGORIES)
    return LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=True,
        source_anchor_count=total,
        retained_anchor_count=total,
        missing_anchors={},
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=digest,
        anchor_digest_capsule=digest,
        digest_match=True,
    ).to_dict()


def _verify_anchors_against_capsule(
    source_anchors: dict[str, list[str]],
    source_digest: str,
    capsule: CompressedHandoffCapsuleV1,
    *,
    strict: bool = False,
) -> LosslessVerificationResult:
    """Verify ``source_anchors`` against a structured ``CompressedHandoffCapsuleV1``."""
    source_count = sum(len(source_anchors[c]) for c in ANCHOR_CATEGORIES)
    normalized_cap = _normalize_anchors(capsule.anchors)
    capsule_digest = compute_anchor_digest(normalized_cap)
    embedded_digest = capsule.anchor_digest or None
    if embedded_digest is not None:
        digest_match = (embedded_digest == capsule_digest) and (capsule_digest == source_digest)
    else:
        digest_match = capsule_digest == source_digest

    missing: dict[str, list[str]] = {}
    retained = 0
    for cat in ANCHOR_CATEGORIES:
        cap_items = normalized_cap.get(cat, [])
        if cat in ("uuids", "commit_shas"):
            cap_set = {x.lower() for x in cap_items}
            for anchor in source_anchors[cat]:
                if anchor.lower() in cap_set:
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)
        else:
            cap_set = set(cap_items)
            for anchor in source_anchors[cat]:
                if anchor in cap_set:
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)

    passed = (not missing) and (digest_match if source_count > 0 else True)
    result = LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=passed,
        source_anchor_count=source_count,
        retained_anchor_count=retained,
        missing_anchors=missing,
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=source_digest,
        anchor_digest_capsule=capsule_digest,
        digest_match=digest_match,
    )
    if strict and not result.passed:
        missing_total = sum(len(v) for v in missing.values())
        msg = (
            f"Lossless anchor preservation failed: {missing_total} missing anchor(s), "
            f"digest_match={digest_match}"
        )
        raise LosslessAnchorDroppedError(msg, missing_anchors=missing, result=result)
    return result


def compress_handoff(
    source: str | bytes | Path | Mapping[str, Any],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    strict: bool = True,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
) -> CompressedHandoffCapsuleV1:
    """Compress ``source`` into a ``CompressedHandoffCapsuleV1`` with 100% anchor retention."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}")

    t0 = time.perf_counter()
    text, source_bytes, parsed_obj = _source_to_text_and_bytes(source)
    anchors = extract_irreducible_anchors(parsed_obj if parsed_obj is not None else text)
    anchor_digest = compute_anchor_digest(anchors)
    placeholder_verif = _make_placeholder_verification(anchors, anchor_digest)

    # Reserve generous metric width so anchor-only check is exact and safe
    capsule = CompressedHandoffCapsuleV1(
        schema_version=SCHEMA_VERSION,
        anchors=anchors,
        distilled_summary="",
        anchor_digest=anchor_digest,
        verification=placeholder_verif,
        source_bytes=source_bytes,
        compressed_bytes=0,
        compression_ratio=0.0,
        budget_bytes=max_bytes,
        within_budget=True,
        elapsed_ms=0.0,
    )
    anchor_only_bytes = _converge_capsule_metrics(capsule)

    if anchor_only_bytes > max_bytes:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
        capsule.elapsed_ms = elapsed
        capsule.within_budget = False
        required = _converge_capsule_metrics(capsule)
        if strict:
            raise BudgetOverflowError(
                f"Irreducible anchors require {required} bytes, exceeding budget of {max_bytes} bytes.",
                required_bytes=required,
                budget_bytes=max_bytes,
            )
        verif = _verify_anchors_against_capsule(anchors, anchor_digest, capsule, strict=False)
        capsule.verification = verif.to_dict()
        capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        final_bytes = _converge_capsule_metrics(capsule)
        capsule.within_budget = final_bytes <= max_bytes
        _emit_consolidation_decision_effect(
            action="compress_handoff",
            consumer_id="fractalpus.consolidation.handoff_loader",
            activation_mechanism="lossless_handoff_compress",
            before=f"source_bytes={source_bytes}",
            after=f"compressed_bytes={final_bytes},within_budget={capsule.within_budget}",
            receipt_id=anchor_digest[:16],
            effective=verif.passed,
            ops_dir=ops_dir,
            dry_run=dry_run,
            explicit_ops_dir=explicit_ops_dir,
            detail={
                "source_bytes": source_bytes,
                "compressed_bytes": final_bytes,
                "budget_bytes": max_bytes,
                "within_budget": capsule.within_budget,
                "anchor_count": verif.source_anchor_count,
                "elapsed_ms": capsule.elapsed_ms,
                "strict": strict,
            },
        )
        return capsule

    # Pack highest-signal unique non-boilerplate lines up to exact byte budget.
    # Leave small headroom for final elapsed_ms digits.
    candidates = _collect_candidate_summary_lines(text)
    selected: list[str] = []
    # Reserve 12 bytes headroom for final elapsed_ms / compressed_bytes digit growth
    soft_target = max_bytes - 12

    for line in candidates:
        trial_summary = "\n".join((*selected, line))
        # Fast estimate via JSON-encoded string delta
        extra_est = len(json.dumps(line, ensure_ascii=False).encode("utf-8"))
        if selected:
            extra_est += 2  # escaped \n
        if capsule.byte_size() + extra_est <= soft_target:
            selected.append(line)
            capsule.distilled_summary = trial_summary
        else:
            # Try exact check in case estimate was slightly pessimistic
            prev_summary = capsule.distilled_summary
            capsule.distilled_summary = trial_summary
            if _converge_capsule_metrics(capsule) <= max_bytes - 4:
                selected.append(line)
            else:
                capsule.distilled_summary = prev_summary
                break

    # Final verification & metric convergence
    verif = _verify_anchors_against_capsule(anchors, anchor_digest, capsule, strict=strict)
    capsule.verification = verif.to_dict()
    capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    final_bytes = _converge_capsule_metrics(capsule)

    # Strictly enforce budget by trimming summary lines from the end if needed
    while final_bytes > max_bytes and selected:
        selected.pop()
        capsule.distilled_summary = "\n".join(selected)
        capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        final_bytes = _converge_capsule_metrics(capsule)

    # Re-verify after any trim (anchors untouched, but ensures receipt is fresh)
    if final_bytes > max_bytes and capsule.distilled_summary:
        capsule.distilled_summary = ""
        final_bytes = _converge_capsule_metrics(capsule)

    capsule.within_budget = final_bytes <= max_bytes
    if strict and not capsule.within_budget:
        raise BudgetOverflowError(
            f"Compressed capsule requires {final_bytes} bytes, exceeding budget of {max_bytes} bytes.",
            required_bytes=final_bytes,
            budget_bytes=max_bytes,
        )

    _emit_consolidation_decision_effect(
        action="compress_handoff",
        consumer_id="fractalpus.consolidation.handoff_loader",
        activation_mechanism="lossless_handoff_compress",
        before=f"source_bytes={source_bytes}",
        after=f"compressed_bytes={final_bytes},within_budget={capsule.within_budget}",
        receipt_id=anchor_digest[:16],
        effective=verif.passed and capsule.within_budget,
        ops_dir=ops_dir,
        dry_run=dry_run,
        explicit_ops_dir=explicit_ops_dir,
        detail={
            "source_bytes": source_bytes,
            "compressed_bytes": final_bytes,
            "budget_bytes": max_bytes,
            "within_budget": capsule.within_budget,
            "anchor_count": verif.source_anchor_count,
            "elapsed_ms": capsule.elapsed_ms,
            "strict": strict,
        },
    )
    return capsule


# ---------------------------------------------------------------------------
# Public API: Synthetic payload & benchmark
# ---------------------------------------------------------------------------


def generate_synthetic_handoff_payload(
    *,
    size_kb: int = 256,
    seed: int = 42,
) -> tuple[str, dict[str, Any]]:
    """Generate a deterministic realistic verbose shift transcript and SHIFT_HANDOFF.json dict."""
    rng = random.Random(seed)
    target_bytes = max(4096, int(size_kb) * 1024)

    ruling_1 = "STOP_CONDITION: Never silently drop any irreducible anchor during handoff compaction."
    ruling_2 = "Founder ruling: Disjoint file ownership is mandatory across parallel L3 lanes."
    uuid_1 = "550e8400-e29b-41d4-a716-446655440000"
    uuid_2 = "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"
    sha_1 = "a1b2c3d4e5f6"
    sha_2 = "deadbeef1234567890"
    issue_1 = "#2100"
    issue_2 = "#2093"
    pr_1 = "#3009"
    posix_path = "/workspace/fractalpus/consolidation/lossless_handoff_compressor.py"
    win_path = r"D:\Fractalpus\fractalpus\commands\handoff_compress_cmd.py"
    rel_path = "fractalpus/architect/louvain_amdahl_decomposer.py"
    tension_1 = "TENSION: Cache eviction latency under concurrent writes remains contested and needs live verification."
    tension_2 = "FALSIFIED: Regex-free substring scanning dropped Windows paths due to JSON escaping."
    hedge_1 = "HEDGE: Compression ratio on dense UUID logs might be higher than 4096 bytes."

    header_lines = [
        "# Shift Handoff Transcript (Synthetic)",
        f"Tracking {issue_1} (Part of {issue_2}) and PR {pr_1}.",
        f"Session UUID: {uuid_1}",
        f"Verification UUID: {uuid_2}",
        f"HEAD commit: {sha_1} base_sha={sha_2}",
        f"Primary module: {posix_path}",
        f"CLI adapter: {win_path}",
        f"Telemetry reference: {rel_path}",
        ruling_1,
        ruling_2,
        tension_1,
        tension_2,
        hedge_1,
        "Test run completed with exit_code=0 and smoke check returned rc=1 before fix.",
        "Summary: All unit invariants held under deterministic seed replay.",
        "",
    ]
    chatter_pool = [
        "heartbeat tick: worker lane idle waiting for notification from coordinator",
        "polling status: background task still running with progress update: 0%",
        "debug keepalive: noop tick recorded in ephemeral ring buffer",
        "tool log: reading cached directory listing for verification sweep",
        "transport: keepalive frame ack received from local event bus",
        "scheduler: checked queue depth = 0, no pending retry envelopes",
        "telemetry: flushed 0 pending spans (noop tick)",
    ]

    transcript_parts: list[str] = list(header_lines)
    current_len = sum(len(x.encode("utf-8")) + 1 for x in transcript_parts)
    seq = 0
    while current_len < target_bytes:
        line = f"[{seq:05d}] {rng.choice(chatter_pool)}"
        transcript_parts.append(line)
        current_len += len(line.encode("utf-8")) + 1
        seq += 1
    transcript = "\n".join(transcript_parts)

    handoff_dict: dict[str, Any] = {
        "schema_version": "ShiftHandoffV1",
        "session_id": uuid_1,
        "verification_id": uuid_2,
        "head_sha": sha_1,
        "base_sha": sha_2,
        "issue": 2100,
        "epic": 2093,
        "pr_number": 3009,
        "exit_code": 0,
        "return_code": 1,
        "founder_rulings": [ruling_1, ruling_2],
        "tensions": [tension_1],
        "falsified_paths": [tension_2],
        "hedges": [hedge_1],
        "files_touched": [posix_path, win_path, rel_path],
        "summary": "Synthetic SHIFT_HANDOFF payload for WN4-05 benchmark verification.",
        "chatter_log": [],
    }
    approx_json_len = len(json.dumps(handoff_dict, ensure_ascii=False).encode("utf-8"))
    idx = 0
    while approx_json_len < target_bytes:
        entry = f"[{idx:05d}] {rng.choice(chatter_pool)}"
        handoff_dict["chatter_log"].append(entry)
        approx_json_len += len(entry.encode("utf-8")) + 3
        idx += 1

    return transcript, handoff_dict


def run_compression_benchmark(
    *,
    size_kb: int = 256,
    iterations: int = 5,
    max_bytes: int = DEFAULT_MAX_BYTES,
    budget_ms: float = DEFAULT_BUDGET_MS,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
) -> dict[str, Any]:
    """Benchmark lossless handoff compression on synthetic transcript and SHIFT_HANDOFF.json."""
    if iterations <= 0:
        raise ValueError(f"iterations must be positive, got {iterations!r}")
    if size_kb <= 0:
        raise ValueError(f"size_kb must be positive, got {size_kb!r}")
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive, got {max_bytes!r}")
    if budget_ms <= 0:
        raise ValueError(f"budget_ms must be positive, got {budget_ms!r}")

    transcript, handoff_dict = generate_synthetic_handoff_payload(size_kb=size_kb, seed=42)

    def _bench_one(kind: str, payload: Any) -> dict[str, Any]:
        times_ms: list[float] = []
        sizes: list[int] = []
        all_within = True
        all_lossless = True
        for _ in range(iterations):
            capsule = compress_handoff(
                payload,
                max_bytes=max_bytes,
                strict=True,
                dry_run=True,
            )
            verif = verify_claim_preservation(payload, capsule, strict=True)
            times_ms.append(capsule.elapsed_ms)
            sizes.append(capsule.byte_size())
            all_within = all_within and capsule.within_budget
            all_lossless = all_lossless and verif.passed
        max_ms = max(times_ms)
        avg_ms = sum(times_ms) / len(times_ms)
        min_ms = min(times_ms)
        return {
            "kind": kind,
            "iterations": iterations,
            "avg_ms": round(avg_ms, 3),
            "min_ms": round(min_ms, 3),
            "max_ms": round(max_ms, 3),
            "avg_bytes": round(sum(sizes) / len(sizes), 1),
            "max_bytes": max(sizes),
            "all_within_budget": all_within,
            "all_lossless": all_lossless,
            "all_under_sla": max_ms <= budget_ms,
        }

    transcript_stats = _bench_one("transcript", transcript)
    handoff_stats = _bench_one("shift_handoff_json", handoff_dict)

    all_within_budget = (
        transcript_stats["all_within_budget"] and handoff_stats["all_within_budget"]
    )
    all_lossless = transcript_stats["all_lossless"] and handoff_stats["all_lossless"]
    all_under_sla = transcript_stats["all_under_sla"] and handoff_stats["all_under_sla"]
    passed = all_within_budget and all_lossless and all_under_sla
    report = {
        "schema_version": "LosslessCompressionBenchmarkV1",
        "size_kb": int(size_kb),
        "iterations": int(iterations),
        "max_bytes": int(max_bytes),
        "budget_ms": float(budget_ms),
        "transcript": transcript_stats,
        "shift_handoff_json": handoff_stats,
        "all_within_budget": all_within_budget,
        "all_lossless": all_lossless,
        "all_under_sla": all_under_sla,
        "passed": passed,
    }

    _emit_consolidation_decision_effect(
        action="benchmark",
        consumer_id="fractalpus.consolidation.sla_gate",
        activation_mechanism="lossless_handoff_benchmark",
        before=f"size_kb={size_kb},budget_ms={budget_ms}",
        after=f"passed={passed},max_ms={max(transcript_stats['max_ms'], handoff_stats['max_ms'])}",
        receipt_id=f"bench-{size_kb}kb-{iterations}x",
        effective=passed,
        ops_dir=ops_dir,
        dry_run=dry_run,
        explicit_ops_dir=explicit_ops_dir,
        detail={
            "size_kb": size_kb,
            "iterations": iterations,
            "budget_ms": budget_ms,
            "passed": passed,
        },
    )
    return report
