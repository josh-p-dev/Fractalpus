"""Sovereign Yin-Yang Portal (Python S0/S1/S2 bridge).

Mirrors the Blood S0 contract from ``fractalpus-native/sys_ffi/sovereign_portal.blood``
using pure Python 3.10+ stdlib:

- Egress redaction of secrets and local user paths (Windows/macOS/Linux).
- Recursive clock/entropy firewall before canonical SHA-256 hashing.
- 3-outcome perturbation gate (``act`` / ``escalate`` / ``hold``).
- ``Content-Length`` framed JSON-RPC 2.0 encoding/decoding for C-ABI / stdio / pipe transport.
- Tamper-evident SHA-256 receipt chain verification.
- ``SovereignPortalSession`` orchestrating S0 Pre-Gate -> Organ Dispatch -> S0 Post-Verification
  with graceful offline degradation when external API keys or transports are unavailable.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

PortalOutcome = Literal["act", "escalate", "hold"]
PortalOrgan = Literal[
    "blood_s0",
    "jev_s1",
    "deepseek_s2",
    "ephemeral_mind",
    "auto_composer",
    "kokoro_audio",
    "mojo_kernel",
]

PORTAL_OUTCOMES: tuple[PortalOutcome, ...] = ("act", "escalate", "hold")
PORTAL_ORGANS: tuple[PortalOrgan, ...] = (
    "blood_s0",
    "jev_s1",
    "deepseek_s2",
    "ephemeral_mind",
    "auto_composer",
    "kokoro_audio",
    "mojo_kernel",
)

CLOCK_ENTROPY_KEYS: frozenset[str] = frozenset(
    {"timestamp_ns", "wall_clock_ms", "nonce", "random_seed"}
)

REDACTED_SECRET_TOKEN = "<REDACTED_SECRET>"
REDACTED_LOCAL_PATH_TOKEN = "<REDACTED_LOCAL_PATH>"
GENESIS_SHA256 = "0" * 64

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----",
            re.MULTILINE,
        ),
    ),
    (
        "pem_header",
        re.compile(r"-----BEGIN [A-Z0-9 ]+-----"),
    ),
    (
        "openrouter_key",
        re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "sk_key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"),
    ),
    (
        "github_pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    ),
    (
        "github_classic",
        re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    ),
    (
        "slack_bot_token",
        re.compile(r"\bxoxb-[0-9A-Za-z-]{10,}\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    ),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows_user_path",
        re.compile(r"""[A-Za-z]:\\Users\\[^\s"'`,;)}\]]+""", re.IGNORECASE),
    ),
    (
        "windows_user_path_posix_sep",
        re.compile(r"""[A-Za-z]:/Users/[^\s"'`,;)}\]]+""", re.IGNORECASE),
    ),
    (
        "macos_user_path",
        re.compile(r"""(?<![A-Za-z0-9_])/Users/[^/\s"'`,;)}\]]+(?:/[^\s"'`,;)}\]]*)?"""),
    ),
    (
        "linux_home_path",
        re.compile(r"""(?<![A-Za-z0-9_])/home/[^/\s"'`,;)}\]]+(?:/[^\s"'`,;)}\]]*)?"""),
    ),
)


@dataclass(frozen=True)
class RedactionResult:
    """Outcome of Blood S0 egress secret and local-path redaction."""

    redacted_text: str
    secret_count: int
    local_path_count: int
    matched_categories: tuple[str, ...] = ()

    @property
    def total_redactions(self) -> int:
        return self.secret_count + self.local_path_count


def redact_egress_payload(text: str) -> RedactionResult:
    """Strip secrets and local user paths from text before egress or logging."""
    if not isinstance(text, str):
        raise TypeError(f"Expected str for redact_egress_payload, got {type(text).__name__}")

    current = text
    secret_count = 0
    local_path_count = 0
    categories: list[str] = []

    for category, pattern in _SECRET_PATTERNS:
        current, n = pattern.subn(REDACTED_SECRET_TOKEN, current)
        if n > 0:
            secret_count += n
            categories.append(category)

    for category, pattern in _LOCAL_PATH_PATTERNS:
        current, n = pattern.subn(REDACTED_LOCAL_PATH_TOKEN, current)
        if n > 0:
            local_path_count += n
            categories.append(category)

    return RedactionResult(
        redacted_text=current,
        secret_count=secret_count,
        local_path_count=local_path_count,
        matched_categories=tuple(categories),
    )


def _redact_structure(value: Any) -> tuple[Any, int, int]:
    """Recursively redact all string values inside a JSON-compatible structure."""
    if isinstance(value, str):
        res = redact_egress_payload(value)
        return res.redacted_text, res.secret_count, res.local_path_count
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        sec_total = 0
        path_total = 0
        for k, v in value.items():
            rk, sk, pk = _redact_structure(str(k))
            rv, sv, pv = _redact_structure(v)
            out[rk] = rv
            sec_total += sk + sv
            path_total += pk + pv
        return out, sec_total, path_total
    if isinstance(value, (list, tuple)):
        out_list: list[Any] = []
        sec_total = 0
        path_total = 0
        for item in value:
            ri, si, pi = _redact_structure(item)
            out_list.append(ri)
            sec_total += si
            path_total += pi
        return out_list, sec_total, path_total
    return value, 0, 0


def strip_clock_entropy(payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Recursively strip wall-clock and entropy keys before canonical hashing."""
    if not isinstance(payload, Mapping):
        raise TypeError(f"Expected Mapping for strip_clock_entropy, got {type(payload).__name__}")

    stripped: list[str] = []

    def _walk(obj: Any, prefix: str) -> Any:
        if isinstance(obj, Mapping):
            cleaned: dict[str, Any] = {}
            for k, v in obj.items():
                key_str = str(k)
                dotted = f"{prefix}.{key_str}" if prefix else key_str
                if key_str in CLOCK_ENTROPY_KEYS:
                    stripped.append(dotted)
                    continue
                cleaned[key_str] = _walk(v, dotted)
            return cleaned
        if isinstance(obj, list):
            return [_walk(item, f"{prefix}[{idx}]") for idx, item in enumerate(obj)]
        if isinstance(obj, tuple):
            return [_walk(item, f"{prefix}[{idx}]") for idx, item in enumerate(obj)]
        return obj

    result = _walk(payload, "")
    return result, stripped


def _is_valid_unit_score(value: Any) -> bool:
    """Return True iff value is a finite real number in [0.0, 1.0] (rejecting bools)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return not (math.isnan(fval) or math.isinf(fval)) and 0.0 <= fval <= 1.0


def evaluate_perturbation_gate(
    confidence: float | None,
    disagreement: float | None,
    perturbation_delta: float | None,
    secret_redacted_count: int = 0,
) -> PortalOutcome:
    """Evaluate the 3-outcome Blood S0 perturbation gate.

    Fails closed to ``"hold"`` whenever any score is missing, non-numeric, ``bool``,
    ``NaN``, ``Inf``, or outside ``[0.0, 1.0]``.

    - ``"hold"`` if ``confidence < 0.50`` or ``perturbation_delta > 0.25`` or ``disagreement > 0.35``
    - ``"escalate"`` if ``confidence < 0.80`` or ``perturbation_delta > 0.10`` or
      ``disagreement > 0.15`` or ``secret_redacted_count > 0``
    - ``"act"`` otherwise.
    """
    if not (
        _is_valid_unit_score(confidence)
        and _is_valid_unit_score(disagreement)
        and _is_valid_unit_score(perturbation_delta)
    ):
        return "hold"
    if (
        isinstance(secret_redacted_count, bool)
        or not isinstance(secret_redacted_count, int)
        or secret_redacted_count < 0
    ):
        return "hold"

    conf = float(confidence)
    dis = float(disagreement)
    delta = float(perturbation_delta)

    if conf < 0.50 or delta > 0.25 or dis > 0.35:
        return "hold"
    if conf < 0.80 or delta > 0.10 or dis > 0.15 or secret_redacted_count > 0:
        return "escalate"
    return "act"


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode_jsonrpc_frame(method: str, params: Mapping[str, Any], frame_id: int) -> bytes:
    """Encode a JSON-RPC 2.0 request with ``Content-Length: N\\r\\n\\r\\n`` framing."""
    if not isinstance(method, str) or not method:
        raise ValueError("JSON-RPC method must be a non-empty string")
    if not isinstance(params, Mapping):
        raise TypeError("JSON-RPC params must be a Mapping")
    body = _canonical_json_bytes(
        {
            "jsonrpc": "2.0",
            "id": frame_id,
            "method": method,
            "params": dict(params),
        }
    )
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def decode_jsonrpc_frame(raw: bytes) -> dict[str, Any]:
    """Decode a ``Content-Length: N\\r\\n\\r\\n<json>`` framed JSON-RPC 2.0 message."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f"Expected bytes for decode_jsonrpc_frame, got {type(raw).__name__}")
    sep = b"\r\n\r\n"
    idx = raw.find(sep)
    if idx < 0:
        raise ValueError("Missing CRLFCRLF header terminator in JSON-RPC frame")

    header_block = raw[:idx].decode("ascii", errors="strict")
    content_length: int | None = None
    for line in header_block.split("\r\n"):
        if not line.strip():
            continue
        if ":" not in line:
            raise ValueError(f"Malformed JSON-RPC header line: {line!r}")
        name, val = line.split(":", 1)
        if name.strip().lower() == "content-length":
            try:
                content_length = int(val.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid Content-Length value: {val!r}") from exc

    if content_length is None or content_length < 0:
        raise ValueError("Missing or negative Content-Length header")

    body = raw[idx + len(sep) :]
    if len(body) != content_length:
        raise ValueError(
            f"JSON-RPC Content-Length mismatch: header={content_length}, actual={len(body)}"
        )

    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("JSON-RPC frame body must decode to a JSON object")
    return parsed


@dataclass(frozen=True)
class PortalReceipt:
    """Chained SHA-256 receipt emitted at each Sovereign Portal stage."""

    step_index: int
    stage: str
    organ: str
    outcome: str
    payload_sha256: str
    prev_sha256: str
    receipt_sha256: str
    offline_degraded: bool = False
    stripped_entropy_keys: tuple[str, ...] = ()
    secret_redacted_count: int = 0
    local_path_redacted_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "stage": self.stage,
            "organ": self.organ,
            "outcome": self.outcome,
            "payload_sha256": self.payload_sha256,
            "prev_sha256": self.prev_sha256,
            "receipt_sha256": self.receipt_sha256,
            "offline_degraded": self.offline_degraded,
            "stripped_entropy_keys": list(self.stripped_entropy_keys),
            "secret_redacted_count": self.secret_redacted_count,
            "local_path_redacted_count": self.local_path_redacted_count,
        }


def _compute_receipt_hash(
    *,
    step_index: int,
    stage: str,
    organ: str,
    outcome: str,
    payload_sha256: str,
    prev_sha256: str,
    offline_degraded: bool,
    stripped_entropy_keys: Sequence[str],
    secret_redacted_count: int,
    local_path_redacted_count: int,
) -> str:
    canonical = _canonical_json_bytes(
        {
            "step_index": step_index,
            "stage": stage,
            "organ": organ,
            "outcome": outcome,
            "payload_sha256": payload_sha256,
            "prev_sha256": prev_sha256,
            "offline_degraded": offline_degraded,
            "stripped_entropy_keys": list(stripped_entropy_keys),
            "secret_redacted_count": secret_redacted_count,
            "local_path_redacted_count": local_path_redacted_count,
        }
    )
    return _sha256_hex(canonical)


def verify_receipt_chain(
    receipts: Sequence[PortalReceipt],
    genesis_sha: str = GENESIS_SHA256,
) -> bool:
    """Verify monotonic step indices, hash links, and per-receipt SHA-256 digests."""
    expected_prev = genesis_sha
    for idx, receipt in enumerate(receipts):
        if receipt.step_index != idx:
            return False
        if receipt.prev_sha256 != expected_prev:
            return False
        recomputed = _compute_receipt_hash(
            step_index=receipt.step_index,
            stage=receipt.stage,
            organ=receipt.organ,
            outcome=receipt.outcome,
            payload_sha256=receipt.payload_sha256,
            prev_sha256=receipt.prev_sha256,
            offline_degraded=receipt.offline_degraded,
            stripped_entropy_keys=receipt.stripped_entropy_keys,
            secret_redacted_count=receipt.secret_redacted_count,
            local_path_redacted_count=receipt.local_path_redacted_count,
        )
        if recomputed != receipt.receipt_sha256:
            return False
        expected_prev = receipt.receipt_sha256
    return True


@dataclass(frozen=True)
class PortalRoundTripResult:
    """Full result of a Sovereign Yin-Yang Portal round-trip."""

    organ: PortalOrgan
    outcome: PortalOutcome
    sanitized_request: dict[str, Any]
    sanitized_response: dict[str, Any]
    confidence: float
    disagreement: float
    perturbation_delta: float
    offline_degraded: bool
    degradation_reason: str | None
    secret_redacted_count: int
    local_path_redacted_count: int
    stripped_entropy_keys: tuple[str, ...]
    receipts: tuple[PortalReceipt, ...]
    chain_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ": self.organ,
            "outcome": self.outcome,
            "sanitized_request": self.sanitized_request,
            "sanitized_response": self.sanitized_response,
            "confidence": self.confidence,
            "disagreement": self.disagreement,
            "perturbation_delta": self.perturbation_delta,
            "offline_degraded": self.offline_degraded,
            "degradation_reason": self.degradation_reason,
            "secret_redacted_count": self.secret_redacted_count,
            "local_path_redacted_count": self.local_path_redacted_count,
            "stripped_entropy_keys": list(self.stripped_entropy_keys),
            "receipts": [r.to_dict() for r in self.receipts],
            "chain_verified": self.chain_verified,
        }


OrganHandler = Callable[[dict[str, Any]], Mapping[str, Any]]


class _OfflineOrganError(RuntimeError):
    """Raised internally when an organ cannot run offline and must degrade cleanly."""


def _default_organ_dispatch(organ: PortalOrgan, request: dict[str, Any]) -> Mapping[str, Any]:
    """Built-in organ adapters with honest offline detection."""
    if organ == "blood_s0":
        return {
            "status": "verified",
            "organ": "blood_s0",
            "echo": request,
            "confidence": 0.99,
            "disagreement": 0.0,
            "perturbation_delta": 0.0,
        }
    if organ == "jev_s1":
        if not os.environ.get("JEV_API_KEY"):
            raise _OfflineOrganError("missing_api_key:JEV_API_KEY")
        raise _OfflineOrganError("live_transport_not_configured:jev_s1")
    if organ == "deepseek_s2":
        if not (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")):
            raise _OfflineOrganError("missing_api_key:OPENROUTER_API_KEY")
        raise _OfflineOrganError("live_transport_not_configured:deepseek_s2")
    raise _OfflineOrganError(f"organ_handler_unavailable:{organ}")


class SovereignPortalSession:
    """Orchestrates Blood S0 Pre-Gate -> Organ Dispatch -> Blood S0 Post-Verification."""

    def __init__(
        self,
        *,
        handlers: Mapping[str, OrganHandler] | None = None,
        fail_open: bool = False,
        genesis_sha: str = GENESIS_SHA256,
    ) -> None:
        self._handlers: dict[str, OrganHandler] = dict(handlers or {})
        self.fail_open = fail_open
        self.genesis_sha = genesis_sha
        self._receipts: list[PortalReceipt] = []

    @property
    def receipts(self) -> tuple[PortalReceipt, ...]:
        return tuple(self._receipts)

    def register_handler(self, organ: PortalOrgan, handler: OrganHandler) -> None:
        if organ not in PORTAL_ORGANS:
            raise ValueError(f"Unknown portal organ: {organ!r}")
        self._handlers[organ] = handler

    def _append_receipt(
        self,
        *,
        stage: str,
        organ: str,
        outcome: str,
        payload_obj: Any,
        offline_degraded: bool = False,
        stripped_entropy_keys: Sequence[str] = (),
        secret_redacted_count: int = 0,
        local_path_redacted_count: int = 0,
    ) -> PortalReceipt:
        step_index = len(self._receipts)
        prev_sha = self._receipts[-1].receipt_sha256 if self._receipts else self.genesis_sha
        payload_sha = _sha256_hex(_canonical_json_bytes(payload_obj))
        receipt_sha = _compute_receipt_hash(
            step_index=step_index,
            stage=stage,
            organ=organ,
            outcome=outcome,
            payload_sha256=payload_sha,
            prev_sha256=prev_sha,
            offline_degraded=offline_degraded,
            stripped_entropy_keys=stripped_entropy_keys,
            secret_redacted_count=secret_redacted_count,
            local_path_redacted_count=local_path_redacted_count,
        )
        receipt = PortalReceipt(
            step_index=step_index,
            stage=stage,
            organ=organ,
            outcome=outcome,
            payload_sha256=payload_sha,
            prev_sha256=prev_sha,
            receipt_sha256=receipt_sha,
            offline_degraded=offline_degraded,
            stripped_entropy_keys=tuple(stripped_entropy_keys),
            secret_redacted_count=secret_redacted_count,
            local_path_redacted_count=local_path_redacted_count,
        )
        self._receipts.append(receipt)
        return receipt

    def dispatch(
        self,
        organ: PortalOrgan,
        payload: Mapping[str, Any],
        *,
        fail_open: bool | None = None,
    ) -> PortalRoundTripResult:
        """Execute a full S0 Pre-Gate -> Organ Dispatch -> S0 Post-Verification round-trip."""
        if organ not in PORTAL_ORGANS:
            raise ValueError(f"Unknown portal organ: {organ!r}")

        effective_fail_open = self.fail_open if fail_open is None else fail_open
        start_idx = len(self._receipts)

        # 1. Blood S0 Pre-Gate: clock-entropy firewall + egress redaction + chained receipt
        stripped_req, req_stripped_keys = strip_clock_entropy(payload)
        sanitized_req, req_secrets, req_paths = _redact_structure(stripped_req)
        self._append_receipt(
            stage="pre_gate",
            organ="blood_s0",
            outcome="escalate" if req_secrets > 0 else "act",
            payload_obj=sanitized_req,
            stripped_entropy_keys=req_stripped_keys,
            secret_redacted_count=req_secrets,
            local_path_redacted_count=req_paths,
        )

        # 2. Organ Dispatch (with graceful offline degradation)
        offline_degraded = False
        degradation_reason: str | None = None
        raw_response: Mapping[str, Any]
        try:
            handler = self._handlers.get(organ)
            if handler is not None:
                raw_response = handler(sanitized_req)
            else:
                raw_response = _default_organ_dispatch(organ, sanitized_req)
            if not isinstance(raw_response, Mapping):
                raise TypeError(
                    f"Organ {organ!r} returned {type(raw_response).__name__}, expected Mapping"
                )
        except Exception as exc:
            offline_degraded = True
            degradation_reason = str(exc) or type(exc).__name__
            raw_response = {
                "status": "offline_degraded",
                "organ": organ,
                "reason": degradation_reason,
                "confidence": 0.0,
                "disagreement": 1.0,
                "perturbation_delta": 1.0,
            }

        # Strip clock-entropy fields and redact secrets/paths BEFORE hashing dispatch & final receipts
        stripped_resp, resp_stripped_keys = strip_clock_entropy(raw_response)
        sanitized_resp, resp_secrets, resp_paths = _redact_structure(stripped_resp)

        if offline_degraded:
            degraded_outcome: PortalOutcome = "escalate" if effective_fail_open else "hold"
            self._append_receipt(
                stage="organ_dispatch",
                organ=organ,
                outcome=degraded_outcome,
                payload_obj=sanitized_resp,
                offline_degraded=True,
            )
        else:
            self._append_receipt(
                stage="organ_dispatch",
                organ=organ,
                outcome="act",
                payload_obj=sanitized_resp,
                offline_degraded=False,
            )

        # 3. Blood S0 Post-Verification: perturbation gate (fail-closed on missing/invalid scores)
        total_secrets = req_secrets + resp_secrets
        total_paths = req_paths + resp_paths
        all_stripped_keys = tuple(req_stripped_keys + resp_stripped_keys)

        raw_confidence = sanitized_resp.get("confidence")
        raw_disagreement = sanitized_resp.get("disagreement")
        raw_perturbation_delta = sanitized_resp.get("perturbation_delta")

        confidence = float(raw_confidence) if _is_valid_unit_score(raw_confidence) else 0.0
        disagreement = float(raw_disagreement) if _is_valid_unit_score(raw_disagreement) else 1.0
        perturbation_delta = (
            float(raw_perturbation_delta) if _is_valid_unit_score(raw_perturbation_delta) else 1.0
        )

        if offline_degraded:
            outcome: PortalOutcome = "escalate" if effective_fail_open else "hold"
        else:
            outcome = evaluate_perturbation_gate(
                confidence=raw_confidence,
                disagreement=raw_disagreement,
                perturbation_delta=raw_perturbation_delta,
                secret_redacted_count=total_secrets,
            )

        self._append_receipt(
            stage="post_verify",
            organ="blood_s0",
            outcome=outcome,
            payload_obj={
                "organ": organ,
                "outcome": outcome,
                "response": sanitized_resp,
            },
            offline_degraded=offline_degraded,
            stripped_entropy_keys=resp_stripped_keys,
            secret_redacted_count=resp_secrets,
            local_path_redacted_count=resp_paths,
        )

        chain_ok = verify_receipt_chain(self._receipts, self.genesis_sha)
        if not chain_ok:
            raise RuntimeError("Sovereign Portal receipt chain integrity check failed")

        return PortalRoundTripResult(
            organ=organ,
            outcome=outcome,
            sanitized_request=sanitized_req,
            sanitized_response=sanitized_resp,
            confidence=confidence,
            disagreement=disagreement,
            perturbation_delta=perturbation_delta,
            offline_degraded=offline_degraded,
            degradation_reason=degradation_reason,
            secret_redacted_count=total_secrets,
            local_path_redacted_count=total_paths,
            stripped_entropy_keys=all_stripped_keys,
            receipts=tuple(self._receipts[start_idx:]),
            chain_verified=chain_ok,
        )


__all__ = [
    "CLOCK_ENTROPY_KEYS",
    "GENESIS_SHA256",
    "PORTAL_ORGANS",
    "PORTAL_OUTCOMES",
    "PortalOrgan",
    "PortalOutcome",
    "PortalReceipt",
    "PortalRoundTripResult",
    "REDACTED_LOCAL_PATH_TOKEN",
    "REDACTED_SECRET_TOKEN",
    "RedactionResult",
    "SovereignPortalSession",
    "decode_jsonrpc_frame",
    "encode_jsonrpc_frame",
    "evaluate_perturbation_gate",
    "redact_egress_payload",
    "strip_clock_entropy",
    "verify_receipt_chain",
]
