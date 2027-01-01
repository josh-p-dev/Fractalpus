"""FP-2 (#8995) Zero-Loss Shift-Rotation SHA-384 State Checksum & Continuity Crucible.

Pure Python 3.10+ stdlib offline crucible verifying canonical SHA-384 state
continuity across Shift N -> Shift N+1 rotations over the four required
handoff state fields:
1. ``active_epics``
2. ``open_prs``
3. ``leases``
4. ``inbox_cursors``

Canonicalization is invariant to nested dict key insertion order while
remaining strictly sensitive to missing fields, dropped/added entries,
reordered/swapped list items, and single-byte/character edits.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

STATE_FIELDS: tuple[str, ...] = (
    "active_epics",
    "open_prs",
    "leases",
    "inbox_cursors",
)
ERROR_CODE_DRIFT = "STATE_CONTINUITY_DRIFT"
_MISSING_DIGEST = "MISSING"


@dataclass
class FieldDrift:
    """Per-field drift record emitted when a required handoff field diverges."""

    field: str
    pre_sha384: str
    post_sha384: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "field": self.field,
            "pre_sha384": self.pre_sha384,
            "post_sha384": self.post_sha384,
            "detail": self.detail,
        }


@dataclass
class ShiftRotationContinuityReceipt:
    """Structured receipt emitted by ``run_shift_rotation_continuity_crucible``."""

    continuity_ok: bool
    pre_rotation_sha384: str
    post_rotation_sha384: str
    field_digests_pre: dict[str, str] = field(default_factory=dict)
    field_digests_post: dict[str, str] = field(default_factory=dict)
    drifts: list[FieldDrift] = field(default_factory=list)
    error_code: str | None = None
    schema_version: str = "1.0"
    completed_utc: str = ""
    exit_code: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "continuity_ok": self.continuity_ok,
            "pre_rotation_sha384": self.pre_rotation_sha384,
            "post_rotation_sha384": self.post_rotation_sha384,
            "field_digests_pre": dict(self.field_digests_pre),
            "field_digests_post": dict(self.field_digests_post),
            "drifts": [d.to_dict() for d in self.drifts],
            "error_code": self.error_code,
            "completed_utc": self.completed_utc,
            "exit_code": self.exit_code,
        }


def _canonical_json_bytes(value: Any) -> bytes:
    """Serialize any JSON-compatible value into canonical UTF-8 bytes."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _sha384_hex(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def canonicalize_handoff_state(state: Mapping[str, Any]) -> bytes:
    """Validate required fields and return canonical UTF-8 JSON bytes.

    Raises ``ValueError`` naming any missing required fields from
    ``STATE_FIELDS``.
    """
    missing = [name for name in STATE_FIELDS if name not in state]
    if missing:
        missing_str = ", ".join(missing)
        raise ValueError(f"missing required handoff state field(s): {missing_str}")
    canonical = {name: state[name] for name in STATE_FIELDS}
    return _canonical_json_bytes(canonical)


def compute_state_sha384(state: Mapping[str, Any]) -> str:
    """Return the lowercase hex SHA-384 digest of canonicalized handoff state."""
    return _sha384_hex(canonicalize_handoff_state(state))


def _describe_list_drift(pre_list: list[Any], post_list: list[Any]) -> str:
    parts: list[str] = []
    if len(pre_list) != len(post_list):
        parts.append(f"length changed {len(pre_list)}->{len(post_list)}")

    pre_canon = [_canonical_json_bytes(item) for item in pre_list]
    post_canon = [_canonical_json_bytes(item) for item in post_list]

    if len(pre_list) == len(post_list) and sorted(pre_canon) == sorted(post_canon):
        first_idx = next(
            (i for i, (a, b) in enumerate(zip(pre_canon, post_canon)) if a != b),
            0,
        )
        parts.append(f"items reordered/swapped starting at index {first_idx}")
        return "; ".join(parts)

    first_diff = next(
        (i for i, (a, b) in enumerate(zip(pre_canon, post_canon)) if a != b),
        min(len(pre_canon), len(post_canon)),
    )
    if len(pre_canon) > len(post_canon):
        parts.append(f"removed {len(pre_canon) - len(post_canon)} item(s); first diff at index {first_diff}")
    elif len(post_canon) > len(pre_canon):
        parts.append(f"added {len(post_canon) - len(pre_canon)} item(s); first diff at index {first_diff}")
    else:
        parts.append(f"item modified at index {first_diff}")
    return "; ".join(parts)


def _describe_dict_drift(pre_dict: Mapping[str, Any], post_dict: Mapping[str, Any]) -> str:
    pre_keys = set(pre_dict.keys())
    post_keys = set(post_dict.keys())
    removed = sorted(str(k) for k in pre_keys - post_keys)
    added = sorted(str(k) for k in post_keys - pre_keys)
    changed = sorted(
        str(k)
        for k in pre_keys & post_keys
        if _canonical_json_bytes(pre_dict[k]) != _canonical_json_bytes(post_dict[k])
    )
    parts: list[str] = []
    if removed:
        parts.append(f"removed keys={removed}")
    if added:
        parts.append(f"added keys={added}")
    if changed:
        parts.append(f"changed keys={changed}")
    return "; ".join(parts) if parts else "canonical representation diverged"


def _describe_field_drift(pre_val: Any, post_val: Any) -> str:
    if isinstance(pre_val, list) and isinstance(post_val, list):
        return _describe_list_drift(pre_val, post_val)
    if isinstance(pre_val, Mapping) and isinstance(post_val, Mapping):
        return _describe_dict_drift(pre_val, post_val)
    if type(pre_val) is not type(post_val):
        return f"type changed {type(pre_val).__name__}->{type(post_val).__name__}"
    return "value modified"


def run_shift_rotation_continuity_crucible(
    pre_state: Mapping[str, Any],
    post_state: Mapping[str, Any],
) -> ShiftRotationContinuityReceipt:
    """Compare pre- and post-rotation handoff states via canonical SHA-384 digests.

    Fails closed on any missing required field or per-field/overall digest mismatch.
    """
    field_digests_pre: dict[str, str] = {}
    field_digests_post: dict[str, str] = {}
    drifts: list[FieldDrift] = []

    pre_missing_any = False
    post_missing_any = False

    for name in STATE_FIELDS:
        has_pre = name in pre_state
        has_post = name in post_state

        if has_pre:
            pre_digest = _sha384_hex(_canonical_json_bytes(pre_state[name]))
        else:
            pre_digest = _MISSING_DIGEST
            pre_missing_any = True

        if has_post:
            post_digest = _sha384_hex(_canonical_json_bytes(post_state[name]))
        else:
            post_digest = _MISSING_DIGEST
            post_missing_any = True

        field_digests_pre[name] = pre_digest
        field_digests_post[name] = post_digest

        if not has_pre and not has_post:
            drifts.append(
                FieldDrift(
                    field=name,
                    pre_sha384=pre_digest,
                    post_sha384=post_digest,
                    detail="required field missing in both pre- and post-rotation state",
                )
            )
        elif not has_pre:
            drifts.append(
                FieldDrift(
                    field=name,
                    pre_sha384=pre_digest,
                    post_sha384=post_digest,
                    detail="required field missing in pre-rotation state",
                )
            )
        elif not has_post:
            drifts.append(
                FieldDrift(
                    field=name,
                    pre_sha384=pre_digest,
                    post_sha384=post_digest,
                    detail="required field missing in post-rotation state",
                )
            )
        elif pre_digest != post_digest:
            drifts.append(
                FieldDrift(
                    field=name,
                    pre_sha384=pre_digest,
                    post_sha384=post_digest,
                    detail=_describe_field_drift(pre_state[name], post_state[name]),
                )
            )

    pre_rotation_sha384 = _MISSING_DIGEST if pre_missing_any else compute_state_sha384(pre_state)
    post_rotation_sha384 = _MISSING_DIGEST if post_missing_any else compute_state_sha384(post_state)

    continuity_ok = (
        pre_rotation_sha384 == post_rotation_sha384
        and not pre_missing_any
        and not post_missing_any
        and not drifts
    )

    return ShiftRotationContinuityReceipt(
        continuity_ok=continuity_ok,
        pre_rotation_sha384=pre_rotation_sha384,
        post_rotation_sha384=post_rotation_sha384,
        field_digests_pre=field_digests_pre,
        field_digests_post=field_digests_post,
        drifts=drifts,
        error_code=None if continuity_ok else ERROR_CODE_DRIFT,
        completed_utc=datetime.now(timezone.utc).isoformat(),
        exit_code=0 if continuity_ok else 1,
    )


def build_default_handoff_state() -> dict[str, Any]:
    """Return a deterministic synthetic Shift N handoff state fixture."""
    return {
        "active_epics": [
            {
                "epic_id": 8993,
                "key": "FP-EPIC",
                "status": "in-progress",
                "meta": {
                    "priority": "p1",
                    "owner_role": "coordinator",
                    "labels": ["epic", "continuity"],
                },
            },
            {
                "epic_id": 8970,
                "key": "FM-EPIC",
                "status": "in-review",
                "meta": {
                    "priority": "p2",
                    "owner_role": "release",
                    "labels": ["epic", "upgrade"],
                },
            },
        ],
        "open_prs": [
            {
                "number": 9001,
                "head_branch": "feat/fp2-8995-shift-rotation-continuity",
                "status": "open",
                "checks": {"ci": "green", "lint": "green"},
            },
            {
                "number": 9002,
                "head_branch": "feat/fm3-8972-atomic-rollback",
                "status": "open",
                "checks": {"ci": "pending", "lint": "green"},
            },
        ],
        "leases": [
            {
                "lease_id": "lease-crucible-01",
                "holder": "worker-alpha",
                "scope": {"subsystem": "crucibles", "mode": "exclusive"},
                "acquired_utc": "2027-01-01T12:00:00+00:00",
            },
            {
                "lease_id": "lease-verify-02",
                "holder": "worker-beta",
                "scope": {"subsystem": "tests", "mode": "shared"},
                "acquired_utc": "2027-01-01T12:05:00+00:00",
            },
        ],
        "inbox_cursors": {
            "board": {
                "last_seq": 42,
                "cursor_token": "tok-board-000042-a1b2",
            },
            "github_events": {
                "last_seq": 108,
                "cursor_token": "tok-gh-000108-c3d4",
            },
        },
    }


def format_shift_rotation_continuity_report(
    receipt: ShiftRotationContinuityReceipt,
) -> str:
    """Render a concise human-readable report for the FP-2 continuity crucible."""
    status = "PASS" if receipt.continuity_ok else "FAIL"
    lines = [
        f"FP-2 Shift-Rotation Continuity Crucible: {status}",
        (
            f"  error_code={receipt.error_code or 'NONE'} "
            f"exit_code={receipt.exit_code} "
            f"pre_sha384={receipt.pre_rotation_sha384[:16]} "
            f"post_sha384={receipt.post_rotation_sha384[:16]}"
        ),
    ]
    if receipt.drifts:
        for drift in receipt.drifts:
            lines.append(
                f"  [DRIFT] {drift.field}: {drift.detail} "
                f"(pre={drift.pre_sha384[:12]} post={drift.post_sha384[:12]})"
            )
    else:
        for name in STATE_FIELDS:
            digest = receipt.field_digests_post.get(name, _MISSING_DIGEST)
            lines.append(f"  [OK] {name}: sha384={digest[:16]}")
    return "\n".join(lines)


__all__ = [
    "ERROR_CODE_DRIFT",
    "STATE_FIELDS",
    "FieldDrift",
    "ShiftRotationContinuityReceipt",
    "build_default_handoff_state",
    "canonicalize_handoff_state",
    "compute_state_sha384",
    "format_shift_rotation_continuity_report",
    "run_shift_rotation_continuity_crucible",
]
