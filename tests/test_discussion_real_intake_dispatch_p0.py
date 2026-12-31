"""Behavioral tests for UV-2 (#6898): full founder body, intake dispatch, and banner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.feedback.discussion_ingestor import ingest_discussions
from fractalpus.feedback.intake_dispatcher import (
    ALERTS_LOG_RELPATH,
    DISPATCH_STATE_RELPATH,
    dispatch_untriaged_intake_alerts,
    find_untriaged_founder_discussions,
    format_untriaged_banner,
)


def _make_discussion(
    *,
    number: int,
    login: str,
    association: str,
    title: str,
    body: str,
    closed: bool = False,
    updated_at: str = "2026-12-31T12:00:00Z",
) -> dict[str, object]:
    return {
        "id": f"D_{number}",
        "number": number,
        "url": f"https://github.com/josh-p-dev/Fractalpus/discussions/{number}",
        "title": title,
        "body": body,
        "closed": closed,
        "createdAt": "2026-12-31T11:00:00Z",
        "updatedAt": updated_at,
        "authorAssociation": association,
        "author": {"login": login},
        "category": {"name": "Ideas"},
    }


def test_ingest_default_repo_slug_skips_when_no_remote(tmp_path: Path) -> None:
    result = ingest_discussions(repo_root=tmp_path)
    assert result["ok"] is True
    assert result["skipped"] is True
    assert result["reason"] == "no_github_remote"
    assert result["ingested_count"] == 0
    assert result["skipped_closed"] == 0


def test_ingest_skips_closed_and_counts(tmp_path: Path) -> None:
    items = [
        _make_discussion(
            number=10,
            login="josh-p-dev",
            association="OWNER",
            title="Closed feedback",
            body="Already handled.",
            closed=True,
        ),
        _make_discussion(
            number=11,
            login="josh-p-dev",
            association="OWNER",
            title="Open feedback",
            body="Still needs triage.",
            closed=False,
        ),
    ]
    result = ingest_discussions(
        repo_root=tmp_path,
        fetcher=lambda _slug, limit=25: items,
    )
    assert result["ok"] is True
    assert result["skipped_closed"] == 1
    assert result["ingested_count"] == 1
    assert result["ingested"][0]["discussion_number"] == 11


def test_founder_body_preserved_full_untruncated_with_backticks(tmp_path: Path) -> None:
    long_body = (
        "Please fix `hooks/session_start.py` and keep `fractalpus/feedback/intake_dispatcher.py` clean.\n"
        + ("Detailed markdown line with `inline_code` and ```py\nprint('hi')\n```\n" * 30)
    )
    assert len(long_body) > 1000

    items = [
        _make_discussion(
            number=42,
            login="josh-p-dev",
            association="OWNER",
            title="Full founder title with `code`",
            body=long_body,
        ),
    ]
    result = ingest_discussions(
        repo_root=tmp_path,
        fetcher=lambda _slug, limit=25: items,
    )
    assert result["ingested_count"] == 1
    card_path = tmp_path / ".ops" / "feedback" / "intake" / "discussion_42.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["raw_body_discarded"] is False
    assert card["full_body"] == long_body
    assert card["full_title"] == "Full founder title with `code`"
    assert "`hooks/session_start.py`" in card["full_body"]
    assert "sanitized_title" in card
    assert "sanitized_summary" in card


def test_untrusted_discussion_is_quarantined_without_full_body(tmp_path: Path) -> None:
    long_body = "x" * 1200
    items = [
        _make_discussion(
            number=77,
            login="random-user",
            association="NONE",
            title="External idea",
            body=long_body,
        ),
    ]
    result = ingest_discussions(
        repo_root=tmp_path,
        fetcher=lambda _slug, limit=25: items,
    )
    assert result["quarantined_count"] == 1
    assert result["ingested_count"] == 0
    card_path = tmp_path / ".ops" / "feedback" / "quarantine" / "discussion_77.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["raw_body_discarded"] is True
    assert "full_body" not in card
    assert "full_title" not in card
    assert len(card["sanitized_summary"]) <= 500


def test_intake_dispatcher_alerts_and_deduplicates(tmp_path: Path) -> None:
    intake_dir = tmp_path / ".ops" / "feedback" / "intake"
    intake_dir.mkdir(parents=True)
    (intake_dir / "discussion_5.json").write_text(
        json.dumps(
            {
                "discussion_number": 5,
                "discussion_id": "D_5",
                "url": "https://github.com/josh-p-dev/Fractalpus/discussions/5",
                "trust_tier": "sole_founder_owner",
                "full_title": "Ship intake dispatch",
                "updated_at": "2026-12-31T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (intake_dir / "discussion_6.json").write_text(
        json.dumps(
            {
                "discussion_number": 6,
                "trust_tier": "untrusted",
                "sanitized_title": "Ignore me",
            }
        ),
        encoding="utf-8",
    )

    found = find_untriaged_founder_discussions(tmp_path)
    assert [c["discussion_number"] for c in found] == [5]

    sent: list[tuple[str, str]] = []
    res1 = dispatch_untriaged_intake_alerts(
        tmp_path,
        bus_sender=lambda recipient, message, _rec: sent.append((recipient, message)),
    )
    assert res1["dispatched_count"] == 1
    assert res1["skipped_dedup"] == 0
    assert [r for r, _ in sent] == ["@l0", "@cos-3"]
    assert (tmp_path / ALERTS_LOG_RELPATH).is_file()
    assert (tmp_path / DISPATCH_STATE_RELPATH).is_file()

    # Repeat call deduplicates
    res2 = dispatch_untriaged_intake_alerts(
        tmp_path,
        bus_sender=lambda recipient, message, _rec: sent.append((recipient, message)),
    )
    assert res2["dispatched_count"] == 0
    assert res2["skipped_dedup"] == 1

    banner = format_untriaged_banner(tmp_path)
    assert "[UNTRIAGED_FOUNDER_DISCUSSIONS]" in banner
    assert "#5 (Ship intake dispatch)" in banner


def test_session_start_banner_pure_stdlib_and_isolation(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    hook_path = repo_root / "hooks" / "session_start.py"

    # Must import cleanly under python -I -S -B (zero fractalpus.* top-level imports)
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", f"import runpy; runpy.run_path({str(hook_path)!r})"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    intake_dir = tmp_path / ".ops" / "feedback" / "intake"
    intake_dir.mkdir(parents=True)
    (intake_dir / "discussion_101.json").write_text(
        json.dumps(
            {
                "discussion_number": 101,
                "trust_tier": "sole_founder_owner",
                "full_title": "Founder item",
            }
        ),
        encoding="utf-8",
    )
    (intake_dir / "discussion_102.json").write_text(
        json.dumps(
            {
                "discussion_number": 102,
                "trust_tier": "sole_founder_owner",
                "full_title": "Already triaged",
                "triaged": True,
            }
        ),
        encoding="utf-8",
    )
    (intake_dir / "discussion_103.json").write_text(
        json.dumps(
            {
                "discussion_number": 103,
                "trust_tier": "untrusted",
                "sanitized_title": "Untrusted item",
            }
        ),
        encoding="utf-8",
    )

    import runpy

    ns = runpy.run_path(str(hook_path))
    banner = ns["_read_untriaged_founder_discussions_banner"](tmp_path, tmp_path / ".ops")
    assert "[UNTRIAGED_FOUNDER_DISCUSSIONS]" in banner
    assert "#101 (Founder item)" in banner
    assert "#102" not in banner
    assert "#103" not in banner
