# wiring-exempt: reason=Disjoint ASI-F1 federation sync organ (#5611); zero-collision lane wired by ASI-F3 (#5613) cross-repo proof runner expiry=2027-06-30
"""Signed zero-secret cross-repo SmartScripts v2 federation sync.

Provides deterministic export, repo-root path normalization, fail-closed
zero-secret enforcement, HMAC-SHA256 provenance signing/verification,
path-traversal containment, and semver/local-override-preserving import
for SmartScript v2 packs synced across repositories.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    ERR_MALFORMED_ENVELOPE,
    KeyPair,
    SignatureEnvelopeV2,
    VerificationResult,
    sign_envelope,
    verify_envelope,
)
from fractalpus.smartscripts.cross_project_compounding import (
    DEFAULT_STORE_RELPATH,
    REDACTED_PATH_PLACEHOLDER,
    REDACTED_SECRET_PLACEHOLDER,
    REPO_ROOT_PLACEHOLDER,
    SMARTSCRIPT_V2_SCHEMA,
    canonical_json_bytes,
    compute_sha256_digest,
    detect_unsanitized_leaks,
    load_graduated_packs,
    sanitize_pack_payload,
)

FEDERATION_BUNDLE_SCHEMA = "smartscript.v2.federation.bundle.v1"
PACK_ENVELOPE_V2_SCHEMA = "pack_envelope.v2"
SIGNATURE_ALG_SLH_DSA_SHAKE_256F = DEFAULT_PQC_ALG
SIGNATURE_ALG_HMAC_SHA256 = "hmac-sha256"
DEFAULT_KEY_ID = "default"
FEDERATION_META_KEY = "_federation"

_SAFE_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_REPO_ROOT_REF_RE = re.compile(re.escape(REPO_ROOT_PLACEHOLDER) + r"([^\s\"'<>|*?`]+)?")
_SEMVER_RE = re.compile(
    r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


class FederationError(Exception):
    """Base exception for SmartScripts v2 federation sync errors."""


class FederationIntegrityError(FederationError):
    """Raised when a federation bundle fails integrity, signature, or path checks."""


class FederationLeakError(FederationError):
    """Raised when a pack or bundle contains unsanitized secrets or private paths."""


class FederationConsentError(FederationError, PermissionError):
    """Raised when outbound SmartScript federation lacks valid verbatim human consent."""


_CONSENT_PHRASE_TEMPLATE = "I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
_FORBIDDEN_BYPASS_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_AUTO_APPROVE_SHARE",
    "FRACTALPUS_SKIP_CONSENT",
    "SMARTSCRIPT_SHARE_BYPASS",
    "SMARTSCRIPT_AUTO_PUBLISH",
)
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _fallback_require_verbatim_smartscript_share_consent(
    *,
    consent_receipt: Mapping[str, Any] | None,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Fail-closed fallback verifier matching SL-1 (#5944) consent contract."""
    if yes or force or auto_approve:
        raise FederationConsentError(
            "Outbound SmartScript sharing forbids bypass flags (--yes/--force/--auto-approve)."
        )
    for env_name in _FORBIDDEN_BYPASS_ENV_VARS:
        if os.environ.get(env_name, "").strip().lower() in _TRUTHY_ENV_VALUES:
            raise FederationConsentError(
                f"Outbound SmartScript sharing forbids bypass env var: {env_name}"
            )
    if not isinstance(consent_receipt, Mapping) or not consent_receipt:
        raise FederationConsentError(
            "Outbound SmartScript sharing is default-OFF and requires a verbatim human consent receipt."
        )
    for bypass_key in ("yes", "force", "auto_approve", "bypass", "skip_consent", "no_consent"):
        if consent_receipt.get(bypass_key):
            raise FederationConsentError(
                f"Outbound SmartScript consent receipt forbids bypass field: {bypass_key}"
            )
    raw_expiry = consent_receipt.get("expires_utc") or consent_receipt.get("expires_at")
    if raw_expiry is not None:
        if not isinstance(raw_expiry, str) or not raw_expiry.strip():
            raise FederationConsentError("Outbound SmartScript consent receipt has invalid expiry.")
        try:
            expiry_dt = datetime.fromisoformat(raw_expiry.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise FederationConsentError(
                "Outbound SmartScript consent receipt has malformed expiry timestamp."
            ) from exc
        if expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=timezone.utc)
        if expiry_dt <= datetime.now(timezone.utc):
            raise FederationConsentError("Outbound SmartScript consent receipt has expired.")
    src = str(source_repo_name or "").strip()
    if not src:
        raise FederationConsentError("Missing required source_repo_name for outbound SmartScript sharing.")
    tgt = str(target_repo or "").strip()
    if not tgt:
        raise FederationConsentError("Missing required target_repo for outbound SmartScript sharing.")

    receipt_src = str(consent_receipt.get("source_repo_name") or "").strip()
    if receipt_src != src:
        raise FederationConsentError(
            f"Consent receipt source_repo_name mismatch: expected {src!r}, got {receipt_src!r}."
        )
    receipt_tgt = str(consent_receipt.get("target_repo") or "").strip()
    if receipt_tgt != tgt:
        raise FederationConsentError(
            f"Consent receipt target_repo mismatch: expected {tgt!r}, got {receipt_tgt!r}."
        )
    if consent_receipt.get("preview_shown") is not True:
        raise FederationConsentError(
            "Outbound SmartScript sharing requires preview_shown=True prior to consent."
        )
    if consent_receipt.get("bucket_a_redacted") is not True:
        raise FederationConsentError(
            "Outbound SmartScript sharing requires bucket_a_redacted=True."
        )
    expected_sha = str(pack_sha256 or "").strip().lower()
    receipt_sha = str(consent_receipt.get("pack_sha256") or "").strip().lower()
    if not expected_sha or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise FederationConsentError("Invalid or missing expected pack_sha256 hex digest.")
    if not receipt_sha or not hmac.compare_digest(receipt_sha, expected_sha):
        raise FederationConsentError(
            f"Consent receipt pack_sha256 mismatch: expected {expected_sha!r}, got {receipt_sha!r}."
        )
    expected_phrase = _CONSENT_PHRASE_TEMPLATE.format(source_repo_name=src, target_repo=tgt)
    typed_phrase = str(
        consent_receipt.get("typed_phrase")
        or consent_receipt.get("consent_phrase")
        or ""
    ).strip()
    if typed_phrase != expected_phrase:
        raise FederationConsentError(
            f"Outbound SmartScript sharing requires exact verbatim phrase: {expected_phrase!r}"
        )
    if payload is not None:
        leaks = _detect_federation_leaks(payload)
        if leaks:
            raise FederationLeakError(
                "Outbound SmartScript payload failed Bucket-A redaction check: " + "; ".join(leaks)
            )
    return {
        "ok": True,
        "source_repo_name": src,
        "target_repo": tgt,
        "pack_sha256": expected_sha,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": expected_phrase,
    }


def _verify_outbound_share_consent(
    *,
    consent_receipt: Mapping[str, Any] | None,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Delegate to SL-1 (#5944) consent gate when present, else fail-closed fallback."""
    if yes or force or auto_approve:
        raise FederationConsentError(
            "Outbound SmartScript sharing forbids bypass flags (--yes/--force/--auto-approve)."
        )
    try:
        from fractalpus.security.smartscript_share_consent import (
            require_verbatim_smartscript_share_consent,
        )
    except ImportError:
        return _fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
            payload=payload,
            yes=yes,
            force=force,
            auto_approve=auto_approve,
        )
    try:
        result = require_verbatim_smartscript_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
            payload=payload,
        )
    except FederationError:
        raise
    except Exception as exc:
        raise FederationConsentError(str(exc)) from exc
    return dict(result) if isinstance(result, Mapping) else {"ok": True}


@dataclass(frozen=True, slots=True)
class PackEnvelopeV2:
    """FIPS 205 PackEnvelopeV2 wrapper around :class:`SignatureEnvelopeV2`."""

    envelope: SignatureEnvelopeV2
    schema_version: str = PACK_ENVELOPE_V2_SCHEMA

    @property
    def signature_alg(self) -> str:
        return self.envelope.alg

    @property
    def alg(self) -> str:
        return self.envelope.alg

    @property
    def key_id(self) -> str:
        return self.envelope.key_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "signature_alg": self.envelope.alg,
            "key_id": self.envelope.key_id,
            "envelope": self.envelope.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackEnvelopeV2:
        if not isinstance(data, Mapping):
            msg = "PackEnvelopeV2 must be a mapping"
            raise TypeError(msg)
        raw_schema = data.get("schema_version")
        if raw_schema != PACK_ENVELOPE_V2_SCHEMA:
            msg = f"Unsupported PackEnvelopeV2 schema_version: {raw_schema!r}"
            raise ValueError(msg)
        raw_env = data.get("envelope")
        if not isinstance(raw_env, Mapping):
            msg = "Missing or invalid 'envelope' mapping in PackEnvelopeV2"
            raise TypeError(msg)
        env = SignatureEnvelopeV2.from_dict(dict(raw_env))
        raw_alg = data.get("signature_alg")
        if raw_alg is not None and (
            not isinstance(raw_alg, str) or raw_alg.strip().lower() != env.alg
        ):
            msg = f"PackEnvelopeV2 signature_alg mismatch: {raw_alg!r} != {env.alg!r}"
            raise ValueError(msg)
        raw_key_id = data.get("key_id")
        if raw_key_id is not None and (
            not isinstance(raw_key_id, str) or raw_key_id != env.key_id
        ):
            msg = f"PackEnvelopeV2 key_id mismatch: {raw_key_id!r} != {env.key_id!r}"
            raise ValueError(msg)
        return cls(envelope=env, schema_version=PACK_ENVELOPE_V2_SCHEMA)


def sign_pack_envelope_v2(
    payload: bytes | str,
    keypair: KeyPair,
    *,
    alg: str = DEFAULT_PQC_ALG,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Sign ``payload`` with FIPS 205 PQC and return a ``PackEnvelopeV2`` dict."""
    env = sign_envelope(payload, keypair, alg=alg, deterministic=deterministic)
    return PackEnvelopeV2(envelope=env).to_dict()


def verify_pack_envelope_v2(
    envelope_dict: Mapping[str, Any] | PackEnvelopeV2,
    public_key: bytes,
    *,
    payload: bytes | str | None = None,
    pqc_strict: bool = True,
) -> VerificationResult:
    """Verify a ``PackEnvelopeV2`` dict or instance (fail-closed)."""
    if isinstance(envelope_dict, PackEnvelopeV2):
        pack_env = envelope_dict
    else:
        try:
            pack_env = PackEnvelopeV2.from_dict(envelope_dict)
        except (TypeError, ValueError) as exc:
            alg = (
                str(envelope_dict.get("signature_alg") or "unknown")
                if isinstance(envelope_dict, Mapping)
                else "unknown"
            )
            return VerificationResult(
                ok=False,
                alg=alg,
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
            )
    return verify_envelope(
        pack_env.envelope,
        public_key,
        payload=payload,
        pqc_strict=pqc_strict,
    )


@dataclass
class FederationBundle:
    """Signed or SHA-256-sealed SmartScripts v2 federation bundle."""

    schema_version: str
    source_repo_id: str
    exported_utc: str
    pack_count: int
    packs: list[dict[str, Any]]
    bundle_sha256: str
    signature: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "source_repo_id": self.source_repo_id,
            "exported_utc": self.exported_utc,
            "pack_count": self.pack_count,
            "packs": self.packs,
            "bundle_sha256": self.bundle_sha256,
        }
        if self.signature is not None:
            payload["signature"] = dict(self.signature)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FederationBundle:
        sig = data.get("signature")
        raw_count = data.get("pack_count")
        pack_count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 0
        return cls(
            schema_version=str(data.get("schema_version") or ""),
            source_repo_id=str(data.get("source_repo_id") or ""),
            exported_utc=str(data.get("exported_utc") or ""),
            pack_count=pack_count,
            packs=[dict(item) for item in data.get("packs", []) if isinstance(item, Mapping)],
            bundle_sha256=str(data.get("bundle_sha256") or ""),
            signature=dict(sig) if isinstance(sig, Mapping) else None,
        )


@dataclass
class FederationExportReceipt:
    """Structured receipt returned by :func:`export_federation_bundle`."""

    ok: bool
    schema_version: str
    source_repo_id: str
    bundle_sha256: str
    signed: bool
    signature_alg: str | None
    key_id: str | None
    exported_count: int
    exported_pack_ids: list[str]
    rejected_count: int
    rejected_packs: list[dict[str, Any]]
    sanitized_count: int
    secrets_redacted: int
    paths_normalized: int
    output_path: str | None
    exported_utc: str
    bundle: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_bundle: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if not include_bundle:
            data.pop("bundle", None)
        return data


@dataclass
class FederationVerificationReceipt:
    """Structured receipt returned by :func:`verify_federation_bundle`."""

    ok: bool
    schema_version: str
    bundle_sha256: str
    verified_pack_ids: list[str]
    pack_count: int
    signed: bool
    signature_alg: str | None
    key_id: str | None
    source_repo_id: str
    errors: list[str] = field(default_factory=list)
    leaks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FederationImportReceipt:
    """Structured receipt returned by :func:`import_federation_bundle`."""

    verified: bool
    ok: bool
    dest_repo: str
    store_dir: str
    bundle_sha256: str
    source_repo_id: str
    activated_count: int
    imported_count: int
    upgraded_count: int
    skipped_duplicate_count: int
    skipped_older_count: int
    preserved_override_count: int
    entries: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_store_dir(repo: Path | str, store_dir: Path | str | None = None) -> Path:
    if store_dir is not None:
        return Path(store_dir)
    return Path(repo) / DEFAULT_STORE_RELPATH


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _extract_skill_id(pack: Mapping[str, Any], fallback: str | None = None) -> str:
    for key in ("skill_id", "pack_id", "id", "name"):
        value = pack.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if fallback and fallback.strip():
        return fallback.strip()
    raise FederationIntegrityError("SmartScript v2 pack is missing skill_id/pack_id")


def _extract_pack_id(pack: Mapping[str, Any], fallback: str | None = None) -> str:
    for key in ("pack_id", "skill_id", "id", "name"):
        value = pack.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if fallback and fallback.strip():
        return fallback.strip()
    raise FederationIntegrityError("SmartScript v2 pack is missing pack_id/skill_id")


def _extract_version(pack: Mapping[str, Any]) -> str:
    value = pack.get("version")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "0.0.0"


def _strip_federation_meta(pack: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in pack.items() if k != FEDERATION_META_KEY}


def _parse_version_key(version: str) -> tuple[int, int, int, int, str]:
    match = _SEMVER_RE.match(version.strip())
    if not match:
        return (0, 0, 0, 0, version.strip())
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    prerelease = match.group(4)
    is_release = 1 if prerelease is None else 0
    return (major, minor, patch, is_release, prerelease or "")


def _build_repo_root_variants(repo_root: Path | str | None) -> list[str]:
    if repo_root is None:
        return []
    raw = str(repo_root).strip()
    if not raw:
        return []
    candidates = [raw, raw.replace("\\", "/"), raw.replace("/", "\\")]
    try:
        resolved = str(Path(repo_root).resolve())
        candidates.extend([resolved, resolved.replace("\\", "/"), resolved.replace("/", "\\")])
    except OSError:
        pass
    seen: set[str] = set()
    variants: list[str] = []
    for candidate in candidates:
        trimmed = candidate.rstrip("/\\")
        if trimmed and trimmed not in seen:
            seen.add(trimmed)
            variants.append(trimmed)
    variants.sort(key=len, reverse=True)
    return variants


def _normalize_repo_root_separators(value: Any) -> Any:
    if isinstance(value, str):
        if REPO_ROOT_PLACEHOLDER not in value:
            return value

        def _fix_sep(match: re.Match[str]) -> str:
            suffix = match.group(1) or ""
            if not suffix:
                return REPO_ROOT_PLACEHOLDER
            return REPO_ROOT_PLACEHOLDER + suffix.replace("\\", "/")

        return _REPO_ROOT_REF_RE.sub(_fix_sep, value)
    if isinstance(value, Mapping):
        return {str(k): _normalize_repo_root_separators(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_repo_root_separators(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_repo_root_separators(item) for item in value]
    return value


def _normalize_repo_paths_only(
    value: Any,
    repo_variants: Sequence[str],
    counters: dict[str, int],
) -> Any:
    if isinstance(value, str):
        result = value
        for variant in repo_variants:
            if variant in result:
                counters["paths_normalized"] += result.count(variant)
                result = result.replace(variant, REPO_ROOT_PLACEHOLDER)
        return _normalize_repo_root_separators(result)
    if isinstance(value, Mapping):
        return {str(k): _normalize_repo_paths_only(v, repo_variants, counters) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_repo_paths_only(item, repo_variants, counters) for item in value]
    if isinstance(value, tuple):
        return [_normalize_repo_paths_only(item, repo_variants, counters) for item in value]
    return value


def _has_traversal_segment(value: str) -> bool:
    parts = re.split(r"[\\/]+", value)
    return any(part == ".." for part in parts)


def _scan_path_traversal(value: Any, path: str, issues: list[str]) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            issues.append(f"null_byte:{path}")
        if _has_traversal_segment(value):
            issues.append(f"path_traversal:{path}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            sk = str(k)
            _scan_path_traversal(v, f"{path}.{sk}" if path else sk, issues)
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_path_traversal(item, f"{path}[{idx}]", issues)


def _validate_safe_pack_id(pack_id: str) -> list[str]:
    issues: list[str] = []
    if not pack_id or not pack_id.strip():
        issues.append("invalid_pack_id:empty")
        return issues
    if "\x00" in pack_id:
        issues.append(f"invalid_pack_id:null_byte:{pack_id!r}")
    if _has_traversal_segment(pack_id):
        issues.append(f"invalid_pack_id:path_traversal:{pack_id!r}")
    if "/" in pack_id or "\\" in pack_id:
        issues.append(f"invalid_pack_id:separator:{pack_id!r}")
    if _WINDOWS_DRIVE_RE.match(pack_id):
        issues.append(f"invalid_pack_id:drive_letter:{pack_id!r}")
    if not _SAFE_PACK_ID_RE.match(pack_id):
        issues.append(f"invalid_pack_id:unsafe_chars:{pack_id!r}")
    return issues


def _validate_safe_relative_path(rel_path: str) -> list[str]:
    issues: list[str] = []
    if not rel_path or not rel_path.strip():
        issues.append("invalid_relative_path:empty")
        return issues
    if "\x00" in rel_path:
        issues.append(f"invalid_relative_path:null_byte:{rel_path!r}")
    if rel_path.startswith(("/", "\\")):
        issues.append(f"invalid_relative_path:absolute:{rel_path!r}")
    if _WINDOWS_DRIVE_RE.match(rel_path):
        issues.append(f"invalid_relative_path:drive_letter:{rel_path!r}")
    if _has_traversal_segment(rel_path):
        issues.append(f"invalid_relative_path:path_traversal:{rel_path!r}")
    return issues


def _detect_federation_leaks(payload: Any) -> list[str]:
    leaks = list(detect_unsanitized_leaks(payload))
    _scan_path_traversal(payload, "$", leaks)
    return leaks


def _strip_pqc_sig_b64_for_leak_scan(data: Mapping[str, Any]) -> dict[str, Any]:
    """Exclude ``signature.envelope.signature_b64`` from secret regex scans.

    FIPS 205 SLH-DSA base64 signatures are large pseudorandom blobs that
    routinely contain substrings matching secret-prefix regexes. All other
    bundle and envelope fields remain fully scanned.
    """
    sig = data.get("signature")
    if not isinstance(sig, Mapping) or sig.get("schema_version") != PACK_ENVELOPE_V2_SCHEMA:
        return dict(data)
    env = sig.get("envelope")
    if not isinstance(env, Mapping) or "signature_b64" not in env:
        return dict(data)
    scrubbed_env = {k: v for k, v in env.items() if k != "signature_b64"}
    scrubbed_sig = dict(sig)
    scrubbed_sig["envelope"] = scrubbed_env
    scrubbed = dict(data)
    scrubbed["signature"] = scrubbed_sig
    return scrubbed


def _materialize_repo_paths(value: Any, dest_root_resolved: Path) -> Any:
    if isinstance(value, str):
        if REPO_ROOT_PLACEHOLDER not in value:
            return value
        # Verify every <REPO_ROOT> reference stays contained inside dest_root_resolved.
        def _replace(match: re.Match[str]) -> str:
            suffix = match.group(1) or ""
            if not suffix:
                return str(dest_root_resolved)
            cleaned_suffix = suffix.lstrip("/\\")
            if _has_traversal_segment(cleaned_suffix):
                raise FederationIntegrityError(
                    f"path_traversal_in_repo_root_ref:{match.group(0)!r}"
                )
            parts = [part for part in cleaned_suffix.replace("\\", "/").split("/") if part]
            candidate = (
                dest_root_resolved.joinpath(*parts) if parts else dest_root_resolved
            ).resolve()
            if not candidate.is_relative_to(dest_root_resolved):
                raise FederationIntegrityError(
                    f"path_escape_outside_dest_repo:{match.group(0)!r}"
                )
            return str(candidate)

        return _REPO_ROOT_REF_RE.sub(_replace, value)
    if isinstance(value, Mapping):
        return {str(k): _materialize_repo_paths(v, dest_root_resolved) for k, v in value.items()}
    if isinstance(value, list):
        return [_materialize_repo_paths(item, dest_root_resolved) for item in value]
    if isinstance(value, tuple):
        return [_materialize_repo_paths(item, dest_root_resolved) for item in value]
    return value


def _compute_bundle_payload_sha256(bundle: Mapping[str, Any]) -> str:
    canonical_body = {
        "schema_version": bundle.get("schema_version"),
        "source_repo_id": bundle.get("source_repo_id"),
        "exported_utc": bundle.get("exported_utc"),
        "pack_count": bundle.get("pack_count"),
        "packs": bundle.get("packs", []),
    }
    return compute_sha256_digest(canonical_body)


def _compute_hmac_hex(message: str, signing_key: str | bytes) -> str:
    key_bytes = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    return hmac.new(key_bytes, message.encode("utf-8"), hashlib.sha256).hexdigest()


def _resolve_verification_key(
    *,
    key_id: str | None,
    signing_key: str | bytes | None,
    keyring: Mapping[str, str | bytes] | None,
) -> str | bytes | None:
    if keyring is not None and key_id is not None and key_id in keyring:
        return keyring[key_id]
    if signing_key is not None:
        return signing_key
    if keyring is not None and key_id is None and len(keyring) == 1:
        return next(iter(keyring.values()))
    return None


def _resolve_pqc_public_key(
    *,
    key_id: str | None,
    public_key: bytes | None,
    pqc_keyring: Mapping[str, bytes] | None,
) -> bytes | None:
    if pqc_keyring is not None and key_id is not None and key_id in pqc_keyring:
        return pqc_keyring[key_id]
    if public_key is not None:
        return public_key
    if pqc_keyring is not None and key_id is None and len(pqc_keyring) == 1:
        return next(iter(pqc_keyring.values()))
    return None


def sanitize_federation_pack(
    pack: Mapping[str, Any],
    source_repo: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Sanitize a SmartScript v2 pack via prior-art helper and re-verify zero leaks.

    Returns ``(sanitized_pack, counters)``. Raises :class:`FederationLeakError` if
    any unredacted secret, private path, or traversal segment remains.
    """
    stripped = _strip_federation_meta(pack)
    sanitized, counters = sanitize_pack_payload(stripped, repo_root=source_repo)
    sanitized = _normalize_repo_root_separators(sanitized)
    leaks = _detect_federation_leaks(sanitized)
    if leaks:
        raise FederationLeakError(
            "Sanitized pack still contains unsafe content: " + "; ".join(leaks)
        )
    return sanitized, counters


def _load_pack_from_file(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FederationIntegrityError(f"Failed to read pack file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise FederationIntegrityError(f"Pack file {path} must contain a JSON object")
    if "pack_id" not in raw and "skill_id" not in raw:
        raw["pack_id"] = path.parent.name if path.name == "manifest.json" else path.stem
    return raw


def _collect_source_packs(
    source_repo: Path,
    *,
    store_dir: Path | str | None = None,
    pack_paths: Sequence[Path | str] | None = None,
    include_ungraduated: bool = False,
) -> list[dict[str, Any]]:
    if pack_paths is not None:
        loaded: list[dict[str, Any]] = []
        for raw_path in pack_paths:
            path = Path(raw_path)
            if path.is_file():
                loaded.append(_load_pack_from_file(path))
            elif path.is_dir():
                manifest = path / "manifest.json"
                if manifest.is_file():
                    loaded.append(_load_pack_from_file(manifest))
                else:
                    for entry in sorted(path.iterdir(), key=lambda p: p.name):
                        if entry.is_file() and entry.suffix == ".json":
                            loaded.append(_load_pack_from_file(entry))
                        elif entry.is_dir() and (entry / "manifest.json").is_file():
                            loaded.append(_load_pack_from_file(entry / "manifest.json"))
            else:
                raise FederationIntegrityError(f"Pack path does not exist: {path}")
        return loaded

    return load_graduated_packs(
        source_repo,
        store_dir=store_dir,
        include_ungraduated=include_ungraduated,
    )


def export_federation_bundle(
    source_repo: Path | str,
    output_path: Path | str | None = None,
    *,
    store_dir: Path | str | None = None,
    pack_paths: Sequence[Path | str] | None = None,
    source_repo_id: str | None = None,
    target_repo: str | None = None,
    consent_receipt: Mapping[str, Any] | None = None,
    keypair: KeyPair | None = None,
    signature_alg: str | None = None,
    signing_key: str | bytes | None = None,
    key_id: str | None = None,
    strict_zero_secret: bool = True,
    sanitize_before_export: bool = False,
    include_ungraduated: bool = False,
    exported_utc: str | None = None,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> FederationExportReceipt:
    """Export verified, zero-secret SmartScript v2 packs into a signed federation bundle.

    P0 Security Contract (#5945): default-OFF fail-closed. Requires a valid verbatim
    human consent receipt matching ``source_repo_name``, ``target_repo``,
    ``pack_sha256`` (``bundle_sha256``), ``preview_shown=True``, and
    ``bucket_a_redacted=True``. Bypass flags (``yes``/``force``/``auto_approve``)
    are unconditionally rejected.
    """
    if yes or force or auto_approve:
        raise FederationConsentError(
            "Outbound SmartScript federation forbids bypass flags (--yes/--force/--auto-approve)."
        )
    source_root = Path(source_repo)
    repo_variants = _build_repo_root_variants(source_root)
    if source_repo_id is not None and (not isinstance(source_repo_id, str) or not source_repo_id.strip()):
        raise FederationIntegrityError("source_repo_id must be a non-empty string")
    logical_repo_id = (source_repo_id or source_root.name or "source-repo").strip()
    if not logical_repo_id:
        raise FederationIntegrityError("source_repo_id must be a non-empty string")
    id_leaks = _detect_federation_leaks(logical_repo_id)
    if id_leaks:
        raise FederationLeakError(
            f"source_repo_id contains unsafe content: {'; '.join(id_leaks)}"
        )

    raw_packs = _collect_source_packs(
        source_root,
        store_dir=store_dir,
        pack_paths=pack_paths,
        include_ungraduated=include_ungraduated,
    )

    exported_entries: list[dict[str, Any]] = []
    rejected_packs: list[dict[str, Any]] = []
    total_secrets_redacted = 0
    total_paths_normalized = 0
    sanitized_count = 0

    for raw_pack in raw_packs:
        pack_obj = _strip_federation_meta(raw_pack)
        try:
            pack_id = _extract_pack_id(pack_obj)
            skill_id = _extract_skill_id(pack_obj, fallback=pack_id)
        except FederationIntegrityError as exc:
            rejected_packs.append({"pack_id": "<unknown>", "reasons": [str(exc)]})
            continue

        version = _extract_version(pack_obj)
        id_issues = _validate_safe_pack_id(pack_id)
        if id_issues:
            rejected_packs.append({"pack_id": pack_id, "reasons": id_issues})
            continue

        if sanitize_before_export:
            try:
                normalized_pack, counters = sanitize_federation_pack(pack_obj, source_repo=source_root)
            except FederationLeakError as exc:
                rejected_packs.append({"pack_id": pack_id, "reasons": [str(exc)]})
                continue
            sanitized_count += 1
            total_secrets_redacted += counters["secrets_redacted"]
            total_paths_normalized += counters["paths_normalized"]
        else:
            counters = {"paths_normalized": 0}
            normalized_pack = _normalize_repo_paths_only(pack_obj, repo_variants, counters)
            total_paths_normalized += counters["paths_normalized"]
            if strict_zero_secret:
                leaks = _detect_federation_leaks(normalized_pack)
                if leaks:
                    rejected_packs.append({"pack_id": pack_id, "reasons": leaks})
                    continue

        normalized_pack.setdefault("schema_version", SMARTSCRIPT_V2_SCHEMA)
        normalized_pack.setdefault("pack_id", pack_id)
        normalized_pack.setdefault("skill_id", skill_id)
        normalized_pack.setdefault("version", version)

        relative_path = f"{pack_id}.json"
        pack_sha256 = compute_sha256_digest(normalized_pack)
        exported_entries.append(
            {
                "pack_id": pack_id,
                "skill_id": skill_id,
                "version": version,
                "relative_path": relative_path,
                "pack_sha256": pack_sha256,
                "pack": normalized_pack,
            }
        )

    exported_entries.sort(
        key=lambda item: (item["skill_id"], item["version"], item["pack_id"])
    )

    timestamp = exported_utc or _utc_now_iso()
    bundle_dict: dict[str, Any] = {
        "schema_version": FEDERATION_BUNDLE_SCHEMA,
        "source_repo_id": logical_repo_id,
        "exported_utc": timestamp,
        "pack_count": len(exported_entries),
        "packs": exported_entries,
    }
    bundle_sha256 = _compute_bundle_payload_sha256(bundle_dict)
    bundle_dict["bundle_sha256"] = bundle_sha256

    signed = False
    sig_alg: str | None = None
    resolved_key_id: str | None = None
    if keypair is not None:
        requested_alg = (signature_alg or keypair.alg or DEFAULT_PQC_ALG).strip().lower()
        env = sign_envelope(
            bundle_sha256.encode("utf-8"),
            keypair,
            alg=requested_alg,
            deterministic=True,
        )
        pack_env = PackEnvelopeV2(envelope=env)
        bundle_dict["signature"] = pack_env.to_dict()
        sig_alg = env.alg
        resolved_key_id = env.key_id
        signed = True
    elif signing_key is not None:
        if signature_alg is not None:
            norm_sig_alg = signature_alg.strip().lower()
            if norm_sig_alg in BUILTIN_PQC_ALGS:
                raise FederationIntegrityError(
                    f"PQC signature_alg {norm_sig_alg!r} requires a KeyPair."
                )
            if norm_sig_alg != SIGNATURE_ALG_HMAC_SHA256:
                raise FederationIntegrityError(f"Unsupported signature_alg: {signature_alg!r}")
        resolved_key_id = (key_id or DEFAULT_KEY_ID).strip()
        sig_alg = SIGNATURE_ALG_HMAC_SHA256
        bundle_dict["signature"] = {
            "signature_alg": sig_alg,
            "key_id": resolved_key_id,
            "signature_hex": _compute_hmac_hex(bundle_sha256, signing_key),
        }
        signed = True
    elif signature_alg is not None and signature_alg.strip().lower() in BUILTIN_PQC_ALGS:
        raise FederationIntegrityError(
            f"PQC signature_alg {signature_alg!r} requires a KeyPair."
        )

    scan_payload = _strip_pqc_sig_b64_for_leak_scan(bundle_dict)
    if strict_zero_secret:
        final_leaks = _detect_federation_leaks(scan_payload)
        if final_leaks:
            raise FederationLeakError(
                "Final bundle failed zero-secret check: " + "; ".join(final_leaks)
            )

    resolved_target_repo = (
        str(target_repo).strip()
        if target_repo is not None
        else str((consent_receipt or {}).get("target_repo") or "").strip()
    )
    _verify_outbound_share_consent(
        consent_receipt=consent_receipt,
        source_repo_name=logical_repo_id,
        target_repo=resolved_target_repo,
        pack_sha256=bundle_sha256,
        payload=scan_payload,
        yes=yes,
        force=force,
        auto_approve=auto_approve,
    )

    written_path: str | None = None
    if output_path is not None:
        out_path = Path(output_path)
        _atomic_write_json(out_path, bundle_dict)
        written_path = str(out_path)

    return FederationExportReceipt(
        ok=True,
        schema_version=FEDERATION_BUNDLE_SCHEMA,
        source_repo_id=logical_repo_id,
        bundle_sha256=bundle_sha256,
        signed=signed,
        signature_alg=sig_alg,
        key_id=resolved_key_id,
        exported_count=len(exported_entries),
        exported_pack_ids=[entry["pack_id"] for entry in exported_entries],
        rejected_count=len(rejected_packs),
        rejected_packs=rejected_packs,
        sanitized_count=sanitized_count,
        secrets_redacted=total_secrets_redacted,
        paths_normalized=total_paths_normalized,
        output_path=written_path,
        exported_utc=timestamp,
        bundle=bundle_dict,
    )


def _load_bundle(bundle_or_path: FederationBundle | Mapping[str, Any] | Path | str) -> dict[str, Any]:
    if isinstance(bundle_or_path, FederationBundle):
        return bundle_or_path.to_dict()
    if isinstance(bundle_or_path, Mapping):
        return dict(bundle_or_path)
    path = Path(bundle_or_path)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FederationIntegrityError(f"Failed to load federation bundle {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise FederationIntegrityError("Federation bundle must be a JSON object")
    return loaded


def verify_federation_bundle(
    bundle_or_path: FederationBundle | Mapping[str, Any] | Path | str,
    *,
    public_key: bytes | None = None,
    pqc_keyring: Mapping[str, bytes] | None = None,
    signing_key: str | bytes | None = None,
    keyring: Mapping[str, str | bytes] | None = None,
    require_signature: bool = True,
    raise_on_error: bool = False,
) -> FederationVerificationReceipt:
    """Verify schema, digests, PackEnvelopeV2 or HMAC-SHA256 signature, path safety, and zero-secret checks."""
    errors: list[str] = []
    leaks: list[str] = []
    verified_pack_ids: list[str] = []

    try:
        data = _load_bundle(bundle_or_path)
    except FederationIntegrityError as exc:
        receipt = FederationVerificationReceipt(
            ok=False,
            schema_version="",
            bundle_sha256="",
            verified_pack_ids=[],
            pack_count=0,
            signed=False,
            signature_alg=None,
            key_id=None,
            source_repo_id="",
            errors=[str(exc)],
            leaks=[],
        )
        if raise_on_error:
            raise FederationIntegrityError("; ".join(receipt.errors)) from exc
        return receipt

    raw_schema = data.get("schema_version")
    schema = raw_schema if isinstance(raw_schema, str) else ""
    raw_source_repo_id = data.get("source_repo_id")
    source_repo_id = raw_source_repo_id if isinstance(raw_source_repo_id, str) else ""
    raw_exported_utc = data.get("exported_utc")
    raw_bundle_sha = data.get("bundle_sha256")
    recorded_bundle_sha = raw_bundle_sha if isinstance(raw_bundle_sha, str) else ""
    entries = data.get("packs")

    if not isinstance(raw_schema, str) or schema != FEDERATION_BUNDLE_SCHEMA:
        errors.append(f"invalid_schema_version:{raw_schema!r}")
    if not source_repo_id.strip():
        errors.append("missing_source_repo_id")
    if not isinstance(raw_exported_utc, str) or not raw_exported_utc.strip():
        errors.append("missing_exported_utc")
    if not isinstance(raw_bundle_sha, str):
        errors.append(f"invalid_bundle_sha256:{raw_bundle_sha!r}")
    if not isinstance(entries, list):
        errors.append("invalid_packs_list")
        entries = []
    else:
        raw_count = data.get("pack_count")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int):
            errors.append(f"invalid_pack_count:{raw_count!r}")
        elif raw_count != len(entries):
            errors.append(
                f"pack_count_mismatch:recorded={raw_count},actual={len(entries)}"
            )

    try:
        expected_bundle_sha = _compute_bundle_payload_sha256(data)
    except (TypeError, ValueError) as exc:
        expected_bundle_sha = ""
        errors.append(f"unserializable_bundle_payload:{exc}")
    if expected_bundle_sha and (
        not recorded_bundle_sha or not hmac.compare_digest(recorded_bundle_sha, expected_bundle_sha)
    ):
        errors.append(
            f"bundle_sha256_mismatch:expected={expected_bundle_sha},got={recorded_bundle_sha}"
        )

    # Validate each pack entry digest, uniqueness, and safe path/id.
    seen_pack_ids: set[str] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            errors.append(f"invalid_pack_entry:{idx}")
            continue
        pack_obj = entry.get("pack")
        if not isinstance(pack_obj, Mapping):
            errors.append(f"missing_pack_payload:{idx}")
            continue

        raw_pack_id = entry.get("pack_id")
        if not isinstance(raw_pack_id, str):
            errors.append(f"invalid_pack_id:non_string:{raw_pack_id!r}:entry[{idx}]")
            pack_id = ""
            id_issues = ["invalid_pack_id:non_string"]
        else:
            pack_id = raw_pack_id
            id_issues = _validate_safe_pack_id(pack_id)
            if id_issues:
                errors.extend(f"{issue}:entry[{idx}]" for issue in id_issues)
            elif pack_id in seen_pack_ids:
                errors.append(f"duplicate_pack_id:{pack_id}:entry[{idx}]")
            else:
                seen_pack_ids.add(pack_id)

        raw_rel_path = entry.get("relative_path")
        if raw_rel_path is None:
            rel_path = f"{pack_id}.json" if pack_id else ""
            rel_issues = _validate_safe_relative_path(rel_path) if pack_id else ["invalid_relative_path:missing_pack_id"]
        elif not isinstance(raw_rel_path, str):
            rel_path = ""
            rel_issues = [f"invalid_relative_path:non_string:{raw_rel_path!r}"]
        else:
            rel_path = raw_rel_path
            rel_issues = _validate_safe_relative_path(rel_path)
        if rel_issues:
            errors.extend(f"{issue}:entry[{idx}]" for issue in rel_issues)

        raw_pack_sha = entry.get("pack_sha256")
        if not isinstance(raw_pack_sha, str):
            errors.append(
                f"invalid_pack_sha256:{pack_id or idx}:non_string:{raw_pack_sha!r}"
            )
            continue
        recorded_pack_sha = raw_pack_sha
        try:
            computed_pack_sha = compute_sha256_digest(pack_obj)
        except (TypeError, ValueError) as exc:
            errors.append(f"unserializable_pack:{pack_id or idx}:{exc}")
            continue
        if not recorded_pack_sha or not hmac.compare_digest(recorded_pack_sha, computed_pack_sha):
            errors.append(
                f"pack_sha256_mismatch:{pack_id or idx}:expected={computed_pack_sha},got={recorded_pack_sha}"
            )
            continue

        if not id_issues and not rel_issues:
            verified_pack_ids.append(pack_id)

    # Signature verification.
    sig_obj = data.get("signature")
    signed = isinstance(sig_obj, Mapping)
    sig_alg: str | None = None
    sig_key_id: str | None = None
    if sig_obj is not None and not signed:
        errors.append("invalid_signature_envelope")
    elif signed:
        raw_sig_alg = sig_obj.get("signature_alg")
        raw_sig_key_id = sig_obj.get("key_id")
        raw_sig_schema = sig_obj.get("schema_version")
        sig_alg = raw_sig_alg if isinstance(raw_sig_alg, str) else ""
        sig_key_id = (raw_sig_key_id or None) if isinstance(raw_sig_key_id, str) else None
        if raw_sig_key_id is not None and not isinstance(raw_sig_key_id, str):
            errors.append(f"invalid_signature_key_id:{raw_sig_key_id!r}")

        is_pqc_envelope = (
            raw_sig_schema == PACK_ENVELOPE_V2_SCHEMA
            or sig_alg.strip().lower() in BUILTIN_PQC_ALGS
            or "envelope" in sig_obj
        )
        if is_pqc_envelope:
            try:
                pack_env = PackEnvelopeV2.from_dict(sig_obj)
            except (TypeError, ValueError) as exc:
                errors.append(f"invalid_pack_envelope_v2:{exc}")
            else:
                sig_alg = pack_env.alg
                sig_key_id = pack_env.key_id
                if not expected_bundle_sha:
                    errors.append("signature_cannot_verify_unserializable_bundle")
                else:
                    pk = _resolve_pqc_public_key(
                        key_id=sig_key_id,
                        public_key=public_key,
                        pqc_keyring=pqc_keyring,
                    )
                    if pk is None:
                        errors.append(f"missing_pqc_public_key:key_id={sig_key_id!r}")
                    else:
                        vr = verify_pack_envelope_v2(
                            pack_env,
                            pk,
                            payload=expected_bundle_sha.encode("utf-8"),
                            pqc_strict=True,
                        )
                        if not vr.ok:
                            errors.append(
                                f"pqc_signature_invalid:{vr.error_code or 'INVALID'}:{vr.detail or ''}"
                            )
        else:
            raw_sig_hex = sig_obj.get("signature_hex")
            sig_hex = raw_sig_hex if isinstance(raw_sig_hex, str) else ""
            if not isinstance(raw_sig_alg, str) or sig_alg != SIGNATURE_ALG_HMAC_SHA256:
                errors.append(f"unsupported_signature_alg:{raw_sig_alg!r}")
            elif not isinstance(raw_sig_hex, str) or not sig_hex:
                errors.append("missing_signature_hex")
            elif not re.fullmatch(r"[0-9a-f]{64}", sig_hex):
                errors.append(f"invalid_signature_hex:{sig_hex!r}")
            elif not expected_bundle_sha:
                errors.append("signature_cannot_verify_unserializable_bundle")
            else:
                key = _resolve_verification_key(
                    key_id=sig_key_id,
                    signing_key=signing_key,
                    keyring=keyring,
                )
                if key is None:
                    errors.append(f"missing_verification_key:key_id={sig_key_id!r}")
                else:
                    expected_sig = _compute_hmac_hex(expected_bundle_sha, key)
                    if not hmac.compare_digest(expected_sig, sig_hex):
                        errors.append(f"signature_mismatch:key_id={sig_key_id!r}")
    elif require_signature:
        errors.append("missing_required_signature")

    # Zero-secret and path-traversal scan across entire bundle (excluding PQC base64 blob).
    found_leaks = _detect_federation_leaks(_strip_pqc_sig_b64_for_leak_scan(data))
    if found_leaks:
        leaks.extend(found_leaks)
        errors.extend(f"leak:{item}" for item in found_leaks)

    ok = len(errors) == 0
    receipt = FederationVerificationReceipt(
        ok=ok,
        schema_version=schema,
        bundle_sha256=recorded_bundle_sha or expected_bundle_sha,
        verified_pack_ids=verified_pack_ids,
        pack_count=len(entries),
        signed=signed,
        signature_alg=sig_alg,
        key_id=sig_key_id,
        source_repo_id=source_repo_id,
        errors=errors,
        leaks=leaks,
    )
    if not ok and raise_on_error:
        raise FederationIntegrityError("; ".join(errors))
    return receipt


def _index_existing_packs(
    store_resolved: Path,
) -> tuple[dict[str, tuple[Path, dict[str, Any]]], list[str]]:
    index: dict[str, tuple[Path, dict[str, Any]]] = {}
    errors: list[str] = []
    if not store_resolved.exists():
        return index, errors
    for entry in sorted(store_resolved.iterdir(), key=lambda p: p.name):
        file_path: Path | None = None
        if entry.is_file() and entry.suffix == ".json":
            file_path = entry
        elif entry.is_dir() and (entry / "manifest.json").is_file():
            file_path = entry / "manifest.json"
        if file_path is None:
            continue
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"invalid_existing_pack:{file_path}:{exc}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"invalid_existing_pack_not_object:{file_path}")
            continue
        fallback = file_path.parent.name if file_path.name == "manifest.json" else file_path.stem
        try:
            skill_id = _extract_skill_id(raw, fallback=fallback)
        except FederationIntegrityError as exc:
            errors.append(f"invalid_existing_pack_missing_id:{file_path}:{exc}")
            continue
        index[skill_id] = (file_path, raw)
    return index, errors


def _is_local_override(existing_pack: Mapping[str, Any]) -> tuple[bool, str | None]:
    if existing_pack.get("local_override") is True:
        return True, "local_override_flag"
    origin = str(existing_pack.get("origin") or "").strip().lower()
    if origin == "local":
        return True, "local_origin"
    fed_meta = existing_pack.get(FEDERATION_META_KEY)
    if not isinstance(fed_meta, Mapping) or fed_meta.get("federation_origin") is not True:
        return True, "locally_authored"
    expected_sha = str(fed_meta.get("materialized_sha256") or fed_meta.get("pack_sha256") or "")
    current_sha = compute_sha256_digest(_strip_federation_meta(existing_pack))
    if not expected_sha or not hmac.compare_digest(expected_sha, current_sha):
        return True, "locally_modified"
    return False, None


def import_federation_bundle(
    bundle_or_path: FederationBundle | Mapping[str, Any] | Path | str,
    dest_repo: Path | str,
    *,
    store_dir: Path | str | None = None,
    public_key: bytes | None = None,
    pqc_keyring: Mapping[str, bytes] | None = None,
    signing_key: str | bytes | None = None,
    keyring: Mapping[str, str | bytes] | None = None,
    require_signature: bool = True,
    overwrite_local_overrides: bool = False,
    raise_on_error: bool = False,
) -> FederationImportReceipt:
    """Fail-closed verify and import a federation bundle into ``dest_repo``.

    No files or directories are created or modified in ``dest_repo`` unless the
    entire bundle passes verification and all destination paths pass strict
    containment checks.
    """
    dest_root = Path(dest_repo)
    dest_root_resolved = dest_root.resolve()
    store_path = _resolve_store_dir(dest_root, store_dir)
    store_resolved = store_path.resolve()

    verification = verify_federation_bundle(
        bundle_or_path,
        public_key=public_key,
        pqc_keyring=pqc_keyring,
        signing_key=signing_key,
        keyring=keyring,
        require_signature=require_signature,
        raise_on_error=False,
    )
    if not verification.ok:
        receipt = FederationImportReceipt(
            verified=False,
            ok=False,
            dest_repo=str(dest_root),
            store_dir=str(store_path),
            bundle_sha256=verification.bundle_sha256,
            source_repo_id=verification.source_repo_id,
            activated_count=0,
            imported_count=0,
            upgraded_count=0,
            skipped_duplicate_count=0,
            skipped_older_count=0,
            preserved_override_count=0,
            errors=list(verification.errors),
        )
        if raise_on_error:
            raise FederationIntegrityError("; ".join(receipt.errors))
        return receipt

    # Pre-flight containment check and path materialization BEFORE any write.
    data = _load_bundle(bundle_or_path)
    staged_writes: list[dict[str, Any]] = []
    preflight_errors: list[str] = []

    if not store_resolved.is_relative_to(dest_root_resolved) and store_dir is None:
        preflight_errors.append("store_dir_escapes_dest_repo")

    for entry in data.get("packs", []):
        pack_id = str(entry["pack_id"])
        rel_path = str(entry.get("relative_path") or f"{pack_id}.json")
        pack_sha256 = str(entry["pack_sha256"])
        raw_pack = dict(entry["pack"])
        skill_id = str(entry.get("skill_id") or _extract_skill_id(raw_pack, fallback=pack_id))
        version = str(entry.get("version") or _extract_version(raw_pack))

        target_file = (store_resolved / rel_path).resolve()
        if not target_file.is_relative_to(store_resolved):
            preflight_errors.append(f"dest_path_escapes_store:{pack_id}:{rel_path}")
            continue
        if store_dir is None and not target_file.is_relative_to(dest_root_resolved):
            preflight_errors.append(f"dest_path_escapes_dest_repo:{pack_id}:{rel_path}")
            continue

        try:
            materialized_payload = _materialize_repo_paths(raw_pack, dest_root_resolved)
        except FederationIntegrityError as exc:
            preflight_errors.append(f"{pack_id}:{exc}")
            continue

        staged_writes.append(
            {
                "pack_id": pack_id,
                "skill_id": skill_id,
                "version": version,
                "pack_sha256": pack_sha256,
                "target_file": target_file,
                "materialized_payload": materialized_payload,
            }
        )

    if preflight_errors:
        receipt = FederationImportReceipt(
            verified=False,
            ok=False,
            dest_repo=str(dest_root),
            store_dir=str(store_path),
            bundle_sha256=verification.bundle_sha256,
            source_repo_id=verification.source_repo_id,
            activated_count=0,
            imported_count=0,
            upgraded_count=0,
            skipped_duplicate_count=0,
            skipped_older_count=0,
            preserved_override_count=0,
            errors=preflight_errors,
        )
        if raise_on_error:
            raise FederationIntegrityError("; ".join(preflight_errors))
        return receipt

    # All checks passed: index existing destination store (fail-closed before any write).
    existing_index, existing_errors = _index_existing_packs(store_resolved)
    if existing_errors:
        receipt = FederationImportReceipt(
            verified=False,
            ok=False,
            dest_repo=str(dest_root),
            store_dir=str(store_path),
            bundle_sha256=verification.bundle_sha256,
            source_repo_id=verification.source_repo_id,
            activated_count=0,
            imported_count=0,
            upgraded_count=0,
            skipped_duplicate_count=0,
            skipped_older_count=0,
            preserved_override_count=0,
            errors=existing_errors,
        )
        if raise_on_error:
            raise FederationIntegrityError("; ".join(existing_errors))
        return receipt
    imported_utc = _utc_now_iso()

    entries_out: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    imported_count = 0
    upgraded_count = 0
    skipped_duplicate_count = 0
    skipped_older_count = 0
    preserved_override_count = 0

    for item in staged_writes:
        pack_id = item["pack_id"]
        skill_id = item["skill_id"]
        incoming_version = item["version"]
        incoming_sha = item["pack_sha256"]
        target_file: Path = item["target_file"]
        materialized_payload: dict[str, Any] = dict(item["materialized_payload"])
        materialized_sha = compute_sha256_digest(materialized_payload)

        fed_meta = {
            "federation_origin": True,
            "source_repo_id": verification.source_repo_id,
            "pack_sha256": incoming_sha,
            "materialized_sha256": materialized_sha,
            "bundle_sha256": verification.bundle_sha256,
            "imported_utc": imported_utc,
            "version": incoming_version,
        }

        existing = existing_index.get(skill_id)
        if existing is None:
            to_write = dict(materialized_payload)
            to_write[FEDERATION_META_KEY] = fed_meta
            _atomic_write_json(target_file, to_write)
            imported_count += 1
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "imported",
                    "pack_sha256": incoming_sha,
                    "previous_version": None,
                    "reason": "new_pack",
                    "dest_path": str(target_file),
                }
            )
            continue

        existing_path, existing_pack = existing
        existing_version = _extract_version(existing_pack)
        existing_fed = existing_pack.get(FEDERATION_META_KEY)
        existing_fed_sha = (
            str(existing_fed.get("pack_sha256") or "")
            if isinstance(existing_fed, Mapping)
            else ""
        )
        is_override, override_reason = _is_local_override(existing_pack)

        if is_override and not overwrite_local_overrides:
            preserved_override_count += 1
            conflict = {
                "pack_id": pack_id,
                "skill_id": skill_id,
                "existing_version": existing_version,
                "incoming_version": incoming_version,
                "reason": override_reason,
                "dest_path": str(existing_path),
            }
            conflicts.append(conflict)
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "preserved_local_override",
                    "pack_sha256": incoming_sha,
                    "previous_version": existing_version,
                    "reason": override_reason,
                    "dest_path": str(existing_path),
                }
            )
            continue

        if existing_fed_sha and hmac.compare_digest(existing_fed_sha, incoming_sha):
            skipped_duplicate_count += 1
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "skipped_duplicate",
                    "pack_sha256": incoming_sha,
                    "previous_version": existing_version,
                    "reason": "identical_pack_sha256",
                    "dest_path": str(existing_path),
                }
            )
            continue

        inc_key = _parse_version_key(incoming_version)
        ext_key = _parse_version_key(existing_version)

        if inc_key > ext_key or (overwrite_local_overrides and is_override):
            to_write = dict(materialized_payload)
            to_write[FEDERATION_META_KEY] = fed_meta
            _atomic_write_json(existing_path, to_write)
            upgraded_count += 1
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "upgraded",
                    "pack_sha256": incoming_sha,
                    "previous_version": existing_version,
                    "reason": "overwrote_local_override" if (overwrite_local_overrides and is_override) else "newer_version",
                    "dest_path": str(existing_path),
                }
            )
        elif inc_key < ext_key:
            skipped_older_count += 1
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "skipped_older_version",
                    "pack_sha256": incoming_sha,
                    "previous_version": existing_version,
                    "reason": "older_than_installed",
                    "dest_path": str(existing_path),
                }
            )
        else:
            skipped_duplicate_count += 1
            entries_out.append(
                {
                    "pack_id": pack_id,
                    "skill_id": skill_id,
                    "version": incoming_version,
                    "status": "skipped_duplicate",
                    "pack_sha256": incoming_sha,
                    "previous_version": existing_version,
                    "reason": "same_version_already_installed",
                    "dest_path": str(existing_path),
                }
            )

    activated_count = imported_count + upgraded_count
    return FederationImportReceipt(
        verified=True,
        ok=True,
        dest_repo=str(dest_root),
        store_dir=str(store_path),
        bundle_sha256=verification.bundle_sha256,
        source_repo_id=verification.source_repo_id,
        activated_count=activated_count,
        imported_count=imported_count,
        upgraded_count=upgraded_count,
        skipped_duplicate_count=skipped_duplicate_count,
        skipped_older_count=skipped_older_count,
        preserved_override_count=preserved_override_count,
        entries=entries_out,
        conflicts=conflicts,
        errors=[],
    )


def _resolve_cli_key(args: argparse.Namespace) -> str | None:
    if getattr(args, "signing_key", None):
        return str(args.signing_key)
    env_name = getattr(args, "signing_key_env", None)
    if env_name:
        return os.environ.get(str(env_name))
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="federation_sync",
        description="Signed zero-secret cross-repo SmartScripts v2 federation sync.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser("export", help="Export a signed federation bundle.")
    p_export.add_argument("--source-repo", required=True, help="Source repository root path.")
    p_export.add_argument("--output", required=True, help="Output bundle JSON path.")
    p_export.add_argument("--store-dir", default=None, help="Explicit SmartScript store directory.")
    p_export.add_argument(
        "--pack-path",
        action="append",
        default=None,
        help="Explicit pack file or directory (repeatable).",
    )
    p_export.add_argument("--source-repo-id", default=None, help="Logical source repository ID.")
    p_export.add_argument(
        "--target-repo",
        default=None,
        help="Exact target repository/hub for verbatim human consent verification.",
    )
    p_export.add_argument(
        "--consent-receipt",
        default=None,
        help="Path to JSON file containing the verbatim human consent receipt.",
    )
    p_export.add_argument("--signing-key", default=None, help="HMAC-SHA256 signing key.")
    p_export.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 signing key.",
    )
    p_export.add_argument("--key-id", default=None, help="Key ID recorded in signature envelope.")
    p_export.add_argument(
        "--sanitize",
        action="store_true",
        help="Redact secrets/local paths before export and re-verify zero leaks.",
    )
    p_export.add_argument(
        "--include-ungraduated",
        action="store_true",
        help="Include ungraduated packs from the source store.",
    )

    p_verify = sub.add_parser("verify", help="Verify a federation bundle.")
    p_verify.add_argument("--bundle", required=True, help="Federation bundle JSON path.")
    p_verify.add_argument("--signing-key", default=None, help="HMAC-SHA256 verification key.")
    p_verify.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 verification key.",
    )
    p_verify.add_argument("--key-id", default=None, help="Optional expected key ID.")
    p_verify.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned SHA-256-only bundles.",
    )

    p_import = sub.add_parser("import", help="Verify and import a federation bundle.")
    p_import.add_argument("--bundle", required=True, help="Federation bundle JSON path.")
    p_import.add_argument("--dest-repo", required=True, help="Destination repository root path.")
    p_import.add_argument("--store-dir", default=None, help="Explicit destination store directory.")
    p_import.add_argument("--signing-key", default=None, help="HMAC-SHA256 verification key.")
    p_import.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 verification key.",
    )
    p_import.add_argument("--key-id", default=None, help="Optional expected key ID.")
    p_import.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned SHA-256-only bundles.",
    )
    p_import.add_argument(
        "--overwrite-local-overrides",
        action="store_true",
        help="Overwrite locally authored or modified packs.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for SmartScripts v2 federation sync."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    key = _resolve_cli_key(args)
    keyring = {args.key_id: key} if (key is not None and getattr(args, "key_id", None)) else None

    try:
        if args.command == "export":
            loaded_consent: dict[str, Any] | None = None
            if getattr(args, "consent_receipt", None):
                receipt_path = Path(args.consent_receipt)
                try:
                    raw_consent = json.loads(receipt_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise FederationConsentError(
                        f"Failed to read consent receipt {receipt_path}: {exc}"
                    ) from exc
                if not isinstance(raw_consent, dict):
                    raise FederationConsentError("Consent receipt must be a JSON object.")
                loaded_consent = raw_consent
            receipt = export_federation_bundle(
                args.source_repo,
                output_path=args.output,
                store_dir=args.store_dir,
                pack_paths=args.pack_path,
                source_repo_id=args.source_repo_id,
                target_repo=getattr(args, "target_repo", None),
                consent_receipt=loaded_consent,
                signing_key=key,
                key_id=args.key_id,
                sanitize_before_export=bool(args.sanitize),
                include_ungraduated=bool(args.include_ungraduated),
            )
            print(json.dumps(receipt.to_dict(include_bundle=False), indent=2, sort_keys=True))
            return 0 if receipt.ok else 1

        if args.command == "verify":
            receipt = verify_federation_bundle(
                args.bundle,
                signing_key=key,
                keyring=keyring,
                require_signature=not bool(args.allow_unsigned),
            )
            print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
            return 0 if receipt.ok else 1

        if args.command == "import":
            receipt = import_federation_bundle(
                args.bundle,
                args.dest_repo,
                store_dir=args.store_dir,
                signing_key=key,
                keyring=keyring,
                require_signature=not bool(args.allow_unsigned),
                overwrite_local_overrides=bool(args.overwrite_local_overrides),
            )
            print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
            return 0 if receipt.ok else 1
    except FederationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        return 1

    print(json.dumps({"ok": False, "error": f"unknown_command:{args.command}"}, indent=2))
    return 2


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "DEFAULT_KEY_ID",
    "DEFAULT_STORE_RELPATH",
    "FEDERATION_BUNDLE_SCHEMA",
    "FEDERATION_META_KEY",
    "PACK_ENVELOPE_V2_SCHEMA",
    "REDACTED_PATH_PLACEHOLDER",
    "REDACTED_SECRET_PLACEHOLDER",
    "REPO_ROOT_PLACEHOLDER",
    "SIGNATURE_ALG_HMAC_SHA256",
    "SIGNATURE_ALG_SLH_DSA_SHAKE_256F",
    "SMARTSCRIPT_V2_SCHEMA",
    "FederationBundle",
    "FederationConsentError",
    "FederationError",
    "FederationExportReceipt",
    "FederationImportReceipt",
    "FederationIntegrityError",
    "FederationLeakError",
    "FederationVerificationReceipt",
    "PackEnvelopeV2",
    "canonical_json_bytes",
    "compute_sha256_digest",
    "export_federation_bundle",
    "import_federation_bundle",
    "main",
    "sanitize_federation_pack",
    "sign_pack_envelope_v2",
    "verify_federation_bundle",
    "verify_pack_envelope_v2",
]
