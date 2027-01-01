"""Behavioral tests for XS-2 Cross-Shift Failure Antibody Ledger."""

from __future__ import annotations

from pathlib import Path

from fractalpus.immune.antibody_ledger import (
    evaluate_against_antibodies,
    load_antibodies,
    mint_or_reinforce_antibodies,
    redact_sensitive_text,
    supersede_antibody,
)
from fractalpus.immune.friction_harvester import VerifiedFriction
from fractalpus.immune.immune_loop import run_immune_cycle


def _make_friction(
    friction_id: str = "fr-001",
    *,
    title: str = "Timeout in immune harvest",
    symptom: str = "Subprocess timed out while reading ledger",
    file_scope: tuple[str, ...] = ("fractalpus/immune/immune_loop.py",),
    severity: str = "high",
    receipt_sha256: str = "abc123def456",
    recurrence_count: int = 1,
    tags: tuple[str, ...] = ("timeout",),
) -> VerifiedFriction:
    return VerifiedFriction(
        friction_id=friction_id,
        source="ci_receipt",
        title=title,
        symptom=symptom,
        file_scope=file_scope,
        severity=severity,
        receipt_sha256=receipt_sha256,
        evidence_path="receipt.json",
        recurrence_count=recurrence_count,
        tags=tags,
        raw_context={},
    )


def test_mint_persist_and_reload_across_shifts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    friction = _make_friction()

    summary = mint_or_reinforce_antibodies(
        ops_dir,
        [friction],
        now_utc="2026-12-01T00:00:00Z",
    )
    assert summary["minted"] == 1
    assert summary["reinforced"] == 0
    assert summary["active_count"] == 1

    reloaded = load_antibodies(ops_dir, active_only=True, now_utc="2026-12-02T00:00:00Z")
    assert len(reloaded) == 1
    rec = reloaded[0]
    assert rec.hit_count == 1
    assert rec.first_seen_utc == "2026-12-01T00:00:00Z"
    assert rec.source_friction_ids == ("fr-001",)


def test_deduplication_and_reinforcement_across_shifts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    first = _make_friction(friction_id="fr-shift1", recurrence_count=1)
    second = _make_friction(friction_id="fr-shift2", recurrence_count=2, tags=("retry",))

    mint_or_reinforce_antibodies(ops_dir, [first], now_utc="2026-12-01T00:00:00Z")
    summary2 = mint_or_reinforce_antibodies(ops_dir, [second], now_utc="2026-12-05T12:00:00Z")

    assert summary2["minted"] == 0
    assert summary2["reinforced"] == 1
    assert summary2["total_records"] == 1

    records = load_antibodies(ops_dir)
    assert len(records) == 1
    rec = records[0]
    assert rec.hit_count == 3
    assert rec.first_seen_utc == "2026-12-01T00:00:00Z"
    assert rec.last_seen_utc == "2026-12-05T12:00:00Z"
    assert set(rec.source_friction_ids) == {"fr-shift1", "fr-shift2"}
    assert set(rec.tags) == {"timeout", "retry"}


def test_expiry_and_supersession_filtering(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    f1 = _make_friction(friction_id="fr-exp", title="Old flaky lock", symptom="lock contention error")
    f2 = _make_friction(friction_id="fr-sup", title="Bad parser rule", symptom="parser crashes on empty")

    mint_or_reinforce_antibodies(ops_dir, [f1, f2], ttl_days=10, now_utc="2026-12-01T00:00:00Z")
    before = load_antibodies(ops_dir, active_only=True, now_utc="2026-12-02T00:00:00Z")
    assert len(before) == 2

    target_id = next(r.antibody_id for r in before if "parser" in r.title.lower())
    assert supersede_antibody(ops_dir, target_id, superseded_by="pr-9999", reason="fixed") is True

    after_sup = load_antibodies(ops_dir, active_only=True, now_utc="2026-12-02T00:00:00Z")
    assert len(after_sup) == 1

    after_exp = load_antibodies(ops_dir, active_only=True, now_utc="2026-12-20T00:00:00Z")
    assert len(after_exp) == 0


def test_evaluate_against_antibodies_matching_and_non_matching(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    mint_or_reinforce_antibodies(ops_dir, [_make_friction()], now_utc="2026-12-01T00:00:00Z")

    hit_res = evaluate_against_antibodies(
        ops_dir,
        title="Timeout in immune harvest",
        symptom="Subprocess timed out while reading ledger",
        file_scope=("fractalpus/immune/immune_loop.py",),
        now_utc="2026-12-02T00:00:00Z",
    )
    assert hit_res.matched is True
    assert hit_res.scoring_mode == "deterministic_s0"
    assert len(hit_res.hits) == 1
    assert hit_res.hits[0].match_reason == "exact_fingerprint"
    assert len(hit_res.hits[0].provenance_digest) == 16

    miss_res = evaluate_against_antibodies(
        ops_dir,
        title="CSS alignment drift",
        symptom="Button margin shifted by two pixels",
        file_scope=("web/styles.css",),
        now_utc="2026-12-02T00:00:00Z",
    )
    assert miss_res.matched is False
    assert miss_res.hits == ()

    jev_res = evaluate_against_antibodies(
        ops_dir,
        title="Unrelated phrasing",
        symptom="Completely different wording",
        now_utc="2026-12-02T00:00:00Z",
        jev_hook=lambda _rec, _norm, _scope: 0.91,
    )
    assert jev_res.matched is True
    assert jev_res.scoring_mode == "hosted_jev_live"
    assert jev_res.hits[0].match_reason == "hosted_jev_semantic"


def test_privacy_redaction_strips_secrets_and_local_paths() -> None:
    fake_drive = "C:" + "\\Users\\someone\\secret.txt"
    fake_key = "sk-" + "A" * 20
    cleaned = redact_sensitive_text(f"leak at {fake_drive} with {fake_key}")
    assert "someone" not in cleaned
    assert fake_key not in cleaned
    assert "[REDACTED_PATH]" in cleaned
    assert "[REDACTED_SECRET]" in cleaned


def test_run_immune_cycle_wires_antibody_ledger(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    ops_dir = work_dir / ".ops"
    work_dir.mkdir()
    ops_dir.mkdir()

    report = run_immune_cycle(work_dir, ops_dir=ops_dir, live_jev=False)
    assert "antibody_summary" in report
    summary = report["antibody_summary"]
    assert summary["ledger_path"].endswith("antibody_ledger.jsonl")
    assert Path(summary["ledger_path"]).exists()
