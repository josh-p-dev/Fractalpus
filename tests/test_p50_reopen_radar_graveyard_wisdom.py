"""Live-runtime tests for P50-2 Reopen Radar & Graveyard Wisdom Pipeline.

Exercises:
1. Synthesis of closed/failed/reopened bug and rejected-architecture records
   (including records without numeric trigger predicates) into GraveyardWisdomCards.
2. Deterministic content-hash signature deduplication across repeated runs and
   whitespace/case variations.
3. Monotonic reopen-severity escalation in place (P2 -> P1 -> P0) with single-line
   JSONL persistence (no duplicate lines).
4. Anti-bloat cone rendering honoring char_budget, severity/reopen_count ordering,
   Reason + Expiry + provenance link preservation, and expiry filtering.
5. End-to-end AutonomicFeedbackLoop read_only=True vs read_only=False, multi-pass
   escalation, cone_wisdom_block rendering, and AutonomicFeedbackReport roundtrip.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus.reopen_radar.autonomic_feedback import (
    AutonomicFeedbackLoop,
    AutonomicFeedbackReport,
    CommandReceipt,
    FrictionReceipt,
    render_autonomic_wisdom_cone,
    run_autonomic_feedback,
)
from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
    DEFAULT_WISDOM_CARDS_REL,
    GraveyardWisdomCard,
    compute_wisdom_card_signature,
    escalate_wisdom_severity,
    format_wisdom_cards_for_cone,
    load_wisdom_cards,
    save_wisdom_cards,
    synthesize_wisdom_cards,
)

NOW_UTC = "2026-06-15T12:00:00Z"
FUTURE_EXPIRY_UTC = "2026-07-15T12:00:00Z"
PAST_EXPIRY_UTC = "2026-05-01T00:00:00Z"


def _make_friction_receipt(
    *,
    wave_id: str,
    wave_index: int,
    fingerprint: str,
    symptom: str,
    source_path: str = "fractalpus/reopen_radar/autonomic_feedback.py",
    command: str = "pytest -q tests/test_reopen_radar.py",
    exit_code: int = 1,
) -> FrictionReceipt:
    return FrictionReceipt(
        wave_id=wave_id,
        wave_index=wave_index,
        fingerprint=fingerprint,
        symptom=symptom,
        source_path=source_path,
        command_receipt=CommandReceipt(
            command=command,
            exit_code=exit_code,
            stdout_excerpt="1 failed",
            stderr_excerpt=symptom,
            evidence_path=source_path,
            recorded_at_utc=NOW_UTC,
        ),
        tags=("reopen-radar", "graveyard"),
        recorded_at_utc=NOW_UTC,
    )


def test_synthesize_wisdom_cards_from_bugs_and_rejected_architectures() -> None:
    """Closed/failed/reopened bugs and rejected architectures synthesize without numeric triggers."""
    records = [
        {
            "source_kind": "rejected_architecture",
            "title": "Global mutable singleton cache for swarm routing",
            "reason": "Caused cross-worktree state bleed when parallel workers shared a process.",
            "source_ref": "docs/adr/0042-routing-cache.md",
            "severity": "P2",
            "provenance_links": ["docs/adr/0042-routing-cache.md", "PR#1402"],
            "tags": ["architecture", "isolation"],
        },
        {
            "source_kind": "reopened_bug",
            "symptom": "Subprocess console window flashes on Windows headless runs",
            "reason_deferred": "Missing CREATE_NO_WINDOW flag on auxiliary git probe.",
            "evidence_path": "fractalpus/subprocess_utils.py",
            "severity": "P1",
            "links": ["issue#884"],
            "tags": ["windows", "subprocess"],
        },
    ]

    cards = synthesize_wisdom_cards(records, now_utc=NOW_UTC, default_ttl_days=30)

    assert len(cards) == 2
    by_kind = {card.source_kind: card for card in cards}
    assert "rejected_architecture" in by_kind
    assert "reopened_bug" in by_kind

    arch_card = by_kind["rejected_architecture"]
    assert isinstance(arch_card, GraveyardWisdomCard)
    assert arch_card.severity == "P2"
    assert arch_card.reopen_count == 1
    assert "cross-worktree" in arch_card.reason
    assert arch_card.expiry_utc
    assert "docs/adr/0042-routing-cache.md" in arch_card.provenance_links
    assert "PR#1402" in arch_card.provenance_links
    assert arch_card.updated_at_utc == NOW_UTC

    bug_card = by_kind["reopened_bug"]
    assert bug_card.severity == "P1"
    assert "CREATE_NO_WINDOW" in bug_card.reason
    assert "issue#884" in bug_card.provenance_links

    # Verify card serialization roundtrip preserves all fields
    roundtripped = GraveyardWisdomCard.from_dict(arch_card.to_dict())
    assert roundtripped == arch_card


def test_signature_deduplication_across_whitespace_and_case() -> None:
    """Content-hash signature normalizes whitespace and casing deterministically."""
    sig_a = compute_wisdom_card_signature(
        "Rejected_Architecture",
        "  Shared   Mutable   State  ",
        "Breaks   parallel   isolation\nacross lanes",
        "docs/adr/0042.md",
    )
    sig_b = compute_wisdom_card_signature(
        "rejected_architecture",
        "shared mutable state",
        "breaks parallel isolation across lanes",
        "docs/adr/0042.md",
    )
    sig_different = compute_wisdom_card_signature(
        "rejected_architecture",
        "Shared Mutable State",
        "Different root cause entirely",
        "docs/adr/0042.md",
    )

    assert sig_a == sig_b
    assert sig_a != sig_different
    assert len(sig_a) >= 16

    # Synthesizing two records that differ only in whitespace/case deduplicates to one card
    cards = synthesize_wisdom_cards(
        [
            {
                "source_kind": "Reopened_Bug",
                "title": "  Race condition in   lockfile  ",
                "reason": "Non-atomic   write\tleaves partial JSONL",
                "source_ref": "fractalpus/graveyard_cells/file_lock.py",
                "severity": "P2",
                "provenance_links": ["run-1"],
            },
            {
                "source_kind": "reopened_bug",
                "title": "race condition in lockfile",
                "reason": "non-atomic write leaves partial jsonl",
                "source_ref": "fractalpus/graveyard_cells/file_lock.py",
                "severity": "P2",
                "provenance_links": ["run-2"],
            },
        ],
        now_utc=NOW_UTC,
    )

    assert len(cards) == 1
    assert cards[0].reopen_count == 2
    assert cards[0].severity == "P1"
    assert "run-1" in cards[0].provenance_links
    assert "run-2" in cards[0].provenance_links


def test_reopen_severity_escalation_in_place_and_single_jsonl_line(tmp_path: Path) -> None:
    """Repeated reopenings escalate P2 -> P1 -> P0 in place with a single persisted JSONL line."""
    assert escalate_wisdom_severity("P2", 1) == "P2"
    assert escalate_wisdom_severity("P2", 2) == "P1"
    assert escalate_wisdom_severity("P1", 3) == "P0"
    assert escalate_wisdom_severity("P0", 5) == "P0"
    assert escalate_wisdom_severity("P3", 2) == "P2"
    assert escalate_wisdom_severity("P3", 3) == "P1"
    assert escalate_wisdom_severity("P3", 4) == "P0"

    cards_path = tmp_path / DEFAULT_WISDOM_CARDS_REL
    record = {
        "source_kind": "failed_bug",
        "title": "Stale telemetry cache hides reopened regression",
        "reason": "Cache key omitted wave_id so reopened bugs stayed dormant.",
        "source_ref": "fractalpus/reopen_radar/trigger_evaluator.py",
        "severity": "P2",
        "provenance_links": ["wave-10"],
        "tags": ["cache"],
    }

    # Pass 1: P2, reopen_count=1
    pass1 = synthesize_wisdom_cards([record], existing_cards=[], now_utc=NOW_UTC)
    save_wisdom_cards(cards_path, pass1)
    loaded1 = load_wisdom_cards(cards_path)
    assert len(loaded1) == 1
    assert loaded1[0].severity == "P2"
    assert loaded1[0].reopen_count == 1
    assert len([ln for ln in cards_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 1

    # Pass 2: P2 -> P1, reopen_count=2, still 1 line in JSONL
    record_p2 = dict(record, provenance_links=["wave-11"])
    pass2 = synthesize_wisdom_cards([record_p2], existing_cards=loaded1, now_utc="2026-06-16T12:00:00Z")
    save_wisdom_cards(cards_path, pass2)
    loaded2 = load_wisdom_cards(cards_path)
    assert len(loaded2) == 1
    assert loaded2[0].severity == "P1"
    assert loaded2[0].reopen_count == 2
    assert "wave-10" in loaded2[0].provenance_links
    assert "wave-11" in loaded2[0].provenance_links
    assert len([ln for ln in cards_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 1

    # Pass 3: P1 -> P0, reopen_count=3, still 1 line in JSONL
    record_p3 = dict(record, provenance_links=["wave-12"])
    pass3 = synthesize_wisdom_cards([record_p3], existing_cards=loaded2, now_utc="2026-06-17T12:00:00Z")
    save_wisdom_cards(cards_path, pass3)
    loaded3 = load_wisdom_cards(cards_path)
    assert len(loaded3) == 1
    assert loaded3[0].severity == "P0"
    assert loaded3[0].reopen_count == 3
    assert "wave-12" in loaded3[0].provenance_links
    assert len([ln for ln in cards_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 1


def test_anti_bloat_cone_rendering_sorting_budget_and_expiry(tmp_path: Path) -> None:
    """Cone rendering sorts by severity then reopen_count, respects char_budget, and filters expired."""
    cards = [
        GraveyardWisdomCard(
            card_id="card-p2-low",
            signature=compute_wisdom_card_signature("bug", "P2 low", "reason p2 low"),
            title="P2 low priority card",
            summary="P2 low summary",
            source_kind="bug",
            source_ref="src/p2_low.py",
            reason="Minor formatting drift on dry run.",
            expiry_utc=FUTURE_EXPIRY_UTC,
            severity="P2",
            reopen_count=1,
            provenance_links=("PR#201",),
            updated_at_utc=NOW_UTC,
        ),
        GraveyardWisdomCard(
            card_id="card-p0-high",
            signature=compute_wisdom_card_signature("bug", "P0 critical", "reason p0"),
            title="P0 critical silent data loss",
            summary="P0 summary",
            source_kind="bug",
            source_ref="src/p0.py",
            reason="Truncated JSONL store on concurrent write.",
            expiry_utc=FUTURE_EXPIRY_UTC,
            severity="P0",
            reopen_count=4,
            provenance_links=("PR#100", "issue#55"),
            updated_at_utc=NOW_UTC,
        ),
        GraveyardWisdomCard(
            card_id="card-p1-reopen3",
            signature=compute_wisdom_card_signature("bug", "P1 frequent", "reason p1 freq"),
            title="P1 frequent reopen card",
            summary="P1 frequent summary",
            source_kind="bug",
            source_ref="src/p1_freq.py",
            reason="Repeated timeout in worker handshake.",
            expiry_utc=FUTURE_EXPIRY_UTC,
            severity="P1",
            reopen_count=3,
            provenance_links=("PR#150",),
            updated_at_utc=NOW_UTC,
        ),
        GraveyardWisdomCard(
            card_id="card-p1-reopen1",
            signature=compute_wisdom_card_signature("bug", "P1 once", "reason p1 once"),
            title="P1 single reopen card",
            summary="P1 single summary",
            source_kind="bug",
            source_ref="src/p1_once.py",
            reason="Single failure on cold cache.",
            expiry_utc=FUTURE_EXPIRY_UTC,
            severity="P1",
            reopen_count=1,
            provenance_links=("PR#151",),
            updated_at_utc=NOW_UTC,
        ),
        GraveyardWisdomCard(
            card_id="card-expired",
            signature=compute_wisdom_card_signature("bug", "Expired old card", "old reason"),
            title="Expired historical card",
            summary="Expired summary",
            source_kind="bug",
            source_ref="src/old.py",
            reason="Obsolete legacy workaround.",
            expiry_utc=PAST_EXPIRY_UTC,
            severity="P0",
            reopen_count=9,
            provenance_links=("PR#1",),
            updated_at_utc=PAST_EXPIRY_UTC,
        ),
    ]

    rendered = format_wisdom_cards_for_cone(cards, char_budget=4000, now_utc=NOW_UTC)

    # Expired card excluded by default
    assert "Expired historical card" not in rendered
    assert "Obsolete legacy workaround." not in rendered

    # Active cards present with Reason, Expiry, and provenance links
    assert "P0 critical silent data loss" in rendered
    assert "Truncated JSONL store on concurrent write." in rendered
    assert FUTURE_EXPIRY_UTC in rendered
    assert "PR#100" in rendered
    assert "issue#55" in rendered

    # Ordering: P0 > P1 (reopen 3) > P1 (reopen 1) > P2
    idx_p0 = rendered.index("P0 critical silent data loss")
    idx_p1_high = rendered.index("P1 frequent reopen card")
    idx_p1_low = rendered.index("P1 single reopen card")
    idx_p2 = rendered.index("P2 low priority card")
    assert idx_p0 < idx_p1_high < idx_p1_low < idx_p2

    # include_expired=True surfaces the expired card
    rendered_with_expired = format_wisdom_cards_for_cone(
        cards, char_budget=4000, now_utc=NOW_UTC, include_expired=True
    )
    assert "Expired historical card" in rendered_with_expired

    # Strict anti-bloat char_budget enforcement
    tight_budget = 260
    rendered_tight = format_wisdom_cards_for_cone(
        cards, char_budget=tight_budget, now_utc=NOW_UTC
    )
    assert len(rendered_tight) <= tight_budget
    assert "P0 critical silent data loss" in rendered_tight

    # render_autonomic_wisdom_cone reads persisted cards from disk and respects char_budget
    cards_path = tmp_path / DEFAULT_WISDOM_CARDS_REL
    save_wisdom_cards(cards_path, cards)
    cone_from_disk = render_autonomic_wisdom_cone(
        tmp_path, cards_path=cards_path, char_budget=tight_budget, now_utc=NOW_UTC
    )
    assert len(cone_from_disk) <= tight_budget
    assert "P0 critical silent data loss" in cone_from_disk
    assert "Expired historical card" not in cone_from_disk


def test_autonomic_feedback_loop_end_to_end_readonly_and_escalation(tmp_path: Path) -> None:
    """AutonomicFeedbackLoop honors read_only=True, persists & escalates on read_only=False, and roundtrips."""
    cards_path = tmp_path / DEFAULT_WISDOM_CARDS_REL
    receipts = [
        _make_friction_receipt(
            wave_id="w50-1",
            wave_index=1,
            fingerprint="fp-reopen-radar-wisdom-001",
            symptom="Graveyard wisdom card missing expiry metadata",
        ),
        _make_friction_receipt(
            wave_id="w50-2",
            wave_index=2,
            fingerprint="fp-reopen-radar-wisdom-001",
            symptom="Graveyard wisdom card missing expiry metadata",
        ),
    ]

    loop = AutonomicFeedbackLoop(repo_root=tmp_path, cards_path=cards_path)

    # 1. read_only=True: zero mutations, cards file not created
    ro_report = loop.run(
        read_only=True,
        friction_receipts=receipts,
        min_recurrence=2,
        now_utc=NOW_UTC,
    )
    assert ro_report.mutated_files == ()
    assert not cards_path.exists()
    assert len(ro_report.wisdom_cards) >= 1
    assert ro_report.cone_wisdom_block.strip() != ""

    # 2. read_only=False (first pass): persists cards_path
    rw_report_1 = loop.run(
        read_only=False,
        friction_receipts=receipts,
        min_recurrence=2,
        now_utc=NOW_UTC,
    )
    assert cards_path.is_file()
    assert any(Path(p).resolve() == cards_path.resolve() for p in rw_report_1.mutated_files)
    assert len(rw_report_1.wisdom_cards) >= 1
    assert rw_report_1.cone_wisdom_block.strip() != ""

    persisted_1 = load_wisdom_cards(cards_path)
    assert len(persisted_1) == len(rw_report_1.wisdom_cards)
    initial_card = persisted_1[0]
    initial_reopen_count = initial_card.reopen_count
    initial_severity = initial_card.severity

    # 3. read_only=False (second pass on same friction): escalates severity & increments reopen_count
    rw_report_2 = run_autonomic_feedback(
        repo_root=tmp_path,
        cards_path=cards_path,
        read_only=False,
        friction_receipts=receipts,
        min_recurrence=2,
        now_utc="2026-06-16T12:00:00Z",
    )
    persisted_2 = load_wisdom_cards(cards_path)
    assert len(persisted_2) == len(persisted_1)
    escalated_card = persisted_2[0]
    assert escalated_card.reopen_count > initial_reopen_count
    severity_rank = {"P3": 0, "P2": 1, "P1": 2, "P0": 3}
    assert severity_rank[escalated_card.severity] >= severity_rank[initial_severity]
    if initial_severity != "P0":
        assert severity_rank[escalated_card.severity] > severity_rank[initial_severity]

    # 4. AutonomicFeedbackReport to_dict() / from_dict() roundtrip
    serialized = rw_report_2.to_dict()
    rehydrated = AutonomicFeedbackReport.from_dict(serialized)
    assert rehydrated.wisdom_cards == rw_report_2.wisdom_cards
    assert rehydrated.cone_wisdom_block == rw_report_2.cone_wisdom_block
    assert rehydrated.read_only == rw_report_2.read_only
