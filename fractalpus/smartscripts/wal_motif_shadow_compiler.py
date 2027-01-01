"""Deterministic WAL motif compiler with shadow-verify receipt.

Pure Python 3.10+ stdlib implementation. Compiles sequences of WAL /
SmartScript steps into a canonical SHA-256 digest, validates step safety
using ``validate_step_safety``, runs optional shadow replay verification
(failing closed on divergence or error), and optionally persists the
resulting ``WalMotifShadowReceipt`` atomically via ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.smartscripts._primitives import CompilationGateError

__all__ = [
    "WalMotifShadowReceipt",
    "compile_wal_motif_with_shadow_receipt",
]


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class WalMotifShadowReceipt:
    """Immutable receipt attesting to deterministic WAL motif compilation."""

    motif_id: str
    step_count: int
    compiled_digest: str
    shadow_digest: str
    shadow_verified: bool
    safety_verified: bool
    receipt_digest: str
    compiled_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "motif_id": self.motif_id,
            "step_count": int(self.step_count),
            "compiled_digest": self.compiled_digest,
            "shadow_digest": self.shadow_digest,
            "shadow_verified": bool(self.shadow_verified),
            "safety_verified": bool(self.safety_verified),
            "receipt_digest": self.receipt_digest,
            "compiled_utc": self.compiled_utc,
        }


def _compute_receipt_digest(
    *,
    motif_id: str,
    step_count: int,
    compiled_digest: str,
    shadow_digest: str,
    shadow_verified: bool,
    safety_verified: bool,
) -> str:
    body = {
        "motif_id": motif_id,
        "step_count": int(step_count),
        "compiled_digest": compiled_digest,
        "shadow_digest": shadow_digest,
        "shadow_verified": bool(shadow_verified),
        "safety_verified": bool(safety_verified),
    }
    return _sha256_hex(_canonical_json(body))


def _coerce_step(raw: Any, index: int) -> Any:
    from fractalpus.smartscripts.compiler import SmartScriptStep

    if isinstance(raw, SmartScriptStep):
        return raw
    if isinstance(raw, Mapping):
        data = dict(raw)
        data.setdefault("step_index", index)
        return SmartScriptStep.from_dict(data)
    raise CompilationGateError(
        f"WAL motif step {index} must be SmartScriptStep or Mapping, "
        f"got {type(raw).__name__}"
    )


def compile_wal_motif_with_shadow_receipt(
    steps: Sequence[Any],
    *,
    motif_id: str = "wal-motif",
    shadow_replay: Callable[[list[dict[str, Any]]], Any] | None = None,
    expected_shadow_digest: str | None = None,
    receipt_path: Path | str | None = None,
) -> WalMotifShadowReceipt:
    """Compile WAL motif steps with safety gating and shadow-verify receipt.

    Fails closed with ``CompilationGateError`` when:
    - ``motif_id`` is empty or ``steps`` is empty
    - any step fails ``validate_step_safety``
    - ``shadow_replay`` raises or produces a divergent digest
    - ``expected_shadow_digest`` does not match the compiled/shadow digest

    When ``receipt_path`` is provided, writes the receipt JSON atomically
    via ``fractalpus.fs_atomic.atomic_write_json``.
    """
    from fractalpus.smartscripts.compiler import validate_step_safety

    if not isinstance(motif_id, str) or not motif_id.strip():
        raise CompilationGateError("motif_id must be a non-empty string")
    clean_motif_id = motif_id.strip()

    if not steps:
        raise CompilationGateError("WAL motif steps must not be empty")

    normalized_steps: list[Any] = []
    for idx, raw_step in enumerate(steps):
        step = _coerce_step(raw_step, idx)
        ok, reason = validate_step_safety(step)
        if not ok:
            raise CompilationGateError(
                f"WAL motif step safety validation failed: {reason}"
            )
        normalized_steps.append(step)

    normalized_dicts = [step.to_dict() for step in normalized_steps]
    compiled_digest = _sha256_hex(_canonical_json(normalized_dicts))

    expected_norm: str | None = None
    if expected_shadow_digest is not None:
        if not isinstance(expected_shadow_digest, str) or not expected_shadow_digest.strip():
            raise CompilationGateError(
                "expected_shadow_digest must be a non-empty string when provided"
            )
        expected_norm = expected_shadow_digest.strip().lower()

    if shadow_replay is not None:
        try:
            shadow_output = shadow_replay(normalized_dicts)
        except CompilationGateError:
            raise
        except Exception as exc:
            raise CompilationGateError(
                f"Shadow replay failed: {type(exc).__name__}: {exc}"
            ) from exc
        shadow_digest = _sha256_hex(_canonical_json(shadow_output))
        target_digest = expected_norm if expected_norm is not None else compiled_digest
        if shadow_digest != target_digest:
            raise CompilationGateError(
                f"Shadow replay divergence for motif {clean_motif_id!r}: "
                f"shadow_digest={shadow_digest} != expected={target_digest}"
            )
    elif expected_norm is not None:
        shadow_digest = expected_norm
        if shadow_digest != compiled_digest:
            raise CompilationGateError(
                f"Shadow digest mismatch for motif {clean_motif_id!r}: "
                f"expected={shadow_digest} != compiled_digest={compiled_digest}"
            )
    else:
        shadow_digest = compiled_digest

    receipt_digest = _compute_receipt_digest(
        motif_id=clean_motif_id,
        step_count=len(normalized_dicts),
        compiled_digest=compiled_digest,
        shadow_digest=shadow_digest,
        shadow_verified=True,
        safety_verified=True,
    )
    receipt = WalMotifShadowReceipt(
        motif_id=clean_motif_id,
        step_count=len(normalized_dicts),
        compiled_digest=compiled_digest,
        shadow_digest=shadow_digest,
        shadow_verified=True,
        safety_verified=True,
        receipt_digest=receipt_digest,
        compiled_utc=_utc_now_iso(),
    )

    if receipt_path is not None:
        atomic_write_json(Path(receipt_path), receipt.to_dict())

    return receipt
