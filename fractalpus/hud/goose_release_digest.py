"""Goose Plain-English Executive Status & Release Digest Generator.

EU-3 (#8849): Produces warm, plain-English, zero-jargon release digests from
release metadata and live-reality census receipts while strictly enforcing:
- Bucket-A redaction via ``redact_mission_text`` (secrets, host paths, emails,
  usernames, UUIDs).
- Zero-UUID & zero-ETA sanitization (#8277) on both input fields and final
  rendered/serialized output (defense-in-depth).
- Fail-closed receipt validation (``InvalidReceiptError``) with zero silent
  fallback defaults fabricating pass counts or timestamps.
- Faithful preservation of exact verified ``passed``, ``failed``, ``warnings``
  counts and honest framing when ``overall_ok`` is False or ``failed > 0``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.humanizer.mission_control_narrator import redact_mission_text

__all__ = [
    "GooseReleaseDigestV1",
    "InvalidReceiptError",
    "build_goose_release_digest",
    "sanitize_zero_uuid_eta",
]

_SCHEMA_VERSION = "goose_release_digest.v1"

_ALLOWED_STATUSES = frozenset({"pass", "fail", "warn", "unobserved"})

_STATUS_PLAIN: Mapping[str, str] = {
    "pass": "healthy",
    "fail": "needs attention",
    "warn": "worth a quick look",
    "unobserved": "not checked yet",
}

_UUID_PATTERN = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)

# Raw lane / conversation / session ID soup like "lane_0123456789abcdef" or "conv-abcd1234ef56"
_RAW_ID_SOUP_PATTERN = re.compile(
    r"(?i)\b(?:lane|conv|conversation|session|trace|span|cid|uid)[_-]?[0-9a-f]{8,}\b"
)

# ETA / time-to-completion / countdown phrases (#8277)
_ETA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bestimated\s+time\s+(?:of\s+arrival|remaining|to\s+completion)\b[^.;,\n]*"),
    re.compile(r"(?i)\btime\s+(?:remaining|to\s+completion)\b[^.;,\n]*"),
    re.compile(r"(?i)\bcountdown\b[^.;,\n]*"),
    re.compile(
        r"(?i)\bapprox(?:imately)?\s+~?\d+\s*"
        r"(?:min|minute|hr|hour|sec|second|day)s?\s+(?:left|remaining)\b"
    ),
    re.compile(
        r"(?i)\bfinish(?:es|ing)?\s+in\s+~?\d+\s*"
        r"(?:min|minute|hr|hour|sec|second|day)s?\b"
    ),
    re.compile(r"(?i)\bfinish(?:es|ing)?\s+in\b"),
    re.compile(
        r"(?i)\bin\s+~?\d+\s*(?:min|minute|hr|hour|sec|second)s?\b"
    ),
    re.compile(r"(?i)\bETA\s*[:=]\s*[^.;,\n]+"),
    re.compile(r"(?i)\bETA\b"),
)

_MULTISPACE_PATTERN = re.compile(r"[ \t]{2,}")
_EMPTY_PARENS_PATTERN = re.compile(r"\(\s*\)")


class InvalidReceiptError(ValueError):
    """Raised when release metadata or census receipt fails strict validation."""


def sanitize_zero_uuid_eta(
    text: str,
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    """Redact secrets/paths/usernames and strip UUIDs, ID soup, and ETA text."""
    cleaned, _ = redact_mission_text(text, known_usernames=known_usernames)
    cleaned = _UUID_PATTERN.sub("", cleaned)
    cleaned = _RAW_ID_SOUP_PATTERN.sub("", cleaned)
    cleaned = cleaned.replace("[redacted id]", "")
    for pattern in _ETA_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = _EMPTY_PARENS_PATTERN.sub("", cleaned)
    cleaned = _MULTISPACE_PATTERN.sub(" ", cleaned)
    return cleaned.strip(" \t,;:-")


def _scrub_value(value: Any, *, known_usernames: Sequence[str]) -> Any:
    """Defense-in-depth recursive scrub for serialized dict string fields."""
    if isinstance(value, str):
        return sanitize_zero_uuid_eta(value, known_usernames=known_usernames)
    if isinstance(value, list):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, dict):
        return {
            k: _scrub_value(v, known_usernames=known_usernames)
            for k, v in value.items()
        }
    return value


def _require_non_empty_str(mapping: Mapping[str, Any], field_name: str, context: str) -> str:
    if field_name not in mapping:
        raise InvalidReceiptError(f"Missing required {context} field: {field_name!r}")
    val = mapping[field_name]
    if not isinstance(val, str) or not val.strip():
        raise InvalidReceiptError(
            f"Field {field_name!r} in {context} must be a non-empty string"
        )
    return val.strip()


def _require_non_negative_int(mapping: Mapping[str, Any], field_name: str, context: str) -> int:
    if field_name not in mapping:
        raise InvalidReceiptError(f"Missing required {context} field: {field_name!r}")
    val = mapping[field_name]
    if isinstance(val, bool) or not isinstance(val, int):
        raise InvalidReceiptError(
            f"Field {field_name!r} in {context} must be an int (not bool)"
        )
    if val < 0:
        raise InvalidReceiptError(
            f"Field {field_name!r} in {context} must be non-negative (got {val})"
        )
    return val


def _validate_release(release: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    if not isinstance(release, Mapping):
        raise InvalidReceiptError("release metadata must be a mapping")

    tag = ""
    for key in ("tag", "version"):
        val = release.get(key)
        if isinstance(val, str) and val.strip():
            tag = val.strip()
            break
    if not tag:
        raise InvalidReceiptError("Missing required release field: 'tag' or 'version'")

    headline = ""
    for key in ("headline", "summary", "title"):
        val = release.get(key)
        if isinstance(val, str) and val.strip():
            headline = val.strip()
            break
    if not headline:
        raise InvalidReceiptError(
            "Missing required release field: one of 'headline', 'summary', or 'title'"
        )

    highlights: list[str] = []
    raw_items = release.get("highlights")
    if raw_items is None:
        raw_items = release.get("notes")
    if raw_items is not None:
        if isinstance(raw_items, (str, bytes)) or not isinstance(raw_items, Sequence):
            raise InvalidReceiptError(
                "release 'highlights'/'notes' must be a sequence of strings"
            )
        for item in raw_items:
            if not isinstance(item, str):
                raise InvalidReceiptError(
                    "release 'highlights'/'notes' entries must be strings"
                )
            if item.strip():
                highlights.append(item.strip())

    return tag, headline, highlights


def _validate_census(
    census: Mapping[str, Any],
) -> tuple[list[dict[str, str]], int, int, int, bool, str]:
    if not isinstance(census, Mapping):
        raise InvalidReceiptError("census receipt must be a mapping")

    if "checks" not in census or not isinstance(census["checks"], list):
        raise InvalidReceiptError("Missing or invalid required census field: 'checks' (list)")

    passed = _require_non_negative_int(census, "passed", "census")
    failed = _require_non_negative_int(census, "failed", "census")
    warnings = _require_non_negative_int(census, "warnings", "census")

    if "overall_ok" not in census or not isinstance(census["overall_ok"], bool):
        raise InvalidReceiptError(
            "Missing or invalid required census field: 'overall_ok' (bool)"
        )
    overall_ok = census["overall_ok"]

    generated_at = _require_non_empty_str(census, "generated_at", "census")

    validated_checks: list[dict[str, str]] = []
    actual_pass = 0
    actual_fail = 0
    actual_warn = 0
    actual_unobserved = 0

    for idx, entry in enumerate(census["checks"]):
        if not isinstance(entry, Mapping):
            raise InvalidReceiptError(f"census.checks[{idx}] must be a dict")
        check_id = _require_non_empty_str(entry, "id", f"census.checks[{idx}]")
        status = _require_non_empty_str(entry, "status", f"census.checks[{idx}]").lower()
        if status not in _ALLOWED_STATUSES:
            raise InvalidReceiptError(
                f"census.checks[{idx}].status must be one of {sorted(_ALLOWED_STATUSES)}"
            )
        detail = _require_non_empty_str(entry, "detail", f"census.checks[{idx}]")

        label = ""
        for key in ("title", "name"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                label = val.strip()
                break
        if not label:
            raise InvalidReceiptError(
                f"census.checks[{idx}] must have a non-empty 'title' or 'name'"
            )

        if status == "pass":
            actual_pass += 1
        elif status == "fail":
            actual_fail += 1
        elif status == "warn":
            actual_warn += 1
        elif status == "unobserved":
            actual_unobserved += 1

        validated_checks.append(
            {
                "id": check_id,
                "label": label,
                "status": status,
                "detail": detail,
            }
        )

    if passed != actual_pass:
        raise InvalidReceiptError(
            f"census.passed ({passed}) does not match count of 'pass' checks ({actual_pass})"
        )
    if failed != actual_fail:
        raise InvalidReceiptError(
            f"census.failed ({failed}) does not match count of 'fail' checks ({actual_fail})"
        )
    valid_warnings = {actual_warn, actual_warn + actual_unobserved}
    if warnings not in valid_warnings:
        raise InvalidReceiptError(
            f"census.warnings ({warnings}) does not match count of 'warn' ({actual_warn}) "
            f"or 'warn'+'unobserved' ({actual_warn + actual_unobserved}) checks"
        )

    return validated_checks, passed, failed, warnings, overall_ok, generated_at


@dataclass(frozen=True)
class GooseReleaseDigestV1:
    """Plain-English executive status and release digest (zero-UUID, zero-ETA)."""

    schema_version: str
    tag: str
    status_headline: str
    summary: str
    overall_ok: bool
    passed: int
    failed: int
    warnings: int
    unobserved: int
    generated_at: str
    highlights: list[str] = field(default_factory=list)
    checks: list[dict[str, str]] = field(default_factory=list)
    digest_markdown: str = ""
    scale_readiness: dict[str, Any] | None = None

    def render_markdown(self) -> str:
        """Return the scrubbed plain-English markdown digest."""
        return sanitize_zero_uuid_eta(self.digest_markdown)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict with defense-in-depth scrubbing."""
        raw: dict[str, Any] = {
            "schema_version": self.schema_version,
            "tag": self.tag,
            "status_headline": self.status_headline,
            "summary": self.summary,
            "overall_ok": self.overall_ok,
            "passed": self.passed,
            "failed": self.failed,
            "warnings": self.warnings,
            "unobserved": self.unobserved,
            "generated_at": self.generated_at,
            "highlights": list(self.highlights),
            "checks": [dict(c) for c in self.checks],
            "digest_markdown": self.digest_markdown,
        }
        if self.scale_readiness is not None:
            raw["scale_readiness"] = dict(self.scale_readiness)
        return _scrub_value(raw, known_usernames=())


def _build_status_headline(tag: str, overall_ok: bool, failed: int, warnings: int) -> str:
    if not overall_ok or failed > 0:
        if failed == 1:
            return f"Release {tag} needs attention (1 check needs attention)"
        if failed > 1:
            return f"Release {tag} needs attention ({failed} checks need attention)"
        return f"Release {tag} needs attention before moving forward"
    if warnings > 0:
        word = "item" if warnings == 1 else "items"
        return f"Release {tag} looks healthy, with {warnings} {word} worth a quick look"
    return f"Release {tag} is healthy and ready"


def _render_markdown(
    *,
    tag: str,
    status_headline: str,
    summary: str,
    passed: int,
    failed: int,
    warnings: int,
    unobserved: int,
    generated_at: str,
    highlights: Sequence[str],
    checks: Sequence[Mapping[str, str]],
    known_usernames: Sequence[str],
    scale_readiness_markdown: str = "",
) -> str:
    lines: list[str] = [
        f"# {status_headline}",
        "",
        summary,
        "",
        (
            f"**Health Snapshot:** {passed} passing, {failed} failing, "
            f"{warnings} warnings"
            + (f", {unobserved} not checked yet" if unobserved else "")
            + f" (checked at {generated_at})"
        ),
    ]

    if highlights:
        lines.append("")
        lines.append("## What Changed")
        for item in highlights:
            lines.append(f"- {item}")

    if checks:
        lines.append("")
        lines.append("## Health Checks")
        for check in checks:
            plain_status = _STATUS_PLAIN.get(check["status"], "not checked yet")
            lines.append(f"- **{check['label']}** ({plain_status}): {check['detail']}")

    if scale_readiness_markdown:
        lines.append("")
        lines.append(scale_readiness_markdown)

    body = "\n".join(lines)
    # Defense-in-depth scrub on rendered markdown.
    return "\n".join(
        sanitize_zero_uuid_eta(line, known_usernames=known_usernames)
        if line.strip()
        else ""
        for line in body.splitlines()
    ).strip()


def build_goose_release_digest(
    release: Mapping[str, Any],
    census: Mapping[str, Any],
    *,
    known_usernames: Sequence[str] = (),
    scale_readiness: Any = None,
) -> GooseReleaseDigestV1:
    """Validate release + census inputs and build a zero-UUID, zero-ETA digest."""
    raw_tag, raw_headline, raw_highlights = _validate_release(release)
    raw_checks, passed, failed, warnings, overall_ok, raw_generated_at = _validate_census(
        census
    )

    tag = sanitize_zero_uuid_eta(raw_tag, known_usernames=known_usernames)
    summary = sanitize_zero_uuid_eta(raw_headline, known_usernames=known_usernames)
    generated_at = sanitize_zero_uuid_eta(raw_generated_at, known_usernames=known_usernames)
    highlights = [
        cleaned
        for item in raw_highlights
        if (cleaned := sanitize_zero_uuid_eta(item, known_usernames=known_usernames))
    ]

    clean_checks: list[dict[str, str]] = []
    unobserved = 0
    for chk in raw_checks:
        status = chk["status"]
        if status == "unobserved":
            unobserved += 1
        clean_checks.append(
            {
                "id": sanitize_zero_uuid_eta(chk["id"], known_usernames=known_usernames),
                "label": sanitize_zero_uuid_eta(chk["label"], known_usernames=known_usernames),
                "status": status,
                "status_plain": _STATUS_PLAIN[status],
                "detail": sanitize_zero_uuid_eta(chk["detail"], known_usernames=known_usernames),
            }
        )

    status_headline = sanitize_zero_uuid_eta(
        _build_status_headline(tag, overall_ok, failed, warnings),
        known_usernames=known_usernames,
    )

    # Touch timezone.utc explicitly for consistent UTC metadata helpers if extended.
    _ = datetime.now(timezone.utc)

    scale_readiness_dict: dict[str, Any] | None = None
    scale_readiness_markdown = ""
    if scale_readiness is not None:
        from fractalpus.hud.scale_readiness_scorecard import (
            ScaleReadinessScorecardV1,
            build_scale_readiness_scorecard,
        )

        if isinstance(scale_readiness, ScaleReadinessScorecardV1):
            scorecard = scale_readiness
        elif isinstance(scale_readiness, Mapping):
            scorecard = build_scale_readiness_scorecard(
                scale_readiness,
                known_usernames=known_usernames,
            )
        else:
            raise InvalidReceiptError(
                "scale_readiness must be a ScaleReadinessScorecardV1 or mapping"
            )
        scale_readiness_dict = scorecard.to_dict()
        scale_readiness_markdown = scorecard.render_markdown()

    digest_markdown = _render_markdown(
        tag=tag,
        status_headline=status_headline,
        summary=summary,
        passed=passed,
        failed=failed,
        warnings=warnings,
        unobserved=unobserved,
        generated_at=generated_at,
        highlights=highlights,
        checks=clean_checks,
        known_usernames=known_usernames,
        scale_readiness_markdown=scale_readiness_markdown,
    )

    return GooseReleaseDigestV1(
        schema_version=_SCHEMA_VERSION,
        tag=tag,
        status_headline=status_headline,
        summary=summary,
        overall_ok=overall_ok,
        passed=passed,
        failed=failed,
        warnings=warnings,
        unobserved=unobserved,
        generated_at=generated_at,
        highlights=highlights,
        checks=clean_checks,
        digest_markdown=digest_markdown,
        scale_readiness=scale_readiness_dict,
    )
