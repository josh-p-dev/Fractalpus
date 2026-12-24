"""Offline pytest suite for W105-J Contract B v2 judgment cache isolation."""
from __future__ import annotations

import copy
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import jev_adapter as adapter  # noqa: E402

SYNTHETIC_API_KEY = "synthetic-secret-token-xyz"
BASE_URL = "https://offline.invalid"
STATE = {"fixture": "A pass, B fail"}
OPTIONS_ZAM = {"z": "last", "a": "first", "m": "middle"}
OPTIONS_AMZ = {"a": "first", "m": "middle", "z": "last"}


def _noul(qid: str, prompt: str) -> dict[str, Any]:
    return {
        "type": "noul",
        "id": qid,
        "instructions": prompt,
        "criteria": {"true": "Passed", "false": "Failed"},
    }


def _choice(qid: str, criteria: dict[str, str], prompt: str = "Choose the last label.") -> dict[str, Any]:
    return {
        "type": "choice",
        "id": qid,
        "instructions": prompt,
        "criteria": copy.deepcopy(criteria),
    }


def _make_opener(calls: list[dict[str, Any]], *, mode: str = "stable"):
    """Return a synthetic offline opener recording decoded request bodies."""

    def opener(req: Any, **kwargs: Any) -> io.BytesIO:
        body = json.loads(req.data)
        calls.append(body)
        if mode == "fail_second" and len(calls) == 2:
            raise TimeoutError("fixture second-pass loss")
        if mode == "fail_all":
            raise TimeoutError("fixture transport failure")

        questions = body["questions"]
        answers: dict[str, Any] = {}
        if isinstance(questions, dict):
            for qid, q in questions.items():
                if mode == "missing_qid":
                    continue
                if q["type"] == "choice":
                    if mode == "biased":
                        pick = next(iter(q["criteria"]))
                    else:
                        pick = "z"
                    answers[qid] = {"type": "choice", "choice": pick}
                else:
                    val = 0.9 if q.get("instructions") == "A passed?" else 0.1
                    answers[qid] = {"type": "noul", "noul": val}

        payload: dict[str, Any] = {"model": body["model"], "answers": answers}
        if mode == "review_needed":
            payload["review_needed"] = True
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    return opener


@pytest.fixture(autouse=True)
def _stub_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        adapter,
        "resolve_api_key",
        lambda **kwargs: (SYNTHETIC_API_KEY, "env"),
    )


def _ask(
    questions: list[dict[str, Any]],
    opener: Any,
    **kwargs: Any,
) -> Any:
    kwargs.setdefault("base_url", BASE_URL)
    kwargs.setdefault("max_retries", 0)
    kwargs.setdefault("emit_receipt", False)
    return adapter.ask_pack(STATE, questions, opener=opener, **kwargs)


def test_exact_repeat_hit() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    q = _noul("first", "A passed?")
    opener = _make_opener(calls)

    r1 = _ask([q], opener, cache=cache)
    r2 = _ask([q], opener, cache=cache)

    assert len(calls) == 1
    assert r1.status == "ok"
    assert r1.cache_hit is False
    assert r2.status == "ok"
    assert r2.cache_hit is True
    assert r2.answer["answers"] == r1.answer["answers"]
    assert r1.judgment_key.startswith("jev:judgment:v2:")
    assert r2.judgment_key == r1.judgment_key


def test_deep_copy_non_aliasing() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    q = _noul("first", "A passed?")
    opener = _make_opener(calls)

    r1 = _ask([q], opener, cache=cache)
    assert r1.status == "ok"
    r1.answer["answers"]["first"]["noul"] = 0.0
    r1.answer["answers"]["injected"] = {"type": "noul", "noul": 1.0}

    r2 = _ask([q], opener, cache=cache)
    assert len(calls) == 1
    assert r2.cache_hit is True
    assert r2.answer["answers"]["first"]["noul"] == 0.9
    assert "injected" not in r2.answer["answers"]


def test_changed_question_id_only_misses_cache() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls)

    r1 = _ask([_noul("first", "A passed?")], opener, cache=cache)
    r2 = _ask([_noul("second", "A passed?")], opener, cache=cache)

    assert len(calls) == 2
    assert r1.judgment_key != r2.judgment_key
    assert r2.cache_hit is False
    assert list(r2.answer["answers"]) == ["second"]


def test_changed_prompt_under_same_id_misses_cache() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls)

    r1 = _ask([_noul("first", "A passed?")], opener, cache=cache)
    r2 = _ask([_noul("first", "B passed?")], opener, cache=cache)

    assert len(calls) == 2
    assert r1.judgment_key != r2.judgment_key
    assert r2.cache_hit is False
    assert r1.answer["answers"]["first"]["noul"] == 0.9
    assert r2.answer["answers"]["first"]["noul"] == 0.1


def test_changed_criterion_order_only_misses_cache() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls)

    r1 = _ask([_choice("rank", OPTIONS_ZAM)], opener, cache=cache)
    r2 = _ask([_choice("rank", OPTIONS_AMZ)], opener, cache=cache)

    assert len(calls) == 2
    assert r1.judgment_key != r2.judgment_key
    assert r2.cache_hit is False


@pytest.mark.parametrize(
    ("field", "alt_value"),
    [
        ("model", "jev-alt-model"),
        ("base_url", "https://offline-alt.invalid"),
        ("verify_order", True),
        ("long_context", True),
        ("rubric_version", "rubric-v2"),
        ("evidence_id", "ev-002"),
        ("region_revision", "reg-002"),
        ("caller_scope", "principal:agent_b:grant:g2"),
    ],
)
def test_dimension_isolation_matrix(field: str, alt_value: Any) -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls)
    q = _choice("rank", OPTIONS_ZAM)

    base_kwargs: dict[str, Any] = {
        "model": "jev-base-model",
        "base_url": BASE_URL,
        "verify_order": False,
        "long_context": False,
        "rubric_version": "rubric-v1",
        "evidence_id": "ev-001",
        "region_revision": "reg-001",
        "caller_scope": "principal:agent_a:grant:g1",
    }
    alt_kwargs = dict(base_kwargs)
    alt_kwargs[field] = alt_value

    r1 = _ask([q], opener, cache=cache, **base_kwargs)
    calls_after_first = len(calls)
    r2 = _ask([q], opener, cache=cache, **alt_kwargs)

    assert r1.status == "ok"
    assert r2.status == "ok"
    assert r2.cache_hit is False
    assert r1.judgment_key != r2.judgment_key
    assert len(calls) > calls_after_first


def test_legacy_namespace_immunity() -> None:
    calls: list[dict[str, Any]] = []
    legacy_key = adapter.compute_state_digest(STATE)
    stale = adapter.JevDecision(
        status="ok",
        state_digest=legacy_key,
        requested_model="jev-base-model",
        answered_model="jev-base-model",
        answer={"answers": {"first": {"type": "noul", "noul": 0.01}}},
        latency_ms=1,
        attempts=1,
        input_tokens=10,
        fallback_reason=None,
    )
    cache: dict[str, Any] = {legacy_key: stale}
    opener = _make_opener(calls)

    res = _ask([_noul("first", "A passed?")], opener, cache=cache)

    assert len(calls) == 1
    assert res.cache_hit is False
    assert res.judgment_key.startswith("jev:judgment:v2:")
    assert res.judgment_key != legacy_key
    assert res.answer["answers"]["first"]["noul"] == 0.9


@pytest.mark.parametrize(
    "isolation_kwargs",
    [
        {"isolate_cache": True, "caller_scope": "principal:agent_a"},
        {"require_scope": True, "caller_scope": None},
        {"require_scope": True, "caller_scope": "   "},
    ],
)
def test_fail_closed_isolation_modes_bypass_lookup_and_write(
    isolation_kwargs: dict[str, Any],
) -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    q = _noul("first", "A passed?")
    opener = _make_opener(calls)

    # Seed a valid cache entry under the matching scope (or default scope).
    seed_scope = isolation_kwargs.get("caller_scope")
    if isinstance(seed_scope, str) and not seed_scope.strip():
        seed_scope = None
    _ask([q], opener, cache=cache, caller_scope=seed_scope)
    seeded_keys = set(cache.keys())
    assert len(calls) == 1

    # Isolated call must bypass lookup even with a seeded entry.
    r_iso = _ask([q], opener, cache=cache, **isolation_kwargs)
    assert len(calls) == 2
    assert r_iso.cache_hit is False

    # And must not write new entries into an empty cache.
    empty_cache: dict[str, Any] = {}
    r_empty = _ask([q], opener, cache=empty_cache, **isolation_kwargs)
    assert len(calls) == 3
    assert r_empty.cache_hit is False
    assert empty_cache == {}
    assert set(cache.keys()) == seeded_keys


@pytest.mark.parametrize(
    ("mode", "verify_order"),
    [
        ("biased", True),
        ("fail_second", True),
        ("fail_all", False),
        ("review_needed", False),
        ("missing_qid", False),
    ],
)
def test_no_poisoning_by_unverified_failed_or_partial_results(
    mode: str,
    verify_order: bool,
) -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    q = _choice("rank", OPTIONS_ZAM)
    opener = _make_opener(calls, mode=mode)

    res = _ask([q], opener, cache=cache, verify_order=verify_order)

    assert res.cache_hit is False
    assert cache == {}


def test_pre_lookup_validation_rejects_invalid_payload() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls)

    # Seed a valid entry first.
    _ask([_noul("first", "A passed?")], opener, cache=cache)
    assert len(calls) == 1

    # Invalid question list (missing required fields / bad shape) must fail before lookup.
    try:
        res = _ask([{"id": "first", "type": "unknown_kind"}], opener, cache=cache)
    except (ValueError, TypeError, KeyError):
        pass
    else:
        assert res.status != "ok"
        assert res.cache_hit is False

    assert len(calls) == 1


def test_secret_hygiene_excludes_api_key() -> None:
    calls: list[dict[str, Any]] = []
    cache: dict[str, Any] = {}
    opener = _make_opener(calls, mode="stable")

    res = _ask(
        [_choice("rank", OPTIONS_ZAM)],
        opener,
        cache=cache,
        verify_order=True,
    )

    assert SYNTHETIC_API_KEY not in res.judgment_key
    for key in cache:
        assert SYNTHETIC_API_KEY not in key
    if res.verification_detail is not None:
        assert SYNTHETIC_API_KEY not in json.dumps(res.verification_detail, sort_keys=True)
