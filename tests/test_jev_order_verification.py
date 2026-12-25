"""Offline pytest suite for Jev choice wire rotation and order verification (Contract B).

All tests run strictly offline using an injected opener and a monkeypatched
``resolve_api_key`` fixture. No network calls, env secrets, or external packages
beyond pytest and the Python standard library are required.
"""

from __future__ import annotations

import copy
import io
import json
import sys
from pathlib import Path
from typing import Any
import urllib.error

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from scripts import jev_adapter as adapter  # noqa: E402

OFFLINE_URL = "https://offline.invalid"
NAMED_OPTIONS = {"z": "last", "a": "first", "m": "middle"}
SEQ_OPTIONS = ["alpha", "beta", "gamma"]
BASE_STATE = {"fixture": "order_verification_contract_b"}


@pytest.fixture(autouse=True)
def _offline_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a synthetic API key so tests never read real env or config files."""
    monkeypatch.setattr(
        adapter,
        "resolve_api_key",
        lambda **_kw: ("synthetic-offline", "env"),
    )


def _json_response(payload: dict[str, Any]) -> io.BytesIO:
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


def _choice_question(
    qid: str = "rank",
    criteria: dict[str, str] | list[str] | None = None,
    instructions: str = "Choose the best option.",
) -> dict[str, Any]:
    return {
        "id": qid,
        "type": "choice",
        "instructions": instructions,
        "criteria": copy.deepcopy(NAMED_OPTIONS if criteria is None else criteria),
    }


def _ask(
    state: dict[str, Any],
    questions: list[dict[str, Any]],
    opener: Any,
    **kwargs: Any,
) -> adapter.JevDecision:
    kwargs.setdefault("emit_receipt", False)
    return adapter.ask_pack(
        state,
        questions,
        base_url=OFFLINE_URL,
        opener=opener,
        max_retries=0,
        **kwargs,
    )


def _decode_body(req: Any) -> dict[str, Any]:
    """Decode request JSON outside production try/except so errors fail fast."""
    return json.loads(req.data)


def _wire_criteria_keys(questions_payload: Any, qid: str) -> list[str]:
    assert isinstance(questions_payload, dict), f"expected dict wire questions, got {type(questions_payload)}"
    criteria = questions_payload[qid]["criteria"]
    return list(criteria) if isinstance(criteria, (dict, list)) else []


def test_named_mapping_criteria_rotation() -> None:
    """Req 1: Named mapping rotates by 1 while preserving exact key->description pairs."""
    seen: list[dict[str, Any]] = []

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        questions = body["questions"]
        seen.append(questions)
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": "z"}},
            }
        )

    decision = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True)
    assert decision.status == "ok"
    assert len(seen) >= 2

    orders = [_wire_criteria_keys(q, "rank") for q in seen]
    assert orders == [["z", "a", "m"], ["a", "m", "z"]]
    assert seen[0]["rank"]["criteria"] == NAMED_OPTIONS
    assert seen[1]["rank"]["criteria"] == NAMED_OPTIONS


def test_sequence_criteria_rotation() -> None:
    """Req 2: Sequence criteria rotate cyclically by 1 across pass 1 and pass 2."""
    seen: list[dict[str, Any]] = []

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        questions = body["questions"]
        seen.append(questions)
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": "gamma"}},
            }
        )

    decision = _ask(
        BASE_STATE,
        [_choice_question(criteria=SEQ_OPTIONS)],
        opener,
        verify_order=True,
    )
    assert decision.status == "ok"
    assert len(seen) >= 2

    orders = [_wire_criteria_keys(q, "rank") for q in seen]
    assert orders == [["alpha", "beta", "gamma"], ["beta", "gamma", "alpha"]]


def test_mixed_pack_preserves_non_choice_questions_verbatim() -> None:
    """Req 3: Only choice criteria rotate; noul/score/box questions stay verbatim."""
    seen: list[dict[str, Any]] = []
    noul_q = {
        "id": "passed",
        "type": "noul",
        "instructions": "Did the check pass?",
        "criteria": {"true": "Passed", "false": "Failed"},
    }
    score_q = {
        "id": "quality",
        "type": "score",
        "instructions": "Rate quality from 0 to 1.",
        "criteria": {"0": "Low", "1": "High"},
    }
    box_q = {
        "id": "region",
        "type": "box",
        "instructions": "Locate the primary panel.",
    }
    pack = [_choice_question(), noul_q, score_q, box_q]

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        questions = body["questions"]
        seen.append(questions)
        return _json_response(
            {
                "model": body["model"],
                "answers": {
                    "rank": {"type": "choice", "choice": "z"},
                    "passed": {"type": "noul", "noul": 0.9},
                    "quality": {"type": "score", "score": 0.8},
                    "region": {"type": "box", "box": [0, 0, 10, 10]},
                },
            }
        )

    decision = _ask(BASE_STATE, pack, opener, verify_order=True)
    assert decision.status == "ok"
    assert len(seen) >= 2

    orders = [_wire_criteria_keys(q, "rank") for q in seen]
    assert orders == [["z", "a", "m"], ["a", "m", "z"]]
    for non_choice_id in ("passed", "quality", "region"):
        assert seen[0][non_choice_id] == seen[1][non_choice_id]


def test_zero_caller_mutation() -> None:
    """Req 4: Caller state, questions, and nested criteria keep value and key order."""
    state = {"nested": {"k2": "v2", "k1": "v1"}, "items": [1, 2, 3]}
    questions = [
        _choice_question("rank_map", NAMED_OPTIONS),
        _choice_question("rank_seq", SEQ_OPTIONS),
    ]
    state_snapshot = copy.deepcopy(state)
    questions_snapshot = copy.deepcopy(questions)
    state_nested_keys_before = list(state["nested"].keys())
    map_keys_before = list(questions[0]["criteria"].keys())

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        return _json_response(
            {
                "model": body["model"],
                "answers": {
                    "rank_map": {"type": "choice", "choice": "z"},
                    "rank_seq": {"type": "choice", "choice": "alpha"},
                },
            }
        )

    _ask(state, questions, opener, verify_order=True)

    assert state == state_snapshot
    assert list(state["nested"].keys()) == state_nested_keys_before
    assert questions == questions_snapshot
    assert list(questions[0]["criteria"].keys()) == map_keys_before


def test_first_option_bias_marks_disagreed_and_skips_cache() -> None:
    """Req 5: First-option bias triggers disagreed, review_needed, detail, and no cache."""
    seen: list[dict[str, Any]] = []
    cache: dict[str, adapter.JevDecision] = {}

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        questions = body["questions"]
        seen.append(questions)
        pick = next(iter(questions["rank"]["criteria"]))
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": pick}},
            }
        )

    decision = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True, cache=cache)

    assert len(seen) >= 2
    assert decision.verification_state == "disagreed"
    assert decision.answer is not None
    assert decision.answer.get("review_needed") is True
    assert bool(decision.fallback_reason)
    assert cache == {}
    assert decision.verification_detail is not None
    assert decision.verification_detail["passes_sent"] == 2
    assert decision.verification_detail["wire_orders_distinct"] is True


def test_stable_choice_verified_and_cached() -> None:
    """Req 6: Consistent choice across rotated orders yields verified and caches result."""
    seen: list[dict[str, Any]] = []
    cache: dict[str, adapter.JevDecision] = {}

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        seen.append(body["questions"])
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": "z"}},
            }
        )

    decision = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True, cache=cache)
    assert len(seen) >= 2
    assert decision.status == "ok"
    assert decision.verification_state == "verified"
    assert decision.answer is not None
    assert decision.answer.get("review_needed") is not True
    assert decision.answer["answers"]["rank"]["choice"] == "z"
    assert len(cache) == 1

    calls_before_cache_hit = len(seen)
    cached = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True, cache=cache)
    assert len(seen) == calls_before_cache_hit
    assert cached.cache_hit is True
    assert cached.verification_state == "verified"


def test_positional_answer_semantic_mapping() -> None:
    """Req 7: Positional indices map via (idx + 1) % n back to semantic option identity."""
    # Consistent pick: option "gamma" is index 2 in pass 1, index 1 in pass 2.
    pass_idx = 0

    def stable_pos_opener(req: Any, **_kw: Any) -> io.BytesIO:
        nonlocal pass_idx
        body = _decode_body(req)
        pick = 2 if pass_idx == 0 else 1
        pass_idx += 1
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": pick}},
            }
        )

    stable_decision = _ask(
        BASE_STATE,
        [_choice_question(criteria=SEQ_OPTIONS)],
        stable_pos_opener,
        verify_order=True,
    )
    assert stable_decision.verification_state == "verified"
    assert stable_decision.answer is not None
    assert stable_decision.answer.get("review_needed") is not True

    # Biased pick: always index 0 ("alpha" in pass 1, "beta" in pass 2) -> disagreed.
    def biased_pos_opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": 0}},
            }
        )

    biased_decision = _ask(
        BASE_STATE,
        [_choice_question(criteria=SEQ_OPTIONS)],
        biased_pos_opener,
        verify_order=True,
    )
    assert biased_decision.verification_state == "disagreed"
    assert biased_decision.answer is not None
    assert biased_decision.answer.get("review_needed") is True


@pytest.mark.parametrize("error_kind", ["timeout", "http_503"])
def test_second_pass_transport_failure_accounts_both_passes(error_kind: str) -> None:
    """Req 8: Pass 2 timeout/HTTP error flags review_needed, sums attempts/tokens, skips cache."""
    calls = 0
    cache: dict[str, adapter.JevDecision] = {}

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        nonlocal calls
        calls += 1
        body = _decode_body(req)
        if calls == 2:
            if error_kind == "timeout":
                raise TimeoutError("pass 2 timed out")
            raise urllib.error.HTTPError(
                OFFLINE_URL,
                503,
                "Service Unavailable",
                hdrs=None,
                fp=io.BytesIO(b"unavailable"),
            )
        return _json_response(
            {
                "model": body["model"],
                "answers": {"rank": {"type": "choice", "choice": "z"}},
                "usage": {"input_tokens": 17},
            }
        )

    decision = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True, cache=cache)
    assert calls == 2
    assert decision.verification_state in ("second_transport_failed", "timeout_or_budget")
    assert decision.answer is not None
    assert decision.answer.get("review_needed") is True
    assert decision.attempts >= 2
    assert decision.latency_ms >= 0
    assert decision.input_tokens == 17
    assert cache == {}


@pytest.mark.parametrize("bad_mode", ["invalid_json", "missing_choice", "orphan_qid"])
def test_second_pass_malformed_or_missing_choice(bad_mode: str) -> None:
    """Req 9: Invalid JSON, missing choice key, or orphan question id in pass 2 fails closed."""
    calls = 0
    cache: dict[str, adapter.JevDecision] = {}

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        nonlocal calls
        calls += 1
        body = _decode_body(req)
        if calls == 1:
            return _json_response(
                {
                    "model": body["model"],
                    "answers": {"rank": {"type": "choice", "choice": "z"}},
                }
            )
        if bad_mode == "invalid_json":
            return io.BytesIO(b"{not-valid-json")
        if bad_mode == "missing_choice":
            return _json_response(
                {
                    "model": body["model"],
                    "answers": {"rank": {"type": "choice"}},
                }
            )
        return _json_response(
            {
                "model": body["model"],
                "answers": {"other_qid": {"type": "choice", "choice": "z"}},
            }
        )

    decision = _ask(BASE_STATE, [_choice_question()], opener, verify_order=True, cache=cache)
    assert calls == 2
    assert decision.verification_state in ("second_response_invalid", "missing_choice")
    assert decision.answer is not None
    assert decision.answer.get("review_needed") is True
    assert cache == {}


def test_single_option_choice_is_unverifiable() -> None:
    """Req 10: A 1-option choice under verify_order=True is never marked verified."""

    def opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        return _json_response(
            {
                "model": body["model"],
                "answers": {"only": {"type": "choice", "choice": "solo"}},
            }
        )

    decision = _ask(
        BASE_STATE,
        [_choice_question("only", {"solo": "The only option"})],
        opener,
        verify_order=True,
    )
    assert decision.verification_state == "unverifiable_single_choice"
    assert decision.answer is not None
    assert decision.answer.get("review_needed") is True


def test_consuming_gates_respect_unverified_and_review_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Req 11: Routing fallback, shadow_judge, and done_audit enforce verification_state."""
    monkeypatch.setattr(adapter, "append_receipt", lambda *_a, **_kw: {})
    # classify_routing_fallback must fall back to local when disagreed/review_needed.
    unverified_decision = adapter.JevDecision(
        status="ok",
        answer={
            "model": adapter.DEFAULT_MODEL,
            "answers": {"recommended_tier": {"type": "choice", "choice": "worker"}},
            "review_needed": True,
            "verification_state": "disagreed",
        },
        requested_model=adapter.DEFAULT_MODEL,
        answered_model=adapter.DEFAULT_MODEL,
        state_digest="deadbeef",
        latency_ms=10,
        attempts=2,
        input_tokens=20,
        fallback_reason="order_verification_disagreed",
        verification_state="disagreed",
        judgment_key="jev:judgment:v2:test",
        cache_hit=False,
    )
    local_result = {"tier": "l2", "routing_source": "local"}
    merged = adapter.classify_routing_fallback(unverified_decision, local_result)
    assert merged["routing_source"] == "local"
    assert merged["review_needed"] is True
    assert merged["jev_verification_state"] == "disagreed"

    # shadow_judge propagates verification_state / review_needed on biased choice.
    def biased_shadow_opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        questions = body["questions"]
        pick = next(iter(questions["recommended_tier"]["criteria"]))
        return _json_response(
            {
                "model": body["model"],
                "answers": {
                    "needs_escalation": {"type": "noul", "noul": 0.2},
                    "recommended_tier": {"type": "choice", "choice": pick},
                },
            }
        )

    shadow = adapter.shadow_judge(
        {"task": "edit routing"},
        kind="recommend",
        live=True,
        transport=biased_shadow_opener,
        max_retries=0,
        verify_order=True,
    )
    assert shadow["verification_state"] == "disagreed"
    assert shadow["review_needed"] is True
    assert "judgment_key" in shadow
    assert "cache_hit" in shadow

    # audit_done_receipt_payload treats review_needed=True as claims_abstention="uncertain".
    def review_needed_audit_opener(req: Any, **_kw: Any) -> io.BytesIO:
        body = _decode_body(req)
        return _json_response(
            {
                "model": body["model"],
                "review_needed": True,
                "answers": {
                    "claims_match_receipts": {"type": "noul", "noul": 0.95},
                    "unit_only_claiming_live": {"type": "noul", "noul": 0.05},
                    "evidence_sufficient": {"type": "noul", "noul": 0.95},
                },
            }
        )

    audit = adapter.audit_done_receipt_payload(
        {"status": "done", "exit_code": 0, "pytest_summary": "10 passed"},
        live=False,
        transport=review_needed_audit_opener,
        verify_order=False,
    )
    assert audit["claims_abstention"] == "uncertain"
    assert audit["review_needed"] is True
