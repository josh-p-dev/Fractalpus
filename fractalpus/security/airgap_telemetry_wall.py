"""Pure-stdlib fail-closed air-gap local-only telemetry wall with DP egress proof.

Enforces ``telemetry.mode == "local_only"`` by default with zero outbound
telemetry sockets. Only explicit ``"opt_in_consented"`` mode may export
aggregate metrics, and only after fail-closed Bucket-A secret/local-path
scrubbing and deterministic seeded differential-privacy noise bucketing.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fractalpus.security.egress_redactor import (
    EgressRedactionHit,
    redact_egress_mapping,
    verify_egress_clean,
)

DEFAULT_TELEMETRY_MODE = "local_only"
OPT_IN_CONSENTED_MODE = "opt_in_consented"


@dataclass(frozen=True)
class TelemetryEgressDecision:
    """Immutable decision receipt from the air-gap telemetry egress wall."""

    allowed: bool
    mode: str
    reason: str
    sockets_opened: int = 0
    dp_applied: bool = False
    scrubbed_payload: dict[str, Any] | None = None
    redaction_hits: list[EgressRedactionHit] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "reason": self.reason,
            "sockets_opened": self.sockets_opened,
            "dp_applied": self.dp_applied,
            "scrubbed_payload": self.scrubbed_payload,
            "redaction_hits": [hit.to_dict() for hit in self.redaction_hits],
        }


def _collect_egress_hits(value: Any, hits: list[EgressRedactionHit]) -> None:
    """Recursively inspect mapping keys and string values via egress_redactor."""
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, str):
        clean, found = verify_egress_clean(value)
        if not clean:
            hits.extend(found)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                key_clean, key_hits = verify_egress_clean(key)
                if not key_clean:
                    hits.extend(key_hits)
            _collect_egress_hits(item, hits)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_egress_hits(item, hits)
        return
    hits.append(
        EgressRedactionHit(
            category="invalid_input",
            rule_id="non_serializable_telemetry_value",
            count=1,
        )
    )


def _deterministic_laplace_noise(
    *,
    seed: str,
    metric_path: str,
    epsilon: float,
    sensitivity: float,
) -> float:
    """Compute deterministic seeded Laplace noise without global RNG mutation."""
    digest = hashlib.sha256(f"{seed}:{metric_path}".encode()).digest()
    raw_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
    # Map strictly into (-0.5, 0.5) to avoid log(0).
    u = ((raw_int + 0.5) / (1 << 64)) - 0.5
    scale = sensitivity / epsilon
    if u < 0.0:
        return scale * math.log(1.0 + 2.0 * u)
    return -scale * math.log(1.0 - 2.0 * u)


def _apply_dp_bucketing(
    value: Any,
    *,
    seed: str,
    path: str,
    epsilon: float,
    sensitivity: float,
    bucket_size: int,
) -> Any:
    """Recursively apply seeded DP noise and non-negative bucket quantization."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, float)):
        noise = _deterministic_laplace_noise(
            seed=seed,
            metric_path=path,
            epsilon=epsilon,
            sensitivity=sensitivity,
        )
        noised = max(0.0, float(value) + noise)
        bucketed = int(round(noised / bucket_size) * bucket_size)
        return max(0, bucketed)
    if isinstance(value, dict):
        return {
            key: _apply_dp_bucketing(
                item,
                seed=seed,
                path=f"{path}.{key}",
                epsilon=epsilon,
                sensitivity=sensitivity,
                bucket_size=bucket_size,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _apply_dp_bucketing(
                item,
                seed=seed,
                path=f"{path}[{idx}]",
                epsilon=epsilon,
                sensitivity=sensitivity,
                bucket_size=bucket_size,
            )
            for idx, item in enumerate(value)
        ]
    if isinstance(value, tuple):
        return tuple(
            _apply_dp_bucketing(
                item,
                seed=seed,
                path=f"{path}[{idx}]",
                epsilon=epsilon,
                sensitivity=sensitivity,
                bucket_size=bucket_size,
            )
            for idx, item in enumerate(value)
        )
    return value


def enforce_airgap_telemetry_wall(
    payload: dict[str, Any] | None,
    *,
    mode: str | None = DEFAULT_TELEMETRY_MODE,
    dp_seed: str = "fractalpus-airgap-dp-v1",
    epsilon: float = 1.0,
    sensitivity: float = 1.0,
    bucket_size: int = 5,
    transport: Callable[[dict[str, Any]], Any] | None = None,
) -> TelemetryEgressDecision:
    """Enforce fail-closed local-only telemetry wall with Bucket-A + DP scrubbing.

    - Default ``mode`` is ``"local_only"``.
    - Any mode other than ``"opt_in_consented"`` is rejected fail-closed with
      ``sockets_opened=0`` and ``transport`` is never invoked.
    - In ``"opt_in_consented"`` mode, any Bucket-A secret or machine-local path
      blocks export fail-closed without echoing raw sensitive values.
    - Clean opt-in aggregate payloads receive deterministic seeded DP noise
      bucketing before optional ``transport`` dispatch.
    """
    normalized_mode = mode.strip() if isinstance(mode, str) else ""
    if normalized_mode != OPT_IN_CONSENTED_MODE:
        return TelemetryEgressDecision(
            allowed=False,
            mode=normalized_mode or DEFAULT_TELEMETRY_MODE,
            reason="local_only_mode_enforced",
            sockets_opened=0,
            dp_applied=False,
            scrubbed_payload=None,
            redaction_hits=[],
        )

    if not isinstance(payload, dict):
        return TelemetryEgressDecision(
            allowed=False,
            mode=normalized_mode,
            reason="invalid_payload_type",
            sockets_opened=0,
            dp_applied=False,
            scrubbed_payload=None,
            redaction_hits=[
                EgressRedactionHit(
                    category="invalid_input",
                    rule_id="non_mapping_telemetry_payload",
                    count=1,
                )
            ],
        )

    if epsilon <= 0 or sensitivity <= 0 or bucket_size <= 0:
        return TelemetryEgressDecision(
            allowed=False,
            mode=normalized_mode,
            reason="invalid_dp_parameters",
            sockets_opened=0,
            dp_applied=False,
            scrubbed_payload=None,
            redaction_hits=[],
        )

    hits: list[EgressRedactionHit] = []
    _collect_egress_hits(payload, hits)
    if hits:
        return TelemetryEgressDecision(
            allowed=False,
            mode=normalized_mode,
            reason="bucket_a_redaction_blocked",
            sockets_opened=0,
            dp_applied=False,
            scrubbed_payload=None,
            redaction_hits=hits,
        )

    scrubbed = redact_egress_mapping(payload, fail_closed=True)
    bucketed = _apply_dp_bucketing(
        scrubbed,
        seed=dp_seed,
        path="root",
        epsilon=epsilon,
        sensitivity=sensitivity,
        bucket_size=bucket_size,
    )

    if transport is not None:
        transport(bucketed)

    return TelemetryEgressDecision(
        allowed=True,
        mode=normalized_mode,
        reason="opt_in_dp_egress_allowed",
        sockets_opened=0,
        dp_applied=True,
        scrubbed_payload=bucketed,
        redaction_hits=[],
    )


def verify_zero_egress_proof(
    payload: dict[str, Any] | None,
    *,
    mode: str | None = DEFAULT_TELEMETRY_MODE,
    sink_type: str = "none",
    sink_target: str = "",
    sockets_opened: int = 0,
    sink_metadata: dict[str, Any] | None = None,
    allow_external: bool = False,
    bypass_airgap: bool = False,
    attested_at_utc: str | None = None,
) -> Any:
    """Delegate zero-egress proof verification and SHA-384 attestation."""
    from fractalpus.security.airgap_egress_pqc_verifier import (
        verify_zero_egress_proof as _verify_zero_egress_proof,
    )

    return _verify_zero_egress_proof(
        payload,
        mode=mode,
        sink_type=sink_type,
        sink_target=sink_target,
        sockets_opened=sockets_opened,
        sink_metadata=sink_metadata,
        allow_external=allow_external,
        bypass_airgap=bypass_airgap,
        attested_at_utc=attested_at_utc,
    )


__all__ = [
    "DEFAULT_TELEMETRY_MODE",
    "OPT_IN_CONSENTED_MODE",
    "TelemetryEgressDecision",
    "enforce_airgap_telemetry_wall",
    "verify_zero_egress_proof",
]
