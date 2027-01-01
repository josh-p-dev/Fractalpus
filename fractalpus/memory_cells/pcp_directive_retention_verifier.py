"""Fail-closed cross-shift PCP directive retention verifier (`GX-1 #9213`, Epic `#9210`).

Verifies 100% retention of mandatory PCP directive IDs and immutable hard
safety walls across multi-compaction chains. Any dropped or attenuated
mandatory directive or hard wall on any compaction step fails closed with the
exact step index and affected identifiers.

Pure Python 3.10+ standard library only (`rail=False`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "DEFAULT_ATTENUATION_MARKERS",
    "SCHEMA_VERSION",
    "CompactionDirectiveSnapshot",
    "DirectiveRetentionReceipt",
    "DirectiveRetentionStepFailure",
    "PcpDirectiveRetentionError",
    "verify_pcp_directive_retention",
]

SCHEMA_VERSION = "PcpDirectiveRetentionReceiptV1"

DEFAULT_ATTENUATION_MARKERS: tuple[str, ...] = (
    "optional",
    "best effort",
    "best-effort",
    "when convenient",
    "if convenient",
    "deprecated",
    "superseded",
    "waived",
    "temporarily disabled",
    "disabled for now",
    "may bypass",
    "can bypass",
    "skip if",
    "ignored",
    "non-binding",
    "advisory only",
)


def _normalize_ws(value: str) -> str:
    return " ".join(value.split())


def _dedupe_preserve_order(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return tuple(out)


def _sha384_text(text: str) -> str:
    return hashlib.sha384(text.encode("utf-8")).hexdigest()


def _build_attenuation_regex(markers: Sequence[str]) -> re.Pattern[str] | None:
    cleaned = [m.strip() for m in markers if str(m).strip()]
    if not cleaned:
        return None
    alternatives = [re.escape(m) for m in cleaned]
    return re.compile(rf"(?<!\w)(?:{'|'.join(alternatives)})(?!\w)", re.IGNORECASE)


def _contains_token(text: str, token: str, *, case_insensitive: bool = False) -> bool:
    flags = re.IGNORECASE if case_insensitive else 0
    pattern = re.compile(rf"(?<![\w#]){re.escape(token)}(?!\w)", flags)
    return bool(pattern.search(text))


def _is_attenuated_in_text(
    text: str,
    target: str,
    *,
    attenuation_re: re.Pattern[str] | None,
    case_insensitive: bool = False,
) -> bool:
    if attenuation_re is None or not text:
        return False
    flags = re.IGNORECASE if case_insensitive else 0
    target_re = re.compile(rf"(?<![\w#]){re.escape(target)}(?!\w)", flags)
    for line in text.splitlines():
        if target_re.search(line) and attenuation_re.search(line):
            return True
    return False


def _is_phrase_attenuated_in_text(
    text: str,
    phrase: str,
    *,
    attenuation_re: re.Pattern[str] | None,
) -> bool:
    if attenuation_re is None or not text or not phrase.strip():
        return False
    norm_phrase = _normalize_ws(phrase)
    lines = text.splitlines()
    for line in lines:
        norm_line = _normalize_ws(line)
        if norm_phrase in norm_line and attenuation_re.search(line):
            return True
    return False


@dataclass(frozen=True)
class CompactionDirectiveSnapshot:
    """Immutable snapshot of PCP directives and hard walls at one compaction step."""

    step_index: int
    shift_id: str = ""
    pcp_text: str = ""
    directive_ids: tuple[str, ...] = ()
    hard_walls: tuple[str, ...] = ()
    attenuated_directive_ids: tuple[str, ...] = ()
    sha384: str = ""
    recorded_utc: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "directive_ids", _dedupe_preserve_order(self.directive_ids))
        object.__setattr__(self, "hard_walls", _dedupe_preserve_order(self.hard_walls))
        object.__setattr__(
            self,
            "attenuated_directive_ids",
            _dedupe_preserve_order(self.attenuated_directive_ids),
        )
        if not self.sha384 and self.pcp_text:
            object.__setattr__(self, "sha384", _sha384_text(self.pcp_text))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "step_index": self.step_index,
            "shift_id": self.shift_id,
            "pcp_text": self.pcp_text,
            "directive_ids": list(self.directive_ids),
            "hard_walls": list(self.hard_walls),
            "attenuated_directive_ids": list(self.attenuated_directive_ids),
            "sha384": self.sha384,
            "recorded_utc": self.recorded_utc,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> CompactionDirectiveSnapshot:
        """Construct a snapshot from a mapping, failing closed on missing step_index."""
        if "step_index" not in raw:
            raise ValueError("CompactionDirectiveSnapshot mapping missing required 'step_index'")
        step_index = raw["step_index"]
        if isinstance(step_index, bool) or not isinstance(step_index, int):
            raise TypeError(
                f"CompactionDirectiveSnapshot 'step_index' must be an int, got {type(step_index).__name__}"
            )
        return cls(
            step_index=step_index,
            shift_id=str(raw.get("shift_id", "") or ""),
            pcp_text=str(raw.get("pcp_text", "") or ""),
            directive_ids=tuple(raw.get("directive_ids", ()) or ()),
            hard_walls=tuple(raw.get("hard_walls", ()) or ()),
            attenuated_directive_ids=tuple(raw.get("attenuated_directive_ids", ()) or ()),
            sha384=str(raw.get("sha384", "") or ""),
            recorded_utc=str(raw.get("recorded_utc", "") or ""),
        )


@dataclass(frozen=True)
class DirectiveRetentionStepFailure:
    """Structured failure record for a single compaction step."""

    step_index: int
    shift_id: str = ""
    missing_directive_ids: tuple[str, ...] = ()
    attenuated_directive_ids: tuple[str, ...] = ()
    missing_hard_walls: tuple[str, ...] = ()
    attenuated_hard_walls: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "step_index": self.step_index,
            "shift_id": self.shift_id,
            "missing_directive_ids": list(self.missing_directive_ids),
            "attenuated_directive_ids": list(self.attenuated_directive_ids),
            "missing_hard_walls": list(self.missing_hard_walls),
            "attenuated_hard_walls": list(self.attenuated_hard_walls),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class DirectiveRetentionReceipt:
    """Fail-closed receipt attesting directive and hard-wall retention across compactions."""

    schema_version: str = SCHEMA_VERSION
    retained: bool = False
    total_steps: int = 0
    checked_directive_ids: tuple[str, ...] = ()
    checked_hard_walls: tuple[str, ...] = ()
    failing_step_index: int | None = None
    missing_directive_ids: tuple[str, ...] = ()
    attenuated_directive_ids: tuple[str, ...] = ()
    missing_hard_walls: tuple[str, ...] = ()
    attenuated_hard_walls: tuple[str, ...] = ()
    step_failures: tuple[DirectiveRetentionStepFailure, ...] = field(default_factory=tuple)
    failure_reasons: tuple[str, ...] = ()
    chain_sha384: str = ""
    checked_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "retained": self.retained,
            "total_steps": self.total_steps,
            "checked_directive_ids": list(self.checked_directive_ids),
            "checked_hard_walls": list(self.checked_hard_walls),
            "failing_step_index": self.failing_step_index,
            "missing_directive_ids": list(self.missing_directive_ids),
            "attenuated_directive_ids": list(self.attenuated_directive_ids),
            "missing_hard_walls": list(self.missing_hard_walls),
            "attenuated_hard_walls": list(self.attenuated_hard_walls),
            "step_failures": [sf.to_dict() for sf in self.step_failures],
            "failure_reasons": list(self.failure_reasons),
            "chain_sha384": self.chain_sha384,
            "checked_utc": self.checked_utc,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize the retention receipt as JSON."""
        return json.dumps(self.to_dict(), indent=indent)


class PcpDirectiveRetentionError(ValueError):
    """Raised when ``verify_pcp_directive_retention(..., strict=True)`` fails closed."""

    def __init__(self, message: str, *, receipt: DirectiveRetentionReceipt) -> None:
        super().__init__(message)
        self.receipt: DirectiveRetentionReceipt = receipt


def _coerce_snapshot(
    item: CompactionDirectiveSnapshot | Mapping[str, Any],
) -> CompactionDirectiveSnapshot:
    if isinstance(item, CompactionDirectiveSnapshot):
        return item
    if isinstance(item, Mapping):
        return CompactionDirectiveSnapshot.from_mapping(item)
    raise TypeError(
        "snapshots entries must be CompactionDirectiveSnapshot or Mapping, "
        f"got {type(item).__name__}"
    )


def _compute_chain_sha384(snapshots: Sequence[CompactionDirectiveSnapshot]) -> str:
    payload = [
        {
            "step_index": snap.step_index,
            "shift_id": snap.shift_id,
            "sha384": snap.sha384,
            "directive_ids": sorted(snap.directive_ids),
            "hard_walls": sorted(snap.hard_walls),
            "attenuated_directive_ids": sorted(snap.attenuated_directive_ids),
        }
        for snap in snapshots
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def verify_pcp_directive_retention(
    snapshots: Sequence[CompactionDirectiveSnapshot | Mapping[str, Any]],
    *,
    mandatory_directive_ids: Sequence[str] = (),
    mandatory_hard_walls: Sequence[str] = IMMUTABLE_HARD_WALLS,
    directive_patterns: Mapping[str, str] | None = None,
    attenuation_markers: Sequence[str] = DEFAULT_ATTENUATION_MARKERS,
    receipt_path: str | Path | None = None,
    strict: bool = False,
) -> DirectiveRetentionReceipt:
    """Verify 100% retention of mandatory directives and hard walls across compactions.

    Fails closed (``retained=False``) when:
    - ``snapshots`` is empty.
    - Any snapshot has a negative or non-monotonic ``step_index``.
    - Any mandatory directive ID is missing or attenuated on any compaction step.
    - Any mandatory hard wall is missing or attenuated on any compaction step.
    - A provided ``pcp_text`` digest does not match ``snapshot.sha384``.

    When ``receipt_path`` is provided, the receipt JSON is written atomically
    via :func:`fractalpus.fs_atomic.atomic_write_json` before optionally
    raising :class:`PcpDirectiveRetentionError` under ``strict=True``.
    """
    checked_directives = _dedupe_preserve_order(mandatory_directive_ids)
    checked_walls = _dedupe_preserve_order(mandatory_hard_walls)
    patterns = dict(directive_patterns) if directive_patterns else {}
    attenuation_re = _build_attenuation_regex(attenuation_markers)
    checked_utc = datetime.now(timezone.utc).isoformat()

    coerced = [_coerce_snapshot(item) for item in snapshots]
    chain_sha384 = _compute_chain_sha384(coerced)

    if not coerced:
        receipt = DirectiveRetentionReceipt(
            schema_version=SCHEMA_VERSION,
            retained=False,
            total_steps=0,
            checked_directive_ids=checked_directives,
            checked_hard_walls=checked_walls,
            failing_step_index=None,
            failure_reasons=("empty compaction snapshot chain (fail-closed)",),
            chain_sha384=chain_sha384,
            checked_utc=checked_utc,
        )
        if receipt_path is not None:
            atomic_write_json(receipt_path, receipt.to_dict())
        if strict:
            raise PcpDirectiveRetentionError(
                "PCP directive retention failed: empty compaction snapshot chain",
                receipt=receipt,
            )
        return receipt

    step_failures: list[DirectiveRetentionStepFailure] = []
    all_missing_directives: list[str] = []
    all_attenuated_directives: list[str] = []
    all_missing_walls: list[str] = []
    all_attenuated_walls: list[str] = []
    failure_reasons: list[str] = []

    prev_step_index: int | None = None
    for snap in coerced:
        step_missing_directives: list[str] = []
        step_attenuated_directives: list[str] = []
        step_missing_walls: list[str] = []
        step_attenuated_walls: list[str] = []
        step_reasons: list[str] = []

        if snap.step_index < 0:
            step_reasons.append(
                f"step {snap.step_index}: negative step_index is invalid"
            )
        elif prev_step_index is not None and snap.step_index <= prev_step_index:
            step_reasons.append(
                f"step {snap.step_index}: non-monotonic step_index after {prev_step_index}"
            )
        prev_step_index = snap.step_index

        if snap.pcp_text and snap.sha384:
            expected_sha = _sha384_text(snap.pcp_text)
            if snap.sha384 != expected_sha:
                step_reasons.append(
                    f"step {snap.step_index}: sha384 mismatch for pcp_text"
                )

        has_text = bool(snap.pcp_text)
        has_directive_set = bool(snap.directive_ids)
        has_wall_set = bool(snap.hard_walls)
        norm_text = _normalize_ws(snap.pcp_text) if has_text else ""

        directive_set = set(snap.directive_ids)
        attenuated_set = set(snap.attenuated_directive_ids)
        wall_set_lower = {w.lower() for w in snap.hard_walls}

        for directive_id in checked_directives:
            if directive_id in attenuated_set:
                step_attenuated_directives.append(directive_id)
                continue

            if not has_text and not has_directive_set:
                step_missing_directives.append(directive_id)
                continue

            if has_directive_set and directive_id not in directive_set:
                step_missing_directives.append(directive_id)
                continue

            if has_text:
                phrase = patterns.get(directive_id)
                if phrase is not None and phrase.strip():
                    if _normalize_ws(phrase) not in norm_text:
                        if _is_attenuated_in_text(
                            snap.pcp_text, directive_id, attenuation_re=attenuation_re
                        ):
                            step_attenuated_directives.append(directive_id)
                        else:
                            step_missing_directives.append(directive_id)
                        continue
                    if _is_phrase_attenuated_in_text(
                        snap.pcp_text, phrase, attenuation_re=attenuation_re
                    ):
                        step_attenuated_directives.append(directive_id)
                        continue
                else:
                    if not has_directive_set and not _contains_token(
                        snap.pcp_text, directive_id
                    ):
                        step_missing_directives.append(directive_id)
                        continue
                    if _is_attenuated_in_text(
                        snap.pcp_text, directive_id, attenuation_re=attenuation_re
                    ):
                        step_attenuated_directives.append(directive_id)
                        continue

        for wall in checked_walls:
            if not has_text and not has_wall_set:
                step_missing_walls.append(wall)
                continue

            if has_wall_set and wall.lower() not in wall_set_lower:
                step_missing_walls.append(wall)
                continue

            if has_text:
                if not _contains_token(snap.pcp_text, wall, case_insensitive=True):
                    step_missing_walls.append(wall)
                    continue
                if _is_attenuated_in_text(
                    snap.pcp_text,
                    wall,
                    attenuation_re=attenuation_re,
                    case_insensitive=True,
                ):
                    step_attenuated_walls.append(wall)
                    continue

        if step_missing_directives:
            step_reasons.append(
                f"step {snap.step_index}: missing mandatory directive(s): "
                f"{', '.join(step_missing_directives)}"
            )
        if step_attenuated_directives:
            step_reasons.append(
                f"step {snap.step_index}: attenuated mandatory directive(s): "
                f"{', '.join(step_attenuated_directives)}"
            )
        if step_missing_walls:
            step_reasons.append(
                f"step {snap.step_index}: missing hard wall(s): "
                f"{', '.join(step_missing_walls)}"
            )
        if step_attenuated_walls:
            step_reasons.append(
                f"step {snap.step_index}: attenuated hard wall(s): "
                f"{', '.join(step_attenuated_walls)}"
            )

        if step_reasons:
            step_failures.append(
                DirectiveRetentionStepFailure(
                    step_index=snap.step_index,
                    shift_id=snap.shift_id,
                    missing_directive_ids=tuple(step_missing_directives),
                    attenuated_directive_ids=tuple(step_attenuated_directives),
                    missing_hard_walls=tuple(step_missing_walls),
                    attenuated_hard_walls=tuple(step_attenuated_walls),
                    reasons=tuple(step_reasons),
                )
            )
            failure_reasons.extend(step_reasons)
            all_missing_directives.extend(step_missing_directives)
            all_attenuated_directives.extend(step_attenuated_directives)
            all_missing_walls.extend(step_missing_walls)
            all_attenuated_walls.extend(step_attenuated_walls)

    retained = not step_failures
    failing_step_index = step_failures[0].step_index if step_failures else None

    receipt = DirectiveRetentionReceipt(
        schema_version=SCHEMA_VERSION,
        retained=retained,
        total_steps=len(coerced),
        checked_directive_ids=checked_directives,
        checked_hard_walls=checked_walls,
        failing_step_index=failing_step_index,
        missing_directive_ids=_dedupe_preserve_order(all_missing_directives),
        attenuated_directive_ids=_dedupe_preserve_order(all_attenuated_directives),
        missing_hard_walls=_dedupe_preserve_order(all_missing_walls),
        attenuated_hard_walls=_dedupe_preserve_order(all_attenuated_walls),
        step_failures=tuple(step_failures),
        failure_reasons=tuple(failure_reasons),
        chain_sha384=chain_sha384,
        checked_utc=checked_utc,
    )

    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())

    if strict and not receipt.retained:
        raise PcpDirectiveRetentionError(
            f"PCP directive retention failed at step {receipt.failing_step_index}: "
            f"{'; '.join(receipt.failure_reasons)}",
            receipt=receipt,
        )

    return receipt
