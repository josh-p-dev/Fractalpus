"""Deterministic offline tests for scripts/jev_watch.py (Contract C.1)."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import jev_watch as jw  # noqa: E402
from scripts.jev_watch import (  # noqa: E402
    WakeDelivery,
    WatchBudget,
    WatchOutcome,
    WatchService,
    WatchSpec,
    build_parser,
    main,
)


def _iso_utc(offset_seconds: int = 3600) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    ).isoformat().replace("+00:00", "Z")


def _default_budget(**overrides: Any) -> WatchBudget:
    kwargs: dict[str, Any] = {
        "max_requests": 10,
        "max_input_units": 10000,
        "max_bytes": 100000,
        "max_elapsed_ms": 5000,
        "max_in_flight": 1,
        "max_retries": 1,
    }
    kwargs.update(overrides)
    return WatchBudget(**kwargs)


def _make_spec(
    watch_id: str,
    *,
    principal: str = "agent-a",
    scope: str = "scope-shared",
    evidence_source: str = "src://shared",
    subscriber: str | None = None,
    question_pack: list[dict[str, Any]] | None = None,
    model: str = "mock-jev-v1",
    rubric_version: str = "v1",
    expires_utc: str | None = None,
    budget: WatchBudget | None = None,
    wake_predicate: Any = None,
    last_cursor: Any = None,
    verify_order: bool = False,
) -> WatchSpec:
    if question_pack is None:
        question_pack = [
            {
                "id": "q1",
                "prompt": "Is there a regression?",
                "options": ["no", "yes"],
            }
        ]
    return WatchSpec(
        watch_id=watch_id,
        principal=principal,
        scope=scope,
        evidence_source=evidence_source,
        question_pack=question_pack,
        model=model,
        rubric_version=rubric_version,
        expires_utc=expires_utc or _iso_utc(3600),
        budget=budget or _default_budget(),
        subscriber=subscriber or f"sub-{watch_id}",
        wake_predicate=wake_predicate or {"field": "q1", "equals": "yes"},
        last_cursor=last_cursor,
        verify_order=verify_order,
    )


def _make_transport(
    answers_by_suffix: dict[str, str] | None = None,
    *,
    default_answer: str = "yes",
    delay_seconds: float = 0.0,
) -> tuple[list[dict[str, Any]], Any]:
    """Build a recording mock transport that inspects batched question packs."""
    calls: list[dict[str, Any]] = []

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        calls.append(payload)
        questions = payload.get("questions") or payload.get("question_pack") or []
        results: dict[str, Any] = {}
        for q in questions:
            qid = q["id"]
            if answers_by_suffix:
                matched = default_answer
                for suffix, val in answers_by_suffix.items():
                    if qid == suffix or qid.endswith(suffix):
                        matched = val
                        break
                results[qid] = matched
            else:
                results[qid] = default_answer
        return {"answers": results}

    return calls, transport


def _make_event(
    event_id: Any = 1,
    *,
    evidence_source: str = "src://shared",
    evidence_revision: str = "rev-1",
    evidence_ref: str = "ev://shared/rev-1",
    content: str = "All checks passed? Regression detected in module X.",
    scope: str = "scope-shared",
    principal: str = "agent-a",
) -> dict[str, Any]:
    return {
        "id": event_id,
        "evidence_source": evidence_source,
        "evidence_revision": evidence_revision,
        "evidence_ref": evidence_ref,
        "content": content,
        "scope": scope,
        "principal": principal,
    }


def _offline_config(live: bool = False) -> dict[str, Any]:
    return {"jev": {"live_hooks": {"watch_ingest": live}}}


# ---------------------------------------------------------------------------
# 1. Scaling & Batch Coalescing (1, 2, 4, 8, 16, 40 subscribers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n_subs", [1, 2, 4, 8, 16, 40])
def test_scaling_and_batch_coalescing(tmp_path: Path, n_subs: int) -> None:
    calls_shared, transport_shared = _make_transport(default_answer="yes")
    wakes_shared: list[WakeDelivery] = []
    svc_shared = WatchService(
        tmp_path / f"shared_{n_subs}.json",
        wake_callback=wakes_shared.append,
        config_loader_fn=lambda: _offline_config(live=True),
    )

    for i in range(n_subs):
        svc_shared.register(
            _make_spec(
                f"w{i}",
                subscriber=f"sub-{i}",
                question_pack=[
                    {
                        "id": "q1",
                        "prompt": f"Check regression for {i}",
                        "options": ["no", "yes"],
                    }
                ],
            )
        )

    event = _make_event(event_id=100, evidence_revision="rev-shared-1")
    deliveries = svc_shared.ingest_event(event, transport=transport_shared, live=True)

    # All compatible watches coalesce into 1 batched model call per revision.
    assert len(calls_shared) == 1
    assert len(deliveries) == n_subs

    # Verify namespaced question IDs and preserved option order.
    batched_questions = (
        calls_shared[0].get("questions") or calls_shared[0].get("question_pack") or []
    )
    batched_ids = {q["id"] for q in batched_questions}
    for i in range(n_subs):
        assert f"w{i}__q1" in batched_ids
    for q in batched_questions:
        assert q["options"] == ["no", "yes"]

    # Demultiplexing privacy: each delivery contains only its own watch answer.
    for d in deliveries:
        assert isinstance(d, WakeDelivery)
        assert d.evidence_ref == "ev://shared/rev-1"
        assert isinstance(d.answer, dict)
        for key in d.answer:
            assert not any(
                key.startswith(f"w{j}__")
                for j in range(n_subs)
                if f"w{j}" != d.watch_id
            )

    # Compare against unrelated evidence for n >= 2.
    if n_subs >= 2:
        calls_unrel, transport_unrel = _make_transport(default_answer="yes")
        svc_unrel = WatchService(
            tmp_path / f"unrel_{n_subs}.json",
            config_loader_fn=lambda: _offline_config(live=True),
        )
        for i in range(n_subs):
            svc_unrel.register(
                _make_spec(
                    f"u{i}",
                    scope=f"scope-{i}",
                    evidence_source=f"src://unrel-{i}",
                    subscriber=f"sub-u{i}",
                )
            )
        for i in range(n_subs):
            svc_unrel.ingest_event(
                _make_event(
                    event_id=200 + i,
                    scope=f"scope-{i}",
                    evidence_source=f"src://unrel-{i}",
                    evidence_revision=f"rev-u-{i}",
                    evidence_ref=f"ev://unrel-{i}/rev-u-{i}",
                ),
                transport=transport_unrel,
                live=True,
            )
        assert len(calls_shared) < len(calls_unrel)


# ---------------------------------------------------------------------------
# 2. Conflicting Questions on Identical Bytes
# ---------------------------------------------------------------------------


def test_conflicting_questions_on_identical_bytes(tmp_path: Path) -> None:
    _, transport = _make_transport(
        answers_by_suffix={"w_match__q1": "yes", "w_nomatch__q1": "no"}
    )
    svc = WatchService(
        tmp_path / "conflict.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(
        _make_spec(
            "w_match",
            wake_predicate={"field": "q1", "equals": "yes"},
        )
    )
    svc.register(
        _make_spec(
            "w_nomatch",
            wake_predicate={"field": "q1", "equals": "yes"},
        )
    )

    deliveries = svc.ingest_event(
        _make_event(event_id=1, evidence_revision="rev-conflict"),
        transport=transport,
        live=True,
    )
    by_watch = {d.watch_id: d for d in deliveries}
    assert by_watch["w_match"].outcome == "match"
    assert by_watch["w_nomatch"].outcome in ("no_match", "abstain")


# ---------------------------------------------------------------------------
# 3. Integer ID 0 Test (Mutation Gate #1 target)
# ---------------------------------------------------------------------------


def test_integer_id_zero_is_valid_and_missing_id_rejected(tmp_path: Path) -> None:
    _, transport = _make_transport(default_answer="yes")
    svc = WatchService(
        tmp_path / "id_zero.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(_make_spec("w0"))

    # Event with id == 0 MUST be processed normally.
    deliveries = svc.ingest_event(
        _make_event(event_id=0, evidence_revision="rev-zero"),
        transport=transport,
        live=True,
    )
    assert len(deliveries) == 1
    assert deliveries[0].watch_id == "w0"

    # Missing or None ID MUST be rejected cleanly with ValueError.
    event_none = _make_event(event_id=None, evidence_revision="rev-none")
    with pytest.raises(ValueError):
        svc.ingest_event(event_none, transport=transport, live=True)

    event_missing = _make_event(event_id=1, evidence_revision="rev-missing")
    del event_missing["id"]
    with pytest.raises(ValueError):
        svc.ingest_event(event_missing, transport=transport, live=True)


# ---------------------------------------------------------------------------
# 4. Cancellation & Resume Without Harming Siblings
# ---------------------------------------------------------------------------


def test_cancel_and_resume_without_harming_siblings(tmp_path: Path) -> None:
    _, transport = _make_transport(default_answer="yes")
    svc = WatchService(
        tmp_path / "cancel.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(_make_spec("w1", principal="owner-a"))
    svc.register(_make_spec("w2", principal="owner-a"))

    # Unauthorized principal cannot cancel or resume.
    with pytest.raises(PermissionError):
        svc.cancel("w1", principal="intruder")

    svc.cancel("w1", principal="owner-a")
    deliveries_after_cancel = svc.ingest_event(
        _make_event(event_id=10, evidence_revision="rev-after-cancel", principal="owner-a"),
        transport=transport,
        live=True,
    )
    watch_ids = {d.watch_id for d in deliveries_after_cancel}
    assert "w2" in watch_ids
    assert "w1" not in watch_ids

    with pytest.raises(PermissionError):
        svc.resume("w1", principal="intruder")

    svc.resume("w1", principal="owner-a")
    deliveries_after_resume = svc.ingest_event(
        _make_event(event_id=11, evidence_revision="rev-after-resume", principal="owner-a"),
        transport=transport,
        live=True,
    )
    assert {d.watch_id for d in deliveries_after_resume} == {"w1", "w2"}


# ---------------------------------------------------------------------------
# 5. Stale Revision & Stale Writer / Handoff Authority
# ---------------------------------------------------------------------------


def test_stale_revision_and_unauthorized_principal(tmp_path: Path) -> None:
    _, transport = _make_transport(default_answer="yes")
    svc = WatchService(
        tmp_path / "stale.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(_make_spec("w1", principal="owner-a"))

    first = svc.ingest_event(
        _make_event(event_id=20, evidence_revision="rev-20", principal="owner-a"),
        transport=transport,
        live=True,
    )
    assert len(first) == 1

    # Stale revision (lower id / older revision) should not overwrite newer cursor.
    stale = svc.ingest_event(
        _make_event(event_id=5, evidence_revision="rev-05", principal="owner-a"),
        transport=transport,
        live=True,
    )
    assert stale == [] or all(d.outcome in ("stale", "no_match") for d in stale)
    info = svc.inspect("w1")
    assert info["last_cursor"] != 5

    # Unauthorized principal denied independently of any cached answer.
    with pytest.raises(PermissionError):
        svc.cancel("w1", principal="stale-writer")


# ---------------------------------------------------------------------------
# 6. Restart, Lost ACK & Idempotent Deduplication (Mutation Gate #2 target)
# ---------------------------------------------------------------------------


def test_restart_lost_ack_and_idempotent_dedup(tmp_path: Path) -> None:
    state_path = tmp_path / "restart.json"
    _, transport = _make_transport(default_answer="yes")

    def failing_callback(delivery: WakeDelivery) -> None:
        raise RuntimeError("simulated lost ack / callback crash")

    svc1 = WatchService(
        state_path,
        wake_callback=failing_callback,
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc1.register(_make_spec("w1"))

    with pytest.raises(RuntimeError, match="simulated lost ack"):
        svc1.ingest_event(
            _make_event(event_id=42, evidence_revision="rev-42"),
            transport=transport,
            live=True,
        )

    # Simulate process restart with a brand-new WatchService instance.
    wakes: list[WakeDelivery] = []
    svc2 = WatchService(
        state_path,
        wake_callback=wakes.append,
        config_loader_fn=lambda: _offline_config(live=True),
    )
    pending = svc2.replay_pending()
    assert len(pending) == 1
    assert pending[0].watch_id == "w1"
    assert pending[0].acked is False

    # Re-ingesting the same (watch_id, evidence_revision, transition) causes at most 1 logical wake.
    dup = svc2.ingest_event(
        _make_event(event_id=42, evidence_revision="rev-42"),
        transport=transport,
        live=True,
    )
    assert dup == []
    assert wakes == []
    assert len(svc2.replay_pending()) == 1

    # Ack marks delivery acked cleanly; re-ingest after ACK must not resurrect it.
    svc2.ack_delivery(pending[0].delivery_id, principal="agent-a")
    assert svc2.replay_pending() == []
    dup_after_ack = svc2.ingest_event(
        _make_event(event_id=42, evidence_revision="rev-42"),
        transport=transport,
        live=True,
    )
    assert dup_after_ack == []
    assert wakes == []
    assert svc2.replay_pending() == []


# ---------------------------------------------------------------------------
# 7. Incomplete / Partial Coverage
# ---------------------------------------------------------------------------


def test_partial_coverage_on_tight_budget(tmp_path: Path) -> None:
    _, transport = _make_transport(default_answer="yes")
    svc = WatchService(
        tmp_path / "partial.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(
        _make_spec(
            "w_partial",
            budget=_default_budget(max_input_units=50, max_bytes=200),
        )
    )
    large_content = ("chunk of evidence text for multi-tile coverage. " * 200).strip()
    deliveries = svc.ingest_event(
        _make_event(event_id=7, evidence_revision="rev-large", content=large_content),
        transport=transport,
        live=True,
    )
    assert len(deliveries) == 1
    d = deliveries[0]
    assert d.outcome == "partial"
    assert d.evidence_ref == "ev://shared/rev-1"


# ---------------------------------------------------------------------------
# 8. Delayed Response After Expiry
# ---------------------------------------------------------------------------


def test_delayed_response_after_expiry_is_dropped(tmp_path: Path) -> None:
    _, slow_transport = _make_transport(default_answer="yes", delay_seconds=0.05)
    svc = WatchService(
        tmp_path / "expiry.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(
        _make_spec(
            "w_exp",
            expires_utc=_iso_utc(-5),
        )
    )
    deliveries = svc.ingest_event(
        _make_event(event_id=8, evidence_revision="rev-exp"),
        transport=slow_transport,
        live=True,
    )
    assert len(deliveries) == 1
    assert deliveries[0].outcome == "expired"


# ---------------------------------------------------------------------------
# 9. Budget Exhaustion & Offline unavailable
# ---------------------------------------------------------------------------


def test_budget_exhaustion_and_offline_unavailable(tmp_path: Path) -> None:
    calls, transport = _make_transport(default_answer="yes")
    svc = WatchService(
        tmp_path / "budget.json",
        config_loader_fn=lambda: _offline_config(live=True),
    )
    svc.register(
        _make_spec(
            "w_budget",
            budget=_default_budget(max_requests=1),
        )
    )

    first = svc.ingest_event(
        _make_event(event_id=1, evidence_revision="rev-b1"),
        transport=transport,
        live=True,
    )
    assert len(first) == 1
    assert len(calls) == 1

    second = svc.ingest_event(
        _make_event(event_id=2, evidence_revision="rev-b2"),
        transport=transport,
        live=True,
    )
    assert len(second) == 1
    assert second[0].outcome == "budget_exhausted"
    assert len(calls) == 1  # transport NOT called again

    # Offline mode degrades cleanly to unavailable.
    svc_offline = WatchService(
        tmp_path / "offline.json",
        config_loader_fn=lambda: _offline_config(live=False),
    )
    svc_offline.register(_make_spec("w_off"))
    off = svc_offline.ingest_event(
        _make_event(event_id=3, evidence_revision="rev-off"),
        transport=None,
        live=False,
    )
    assert len(off) == 1
    assert off[0].outcome == "unavailable"


# ---------------------------------------------------------------------------
# 10. CLI Smoke Tests (build_parser / main)
# ---------------------------------------------------------------------------


def test_cli_smoke_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    assert parser is not None

    state_file = str(tmp_path / "cli_state.json")
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(
        json.dumps(
            {
                "watch_id": "cli-w1",
                "principal": "agent-a",
                "scope": "scope-shared",
                "evidence_source": "src://shared",
                "question_pack": [{"id": "q1", "prompt": "Check?", "options": ["no", "yes"]}],
                "model": "mock-jev-v1",
                "rubric_version": "v1",
                "expires_utc": _iso_utc(3600),
                "budget": {
                    "max_requests": 5,
                    "max_input_units": 5000,
                    "max_bytes": 50000,
                    "max_elapsed_ms": 5000,
                },
                "subscriber": "sub-cli",
                "wake_predicate": {"field": "q1", "equals": "yes"},
            }
        ),
        encoding="utf-8",
    )
    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps(_make_event(event_id=0, evidence_revision="rev-cli-0")),
        encoding="utf-8",
    )

    rc = main(["--state", state_file, "register", "--spec", str(spec_file)])
    assert rc == 0
    capsys.readouterr()

    rc = main(["--state", state_file, "list"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(w.get("watch_id") == "cli-w1" for w in listed)

    rc = main(["--state", state_file, "inspect", "--watch-id", "cli-w1", "--principal", "agent-a"])
    assert rc == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["watch_id"] == "cli-w1"

    rc = main(["--state", state_file, "ingest", "--event", str(event_file)])
    assert rc in (0, 1)
    capsys.readouterr()

    rc = main(["--state", state_file, "replay"])
    assert rc == 0
    replayed = json.loads(capsys.readouterr().out)
    if replayed:
        did = replayed[0]["delivery_id"]
        rc = main(["--state", state_file, "ack", "--delivery-id", did, "--principal", "agent-a"])
        assert rc == 0
        capsys.readouterr()

    rc = main(["--state", state_file, "cancel", "--watch-id", "cli-w1", "--principal", "agent-a"])
    assert rc == 0
    capsys.readouterr()

    rc = main(["--state", state_file, "resume", "--watch-id", "cli-w1", "--principal", "agent-a"])
    assert rc == 0
    capsys.readouterr()
