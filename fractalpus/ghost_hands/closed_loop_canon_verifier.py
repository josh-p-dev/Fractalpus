"""Canon Law 1 Closed-Loop Perception-to-Hardware-Action Invariant Verifier (GU-1, #9196).

Enforces Canon Law 1 fail-closed on closed-loop execution traces:
1. Every hardware write action must be immediately preceded by a fresh
   read-only perception step (no blind open-loop clicks or actions).
2. Zero banned bypass shortcuts (``WM_SETTEXT``, ``bpy``, headless ``--background``
   CLI flags, ``Runtime.evaluate``, ``fluidsynth``, ``-renderproject`` flags, private
   OSC/RPC bypasses, and any pattern in ``hardware_choreographer.BANNED_SHORTCUT_PATTERNS``).
3. Deterministic ``SHA-384`` receipt digest over the canonicalized trace.
4. Fail-closed violation diagnostics naming exact step indices and reasons.

Python 3.10+ pure stdlib only (uses ``datetime.timezone.utc``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.hardware_choreographer import BANNED_SHORTCUT_PATTERNS

__all__ = [
    "CANON_HARDWARE_WRITE_PHASES",
    "CANON_PERCEPTION_PHASES",
    "EXTRA_BANNED_BYPASS_PATTERNS",
    "ClosedLoopCanonReceipt",
    "ClosedLoopStepRecord",
    "detect_banned_bypass_shortcuts",
    "verify_closed_loop_canon_invariants",
]

CANON_PERCEPTION_PHASES: frozenset[str] = frozenset(
    {
        "perception",
        "observe",
        "read_only_perception",
        "read_perception",
    }
)

CANON_HARDWARE_WRITE_PHASES: frozenset[str] = frozenset(
    {
        "hardware_write",
        "hardware_action",
        "action",
        "write",
    }
)

# Supplemental patterns catching space-separated or private OSC/RPC forms
# alongside hardware_choreographer.BANNED_SHORTCUT_PATTERNS.
EXTRA_BANNED_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_osc_rpc_bypass",
        re.compile(
            r"\b(?:private\s+(?:osc|rpc)|(?:osc|rpc)\s+(?:bypass|inject|driver))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cdp_js_bypass",
        re.compile(r"\bcdp[_-]?js\b", re.IGNORECASE),
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_phase(raw_phase: str) -> str:
    norm = raw_phase.strip().lower().replace("-", "_").replace(" ", "_")
    if norm in CANON_PERCEPTION_PHASES:
        return "perception"
    if norm in CANON_HARDWARE_WRITE_PHASES:
        return "hardware_write"
    return norm or "empty"


@dataclass(frozen=True)
class ClosedLoopStepRecord:
    """Immutable trace record for a single closed-loop step."""

    step_index: int
    phase: str
    action_name: str
    detail: str = ""
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def canonical_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable, deterministically structured representation."""
        meta_copy: dict[str, Any] = {}
        if isinstance(self.metadata, Mapping):
            for key in sorted(self.metadata.keys(), key=str):
                val = self.metadata[key]
                if isinstance(val, (str, int, float, bool)) or val is None:
                    meta_copy[str(key)] = val
                else:
                    meta_copy[str(key)] = repr(val)
        return {
            "step_index": self.step_index,
            "phase": _normalize_phase(self.phase),
            "raw_phase": str(self.phase),
            "action_name": str(self.action_name),
            "detail": str(self.detail),
            "timestamp_utc": str(self.timestamp_utc),
            "metadata": meta_copy,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the step record to a plain dictionary."""
        return self.canonical_dict()


@dataclass(frozen=True)
class ClosedLoopCanonReceipt:
    """Deterministic SHA-384 receipt produced by Canon Law 1 trace verification."""

    compliant: bool
    total_steps: int
    perception_steps: int
    hardware_action_steps: int
    violations: tuple[str, ...]
    sha384_digest: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to a JSON-compatible dictionary."""
        return {
            "compliant": bool(self.compliant),
            "total_steps": int(self.total_steps),
            "perception_steps": int(self.perception_steps),
            "hardware_action_steps": int(self.hardware_action_steps),
            "violations": list(self.violations),
            "sha384_digest": str(self.sha384_digest),
            "verified_at_utc": str(self.verified_at_utc),
        }


def detect_banned_bypass_shortcuts(
    *fragments: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Scan text fragments and metadata for Canon Law 1 banned bypass shortcuts."""
    parts: list[str] = []
    for frag in fragments:
        if frag is not None:
            parts.append(str(frag))
    if isinstance(metadata, Mapping):
        for key, value in metadata.items():
            parts.append(str(key))
            parts.append(str(value))
    haystack = " ".join(parts)
    if not haystack.strip():
        return ()

    hits: list[str] = []
    for rule_name, pattern in BANNED_SHORTCUT_PATTERNS:
        if pattern.search(haystack):
            hits.append(rule_name)
    for rule_name, pattern in EXTRA_BANNED_BYPASS_PATTERNS:
        if pattern.search(haystack):
            hits.append(rule_name)
    return tuple(dict.fromkeys(hits))


def _coerce_step_record(
    raw: ClosedLoopStepRecord | Mapping[str, Any],
    fallback_index: int,
) -> tuple[ClosedLoopStepRecord | None, str | None]:
    if isinstance(raw, ClosedLoopStepRecord):
        if isinstance(raw.step_index, bool) or not isinstance(raw.step_index, int):
            return None, f"step[{fallback_index}]:invalid_step_index:{raw.step_index!r}"
        if raw.step_index < 0:
            return None, f"step[{raw.step_index}]:negative_step_index"
        return raw, None
    if isinstance(raw, Mapping):
        raw_index = raw.get("step_index", fallback_index)
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            return None, f"step[{fallback_index}]:invalid_step_index:{raw_index!r}"
        if raw_index < 0:
            return None, f"step[{raw_index}]:negative_step_index"
        phase = raw.get("phase")
        action_name = raw.get("action_name")
        if not isinstance(phase, str) or not phase.strip():
            return None, f"step[{raw_index}]:missing_phase"
        if not isinstance(action_name, str) or not action_name.strip():
            return None, f"step[{raw_index}]:missing_action_name"
        meta = raw.get("metadata")
        meta_map: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
        ts = raw.get("timestamp_utc")
        timestamp_utc = str(ts) if isinstance(ts, str) and ts.strip() else _utc_now_iso()
        return (
            ClosedLoopStepRecord(
                step_index=raw_index,
                phase=phase,
                action_name=action_name,
                detail=str(raw.get("detail", "")),
                timestamp_utc=timestamp_utc,
                metadata=dict(meta_map),
            ),
            None,
        )
    return None, f"step[{fallback_index}]:invalid_step_record_type:{type(raw).__name__}"


def _canonical_sha384_digest(canonical_steps: Sequence[dict[str, Any]]) -> str:
    payload = json.dumps(
        list(canonical_steps),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha384(payload).hexdigest()


def verify_closed_loop_canon_invariants(
    steps: Sequence[ClosedLoopStepRecord | Mapping[str, Any]],
) -> ClosedLoopCanonReceipt:
    """Verify Canon Law 1 invariants fail-closed over a closed-loop trace.

    Returns a :class:`ClosedLoopCanonReceipt` containing exact violation
    diagnostics (naming step indices and reasons) and a deterministic
    ``SHA-384`` digest over the canonicalized trace.
    """
    violations: list[str] = []
    canonical_steps: list[dict[str, Any]] = []
    perception_steps = 0
    hardware_action_steps = 0
    prev_was_fresh_perception = False

    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)):
        violations.append(f"trace:invalid_steps_container:{type(steps).__name__}")
        return ClosedLoopCanonReceipt(
            compliant=False,
            total_steps=0,
            perception_steps=0,
            hardware_action_steps=0,
            violations=tuple(violations),
            sha384_digest=_canonical_sha384_digest(canonical_steps),
            verified_at_utc=_utc_now_iso(),
        )

    for fallback_idx, raw_step in enumerate(steps):
        record, err = _coerce_step_record(raw_step, fallback_idx)
        if err is not None or record is None:
            violations.append(err or f"step[{fallback_idx}]:unparseable_step")
            canonical_steps.append(
                {
                    "step_index": fallback_idx,
                    "error": err or "unparseable_step",
                }
            )
            prev_was_fresh_perception = False
            continue

        idx = record.step_index
        canonical_steps.append(record.canonical_dict())

        # Invariant 2: zero banned bypass shortcuts on any step.
        banned_hits = detect_banned_bypass_shortcuts(
            record.action_name,
            record.detail,
            record.phase,
            metadata=record.metadata,
        )
        for rule in banned_hits:
            violations.append(
                f"step[{idx}]:banned_bypass_shortcut:{rule} (action={record.action_name!r})"
            )

        norm_phase = _normalize_phase(record.phase)
        if norm_phase == "perception":
            perception_steps += 1
            prev_was_fresh_perception = not banned_hits
        elif norm_phase == "hardware_write":
            hardware_action_steps += 1
            # Invariant 1: every hardware write must immediately follow a fresh perception step.
            if not prev_was_fresh_perception:
                violations.append(
                    f"step[{idx}]:open_loop_hardware_write:missing_preceding_perception "
                    f"(action={record.action_name!r})"
                )
            # Consume perception freshness so back-to-back writes require re-observation.
            prev_was_fresh_perception = False
        else:
            violations.append(
                f"step[{idx}]:invalid_phase:{record.phase!r} (action={record.action_name!r})"
            )
            prev_was_fresh_perception = False

    return ClosedLoopCanonReceipt(
        compliant=len(violations) == 0,
        total_steps=len(steps),
        perception_steps=perception_steps,
        hardware_action_steps=hardware_action_steps,
        violations=tuple(violations),
        sha384_digest=_canonical_sha384_digest(canonical_steps),
        verified_at_utc=_utc_now_iso(),
    )
