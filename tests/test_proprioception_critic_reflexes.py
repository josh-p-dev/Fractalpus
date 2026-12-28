"""Behavioral tests for proprioception critic and reflexes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from fractalpus.autopilot.proprioception.critic import (
    CriticVerdict,
    EscapedDetectionItem,
    classify_human_corrections,
    classify_org_health,
    evaluate_snapshot,
    normalize_snapshot,
    snapshot_fingerprint,
    synthesize_root_cause,
)
from fractalpus.autopilot.proprioception.reflexes import (
    apply_reflexes,
    load_reflex_state,
    resolve_active_l0_cid,
    should_fire,
)


class _DictWrapper:
    """Minimal stand-in implementing .to_dict() without importing models.py."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


def _make_s1_health_caller(choice: str, confidence: float = 0.91):
    """Build an injectable S1 caller returning the requested health classification."""

    def _caller(state: Mapping[str, Any], questions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for idx, q in enumerate(questions):
            qid = str(q.get("id") or q.get("name") or f"q{idx}")
            answers[qid] = {"value": choice, "choice": choice, "confidence": confidence}
        return {
            "status": "ok",
            "answer": choice,
            "choice": choice,
            "confidence": confidence,
            "answers": answers,
        }

    return _caller


def _make_s1_correction_caller(
    *,
    is_escaped: bool,
    defect_family: str = "stale_lock_check",
    confidence: float = 0.88,
):
    """Build an injectable S1 caller for HumanCorrectionEscapedDetection."""

    def _caller(state: Mapping[str, Any], questions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for idx, q in enumerate(questions):
            qid = str(q.get("id") or q.get("name") or f"q{idx}")
            qtype = str(q.get("type") or q.get("kind") or "").lower()
            if qtype == "noul" or "escape" in qid.lower() or "caught" in qid.lower() or "defect" in qid.lower() and qtype != "choice":
                if qtype == "choice":
                    answers[qid] = {"value": defect_family, "confidence": confidence}
                else:
                    answers[qid] = {"value": is_escaped, "confidence": confidence}
            else:
                answers[qid] = {"value": defect_family, "confidence": confidence}
        return {
            "status": "ok",
            "answer": defect_family if is_escaped else False,
            "noul": is_escaped,
            "choice": defect_family,
            "confidence": confidence,
            "answers": answers,
        }

    return _caller


# ---------------------------------------------------------------------------
# 1. Standalone dict / Mapping & .to_dict() compatibility
# ---------------------------------------------------------------------------


def test_standalone_dict_and_to_dict_compatibility(tmp_path: Path) -> None:
    raw = {
        "shift_id": "shift-standalone",
        "role_inversions": [],
        "human_correction_candidates": [],
        "zombie_count": 0,
        "completed_unarchived_count": 0,
    }
    norm_dict = normalize_snapshot(raw)
    norm_obj = normalize_snapshot(_DictWrapper(raw))

    assert norm_dict["shift_id"] == "shift-standalone"
    assert norm_obj == norm_dict
    assert snapshot_fingerprint(norm_dict) == snapshot_fingerprint(norm_obj)

    verdict = evaluate_snapshot(
        _DictWrapper(raw),
        s1_caller=_make_s1_health_caller("healthy", confidence=0.95),
        s2_caller=lambda *_args, **_kwargs: pytest.fail("S2 must not run on healthy snapshot"),
    )
    assert isinstance(verdict, CriticVerdict)
    assert verdict.health_state == "healthy"

    # Reflexes also accept plain dicts and .to_dict() objects without models.py
    outcome = apply_reflexes(
        _DictWrapper(raw),
        _DictWrapper(verdict.to_dict()),
        ops_dir=tmp_path / ".ops",
        dry_run=True,
        transport_fn=lambda _cid, _msg: pytest.fail("No transport on healthy dry run"),
    )
    assert outcome.dry_run is True
    assert outcome.nudges_sent == []
    assert outcome.alarms_sent == []


# ---------------------------------------------------------------------------
# 2. critic.py org health classification & fail-open honesty receipt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    ["healthy", "drift_warning", "critical_org_failure"],
)
def test_classify_org_health_states(state: str) -> None:
    snapshot = {"shift_id": "s1", "role_inversions": [{"cid": "cid-l2"}] if state != "healthy" else []}
    captured_questions: list[Mapping[str, Any]] = []
    inner_caller = _make_s1_health_caller(state, confidence=0.87)

    def _spy_caller(st: Mapping[str, Any], questions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        captured_questions.extend(questions)
        return inner_caller(st, questions)

    result = classify_org_health(snapshot, s1_caller=_spy_caller)

    assert result["health_state"] == state
    assert result["degraded_reason"] is None
    assert result["confidence"] == pytest.approx(0.87)
    assert result["model"]
    assert len(captured_questions) == 1
    health_q = captured_questions[0]
    assert health_q["type"] == "choice"
    assert isinstance(health_q.get("criteria"), dict)
    assert set(health_q["criteria"]) == {"healthy", "drift_warning", "critical_org_failure"}
    assert all(isinstance(v, str) and v.strip() for v in health_q["criteria"].values())
    assert "choices" not in health_q


def test_classify_org_health_fail_open_reports_degraded_reason() -> None:
    def _broken_s1(_state: Mapping[str, Any], _questions: Sequence[Mapping[str, Any]]) -> Any:
        raise RuntimeError("JEV_API_KEY unavailable / network unreachable")

    result = classify_org_health({"shift_id": "s1"}, s1_caller=_broken_s1)

    assert result["health_state"] == "healthy"
    assert result["confidence"] == 0.0
    assert result["degraded_reason"]
    assert isinstance(result["degraded_reason"], str)


# ---------------------------------------------------------------------------
# 3. critic.py HumanCorrectionEscapedDetection semantic classifier
# ---------------------------------------------------------------------------


def test_classify_human_corrections_detects_polite_missed_defect() -> None:
    snapshot = {
        "shift_id": "shift-42",
        "human_correction_candidates": [
            {
                "conversation_id": "cid-l2-alpha",
                "text": "Notice we missed checking stale locks before retiring the worker.",
            }
        ],
    }
    captured_questions: list[Mapping[str, Any]] = []
    inner_caller = _make_s1_correction_caller(
        is_escaped=True,
        defect_family="stale_or_broken_state",
        confidence=0.92,
    )

    def _spy_caller(st: Mapping[str, Any], questions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        captured_questions.extend(questions)
        return inner_caller(st, questions)

    items, degraded_reason = classify_human_corrections(
        snapshot,
        s1_caller=_spy_caller,
    )

    assert degraded_reason is None
    assert len(items) == 1
    item = items[0]
    assert isinstance(item, EscapedDetectionItem)
    assert item.conversation_id == "cid-l2-alpha"
    assert item.defect_family == "stale_or_broken_state"
    assert item.summary
    assert item.confidence == pytest.approx(0.92)
    choice_qs = [q for q in captured_questions if q.get("type") == "choice"]
    assert len(choice_qs) == 1
    defect_q = choice_qs[0]
    assert isinstance(defect_q.get("criteria"), dict)
    assert len(defect_q["criteria"]) >= 1
    assert "stale_or_broken_state" in defect_q["criteria"]
    assert all(isinstance(v, str) and v.strip() for v in defect_q["criteria"].values())
    assert "choices" not in defect_q


def test_classify_human_corrections_skips_non_defects() -> None:
    snapshot = {
        "shift_id": "shift-42",
        "human_correction_candidates": [
            {
                "conversation_id": "cid-l2-beta",
                "text": "Thanks, the PR looks clean and ready to merge.",
            }
        ],
    }
    items, degraded_reason = classify_human_corrections(
        snapshot,
        s1_caller=_make_s1_correction_caller(is_escaped=False, confidence=0.9),
    )
    assert degraded_reason is None
    assert items == []


# ---------------------------------------------------------------------------
# 4. critic.py S2 root-cause synthesis & dedup cache
# ---------------------------------------------------------------------------


def test_evaluate_snapshot_skips_s2_on_clean_healthy() -> None:
    s2_calls: list[str] = []

    def _s2_spy(prompt: str, *, system: str | None = None, model: str | None = None) -> str:
        s2_calls.append(prompt)
        return "should not be called"

    verdict = evaluate_snapshot(
        {"shift_id": "clean", "human_correction_candidates": []},
        s1_caller=_make_s1_health_caller("healthy", confidence=0.96),
        s2_caller=_s2_spy,
    )

    assert verdict.health_state == "healthy"
    assert verdict.escaped_detections == ()
    assert s2_calls == []
    assert verdict.diagnosis is None


def test_synthesize_root_cause_caches_by_fingerprint_and_stays_crisp(tmp_path: Path) -> None:
    cache_path = tmp_path / "critic_cache.json"
    snapshot = {
        "shift_id": "shift-drift",
        "role_inversions": [{"conversation_id": "cid-worker-1", "issue": "edited orchestrator"}],
        "human_correction_candidates": [],
    }
    s2_calls: list[str] = []

    def _s2_caller(prompt: str, *, system: str | None = None, model: str | None = None) -> dict[str, Any]:
        s2_calls.append(prompt)
        return {
            "diagnosis": "L1 edited leaf file directly.\nLayer boundary was not enforced.\nSelf-check missed inversion.\nImpact: drift warning.\nFix: route via L2->L3.\nExtra line six that should be trimmed.\nExtra line seven.",
            "corrective_action": "Send drift nudge and restore ownership boundary.",
        }

    first = evaluate_snapshot(
        snapshot,
        s1_caller=_make_s1_health_caller("drift_warning", confidence=0.89),
        s2_caller=_s2_caller,
        cache_path=cache_path,
    )
    second = evaluate_snapshot(
        snapshot,
        s1_caller=_make_s1_health_caller("drift_warning", confidence=0.89),
        s2_caller=_s2_caller,
        cache_path=cache_path,
    )

    assert len(s2_calls) == 1
    assert first.cache_hit is False
    assert second.cache_hit is True
    assert first.diagnosis
    assert len([ln for ln in first.diagnosis.splitlines() if ln.strip()]) <= 5
    assert first.diagnosis == second.diagnosis


def test_synthesize_root_cause_direct_invocation_on_escaped_detection(tmp_path: Path) -> None:
    escaped = [
        EscapedDetectionItem(
            conversation_id="cid-a",
            defect_family="stale_lock_check",
            summary="Missed stale lock check before retiring worker.",
            confidence=0.9,
        )
    ]
    res = synthesize_root_cause(
        {"shift_id": "shift-esc"},
        "healthy",
        escaped,
        s2_caller=lambda _prompt, **_kw: {
            "diagnosis": "Self-detector absent for stale locks.",
            "corrective_action": "Add pre-retire stale-lock assertion.",
        },
        cache_path=tmp_path / "esc_cache.json",
    )
    assert res["diagnosis"]
    assert res["corrective_action"]
    assert res["cache_hit"] is False


# ---------------------------------------------------------------------------
# 5. reflexes.py cooldown / deduplication
# ---------------------------------------------------------------------------


def test_reflexes_drift_sends_nudge_and_alarm_then_respects_cooldown(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"

    snapshot = {
        "shift_id": "shift-1",
        "role_inversions": [{"conversation_id": "cid-drifting-1"}],
        "zombie_count": 0,
        "completed_unarchived_count": 0,
    }
    verdict = {
        "health_state": "drift_warning",
        "diagnosis": "Role inversion detected on cid-drifting-1.",
        "corrective_action": "Delegate leaf edits to L3 worker.",
        "escaped_detections": [],
    }
    sent: list[tuple[str, str]] = []

    def _transport(cid: str, msg: str) -> dict[str, Any]:
        sent.append((cid, msg))
        return {"ok": True, "cid": cid}

    # First call fires nudge + alarm and persists state
    out1 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=_transport,
        l0_cid="cid-l0-active",
        now_ts=1000.0,
    )
    assert state_path.exists()
    assert len(out1.nudges_sent) == 1
    assert len(out1.alarms_sent) == 1
    assert len(sent) == 2
    assert sent[0][0] == "cid-drifting-1"
    assert sent[1][0] == "cid-l0-active"
    assert "[ORG_PROPRIOCEPTION_ALARM]" in sent[1][1]

    # Second call within cooldown skips duplicate sends
    out2 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=_transport,
        l0_cid="cid-l0-active",
        now_ts=1100.0,
    )
    assert len(out2.skipped_by_cooldown) >= 2
    assert len(sent) == 2

    state = load_reflex_state(state_path)
    assert should_fire(state, "role_drift_nudge", "cid-drifting-1", now_ts=1200.0, cooldown_s=600.0) is False
    assert should_fire(state, "role_drift_nudge", "cid-drifting-1", now_ts=1700.0, cooldown_s=600.0) is True

    # Advancing now_ts past cooldown allows firing again
    out3 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=_transport,
        l0_cid="cid-l0-active",
        now_ts=1700.0,
    )
    assert len(out3.nudges_sent) == 1
    assert len(out3.alarms_sent) == 1
    assert len(sent) == 4


# ---------------------------------------------------------------------------
# 6. reflexes.py resolve_active_l0_cid
# ---------------------------------------------------------------------------


def test_resolve_active_l0_cid_ignores_archived_and_closed_shifts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    (shifts_dir / "old_closed.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l0-closed",
                "level": "L0",
                "status": "closed",
                "updated_utc": "2026-12-28T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "old_archived.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l0-archived",
                "role": "l0",
                "status": "archived",
                "updated_utc": "2026-12-28T11:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "active_l0.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l0-live",
                "level": "L0",
                "status": "active",
                "updated_utc": "2026-12-28T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "active_l2.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l2-live",
                "level": "L2",
                "status": "active",
                "updated_utc": "2026-12-28T13:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    assert resolve_active_l0_cid(ops_dir) == "cid-l0-live"


# ---------------------------------------------------------------------------
# 7. reflexes.py HumanCorrectionEscapedDetection reflex & RSI KPI
# ---------------------------------------------------------------------------


def test_reflexes_human_correction_writes_rsi_event_increments_kpi_and_triggers_meta(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    sent: list[tuple[str, str]] = []

    def _transport(cid: str, msg: str) -> dict[str, Any]:
        sent.append((cid, msg))
        return {"ok": True}

    verdict1 = {
        "health_state": "healthy",
        "escaped_detections": [
            {
                "conversation_id": "cid-a",
                "defect_family": "stale_lock_check",
                "summary": "Human caught missing stale lock check.",
                "confidence": 0.91,
            }
        ],
    }
    verdict2 = {
        "health_state": "healthy",
        "escaped_detections": [
            {
                "conversation_id": "cid-b",
                "defect_family": "missing_rollback_guard",
                "summary": "Human caught missing rollback guard.",
                "confidence": 0.86,
            }
        ],
    }

    out1 = apply_reflexes(
        {"shift_id": "shift-kpi"},
        verdict1,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        transport_fn=_transport,
        l0_cid="cid-l0-live",
        now_ts=2000.0,
    )
    out2 = apply_reflexes(
        {"shift_id": "shift-kpi"},
        verdict2,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        transport_fn=_transport,
        l0_cid="cid-l0-live",
        now_ts=2005.0,
    )

    assert out1.rsi_events_written == 1
    assert out1.founder_interventions_per_shift == pytest.approx(1.0)
    assert out2.rsi_events_written == 1
    assert out2.founder_interventions_per_shift == pytest.approx(2.0)

    lines = [json.loads(ln) for ln in rsi_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    events = [ev for ev in lines if ev.get("event_type") == "HUMAN_INTERVENTION_ESCAPED_DETECTION"]
    assert len(events) == 2

    assert events[0]["shift_id"] == "shift-kpi"
    assert events[0]["defect_family"] == "stale_lock_check"
    assert events[0]["summary"] == "Human caught missing stale lock check."
    assert events[0]["founder_interventions_per_shift"] == 1
    assert events[1]["defect_family"] == "missing_rollback_guard"
    assert events[1]["founder_interventions_per_shift"] == 2

    assert len(sent) == 2
    for cid, msg in sent:
        assert cid == "cid-l0-live"
        assert "[META-META-META TRIGGER]" in msg
        lower = msg.lower()
        assert "cure" in lower
        assert "detector" in lower
        assert ".ops/rsi/events.jsonl" in msg


# ---------------------------------------------------------------------------
# 8. reflexes.py safe bus tidy auto-healer & dry_run=True
# ---------------------------------------------------------------------------


def test_reflexes_tidy_autohealer_and_cooldown(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    tidy_calls = 0

    def _tidy_runner() -> dict[str, Any]:
        nonlocal tidy_calls
        tidy_calls += 1
        return {"ok": True, "archived": 2}

    snapshot = {
        "shift_id": "shift-tidy",
        "zombie_count": 1,
        "completed_unarchived_count": 2,
    }
    verdict = {"health_state": "healthy", "escaped_detections": []}

    out1 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=300.0,
        tidy_runner=_tidy_runner,
        now_ts=3000.0,
    )
    assert out1.tidy_triggered is True
    assert tidy_calls == 1

    out2 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=300.0,
        tidy_runner=_tidy_runner,
        now_ts=3050.0,
    )
    assert out2.tidy_triggered is False
    assert tidy_calls == 1
    assert len(out2.skipped_by_cooldown) >= 1


def test_reflexes_dry_run_has_no_side_effects(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"

    snapshot = {
        "shift_id": "shift-dry",
        "role_inversions": [{"conversation_id": "cid-drifting"}],
        "zombie_count": 3,
        "completed_unarchived_count": 1,
    }
    verdict = {
        "health_state": "critical_org_failure",
        "diagnosis": "Multiple invariants violated.",
        "corrective_action": "Pause and realign.",
        "escaped_detections": [
            {
                "conversation_id": "cid-drifting",
                "defect_family": "stale_lock_check",
                "summary": "Missed stale lock check.",
                "confidence": 0.95,
            }
        ],
    }

    outcome = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        dry_run=True,
        transport_fn=lambda _cid, _msg: pytest.fail("transport_fn must not run in dry_run"),
        tidy_runner=lambda: pytest.fail("tidy_runner must not run in dry_run"),
        l0_cid="cid-l0",
        now_ts=4000.0,
    )

    assert outcome.dry_run is True
    assert outcome.tidy_triggered is False
    assert not state_path.exists()
    assert not rsi_path.exists()
