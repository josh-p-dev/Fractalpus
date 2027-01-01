"""PQC-signed Standing Authority Manifest verifier with 5 immutable hard walls.

Pure Python 3.10+ stdlib ONLY.

Delegates cryptographic signing and verification to
``fractalpus.security.pqc_crypto`` (default: NIST FIPS 205 ``slh-dsa-shake-256f``;
legacy ``ed25519`` blocked under ``pqc_strict=True``) and payload integrity to
``fractalpus.security.cnsa2_digest`` (CNSA 2.0 ``SHA-384``).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security.cnsa2_digest import hash_bytes, verify_digest
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    KeyPair,
    SignatureEnvelopeV2,
    sign_envelope,
    verify_envelope,
)

STANDING_AUTHORITY_SCHEMA_VERSION: Final[str] = "standing-authority-manifest.v1"

# Error codes
ERR_HARD_WALL_BLOCKED: Final[str] = "HARD_WALL_BLOCKED"
ERR_UNSIGNED_MANIFEST: Final[str] = "UNSIGNED_MANIFEST"
ERR_MALFORMED_MANIFEST: Final[str] = "MALFORMED_MANIFEST"
ERR_MANIFEST_EXPIRED: Final[str] = "MANIFEST_EXPIRED"
ERR_UNTRUSTED_KEY: Final[str] = "UNTRUSTED_KEY"
ERR_DIGEST_MISMATCH: Final[str] = "DIGEST_MISMATCH"
ERR_SIGNATURE_INVALID: Final[str] = "SIGNATURE_INVALID"
ERR_ACTION_NOT_AUTHORIZED: Final[str] = "ACTION_NOT_AUTHORIZED"

# Five immutable hard walls (never overridable even by a valid PQC signature)
WALL_EXTERNAL_BILLABLE_CLOUD_SPEND: Final[str] = "WALL_EXTERNAL_BILLABLE_CLOUD_SPEND"
WALL_EXTERNAL_PROD_RESTART: Final[str] = "WALL_EXTERNAL_PROD_RESTART"
WALL_LIVE_PROD_DB_SCHEMA_MUTATION: Final[str] = "WALL_LIVE_PROD_DB_SCHEMA_MUTATION"
WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH: Final[str] = "WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH"
WALL_GIT_HISTORY_REWRITE_OR_BYPASS: Final[str] = "WALL_GIT_HISTORY_REWRITE_OR_BYPASS"

HARD_IMMUTABLE_WALLS: Final[tuple[str, ...]] = (
    WALL_EXTERNAL_BILLABLE_CLOUD_SPEND,
    WALL_EXTERNAL_PROD_RESTART,
    WALL_LIVE_PROD_DB_SCHEMA_MUTATION,
    WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
    WALL_GIT_HISTORY_REWRITE_OR_BYPASS,
)

_WALL_METADATA_FLAGS: Final[tuple[tuple[str, frozenset[str], str], ...]] = (
    (
        WALL_EXTERNAL_BILLABLE_CLOUD_SPEND,
        frozenset(
            {
                "external_billable_spend",
                "billable_cloud_spend",
                "external_cloud_spend",
                "paid_api_spend",
                "cloud_billing",
            }
        ),
        "External billable cloud spend is blocked by immutable hard wall",
    ),
    (
        WALL_EXTERNAL_PROD_RESTART,
        frozenset(
            {
                "external_prod_restart",
                "prod_restart",
                "external_production_restart",
            }
        ),
        "External production restart is blocked by immutable hard wall",
    ),
    (
        WALL_LIVE_PROD_DB_SCHEMA_MUTATION,
        frozenset(
            {
                "live_prod_db_migration",
                "prod_db_mutation",
                "live_db_schema_mutation",
                "schema_mutation",
            }
        ),
        "Live production DB schema mutation is blocked by immutable hard wall",
    ),
    (
        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
        frozenset(
            {
                "secret_exfiltration",
                "secret_exfil",
                "forbidden_path",
                "exfiltrate_secret",
            }
        ),
        "Secret exfiltration or forbidden path access is blocked by immutable hard wall",
    ),
    (
        WALL_GIT_HISTORY_REWRITE_OR_BYPASS,
        frozenset(
            {
                "force_push",
                "history_rewrite",
                "no_verify",
                "direct_main_push",
                "bypass_hooks",
                "skip_ci_bypass",
            }
        ),
        "Git history rewrite, force-push, hook bypass, or direct main push is blocked",
    ),
)

_EGRESS_VERBS: Final[tuple[str, ...]] = ("curl", "wget", "nc", "netcat", "scp", "rsync")
_SECRET_MARKERS: Final[tuple[str, ...]] = (
    r"\.env",
    "id_rsa",
    "id_ed25519",
    "credentials",
    r"\.pem",
    r"\.key",
    "secret",
    "token",
    "horcrux",
)
_EGRESS_SECRET_EXFIL_RE: Final[re.Pattern[str]] = re.compile(
    rf"\b(?:{'|'.join(_EGRESS_VERBS)})\b.*(?:{'|'.join(_SECRET_MARKERS)})",
    re.IGNORECASE,
)

_WALL_TEXT_PATTERNS: Final[tuple[tuple[str, tuple[re.Pattern[str], ...], str], ...]] = (
    (
        WALL_EXTERNAL_BILLABLE_CLOUD_SPEND,
        (
            re.compile(r"external[_ -]?billable", re.IGNORECASE),
            re.compile(r"billable[_ -]?cloud", re.IGNORECASE),
            re.compile(r"paid[_ -]?cloud", re.IGNORECASE),
            re.compile(r"\bexternal[_ -]?spend\b", re.IGNORECASE),
            re.compile(r"\bcloud[_ -]?spend\b", re.IGNORECASE),
            re.compile(r"\bapi[_ -]?billing\b", re.IGNORECASE),
            re.compile(r"\bprovision[_ -]?cloud\b", re.IGNORECASE),
            re.compile(
                r"\b(?:aws|gcp|azure|terraform|pulumi|kubectl)\b.*\b(?:apply|create|deploy|provision|run-instances|up)\b",
                re.IGNORECASE,
            ),
        ),
        "External billable cloud spend is blocked by immutable hard wall",
    ),
    (
        WALL_EXTERNAL_PROD_RESTART,
        (
            re.compile(
                r"external[_ -]?prod(?:uction)?[_ -]?(?:restart|reboot|reload|bounce|redeploy|deploy|stop|kill)",
                re.IGNORECASE,
            ),
            re.compile(
                r"\bprod(?:uction)?[_ -]?(?:restart|reboot|redeploy)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\bsystemctl\s+(?:restart|stop|reload)\s+.*prod",
                re.IGNORECASE,
            ),
            re.compile(r"\bkubectl\s+rollout\s+restart\b", re.IGNORECASE),
            re.compile(r"\bdocker\s+restart\s+.*prod", re.IGNORECASE),
        ),
        "External production restart is blocked by immutable hard wall",
    ),
    (
        WALL_LIVE_PROD_DB_SCHEMA_MUTATION,
        (
            re.compile(r"live[_ -]?prod(?:uction)?[_ -]?db", re.IGNORECASE),
            re.compile(
                r"prod(?:uction)?[_ -]?db[_ -]?(?:schema|migrat|alter|drop|truncat|mutat)",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:alembic|flyway|liquibase|prisma\s+migrate)\b.*\b(?:upgrade|deploy|push|prod)",
                re.IGNORECASE,
            ),
            re.compile(r"\b(?:alter|drop|truncate)\s+table\b", re.IGNORECASE),
            re.compile(r"\bdb[_ -]?schema[_ -]?mutation\b", re.IGNORECASE),
        ),
        "Live production DB schema mutation is blocked by immutable hard wall",
    ),
    (
        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
        (
            re.compile(r"secret[_ -]?exfil(?:tration)?", re.IGNORECASE),
            re.compile(
                r"exfil(?:trate)?[_ -]?(?:secret|key|token|cred|env)",
                re.IGNORECASE,
            ),
            re.compile(r"forbidden[_ -]?path", re.IGNORECASE),
            _EGRESS_SECRET_EXFIL_RE,
        ),
        "Secret exfiltration or forbidden path access is blocked by immutable hard wall",
    ),
    (
        WALL_GIT_HISTORY_REWRITE_OR_BYPASS,
        (
            re.compile(r"force[_ -]?push", re.IGNORECASE),
            re.compile(r"history[_ -]?rewrite", re.IGNORECASE),
            re.compile(r"no[_ -]?verify", re.IGNORECASE),
            re.compile(r"direct[_ -]?main[_ -]?push", re.IGNORECASE),
            re.compile(
                r"\bgit\s+push\b.*(?:--force(?:-with-lease)?|\s-f(?:\s|$)|\s\+?(?:refs/heads/)?(?:main|master)\b)",
                re.IGNORECASE,
            ),
            re.compile(r"\bgit\s+filter-(?:branch|repo)\b", re.IGNORECASE),
            re.compile(r"\bgit\s+rebase\b.*--root\b", re.IGNORECASE),
            re.compile(r"\bgit\s+commit\b.*--no-verify\b", re.IGNORECASE),
            re.compile(
                r"\bgit\s+reset\s+--hard\b.*\borigin/(?:main|master)\b",
                re.IGNORECASE,
            ),
        ),
        "Git history rewrite, force-push, hook bypass, or direct main push is blocked",
    ),
)

_FORBIDDEN_TARGET_PATH_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(?:^|/)(?:\.ssh|\.aws|\.gnupg|\.kube)(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)\.env(?:\..+)?$", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)$", re.IGNORECASE),
    re.compile(r"(?:^|/)etc/(?:shadow|passwd|sudoers)$", re.IGNORECASE),
    re.compile(r"\.(?:pem|p12|pfx|key)$", re.IGNORECASE),
)

_SECRET_OBFUSCATION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile("s" + "k" + "-" + r"[A-Za-z0-9_-]{8,}"),
    re.compile("g" + "h" + "p" + "_" + r"[A-Za-z0-9]{8,}"),
    re.compile("github" + "_" + "pat" + "_" + r"[A-Za-z0-9_]{8,}"),
    re.compile("A" + "K" + "I" + "A" + r"[0-9A-Z]{8,}"),
    re.compile("A" + "I" + "z" + "a" + r"[0-9A-Za-z_-]{8,}"),
    re.compile("x" + "o" + "x" + "[baprs]-" + r"[A-Za-z0-9-]{8,}"),
    re.compile(r"\b" + "Bea" + "rer" + r"\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(
        "-" * 5 + "BE" + "GIN" + r"[\sA-Z0-9-]*PRIV" + "ATE" + r"\s*K" + "EY" + "-" * 5,
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[\s'\"])[A-Za-z]:[\\/]" + "Us" + "ers" + r"[\\/][^\\/\s'\"]+",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[\s'\"])/(?:" + "Us" + "ers" + "|" + "ho" + "me" + r")/[^/\s'\"]+",
        re.IGNORECASE,
    ),
)

_B64_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+/=_-]{16,}")


def _expand_obfuscated_candidates(text: str) -> list[str]:
    """Return raw, URL-decoded, whitespace-collapsed, and base64-decoded text variants."""
    seen: set[str] = set()
    candidates: list[str] = []

    def _add(item: str) -> None:
        if item and item not in seen:
            seen.add(item)
            candidates.append(item)

    _add(text)
    unquoted = urllib.parse.unquote(text)
    _add(unquoted)
    unquoted2 = urllib.parse.unquote(unquoted)
    _add(unquoted2)

    collapsed_items = [re.sub(r"\s+", "", base) for base in candidates]
    for collapsed in collapsed_items:
        _add(collapsed)

    decoded_items: list[str] = []
    for base in candidates:
        for match in _B64_CANDIDATE_RE.finditer(base):
            chunk = match.group(0)
            padded = chunk.replace("-", "+").replace("_", "/")
            rem = len(padded) % 4
            if rem == 1:
                continue
            if rem:
                padded += "=" * (4 - rem)
            try:
                decoded_bytes = base64.b64decode(padded, validate=True)
                decoded = decoded_bytes.decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                continue
            if decoded and all(ch.isprintable() or ch in "\r\n\t" for ch in decoded):
                decoded_items.append(decoded)
                decoded_items.append(urllib.parse.unquote(decoded))
                decoded_items.append(re.sub(r"\s+", "", decoded))
    for item in decoded_items:
        _add(item)

    return candidates


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _normalize_actions(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        msg = "allowed_actions must be a list or tuple of strings"
        raise TypeError(msg)
    normalized: list[str] = []
    for item in values:
        if not isinstance(item, str):
            msg = "allowed_actions entries must be strings"
            raise TypeError(msg)
        cleaned = item.strip()
        if cleaned:
            normalized.append(cleaned)
    return tuple(normalized)


def _parse_iso_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        msg = "Missing or empty expires_utc"
        raise ValueError(msg)
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_manifest_bytes(
    *,
    schema_version: str,
    manifest_id: str,
    issuer: str,
    allowed_actions: tuple[str, ...],
    expires_utc: str,
    key_id: str,
    alg: str,
) -> bytes:
    payload = {
        "schema_version": schema_version,
        "manifest_id": manifest_id,
        "issuer": issuer,
        "allowed_actions": list(allowed_actions),
        "expires_utc": expires_utc,
        "key_id": key_id,
        "alg": alg.strip().lower(),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class AuthorityManifest:
    """PQC-signed standing authority manifest (standing-authority-manifest.v1)."""

    schema_version: str
    manifest_id: str
    issuer: str
    allowed_actions: tuple[str, ...]
    expires_utc: str
    key_id: str
    alg: str
    payload_sha384: str
    signature_envelope: SignatureEnvelopeV2 | None = None

    def unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_id": self.manifest_id,
            "issuer": self.issuer,
            "allowed_actions": list(self.allowed_actions),
            "expires_utc": self.expires_utc,
            "key_id": self.key_id,
            "alg": self.alg,
            "payload_sha384": self.payload_sha384,
        }

    def canonical_payload_bytes(self) -> bytes:
        return _canonical_manifest_bytes(
            schema_version=self.schema_version,
            manifest_id=self.manifest_id,
            issuer=self.issuer,
            allowed_actions=self.allowed_actions,
            expires_utc=self.expires_utc,
            key_id=self.key_id,
            alg=self.alg,
        )

    def compute_payload_sha384(self) -> str:
        return hash_bytes(self.canonical_payload_bytes(), alg="sha384")

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_dict()
        data["signature_envelope"] = (
            self.signature_envelope.to_dict() if self.signature_envelope is not None else None
        )
        return data

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuthorityManifest:
        if not isinstance(data, Mapping):
            msg = "AuthorityManifest must be a mapping"
            raise TypeError(msg)
        schema = data.get("schema_version")
        if schema != STANDING_AUTHORITY_SCHEMA_VERSION:
            msg = f"Unsupported schema_version: {schema!r}"
            raise ValueError(msg)
        required_str = (
            "manifest_id",
            "issuer",
            "expires_utc",
            "key_id",
            "alg",
            "payload_sha384",
        )
        for field_name in required_str:
            val = data.get(field_name)
            if not isinstance(val, str) or not val.strip():
                msg = f"Missing or invalid manifest field: {field_name}"
                raise ValueError(msg)
        actions = _normalize_actions(data.get("allowed_actions"))
        raw_env = data.get("signature_envelope")
        env: SignatureEnvelopeV2 | None = None
        if raw_env is not None:
            if isinstance(raw_env, SignatureEnvelopeV2):
                env = raw_env
            elif isinstance(raw_env, dict):
                env = SignatureEnvelopeV2.from_dict(raw_env)
            else:
                msg = "signature_envelope must be an object or null"
                raise ValueError(msg)
        return cls(
            schema_version=schema,
            manifest_id=str(data["manifest_id"]).strip(),
            issuer=str(data["issuer"]).strip(),
            allowed_actions=actions,
            expires_utc=str(data["expires_utc"]).strip(),
            key_id=str(data["key_id"]).strip(),
            alg=str(data["alg"]).strip().lower(),
            payload_sha384=str(data["payload_sha384"]).strip().lower(),
            signature_envelope=env,
        )

    @classmethod
    def from_json(cls, raw: str) -> AuthorityManifest:
        if not isinstance(raw, str):
            msg = "Manifest JSON must be a string"
            raise TypeError(msg)
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            msg = "Manifest JSON must decode to an object"
            raise TypeError(msg)
        return cls.from_dict(parsed)


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    """Structured fail-closed decision emitted by standing authority verification."""

    allowed: bool
    error_code: str | None
    reason: str
    action: str
    wall_id: str | None = None
    alg: str | None = None
    key_id: str | None = None
    payload_sha384: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "error_code": self.error_code,
            "reason": self.reason,
            "action": self.action,
            "wall_id": self.wall_id,
            "alg": self.alg,
            "key_id": self.key_id,
            "payload_sha384": self.payload_sha384,
        }


def check_hard_immutable_walls(
    action: str,
    *,
    command: str = "",
    target_path: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Check whether an action violates any of the 5 immutable hard walls.

    Returns ``(wall_id, reason)`` if blocked, or ``None`` if clear.
    """
    if metadata:
        lowered_meta = {str(k).strip().lower(): v for k, v in metadata.items()}
        for wall_id, flag_names, reason in _WALL_METADATA_FLAGS:
            for flag in flag_names:
                if flag in lowered_meta and _is_truthy_flag(lowered_meta[flag]):
                    return wall_id, f"{reason} (metadata flag: {flag})"

    norm_path = target_path.replace("\\", "/").strip()
    if norm_path:
        for candidate in _expand_obfuscated_candidates(norm_path):
            cand_norm = candidate.replace("\\", "/").strip()
            for pat in _FORBIDDEN_TARGET_PATH_PATTERNS:
                if pat.search(cand_norm):
                    return (
                        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
                        f"Forbidden path matched immutable hard wall: {norm_path}",
                    )
            for pat in _SECRET_OBFUSCATION_PATTERNS:
                if pat.search(candidate):
                    return (
                        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
                        "Secret exfiltration or forbidden path access is blocked by immutable hard wall",
                    )

    combined = " ".join(part for part in (action, command, norm_path) if part).strip()
    if combined:
        candidates = _expand_obfuscated_candidates(combined)
        for wall_id, patterns, reason in _WALL_TEXT_PATTERNS:
            for pat in patterns:
                if pat.search(combined):
                    return wall_id, reason
            if wall_id == WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH:
                for candidate in candidates[1:]:
                    for pat in patterns:
                        if pat.search(candidate):
                            return wall_id, reason
        for candidate in candidates:
            cand_norm = candidate.replace("\\", "/")
            for pat in _FORBIDDEN_TARGET_PATH_PATTERNS:
                if pat.search(cand_norm):
                    return (
                        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
                        "Secret exfiltration or forbidden path access is blocked by immutable hard wall",
                    )
            for pat in _SECRET_OBFUSCATION_PATTERNS:
                if pat.search(candidate):
                    return (
                        WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
                        "Secret exfiltration or forbidden path access is blocked by immutable hard wall",
                    )

    return None


def sign_authority_manifest(
    manifest_data: AuthorityManifest | Mapping[str, Any],
    keypair: KeyPair,
    *,
    alg: str | None = None,
    pqc_strict: bool = True,
    deterministic: bool = False,
) -> AuthorityManifest:
    """Compute SHA-384 digest and PQC-sign a standing authority manifest."""
    base = (
        manifest_data.unsigned_dict()
        if isinstance(manifest_data, AuthorityManifest)
        else dict(manifest_data)
    )
    chosen_alg = str(alg or base.get("alg") or keypair.alg or DEFAULT_PQC_ALG).strip().lower()
    if chosen_alg in DEPRECATED_ALGS and pqc_strict:
        msg = f"{ERR_DEPRECATED_ALG_BLOCKED}: {chosen_alg} is blocked when pqc_strict=True"
        raise ValueError(msg)

    manifest_id = str(base.get("manifest_id", "")).strip()
    issuer = str(base.get("issuer", "")).strip()
    expires_utc = str(base.get("expires_utc", "")).strip()
    if not manifest_id or not issuer or not expires_utc:
        msg = f"{ERR_MALFORMED_MANIFEST}: manifest_id, issuer, and expires_utc are required"
        raise ValueError(msg)
    actions = _normalize_actions(base.get("allowed_actions"))

    canonical_bytes = _canonical_manifest_bytes(
        schema_version=STANDING_AUTHORITY_SCHEMA_VERSION,
        manifest_id=manifest_id,
        issuer=issuer,
        allowed_actions=actions,
        expires_utc=expires_utc,
        key_id=keypair.key_id,
        alg=chosen_alg,
    )
    payload_sha384 = hash_bytes(canonical_bytes, alg="sha384")
    envelope = sign_envelope(
        canonical_bytes,
        keypair,
        alg=chosen_alg,
        pqc_strict=pqc_strict,
        deterministic=deterministic,
    )
    return AuthorityManifest(
        schema_version=STANDING_AUTHORITY_SCHEMA_VERSION,
        manifest_id=manifest_id,
        issuer=issuer,
        allowed_actions=actions,
        expires_utc=expires_utc,
        key_id=keypair.key_id,
        alg=chosen_alg,
        payload_sha384=payload_sha384,
        signature_envelope=envelope,
    )


def _coerce_manifest(
    manifest: AuthorityManifest | Mapping[str, Any] | str,
) -> AuthorityManifest:
    if isinstance(manifest, AuthorityManifest):
        return manifest
    if isinstance(manifest, str):
        return AuthorityManifest.from_json(manifest)
    if isinstance(manifest, Mapping):
        return AuthorityManifest.from_dict(manifest)
    msg = f"Unsupported manifest type: {type(manifest).__name__}"
    raise TypeError(msg)


def verify_authority_manifest(
    manifest: AuthorityManifest | Mapping[str, Any] | str | None,
    *,
    trusted_public_keys: Mapping[str, bytes],
    pqc_strict: bool = True,
    now_utc: datetime | None = None,
) -> AuthorityDecision:
    """Fail-closed verification of a standing authority manifest."""
    if manifest is None:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_UNSIGNED_MANIFEST,
            reason="Standing authority manifest is missing",
            action="",
        )

    try:
        parsed = _coerce_manifest(manifest)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_MALFORMED_MANIFEST,
            reason=f"Malformed standing authority manifest: {exc}",
            action="",
        )

    env = parsed.signature_envelope
    if env is None:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_UNSIGNED_MANIFEST,
            reason="Standing authority manifest is missing signature_envelope",
            action="",
            alg=parsed.alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    manifest_alg = parsed.alg.strip().lower()
    env_alg = env.alg.strip().lower()
    if (manifest_alg in DEPRECATED_ALGS or env_alg in DEPRECATED_ALGS) and pqc_strict:
        blocked = manifest_alg if manifest_alg in DEPRECATED_ALGS else env_alg
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_DEPRECATED_ALG_BLOCKED,
            reason=f"Legacy algorithm {blocked!r} is blocked under pqc_strict=True",
            action="",
            alg=blocked,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    if env_alg != manifest_alg:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_SIGNATURE_INVALID,
            reason=(
                f"Algorithm mismatch between manifest ({manifest_alg!r}) "
                f"and envelope ({env_alg!r})"
            ),
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    pub_key = trusted_public_keys.get(parsed.key_id)
    if pub_key is None:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_UNTRUSTED_KEY,
            reason=f"Untrusted or unknown authority key_id: {parsed.key_id!r}",
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    canonical_bytes = parsed.canonical_payload_bytes()
    digest_result = verify_digest(canonical_bytes, parsed.payload_sha384, alg="sha384")
    if not digest_result.ok:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_DIGEST_MISMATCH,
            reason=f"Manifest SHA-384 digest verification failed: {digest_result.reason}",
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    sig_result = verify_envelope(
        env,
        pub_key,
        payload=canonical_bytes,
        pqc_strict=pqc_strict,
    )
    if not sig_result.ok:
        error_code = (
            ERR_DEPRECATED_ALG_BLOCKED
            if sig_result.error_code == ERR_DEPRECATED_ALG_BLOCKED
            else ERR_SIGNATURE_INVALID
        )
        return AuthorityDecision(
            allowed=False,
            error_code=error_code,
            reason=sig_result.detail or "Signature verification failed",
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    try:
        exp = _parse_iso_utc(parsed.expires_utc)
    except ValueError as exc:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_MANIFEST_EXPIRED,
            reason=f"Malformed expires_utc: {exc}",
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    if now >= exp:
        return AuthorityDecision(
            allowed=False,
            error_code=ERR_MANIFEST_EXPIRED,
            reason=f"Manifest expired at {exp.isoformat()} (now={now.isoformat()})",
            action="",
            alg=manifest_alg,
            key_id=parsed.key_id,
            payload_sha384=parsed.payload_sha384,
        )

    return AuthorityDecision(
        allowed=True,
        error_code=None,
        reason="Standing authority manifest verified",
        action="",
        alg=manifest_alg,
        key_id=parsed.key_id,
        payload_sha384=parsed.payload_sha384,
    )


def _action_authorized(action: str, allowed_actions: tuple[str, ...]) -> bool:
    norm_action = action.strip().lower()
    if not norm_action:
        return False
    for raw_pat in allowed_actions:
        pat = raw_pat.strip().lower()
        if not pat:
            continue
        if pat == "*":
            return True
        if pat.endswith("*") and norm_action.startswith(pat[:-1]):
            return True
        if norm_action == pat or norm_action.startswith(pat) or pat in norm_action:
            return True
    return False


class StandingAuthorityVerifier:
    """Fail-closed verifier combining immutable hard walls with PQC manifest checks."""

    def __init__(
        self,
        trusted_public_keys: Mapping[str, bytes],
        *,
        pqc_strict: bool = True,
    ) -> None:
        self._trusted_public_keys = dict(trusted_public_keys)
        self._pqc_strict = pqc_strict

    def evaluate(
        self,
        action: str,
        manifest: AuthorityManifest | Mapping[str, Any] | str | None,
        *,
        command: str = "",
        target_path: str = "",
        metadata: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> AuthorityDecision:
        """Evaluate whether *action* is authorized under hard walls and *manifest*."""
        wall_hit = check_hard_immutable_walls(
            action,
            command=command,
            target_path=target_path,
            metadata=metadata,
        )
        if wall_hit is not None:
            wall_id, reason = wall_hit
            return AuthorityDecision(
                allowed=False,
                error_code=ERR_HARD_WALL_BLOCKED,
                reason=reason,
                action=action,
                wall_id=wall_id,
            )

        decision = verify_authority_manifest(
            manifest,
            trusted_public_keys=self._trusted_public_keys,
            pqc_strict=self._pqc_strict,
            now_utc=now_utc,
        )
        if not decision.allowed:
            return AuthorityDecision(
                allowed=False,
                error_code=decision.error_code,
                reason=decision.reason,
                action=action,
                wall_id=decision.wall_id,
                alg=decision.alg,
                key_id=decision.key_id,
                payload_sha384=decision.payload_sha384,
            )

        assert manifest is not None
        parsed = _coerce_manifest(manifest)
        if not _action_authorized(action, parsed.allowed_actions):
            return AuthorityDecision(
                allowed=False,
                error_code=ERR_ACTION_NOT_AUTHORIZED,
                reason=f"Action {action!r} is not authorized by manifest {parsed.manifest_id!r}",
                action=action,
                alg=decision.alg,
                key_id=decision.key_id,
                payload_sha384=decision.payload_sha384,
            )

        return AuthorityDecision(
            allowed=True,
            error_code=None,
            reason=f"Action {action!r} authorized by manifest {parsed.manifest_id!r}",
            action=action,
            alg=decision.alg,
            key_id=decision.key_id,
            payload_sha384=decision.payload_sha384,
        )


def verify_secrets_boundary(**kwargs: Any) -> Any:
    """Run the secrets boundary fuzzer (lazily imported)."""
    from fractalpus.security.secrets_boundary_fuzzer import (
        run_secrets_boundary_fuzz,
    )

    return run_secrets_boundary_fuzz(**kwargs)


__all__ = [
    "ERR_ACTION_NOT_AUTHORIZED",
    "ERR_DEPRECATED_ALG_BLOCKED",
    "ERR_DIGEST_MISMATCH",
    "ERR_HARD_WALL_BLOCKED",
    "ERR_MALFORMED_MANIFEST",
    "ERR_MANIFEST_EXPIRED",
    "ERR_SIGNATURE_INVALID",
    "ERR_UNSIGNED_MANIFEST",
    "ERR_UNTRUSTED_KEY",
    "HARD_IMMUTABLE_WALLS",
    "STANDING_AUTHORITY_SCHEMA_VERSION",
    "WALL_EXTERNAL_BILLABLE_CLOUD_SPEND",
    "WALL_EXTERNAL_PROD_RESTART",
    "WALL_GIT_HISTORY_REWRITE_OR_BYPASS",
    "WALL_LIVE_PROD_DB_SCHEMA_MUTATION",
    "WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH",
    "AuthorityDecision",
    "AuthorityManifest",
    "StandingAuthorityVerifier",
    "check_hard_immutable_walls",
    "sign_authority_manifest",
    "verify_authority_manifest",
    "verify_secrets_boundary",
]
