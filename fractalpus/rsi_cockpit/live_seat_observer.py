"""Read-only live multi-seat proof observer and zero-bounce RSI HUD snapshots.

Aggregates multi-seat real-computer proof receipts from in-memory mappings or
JSON/JSONL files on disk while strictly enforcing:

- **Honesty Ladder separation:** ``live_verified`` and ``unit_verified`` are
  tracked separately and ``unit_verified`` is never inflated to
  ``live_verified``.
- **Tier B pause visibility:** payments, external posts/messages, destructive
  mutations, and login/MFA/CAPTCHA walls are counted explicitly with
  pending vs. resolved status.
- **Blood/Python parity honesty:** missing/absent parity records are reported
  as ``unknown``/``missing`` rather than fabricated green.
- **Zero-bounce deterministic HUD:** snapshots preserve deterministic seat and
  category ordering for flicker-free RSI HUD rendering.
- **Stage B (``#5610``) remains explicitly paused.**
- **Zero invented concurrency caps:** arbitrary seat counts are handled cleanly.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "rsi.live_seat_observer.v1"
STAGE_B_ISSUE: str = "#5610"
STAGE_B_STATUS: str = "paused"

TIER_B_CATEGORIES: tuple[str, ...] = (
    "payments",
    "external_posts",
    "destructive_mutations",
    "auth_challenge",
)

_TIER_B_ALIASES: dict[str, str] = {
    "payment": "payments",
    "payments": "payments",
    "billing": "payments",
    "purchase": "payments",
    "external_post": "external_posts",
    "external_posts": "external_posts",
    "external_message": "external_posts",
    "external_messages": "external_posts",
    "post": "external_posts",
    "message": "external_posts",
    "destructive": "destructive_mutations",
    "destructive_mutation": "destructive_mutations",
    "destructive_mutations": "destructive_mutations",
    "delete": "destructive_mutations",
    "auth": "auth_challenge",
    "auth_challenge": "auth_challenge",
    "login": "auth_challenge",
    "mfa": "auth_challenge",
    "captcha": "auth_challenge",
    "login_mfa_captcha": "auth_challenge",
}

_LIVE_TIERS: frozenset[str] = frozenset({"live_verified", "live"})
_UNIT_TIERS: frozenset[str] = frozenset({"unit_verified", "unit"})
_FAIL_TIERS: frozenset[str] = frozenset({"failed", "fail", "error", "errored", "blocked", "red"})

_PARITY_PASS: frozenset[str] = frozenset({"pass", "passed", "ok", "match", "matched", "green", "parity"})
_PARITY_FAIL: frozenset[str] = frozenset({"fail", "failed", "mismatch", "degraded", "drift", "red", "error"})


@dataclass(frozen=True)
class TierBPauseSummary:
    """Explicit counts for Tier B pause events across observed seats."""

    total_events: int = 0
    pending_count: int = 0
    resolved_count: int = 0
    by_category: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParityHealthSummary:
    """Blood/Python parity health summary across observed seat receipts."""

    status: str = "missing"
    seats_checked: int = 0
    seats_matched: int = 0
    seats_degraded: int = 0
    seats_missing: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SeatObservation:
    """Normalized observation for a single real-computer seat receipt."""

    seat_id: str
    honesty_tier: str
    source: str = ""
    timestamp: str | None = None
    parity_status: str = "missing"
    tier_b_pending: int = 0
    tier_b_resolved: int = 0
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LiveSeatHudSnapshot:
    """Deterministic, zero-bounce RSI HUD snapshot for multi-seat proof."""

    schema_version: str
    observed_utc: str
    stage_b_issue: str
    stage_b_status: str
    seats_total: int
    live_verified_count: int
    unit_verified_count: int
    failed_count: int
    unverified_count: int
    honesty_verdict: str
    tier_b_pauses: TierBPauseSummary
    parity_health: ParityHealthSummary
    seats: list[SeatObservation]
    files_scanned: list[str] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)
    plain_english_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "observed_utc": self.observed_utc,
            "stage_b_issue": self.stage_b_issue,
            "stage_b_status": self.stage_b_status,
            "seats_total": self.seats_total,
            "live_verified_count": self.live_verified_count,
            "unit_verified_count": self.unit_verified_count,
            "failed_count": self.failed_count,
            "unverified_count": self.unverified_count,
            "honesty_verdict": self.honesty_verdict,
            "tier_b_pauses": self.tier_b_pauses.to_dict(),
            "parity_health": self.parity_health.to_dict(),
            "seats": [s.to_dict() for s in self.seats],
            "files_scanned": list(self.files_scanned),
            "parse_warnings": list(self.parse_warnings),
            "plain_english_summary": self.plain_english_summary,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_tier_b_category(raw: Any) -> str | None:
    """Normalize a raw Tier B pause category string to a canonical key."""
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    return _TIER_B_ALIASES.get(key)


def _classify_honesty_tier(record: Mapping[str, Any]) -> str:
    """Classify a receipt strictly on the Honesty Ladder.

    Never inflates ``unit_verified`` (or unverified/mocked receipts) to
    ``live_verified``.
    """
    raw_tier = str(
        record.get("honesty_tier")
        or record.get("honesty_level")
        or record.get("verification_tier")
        or ""
    ).strip().lower()

    if raw_tier in _FAIL_TIERS:
        return "failed"
    if record.get("failed") is True:
        return "failed"
    status = str(record.get("status", "")).strip().lower()
    if status in _FAIL_TIERS:
        return "failed"

    if raw_tier in _UNIT_TIERS or record.get("unit_verified") is True:
        # Strict Honesty Ladder: unit_verified stays unit_verified even if live flags are absent.
        if raw_tier in _LIVE_TIERS or record.get("live_verified") is True:
            # Explicit conflict: downgrade to unit_verified rather than inflating.
            return "unit_verified"
        return "unit_verified"

    if raw_tier in _LIVE_TIERS or record.get("live_verified") is True:
        return "live_verified"

    return "unverified"


def _classify_parity_status(record: Mapping[str, Any]) -> str:
    """Classify Blood/Python parity status without fabricating green."""
    parity_obj = record.get("blood_python_parity")
    if parity_obj is None:
        parity_obj = record.get("parity")

    if isinstance(parity_obj, bool):
        return "matched" if parity_obj else "degraded"
    if isinstance(parity_obj, Mapping):
        if isinstance(parity_obj.get("matched"), bool):
            return "matched" if parity_obj["matched"] else "degraded"
        if isinstance(parity_obj.get("ok"), bool):
            return "matched" if parity_obj["ok"] else "degraded"
        raw_status = str(parity_obj.get("status", "")).strip().lower()
        if raw_status in _PARITY_PASS:
            return "matched"
        if raw_status in _PARITY_FAIL:
            return "degraded"
        return "missing"
    if isinstance(parity_obj, str):
        raw = parity_obj.strip().lower()
        if raw in _PARITY_PASS:
            return "matched"
        if raw in _PARITY_FAIL:
            return "degraded"
    return "missing"


def _extract_timestamp(record: Mapping[str, Any]) -> str | None:
    for key in ("timestamp", "captured_utc", "observed_utc", "completed_utc", "utc", "ts"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_tier_b_events(
    record: Mapping[str, Any],
    *,
    by_category: dict[str, int],
) -> tuple[int, int]:
    """Extract pending and resolved Tier B pause counts from a receipt."""
    raw_events = record.get("tier_b_pauses")
    if raw_events is None:
        raw_events = record.get("tier_b_events")
    if not isinstance(raw_events, list):
        return 0, 0

    pending = 0
    resolved = 0
    for event in raw_events:
        if not isinstance(event, Mapping):
            continue
        category = normalize_tier_b_category(event.get("category") or event.get("type"))
        if category is None:
            category = "other"
        by_category[category] = by_category.get(category, 0) + 1

        event_status = str(event.get("status", "")).strip().lower()
        if event.get("resolved") is True or event_status in {"resolved", "approved", "cleared"}:
            resolved += 1
        else:
            pending += 1
    return pending, resolved


def _load_receipts_from_dir(
    seat_proof_dir: Path,
) -> tuple[list[tuple[dict[str, Any], str]], list[str], list[str]]:
    records: list[tuple[dict[str, Any], str]] = []
    files_scanned: list[str] = []
    parse_warnings: list[str] = []

    if not seat_proof_dir.is_dir():
        return records, files_scanned, parse_warnings

    candidates = sorted(
        (
            p
            for p in seat_proof_dir.iterdir()
            if p.is_file()
            and not p.name.startswith(".")
            and p.suffix.lower() in {".json", ".jsonl"}
        ),
        key=lambda p: p.name,
    )
    for path in candidates:
        files_scanned.append(path.name)
        if path.suffix.lower() == ".jsonl":
            try:
                raw_text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                parse_warnings.append(f"{path.name}: read error ({exc})")
                continue
            for line_no, line in enumerate(raw_text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError as exc:
                    parse_warnings.append(f"{path.name}:{line_no}: invalid JSON ({exc})")
                    continue
                if isinstance(obj, dict):
                    records.append((obj, path.name))
        else:
            try:
                obj = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                parse_warnings.append(f"{path.name}: invalid JSON ({exc})")
                continue
            if isinstance(obj, dict):
                seats_list = obj.get("seats")
                if isinstance(seats_list, list):
                    for item in seats_list:
                        if isinstance(item, dict):
                            records.append((item, path.name))
                else:
                    records.append((obj, path.name))
    return records, files_scanned, parse_warnings


def render_seat_hud_summary(snapshot: LiveSeatHudSnapshot | Mapping[str, Any]) -> str:
    """Render a concise, deterministic plain-English RSI HUD summary."""
    data = snapshot.to_dict() if isinstance(snapshot, LiveSeatHudSnapshot) else snapshot
    total = int(data.get("seats_total", 0) or 0)
    live_n = int(data.get("live_verified_count", 0) or 0)
    unit_n = int(data.get("unit_verified_count", 0) or 0)
    failed_n = int(data.get("failed_count", 0) or 0)
    verdict = str(data.get("honesty_verdict", "no_data"))
    stage_b_issue = str(data.get("stage_b_issue", STAGE_B_ISSUE))
    stage_b_status = str(data.get("stage_b_status", STAGE_B_STATUS))

    tier_b = data.get("tier_b_pauses") if isinstance(data.get("tier_b_pauses"), Mapping) else {}
    tier_b_total = int(tier_b.get("total_events", 0) or 0)
    tier_b_pending = int(tier_b.get("pending_count", 0) or 0)

    parity = data.get("parity_health") if isinstance(data.get("parity_health"), Mapping) else {}
    parity_status = str(parity.get("status", "missing"))

    if total == 0:
        return (
            f"Multi-Seat HUD [no_data]: 0 seats observed; "
            f"tier_b_pauses=0; parity={parity_status}; stage_b={stage_b_issue} ({stage_b_status})."
        )

    return (
        f"Multi-Seat HUD [{verdict}]: {live_n}/{total} live_verified, "
        f"{unit_n} unit_verified, {failed_n} failed; "
        f"tier_b_pauses={tier_b_total} (pending={tier_b_pending}); "
        f"parity={parity_status}; stage_b={stage_b_issue} ({stage_b_status})."
    )


def observe_live_seat_receipts(
    receipts: Sequence[Mapping[str, Any]] | None = None,
    *,
    seat_proof_dir: Path | str | None = None,
    observed_utc: str | None = None,
) -> LiveSeatHudSnapshot:
    """Build a deterministic, read-only multi-seat proof HUD snapshot."""
    raw_items: list[tuple[Mapping[str, Any], str]] = []
    files_scanned: list[str] = []
    parse_warnings: list[str] = []

    if seat_proof_dir is not None:
        loaded, files_scanned, parse_warnings = _load_receipts_from_dir(Path(seat_proof_dir).resolve())
        raw_items.extend(loaded)

    if receipts is not None:
        for item in receipts:
            if isinstance(item, Mapping):
                raw_items.append((item, str(item.get("source") or "memory")))

    by_category: dict[str, int] = {cat: 0 for cat in TIER_B_CATEGORIES}
    seat_observations: list[SeatObservation] = []
    total_pending = 0
    total_resolved = 0

    for idx, (record, source) in enumerate(raw_items):
        seat_id = str(record.get("seat_id") or record.get("id") or f"seat-{idx}").strip()
        if not seat_id:
            seat_id = f"seat-{idx}"
        honesty_tier = _classify_honesty_tier(record)
        parity_status = _classify_parity_status(record)
        pending, resolved = _extract_tier_b_events(record, by_category=by_category)
        total_pending += pending
        total_resolved += resolved

        seat_observations.append(
            SeatObservation(
                seat_id=seat_id,
                honesty_tier=honesty_tier,
                source=source,
                timestamp=_extract_timestamp(record),
                parity_status=parity_status,
                tier_b_pending=pending,
                tier_b_resolved=resolved,
                notes=str(record.get("notes") or record.get("reason") or "").strip(),
            )
        )

    # Deterministic ordering for zero-bounce HUD output.
    seat_observations.sort(key=lambda s: (s.seat_id, s.source, s.timestamp or ""))

    live_count = sum(1 for s in seat_observations if s.honesty_tier == "live_verified")
    unit_count = sum(1 for s in seat_observations if s.honesty_tier == "unit_verified")
    failed_count = sum(1 for s in seat_observations if s.honesty_tier == "failed")
    unverified_count = sum(1 for s in seat_observations if s.honesty_tier == "unverified")
    total_seats = len(seat_observations)

    if total_seats == 0:
        honesty_verdict = "no_data"
    elif failed_count > 0:
        honesty_verdict = "failed"
    elif live_count == total_seats:
        honesty_verdict = "live_verified"
    elif unit_count > 0 and live_count == 0:
        honesty_verdict = "unit_verified_only"
    elif live_count > 0:
        honesty_verdict = "partial_live_verified"
    else:
        honesty_verdict = "unverified"

    parity_matched = sum(1 for s in seat_observations if s.parity_status == "matched")
    parity_degraded = sum(1 for s in seat_observations if s.parity_status == "degraded")
    parity_missing = sum(1 for s in seat_observations if s.parity_status == "missing")
    parity_checked = parity_matched + parity_degraded

    if parity_checked == 0:
        parity_overall = "missing"
    elif parity_degraded > 0:
        parity_overall = "degraded"
    elif parity_missing > 0:
        parity_overall = "partial"
    else:
        parity_overall = "healthy"

    tier_b_summary = TierBPauseSummary(
        total_events=total_pending + total_resolved,
        pending_count=total_pending,
        resolved_count=total_resolved,
        by_category={k: by_category[k] for k in sorted(by_category)},
    )
    parity_summary = ParityHealthSummary(
        status=parity_overall,
        seats_checked=parity_checked,
        seats_matched=parity_matched,
        seats_degraded=parity_degraded,
        seats_missing=parity_missing,
    )

    snapshot = LiveSeatHudSnapshot(
        schema_version=SCHEMA_VERSION,
        observed_utc=observed_utc or _utc_now_iso(),
        stage_b_issue=STAGE_B_ISSUE,
        stage_b_status=STAGE_B_STATUS,
        seats_total=total_seats,
        live_verified_count=live_count,
        unit_verified_count=unit_count,
        failed_count=failed_count,
        unverified_count=unverified_count,
        honesty_verdict=honesty_verdict,
        tier_b_pauses=tier_b_summary,
        parity_health=parity_summary,
        seats=seat_observations,
        files_scanned=files_scanned,
        parse_warnings=parse_warnings,
    )
    return LiveSeatHudSnapshot(
        schema_version=snapshot.schema_version,
        observed_utc=snapshot.observed_utc,
        stage_b_issue=snapshot.stage_b_issue,
        stage_b_status=snapshot.stage_b_status,
        seats_total=snapshot.seats_total,
        live_verified_count=snapshot.live_verified_count,
        unit_verified_count=snapshot.unit_verified_count,
        failed_count=snapshot.failed_count,
        unverified_count=snapshot.unverified_count,
        honesty_verdict=snapshot.honesty_verdict,
        tier_b_pauses=snapshot.tier_b_pauses,
        parity_health=snapshot.parity_health,
        seats=snapshot.seats,
        files_scanned=snapshot.files_scanned,
        parse_warnings=snapshot.parse_warnings,
        plain_english_summary=render_seat_hud_summary(snapshot),
    )
