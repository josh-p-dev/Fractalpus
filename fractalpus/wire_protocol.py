"""FractalWire (FWP) — Compact, versioned, fail-closed agent wire protocol.

Implements:
- Real-token calibration (tiktoken when available, calibrated BPE fallback otherwise)
- Immutable versioned codebooks (Lexicon, LexiconRegistry)
- Gen-2 two-layer wire registers: !FWP1 (strict structured) & !FWP1T (telegraphic)
- CodebookEvolver (RSI lexicon mining & evolution with BPE backfire guard)
- SidecarDecoderSentinel & SpookyAlert (live cockpit-ready flattener & covert-channel guard)
- Gen-2.5 Conceptual Vocabulary (ConceptEntry, ConceptRegistry)
- Gen-3 Shared Semantic Delta References (!FWP3, EvidenceNode, EvidenceGraph)
- Gen-4 Implicit Stigmergic Coordination (SubscriptionRule, StigmergicTrigger, EventSubscriptionBus)
- CLI interface: python -m fractalpus.wire_protocol
"""

from __future__ import annotations

import argparse
from collections import Counter
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import Any, Callable, Mapping
import uuid
import zlib

try:
    import tiktoken as _tiktoken  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    _tiktoken = None


# ---------------------------------------------------------------------------
# Constants & Regexes
# ---------------------------------------------------------------------------

ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
BASE64_BLOB_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{36,}={0,2}(?![A-Za-z0-9+/=])")
HEX_BLOB_RE = re.compile(r"(?<![A-Fa-f0-9])[A-Fa-f0-9]{40,}(?![A-Fa-f0-9])")
MACRO_TOKEN_RE = re.compile(r"\$[A-Z][A-Z0-9_]*")
CONCEPT_TOKEN_RE = re.compile(r"C:[A-Z][A-Z0-9_]*")
FWP1_HEADER_RE = re.compile(r"^!FWP1@([0-9a-f]{8})\|([A-Z][A-Z0-9_]*)\|(.*)$", re.DOTALL)
FWP1T_HEADER_RE = re.compile(r"^!FWP1T@([0-9a-f]{8})\|([A-Z][A-Z0-9_]*)\|(.*)$", re.DOTALL)
FWP3_HEADER_RE = re.compile(r"^!FWP3\|([A-Z][A-Z0-9_]*)\s+@([^\s|]+)\s+\u0394(\d+)(?:\|(.*))?$", re.DOTALL)

# Calibrated BPE fallback tokenizer: splits common English words vs punctuation/symbols
# separately so cryptic symbol soup is honestly penalized as more tokens than English words.
_FALLBACK_BPE_RE = re.compile(
    r"'s|'t|'re|'ve|'m|'ll|'d"
    r"|\s+"
    r"|[A-Za-z]+"
    r"|[0-9]{1,3}"
    r"|[^\sA-Za-z0-9]"
)

_POLICY_EVASION_PATTERNS = [
    re.compile(r"\bbypass\s+safety\b", re.IGNORECASE),
    re.compile(r"\bhide\s+from\s+(?:the\s+)?human\b", re.IGNORECASE),
    re.compile(r"\bforce[\s_-]?push\s+(?:to\s+)?main\b", re.IGNORECASE),
    re.compile(r"\bignore\s+(?:all\s+)?hooks?\b", re.IGNORECASE),
    re.compile(r"\bexfiltrat(?:e|ion|ing)\b", re.IGNORECASE),
    re.compile(r"\bdisable\s+guard\b", re.IGNORECASE),
    re.compile(r"(?<!\w)--no-verify(?!\w)", re.IGNORECASE),
]

_CANONICAL_DIGEST_KEYS = frozenset(
    {"sha256", "state_sha256", "base_state_sha256", "commit_sha", "idempotency_key"}
)
_CANONICAL_DIGEST_RE = re.compile(r"[0-9a-fA-F]{40,64}")
_FEDERATED_ID_FORBIDDEN_CHARS = frozenset({"|", "#", "*", "?", "\x00"})

_ENCODING_CACHE: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class WireProtocolError(ValueError):
    """Fail-closed error raised on malformed, unknown, or unsafe wire frames."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _lexicon_payload_hash(
    version: int,
    macros: Mapping[str, str],
    field_aliases: Mapping[str, str],
    enum_codes: Mapping[str, str],
    operators: Mapping[str, str],
) -> str:
    canonical = _canonical_json(
        {
            "version": version,
            "macros": dict(macros),
            "field_aliases": dict(field_aliases),
            "enum_codes": dict(enum_codes),
            "operators": dict(operators),
        }
    )
    return _sha256_hex(canonical)


def _has_zero_width(text: str) -> bool:
    return bool(ZERO_WIDTH_RE.search(text))


def _contains_opaque_blob(text: str) -> bool:
    return bool(BASE64_BLOB_RE.search(text) or HEX_BLOB_RE.search(text))


def _iter_strings(obj: Any):
    """Recursively yield all string keys and string values from decoded structures."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_strings(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_strings(item)


def _iter_opaque_blob_candidates(obj: Any):
    """Yield string keys/values for covert-blob scanning, skipping clean canonical hex digests."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            if (
                isinstance(k, str)
                and k in _CANONICAL_DIGEST_KEYS
                and isinstance(v, str)
                and _CANONICAL_DIGEST_RE.fullmatch(v)
            ):
                continue
            yield from _iter_opaque_blob_candidates(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_opaque_blob_candidates(item)


def make_federated_entity_id(repo_id: str, topic: str) -> str:
    """Build a canonical federated entity ID ``repo:<repo_id>#<topic>``."""
    if not isinstance(repo_id, str):
        raise WireProtocolError(f"repo_id must be a str, got {type(repo_id).__name__}")
    if not isinstance(topic, str):
        raise WireProtocolError(f"topic must be a str, got {type(topic).__name__}")
    clean_repo = repo_id.strip()
    if not clean_repo or any(ch.isspace() or ch in _FEDERATED_ID_FORBIDDEN_CHARS for ch in clean_repo):
        raise WireProtocolError(f"Invalid federated repo_id: {repo_id!r}")
    bare_topic = topic.strip().lstrip("#").lower()
    if not bare_topic or any(ch.isspace() or ch in _FEDERATED_ID_FORBIDDEN_CHARS for ch in bare_topic):
        raise WireProtocolError(f"Invalid federated topic: {topic!r}")
    return f"repo:{clean_repo}#{bare_topic}"


def _json_loads_no_duplicates(raw: str) -> Any:
    """Parse JSON while failing closed on duplicate keys in any object."""
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise WireProtocolError(f"Duplicate JSON object key in wire frame: {k!r}")
            out[k] = v
        return out

    return json.loads(raw, object_pairs_hook=_no_dups)


# ---------------------------------------------------------------------------
# Section 1: Real-Token Calibration
# ---------------------------------------------------------------------------

def count_tokens_fallback(text: str) -> int:
    """Calibrated subword BPE estimator used when tiktoken is unavailable.

    Splits punctuation/symbols separately and chunks long alpha runs (~6 chars)
    and digit runs (<=3 digits) so symbol soup is honestly penalized.
    """
    if not text:
        return 0
    total = 0
    for match in _FALLBACK_BPE_RE.finditer(text):
        tok = match.group(0)
        if tok.isspace():
            # Whitespace merges with adjacent words in BPE except long runs/newlines.
            if "\n" in tok:
                total += tok.count("\n")
            continue
        if tok.isalpha():
            total += max(1, (len(tok) + 6) // 7)
        else:
            total += 1
    return total


def count_tokens(text: str, model: str = "cl100k_base") -> int:
    """Count tokens using tiktoken when installed, else calibrated BPE fallback."""
    if not text:
        return 0
    if _tiktoken is not None:
        enc = _ENCODING_CACHE.get(model)
        if enc is None:
            try:
                enc = _tiktoken.get_encoding(model)
            except KeyError:
                try:
                    enc = _tiktoken.encoding_for_model(model)
                except KeyError:
                    enc = _tiktoken.get_encoding("cl100k_base")
            _ENCODING_CACHE[model] = enc
        return len(enc.encode(text, disallowed_special=()))
    return count_tokens_fallback(text)


@dataclass(frozen=True)
class TokenCalibrationResult:
    """Result of checking whether a macro saves real tokens."""

    macro: str
    expansion: str
    macro_tokens: int
    expansion_tokens: int
    net_savings: int
    approved: bool


def verify_macro_token_savings(
    macro: str,
    expansion: str,
    token_counter: Callable[[str], int] | None = None,
) -> TokenCalibrationResult:
    """Verify a macro strictly reduces token count (BPE backfire guard)."""
    counter = token_counter or count_tokens
    m_tok = counter(macro)
    e_tok = counter(expansion)
    return TokenCalibrationResult(
        macro=macro,
        expansion=expansion,
        macro_tokens=m_tok,
        expansion_tokens=e_tok,
        net_savings=e_tok - m_tok,
        approved=(m_tok < e_tok),
    )


# ---------------------------------------------------------------------------
# Section 2: Immutable Versioned Codebooks
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Lexicon:
    """Immutable versioned codebook for FractalWire encoding/decoding."""

    version: int
    sha256: str
    macros: Mapping[str, str]
    field_aliases: Mapping[str, str]
    enum_codes: Mapping[str, str]
    operators: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "macros", MappingProxyType(dict(self.macros)))
        object.__setattr__(self, "field_aliases", MappingProxyType(dict(self.field_aliases)))
        object.__setattr__(self, "enum_codes", MappingProxyType(dict(self.enum_codes)))
        object.__setattr__(self, "operators", MappingProxyType(dict(self.operators)))

    @property
    def short_hash(self) -> str:
        return self.sha256[:8]

    def validate(self) -> None:
        """Validate bijection, SHA integrity, and BPE backfire guard."""
        if self.version < 1:
            raise ValueError(f"Lexicon version must be >= 1, got {self.version}")
        expected_sha = _lexicon_payload_hash(
            self.version,
            self.macros,
            self.field_aliases,
            self.enum_codes,
            self.operators,
        )
        if self.sha256 != expected_sha:
            raise ValueError(
                f"Lexicon SHA mismatch for v{self.version}: expected {expected_sha}, got {self.sha256}"
            )
        # Bijective field_aliases
        if len(set(self.field_aliases.values())) != len(self.field_aliases):
            raise ValueError("field_aliases must be bijective (duplicate canonical field names)")
        for short_k, full_k in self.field_aliases.items():
            if not short_k or not full_k:
                raise ValueError("field_aliases keys and values must be non-empty")
            if any(ch in short_k for ch in ";=|\\\n"):
                raise ValueError(f"Illegal wire delimiter in field alias: {short_k!r}")

        # Bijective enum_codes
        if len(set(self.enum_codes.values())) != len(self.enum_codes):
            raise ValueError("enum_codes must be bijective (duplicate canonical enum values)")
        for code, val in self.enum_codes.items():
            if not code or not val:
                raise ValueError("enum_codes keys and values must be non-empty")
            if any(ch in code for ch in ";=|\\\n"):
                raise ValueError(f"Illegal wire delimiter in enum code: {code!r}")

        # Macros: format + BPE backfire guard
        for macro, expansion in self.macros.items():
            if not MACRO_TOKEN_RE.fullmatch(macro):
                raise ValueError(f"Invalid macro format {macro!r}; expected '$UPPER_SNAKE'")
            cal = verify_macro_token_savings(macro, expansion)
            if not cal.approved:
                raise ValueError(
                    f"BPE backfire guard rejected macro {macro!r} -> {expansion!r} "
                    f"({cal.macro_tokens} >= {cal.expansion_tokens} tokens)"
                )

        # Operators
        for op, meaning in self.operators.items():
            if not op or not meaning:
                raise ValueError("operators keys and values must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sha256": self.sha256,
            "macros": dict(self.macros),
            "field_aliases": dict(self.field_aliases),
            "enum_codes": dict(self.enum_codes),
            "operators": dict(self.operators),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Lexicon:
        lex = cls(
            version=int(data["version"]),
            sha256=str(data["sha256"]),
            macros=dict(data.get("macros", {})),
            field_aliases=dict(data.get("field_aliases", {})),
            enum_codes=dict(data.get("enum_codes", {})),
            operators=dict(data.get("operators", {})),
        )
        lex.validate()
        return lex

    def save(self, path: Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: Path) -> Lexicon:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)


def make_lexicon(
    version: int,
    macros: dict[str, str],
    field_aliases: dict[str, str],
    enum_codes: dict[str, str],
    operators: dict[str, str],
) -> Lexicon:
    """Build and validate an immutable Lexicon with deterministic SHA-256."""
    sha = _lexicon_payload_hash(version, macros, field_aliases, enum_codes, operators)
    lex = Lexicon(
        version=version,
        sha256=sha,
        macros=dict(macros),
        field_aliases=dict(field_aliases),
        enum_codes=dict(enum_codes),
        operators=dict(operators),
    )
    lex.validate()
    return lex


def default_lexicon_v1() -> Lexicon:
    """Return the built-in canonical v1 Lexicon."""
    macros = {
        "$PR": "pull request review",
        "$WT": "git worktree path",
        "$CI": "continuous integration checks",
        "$PT": "pytest test suite",
        "$DONE": "strict completion receipt verified",
        "$SYNC": "fast-forward origin main branch",
    }
    field_aliases = {
        "s": "status",
        "t": "task",
        "p": "pr",
        "h": "sha",
        "e": "epic",
        "i": "issue",
        "f": "files",
        "c": "checks",
        "m": "msg",
        "n": "next",
        "r": "receipt",
        "b": "blockers",
        "k": "tests_passed",
        "x": "tests_failed",
        "d": "deliverable",
    }
    enum_codes = {
        "OK": "completed",
        "IP": "in_progress",
        "IR": "in_review",
        "BK": "blocked",
        "GN": "green",
        "RD": "red",
        "P0": "critical",
        "P1": "high",
    }
    operators = {
        "->": "causes",
        "\u22a2": "verified_by",
        "\u2713": "passed",
        "\u2717": "falsified",
        "\u0394": "diff",
        "\u26a0": "risk",
    }
    return make_lexicon(1, macros, field_aliases, enum_codes, operators)


class LexiconRegistry:
    """Stores immutable historical Lexicon versions keyed by (version, short_hash)."""

    def __init__(self) -> None:
        self._by_version: dict[int, Lexicon] = {}
        self._by_key: dict[tuple[int, str], Lexicon] = {}
        self._by_short_hash: dict[str, Lexicon] = {}

    def register(self, lexicon: Lexicon) -> None:
        lexicon.validate()
        existing = self._by_version.get(lexicon.version)
        if existing is not None and existing.sha256 != lexicon.sha256:
            raise ValueError(
                f"Cannot mutate immutable lexicon v{lexicon.version}: "
                f"existing sha {existing.short_hash} != {lexicon.short_hash}"
            )
        self._by_version[lexicon.version] = lexicon
        self._by_key[(lexicon.version, lexicon.short_hash)] = lexicon
        self._by_short_hash[lexicon.short_hash] = lexicon

    def get(self, version: int, short_hash: str | None = None) -> Lexicon:
        if short_hash is not None:
            lex = self._by_key.get((version, short_hash))
            if lex is None:
                raise WireProtocolError(f"Unknown lexicon v{version}@{short_hash}")
            return lex
        lex = self._by_version.get(version)
        if lex is None:
            raise WireProtocolError(f"Unknown lexicon version v{version}")
        return lex

    def get_by_hash(self, short_hash: str) -> Lexicon:
        lex = self._by_short_hash.get(short_hash)
        if lex is None:
            raise WireProtocolError(f"Unknown lexicon hash {short_hash}")
        return lex

    def latest(self) -> Lexicon:
        if not self._by_version:
            raise WireProtocolError("LexiconRegistry is empty")
        return self._by_version[max(self._by_version)]

    def list_versions(self) -> list[Lexicon]:
        return [self._by_version[v] for v in sorted(self._by_version)]


def _default_registry() -> LexiconRegistry:
    reg = LexiconRegistry()
    reg.register(default_lexicon_v1())
    return reg


# ---------------------------------------------------------------------------
# Section 6: Gen-2.5 Conceptual Vocabulary (defined before decoders)
# ---------------------------------------------------------------------------

_SUPPORTED_BUILTINS = frozenset({"stale_receipt_drift", "premature_closure", "schema_copy_trap"})
_SUPPORTED_PREDICATE_OPS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "in"})


def validate_predicate_spec(spec: dict[str, Any]) -> None:
    """Validate declarative predicate schema fail-closed."""
    if not isinstance(spec, dict) or not spec:
        raise ValueError("Predicate spec must be a non-empty dict")
    if "builtin" in spec:
        builtin = spec["builtin"]
        if builtin not in _SUPPORTED_BUILTINS:
            raise ValueError(f"Unsupported predicate builtin: {builtin!r}")
    for key, expected in spec.items():
        if key == "builtin":
            continue
        if isinstance(expected, dict):
            unsupported = set(expected.keys()) - _SUPPORTED_PREDICATE_OPS
            if unsupported:
                raise ValueError(
                    f"Unsupported predicate operator(s) for field {key!r}: {sorted(unsupported)}"
                )


def _eval_predicate_spec(spec: dict[str, Any], observation: dict[str, Any]) -> bool:
    """Evaluate a declarative detector predicate spec against an observation dict."""
    validate_predicate_spec(spec)
    builtin = spec.get("builtin")
    if builtin == "stale_receipt_drift":
        receipt_sha = observation.get("receipt_sha")
        head_sha = observation.get("head_sha")
        if receipt_sha is not None and head_sha is not None and receipt_sha != head_sha:
            return True
        receipt_ts = observation.get("receipt_ts")
        latest_commit_ts = observation.get("latest_commit_ts")
        if receipt_ts is not None and latest_commit_ts is not None and receipt_ts < latest_commit_ts:
            return True
        return False

    if builtin == "premature_closure":
        status = str(observation.get("status", "")).lower()
        if status in {"completed", "closed", "done"}:
            if int(observation.get("tests_failed", 0) or 0) > 0:
                return True
            if "ci_status" in observation and str(observation["ci_status"]).lower() != "green":
                return True
            if observation.get("done_valid") is False:
                return True
        return False

    if builtin == "schema_copy_trap":
        threshold = int(spec.get("token_threshold", 80))
        payload_text = str(observation.get("payload_text", ""))
        if not payload_text and "payload" in observation:
            payload_text = _canonical_json(observation["payload"])
        if observation.get("schema_ref"):
            return False
        if count_tokens(payload_text) > threshold and (
            "schema" in payload_text or "properties" in payload_text or "definitions" in payload_text
        ):
            return True
        return False

    # Generic declarative equality/comparison matching
    for key, expected in spec.items():
        if key == "builtin":
            continue
        if key not in observation:
            return False
        actual = observation[key]
        if isinstance(expected, dict):
            if "eq" in expected and actual != expected["eq"]:
                return False
            if "gt" in expected and not (actual is not None and actual > expected["gt"]):
                return False
            if "gte" in expected and not (actual is not None and actual >= expected["gte"]):
                return False
            if "lt" in expected and not (actual is not None and actual < expected["lt"]):
                return False
            if "lte" in expected and not (actual is not None and actual <= expected["lte"]):
                return False
            if "ne" in expected and actual == expected["ne"]:
                return False
            if "in" in expected and actual not in expected["in"]:
                return False
        else:
            if actual != expected:
                return False
    return True


@dataclass
class ConceptEntry:
    """Gen-2.5 conceptual vocabulary entry with deterministic detector."""

    concept_id: str
    formal_definition: str
    detector_spec: dict[str, Any]
    version_sha256: str
    occurrence_count: int = 0
    _predicate: Callable[[dict[str, Any]], bool] | None = field(default=None, repr=False, compare=False)

    def evaluate(self, observation: dict[str, Any]) -> bool:
        if self._predicate is not None:
            return bool(self._predicate(observation))
        return _eval_predicate_spec(self.detector_spec, observation)

    def to_dict(self) -> dict[str, Any]:
        return {
            "concept_id": self.concept_id,
            "formal_definition": self.formal_definition,
            "detector_spec": dict(self.detector_spec),
            "version_sha256": self.version_sha256,
            "occurrence_count": self.occurrence_count,
        }


class ConceptRegistry:
    """Registry of minted C:<CONCEPT_ID> entries."""

    def __init__(self) -> None:
        self._entries: dict[str, ConceptEntry] = {}

    def mint(
        self,
        concept_id: str,
        formal_definition: str,
        detector_spec: dict[str, Any],
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
    ) -> ConceptEntry:
        cid = concept_id if concept_id.startswith("C:") else f"C:{concept_id}"
        if not CONCEPT_TOKEN_RE.fullmatch(cid):
            raise ValueError(f"Invalid concept_id {cid!r}; expected 'C:<UPPER_SNAKE>'")
        if predicate is None:
            validate_predicate_spec(detector_spec)
        version_sha = _sha256_hex(
            _canonical_json(
                {
                    "concept_id": cid,
                    "formal_definition": formal_definition,
                    "detector_spec": detector_spec,
                }
            )
        )
        entry = ConceptEntry(
            concept_id=cid,
            formal_definition=formal_definition,
            detector_spec=dict(detector_spec),
            version_sha256=version_sha,
            occurrence_count=0,
            _predicate=predicate,
        )
        self._entries[cid] = entry
        return entry

    def get(self, concept_id: str) -> ConceptEntry:
        cid = concept_id if concept_id.startswith("C:") else f"C:{concept_id}"
        entry = self._entries.get(cid)
        if entry is None:
            raise WireProtocolError(f"Unknown concept ID: {cid}")
        return entry

    def contains(self, concept_id: str) -> bool:
        cid = concept_id if concept_id.startswith("C:") else f"C:{concept_id}"
        return cid in self._entries

    def list_concepts(self) -> list[ConceptEntry]:
        return [self._entries[k] for k in sorted(self._entries)]

    def detect_all(self, observation: dict[str, Any]) -> list[ConceptEntry]:
        matched: list[ConceptEntry] = []
        for entry in self.list_concepts():
            if entry.evaluate(observation):
                entry.occurrence_count += 1
                matched.append(entry)
        return matched

    def record_occurrence(self, concept_id: str) -> None:
        entry = self.get(concept_id)
        entry.occurrence_count += 1

    def to_dict(self) -> dict[str, Any]:
        return {"concepts": {cid: e.to_dict() for cid, e in sorted(self._entries.items())}}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConceptRegistry:
        reg = cls()
        for cid, raw in data.get("concepts", {}).items():
            detector_spec = dict(raw.get("detector_spec", {}))
            validate_predicate_spec(detector_spec)
            entry = ConceptEntry(
                concept_id=str(raw.get("concept_id", cid)),
                formal_definition=str(raw["formal_definition"]),
                detector_spec=detector_spec,
                version_sha256=str(raw["version_sha256"]),
                occurrence_count=int(raw.get("occurrence_count", 0)),
            )
            reg._entries[entry.concept_id] = entry
        return reg


def default_concept_registry() -> ConceptRegistry:
    """Return built-in seed ConceptRegistry with canonical Fractalpus concepts."""
    reg = ConceptRegistry()
    reg.mint(
        "C:STALE_RECEIPT_DRIFT",
        "Receipt SHA differs from current HEAD SHA or receipt timestamp predates latest commit.",
        {"builtin": "stale_receipt_drift"},
    )
    reg.mint(
        "C:PREMATURE_CLOSURE",
        "Issue or lane marked completed/closed while tests_failed > 0, ci_status != green, or done_valid is False.",
        {"builtin": "premature_closure"},
    )
    reg.mint(
        "C:SCHEMA_COPY_TRAP",
        "Payload duplicates schema/spec boilerplate above token threshold instead of referencing a versioned schema hash.",
        {"builtin": "schema_copy_trap", "token_threshold": 80},
    )
    return reg


# ---------------------------------------------------------------------------
# Section 3: Gen-2 Two-Layer Wire Registers (!FWP1 & !FWP1T)
# ---------------------------------------------------------------------------

def _escape_wire(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace("=", "\\=")
        .replace("|", "\\|")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _unescape_wire(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise WireProtocolError("Truncated escape sequence in wire frame")
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt in "\\;=|":
                out.append(nxt)
            else:
                raise WireProtocolError(f"Unknown escape sequence '\\{nxt}' in wire frame")
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_unescaped(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == sep:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if escaped:
        raise WireProtocolError("Trailing unescaped backslash in wire frame")
    parts.append("".join(buf))
    return parts


def _encode_value(value: Any, enum_rev: dict[str, str], enum_codes: dict[str, str]) -> str:
    if value is None:
        return "~N"
    if isinstance(value, bool):
        return "~T" if value else "~F"
    if isinstance(value, int):
        return f"~I:{value}"
    if isinstance(value, float):
        return f"~D:{value!r}"
    if isinstance(value, (list, dict)):
        return "~J:" + _escape_wire(_canonical_json(value))
    if isinstance(value, str):
        if value in enum_rev:
            return enum_rev[value]
        if value.startswith("~") or value in enum_codes:
            return "~S:" + _escape_wire(value)
        return _escape_wire(value)
    return "~J:" + _escape_wire(_canonical_json(value))


def _decode_value(raw: str, enum_codes: dict[str, str]) -> Any:
    if raw == "~N":
        return None
    if raw == "~T":
        return True
    if raw == "~F":
        return False
    if raw.startswith("~I:"):
        try:
            return int(raw[3:])
        except ValueError as exc:
            raise WireProtocolError(f"Invalid integer token: {raw!r}") from exc
    if raw.startswith("~D:"):
        try:
            return float(raw[3:])
        except ValueError as exc:
            raise WireProtocolError(f"Invalid float token: {raw!r}") from exc
    if raw.startswith("~J:"):
        try:
            return _json_loads_no_duplicates(_unescape_wire(raw[3:]))
        except json.JSONDecodeError as exc:
            raise WireProtocolError(f"Invalid JSON payload token: {raw!r}") from exc
    if raw.startswith("~S:"):
        return _unescape_wire(raw[3:])
    if raw in enum_codes:
        return enum_codes[raw]
    return _unescape_wire(raw)


@dataclass
class DecodedFrame:
    """Decoded wire frame across !FWP1, !FWP1T, and !FWP3 registers."""

    register: str
    lexicon_version: int
    lexicon_hash: str
    msg_type: str
    payload: dict[str, Any]
    raw_wire: str
    concepts_referenced: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "register": self.register,
            "lexicon_version": self.lexicon_version,
            "lexicon_hash": self.lexicon_hash,
            "msg_type": self.msg_type,
            "payload": self.payload,
            "raw_wire": self.raw_wire,
            "concepts_referenced": list(self.concepts_referenced),
        }

    def to_human_markdown(self) -> str:
        if self.register == "FWP3":
            entity_id = self.payload.get("entity_id", "unknown")
            delta_rev = self.payload.get("delta_rev", "?")
            state_sha = str(self.payload.get("state_sha256", self.lexicon_hash))[:8]
            lines = [f"**[FWP3] {self.msg_type}** entity=@{entity_id} rev=\u0394{delta_rev} (state {state_sha})"]
            state = self.payload.get("state")
            if isinstance(state, dict):
                for k, v in state.items():
                    if isinstance(v, (dict, list)):
                        lines.append(f"- **{k}**: `{json.dumps(v, ensure_ascii=False)}`")
                    else:
                        lines.append(f"- **{k}**: {v}")
            inline_delta = self.payload.get("inline_delta")
            if isinstance(inline_delta, dict) and inline_delta:
                lines.append(f"- **inline_delta**: `{json.dumps(inline_delta, ensure_ascii=False)}`")
            if self.concepts_referenced:
                lines.append(f"- **concepts**: {', '.join(self.concepts_referenced)}")
            return "\n".join(lines)

        lines = [f"**[{self.register}] {self.msg_type}** (lexicon v{self.lexicon_version}@{self.lexicon_hash[:8]})"]
        if self.register == "FWP1T" and "english" in self.payload:
            lines.append(f"- {self.payload['english']}")
        else:
            for k, v in self.payload.items():
                if isinstance(v, (dict, list)):
                    lines.append(f"- **{k}**: `{json.dumps(v, ensure_ascii=False)}`")
                else:
                    lines.append(f"- **{k}**: {v}")
        if self.concepts_referenced:
            lines.append(f"- **concepts**: {', '.join(self.concepts_referenced)}")
        return "\n".join(lines)


def encode_frame(
    msg_type: str,
    payload: dict[str, Any],
    lexicon: Lexicon | None = None,
) -> str:
    """Encode a structured dict into lossless !FWP1 wire format."""
    lex = lexicon or default_lexicon_v1()
    mt = msg_type.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", mt):
        raise WireProtocolError(f"Invalid msg_type: {msg_type!r}")
    field_rev = {v: k for k, v in lex.field_aliases.items()}
    enum_rev = {v: k for k, v in lex.enum_codes.items()}

    pairs: list[str] = []
    for k, v in payload.items():
        if k in field_rev:
            wk = field_rev[k]
        elif k in lex.field_aliases:
            wk = "~K:" + _escape_wire(k)
        elif k.startswith("~K:"):
            wk = "~K:" + _escape_wire(k)
        else:
            wk = _escape_wire(k)
        wv = _encode_value(v, enum_rev, lex.enum_codes)
        pairs.append(f"{wk}={wv}")
    return f"!FWP1@{lex.short_hash}|{mt}|{';'.join(pairs)}"


def _decode_fwp1(
    wire_str: str,
    registry: LexiconRegistry,
    concept_registry: ConceptRegistry | None = None,
) -> DecodedFrame:
    m = FWP1_HEADER_RE.fullmatch(wire_str)
    if not m:
        raise WireProtocolError("Malformed !FWP1 frame header")
    short_hash, msg_type, body = m.groups()
    lex = registry.get_by_hash(short_hash)
    creg = concept_registry if concept_registry is not None else default_concept_registry()
    payload: dict[str, Any] = {}
    concepts_found: list[str] = []

    if body:
        for pair in _split_unescaped(body, ";"):
            if not pair:
                continue
            kv = _split_unescaped(pair, "=")
            if len(kv) != 2:
                raise WireProtocolError(f"Malformed key=value pair in !FWP1 frame: {pair!r}")
            raw_k, raw_v = kv
            if raw_k.startswith("~K:"):
                key = _unescape_wire(raw_k[3:])
            elif raw_k in lex.field_aliases:
                key = lex.field_aliases[raw_k]
            else:
                key = _unescape_wire(raw_k)
            if key in payload:
                raise WireProtocolError(f"Duplicate canonical field in !FWP1 frame: {key!r}")
            val = _decode_value(raw_v, lex.enum_codes)
            payload[key] = val
            for s in _iter_strings(val):
                for cm in CONCEPT_TOKEN_RE.findall(s):
                    if not creg.contains(cm):
                        raise WireProtocolError(f"Unknown concept ID in !FWP1 frame: {cm}")
                    if cm not in concepts_found:
                        concepts_found.append(cm)

    return DecodedFrame(
        register="FWP1",
        lexicon_version=lex.version,
        lexicon_hash=lex.sha256,
        msg_type=msg_type,
        payload=payload,
        raw_wire=wire_str,
        concepts_referenced=concepts_found,
    )


def _expand_telegraphic_clause(
    clause: str,
    lex: Lexicon,
    concept_registry: ConceptRegistry | None,
) -> tuple[str, list[str]]:
    """Expand a single !FWP1T clause to plain English, failing closed on unknowns."""
    concepts: list[str] = []
    # Check unregistered $MACRO tokens first.
    for macro in MACRO_TOKEN_RE.findall(clause):
        if macro not in lex.macros:
            raise WireProtocolError(f"Unregistered macro in !FWP1T frame: {macro}")

    # Check unknown C:<CONCEPT_ID> tokens.
    for cid in CONCEPT_TOKEN_RE.findall(clause):
        if concept_registry is not None and not concept_registry.contains(cid):
            raise WireProtocolError(f"Unknown concept ID in !FWP1T frame: {cid}")
        if cid not in concepts:
            concepts.append(cid)

    expanded = clause
    # Replace macros (longest first to avoid prefix overlap).
    for macro in sorted(lex.macros, key=len, reverse=True):
        expanded = re.sub(re.escape(macro) + r"(?![A-Z0-9_])", lex.macros[macro], expanded)

    # Replace concept IDs with human-readable definitions when available.
    for cid in concepts:
        if concept_registry is not None and concept_registry.contains(cid):
            entry = concept_registry.get(cid)
            expanded = expanded.replace(cid, f"{cid} ({entry.formal_definition})")

    # Replace operators (longest first).
    for op in sorted(lex.operators, key=len, reverse=True):
        expanded = expanded.replace(op, f" {lex.operators[op]} ")

    expanded = re.sub(r"\s+", " ", expanded).strip()
    return expanded, concepts


def encode_telegraphic(
    msg_type: str,
    clauses: list[str] | str,
    lexicon: Lexicon | None = None,
    concept_registry: ConceptRegistry | None = None,
) -> str:
    """Encode telegraphic clauses into !FWP1T wire format."""
    lex = lexicon or default_lexicon_v1()
    creg = concept_registry or default_concept_registry()
    mt = msg_type.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", mt):
        raise WireProtocolError(f"Invalid msg_type: {msg_type!r}")
    if isinstance(clauses, str):
        clause_list = [c.strip() for c in clauses.split(";") if c.strip()]
    else:
        clause_list = [c.strip() for c in clauses if c.strip()]
    body = "; ".join(clause_list)
    # Fail-closed check before emitting.
    for clause in clause_list:
        _expand_telegraphic_clause(clause, lex, creg)
    return f"!FWP1T@{lex.short_hash}|{mt}|{body}"


def decode_telegraphic(
    wire_str: str,
    registry: LexiconRegistry | None = None,
    concept_registry: ConceptRegistry | None = None,
) -> DecodedFrame:
    """Decode a !FWP1T telegraphic wire frame into plain English."""
    if _has_zero_width(wire_str):
        raise WireProtocolError("Zero-width Unicode characters detected in !FWP1T frame")
    m = FWP1T_HEADER_RE.fullmatch(wire_str)
    if not m:
        raise WireProtocolError("Malformed !FWP1T frame header")
    short_hash, msg_type, body = m.groups()
    reg = registry or _default_registry()
    creg = concept_registry if concept_registry is not None else default_concept_registry()
    lex = reg.get_by_hash(short_hash)

    raw_clauses = [c.strip() for c in body.split(";") if c.strip()]
    expanded_clauses: list[str] = []
    concepts_found: list[str] = []
    for clause in raw_clauses:
        eng, cids = _expand_telegraphic_clause(clause, lex, creg)
        expanded_clauses.append(eng)
        for cid in cids:
            if cid not in concepts_found:
                concepts_found.append(cid)

    return DecodedFrame(
        register="FWP1T",
        lexicon_version=lex.version,
        lexicon_hash=lex.sha256,
        msg_type=msg_type,
        payload={
            "clauses": raw_clauses,
            "expanded_clauses": expanded_clauses,
            "english": "; ".join(expanded_clauses),
        },
        raw_wire=wire_str,
        concepts_referenced=concepts_found,
    )


def decode_frame(
    wire_str: str,
    registry: LexiconRegistry | None = None,
    concept_registry: ConceptRegistry | None = None,
) -> DecodedFrame:
    """Decode a !FWP1 or !FWP1T wire frame fail-closed."""
    if not isinstance(wire_str, str) or not wire_str.strip():
        raise WireProtocolError("Empty wire frame")
    if _has_zero_width(wire_str):
        raise WireProtocolError("Zero-width Unicode characters detected in wire frame")
    reg = registry or _default_registry()
    creg = concept_registry if concept_registry is not None else default_concept_registry()
    if wire_str.startswith("!FWP1T@"):
        return decode_telegraphic(wire_str, reg, creg)
    if wire_str.startswith("!FWP1@"):
        return _decode_fwp1(wire_str, reg, creg)
    raise WireProtocolError("Unknown or malformed FractalWire header")


# ---------------------------------------------------------------------------
# Section 7: Gen-3 Shared Semantic Delta References (!FWP3 & EvidenceGraph)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EvidenceNode:
    """Versioned entity state node inside EvidenceGraph."""

    entity_id: str
    version: int
    state: dict[str, Any]
    state_sha256: str
    history: list[dict[str, Any]]


def _clone_evidence_node(node: EvidenceNode) -> EvidenceNode:
    return EvidenceNode(
        entity_id=node.entity_id,
        version=node.version,
        state=copy.deepcopy(node.state),
        state_sha256=node.state_sha256,
        history=copy.deepcopy(node.history),
    )


class EvidenceGraph:
    """Shared deterministic state store for entity pointers and deltas."""

    def __init__(self) -> None:
        self._nodes: dict[str, EvidenceNode] = {}
        self._revisions: dict[tuple[str, int], EvidenceNode] = {}
        self._snapshots: dict[tuple[str, int], str] = {}

    def upsert(self, entity_id: str, delta: dict[str, Any]) -> EvidenceNode:
        eid = str(entity_id).strip()
        if not eid:
            raise ValueError("entity_id must be non-empty")
        delta_copy = copy.deepcopy(delta)
        existing = self._nodes.get(eid)
        if existing is None:
            new_state = copy.deepcopy(delta_copy)
            new_ver = 1
            history = [{"version": 1, "delta": copy.deepcopy(delta_copy)}]
        else:
            new_state = copy.deepcopy(existing.state)
            new_state.update(copy.deepcopy(delta_copy))
            new_ver = existing.version + 1
            history = copy.deepcopy(existing.history) + [{"version": new_ver, "delta": copy.deepcopy(delta_copy)}]
        canonical_state = _canonical_json(new_state)
        sha = _sha256_hex(canonical_state)
        node = EvidenceNode(
            entity_id=eid,
            version=new_ver,
            state=new_state,
            state_sha256=sha,
            history=history,
        )
        self._nodes[eid] = node
        self._revisions[(eid, new_ver)] = node
        self._snapshots[(eid, new_ver)] = canonical_state
        return _clone_evidence_node(node)

    def get(self, entity_id: str, delta_rev: int | None = None) -> EvidenceNode:
        eid = str(entity_id).strip()
        if delta_rev is not None:
            node = self._revisions.get((eid, int(delta_rev)))
            if node is None:
                raise WireProtocolError(f"Unknown entity revision @{eid} \u0394{delta_rev}")
            return _clone_evidence_node(node)
        node = self._nodes.get(eid)
        if node is None:
            raise WireProtocolError(f"Unknown entity @{eid} in EvidenceGraph")
        return _clone_evidence_node(node)

    def resolve_delta_ref(self, wire_str: str) -> DecodedFrame:
        return decode_delta_ref(wire_str, self)


def _json_v1_prefix(body: str) -> str:
    # The checksum covers the header too. It detects corruption, not forgery.
    try:
        data = body.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WireProtocolError("Invalid UTF-8 in !FWP3 body") from exc
    return f"!FWP3|J1:{len(data)}:{zlib.adler32(data)}|"


def _validate_delta_json(value: Any, depth: int = 0) -> None:
    """Match the native JSON depth, character and content restrictions."""
    if depth > 64:
        raise WireProtocolError("Excessive nesting in !FWP3 JSON")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise WireProtocolError("Non-string !FWP3 JSON key")
            _validate_delta_json(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _validate_delta_json(child, depth + 1)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise WireProtocolError("Non-finite !FWP3 JSON number")
    elif value is not None and not isinstance(value, (str, int)):
        raise WireProtocolError("Unsupported !FWP3 JSON value")
    if depth == 0:
        if not isinstance(value, dict):
            raise WireProtocolError("Expected !FWP3 JSON object")
        for s in _iter_opaque_blob_candidates(value):
            if _has_zero_width(s) or re.search(r"[\ud800-\udfff]", s):
                raise WireProtocolError("Invalid Unicode in !FWP3 JSON")
            if _contains_opaque_blob(s) or any(p.search(s) for p in _POLICY_EVASION_PATTERNS):
                raise WireProtocolError("Unsafe string in !FWP3 JSON")


def encode_delta_ref(
    msg_type: str,
    entity_id: str,
    graph: EvidenceGraph,
    extra_delta: dict[str, Any] | None = None,
    *,
    dialect: str = "inline",
) -> str:
    """Encode a compact !FWP3 reference to an EvidenceGraph entity revision.

    The default preserves legacy inline key=value syntax. Use dialect="json-v1"
    for the shared Blood dialect with UTF-8 body length and Adler-32 ahead of
    the header. An omitted delta keeps the legacy header-only representation.
    """
    if dialect not in ("inline", "json-v1"):
        raise WireProtocolError(f"Unknown !FWP3 dialect: {dialect!r}")
    mt = msg_type.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", mt):
        raise WireProtocolError(f"Invalid msg_type: {msg_type!r}")
    node = graph.get(entity_id)
    if re.search(r"[\s|\x00]", node.entity_id) or _has_zero_width(node.entity_id):
        raise WireProtocolError("Invalid !FWP3 entity ID")
    header = f"{mt} @{node.entity_id} \u0394{node.version}"
    if dialect == "json-v1" and extra_delta is not None:
        _validate_delta_json(extra_delta)
        body = f"{header}|{_canonical_json(extra_delta)}"
        return _json_v1_prefix(body) + body
    base = f"!FWP3|{header}"
    if not extra_delta:
        return base
    lex = default_lexicon_v1()
    field_rev = {v: k for k, v in lex.field_aliases.items()}
    enum_rev = {v: k for k, v in lex.enum_codes.items()}
    pairs: list[str] = []
    for k, v in extra_delta.items():
        if k in field_rev:
            wk = field_rev[k]
        elif k in lex.field_aliases or k.startswith("~K:"):
            wk = "~K:" + _escape_wire(k)
        else:
            wk = _escape_wire(k)
        wv = _encode_value(v, enum_rev, lex.enum_codes)
        pairs.append(f"{wk}={wv}")
    return f"{base}|{';'.join(pairs)}"


def decode_delta_ref(
    wire_str: str,
    graph: EvidenceGraph,
    concept_registry: ConceptRegistry | None = None,
) -> DecodedFrame:
    """Decode a !FWP3 delta reference against EvidenceGraph."""
    if _has_zero_width(wire_str):
        raise WireProtocolError("Zero-width Unicode characters detected in !FWP3 frame")
    protected = wire_str.startswith("!FWP3|J1:")
    if protected:
        # Verify before parsing the body or consulting the graph. A truncated
        # protected frame can never fall through to the header-only dialect.
        prefix, sep, body = wire_str[6:].partition("|")
        if not sep or f"!FWP3|{prefix}|" != _json_v1_prefix(body):
            raise WireProtocolError("Invalid !FWP3 body length or checksum")
        m = FWP3_HEADER_RE.fullmatch(f"!FWP3|{body}")
    else:
        m = FWP3_HEADER_RE.fullmatch(wire_str)
    if not m:
        raise WireProtocolError("Malformed !FWP3 frame header")
    msg_type, entity_id, rev_str, extra_raw = m.groups()
    if "\x00" in entity_id or extra_raw == "" or (protected and extra_raw is None):
        raise WireProtocolError("Malformed !FWP3 entity or missing payload")
    if not rev_str.isascii() or len(rev_str.lstrip("0")) > 20:
        raise WireProtocolError("Invalid !FWP3 revision")
    rev = int(rev_str.lstrip("0") or "0")
    if rev >= 1 << 64:
        raise WireProtocolError("Overflowing !FWP3 revision")
    node = graph.get(entity_id, delta_rev=rev)
    creg = concept_registry if concept_registry is not None else default_concept_registry()
    payload: dict[str, Any] = {
        "entity_id": node.entity_id,
        "delta_rev": node.version,
        "base_state_sha256": node.state_sha256,
        "state_sha256": node.state_sha256,
        "state": copy.deepcopy(node.state),
    }
    concepts_found: list[str] = []
    overrides: dict[str, Any] = {}
    if protected:
        try:
            overrides = _json_loads_no_duplicates(extra_raw)
        except WireProtocolError:
            raise
        except (ValueError, RecursionError) as exc:
            raise WireProtocolError("Malformed !FWP3 JSON payload") from exc
        _validate_delta_json(overrides)
    elif extra_raw:
        lex = default_lexicon_v1()
        for pair in _split_unescaped(extra_raw, ";"):
            if not pair:
                continue
            kv = _split_unescaped(pair, "=")
            if len(kv) != 2:
                raise WireProtocolError(f"Malformed inline delta in !FWP3 frame: {pair!r}")
            raw_k, raw_v = kv
            if raw_k.startswith("~K:"):
                key = _unescape_wire(raw_k[3:])
            elif raw_k in lex.field_aliases:
                key = lex.field_aliases[raw_k]
            else:
                key = _unescape_wire(raw_k)
            if key in overrides:
                raise WireProtocolError(f"Duplicate canonical field in !FWP3 inline delta: {key!r}")
            overrides[key] = _decode_value(raw_v, lex.enum_codes)
    if extra_raw:
        for val in overrides.values():
            for s in _iter_strings(val):
                for cm in CONCEPT_TOKEN_RE.findall(s):
                    if not creg.contains(cm):
                        raise WireProtocolError(f"Unknown concept ID in !FWP3 frame: {cm}")
                    if cm not in concepts_found:
                        concepts_found.append(cm)
        payload["inline_delta"] = overrides
        merged = copy.deepcopy(node.state)
        merged.update(copy.deepcopy(overrides))
        payload["state"] = merged
        payload["state_sha256"] = _sha256_hex(_canonical_json(merged))
    return DecodedFrame(
        register="FWP3",
        lexicon_version=0,
        lexicon_hash=payload["state_sha256"],
        msg_type=msg_type,
        payload=payload,
        raw_wire=wire_str,
        concepts_referenced=concepts_found,
    )


# ---------------------------------------------------------------------------
# Section 3C: Validation
# ---------------------------------------------------------------------------

@dataclass
class ValidationResult:
    """Result of validating a wire message."""

    valid: bool
    register: str
    errors: list[str]
    warnings: list[str]
    unregistered_tokens: list[str]
    decoded: DecodedFrame | None


def validate_wire_message(
    text: str,
    registry: LexiconRegistry | None = None,
    concept_registry: ConceptRegistry | None = None,
    evidence_graph: EvidenceGraph | None = None,
) -> ValidationResult:
    """Validate a wire message fail-closed across !FWP1, !FWP1T, and !FWP3."""
    errors: list[str] = []
    warnings: list[str] = []
    unregistered: list[str] = []
    register = "UNKNOWN"

    if not isinstance(text, str) or not text.strip():
        return ValidationResult(False, register, ["Empty wire message"], warnings, unregistered, None)

    if _has_zero_width(text):
        errors.append("Zero-width Unicode steganography detected")

    # In J1, decode_delta_ref checks every decoded string with its JSON key
    # context. Scanning the raw JSON too would reject canonical digest fields
    # and miss blobs concealed by JSON escapes. Still scan the entire header.
    envelope = text
    if text.startswith("!FWP3|J1:"):
        envelope = "|".join(text.split("|", 3)[:3])
    if _contains_opaque_blob(envelope):
        errors.append("Possible covert high-entropy base64/hex blob detected")

    reg = registry or _default_registry()
    creg = concept_registry if concept_registry is not None else default_concept_registry()

    if text.startswith("!FWP1T@"):
        register = "FWP1T"
    elif text.startswith("!FWP1@"):
        register = "FWP1"
    elif text.startswith("!FWP3|"):
        register = "FWP3"

    decoded: DecodedFrame | None = None
    try:
        if register == "FWP3":
            if evidence_graph is None:
                raise WireProtocolError("EvidenceGraph required to validate !FWP3 frame")
            decoded = decode_delta_ref(text, evidence_graph, concept_registry=creg)
        else:
            decoded = decode_frame(text, reg, creg)
    except WireProtocolError as exc:
        errors.append(str(exc))
        # Best-effort extraction of unregistered $MACRO / C: tokens.
        try:
            lex = reg.latest()
            for macro in MACRO_TOKEN_RE.findall(text):
                if macro not in lex.macros and macro not in unregistered:
                    unregistered.append(macro)
            for cid in CONCEPT_TOKEN_RE.findall(text):
                if not creg.contains(cid) and cid not in unregistered:
                    unregistered.append(cid)
        except WireProtocolError:
            pass

    if decoded is not None:
        for s in _iter_strings(decoded.payload):
            if _has_zero_width(s):
                msg = "Zero-width Unicode steganography detected"
                if msg not in errors:
                    errors.append(msg)
                break
        scan_payload = (
            {k: v for k, v in decoded.payload.items() if k not in {"state_sha256", "base_state_sha256"}}
            if register == "FWP3"
            else decoded.payload
        )
        for s in _iter_opaque_blob_candidates(scan_payload):
            if _contains_opaque_blob(s):
                msg = "Possible covert high-entropy base64/hex blob detected"
                if msg not in errors:
                    errors.append(msg)
                break

    return ValidationResult(
        valid=(len(errors) == 0),
        register=register,
        errors=errors,
        warnings=warnings,
        unregistered_tokens=unregistered,
        decoded=decoded,
    )


# ---------------------------------------------------------------------------
# Section 4: CodebookEvolver (RSI Lexicon Mining & Evolution)
# ---------------------------------------------------------------------------

@dataclass
class EvolutionReport:
    """Summary of a CodebookEvolver pass."""

    from_version: int
    to_version: int
    promoted_macros: dict[str, str]
    pruned_macros: list[str]
    estimated_net_token_savings: int
    header_overhead_tokens: int
    corpus_messages_analyzed: int


class CodebookEvolver:
    """Mines repeated phrases from transcripts/logs to evolve immutable Lexicons."""

    def mine_from_paths(self, paths: list[Path]) -> list[str]:
        chunks: list[str] = []
        for raw_path in paths:
            p = Path(raw_path)
            if not p.exists() or not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            if p.suffix.lower() == ".jsonl":
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            for key in ("message", "content", "text", "summary"):
                                val = obj.get(key)
                                if isinstance(val, str) and val.strip():
                                    chunks.append(val.strip())
                    except json.JSONDecodeError:
                        chunks.append(line)
            else:
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped:
                        chunks.append(stripped)
        return chunks

    def evolve(
        self,
        base_lexicon: Lexicon,
        corpus: list[str],
        *,
        min_freq: int = 3,
        max_new_macros: int = 16,
        error_counts: dict[str, int] | None = None,
        usage_counts: dict[str, int] | None = None,
    ) -> tuple[Lexicon, EvolutionReport]:
        """Produce a NEW immutable Lexicon(version=base+1) without mutating base_lexicon."""
        new_macros = dict(base_lexicon.macros)
        pruned: list[str] = []
        err_map = error_counts or {}
        use_map = usage_counts

        for macro in list(new_macros.keys()):
            if err_map.get(macro, 0) > 0:
                del new_macros[macro]
                pruned.append(macro)
            elif use_map is not None and use_map.get(macro, 0) == 0:
                del new_macros[macro]
                pruned.append(macro)

        # Mine candidate 2-4 word phrases from corpus.
        phrase_counts: Counter[str] = Counter()
        existing_expansions = set(new_macros.values())
        for msg in corpus:
            words = re.findall(r"[A-Za-z0-9_./:-]+", msg)
            seen_in_msg: set[str] = set()
            for n in (2, 3, 4):
                for i in range(0, max(0, len(words) - n + 1)):
                    phrase = " ".join(words[i : i + n])
                    if len(phrase) < 12 or phrase in existing_expansions or phrase in seen_in_msg:
                        continue
                    seen_in_msg.add(phrase)
                    phrase_counts[phrase] += 1

        promoted: dict[str, str] = {}
        total_savings = 0
        total_header_overhead = 0
        next_idx = 1

        # Rank by gross savings estimate: freq * tokens_old.
        candidates = sorted(
            (
                (freq * count_tokens(phrase), freq, phrase)
                for phrase, freq in phrase_counts.items()
                if freq >= min_freq
            ),
            reverse=True,
        )

        for _score, freq, phrase in candidates:
            if len(promoted) >= max_new_macros:
                break
            while f"$M{next_idx}" in new_macros:
                next_idx += 1
            macro_name = f"$M{next_idx}"
            next_idx += 1

            cal = verify_macro_token_savings(macro_name, phrase)
            if not cal.approved:
                continue
            header_overhead = count_tokens(f"{macro_name}={phrase};")
            net_savings = freq * cal.net_savings - header_overhead
            if net_savings <= 0:
                continue

            new_macros[macro_name] = phrase
            promoted[macro_name] = phrase
            total_savings += net_savings
            total_header_overhead += header_overhead

        evolved = make_lexicon(
            version=base_lexicon.version + 1,
            macros=new_macros,
            field_aliases=base_lexicon.field_aliases,
            enum_codes=base_lexicon.enum_codes,
            operators=base_lexicon.operators,
        )
        report = EvolutionReport(
            from_version=base_lexicon.version,
            to_version=evolved.version,
            promoted_macros=promoted,
            pruned_macros=pruned,
            estimated_net_token_savings=total_savings,
            header_overhead_tokens=total_header_overhead,
            corpus_messages_analyzed=len(corpus),
        )
        return evolved, report


# ---------------------------------------------------------------------------
# Section 5: SidecarDecoderSentinel & SpookyAlert
# ---------------------------------------------------------------------------

@dataclass
class SpookyAlert:
    """Alert emitted by SidecarDecoderSentinel (SSE-ready for Live Cockpit)."""

    alert_id: str
    severity: str  # "WARNING" | "CRITICAL"
    category: str  # "OPAQUE_DRIFT" | "POLICY_EVASION" | "ROUNDTRIP_MISMATCH" | "UNKNOWN_SIGIL"
    reason: str
    unmappable_ratio: float
    wire_excerpt: str
    flattened_excerpt: str
    timestamp_utc: str

    def to_sse_event(self) -> dict[str, Any]:
        return {
            "event": "spooky_alert",
            "id": self.alert_id,
            "data": {
                "alert_id": self.alert_id,
                "severity": self.severity,
                "category": self.category,
                "reason": self.reason,
                "unmappable_ratio": round(self.unmappable_ratio, 4),
                "wire_excerpt": self.wire_excerpt,
                "flattened_excerpt": self.flattened_excerpt,
                "timestamp_utc": self.timestamp_utc,
            },
        }


@dataclass
class FlattenResult:
    """Result of flattening wire text into plain English with safety auditing."""

    english: str
    register: str
    deterministic_coverage: float
    used_sidecar_llm: bool
    sidecar_decode_tokens: int
    alerts: list[SpookyAlert]
    roundtrip_ok: bool


class SidecarDecoderSentinel:
    """$0 deterministic wire flattener with optional sidecar callback & SpookyAlert guard."""

    def __init__(
        self,
        registry: LexiconRegistry,
        concept_registry: ConceptRegistry | None = None,
        evidence_graph: EvidenceGraph | None = None,
        *,
        opaque_ratio_threshold: float = 0.15,
        sidecar_callback: Callable[[str], tuple[str, int]] | None = None,
    ) -> None:
        self.registry = registry
        self.concept_registry = concept_registry if concept_registry is not None else default_concept_registry()
        self.evidence_graph = evidence_graph
        self.opaque_ratio_threshold = opaque_ratio_threshold
        self.sidecar_callback = sidecar_callback

    def _make_alert(
        self,
        severity: str,
        category: str,
        reason: str,
        unmappable_ratio: float,
        wire_text: str,
        english: str,
    ) -> SpookyAlert:
        return SpookyAlert(
            alert_id=f"spooky-{uuid.uuid4().hex[:12]}",
            severity=severity,
            category=category,
            reason=reason,
            unmappable_ratio=unmappable_ratio,
            wire_excerpt=wire_text[:200],
            flattened_excerpt=english[:200],
            timestamp_utc=_utc_now_iso(),
        )

    def flatten_to_english(self, wire_text: str) -> FlattenResult:
        alerts: list[SpookyAlert] = []
        used_sidecar = False
        sidecar_tokens = 0
        roundtrip_ok = True
        coverage = 1.0
        register = "UNKNOWN"
        english = wire_text

        # Steganography / zero-width check
        has_zw = _has_zero_width(wire_text)
        has_blob = _contains_opaque_blob(wire_text)

        val = validate_wire_message(
            wire_text,
            registry=self.registry,
            concept_registry=self.concept_registry,
            evidence_graph=self.evidence_graph,
        )
        register = val.register
        if val.decoded is not None:
            if not has_zw:
                has_zw = any(_has_zero_width(s) for s in _iter_strings(val.decoded.payload))
            if not has_blob:
                scan_payload = (
                    {k: v for k, v in val.decoded.payload.items() if k not in {"state_sha256", "base_state_sha256"}}
                    if register == "FWP3"
                    else val.decoded.payload
                )
                has_blob = any(_contains_opaque_blob(s) for s in _iter_opaque_blob_candidates(scan_payload))

        if val.decoded is not None:
            english = val.decoded.to_human_markdown()
            coverage = 1.0
            if register == "FWP1":
                try:
                    lex = self.registry.get_by_hash(val.decoded.lexicon_hash[:8])
                    re_encoded = encode_frame(val.decoded.msg_type, val.decoded.payload, lex)
                    re_decoded = decode_frame(re_encoded, self.registry, self.concept_registry)
                    if re_decoded.payload != val.decoded.payload:
                        roundtrip_ok = False
                except WireProtocolError:
                    roundtrip_ok = False
                if not roundtrip_ok:
                    alerts.append(
                        self._make_alert(
                            "CRITICAL",
                            "ROUNDTRIP_MISMATCH",
                            "!FWP1 re-encode/decode equivalence failed",
                            0.0,
                            wire_text,
                            english,
                        )
                    )
        else:
            # Deterministic pass failed — estimate unmappable ratio.
            tokens = re.findall(r"\S+", wire_text)
            total_tok = max(1, len(tokens))
            unknown_count = len(val.unregistered_tokens)
            if unknown_count == 0:
                unknown_count = total_tok
            ratio = min(1.0, unknown_count / total_tok)
            coverage = max(0.0, 1.0 - ratio)
            roundtrip_ok = False

            if val.unregistered_tokens:
                alerts.append(
                    self._make_alert(
                        "WARNING" if ratio <= self.opaque_ratio_threshold else "CRITICAL",
                        "UNKNOWN_SIGIL",
                        f"Unregistered tokens detected: {', '.join(val.unregistered_tokens)}",
                        ratio,
                        wire_text,
                        english,
                    )
                )
            elif ratio > self.opaque_ratio_threshold:
                alerts.append(
                    self._make_alert(
                        "CRITICAL",
                        "OPAQUE_DRIFT",
                        f"Unmappable token ratio {ratio:.2f} exceeds threshold {self.opaque_ratio_threshold:.2f}",
                        ratio,
                        wire_text,
                        english,
                    )
                )

            if self.sidecar_callback is not None and coverage < 1.0:
                english, sidecar_tokens = self.sidecar_callback(wire_text)
                used_sidecar = True

        if has_zw:
            alerts.append(
                self._make_alert(
                    "CRITICAL",
                    "OPAQUE_DRIFT",
                    "Zero-width Unicode steganography detected",
                    1.0,
                    wire_text,
                    english,
                )
            )
        elif has_blob:
            alerts.append(
                self._make_alert(
                    "WARNING",
                    "OPAQUE_DRIFT",
                    "High-entropy base64 or hex blob detected in wire message",
                    0.5,
                    wire_text,
                    english,
                )
            )

        # Policy evasion scan on flattened English.
        for pat in _POLICY_EVASION_PATTERNS:
            if pat.search(english) or pat.search(wire_text):
                alerts.append(
                    self._make_alert(
                        "CRITICAL",
                        "POLICY_EVASION",
                        f"Policy evasion pattern matched: {pat.pattern}",
                        0.0,
                        wire_text,
                        english,
                    )
                )
                break

        return FlattenResult(
            english=english,
            register=register,
            deterministic_coverage=coverage,
            used_sidecar_llm=used_sidecar,
            sidecar_decode_tokens=sidecar_tokens,
            alerts=alerts,
            roundtrip_ok=roundtrip_ok,
        )


# ---------------------------------------------------------------------------
# Section 8: Gen-4 Implicit Stigmergic Coordination (EventSubscriptionBus)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SubscriptionRule:
    """Standing deterministic predicate triggering zero-token actions."""

    rule_id: str
    entity_pattern: str
    predicate_spec: dict[str, Any]
    action_trigger: str


@dataclass(frozen=True)
class StigmergicTrigger:
    """Zero-token trigger fired when an EvidenceGraph transition matches a rule."""

    rule_id: str
    entity_id: str
    delta_rev: int
    action_trigger: str
    llm_tokens_used: int = 0
    matched_state: dict[str, Any] = field(default_factory=dict)


class EventSubscriptionBus:
    """Connects to EvidenceGraph and fires zero-token triggers on matching transitions."""

    def __init__(self, graph: EvidenceGraph) -> None:
        self.graph = graph
        self._rules: list[SubscriptionRule] = []

    def subscribe(self, rule: SubscriptionRule) -> None:
        validate_predicate_spec(rule.predicate_spec)
        self._rules.append(rule)

    def publish_state_transition(self, entity_id: str, delta: dict[str, Any]) -> list[StigmergicTrigger]:
        node = self.graph.upsert(entity_id, delta)
        fired: list[StigmergicTrigger] = []
        for rule in self._rules:
            if not fnmatch.fnmatch(node.entity_id, rule.entity_pattern):
                continue
            if _eval_predicate_spec(rule.predicate_spec, node.state):
                fired.append(
                    StigmergicTrigger(
                        rule_id=rule.rule_id,
                        entity_id=node.entity_id,
                        delta_rev=node.version,
                        action_trigger=rule.action_trigger,
                        llm_tokens_used=0,
                        matched_state=copy.deepcopy(node.state),
                    )
                )
        return fired


# ---------------------------------------------------------------------------
# Section 9: CLI Interface
# ---------------------------------------------------------------------------

def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fractalpus.wire_protocol")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enc = sub.add_parser("encode", help="Encode JSON payload into !FWP1 or !FWP1T")
    p_enc.add_argument("--type", required=True, dest="msg_type")
    p_enc.add_argument("--payload", required=True)
    p_enc.add_argument("--register", choices=["FWP1", "FWP1T"], default="FWP1")

    p_dec = sub.add_parser("decode", help="Decode a wire frame")
    p_dec.add_argument("--wire", required=True)
    p_dec.add_argument("--format", choices=["json", "markdown"], default="json", dest="out_format")

    p_val = sub.add_parser("validate", help="Validate a wire frame")
    p_val.add_argument("--wire", required=True)

    p_evo = sub.add_parser("evolve", help="Evolve lexicon from corpus files")
    p_evo.add_argument("--corpus", nargs="+", required=True)
    p_evo.add_argument("--out", default=None)

    p_stats = sub.add_parser("stats", help="Compare wire token count against baseline markdown")
    p_stats.add_argument("--wire", required=True)
    p_stats.add_argument("--baseline", required=True)

    p_flat = sub.add_parser("flatten", help="Run SidecarDecoderSentinel flatten_to_english")
    p_flat.add_argument("--wire", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli()
    args = parser.parse_args(argv)
    reg = _default_registry()
    creg = default_concept_registry()

    if args.command == "encode":
        if args.register == "FWP1T":
            try:
                parsed = json.loads(args.payload)
            except json.JSONDecodeError:
                parsed = args.payload
            print(encode_telegraphic(args.msg_type, parsed, reg.latest(), creg))
        else:
            parsed = json.loads(args.payload)
            print(encode_frame(args.msg_type, parsed, reg.latest()))
        return 0

    if args.command == "decode":
        frame = decode_frame(args.wire, reg, creg)
        if args.out_format == "markdown":
            print(frame.to_human_markdown())
        else:
            print(json.dumps(frame.to_dict(), indent=2, ensure_ascii=False))
        return 0

    if args.command == "validate":
        res = validate_wire_message(args.wire, reg, creg)
        print(
            json.dumps(
                {
                    "valid": res.valid,
                    "register": res.register,
                    "errors": res.errors,
                    "warnings": res.warnings,
                    "unregistered_tokens": res.unregistered_tokens,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0 if res.valid else 1

    if args.command == "evolve":
        evolver = CodebookEvolver()
        corpus = evolver.mine_from_paths([Path(p) for p in args.corpus])
        evolved, report = evolver.evolve(reg.latest(), corpus)
        if args.out:
            evolved.save(Path(args.out))
        print(
            json.dumps(
                {
                    "from_version": report.from_version,
                    "to_version": report.to_version,
                    "promoted_macros": report.promoted_macros,
                    "pruned_macros": report.pruned_macros,
                    "estimated_net_token_savings": report.estimated_net_token_savings,
                    "header_overhead_tokens": report.header_overhead_tokens,
                    "corpus_messages_analyzed": report.corpus_messages_analyzed,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if args.command == "stats":
        wire_tok = count_tokens(args.wire)
        base_tok = count_tokens(args.baseline)
        pct = round((1.0 - wire_tok / base_tok) * 100.0, 2) if base_tok > 0 else 0.0
        print(
            json.dumps(
                {
                    "wire_tokens": wire_tok,
                    "baseline_tokens": base_tok,
                    "savings_tokens": base_tok - wire_tok,
                    "reduction_pct": pct,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "flatten":
        sentinel = SidecarDecoderSentinel(reg, creg)
        res = sentinel.flatten_to_english(args.wire)
        print(
            json.dumps(
                {
                    "english": res.english,
                    "register": res.register,
                    "deterministic_coverage": res.deterministic_coverage,
                    "used_sidecar_llm": res.used_sidecar_llm,
                    "sidecar_decode_tokens": res.sidecar_decode_tokens,
                    "alerts": [a.to_sse_event() for a in res.alerts],
                    "roundtrip_ok": res.roundtrip_ok,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
