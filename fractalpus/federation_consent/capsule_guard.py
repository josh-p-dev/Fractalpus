"""Fail-closed zero-leak privacy and Merkle integrity guard for federation capsules.

Pure Python 3.10+ standard library only, ``python -I`` safe, zero network calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
import re
import time
from typing import Any

from fractalpus.merkle_provenance.ledger import (
    hash_leaf,
    hash_leaf_bytes,
    scan_hard_privacy_rail,
)
from fractalpus.stigmergic_board.privacy import SECRET_PATTERNS

__all__ = [
    "CAPSULE_KINDS",
    "CapsuleScanReport",
    "build_federation_capsule",
    "scan_federation_capsule",
    "validate_proof_carrying_capsule",
    "verify_federation_capsule",
]

SCHEMA_VERSION: str = "1.0"

CAPSULE_KINDS: frozenset[str] = frozenset(
    {
        "research_pack",
        "smartscript",
        "engineering_scar",
        "release_alert",
        "proof_carrying_capsule",
    }
)

_REQUIRED_CORE_FIELDS: tuple[str, ...] = (
    "schema_version",
    "created_utc",
    "kind",
    "producer_repo_slug",
    "title",
    "tags",
    "payload",
)

_REQUIRED_CAPSULE_FIELDS: tuple[str, ...] = _REQUIRED_CORE_FIELDS + (
    "capsule_id",
    "merkle_leaf_hash",
)

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "auth_token",
        "password",
        "passwd",
        "pwd",
        "private_key",
        "client_secret",
        "signing_key",
        "session_token",
    }
)

_PLACEHOLDER_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your-user",
        "your_user",
        "yourname",
        "runner",
        "runneradmin",
    }
)

# All sensitive regex prefixes are assembled dynamically via string concatenation
# so public-hygiene scans never trigger false positives on this guard module.
_EXPLICIT_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_api_key",
        re.compile(r"\b" + "s" + r"k-(?:proj-|live-|test-)?[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "secret_github_token",
        re.compile(
            r"\b(?:"
            + "gh"
            + "p|"
            + "gh"
            + "o|"
            + "gh"
            + "u|"
            + "gh"
            + "s|"
            + "gh"
            + "r"
            + r")_[A-Za-z0-9]{10,}\b"
        ),
    ),
    (
        "secret_github_pat",
        re.compile(r"\b" + "git" + "hub_" + r"pat_[A-Za-z0-9_]{10,}\b"),
    ),
    (
        "secret_gitlab_pat",
        re.compile(r"\b" + "gl" + r"pat-[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "secret_aws_key",
        re.compile(r"\b" + "AK" + r"IA[0-9A-Z]{16}\b"),
    ),
    (
        "secret_google_key",
        re.compile(r"\b" + "AI" + r"za[0-9A-Za-z_-]{16,}\b"),
    ),
    (
        "secret_hf_token",
        re.compile(r"\b" + "h" + r"f_[A-Za-z0-9]{10,}\b"),
    ),
    (
        "secret_slack_token",
        re.compile(r"\b" + "xo" + r"x[baprs]-[0-9A-Za-z-]{8,}\b"),
    ),
    (
        "secret_bearer",
        re.compile(r"\b" + "Bea" + r"rer\s+[A-Za-z0-9\-._~+/]{6,}=*", re.IGNORECASE),
    ),
    (
        "secret_pem_private_key",
        re.compile(
            "---" + "--BE" + "GIN " + r"[A-Z0-9 ]*" + "PRIV" + "ATE " + "KEY" + "---" + "--"
        ),
    ),
)

_CAPTURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "capture_filename",
        re.compile(r"\.gh-" + "cap" + r"ture\.[a-z0-9]{2,5}\b", re.IGNORECASE),
    ),
    (
        "ops_captures_path",
        re.compile(r"\.o" + r"ps[/\\]cap" + r"tures(?:[/\\]|$)", re.IGNORECASE),
    ),
    (
        "data_uri_image",
        re.compile(
            "da" + "ta:im" + r"age/[a-zA-Z0-9.+-]+;base" + r"64,[A-Za-z0-9+/=]{4,}"
        ),
    ),
    (
        "raw_png_base64",
        re.compile(r"\b" + "iVBOR" + "w0KG" + r"go[A-Za-z0-9+/=]{4,}"),
    ),
    (
        "raw_jpeg_base64",
        re.compile("/9j/" + "4AA" + r"Q[A-Za-z0-9+/=]{4,}"),
    ),
)

_LOCAL_USER_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows_user_path",
        re.compile(
            r"[A-Za-z]:(?:\\{1,2}|/)" + "Us" + r"ers(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "macos_user_path",
        re.compile(r"(?<![A-Za-z0-9_.-])" + "/Us" + r"ers/([A-Za-z0-9._<>-]+)"),
    ),
    (
        "linux_home_path",
        re.compile(r"(?<![A-Za-z0-9_.-])" + "/ho" + r"me/([A-Za-z0-9._<>-]+)"),
    ),
)

_UNC_PATH_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9:])" + r"\\{2}" + r"[A-Za-z0-9._-]+" + r"\\" + r"[A-Za-z0-9._$-]+"
)


@dataclass(frozen=True)
class CapsuleScanReport:
    """Result of scanning a federation capsule payload for privacy and hashes."""

    clean: bool
    violations: tuple[str, ...]
    payload_sha256: str
    merkle_leaf_hash: str
    latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "violations": list(self.violations),
            "payload_sha256": self.payload_sha256,
            "merkle_leaf_hash": self.merkle_leaf_hash,
            "latency_ms": self.latency_ms,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _normalize_for_hash(value: Any) -> Any:
    """Make arbitrary Python objects deterministically JSON-serializable for hashing."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes_sha256__": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_for_hash(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [_normalize_for_hash(item) for item in value]
        return sorted(
            normalized,
            key=lambda x: json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        )
    return repr(value)


def _compute_hashes(payload: Any) -> tuple[str, str]:
    """Compute canonical SHA-256 and RFC 6962 leaf hash without raising on dirty types."""
    try:
        raw = _canonical_json_bytes(payload)
        payload_sha256 = hashlib.sha256(raw).hexdigest()
        if isinstance(payload, Mapping):
            leaf_hex = hash_leaf(payload)
        else:
            leaf_hex = hash_leaf_bytes(raw).hex()
        return payload_sha256, leaf_hex
    except (TypeError, ValueError):
        normalized = _normalize_for_hash(payload)
        raw = _canonical_json_bytes(normalized)
        payload_sha256 = hashlib.sha256(raw).hexdigest()
        leaf_hex = hash_leaf_bytes(raw).hex()
        return payload_sha256, leaf_hex


def _is_placeholder_user(username: str) -> bool:
    stripped = username.rstrip(".,;:!?)")
    if stripped.startswith("<") and stripped.endswith(">") and len(stripped) > 2:
        return True
    return stripped.strip("<>").lower() in _PLACEHOLDER_USERS


def _is_non_empty_sensitive_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (bytes, bytearray)):
        return len(value) > 0
    if isinstance(value, (list, tuple, set, frozenset, Mapping)):
        return len(value) > 0
    if isinstance(value, bool):
        return value
    return True


def _detect_active_os_usernames() -> tuple[str, ...]:
    names: set[str] = set()
    try:
        gu = getpass.getuser()
        if gu:
            names.add(gu)
    except Exception:
        pass
    for env_key in ("USERNAME", "USER"):
        val = os.environ.get(env_key, "").strip()
        if val:
            names.add(val)
    return tuple(sorted(names))


def _looks_like_path(text: str) -> bool:
    return ("/" in text) or ("\\" in text)


def _scan_string(
    text: str,
    path: str,
    violations: list[str],
    seen: set[str],
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    forbidden_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    forbidden_slugs_lower: tuple[str, ...],
) -> None:
    def _add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            violations.append(msg)

    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            _add(f"secret_pattern:{label} at {path}")

    for label, pattern in _EXPLICIT_SECRET_PATTERNS:
        if pattern.search(text):
            _add(f"{label} at {path}")

    for label, pattern in _CAPTURE_PATTERNS:
        if pattern.search(text):
            _add(f"{label} at {path}")

    for label, pattern in _LOCAL_USER_PATH_PATTERNS:
        for match in pattern.finditer(text):
            if not _is_placeholder_user(match.group(1)):
                _add(f"{label} at {path}")
                break

    if _UNC_PATH_RE.search(text):
        _add(f"unc_path at {path}")

    if _looks_like_path(text):
        for uname, upat in active_user_patterns:
            if upat.search(text):
                _add(f"active_os_username_in_path at {path}")
                break

    for _, upat in forbidden_user_patterns:
        if upat.search(text):
            _add(f"forbidden_username at {path}")
            break

    text_lower = text.lower()
    for slug in forbidden_slugs_lower:
        if slug in text_lower:
            _add(f"forbidden_slug at {path}")
            break


def _walk_value(
    value: Any,
    path: str,
    violations: list[str],
    seen: set[str],
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    forbidden_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    forbidden_slugs_lower: tuple[str, ...],
) -> None:
    def _add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            violations.append(msg)

    if isinstance(value, (bytes, bytearray)):
        _add(f"raw_binary at {path}")
        return

    if isinstance(value, str):
        _scan_string(
            value,
            path,
            violations,
            seen,
            active_user_patterns=active_user_patterns,
            forbidden_user_patterns=forbidden_user_patterns,
            forbidden_slugs_lower=forbidden_slugs_lower,
        )
        return

    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{path}.{key_str}"
            _scan_string(
                key_str,
                f"{child_path}<key>",
                violations,
                seen,
                active_user_patterns=active_user_patterns,
                forbidden_user_patterns=forbidden_user_patterns,
                forbidden_slugs_lower=forbidden_slugs_lower,
            )
            if key_str.strip().lower() in _SENSITIVE_KEY_NAMES and _is_non_empty_sensitive_value(v):
                _add(f"sensitive_key_value:{key_str.strip().lower()} at {child_path}")
            _walk_value(
                v,
                child_path,
                violations,
                seen,
                active_user_patterns=active_user_patterns,
                forbidden_user_patterns=forbidden_user_patterns,
                forbidden_slugs_lower=forbidden_slugs_lower,
            )
        return

    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _walk_value(
                item,
                f"{path}[{idx}]",
                violations,
                seen,
                active_user_patterns=active_user_patterns,
                forbidden_user_patterns=forbidden_user_patterns,
                forbidden_slugs_lower=forbidden_slugs_lower,
            )


def _compile_path_user_patterns(usernames: Sequence[str]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in usernames:
        name = str(raw).strip()
        if not name or _is_placeholder_user(name):
            continue
        pat = re.compile(
            r"(?:^|[/\\])" + re.escape(name) + r"(?:[/\\]|$)",
            re.IGNORECASE,
        )
        compiled.append((name, pat))
    return tuple(compiled)


def _compile_forbidden_user_patterns(usernames: Sequence[str]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in usernames:
        name = str(raw).strip()
        if not name:
            continue
        pat = re.compile(
            r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        compiled.append((name, pat))
    return tuple(compiled)


def scan_federation_capsule(
    payload: Any,
    *,
    forbidden_usernames: Sequence[str] = (),
    forbidden_slugs: Sequence[str] = (),
) -> CapsuleScanReport:
    """Recursively scan *payload* for secrets, local paths, captures, and forbidden terms."""
    t0 = time.perf_counter()
    violations: list[str] = []
    seen: set[str] = set()

    for rail_violation in scan_hard_privacy_rail(payload):
        if rail_violation not in seen:
            seen.add(rail_violation)
            violations.append(rail_violation)

    active_user_patterns = _compile_path_user_patterns(_detect_active_os_usernames())
    forbidden_user_patterns = _compile_forbidden_user_patterns(forbidden_usernames)
    forbidden_slugs_lower = tuple(
        str(s).strip().lower() for s in forbidden_slugs if str(s).strip()
    )

    _walk_value(
        payload,
        "$",
        violations,
        seen,
        active_user_patterns=active_user_patterns,
        forbidden_user_patterns=forbidden_user_patterns,
        forbidden_slugs_lower=forbidden_slugs_lower,
    )

    payload_sha256, merkle_leaf_hash = _compute_hashes(payload)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return CapsuleScanReport(
        clean=(len(violations) == 0),
        violations=tuple(violations),
        payload_sha256=payload_sha256,
        merkle_leaf_hash=merkle_leaf_hash,
        latency_ms=latency_ms,
    )


def build_federation_capsule(
    *,
    kind: str,
    producer_repo_slug: str,
    title: str,
    payload: Mapping[str, Any],
    tags: Sequence[str] = (),
    created_utc: str | None = None,
) -> dict[str, Any]:
    """Build a canonical, hash-addressed federation capsule dict."""
    if not isinstance(kind, str) or kind not in CAPSULE_KINDS:
        raise ValueError(
            f"Invalid capsule kind {kind!r}; expected one of {sorted(CAPSULE_KINDS)}"
        )
    if not isinstance(producer_repo_slug, str) or not producer_repo_slug.strip():
        raise ValueError("producer_repo_slug must be a non-empty string")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    if not isinstance(payload, Mapping):
        raise TypeError(f"payload must be a Mapping, got {type(payload).__name__}")
    if isinstance(tags, (str, bytes)):
        raise TypeError("tags must be a sequence of strings, not str/bytes")
    if created_utc is not None:
        if not isinstance(created_utc, str) or not created_utc.strip():
            raise ValueError("created_utc must be a non-empty string when provided")
        ts = created_utc
    else:
        ts = _utc_now_iso()

    core: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "created_utc": ts,
        "kind": kind,
        "producer_repo_slug": producer_repo_slug,
        "title": title,
        "tags": [str(t) for t in tags],
        "payload": dict(payload),
    }
    raw_core = _canonical_json_bytes(core)
    sha256_hex = hashlib.sha256(raw_core).hexdigest()
    capsule_id = f"sha256:{sha256_hex}"
    merkle_leaf_hash = hash_leaf(core)

    capsule = dict(core)
    capsule["capsule_id"] = capsule_id
    capsule["merkle_leaf_hash"] = merkle_leaf_hash
    return capsule


def verify_federation_capsule(
    capsule: Mapping[str, Any],
    *,
    forbidden_usernames: Sequence[str] = (),
    forbidden_slugs: Sequence[str] = (),
) -> tuple[bool, str, CapsuleScanReport]:
    """Verify capsule schema, cryptographic hashes, and Hard Privacy Rail."""
    if not isinstance(capsule, Mapping):
        empty_report = CapsuleScanReport(
            clean=False,
            violations=("invalid_capsule_type",),
            payload_sha256="",
            merkle_leaf_hash="",
            latency_ms=0.0,
        )
        return False, "invalid_capsule_type", empty_report

    report = scan_federation_capsule(
        capsule,
        forbidden_usernames=forbidden_usernames,
        forbidden_slugs=forbidden_slugs,
    )

    missing = [field for field in _REQUIRED_CAPSULE_FIELDS if field not in capsule]
    if missing:
        return False, f"missing_fields:{','.join(missing)}", report

    extra_fields = sorted(str(k) for k in capsule.keys() if k not in _REQUIRED_CAPSULE_FIELDS)
    if extra_fields:
        if "proof" in extra_fields:
            return False, "top_level_proof_not_hashed", report
        return False, f"unexpected_unhashed_fields:{','.join(extra_fields)}", report

    if capsule.get("schema_version") != SCHEMA_VERSION:
        return False, "invalid_schema_version", report

    kind = capsule.get("kind")
    if not isinstance(kind, str) or kind not in CAPSULE_KINDS:
        return False, "invalid_kind", report

    for str_field in ("created_utc", "producer_repo_slug", "title", "capsule_id", "merkle_leaf_hash"):
        val = capsule.get(str_field)
        if not isinstance(val, str) or not val.strip():
            return False, f"invalid_field:{str_field}", report

    tags = capsule.get("tags")
    if not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        return False, "invalid_field:tags", report

    payload = capsule.get("payload")
    if not isinstance(payload, Mapping):
        return False, "invalid_field:payload", report

    core: dict[str, Any] = {
        "schema_version": capsule["schema_version"],
        "created_utc": capsule["created_utc"],
        "kind": capsule["kind"],
        "producer_repo_slug": capsule["producer_repo_slug"],
        "title": capsule["title"],
        "tags": list(capsule["tags"]),
        "payload": dict(payload),
    }

    try:
        raw_core = _canonical_json_bytes(core)
        expected_sha256 = hashlib.sha256(raw_core).hexdigest()
        expected_capsule_id = f"sha256:{expected_sha256}"
        expected_leaf_hash = hash_leaf(core)
    except (TypeError, ValueError):
        return False, "non_canonical_capsule", report

    if capsule["capsule_id"] != expected_capsule_id:
        return False, "capsule_id_mismatch", report

    if capsule["merkle_leaf_hash"] != expected_leaf_hash:
        return False, "merkle_leaf_hash_mismatch", report

    if not report.clean:
        return False, "privacy_violation", report

    return True, "ok", report


def validate_proof_carrying_capsule(
    capsule: Mapping[str, Any],
    *,
    forbidden_usernames: Sequence[str] = (),
    forbidden_slugs: Sequence[str] = (),
) -> tuple[bool, str, CapsuleScanReport]:
    """Validate a ProofCarryingCapsule's schema, kind, proof metadata, hashes, and privacy rail."""
    if not isinstance(capsule, Mapping):
        empty_report = CapsuleScanReport(
            clean=False,
            violations=("invalid_capsule_type",),
            payload_sha256="",
            merkle_leaf_hash="",
            latency_ms=0.0,
        )
        return False, "invalid_capsule_type", empty_report

    ok, reason, report = verify_federation_capsule(
        capsule,
        forbidden_usernames=forbidden_usernames,
        forbidden_slugs=forbidden_slugs,
    )
    if not ok:
        return False, reason, report

    if capsule.get("kind") != "proof_carrying_capsule":
        return False, "invalid_proof_carrying_capsule_kind", report

    if "proof" in capsule:
        return False, "top_level_proof_not_hashed", report

    payload = capsule.get("payload")
    payload_proof = payload.get("proof") if isinstance(payload, Mapping) else None
    if not isinstance(payload_proof, Mapping) or len(payload_proof) == 0:
        return False, "invalid_proof_metadata", report

    return True, "ok", report
