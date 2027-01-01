"""Fail-closed SHA-256, manifest signature, shell-policy, and OSS-Shield verifier.

Pure Python 3.10+ stdlib only (no required external dependencies).
Ed25519 verification is supported when ``cryptography`` is installed and fails
closed when unavailable.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    ERR_DEPRECATED_ALG_BLOCKED,
    SignatureEnvelopeV2,
    verify_envelope,
)

SIGNATURE_ALG_HMAC_SHA256 = "hmac-sha256"
SIGNATURE_ALG_ED25519 = "ed25519"
SIGNATURE_ALG_SLH_DSA_SHAKE_256F = DEFAULT_PQC_ALG
_SIGNATURE_ENVELOPE_KEYS = frozenset({"signature", "signature_alg", "signer"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX96_RE = re.compile(r"^[0-9a-f]{96}$")

_DISALLOWED_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "DEPOT-SH-PIPE-EXEC",
        re.compile(
            r"\b(?:curl|wget)\b[^\n|;]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|pwsh|powershell)(?:\s|$)",
            re.IGNORECASE,
        ),
        "Remote download piped directly to shell interpreter is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-EVAL-FETCH",
        re.compile(
            r"\beval\s+[\"']?\$\(\s*(?:curl|wget)\b",
            re.IGNORECASE,
        ),
        "eval of remote fetch output is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-PS-IEX-DOWNLOAD",
        re.compile(
            r"\b(?:iex|invoke-expression)\b[^\n;]*\b(?:iwr|invoke-webrequest|downloadstring|net\.webclient)\b",
            re.IGNORECASE,
        ),
        "PowerShell remote download-and-execute pattern is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-PS-ENCODED",
        re.compile(
            r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]*\s-(?:e|en|enc|encodedcommand)\b",
            re.IGNORECASE,
        ),
        "Encoded PowerShell execution is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-RM-ROOT",
        re.compile(
            r"\brm\s+(?:-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r|--recursive\s+--force|--force\s+--recursive)\s+(?:/(?:\*|\s|$)|~(?:/|\s|$)|\$HOME(?:/|\s|$))",
            re.IGNORECASE,
        ),
        "Destructive recursive deletion targeting root or home directory is disallowed",
    ),
    (
        "DEPOT-SH-MKFS",
        re.compile(r"\bmkfs(?:\.[a-z0-9_+-]+)?\s+/dev/", re.IGNORECASE),
        "Filesystem formatting command is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-DD-DEV",
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:sd|hd|vd|nvme|mmcblk|disk)", re.IGNORECASE),
        "Raw block device write via dd is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-FORK-BOMB",
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "Shell fork bomb pattern is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-REVERSE-SHELL",
        re.compile(
            r"(?:/dev/tcp/|\b(?:nc|ncat|netcat)\b[^\n]*\s-e\s|\bbash\s+-i\s*>&\s*/dev/)",
            re.IGNORECASE,
        ),
        "Reverse shell pattern is disallowed in depot packs",
    ),
    (
        "DEPOT-SH-CHMOD-ROOT",
        re.compile(r"\bchmod\s+(?:-R\s+)?777\s+/(?:\s|$|\*)", re.IGNORECASE),
        "World-writable chmod on filesystem root is disallowed in depot packs",
    ),
)

_STEP_COMMAND_KEYS = ("command", "cmd", "run", "script", "shell")

__all__ = [
    "ERR_DEPRECATED_ALG_BLOCKED",
    "SIGNATURE_ALG_ED25519",
    "SIGNATURE_ALG_HMAC_SHA256",
    "SIGNATURE_ALG_SLH_DSA_SHAKE_256F",
    "DepotVerificationError",
    "SignedBundleV21Report",
    "VerificationResult",
    "canonical_manifest_bytes",
    "compute_sha256",
    "scan_disallowed_shell_patterns",
    "sign_manifest_hmac",
    "verify_manifest_signature",
    "verify_manifest_signature_or_raise",
    "verify_pack",
    "verify_pack_or_raise",
    "verify_signed_bundle_v21",
]


@dataclass(frozen=True)
class VerificationResult:
    """Result of verifying a Depot pack payload."""

    ok: bool
    verdict: str
    reason: str
    sha256: str
    expected_sha256: str | None
    findings: list[dict[str, Any]]
    pack_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "reason": self.reason,
            "sha256": self.sha256,
            "expected_sha256": self.expected_sha256,
            "findings": list(self.findings),
            "pack_id": self.pack_id,
        }


class DepotVerificationError(Exception):
    """Raised when a Depot pack fails fail-closed verification."""

    def __init__(self, message: str, result: VerificationResult) -> None:
        super().__init__(message)
        self.result = result


def _normalize_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:]
    return cleaned.strip().lower() or None


def _normalize_signature(value: str | None) -> tuple[str | None, str | None]:
    """Return ``(algorithm_prefix_or_none, normalized_signature_or_none)``."""
    if value is None:
        return None, None
    cleaned = str(value).strip()
    if not cleaned:
        return None, None
    lower = cleaned.lower()
    for prefix, alg in (
        ("hmac-sha256:", SIGNATURE_ALG_HMAC_SHA256),
        ("sha256:", SIGNATURE_ALG_HMAC_SHA256),
        ("ed25519:", SIGNATURE_ALG_ED25519),
    ):
        if lower.startswith(prefix):
            return alg, cleaned[len(prefix) :].strip() or None
    return None, cleaned


def _normalize_secret_bytes(key: bytes | str) -> bytes:
    if isinstance(key, bytes):
        return key
    if isinstance(key, str):
        return key.encode("utf-8")
    raise TypeError(f"Unsupported signing key type: {type(key).__name__}")


def _normalize_payload(payload: bytes | str | Path | Mapping[str, Any]) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, Path):
        return payload.read_bytes()
    if isinstance(payload, Mapping):
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raise TypeError(f"Unsupported payload type for depot verification: {type(payload).__name__}")


def compute_sha256(content: bytes | str | Path) -> str:
    """Compute the 64-char lowercase hexadecimal SHA-256 digest of *content*."""
    if isinstance(content, Path):
        raw = content.read_bytes()
    elif isinstance(content, str):
        raw = content.encode("utf-8")
    elif isinstance(content, bytes):
        raw = content
    else:
        raise TypeError(f"Unsupported content type for SHA-256: {type(content).__name__}")
    return hashlib.sha256(raw).hexdigest()


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """Serialize *manifest* deterministically, excluding signature envelope fields."""
    filtered = {k: v for k, v in manifest.items() if k not in _SIGNATURE_ENVELOPE_KEYS}
    return json.dumps(
        filtered,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def sign_manifest_hmac(manifest: Mapping[str, Any], secret: bytes | str) -> str:
    """Compute the deterministic lowercase hex HMAC-SHA256 signature for *manifest*."""
    key_bytes = _normalize_secret_bytes(secret)
    if not key_bytes:
        raise ValueError("Signing secret must not be empty")
    canonical = canonical_manifest_bytes(manifest)
    return hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()


def _resolve_signing_key(
    *,
    explicit_key: bytes | str | None,
    trusted_keys: Mapping[str, bytes | str] | None,
    signer: str | None,
) -> bytes | str | None:
    if explicit_key is not None:
        return explicit_key
    if trusted_keys:
        if signer and signer in trusted_keys:
            return trusted_keys[signer]
        if "default" in trusted_keys:
            return trusted_keys["default"]
    return None


def _decode_ed25519_bytes(raw: bytes | str, *, expected_len: int) -> bytes:
    if isinstance(raw, bytes):
        if len(raw) == expected_len:
            return raw
        raw = raw.decode("utf-8").strip()
    text = raw.strip()
    try:
        decoded_hex = bytes.fromhex(text)
        if len(decoded_hex) == expected_len:
            return decoded_hex
    except ValueError:
        pass
    decoded_b64 = base64.b64decode(text, validate=True)
    if len(decoded_b64) == expected_len:
        return decoded_b64
    raise ValueError(f"Expected {expected_len}-byte Ed25519 value")


def verify_manifest_signature(
    manifest: Mapping[str, Any],
    signature: str | None = None,
    *,
    secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    algorithm: str | None = None,
    signer: str | None = None,
    require_signature: bool = False,
    pack_id: str = "",
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
) -> VerificationResult:
    """Verify a Depot manifest signature with fail-closed semantics.

    - If a signature is absent and ``require_signature=False``, returns ``ok=True``.
    - If a signature is absent and ``require_signature=True``, returns ``BLOCK`` (``missing_signature``).
    - If a signature is present (even when ``require_signature=False``), it is
      ALWAYS verified fail-closed against ``secret``/``public_key``/``trusted_keys``.
    """
    canonical = canonical_manifest_bytes(manifest)
    manifest_sha = hashlib.sha256(canonical).hexdigest()

    raw_sig = signature if signature is not None else manifest.get("signature")
    prefix_alg, norm_sig = _normalize_signature(str(raw_sig) if raw_sig is not None else None)
    effective_signer = (
        signer.strip()
        if isinstance(signer, str) and signer.strip()
        else (
            str(manifest.get("signer")).strip()
            if isinstance(manifest.get("signer"), str) and str(manifest.get("signer")).strip()
            else None
        )
    )

    if not norm_sig:
        if raw_sig is not None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-EMPTY",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"Manifest signature is empty or malformed for {pack_id or 'depot_manifest'}",
                    }
                ],
                pack_id=pack_id,
            )
        if require_signature:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-MISSING",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"Manifest signature is required for {pack_id or 'depot_manifest'}",
                    }
                ],
                pack_id=pack_id,
            )
        return VerificationResult(
            ok=True,
            verdict="ALLOW",
            reason="ok",
            sha256=manifest_sha,
            expected_sha256=None,
            findings=[],
            pack_id=pack_id,
        )

    raw_alg = algorithm or manifest.get("signature_alg") or prefix_alg or SIGNATURE_ALG_SLH_DSA_SHAKE_256F
    effective_alg = str(raw_alg).strip().lower()

    if effective_alg in BUILTIN_PQC_ALGS:
        resolved_pub = _resolve_signing_key(
            explicit_key=public_key,
            trusted_keys=trusted_keys,
            signer=effective_signer,
        )
        if resolved_pub is None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_signing_key",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-KEY-MISSING",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"No trusted {effective_alg} public key available to verify manifest signature",
                    }
                ],
                pack_id=pack_id,
            )
        if isinstance(resolved_pub, bytes):
            pub_bytes = resolved_pub
        else:
            cleaned = str(resolved_pub).strip()
            try:
                pub_bytes = bytes.fromhex(cleaned)
            except ValueError:
                pub_bytes = base64.b64decode(cleaned, validate=True)
        try:
            env = SignatureEnvelopeV2.from_json(norm_sig)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-MALFORMED",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"Malformed PQC signature envelope: {exc}",
                    }
                ],
                pack_id=pack_id,
            )
        pqc_res = verify_envelope(env, pub_bytes, payload=canonical, pqc_strict=pqc_strict)
        if not pqc_res.ok:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=pqc_res.error_code or "invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-INVALID",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": pqc_res.detail or "PQC signature verification failed",
                    }
                ],
                pack_id=pack_id,
            )
        return VerificationResult(
            ok=True,
            verdict="ALLOW",
            reason="ok",
            sha256=manifest_sha,
            expected_sha256=None,
            findings=[],
            pack_id=pack_id,
        )

    if effective_alg == SIGNATURE_ALG_HMAC_SHA256:
        resolved_key = _resolve_signing_key(
            explicit_key=secret,
            trusted_keys=trusted_keys,
            signer=effective_signer,
        )
        if resolved_key is None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_signing_key",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-KEY-MISSING",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": "No trusted HMAC-SHA256 secret available to verify manifest signature",
                    }
                ],
                pack_id=pack_id,
            )
        sig_hex = norm_sig.lower()
        if not _HEX64_RE.fullmatch(sig_hex):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-MALFORMED",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": "Malformed HMAC-SHA256 signature (expected 64 hex chars)",
                    }
                ],
                pack_id=pack_id,
            )
        key_bytes = _normalize_secret_bytes(resolved_key)
        expected_sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_hex, expected_sig):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-INVALID",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"HMAC-SHA256 signature mismatch for {pack_id or 'depot_manifest'}",
                    }
                ],
                pack_id=pack_id,
            )
        return VerificationResult(
            ok=True,
            verdict="ALLOW",
            reason="ok",
            sha256=manifest_sha,
            expected_sha256=None,
            findings=[],
            pack_id=pack_id,
        )

    if effective_alg == SIGNATURE_ALG_ED25519:
        if pqc_strict or not allow_legacy_ed25519:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=ERR_DEPRECATED_ALG_BLOCKED,
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-DEPRECATED-ALG",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": SIGNATURE_ALG_ED25519,
                        "message": (
                            "Legacy Ed25519 algorithm is deprecated and blocked under "
                            "pqc_strict=True (set pqc_strict=False, allow_legacy_ed25519=True "
                            "for read-only legacy verification)"
                        ),
                    }
                ],
                pack_id=pack_id,
            )
        resolved_pub = _resolve_signing_key(
            explicit_key=public_key,
            trusted_keys=trusted_keys,
            signer=effective_signer,
        )
        if resolved_pub is None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_signing_key",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-KEY-MISSING",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": "No trusted Ed25519 public key available to verify manifest signature",
                    }
                ],
                pack_id=pack_id,
            )
        try:
            pub_bytes = _decode_ed25519_bytes(resolved_pub, expected_len=32)
            sig_bytes = _decode_ed25519_bytes(norm_sig, expected_len=64)
        except Exception as exc:  # noqa: BLE001 - fail closed on invalid Ed25519 encoding
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-INVALID",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": f"Ed25519 signature decoding failed: {exc}",
                    }
                ],
                pack_id=pack_id,
            )
        # Prefer native Blood S0 seal verifier when available; fall back
        # transparently to pure-Python RFC 8032 Ed25519 (zero cryptography dep).
        verified_ok: bool | None = None
        if verified_ok is None:
            from fractalpus.depot.signed_bundle_v21 import ed25519_verify

            verified_ok = ed25519_verify(pub_bytes, canonical, sig_bytes)
        if not verified_ok:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=manifest_sha,
                expected_sha256=None,
                findings=[
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-INVALID",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_manifest",
                        "line": None,
                        "excerpt": "",
                        "message": "Ed25519 signature verification failed (signature_or_digest_mismatch)",
                    }
                ],
                pack_id=pack_id,
            )
        return VerificationResult(
            ok=True,
            verdict="ALLOW",
            reason="ok",
            sha256=manifest_sha,
            expected_sha256=None,
            findings=[],
            pack_id=pack_id,
        )

    return VerificationResult(
        ok=False,
        verdict="BLOCK",
        reason="unsupported_signature_alg",
        sha256=manifest_sha,
        expected_sha256=None,
        findings=[
            {
                "category": "signature",
                "rule_id": "DEPOT-SIG-ALG-UNSUPPORTED",
                "severity": "BLOCK",
                "source": pack_id or "depot_manifest",
                "line": None,
                "excerpt": effective_alg[:64],
                "message": f"Unsupported manifest signature algorithm: {effective_alg!r}",
            }
        ],
        pack_id=pack_id,
    )


def verify_manifest_signature_or_raise(
    manifest: Mapping[str, Any],
    signature: str | None = None,
    *,
    secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    algorithm: str | None = None,
    signer: str | None = None,
    require_signature: bool = False,
    pack_id: str = "",
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
) -> VerificationResult:
    """Verify a manifest signature and raise :class:`DepotVerificationError` on failure."""
    result = verify_manifest_signature(
        manifest,
        signature=signature,
        secret=secret,
        trusted_keys=trusted_keys,
        public_key=public_key,
        algorithm=algorithm,
        signer=signer,
        require_signature=require_signature,
        pack_id=pack_id,
        pqc_strict=pqc_strict,
        allow_legacy_ed25519=allow_legacy_ed25519,
    )
    if not result.ok:
        target = pack_id or "<manifest>"
        raise DepotVerificationError(
            f"Depot manifest signature verification failed for {target}: {result.reason}",
            result,
        )
    return result


def _collect_command_strings(parsed: Any) -> list[str]:
    commands: list[str] = []
    if not isinstance(parsed, Mapping):
        return commands
    steps = parsed.get("steps")
    if isinstance(steps, (list, tuple)):
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            for key in _STEP_COMMAND_KEYS:
                val = step.get(key)
                if isinstance(val, str) and val.strip():
                    commands.append(val)
            args = step.get("args")
            if isinstance(args, (list, tuple)):
                joined = " ".join(str(a) for a in args if a is not None)
                if joined.strip():
                    commands.append(joined)
    return commands


def scan_disallowed_shell_patterns(
    payload: bytes | str | Path | Mapping[str, Any],
    *,
    pack_id: str = "",
) -> list[dict[str, Any]]:
    """Scan a Depot pack payload for disallowed shell execution patterns."""
    raw = _normalize_payload(payload)
    text = raw.decode("utf-8", errors="replace")
    source_label = pack_id or "depot_pack"

    candidates: list[str] = []
    if isinstance(payload, Mapping):
        candidates.extend(_collect_command_strings(payload))
    else:
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, Mapping):
            candidates.extend(_collect_command_strings(parsed))

    if not candidates:
        candidates.append(text)

    findings: list[dict[str, Any]] = []
    seen_rules: set[str] = set()
    for candidate in candidates:
        for rule_id, pattern, message in _DISALLOWED_SHELL_PATTERNS:
            if rule_id in seen_rules:
                continue
            match = pattern.search(candidate)
            if match is not None:
                seen_rules.add(rule_id)
                findings.append(
                    {
                        "category": "shell_policy",
                        "rule_id": rule_id,
                        "severity": "BLOCK",
                        "source": source_label,
                        "line": None,
                        "excerpt": match.group(0)[:120],
                        "message": message,
                    }
                )
    return findings


def verify_pack(
    payload: bytes | str | Path | Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    require_hash: bool = True,
    pack_id: str = "",
    manifest: Mapping[str, Any] | None = None,
    signature: str | None = None,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    signature_alg: str | None = None,
    signer: str | None = None,
    require_signed: bool = False,
    check_shell_patterns: bool = True,
    krl: Any | None = None,
    trust_policy: Any | None = None,
    krl_receipt_path: Path | str | None = None,
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
) -> VerificationResult:
    """Verify a Depot pack payload with fail-closed SHA-256, OSS-Shield, shell, and signature checks."""
    raw = _normalize_payload(payload)
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    norm_expected = _normalize_sha256(expected_sha256)

    # 1. Fail-closed SHA-256 verification.
    source_label = pack_id or "depot_pack"
    if expected_sha256 is None or (str(expected_sha256).strip() == "" and require_hash):
        if require_hash:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_sha256",
                sha256=actual_sha256,
                expected_sha256=None,
                findings=[
                    {
                        "category": "sha256",
                        "rule_id": "DEPOT-SHA256-MISSING",
                        "severity": "BLOCK",
                        "source": source_label,
                        "line": None,
                        "excerpt": "",
                        "message": f"Expected SHA-256 digest is required for {source_label}",
                    }
                ],
                pack_id=pack_id,
            )
    elif norm_expected is None or not _HEX64_RE.fullmatch(norm_expected):
        return VerificationResult(
            ok=False,
            verdict="BLOCK",
            reason="malformed_sha256",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=[
                {
                    "category": "sha256",
                    "rule_id": "DEPOT-SHA256-MALFORMED",
                    "severity": "BLOCK",
                    "source": source_label,
                    "line": None,
                    "excerpt": str(expected_sha256)[:64],
                    "message": f"Malformed expected SHA-256 digest (expected 64 hex chars): {expected_sha256!r}",
                }
            ],
            pack_id=pack_id,
        )
    elif not hmac.compare_digest(actual_sha256, norm_expected):
        return VerificationResult(
            ok=False,
            verdict="BLOCK",
            reason="sha256_mismatch",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=[
                {
                    "category": "sha256",
                    "rule_id": "DEPOT-SHA256-MISMATCH",
                    "severity": "BLOCK",
                    "source": source_label,
                    "line": None,
                    "excerpt": norm_expected[:64],
                    "message": f"SHA-256 digest mismatch for {source_label}",
                }
            ],
            pack_id=pack_id,
        )

    # 2. Fail-closed OSS-Shield verification.
    parsed_payload: Mapping[str, Any] | None = None
    try:
        from fractalpus.oss_shield import (
            VERDICT_BLOCK,
            evaluate_verdict,
            scan_metadata,
            scan_text,
        )

        text = raw.decode("utf-8", errors="replace")
        source_label = pack_id or "depot_pack"
        findings = list(scan_text(text, source=source_label))
        sensitive_paths: list[str] = []

        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, Mapping):
            parsed_payload = parsed
            meta_findings, meta_sensitive = scan_metadata(parsed)
            findings.extend(meta_findings)
            sensitive_paths.extend(meta_sensitive)

        dedup_findings = list(dict.fromkeys(findings))
        verdict = evaluate_verdict(dedup_findings, sensitive_paths)
        finding_dicts = [f.to_dict() for f in verdict.findings]

        if verdict.verdict == VERDICT_BLOCK or any(f.severity == "BLOCK" for f in verdict.findings):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="oss_shield_blocked",
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=finding_dicts,
                pack_id=pack_id,
            )
    except Exception as exc:  # noqa: BLE001 - fail closed on any OSS-Shield failure
        return VerificationResult(
            ok=False,
            verdict="BLOCK",
            reason="oss_shield_error",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=[
                {
                    "category": "oss_shield",
                    "rule_id": "OSS-ERR",
                    "severity": "BLOCK",
                    "source": pack_id or "depot_pack",
                    "line": None,
                    "excerpt": "",
                    "message": f"OSS-Shield verification error: {exc}",
                }
            ],
            pack_id=pack_id,
        )

    # 3. Fail-closed disallowed shell pattern check.
    if check_shell_patterns:
        shell_findings = scan_disallowed_shell_patterns(
            parsed_payload if parsed_payload is not None else raw,
            pack_id=pack_id,
        )
        if shell_findings:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="disallowed_shell_pattern",
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=[*finding_dicts, *shell_findings],
                pack_id=pack_id,
            )

    # 3b. Fail-closed smartscript.v2.1 signed-bundle verification.
    if (
        isinstance(parsed_payload, Mapping)
        and parsed_payload.get("schema_version") == "smartscript.v2.1"
        and "file_digests" in parsed_payload
    ):
        v21_report = verify_signed_bundle_v21(
            parsed_payload,
            secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            signer=signer,
            pqc_strict=pqc_strict,
            allow_legacy_ed25519=allow_legacy_ed25519,
        )
        if not v21_report.ok:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=v21_report.reason,
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=[
                    *finding_dicts,
                    *[
                        {
                            "category": "signed_bundle_v21",
                            "rule_id": "DEPOT-V21-BLOCK",
                            "severity": "BLOCK",
                            "source": pack_id or "depot_pack",
                            "line": None,
                            "excerpt": "",
                            "message": err,
                        }
                        for err in v21_report.errors
                    ],
                ],
                pack_id=pack_id,
            )
        if krl is not None or trust_policy is not None or krl_receipt_path is not None or (
            "krl" in parsed_payload or "key_epoch" in parsed_payload
        ):
            from fractalpus.depot.trust_chain_krl import check_trust_chain_and_krl

            tc_result = check_trust_chain_and_krl(
                parsed_payload,
                signer=signer,
                signature_alg=signature_alg,
                krl=krl,
                policy=trust_policy,
                receipt_path=krl_receipt_path,
            )
            if not tc_result.ok:
                return VerificationResult(
                    ok=False,
                    verdict="BLOCK",
                    reason=tc_result.reason,
                    sha256=actual_sha256,
                    expected_sha256=norm_expected,
                    findings=[
                        *finding_dicts,
                        *[
                            {
                                "category": "trust_chain_krl",
                                "rule_id": "DEPOT-KRL-BLOCK",
                                "severity": "BLOCK",
                                "source": pack_id or "depot_pack",
                                "line": None,
                                "excerpt": "",
                                "message": err,
                            }
                            for err in tc_result.errors
                        ],
                    ],
                    pack_id=pack_id,
                )
        return VerificationResult(
            ok=True,
            verdict=verdict.verdict,
            reason="ok",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=finding_dicts,
            pack_id=pack_id,
        )

    # 3c. Fail-closed Trust-Chain Policy & KRL gate (when configured or present).
    if krl is not None or trust_policy is not None or krl_receipt_path is not None or (
        isinstance(parsed_payload, Mapping) and ("krl" in parsed_payload or "key_epoch" in parsed_payload)
    ):
        from fractalpus.depot.trust_chain_krl import check_trust_chain_and_krl

        tc_result = check_trust_chain_and_krl(
            manifest if manifest is not None else parsed_payload,
            signer=signer,
            signature_alg=signature_alg,
            krl=krl,
            policy=trust_policy,
            receipt_path=krl_receipt_path,
        )
        if not tc_result.ok:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=tc_result.reason,
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=[
                    *finding_dicts,
                    *[
                        {
                            "category": "trust_chain_krl",
                            "rule_id": "DEPOT-KRL-BLOCK",
                            "severity": "BLOCK",
                            "source": pack_id or "depot_pack",
                            "line": None,
                            "excerpt": "",
                            "message": err,
                        }
                        for err in tc_result.errors
                    ],
                ],
                pack_id=pack_id,
            )

    # 4. Fail-closed manifest signature verification (when required or declared).
    sig_target: Mapping[str, Any] | None = manifest if manifest is not None else parsed_payload
    declared_sig = signature if signature is not None else (
        sig_target.get("signature") if isinstance(sig_target, Mapping) else None
    )
    if require_signed or declared_sig is not None:
        if sig_target is None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="invalid_signature",
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=[
                    *finding_dicts,
                    {
                        "category": "signature",
                        "rule_id": "DEPOT-SIG-NO-MANIFEST",
                        "severity": "BLOCK",
                        "source": pack_id or "depot_pack",
                        "line": None,
                        "excerpt": "",
                        "message": "Cannot verify signature without a manifest object",
                    },
                ],
                pack_id=pack_id,
            )
        sig_res = verify_manifest_signature(
            sig_target,
            signature=signature,
            secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            algorithm=signature_alg,
            signer=signer,
            require_signature=require_signed,
            pack_id=pack_id,
            pqc_strict=pqc_strict,
            allow_legacy_ed25519=allow_legacy_ed25519,
        )
        if not sig_res.ok:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=sig_res.reason,
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=[*finding_dicts, *sig_res.findings],
                pack_id=pack_id,
            )

    return VerificationResult(
        ok=True,
        verdict=verdict.verdict,
        reason="ok",
        sha256=actual_sha256,
        expected_sha256=norm_expected,
        findings=finding_dicts,
        pack_id=pack_id,
    )


def verify_pack_or_raise(
    payload: bytes | str | Path | Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    require_hash: bool = True,
    pack_id: str = "",
    manifest: Mapping[str, Any] | None = None,
    signature: str | None = None,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    signature_alg: str | None = None,
    signer: str | None = None,
    require_signed: bool = False,
    check_shell_patterns: bool = True,
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
) -> VerificationResult:
    """Verify a Depot pack payload and raise :class:`DepotVerificationError` on failure."""
    result = verify_pack(
        payload,
        expected_sha256=expected_sha256,
        require_hash=require_hash,
        pack_id=pack_id,
        manifest=manifest,
        signature=signature,
        signature_secret=signature_secret,
        trusted_keys=trusted_keys,
        public_key=public_key,
        signature_alg=signature_alg,
        signer=signer,
        require_signed=require_signed,
        check_shell_patterns=check_shell_patterns,
        pqc_strict=pqc_strict,
        allow_legacy_ed25519=allow_legacy_ed25519,
    )
    if not result.ok:
        target = pack_id or "<unnamed>"
        raise DepotVerificationError(
            f"Depot pack verification failed for {target}: {result.reason}",
            result,
        )
    return result


from fractalpus.depot.signed_bundle_v21 import (
    SignedBundleV21Report,
    verify_signed_bundle_v21,
)
