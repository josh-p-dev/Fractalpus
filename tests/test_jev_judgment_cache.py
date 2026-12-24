"""Offline unit tests for Frozen Contract B judgment caching and consumer gates.

Uses only stdlib unittest + unittest.mock. Zero network, zero real API keys.
"""

from __future__ import annotations

import copy
import io
import json
import math
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_adapter  # noqa: E402

_V2_KEY_RE = re.compile(r"^jev:judgment:v2:[0-9a-f]{64}$")


class _FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, body: bytes | str, status: int = 200, headers: dict | None = None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._fp = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, amt: int = -1) -> bytes:
        return self._fp.read(amt)

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._fp.close()


def _ok_systemone_payload(
    model: str = "jev-1.16.0",
    answers: list | dict | None = None,
    input_tokens: int = 42,
) -> dict:
    return {
        "model": model,
        "usage": {"input_tokens": input_tokens},
        "answers": (
            answers
            if answers is not None
            else [
                {"id": "q1", "type": "noul", "probability": 0.85},
                {"id": "q2", "type": "choice", "probabilities": {"a": 0.8, "b": 0.2}},
            ]
        ),
    }


def _base_state() -> dict:
    return {"task": "route", "score": 0.5, "meta": {"a": 1, "b": 2}}


def _base_questions() -> list[dict]:
    return [
        {"id": "q1", "type": "noul", "prompt": "Is valid?"},
        {"id": "q2", "type": "choice", "criteria": ["a", "b"], "prompt": "Pick one"},
    ]


class TestComputeJudgmentCacheKey(unittest.TestCase):
    def test_key_format_and_state_digest_independence(self):
        state = _base_state()
        questions = _base_questions()
        digest_before = jev_adapter.compute_state_digest(state)
        key = jev_adapter.compute_judgment_cache_key(state, questions)
        digest_after = jev_adapter.compute_state_digest(state)

        self.assertRegex(key, _V2_KEY_RE)
        self.assertEqual(digest_before, digest_after)

        # Changing judgment-only fields must not affect compute_state_digest.
        key_alt = jev_adapter.compute_judgment_cache_key(
            state,
            questions,
            model="jev-other",
            base_url="https://alt.example.invalid",
            long_context=True,
            verify_order=True,
            rubric_version="v2",
            evidence_id="ev-99",
            region_revision="rev-2",
            caller_scope="scope-a",
        )
        self.assertNotEqual(key, key_alt)
        self.assertEqual(jev_adapter.compute_state_digest(state), digest_before)

    def test_each_judgment_dimension_produces_distinct_key(self):
        state = _base_state()
        questions = _base_questions()
        base_key = jev_adapter.compute_judgment_cache_key(state, questions)

        variants = [
            ("model", {"model": "jev-2.0.0"}),
            ("base_url", {"base_url": "https://other.example.invalid"}),
            ("long_context", {"long_context": True}),
            ("verify_order", {"verify_order": True}),
            ("rubric_version", {"rubric_version": "rubric-v9"}),
            ("evidence_id", {"evidence_id": "evidence-42"}),
            ("region_revision", {"region_revision": "region-r2"}),
            ("caller_scope", {"caller_scope": "tenant-alpha"}),
        ]
        for label, kwargs in variants:
            with self.subTest(field=label):
                other_key = jev_adapter.compute_judgment_cache_key(state, questions, **kwargs)
                self.assertRegex(other_key, _V2_KEY_RE)
                self.assertNotEqual(base_key, other_key)

    def test_question_text_and_order_produce_distinct_keys(self):
        state = _base_state()
        q_a = {"id": "q1", "type": "noul", "prompt": "Is safe?"}
        q_b = {"id": "q2", "type": "noul", "prompt": "Is complete?"}
        q_a_edited = {"id": "q1", "type": "noul", "prompt": "Is truly safe?"}

        k1 = jev_adapter.compute_judgment_cache_key(state, [q_a, q_b])
        k_reordered = jev_adapter.compute_judgment_cache_key(state, [q_b, q_a])
        k_text_changed = jev_adapter.compute_judgment_cache_key(state, [q_a_edited, q_b])

        self.assertNotEqual(k1, k_reordered)
        self.assertNotEqual(k1, k_text_changed)

    def test_choice_canonicalization_preserves_mapping_and_sequence_order(self):
        state = _base_state()
        q_map_1 = [
            {
                "id": "q1",
                "type": "choice",
                "prompt": "Pick",
                "criteria": {"z": "last", "a": "first", "m": "middle"},
            }
        ]
        q_map_2 = [
            {
                "id": "q1",
                "type": "choice",
                "prompt": "Pick",
                "criteria": {"a": "first", "m": "middle", "z": "last"},
            }
        ]
        k_map_1 = jev_adapter.compute_judgment_cache_key(state, q_map_1)
        k_map_2 = jev_adapter.compute_judgment_cache_key(state, q_map_2)
        self.assertNotEqual(k_map_1, k_map_2)

        q_seq_1 = [{"id": "q1", "type": "choice", "prompt": "Pick", "criteria": ["a", "b"]}]
        q_seq_2 = [{"id": "q1", "type": "choice", "prompt": "Pick", "criteria": ["b", "a"]}]
        k_seq_1 = jev_adapter.compute_judgment_cache_key(state, q_seq_1)
        k_seq_2 = jev_adapter.compute_judgment_cache_key(state, q_seq_2)
        self.assertNotEqual(k_seq_1, k_seq_2)

    def test_unordered_state_and_non_choice_question_dicts_canonicalize_identically(self):
        s1 = {"z": 1, "a": {"y": 2, "x": 3}}
        s2 = {"a": {"x": 3, "y": 2}, "z": 1}
        q1 = [{"id": "q1", "type": "noul", "prompt": "Is valid?", "meta": {"b": 2, "a": 1}}]
        q2 = [{"meta": {"a": 1, "b": 2}, "prompt": "Is valid?", "type": "noul", "id": "q1"}]

        self.assertEqual(
            jev_adapter.compute_judgment_cache_key(s1, q1),
            jev_adapter.compute_judgment_cache_key(s2, q2),
        )


class TestNamespaceAndScopeIsolation(unittest.TestCase):
    def _ask(self, state, questions, responses, **kwargs):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            return responses.pop(0)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-bearer-token"}, clear=True):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                kwargs.setdefault("emit_receipt", False)
                res = jev_adapter.ask_pack(state, questions=questions, **kwargs)
        return res, calls

    def test_legacy_state_digest_entry_never_matches_v2_lookup(self):
        state = _base_state()
        questions = _base_questions()
        legacy_key = jev_adapter.compute_state_digest(state)
        legacy_decision = jev_adapter.JevDecision(
            status="ok",
            answer=_ok_systemone_payload(),
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest=legacy_key,
            latency_ms=1,
            attempts=1,
            input_tokens=1,
            fallback_reason=None,
        )
        cache = {legacy_key: legacy_decision}
        res, calls = self._ask(state, questions, [_FakeHTTPResponse(json.dumps(_ok_systemone_payload()))], cache=cache)

        self.assertEqual(len(calls), 1)
        self.assertFalse(res.cache_hit)
        self.assertEqual(res.status, "ok")
        self.assertIn(res.judgment_key, cache)
        self.assertRegex(res.judgment_key, _V2_KEY_RE)

    def test_default_caller_scope_hits_repeated_identical_calls(self):
        state = _base_state()
        questions = _base_questions()
        cache: dict = {}
        responses = [
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
        ]
        r1, c1 = self._ask(state, questions, responses, cache=cache, caller_scope=None)
        r2, c2 = self._ask(state, questions, responses, cache=cache, caller_scope=None)

        self.assertEqual(len(c1), 1)
        self.assertEqual(len(c2), 0)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertEqual(r1.judgment_key, r2.judgment_key)
        expected_key = jev_adapter.compute_judgment_cache_key(
            state, questions, caller_scope="__local_default__"
        )
        self.assertEqual(r1.judgment_key, expected_key)

    def test_distinct_caller_scopes_never_cross_hit(self):
        state = _base_state()
        questions = _base_questions()
        cache: dict = {}
        responses = [
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
        ]
        r1, c1 = self._ask(state, questions, responses, cache=cache, caller_scope="scope-alpha")
        r2, c2 = self._ask(state, questions, responses, cache=cache, caller_scope="scope-beta")

        self.assertEqual(len(c1), 1)
        self.assertEqual(len(c2), 1)
        self.assertFalse(r1.cache_hit)
        self.assertFalse(r2.cache_hit)
        self.assertNotEqual(r1.judgment_key, r2.judgment_key)

    def test_isolate_cache_bypasses_lookup_and_write(self):
        state = _base_state()
        questions = _base_questions()
        cache: dict = {}
        responses = [
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
            _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
        ]
        r1, c1 = self._ask(state, questions, responses, cache=cache, isolate_cache=True)
        r2, c2 = self._ask(state, questions, responses, cache=cache, isolate_cache=True)

        self.assertEqual(len(c1), 1)
        self.assertEqual(len(c2), 1)
        self.assertFalse(r1.cache_hit)
        self.assertFalse(r2.cache_hit)
        self.assertEqual(cache, {})

    def test_require_scope_without_valid_scope_bypasses_cache(self):
        state = _base_state()
        questions = _base_questions()
        for bad_scope in (None, "", "   \t\n"):
            with self.subTest(caller_scope=bad_scope):
                cache: dict = {}
                responses = [
                    _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
                    _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
                ]
                r1, c1 = self._ask(
                    state,
                    questions,
                    responses,
                    cache=cache,
                    caller_scope=bad_scope,
                    require_scope=True,
                )
                r2, c2 = self._ask(
                    state,
                    questions,
                    responses,
                    cache=cache,
                    caller_scope=bad_scope,
                    require_scope=True,
                )
                self.assertEqual(len(c1), 1)
                self.assertEqual(len(c2), 1)
                self.assertFalse(r1.cache_hit)
                self.assertFalse(r2.cache_hit)
                self.assertEqual(cache, {})


class TestPreLookupValidationAndNonPoisoning(unittest.TestCase):
    def test_invalid_payload_fails_before_cache_lookup(self):
        bad_state = {"x": math.nan}
        questions = [{"id": "q1", "type": "noul", "prompt": "?"}]
        poison_cache = {
            jev_adapter.compute_state_digest({"x": 0}): jev_adapter.JevDecision(
                status="ok",
                answer=_ok_systemone_payload(),
                requested_model="jev-1.16.0",
                answered_model="jev-1.16.0",
                state_digest="fake",
                latency_ms=1,
                attempts=1,
                input_tokens=1,
                fallback_reason=None,
            )
        }
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("urllib.request.urlopen") as m_open:
                res = jev_adapter.ask_pack(bad_state, questions=questions, cache=poison_cache, emit_receipt=False)
                m_open.assert_not_called()
        self.assertEqual(res.status, "invalid")
        self.assertFalse(res.cache_hit)

    def test_error_unverified_review_needed_and_missing_qid_never_cached(self):
        state = _base_state()
        questions = _base_questions()

        cases = [
            (
                "missing_qid",
                [_FakeHTTPResponse(json.dumps({"model": "jev-1.16.0", "answers": [{"id": "q1", "probability": 0.9}]}))],
                {"verify_order": False},
            ),
            (
                "invalid_json",
                [_FakeHTTPResponse("not-json")],
                {"verify_order": False},
            ),
            (
                "verify_order_disagreed",
                [
                    _FakeHTTPResponse(
                        json.dumps(
                            {
                                "model": "jev-1.16.0",
                                "usage": {"input_tokens": 10},
                                "answers": [
                                    {"id": "q1", "type": "noul", "probability": 0.9},
                                    {"id": "q2", "type": "choice", "probabilities": {"a": 0.9, "b": 0.1}},
                                ],
                            }
                        )
                    ),
                    _FakeHTTPResponse(
                        json.dumps(
                            {
                                "model": "jev-1.16.0",
                                "usage": {"input_tokens": 10},
                                "answers": [
                                    {"id": "q1", "type": "noul", "probability": 0.9},
                                    {"id": "q2", "type": "choice", "probabilities": {"a": 0.1, "b": 0.9}},
                                ],
                            }
                        )
                    ),
                ],
                {"verify_order": True},
            ),
        ]

        for label, responses, extra_kwargs in cases:
            with self.subTest(case=label):
                cache: dict = {}
                with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
                    with mock.patch("urllib.request.urlopen", side_effect=responses):
                        jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False, **extra_kwargs)
                self.assertEqual(cache, {}, f"case {label} must not poison cache")

    def test_corrupted_or_mismatched_cached_entries_are_rejected(self):
        state = _base_state()
        questions = _base_questions()
        key = jev_adapter.compute_judgment_cache_key(state, questions, caller_scope="scope-ok")

        def _make_entry(**overrides):
            base = dict(
                status="ok",
                answer=_ok_systemone_payload(),
                requested_model="jev-1.16.0",
                answered_model="jev-1.16.0",
                state_digest=jev_adapter.compute_state_digest(state),
                latency_ms=5,
                attempts=1,
                input_tokens=10,
                fallback_reason=None,
                judgment_key=key,
                caller_scope="scope-ok",
                verification_state="not_requested",
                cache_hit=False,
            )
            base.update(overrides)
            return jev_adapter.JevDecision(**base)

        bad_entries = [
            ("wrong_requested_model", _make_entry(requested_model="other-model")),
            ("wrong_caller_scope", _make_entry(caller_scope="other-scope")),
            ("status_not_ok", _make_entry(status="unavailable")),
            ("bad_verification_state", _make_entry(verification_state="disagreed")),
            (
                "missing_expected_qid",
                _make_entry(answer={"model": "jev-1.16.0", "answers": [{"id": "q1", "probability": 0.9}]}),
            ),
        ]

        for label, bad_entry in bad_entries:
            with self.subTest(entry=label):
                cache = {key: bad_entry}
                with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
                    with mock.patch(
                        "urllib.request.urlopen",
                        return_value=_FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
                    ) as m_open:
                        res = jev_adapter.ask_pack(
                            state,
                            questions=questions,
                            cache=cache,
                            caller_scope="scope-ok",
                            emit_receipt=False,
                        )
                self.assertEqual(m_open.call_count, 1, f"{label} must not be treated as cache hit")
                self.assertFalse(res.cache_hit)

    def test_cached_decision_answer_is_deep_copied(self):
        state = _base_state()
        questions = _base_questions()
        cache: dict = {}

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
            ):
                r1 = jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False)
                self.assertFalse(r1.cache_hit)
                r2 = jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False)
                self.assertTrue(r2.cache_hit)
                snapshot = copy.deepcopy(r2.answer)
                assert r2.answer is not None
                r2.answer["mutated"] = True
                r3 = jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False)

        self.assertTrue(r3.cache_hit)
        self.assertEqual(r3.answer, snapshot)
        self.assertNotIn("mutated", r3.answer or {})


class TestConsumerGates(unittest.TestCase):
    def test_classify_routing_fallback_gates_unverified_disagreed_or_review_needed(self):
        local = {"route": "default", "confidence": 0.5}
        for label, ver_state, review_needed in [
            ("disagreed", "disagreed", False),
            ("second_transport_failed", "second_transport_failed", False),
            ("review_needed_flag", "not_requested", True),
        ]:
            with self.subTest(case=label):
                decision = jev_adapter.JevDecision(
                    status="ok",
                    answer={"model": "jev-1.16.0", "answers": [], "review_needed": review_needed},
                    requested_model="jev-1.16.0",
                    answered_model="jev-1.16.0",
                    state_digest="abc",
                    latency_ms=10,
                    attempts=1,
                    input_tokens=5,
                    fallback_reason=None,
                    verification_state=ver_state,
                    judgment_key="jev:judgment:v2:" + "0" * 64,
                    cache_hit=False,
                )
                merged = jev_adapter.classify_routing_fallback(decision, local)
                self.assertTrue(merged.get("review_needed"))
                self.assertEqual(merged.get("jev_verification_state"), ver_state)
                self.assertEqual(merged.get("routing_source"), "local")

    def test_shadow_judge_and_audit_done_receipt_payload_propagate_fields(self):
        def fake_disagreed_transport(req, timeout=None):
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 12},
                        "answers": {
                            "claims_match_receipts": {"noul": 0.9},
                            "unit_only_claiming_live": {"noul": 0.1},
                            "evidence_sufficient": {"noul": 0.9},
                        },
                    }
                )
            )

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            audit_res = jev_adapter.audit_done_receipt_payload(
                {"status": "done", "receipts": ["pytest passed"]},
                live=False,
                transport=fake_disagreed_transport,
                emit_receipt=False,
            )
        for field in ("verification_state", "judgment_key", "cache_hit", "review_needed"):
            self.assertIn(field, audit_res)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch.object(jev_adapter, "append_receipt", return_value={}):
                shadow_res = jev_adapter.shadow_judge(
                    {"task": "route"},
                    kind="recommend",
                    live=False,
                    transport=fake_disagreed_transport,
                )
        for field in ("verification_state", "judgment_key", "cache_hit", "review_needed"):
            self.assertIn(field, shadow_res)

        # Force review_needed=True in audit_done_receipt_payload and assert abstention == "uncertain".
        flagged_decision = jev_adapter.JevDecision(
            status="ok",
            answer={
                "model": "jev-1.16.0",
                "answers": {
                    "claims_match_receipts": {"noul": 0.95},
                    "unit_only_claiming_live": {"noul": 0.05},
                    "evidence_sufficient": {"noul": 0.95},
                },
                "review_needed": True,
            },
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="abc",
            latency_ms=10,
            attempts=2,
            input_tokens=20,
            fallback_reason=None,
            verification_state="disagreed",
            judgment_key="jev:judgment:v2:" + "a" * 64,
            cache_hit=False,
        )
        with mock.patch.object(jev_adapter, "ask_pack", return_value=flagged_decision):
            flagged_audit = jev_adapter.audit_done_receipt_payload(
                {"status": "done"},
                live=False,
                transport=fake_disagreed_transport,
            )
        self.assertTrue(flagged_audit.get("review_needed"))
        self.assertEqual(flagged_audit.get("verification_state"), "disagreed")
        self.assertEqual(flagged_audit.get("claims_abstention"), "uncertain")


if __name__ == "__main__":
    unittest.main()
