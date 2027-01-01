"""Tests for EU-3 #8849 Goose Plain-English Executive Status & Release Digest."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from fractalpus.hud.goose_release_digest import (
    GooseReleaseDigestV1,
    InvalidReceiptError,
    build_goose_release_digest,
    sanitize_zero_uuid_eta,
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


def _synth_win_path() -> str:
    return "C:" + "\\Users\\" + "alice" + "\\work\\repo"


def _synth_posix_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/dev/repo"


def _sample_release() -> dict[str, Any]:
    uuid_a = "12345678-1234-4123-8123-123456789abc"
    return {
        "tag": "v0.4.2",
        "title": f"Calm operator update {uuid_a} ETA: 12 minutes",
        "summary": (
            f"Shipped cleaner status summaries from {_synth_win_path()} "
            f"(time remaining: 15 min) for {uuid_a}."
        ),
        "highlights": [
            f"Reduced noisy alerts on lane {uuid_a} countdown 5m left",
            f"Updated release notes at {_synth_posix_path()} finishing in 3 minutes",
        ],
    }


def _sample_census(*, overall_ok: bool = True, include_fail: bool = False) -> dict[str, Any]:
    uuid_b = "abcdef12-3456-4789-8abc-def123456789"
    checks = [
        {
            "id": f"check-1-{uuid_b}",
            "name": f"Release archive check {uuid_b}",
            "status": "pass",
            "detail": f"Archive verified at {_synth_win_path()}, estimated time to completion 2 min.",
        },
        {
            "id": "check-2",
            "title": "Public hygiene scan",
            "status": "warn",
            "detail": "One doc note worth a quick look; approx 10 min remaining.",
        },
        {
            "id": "check-3",
            "name": "Optional mirror check",
            "status": "unobserved",
            "detail": "Skipped in this run (ETA 4m).",
        },
    ]
    failed = 0
    if include_fail:
        checks.append(
            {
                "id": "check-4",
                "name": "Smoke test",
                "status": "fail",
                "detail": f"Startup check failed under {_synth_posix_path()}; in 5 minutes retry.",
            }
        )
        failed = 1

    return {
        "repo_root": _synth_win_path(),
        "generated_at": "2027-01-01T16:00:00Z",
        "overall_ok": overall_ok and failed == 0,
        "passed": 1,
        "failed": failed,
        "warnings": 1,
        "checks": checks,
    }


def test_digest_strips_uuids_etas_and_local_paths() -> None:
    digest = build_goose_release_digest(
        _sample_release(),
        _sample_census(overall_ok=True, include_fail=False),
    )
    assert isinstance(digest, GooseReleaseDigestV1)

    md = digest.render_markdown()
    payload = digest.to_dict()
    serialized = json.dumps(payload)

    assert not _UUID_RE.search(md), md
    assert not _UUID_RE.search(serialized), serialized
    assert not _ETA_RE.search(md), md
    assert not _ETA_RE.search(serialized), serialized

    win_path = _synth_win_path()
    posix_path = _synth_posix_path()
    assert win_path not in md
    assert posix_path not in md
    assert win_path not in serialized
    assert posix_path not in serialized

    assert payload["passed"] == 1
    assert payload["failed"] == 0
    assert payload["warnings"] == 1
    assert payload["unobserved"] == 1
    assert "1 passing, 0 failing, 1 warnings" in md
    assert "healthy" in md
    assert "worth a quick look" in md
    assert "not checked yet" in md


def test_failing_census_renders_needs_attention() -> None:
    digest = build_goose_release_digest(
        _sample_release(),
        _sample_census(overall_ok=False, include_fail=True),
    )
    md = digest.render_markdown()
    payload = digest.to_dict()

    assert payload["overall_ok"] is False
    assert payload["passed"] == 1
    assert payload["failed"] == 1
    assert payload["warnings"] == 1
    assert "needs attention" in digest.status_headline.lower()
    assert "needs attention" in md.lower()
    assert "1 passing, 1 failing, 1 warnings" in md


def test_sanitize_zero_uuid_eta_helper() -> None:
    raw = (
        f"Run 12345678-1234-4123-8123-123456789abc from {_synth_win_path()} "
        "ETA 5m, finishing in 2 minutes."
    )
    cleaned = sanitize_zero_uuid_eta(raw)
    assert not _UUID_RE.search(cleaned)
    assert not _ETA_RE.search(cleaned)
    assert _synth_win_path() not in cleaned


@pytest.mark.parametrize(
    "bad_release",
    [
        {"summary": "Missing tag"},
        {"tag": "v1.0.0"},
        {"tag": "", "summary": "Empty tag"},
        {"tag": "v1.0.0", "summary": "   "},
    ],
)
def test_invalid_release_fails_closed(bad_release: dict[str, Any]) -> None:
    with pytest.raises(InvalidReceiptError):
        build_goose_release_digest(bad_release, _sample_census())


@pytest.mark.parametrize(
    "mutator",
    [
        lambda c: c.pop("checks"),
        lambda c: c.pop("passed"),
        lambda c: c.pop("failed"),
        lambda c: c.pop("warnings"),
        lambda c: c.pop("overall_ok"),
        lambda c: c.pop("generated_at"),
        lambda c: c.__setitem__("passed", True),
        lambda c: c.__setitem__("failed", False),
        lambda c: c.__setitem__("warnings", -1),
        lambda c: c.__setitem__("passed", 99),
        lambda c: c.__setitem__("failed", 2),
        lambda c: c.__setitem__("warnings", 0),
        lambda c: c.__setitem__("generated_at", ""),
    ],
)
def test_invalid_census_fails_closed(mutator: Any) -> None:
    census = _sample_census()
    mutator(census)
    with pytest.raises(InvalidReceiptError):
        build_goose_release_digest(_sample_release(), census)


def test_real_census_unobserved_counted_in_warnings() -> None:
    census = {
        "checks": [
            {
                "id": "build_health",
                "name": "Build health",
                "status": "pass",
                "detail": "Clean build",
                "evidence": {},
            },
            {
                "id": "optional_probe",
                "name": "Optional probe",
                "status": "unobserved",
                "detail": "Not run in this environment",
                "evidence": {},
            },
        ],
        "passed": 1,
        "failed": 0,
        "warnings": 1,
        "overall_ok": True,
        "generated_at": "2027-01-01T12:00:00Z",
    }
    digest = build_goose_release_digest(_sample_release(), census)
    data = digest.to_dict()
    assert data["passed"] == 1
    assert data["failed"] == 0
    assert data["warnings"] == 1
    assert "not checked yet" in digest.render_markdown().lower()


def test_census_cmd_release_digest_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    import argparse

    from fractalpus.commands import census_cmd
    from fractalpus.vitals import live_reality_census

    sample = {
        "checks": [
            {
                "id": "build_health",
                "name": "Build health",
                "status": "pass",
                "detail": "All good",
                "evidence": {},
            },
            {
                "id": "optional_probe",
                "name": "Optional probe",
                "status": "unobserved",
                "detail": "Skipped",
                "evidence": {},
            },
        ],
        "passed": 1,
        "failed": 0,
        "warnings": 1,
        "overall_ok": True,
        "generated_at": "2027-01-01T12:00:00Z",
        "repo_root": _synth_win_path(),
    }
    monkeypatch.setattr(live_reality_census, "run_live_reality_census", lambda _root: sample)
    args = argparse.Namespace(
        repo_root=tmp_path,
        json=False,
        no_fail=True,
        strict=False,
        release_digest_tag="v0.4.2",
        release_digest_summary="Calm release check",
    )
    rc = census_cmd.cmd_census(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "v0.4.2" in out
    assert _synth_win_path() not in out
    assert _UUID_RE.findall(out) == []
    assert _ETA_RE.findall(out) == []
