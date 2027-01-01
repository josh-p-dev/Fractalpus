"""Adversarial tests for FE-3 #8920 Goose 1M-user scale readiness scorecard."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fractalpus.hud.goose_release_digest import (
    InvalidReceiptError,
    build_goose_release_digest,
)
from fractalpus.hud.scale_readiness_scorecard import (
    REQUIRED_PILLARS,
    ScaleReadinessScorecardV1,
    build_scale_readiness_scorecard,
)

_UUID_RE = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)
_ETA_RE = re.compile(
    r"(?i)\bETA\b|estimated time (?:of arrival|remaining|to completion)|"
    r"time remaining|time to completion|countdown|"
    r"approx(?:imately)?\s+~?\d+\s*(?:min|minute|hr|hour|sec|second|day)s?\s+(?:left|remaining)|"
    r"\bin\s+~?\d+\s*(?:min|minute|hr|hour|sec|second)s?\b|"
    r"finish(?:es|ing)?\s+in\b"
)
_ID_SOUP_RE = re.compile(
    r"(?i)\b(?:lane|conv|conversation|session|trace|span|cid|uid)[_-]?[0-9a-f]{8,}\b"
)


def _synth_win_path() -> str:
    return "C:" + "\\Users\\" + "alice" + "\\work\\repo"


def _synth_posix_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/dev/repo"


def _fixed_now() -> datetime:
    return datetime(2027, 1, 1, 18, 0, 0, tzinfo=timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _all_fresh_passing(*, now: datetime | None = None) -> dict[str, dict[str, str]]:
    ref = now or _fixed_now()
    fresh = _iso_utc(ref - timedelta(hours=1))
    return {
        "runtime_truth": {
            "status": "pass",
            "verified_at": fresh,
            "detail": "Live runtime checks matched expected healthy behavior.",
        },
        "pqc_security": {
            "status": "pass",
            "verified_at": fresh,
            "detail": "Post-quantum signing and verification checks passed cleanly.",
        },
        "native_speed": {
            "status": "pass",
            "verified_at": fresh,
            "detail": "Native fast path stayed responsive under load.",
        },
        "autonomy_soak": {
            "status": "pass",
            "verified_at": fresh,
            "detail": "Extended autonomous soak completed with clean recovery.",
        },
        "cross_harness": {
            "status": "pass",
            "verified_at": fresh,
            "detail": "All supported harnesses agreed on tool and handoff contracts.",
        },
    }


def _sample_release() -> dict[str, Any]:
    return {
        "tag": "v0.9.0",
        "summary": "Calm scale readiness update for operators.",
        "highlights": ["Added plain-English readiness scorecard."],
    }


def _sample_census() -> dict[str, Any]:
    return {
        "generated_at": _iso_utc(_fixed_now()),
        "overall_ok": True,
        "passed": 1,
        "failed": 0,
        "warnings": 0,
        "checks": [
            {
                "id": "build_health",
                "name": "Build health",
                "status": "pass",
                "detail": "Release artifacts verified.",
            }
        ],
    }


def test_all_five_fresh_passing_pillars_grade_a() -> None:
    scorecard = build_scale_readiness_scorecard(
        _all_fresh_passing(),
        now=_fixed_now(),
        max_age_hours=24.0,
    )
    assert isinstance(scorecard, ScaleReadinessScorecardV1)
    assert scorecard.ready is True
    assert scorecard.grade == "A"
    assert scorecard.verified_count == 5
    assert scorecard.total_required == 5
    assert scorecard.unverified_pillars == ()

    md = scorecard.render_markdown()
    payload = scorecard.to_dict()
    serialized = json.dumps(payload)

    assert "Scale Readiness Scorecard" in md
    assert "Readiness Grade:** A" in md
    for pillar in REQUIRED_PILLARS:
        assert pillar in md
    assert not _UUID_RE.search(md)
    assert not _UUID_RE.search(serialized)
    assert not _ETA_RE.search(md)
    assert not _ETA_RE.search(serialized)
    assert not _ID_SOUP_RE.search(md)
    assert not _ID_SOUP_RE.search(serialized)
    assert _synth_win_path() not in md
    assert _synth_posix_path() not in md


def test_scrubs_uuids_etas_id_soup_and_host_paths() -> None:
    receipts = _all_fresh_passing()
    uuid_val = "12345678-1234-4123-8123-123456789abc"
    receipts["runtime_truth"]["detail"] = (
        f"Verified lane_0123456789abcdef run {uuid_val} at {_synth_win_path()} "
        "ETA: 12 minutes, finishing in 3 minutes."
    )
    receipts["pqc_security"]["detail"] = (
        f"Checked keys under {_synth_posix_path()} (time remaining: 8 min) "
        f"conv-abcdef123456 {uuid_val}."
    )

    scorecard = build_scale_readiness_scorecard(receipts, now=_fixed_now())
    md = scorecard.render_markdown()
    serialized = json.dumps(scorecard.to_dict())

    for text in (md, serialized):
        assert not _UUID_RE.search(text), text
        assert not _ETA_RE.search(text), text
        assert not _ID_SOUP_RE.search(text), text
        assert _synth_win_path() not in text
        assert _synth_posix_path() not in text


@pytest.mark.parametrize("missing_pillar", REQUIRED_PILLARS)
def test_missing_any_required_pillar_fails_closed(missing_pillar: str) -> None:
    receipts = _all_fresh_passing()
    receipts.pop(missing_pillar)

    scorecard = build_scale_readiness_scorecard(receipts, now=_fixed_now())
    assert scorecard.ready is False
    assert scorecard.grade != "A"
    assert missing_pillar in scorecard.unverified_pillars
    assert missing_pillar in scorecard.summary
    assert missing_pillar in scorecard.render_markdown()


@pytest.mark.parametrize("pillar", REQUIRED_PILLARS)
@pytest.mark.parametrize("bad_status", ["fail", "warn", "unobserved"])
def test_non_pass_status_fails_closed(pillar: str, bad_status: str) -> None:
    receipts = _all_fresh_passing()
    receipts[pillar]["status"] = bad_status

    scorecard = build_scale_readiness_scorecard(receipts, now=_fixed_now())
    assert scorecard.ready is False
    assert scorecard.grade != "A"
    assert pillar in scorecard.unverified_pillars
    assert pillar in scorecard.summary
    assert pillar in scorecard.render_markdown()


@pytest.mark.parametrize("stale_pillar", REQUIRED_PILLARS)
def test_stale_receipt_fails_closed(stale_pillar: str) -> None:
    now = _fixed_now()
    receipts = _all_fresh_passing(now=now)
    receipts[stale_pillar]["verified_at"] = _iso_utc(now - timedelta(hours=48))

    scorecard = build_scale_readiness_scorecard(
        receipts,
        now=now,
        max_age_hours=24.0,
    )
    assert scorecard.ready is False
    assert scorecard.grade != "A"
    assert stale_pillar in scorecard.unverified_pillars
    assert stale_pillar in scorecard.summary
    assert "stale" in scorecard.render_markdown().lower()


def test_future_skewed_and_unparseable_timestamps_fail_closed() -> None:
    now = _fixed_now()
    receipts = _all_fresh_passing(now=now)
    receipts["native_speed"]["verified_at"] = _iso_utc(now + timedelta(hours=2))
    receipts["cross_harness"]["verified_at"] = "not-a-timestamp"
    receipts["autonomy_soak"]["verified_at"] = "2027-01-01T17:00:00"

    scorecard = build_scale_readiness_scorecard(receipts, now=now)
    assert scorecard.ready is False
    assert scorecard.grade != "A"
    assert scorecard.unverified_pillars == (
        "native_speed",
        "autonomy_soak",
        "cross_harness",
    )


def test_digest_wiring_preserves_backcompat_and_embeds_scorecard() -> None:
    plain_digest = build_goose_release_digest(_sample_release(), _sample_census())
    assert plain_digest.scale_readiness is None
    assert "scale_readiness" not in plain_digest.to_dict()
    assert "Scale Readiness Scorecard" not in plain_digest.render_markdown()

    receipts = _all_fresh_passing()
    uuid_val = "abcdef12-3456-4789-8abc-def123456789"
    receipts["native_speed"]["detail"] = (
        f"Benchmarked cleanly {uuid_val} from {_synth_win_path()} ETA 5m."
    )
    scorecard = build_scale_readiness_scorecard(receipts, now=_fixed_now())

    digest_from_card = build_goose_release_digest(
        _sample_release(),
        _sample_census(),
        scale_readiness=scorecard,
    )
    md = digest_from_card.render_markdown()
    payload = digest_from_card.to_dict()
    serialized = json.dumps(payload)

    assert "Scale Readiness Scorecard" in md
    assert payload["scale_readiness"]["ready"] is True
    assert payload["scale_readiness"]["grade"] == "A"
    assert not _UUID_RE.search(md)
    assert not _UUID_RE.search(serialized)
    assert not _ETA_RE.search(md)
    assert not _ETA_RE.search(serialized)
    assert _synth_win_path() not in md
    assert _synth_win_path() not in serialized

    now_receipts = _all_fresh_passing(now=datetime.now(timezone.utc))
    digest_from_mapping = build_goose_release_digest(
        _sample_release(),
        _sample_census(),
        scale_readiness=now_receipts,
    )
    assert digest_from_mapping.scale_readiness is not None
    assert digest_from_mapping.scale_readiness["ready"] is True

    with pytest.raises(InvalidReceiptError):
        build_goose_release_digest(
            _sample_release(),
            _sample_census(),
            scale_readiness="invalid",
        )
