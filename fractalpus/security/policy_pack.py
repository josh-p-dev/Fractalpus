"""PQC-first signed enterprise policy pack loader and <5ms fail-closed evaluator.

Pure Python 3.11+ stdlib ONLY.

Delegates cryptographic signing and verification to
``fractalpus.security.pqc_crypto`` (default: NIST FIPS 205 ``slh-dsa-shake-256f``;
extensible ``ml-dsa-87`` hook; legacy ``ed25519`` blocked under ``pqc_strict=True``).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.security.hook_sandbox_enforcer import (
    HookSandboxPolicy,
    HookSandboxReceipt,
    HookValidationResult,
    run_sandboxed_hook,
    scrub_sandbox_env,
    validate_hook_command,
)
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    KeyPair,
    SignatureEnvelopeV2,
    sign_envelope,
    verify_envelope,
)
from fractalpus.security.standing_authority_verifier import (
    AuthorityDecision,
    AuthorityManifest,
    StandingAuthorityVerifier,
    verify_authority_manifest,
)

POLICY_SCHEMA_VERSION: Final[str] = "org-policy-pack.v1"

# Fail-closed error codes
ERR_POLICY_PACK_DENIED: Final[str] = "POLICY_PACK_DENIED"
ERR_POLICY_SIGNATURE_INVALID: Final[str] = "POLICY_SIGNATURE_INVALID"
ERR_POLICY_EXPIRED: Final[str] = "POLICY_EXPIRED"
ERR_POLICY_SYMLINK_ESCAPE: Final[str] = "POLICY_SYMLINK_ESCAPE"
ERR_POLICY_PATH_OUTSIDE_ROOT: Final[str] = "POLICY_PATH_OUTSIDE_ROOT"
ERR_POLICY_MALFORMED: Final[str] = "POLICY_MALFORMED"
ERR_POLICY_NOT_FOUND: Final[str] = "POLICY_NOT_FOUND"
ERR_POLICY_UNTRUSTED_KEY: Final[str] = "POLICY_UNTRUSTED_KEY"


class PolicyPackError(ValueError):
    """Structured fail-closed error raised when loading or verifying a policy pack."""

    def __init__(self, error_code: str, detail: str) -> None:
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"{error_code}: {detail}")


@dataclass(frozen=True, slots=True)
class PolicyEvaluationReceipt:
    """Structured receipt emitted by policy pack evaluation."""

    allowed: bool
    error_code: str | None
    reason: str
    target: str
    kind: str
    policy_key_id: str | None
    cached: bool
    eval_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "error_code": self.error_code,
            "reason": self.reason,
            "target": self.target,
            "kind": self.kind,
            "policy_key_id": self.policy_key_id,
            "cached": self.cached,
            "eval_ms": round(self.eval_ms, 4),
        }


def _normalize_str_tuple(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (list, tuple)):
        return tuple(str(v).strip() for v in values if str(v).strip())
    raise PolicyPackError(ERR_POLICY_MALFORMED, "Expected a sequence of strings")


def _normalize_host(host: str) -> str:
    cleaned = host.strip().lower()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in cleaned and not cleaned.startswith("["):
        cleaned = cleaned.split(":", 1)[0]
    return cleaned.rstrip(".")


def _parse_iso_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyPackError(ERR_POLICY_EXPIRED, "Missing or empty expires_utc")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PolicyPackError(ERR_POLICY_EXPIRED, f"Malformed expires_utc: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired(expires_utc: str, now_utc: datetime | None = None) -> tuple[bool, str]:
    exp = _parse_iso_utc(expires_utc)
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    if now >= exp:
        return True, f"Policy expired at {exp.isoformat()} (now={now.isoformat()})"
    return False, ""


def _host_matches(host: str, pattern: str) -> bool:
    norm_host = _normalize_host(host)
    norm_pat = _normalize_host(pattern)
    if not norm_host or not norm_pat:
        return False
    if norm_pat.startswith("*."):
        suffix = norm_pat[2:]
        return norm_host == suffix or norm_host.endswith("." + suffix)
    return norm_host == norm_pat


def canonical_policy_payload(data: Mapping[str, Any]) -> bytes:
    """Return canonical UTF-8 JSON bytes for all signed policy fields."""
    payload = {
        "schema_version": str(data.get("schema_version", POLICY_SCHEMA_VERSION)),
        "allowed_models": list(_normalize_str_tuple(data.get("allowed_models", ()))),
        "denied_models": list(_normalize_str_tuple(data.get("denied_models", ()))),
        "egress_allowlist": list(_normalize_str_tuple(data.get("egress_allowlist", ()))),
        "egress_denylist": list(_normalize_str_tuple(data.get("egress_denylist", ()))),
        "require_airlock": bool(data.get("require_airlock", False)),
        "spend_gates": data.get("spend_gates"),
        "max_spend_usd": data.get("max_spend_usd"),
        "expires_utc": str(data.get("expires_utc", "")),
        "key_id": str(data.get("key_id", "")),
        "alg": str(data.get("alg", DEFAULT_PQC_ALG)).strip().lower(),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class OrgPolicyPackV1:
    """Signed enterprise policy pack (org-policy-pack.v1)."""

    schema_version: str = POLICY_SCHEMA_VERSION
    allowed_models: tuple[str, ...] = ()
    denied_models: tuple[str, ...] = ()
    egress_allowlist: tuple[str, ...] = ()
    egress_denylist: tuple[str, ...] = ()
    require_airlock: bool = False
    spend_gates: dict[str, Any] | None = None
    max_spend_usd: float | None = None
    expires_utc: str = ""
    key_id: str = ""
    alg: str = DEFAULT_PQC_ALG
    signature_envelope: SignatureEnvelopeV2 | None = None

    def unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "allowed_models": list(self.allowed_models),
            "denied_models": list(self.denied_models),
            "egress_allowlist": list(self.egress_allowlist),
            "egress_denylist": list(self.egress_denylist),
            "require_airlock": self.require_airlock,
            "spend_gates": self.spend_gates,
            "max_spend_usd": self.max_spend_usd,
            "expires_utc": self.expires_utc,
            "key_id": self.key_id,
            "alg": self.alg,
        }

    def canonical_payload_bytes(self) -> bytes:
        return canonical_policy_payload(self.unsigned_dict())

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_dict()
        data["signature_envelope"] = (
            self.signature_envelope.to_dict() if self.signature_envelope is not None else None
        )
        return data

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OrgPolicyPackV1:
        if not isinstance(data, Mapping):
            raise PolicyPackError(ERR_POLICY_MALFORMED, "Policy pack must be a JSON object")
        schema = str(data.get("schema_version", ""))
        if schema != POLICY_SCHEMA_VERSION:
            raise PolicyPackError(
                ERR_POLICY_MALFORMED,
                f"Unsupported policy schema_version: {schema!r}",
            )
        raw_env = data.get("signature_envelope")
        env: SignatureEnvelopeV2 | None = None
        if raw_env is not None:
            if isinstance(raw_env, SignatureEnvelopeV2):
                env = raw_env
            elif isinstance(raw_env, dict):
                try:
                    env = SignatureEnvelopeV2.from_dict(raw_env)
                except (TypeError, ValueError) as exc:
                    raise PolicyPackError(
                        ERR_POLICY_MALFORMED, f"Malformed signature_envelope: {exc}"
                    ) from exc
            else:
                raise PolicyPackError(
                    ERR_POLICY_MALFORMED, "signature_envelope must be an object"
                )
        max_spend_raw = data.get("max_spend_usd")
        max_spend: float | None = None
        if max_spend_raw is not None:
            if isinstance(max_spend_raw, bool) or not isinstance(max_spend_raw, (int, float)):
                raise PolicyPackError(
                    ERR_POLICY_MALFORMED, "max_spend_usd must be numeric or null"
                )
            max_spend = float(max_spend_raw)
        spend_gates_raw = data.get("spend_gates")
        if spend_gates_raw is not None and not isinstance(spend_gates_raw, dict):
            raise PolicyPackError(
                ERR_POLICY_MALFORMED, "spend_gates must be an object or null"
            )
        return cls(
            schema_version=schema,
            allowed_models=_normalize_str_tuple(data.get("allowed_models", ())),
            denied_models=_normalize_str_tuple(data.get("denied_models", ())),
            egress_allowlist=_normalize_str_tuple(data.get("egress_allowlist", ())),
            egress_denylist=_normalize_str_tuple(data.get("egress_denylist", ())),
            require_airlock=bool(data.get("require_airlock", False)),
            spend_gates=dict(spend_gates_raw) if spend_gates_raw is not None else None,
            max_spend_usd=max_spend,
            expires_utc=str(data.get("expires_utc", "")),
            key_id=str(data.get("key_id", "")),
            alg=str(data.get("alg", DEFAULT_PQC_ALG)).strip().lower(),
            signature_envelope=env,
        )


def _check_symlink_and_containment(path: Path, trusted_root: Path) -> Path:
    """Reject symlinks and any path escaping ``trusted_root`` (fail-closed)."""
    if not trusted_root.exists():
        raise PolicyPackError(
            ERR_POLICY_PATH_OUTSIDE_ROOT,
            "Trusted policy root directory does not exist",
        )
    resolved_root = trusted_root.resolve(strict=True)

    # Check the target itself before following symlinks.
    if os.path.islink(path):
        raise PolicyPackError(
            ERR_POLICY_SYMLINK_ESCAPE,
            f"Policy file must not be a symlink: {path.name}",
        )
    if not path.exists():
        raise PolicyPackError(
            ERR_POLICY_NOT_FOUND,
            f"Policy pack file not found: {path.name}",
        )

    # Walk parents from the policy file up toward trusted_root to catch intermediate symlinks.
    current = path.parent
    abs_root = Path(os.path.abspath(trusted_root))
    while True:
        if os.path.islink(current):
            raise PolicyPackError(
                ERR_POLICY_SYMLINK_ESCAPE,
                "Policy path traverses a symlinked directory",
            )
        abs_cur = Path(os.path.abspath(current))
        if abs_cur == abs_root or abs_cur == abs_cur.parent:
            break
        current = current.parent

    resolved_path = path.resolve(strict=True)
    if not resolved_path.is_relative_to(resolved_root):
        raise PolicyPackError(
            ERR_POLICY_PATH_OUTSIDE_ROOT,
            "Resolved policy path escapes trusted root",
        )
    return resolved_path


def sign_policy_pack(
    pack_data: OrgPolicyPackV1 | Mapping[str, Any],
    keypair: KeyPair,
    *,
    alg: str | None = None,
    pqc_strict: bool = True,
    deterministic: bool = False,
) -> OrgPolicyPackV1:
    """Sign a policy pack with ``keypair`` via ``pqc_crypto.sign_envelope``."""
    base = (
        pack_data.unsigned_dict()
        if isinstance(pack_data, OrgPolicyPackV1)
        else dict(pack_data)
    )
    chosen_alg = str(alg or base.get("alg") or keypair.alg or DEFAULT_PQC_ALG).strip().lower()
    if chosen_alg in DEPRECATED_ALGS and pqc_strict:
        raise PolicyPackError(
            ERR_DEPRECATED_ALG_BLOCKED,
            f"Legacy algorithm {chosen_alg!r} is blocked under pqc_strict=True",
        )
    base["schema_version"] = POLICY_SCHEMA_VERSION
    base["alg"] = chosen_alg
    base["key_id"] = keypair.key_id
    payload_bytes = canonical_policy_payload(base)
    env = sign_envelope(
        payload_bytes,
        keypair,
        alg=chosen_alg,
        pqc_strict=pqc_strict,
        deterministic=deterministic,
    )
    base["signature_envelope"] = env
    return OrgPolicyPackV1.from_dict(base)


def verify_policy_pack(
    pack: OrgPolicyPackV1,
    *,
    trusted_public_keys: Mapping[str, bytes],
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
    now_utc: datetime | None = None,
) -> OrgPolicyPackV1:
    """Verify signature, algorithm policy, key trust, and expiry (fail-closed)."""
    pack_alg = pack.alg.strip().lower()
    if pack_alg in DEPRECATED_ALGS and (pqc_strict or not allow_legacy_ed25519):
        raise PolicyPackError(
            ERR_DEPRECATED_ALG_BLOCKED,
            f"Legacy algorithm {pack_alg!r} is blocked",
        )

    env = pack.signature_envelope
    if env is None:
        raise PolicyPackError(ERR_POLICY_SIGNATURE_INVALID, "Missing signature_envelope")

    env_alg = env.alg.strip().lower()
    if env_alg in DEPRECATED_ALGS and (pqc_strict or not allow_legacy_ed25519):
        raise PolicyPackError(
            ERR_DEPRECATED_ALG_BLOCKED,
            f"Legacy algorithm {env_alg!r} is blocked",
        )
    if env_alg != pack_alg:
        raise PolicyPackError(
            ERR_POLICY_SIGNATURE_INVALID,
            f"Algorithm mismatch between pack ({pack_alg!r}) and envelope ({env_alg!r})",
        )

    pub_key = trusted_public_keys.get(pack.key_id)
    if pub_key is None:
        raise PolicyPackError(
            ERR_POLICY_UNTRUSTED_KEY,
            f"Untrusted or unknown policy key_id: {pack.key_id!r}",
        )

    result = verify_envelope(
        env,
        pub_key,
        payload=pack.canonical_payload_bytes(),
        pqc_strict=pqc_strict,
    )
    if not result.ok:
        if result.error_code == ERR_DEPRECATED_ALG_BLOCKED:
            raise PolicyPackError(ERR_DEPRECATED_ALG_BLOCKED, result.detail or "Blocked alg")
        raise PolicyPackError(
            ERR_POLICY_SIGNATURE_INVALID,
            result.detail or "Signature verification failed",
        )

    expired, reason = _is_expired(pack.expires_utc, now_utc=now_utc)
    if expired:
        raise PolicyPackError(ERR_POLICY_EXPIRED, reason)

    return pack


def load_policy_pack(
    path: Path | str,
    *,
    trusted_root: Path | str,
    trusted_public_keys: Mapping[str, bytes],
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
    now_utc: datetime | None = None,
) -> OrgPolicyPackV1:
    """Safely load and verify an enterprise policy pack from disk."""
    policy_path = Path(path)
    root_path = Path(trusted_root)
    resolved = _check_symlink_and_containment(policy_path, root_path)
    try:
        raw = resolved.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyPackError(ERR_POLICY_MALFORMED, f"Failed to parse policy JSON: {exc}") from exc
    pack = OrgPolicyPackV1.from_dict(parsed)
    return verify_policy_pack(
        pack,
        trusted_public_keys=trusted_public_keys,
        pqc_strict=pqc_strict,
        allow_legacy_ed25519=allow_legacy_ed25519,
        now_utc=now_utc,
    )


class PolicyPackEvaluator:
    """Cached <5ms fail-closed evaluator for signed enterprise policy packs."""

    def __init__(
        self,
        path: Path | str,
        *,
        trusted_root: Path | str,
        trusted_public_keys: Mapping[str, bytes],
        pqc_strict: bool = True,
        allow_legacy_ed25519: bool = False,
    ) -> None:
        self._path = Path(path)
        self._trusted_root = Path(trusted_root)
        self._trusted_public_keys = dict(trusted_public_keys)
        self._pqc_strict = pqc_strict
        self._allow_legacy_ed25519 = allow_legacy_ed25519
        self._cache_key: tuple[str, int, int, int, bool, bool] | None = None
        self._cached_pack: OrgPolicyPackV1 | None = None

    def _get_pack(self, *, now_utc: datetime | None = None) -> tuple[OrgPolicyPackV1, bool]:
        resolved = _check_symlink_and_containment(self._path, self._trusted_root)
        st = resolved.stat()
        key = (
            str(resolved),
            st.st_mtime_ns,
            st.st_size,
            st.st_ino,
            self._pqc_strict,
            self._allow_legacy_ed25519,
        )
        if self._cached_pack is not None and self._cache_key == key:
            expired, reason = _is_expired(self._cached_pack.expires_utc, now_utc=now_utc)
            if expired:
                raise PolicyPackError(ERR_POLICY_EXPIRED, reason)
            return self._cached_pack, True

        pack = load_policy_pack(
            self._path,
            trusted_root=self._trusted_root,
            trusted_public_keys=self._trusted_public_keys,
            pqc_strict=self._pqc_strict,
            allow_legacy_ed25519=self._allow_legacy_ed25519,
            now_utc=now_utc,
        )
        self._cache_key = key
        self._cached_pack = pack
        return pack, False

    def evaluate_model(
        self,
        model_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> PolicyEvaluationReceipt:
        t0 = time.perf_counter()
        target = model_id.strip()
        try:
            pack, cached = self._get_pack(now_utc=now_utc)
        except PolicyPackError as exc:
            return PolicyEvaluationReceipt(
                allowed=False,
                error_code=exc.error_code,
                reason=exc.detail,
                target=target,
                kind="model",
                policy_key_id=None,
                cached=False,
                eval_ms=(time.perf_counter() - t0) * 1000.0,
            )

        norm_target = target.lower()
        denied = {m.lower() for m in pack.denied_models}
        if norm_target in denied:
            return PolicyEvaluationReceipt(
                allowed=False,
                error_code=ERR_POLICY_PACK_DENIED,
                reason=f"Model {target!r} is explicitly denied by policy pack",
                target=target,
                kind="model",
                policy_key_id=pack.key_id,
                cached=cached,
                eval_ms=(time.perf_counter() - t0) * 1000.0,
            )

        allowed_set = {m.lower() for m in pack.allowed_models}
        if allowed_set and norm_target not in allowed_set:
            return PolicyEvaluationReceipt(
                allowed=False,
                error_code=ERR_POLICY_PACK_DENIED,
                reason=f"Model {target!r} is not in policy allowed_models",
                target=target,
                kind="model",
                policy_key_id=pack.key_id,
                cached=cached,
                eval_ms=(time.perf_counter() - t0) * 1000.0,
            )

        return PolicyEvaluationReceipt(
            allowed=True,
            error_code=None,
            reason="Allowed by policy pack",
            target=target,
            kind="model",
            policy_key_id=pack.key_id,
            cached=cached,
            eval_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def evaluate_egress_host(
        self,
        host: str,
        *,
        now_utc: datetime | None = None,
    ) -> PolicyEvaluationReceipt:
        t0 = time.perf_counter()
        target = _normalize_host(host)
        try:
            pack, cached = self._get_pack(now_utc=now_utc)
        except PolicyPackError as exc:
            return PolicyEvaluationReceipt(
                allowed=False,
                error_code=exc.error_code,
                reason=exc.detail,
                target=target,
                kind="egress_host",
                policy_key_id=None,
                cached=False,
                eval_ms=(time.perf_counter() - t0) * 1000.0,
            )

        for pat in pack.egress_denylist:
            if _host_matches(target, pat):
                return PolicyEvaluationReceipt(
                    allowed=False,
                    error_code=ERR_POLICY_PACK_DENIED,
                    reason=f"Egress host {target!r} is explicitly denied by policy pack",
                    target=target,
                    kind="egress_host",
                    policy_key_id=pack.key_id,
                    cached=cached,
                    eval_ms=(time.perf_counter() - t0) * 1000.0,
                )

        if pack.egress_allowlist and not any(
            _host_matches(target, pat) for pat in pack.egress_allowlist
        ):
            return PolicyEvaluationReceipt(
                allowed=False,
                error_code=ERR_POLICY_PACK_DENIED,
                reason=f"Egress host {target!r} is not in policy egress_allowlist",
                target=target,
                kind="egress_host",
                policy_key_id=pack.key_id,
                cached=cached,
                eval_ms=(time.perf_counter() - t0) * 1000.0,
            )

        return PolicyEvaluationReceipt(
            allowed=True,
            error_code=None,
            reason="Allowed by policy pack",
            target=target,
            kind="egress_host",
            policy_key_id=pack.key_id,
            cached=cached,
            eval_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def evaluate_standing_authority(
        self,
        action: str,
        manifest: AuthorityManifest | Mapping[str, Any] | str | None,
        *,
        command: str = "",
        target_path: str = "",
        metadata: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> AuthorityDecision:
        """Evaluate *action* against immutable hard walls and a PQC-signed manifest."""
        verifier = StandingAuthorityVerifier(
            self._trusted_public_keys,
            pqc_strict=self._pqc_strict,
        )
        return verifier.evaluate(
            action,
            manifest,
            command=command,
            target_path=target_path,
            metadata=metadata,
            now_utc=now_utc,
        )

    def build_hook_sandbox_policy(
        self,
        *,
        allowed_roots: Sequence[str] = (),
        forbidden_path_patterns: Sequence[str] | None = None,
        secret_env_patterns: Sequence[str] | None = None,
        env_allowlist: Sequence[str] = (),
        timeout_seconds: float = 30.0,
        memory_limit_bytes: int | None = None,
        now_utc: datetime | None = None,
    ) -> HookSandboxPolicy:
        """Verify the signed policy pack fail-closed and build a ``HookSandboxPolicy``."""
        self._get_pack(now_utc=now_utc)
        kwargs: dict[str, Any] = {
            "allowed_roots": tuple(allowed_roots),
            "env_allowlist": tuple(env_allowlist),
            "timeout_seconds": timeout_seconds,
            "memory_limit_bytes": memory_limit_bytes,
        }
        if forbidden_path_patterns is not None:
            kwargs["forbidden_path_patterns"] = tuple(forbidden_path_patterns)
        if secret_env_patterns is not None:
            kwargs["secret_env_patterns"] = tuple(secret_env_patterns)
        return HookSandboxPolicy(**kwargs)

    def evaluate_hook_command(
        self,
        command: Sequence[str] | str,
        *,
        policy: HookSandboxPolicy | None = None,
        cwd: Path | str | None = None,
        now_utc: datetime | None = None,
    ) -> HookValidationResult:
        """Verify the signed policy pack fail-closed and validate *command*."""
        try:
            self._get_pack(now_utc=now_utc)
        except PolicyPackError as exc:
            return HookValidationResult(
                allowed=False,
                error_code=exc.error_code,
                reason=exc.detail,
                command=(command,) if isinstance(command, str) else tuple(command),
                cwd=str(cwd) if cwd is not None else None,
            )
        return validate_hook_command(command, policy or HookSandboxPolicy(), cwd=cwd)

    def run_sandboxed_hook(
        self,
        command: Sequence[str] | str,
        *,
        policy: HookSandboxPolicy | None = None,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        input_data: str | None = None,
        now_utc: datetime | None = None,
    ) -> HookSandboxReceipt:
        """Verify the signed policy pack fail-closed and execute *command* in the sandbox."""
        t0 = time.perf_counter()
        started_utc = datetime.now(timezone.utc).isoformat()
        try:
            self._get_pack(now_utc=now_utc)
        except PolicyPackError as exc:
            finished_utc = datetime.now(timezone.utc).isoformat()
            return HookSandboxReceipt(
                allowed=False,
                ok=False,
                error_code=exc.error_code,
                reason=exc.detail,
                command=(command,) if isinstance(command, str) else tuple(command),
                cwd=str(cwd) if cwd is not None else None,
                returncode=None,
                stdout="",
                stderr="",
                timed_out=False,
                memory_exceeded=False,
                peak_rss_bytes=None,
                scrubbed_env_keys=(),
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                started_utc=started_utc,
                finished_utc=finished_utc,
            )
        return run_sandboxed_hook(
            command,
            policy or HookSandboxPolicy(),
            cwd=cwd,
            env=env,
            input_data=input_data,
        )


def evaluate_hook_sandbox(
    command: Sequence[str] | str,
    policy: HookSandboxPolicy | None = None,
    *,
    cwd: Path | str | None = None,
) -> HookValidationResult:
    """Validate *command* against *policy* via ``validate_hook_command``."""
    return validate_hook_command(command, policy or HookSandboxPolicy(), cwd=cwd)


def evaluate_standing_authority(
    action: str,
    manifest: AuthorityManifest | Mapping[str, Any] | str | None,
    *,
    trusted_public_keys: Mapping[str, bytes],
    command: str = "",
    target_path: str = "",
    metadata: Mapping[str, Any] | None = None,
    pqc_strict: bool = True,
    now_utc: datetime | None = None,
) -> AuthorityDecision:
    """Evaluate *action* against immutable hard walls and a PQC-signed manifest."""
    verifier = StandingAuthorityVerifier(
        trusted_public_keys,
        pqc_strict=pqc_strict,
    )
    return verifier.evaluate(
        action,
        manifest,
        command=command,
        target_path=target_path,
        metadata=metadata,
        now_utc=now_utc,
    )


def verify_policy_pack_cnsa20(
    pack: OrgPolicyPackV1 | Mapping[str, Any],
    *,
    trusted_public_keys: Mapping[str, bytes],
    declared_digest_alg: str | None = None,
    expected_payload_sha384: str | None = None,
    reason: str | None = None,
    require_reason: bool = False,
    max_ttl_seconds: float | None = None,
    now_utc: datetime | None = None,
    pqc_strict: bool = True,
) -> Any:
    """Verify an ``OrgPolicyPackV1`` bundle against CNSA 2.0 integrity & expiry rules."""
    from fractalpus.security.policy_pack_pqc_verifier import verify_policy_pack_pqc

    return verify_policy_pack_pqc(
        pack,
        trusted_public_keys=trusted_public_keys,
        declared_digest_alg=declared_digest_alg,
        expected_payload_sha384=expected_payload_sha384,
        reason=reason,
        require_reason=require_reason,
        max_ttl_seconds=max_ttl_seconds,
        now_utc=now_utc,
        pqc_strict=pqc_strict,
    )


__all__ = [
    "ERR_DEPRECATED_ALG_BLOCKED",
    "ERR_POLICY_EXPIRED",
    "ERR_POLICY_MALFORMED",
    "ERR_POLICY_NOT_FOUND",
    "ERR_POLICY_PACK_DENIED",
    "ERR_POLICY_PATH_OUTSIDE_ROOT",
    "ERR_POLICY_SIGNATURE_INVALID",
    "ERR_POLICY_SYMLINK_ESCAPE",
    "ERR_POLICY_UNTRUSTED_KEY",
    "POLICY_SCHEMA_VERSION",
    "AuthorityDecision",
    "AuthorityManifest",
    "HookSandboxPolicy",
    "HookSandboxReceipt",
    "HookValidationResult",
    "OrgPolicyPackV1",
    "PolicyEvaluationReceipt",
    "PolicyPackError",
    "PolicyPackEvaluator",
    "StandingAuthorityVerifier",
    "canonical_policy_payload",
    "evaluate_hook_sandbox",
    "evaluate_standing_authority",
    "load_policy_pack",
    "run_sandboxed_hook",
    "scrub_sandbox_env",
    "sign_policy_pack",
    "validate_hook_command",
    "verify_authority_manifest",
    "verify_policy_pack",
    "verify_policy_pack_cnsa20",
]
