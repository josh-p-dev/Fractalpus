"""Deterministic offline tests for Jev watch W1/W2/W3 fixes.

Compatible with both ``python -m pytest`` and ``python -m unittest``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import jev_adapter  # noqa: E402
from scripts import jev_tile_search  # noqa: E402
from scripts import jev_watch  # noqa: E402


def _future_utc(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _live_config_loader() -> dict:
    return {"jev": {"enabled": True, "live_hooks": {"watch_ingest": True}}}


def _make_budget(
    *,
    max_requests: int = 5,
    max_input_units: int = 200,
    max_bytes: int = 2000,
    max_elapsed_ms: int = 5000,
) -> jev_watch.WatchBudget:
    return jev_watch.WatchBudget(
        max_requests=max_requests,
        max_input_units=max_input_units,
        max_bytes=max_bytes,
        max_elapsed_ms=max_elapsed_ms,
    )


def _make_spec(
    watch_id: str,
    *,
    question_pack: list[dict] | None = None,
    wake_predicate: dict | None = None,
    budget: jev_watch.WatchBudget | None = None,
    verify_order: bool = False,
) -> jev_watch.WatchSpec:
    return jev_watch.WatchSpec(
        watch_id=watch_id,
        principal="principal-a",
        scope="repo:test",
        evidence_source="log://events",
        question_pack=question_pack
        if question_pack is not None
        else [
            {
                "id": "q1",
                "type": "choice",
                "question": "Does the event match?",
                "criteria": {"yes": "Matches", "no": "Does not match"},
            }
        ],
        model=jev_adapter.DEFAULT_MODEL,
        rubric_version="v1",
        expires_utc=_future_utc(2),
        budget=budget if budget is not None else _make_budget(),
        subscriber=f"sub-{watch_id}",
        wake_predicate=wake_predicate if wake_predicate is not None else {"equals": "yes"},
        verify_order=verify_order,
    )


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response for offline urllib mocking."""

    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class TestW1AdapterStateAndNormalization(unittest.TestCase):
    """W1: live adapter state= call contract and JevDecision normalization."""

    def test_live_adapter_verify_order_choice_verified_without_type_error(self) -> None:
        seen_requests: list[dict] = []

        def fake_urlopen(req, timeout=5.0):
            body = json.loads(req.data.decode("utf-8"))
            seen_requests.append(body)
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": {"w1__q1": {"choice": "yes"}},
                    "usage": {"input_tokens": 11},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "watch_state.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w1", verify_order=True))

            with (
                mock.patch.object(jev_adapter, "is_configured", return_value=True),
                mock.patch.object(jev_adapter, "_get_api_key", return_value="dummy-test-key"),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-1",
                        "text": "deployment succeeded",
                    },
                    live=True,
                )

        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].verification_state, "verified")
        self.assertEqual(len(seen_requests), 2)
        for req_body in seen_requests:
            self.assertEqual(req_body["state"], {"text": "deployment succeeded"})

    def test_http_only_stub_exercises_real_ask_pack_path(self) -> None:
        http_calls = 0

        def fake_urlopen(req, timeout=5.0):
            nonlocal http_calls
            http_calls += 1
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["state"], {"text": "all checks green"})
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": {"w_http__q1": {"choice": "yes"}},
                    "usage": {"input_tokens": 13},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "watch_http_only.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w_http", verify_order=True))

            with (
                mock.patch.object(
                    jev_adapter,
                    "resolve_api_key",
                    return_value=("offline-fixture-key", "env"),
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 10,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-10",
                        "text": "all checks green",
                    },
                    live=True,
                )

        self.assertGreater(http_calls, 0)
        self.assertEqual([d.outcome for d in deliveries], ["match"])
        self.assertEqual(deliveries[0].verification_state, "verified")

    def test_unavailable_jev_decision_preserves_fallback_reason(self) -> None:
        decision = jev_adapter.JevDecision(
            status="unavailable",
            answer=None,
            requested_model=jev_adapter.DEFAULT_MODEL,
            answered_model=None,
            state_digest="abc",
            latency_ms=5,
            attempts=1,
            input_tokens=None,
            fallback_reason="auth_failed",
        )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "watch_state.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w1"))

            with mock.patch.object(jev_adapter, "ask_pack", return_value=decision):
                deliveries = svc.ingest_event(
                    {
                        "id": 2,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-2",
                        "text": "event body",
                    },
                    live=True,
                )

        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "unavailable")
        self.assertEqual(deliveries[0].verification_state, "auth_failed")

    def test_legacy_ask_pack_text_signature_mapping_response(self) -> None:
        captured: dict = {}

        def legacy_ask_pack(*, text, questions, model):
            captured["text"] = text
            captured["questions"] = questions
            captured["model"] = model
            return {"answers": {"w1__q1": {"value": "yes"}}}

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "watch_state.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w1"))

            with mock.patch.object(jev_adapter, "ask_pack", new=legacy_ask_pack):
                deliveries = svc.ingest_event(
                    {
                        "id": 3,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-3",
                        "text": "legacy payload",
                    },
                    live=True,
                )

        self.assertEqual(captured["text"], "legacy payload")
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].verification_state, "live")

    def test_ok_jev_decision_with_none_answer_abstains(self) -> None:
        decision = jev_adapter.JevDecision(
            status="ok",
            answer=None,
            requested_model=jev_adapter.DEFAULT_MODEL,
            answered_model=jev_adapter.DEFAULT_MODEL,
            state_digest="def",
            latency_ms=3,
            attempts=1,
            input_tokens=4,
            fallback_reason=None,
            verification_state="not_requested",
        )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "watch_state.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w1"))

            with mock.patch.object(jev_adapter, "ask_pack", return_value=decision):
                deliveries = svc.ingest_event(
                    {
                        "id": 4,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-4",
                        "text": "empty answer payload",
                    },
                    live=True,
                )

        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "abstain")


class TestW2OrderInvariantPredicateBinding(unittest.TestCase):
    """W2: predicate field/qid binding and declared question_pack fallback order."""

    def _two_question_pack(self) -> list[dict]:
        return [
            {
                "id": "q1",
                "type": "choice",
                "question": "Primary check",
                "criteria": {"yes": "Yes", "no": "No"},
            },
            {
                "id": "q2",
                "type": "choice",
                "question": "Secondary check",
                "criteria": {"yes": "Yes", "no": "No"},
            },
        ]

    def test_field_predicate_invariant_to_answer_order(self) -> None:
        answer_orders = [
            {"w2__q1": {"choice": "yes"}, "w2__q2": {"choice": "no"}},
            {"w2__q2": {"choice": "no"}, "w2__q1": {"choice": "yes"}},
        ]
        for idx, answers in enumerate(answer_orders, start=1):
            with tempfile.TemporaryDirectory() as tmp:
                svc = jev_watch.WatchService(Path(tmp) / "watch_state.json")
                svc.register(
                    _make_spec(
                        "w2",
                        question_pack=self._two_question_pack(),
                        wake_predicate={"field": "q1", "equals": "yes"},
                    )
                )
                deliveries = svc.ingest_event(
                    {
                        "id": idx,
                        "evidence_source": "log://events",
                        "evidence_revision": f"rev-{idx}",
                        "text": "signal text",
                    },
                    transport=lambda payload, ans=answers: {"answers": ans},
                )
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(deliveries[0].outcome, "match")
                self.assertEqual(deliveries[0].transition, "predicate_matched")

    def test_qid_predicate_swapped_order_matches(self) -> None:
        swapped = {"w2__q2": {"choice": "no"}, "w2__q1": {"choice": "yes"}}
        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "watch_state.json")
            svc.register(
                _make_spec(
                    "w2",
                    question_pack=self._two_question_pack(),
                    wake_predicate={"qid": "q1", "equals": "yes"},
                )
            )
            deliveries = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-qid",
                    "text": "signal text",
                },
                transport=lambda payload: {"answers": swapped},
            )
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "match")

    def test_missing_requested_field_abstains_with_missing_field(self) -> None:
        answers = {"w2__q1": {"choice": "yes"}, "w2__q2": {"choice": "no"}}
        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "watch_state.json")
            svc.register(
                _make_spec(
                    "w2",
                    question_pack=self._two_question_pack(),
                    wake_predicate={"field": "q_missing", "equals": "yes"},
                )
            )
            deliveries = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-miss",
                    "text": "signal text",
                },
                transport=lambda payload: {"answers": answers},
            )
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "abstain")
        self.assertEqual(deliveries[0].transition, "missing_field")

    def test_no_field_or_qid_uses_declared_question_pack_order(self) -> None:
        swapped = {"w2__q2": {"choice": "no"}, "w2__q1": {"choice": "yes"}}
        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "watch_state.json")
            svc.register(
                _make_spec(
                    "w2",
                    question_pack=self._two_question_pack(),
                    wake_predicate={"equals": "yes"},
                )
            )
            deliveries = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-order",
                    "text": "signal text",
                },
                transport=lambda payload: {"answers": swapped},
            )
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].transition, "predicate_matched")


class TestW3RegistrationOrderInvariantBatching(unittest.TestCase):
    """W3: partition coalesced watches by exact selected tile sequence."""

    def _run_with_order(
        self, order: tuple[jev_watch.WatchSpec, jev_watch.WatchSpec]
    ) -> tuple[dict[str, jev_watch.WakeDelivery], list[str], dict]:
        synthetic_tiles = [
            SimpleNamespace(path="doc.txt", start_line=1, end_line=1, text="A"),
            SimpleNamespace(path="doc.txt", start_line=2, end_line=2, text="B"),
        ]
        dispatched_texts: list[str] = []

        def fake_transport(payload: dict) -> dict:
            dispatched_texts.append(payload["text"])
            answers = {}
            for q in payload["questions"]:
                answers[q["id"]] = {"choice": "yes"}
            return {"answers": answers}

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "watch_state.json")
            for spec in order:
                svc.register(spec)
            with mock.patch.object(jev_tile_search, "tile_text", return_value=synthetic_tiles):
                deliveries = svc.ingest_event(
                    {
                        "id": 10,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-tiles",
                        "text": "A\nB",
                    },
                    transport=fake_transport,
                )
            metrics = svc.metrics_snapshot()
        return {d.watch_id: d for d in deliveries}, dispatched_texts, metrics

    def test_registration_order_invariant_per_watch_tile_slices(self) -> None:
        w_small = _make_spec("w_small", budget=_make_budget(max_bytes=1, max_input_units=10))
        w_large = _make_spec("w_large", budget=_make_budget(max_bytes=10, max_input_units=10))

        out_a, texts_a, _ = self._run_with_order((w_small, w_large))
        out_b, texts_b, _ = self._run_with_order((w_large, w_small))

        self.assertEqual(set(texts_a), {"A", "A\nB"})
        self.assertEqual(set(texts_b), {"A", "A\nB"})
        self.assertEqual(len(texts_a), 2)
        self.assertEqual(len(texts_b), 2)

        for by_id in (out_a, out_b):
            self.assertEqual(by_id["w_small"].outcome, "partial")
            self.assertEqual(by_id["w_small"].answer["coverage"]["covered_tiles"], 1)
            self.assertEqual(by_id["w_small"].answer["coverage"]["total_tiles"], 2)
            self.assertEqual(by_id["w_large"].outcome, "match")

        self.assertEqual(out_a["w_small"].outcome, out_b["w_small"].outcome)
        self.assertEqual(out_a["w_large"].outcome, out_b["w_large"].outcome)

    def test_identical_tile_sequences_still_coalesce(self) -> None:
        w1 = _make_spec("w1", budget=_make_budget(max_bytes=10, max_input_units=10))
        w2 = _make_spec("w2", budget=_make_budget(max_bytes=10, max_input_units=10))

        by_id, texts, metrics = self._run_with_order((w1, w2))

        self.assertEqual(texts, ["A\nB"])
        self.assertEqual(metrics["model_calls"], 1)
        self.assertEqual(metrics["coalesced_watches"], 2)
        self.assertEqual(by_id["w1"].outcome, "match")
        self.assertEqual(by_id["w2"].outcome, "match")


class TestAstraP1P2Fixes(unittest.TestCase):
    """Regression suite for Astra P1 #1..#6, P2 #1, and secret redaction."""

    def test_p1_1_verify_order_disagreement_abstains_never_matches(self) -> None:
        call_idx = 0

        def fake_urlopen(req, timeout=5.0):
            nonlocal call_idx
            call_idx += 1
            choice = "yes" if call_idx == 1 else "no"
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": {"w_dis__q1": {"choice": choice}},
                    "usage": {"input_tokens": 9},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p1_1_disagree.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w_dis", verify_order=True))
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-dis",
                        "text": "check status",
                    },
                    live=True,
                )

        self.assertEqual(call_idx, 2)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "abstain")
        self.assertNotEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].verification_state, "disagreed")

    def test_p1_1_verify_order_second_pass_timeout_unavailable_never_matches(self) -> None:
        call_idx = 0

        def fake_urlopen(req, timeout=5.0):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 2:
                raise TimeoutError("simulated pass2 timeout")
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": {"w_to__q1": {"choice": "yes"}},
                    "usage": {"input_tokens": 7},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p1_1_timeout.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w_to", verify_order=True))
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-to",
                        "text": "check status",
                    },
                    live=True,
                )

        self.assertEqual(call_idx, 2)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "unavailable")
        self.assertNotEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].verification_state, "second_transport_failed")

    def test_p1_2_global_jev_disabled_blocks_http_and_refunds_budget(self) -> None:
        http_calls = 0

        def fake_urlopen(req, timeout=5.0):
            nonlocal http_calls
            http_calls += 1
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": {"w_off__q1": {"choice": "yes"}},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p1_2.json",
                config_loader_fn=lambda: {
                    "jev": {"enabled": False, "live_hooks": {"watch_ingest": True}}
                },
            )
            svc.register(_make_spec("w_off", budget=_make_budget(max_requests=1)))
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-off",
                        "text": "should not send",
                    },
                    live=True,
                )
            info = svc.inspect("w_off")

        self.assertEqual(http_calls, 0)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "unavailable")
        self.assertEqual(deliveries[0].verification_state, "live_hook_disabled")
        assert info is not None
        self.assertEqual(info["usage"]["requests"], 0)
        self.assertEqual(info["usage"]["input_units"], 0)
        self.assertEqual(info["usage"]["bytes"], 0)
        self.assertEqual(info["usage"]["in_flight"], 0)

    def test_p1_3_different_principals_never_coalesce(self) -> None:
        calls: list[dict] = []

        def fake_transport(payload: dict) -> dict:
            calls.append(payload)
            return {
                "answers": {q["id"]: {"choice": "yes"} for q in payload["questions"]}
            }

        spec_a = jev_watch.WatchSpec(
            watch_id="alpha",
            principal="principal-a",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "beta__q1", "type": "choice", "question": "A?", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=_future_utc(2),
            budget=_make_budget(),
            subscriber="sub-a",
            wake_predicate={"field": "beta__q1", "equals": "yes"},
        )
        spec_b = jev_watch.WatchSpec(
            watch_id="alpha__beta",
            principal="principal-b",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "q1", "type": "choice", "question": "B?", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=_future_utc(2),
            budget=_make_budget(),
            subscriber="sub-b",
            wake_predicate={"field": "q1", "equals": "yes"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "p1_3_diff_principal.json")
            svc.register(spec_a)
            svc.register(spec_b)
            deliveries = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-prin",
                    "text": "shared bytes",
                },
                transport=fake_transport,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual({d.watch_id for d in deliveries}, {"alpha", "alpha__beta"})

    def test_p1_3_same_principal_prefix_collision_uses_indexed_wire_ids(self) -> None:
        captured_questions: list[dict] = []

        def fake_transport(payload: dict) -> dict:
            captured_questions.extend(payload["questions"])
            # Give alpha's question "no" and alpha__beta's question "yes".
            answers = {}
            for q in payload["questions"]:
                answers[q["id"]] = {"choice": "no" if q["question"] == "A?" else "yes"}
            return {"answers": answers}

        spec_a = jev_watch.WatchSpec(
            watch_id="alpha",
            principal="principal-a",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "beta__q1", "type": "choice", "question": "A?", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=_future_utc(2),
            budget=_make_budget(),
            subscriber="sub-a",
            wake_predicate={"field": "beta__q1", "equals": "yes"},
        )
        spec_b = jev_watch.WatchSpec(
            watch_id="alpha__beta",
            principal="principal-a",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "q1", "type": "choice", "question": "B?", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=_future_utc(2),
            budget=_make_budget(),
            subscriber="sub-b",
            wake_predicate={"field": "q1", "equals": "yes"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "p1_3_collision.json")
            svc.register(spec_a)
            svc.register(spec_b)
            deliveries = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-col",
                    "text": "shared bytes",
                },
                transport=fake_transport,
            )

        wire_ids = [q["id"] for q in captured_questions]
        self.assertEqual(wire_ids, ["w0_q0", "w1_q0"])
        by_id = {d.watch_id: d for d in deliveries}
        self.assertEqual(by_id["alpha"].outcome, "no_match")
        self.assertEqual(by_id["alpha__beta"].outcome, "match")
        self.assertNotIn("answers", by_id["alpha"].answer or {})
        self.assertNotIn("answers", by_id["alpha__beta"].answer or {})

    def test_p1_4_retry_limit_429_no_retry_when_max_requests_1(self) -> None:
        http_calls = 0

        def fake_urlopen(req, timeout=5.0):
            nonlocal http_calls
            http_calls += 1
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(b""),
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p1_4_429.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(
                _make_spec(
                    "w_429",
                    budget=jev_watch.WatchBudget(
                        max_requests=1,
                        max_input_units=200,
                        max_bytes=2000,
                        max_elapsed_ms=5000,
                        max_in_flight=1,
                        max_retries=0,
                    ),
                )
            )
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-429",
                        "text": "rate limit check",
                    },
                    live=True,
                )
            info = svc.inspect("w_429")

        self.assertEqual(http_calls, 1)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "unavailable")
        assert info is not None
        self.assertEqual(info["usage"]["requests"], 1)
        self.assertEqual(info["usage"]["retries"], 0)
        self.assertEqual(info["usage"]["in_flight"], 0)

    def test_p1_4_byte_limit_includes_newline_separator(self) -> None:
        t1 = SimpleNamespace(path="doc.txt", start_line=1, end_line=1, text="a" * 6000)
        t2 = SimpleNamespace(path="doc.txt", start_line=2, end_line=2, text="b" * 6001)
        # Combined with "\n" would be 12002 bytes, exceeding max_bytes=12001.
        dispatched_payloads: list[str] = []

        def fake_transport(payload: dict) -> dict:
            dispatched_payloads.append(payload["text"])
            return {"answers": {q["id"]: {"choice": "yes"} for q in payload["questions"]}}

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "p1_4_bytes.json")
            svc.register(
                _make_spec(
                    "w_bytes",
                    budget=_make_budget(max_bytes=12001, max_input_units=10000),
                )
            )
            with mock.patch.object(jev_tile_search, "tile_text", return_value=[t1, t2]):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-bytes",
                        "text": f"{t1.text}\n{t2.text}",
                    },
                    transport=fake_transport,
                )

        self.assertEqual(len(dispatched_payloads), 1)
        self.assertLessEqual(len(dispatched_payloads[0].encode("utf-8")), 12001)
        self.assertEqual(dispatched_payloads[0], t1.text)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "partial")

    def test_p1_5_expired_second_subgroup_does_not_dispatch_and_refunds(self) -> None:
        synthetic_tiles = [
            SimpleNamespace(path="doc.txt", start_line=1, end_line=1, text="A"),
            SimpleNamespace(path="doc.txt", start_line=2, end_line=2, text="B"),
        ]
        now_box = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)]
        expiry = (now_box[0] + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
        calls: list[str] = []

        def fake_transport(payload: dict) -> dict:
            calls.append(payload["text"])
            # Advance clock past expiry while subgroup 1 runs.
            now_box[0] = now_box[0] + timedelta(seconds=30)
            return {"answers": {q["id"]: {"choice": "yes"} for q in payload["questions"]}}

        spec1 = jev_watch.WatchSpec(
            watch_id="w_sub1",
            principal="principal-a",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "q1", "type": "choice", "question": "Q1", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=expiry,
            budget=_make_budget(max_bytes=1, max_input_units=10),
            subscriber="sub-1",
            wake_predicate={"equals": "yes"},
        )
        spec2 = jev_watch.WatchSpec(
            watch_id="w_sub2",
            principal="principal-a",
            scope="repo:test",
            evidence_source="log://events",
            question_pack=[{"id": "q1", "type": "choice", "question": "Q2", "criteria": {"yes": "y", "no": "n"}}],
            model=jev_adapter.DEFAULT_MODEL,
            rubric_version="v1",
            expires_utc=expiry,
            budget=_make_budget(max_bytes=10, max_input_units=10),
            subscriber="sub-2",
            wake_predicate={"equals": "yes"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "p1_5.json")
            svc.register(spec1)
            svc.register(spec2)
            with (
                mock.patch.object(jev_watch, "_utc_now", side_effect=lambda: now_box[0]),
                mock.patch.object(jev_tile_search, "tile_text", return_value=synthetic_tiles),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-exp-sub",
                        "text": "A\nB",
                    },
                    transport=fake_transport,
                )
            info2 = svc.inspect("w_sub2")

        self.assertEqual(len(calls), 1)
        by_id = {d.watch_id: d for d in deliveries}
        self.assertEqual(by_id["w_sub1"].outcome, "expired")
        self.assertEqual(by_id["w_sub1"].transition, "expired_after_dispatch")
        self.assertEqual(by_id["w_sub2"].outcome, "expired")
        self.assertEqual(by_id["w_sub2"].transition, "expired_before_dispatch")
        assert info2 is not None
        self.assertEqual(info2["usage"]["requests"], 0)
        self.assertEqual(info2["usage"]["input_units"], 0)
        self.assertEqual(info2["usage"]["bytes"], 0)
        self.assertEqual(info2["usage"]["in_flight"], 0)

    def test_p1_6_incomplete_read_releases_in_flight_via_transport_and_ask_pack(self) -> None:
        # Part A: direct transport raises http.client.IncompleteRead
        def failing_transport(payload: dict) -> dict:
            raise http.client.IncompleteRead(b"partial", 10)

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(Path(tmp) / "p1_6_transport.json")
            svc.register(_make_spec("w_ir_t", budget=_make_budget(max_requests=5)))
            d1 = svc.ingest_event(
                {
                    "id": 1,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-1",
                    "text": "first",
                },
                transport=failing_transport,
            )
            info1 = svc.inspect("w_ir_t")
            d2 = svc.ingest_event(
                {
                    "id": 2,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-2",
                    "text": "second",
                },
                transport=lambda payload: {
                    "answers": {q["id"]: {"choice": "yes"} for q in payload["questions"]}
                },
            )

        self.assertEqual(d1[0].outcome, "unavailable")
        self.assertIn("transport_error:", d1[0].verification_state)
        assert info1 is not None
        self.assertEqual(info1["usage"]["in_flight"], 0)
        self.assertEqual(d2[0].outcome, "match")

        # Part B: real ask_pack with mocked HTTP raising IncompleteRead
        def fake_urlopen_incomplete(req, timeout=5.0):
            raise http.client.IncompleteRead(b"trunc", 20)

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p1_6_live.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w_ir_l", budget=_make_budget(max_requests=5)))
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen_incomplete),
            ):
                d_live = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-ir-live",
                        "text": "first live",
                    },
                    live=True,
                )
            info_live = svc.inspect("w_ir_l")

        self.assertEqual(d_live[0].outcome, "unavailable")
        assert info_live is not None
        self.assertEqual(info_live["usage"]["in_flight"], 0)

    def test_p2_1_list_form_answers_verified(self) -> None:
        def fake_urlopen(req, timeout=5.0):
            return _FakeHTTPResponse(
                {
                    "model": jev_adapter.DEFAULT_MODEL,
                    "answers": [{"id": "w_list__q1", "choice": "yes"}],
                    "usage": {"input_tokens": 8},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = jev_watch.WatchService(
                Path(tmp) / "p2_1.json",
                config_loader_fn=_live_config_loader,
            )
            svc.register(_make_spec("w_list", verify_order=True))
            with (
                mock.patch.object(
                    jev_adapter, "resolve_api_key", return_value=("offline-key", "env")
                ),
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-list",
                        "text": "list shape",
                    },
                    live=True,
                )

        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].outcome, "match")
        self.assertEqual(deliveries[0].verification_state, "verified")

    def test_synthetic_canary_zero_leak_across_errors_repr_and_cli(self) -> None:
        env_canary = "SYNTHETIC_CANARY_NEVER_PRINT_9911"
        winreg_canary = "SYNTHETIC_CANARY_WINREG_9911"

        def failing_transport(payload: dict) -> dict:
            raise RuntimeError(
                f"Authorization: Bearer {env_canary}; reg={winreg_canary}"
            )

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "canary.json"
            with (
                mock.patch.dict(os.environ, {"JEV_API_KEY": env_canary}, clear=False),
                mock.patch.object(
                    jev_adapter, "_read_winreg_key", return_value=winreg_canary
                ),
            ):
                svc = jev_watch.WatchService(
                    state_path,
                    config_loader_fn=_live_config_loader,
                )
                svc.register(_make_spec("w_canary"))
                deliveries = svc.ingest_event(
                    {
                        "id": 1,
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-canary",
                        "text": "canary test",
                    },
                    transport=failing_transport,
                )
                self.assertEqual(len(deliveries), 1)
                d_repr = repr(deliveries[0])
                d_json = json.dumps(
                    {
                        "transition": deliveries[0].transition,
                        "verification_state": deliveries[0].verification_state,
                    }
                )
                # Also force CLI error output containing canary string.
                buf = io.StringIO()
                with (
                    mock.patch("sys.stdout", buf),
                    mock.patch.object(
                        jev_watch.WatchService,
                        "inspect",
                        side_effect=ValueError(
                            f"boom Authorization: Bearer {env_canary} {winreg_canary}"
                        ),
                    ),
                ):
                    rc = jev_watch.main(
                        ["--state", str(state_path), "inspect", "--watch-id", "w_canary"]
                    )
                cli_out = buf.getvalue()

        self.assertEqual(rc, 1)
        for blob in (d_repr, d_json, cli_out):
            self.assertNotIn(env_canary, blob)
            self.assertNotIn(winreg_canary, blob)


class TestW1WatchRoutingTelemetryAndDiagnostics(unittest.TestCase):
    """Tests for caller_scope, parent_event_id, telemetry preservation, and diagnostics."""

    def test_preserves_call_id_model_tokens_on_delivery_state_and_ledger(self) -> None:
        fake_decision = SimpleNamespace(
            status="ok",
            answer={"answers": {"w_tel__q1": {"choice": "yes"}}},
            call_id="call-watch-123",
            answered_model="jev-answered-v2",
            requested_model="jev-req-v1",
            input_tokens=42,
            output_tokens=17,
            attempts=1,
            verification_state="not_requested",
            fallback_reason=None,
        )
        captured_kwargs: dict = {}

        def fake_ask_pack(
            *,
            state,
            questions,
            model,
            caller_scope=None,
            verify_order=False,
            rubric_version=None,
            max_retries=None,
            parent_event_id=None,
        ):
            captured_kwargs.update(
                {
                    "caller_scope": caller_scope,
                    "parent_event_id": parent_event_id,
                }
            )
            return fake_decision

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watch_tel.json"
            ledger_path = Path(tmp) / "routing_ledger.jsonl"
            svc = jev_watch.WatchService(
                state_path,
                config_loader_fn=_live_config_loader,
                wake_callback=lambda d: {"status": "dispatched", "dispatch_id": "cb-1"},
                ledger_path=ledger_path,
            )
            svc.register(_make_spec("w_tel"))
            with mock.patch.object(jev_adapter, "ask_pack", new=fake_ask_pack):
                deliveries = svc.ingest_event(
                    {
                        "id": "ev-99",
                        "evidence_source": "log://events",
                        "evidence_revision": "rev-99",
                        "parent_event_id": "parent-ev-10",
                        "text": "deployment succeeded",
                    },
                    live=True,
                )

            self.assertEqual(captured_kwargs["caller_scope"], "jev_watch")
            self.assertEqual(captured_kwargs["parent_event_id"], "parent-ev-10")
            self.assertEqual(len(deliveries), 1)
            d = deliveries[0]
            self.assertEqual(d.call_id, "call-watch-123")
            self.assertEqual(d.model, "jev-answered-v2")
            self.assertEqual(d.input_tokens, 42)
            self.assertEqual(d.output_tokens, 17)

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            rec = persisted["deliveries"][d.delivery_id]
            self.assertEqual(rec["call_id"], "call-watch-123")
            self.assertEqual(rec["model"], "jev-answered-v2")
            self.assertEqual(rec["input_tokens"], 42)
            self.assertEqual(rec["output_tokens"], 17)

            ledger_entries = [
                json.loads(line)
                for line in ledger_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(ledger_entries), 1)
            self.assertEqual(ledger_entries[0]["event"], "wake_dispatch")
            self.assertEqual(ledger_entries[0]["call_id"], "call-watch-123")
            self.assertEqual(ledger_entries[0]["model"], "jev-answered-v2")
            self.assertEqual(ledger_entries[0]["input_tokens"], 42)
            self.assertEqual(ledger_entries[0]["output_tokens"], 17)

    def test_parent_event_id_defaults_to_event_id_and_mapping_telemetry_preserved(self) -> None:
        captured: dict = {}

        def fake_transport(payload: dict) -> dict:
            captured.update(payload)
            return {
                "answers": {"w_map__q1": {"choice": "yes"}},
                "call_id": "call-map-1",
                "model": "jev-map-model",
                "usage": {"input_tokens": 15, "output_tokens": 6},
            }

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watch_map.json"
            svc = jev_watch.WatchService(state_path)
            svc.register(_make_spec("w_map"))
            deliveries = svc.ingest_event(
                {
                    "id": 7,
                    "evidence_source": "log://events",
                    "evidence_revision": "rev-7",
                    "text": "check",
                },
                transport=fake_transport,
            )

            self.assertEqual(captured["caller_scope"], "jev_watch")
            self.assertEqual(captured["parent_event_id"], "7")
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(deliveries[0].call_id, "call-map-1")
            self.assertEqual(deliveries[0].model, "jev-map-model")
            self.assertEqual(deliveries[0].input_tokens, 15)
            self.assertEqual(deliveries[0].output_tokens, 6)

    def test_load_state_and_resolve_config_emit_warnings_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_json_path = Path(tmp) / "bad_json.json"
            bad_json_path.write_text("{not valid json", encoding="utf-8")
            with self.assertLogs(level="WARNING") as cm_json:
                svc_bad = jev_watch.WatchService(bad_json_path)
            self.assertTrue(any("load_state" in line for line in cm_json.output))
            self.assertEqual(svc_bad._diagnostics[0]["stage"], "load_state")

            non_dict_path = Path(tmp) / "non_dict.json"
            non_dict_path.write_text("[1, 2, 3]", encoding="utf-8")
            with self.assertLogs(level="WARNING") as cm_list:
                svc_list = jev_watch.WatchService(non_dict_path)
            self.assertTrue(any("expected dict JSON" in line for line in cm_list.output))
            self.assertEqual(svc_list._diagnostics[0]["stage"], "load_state")

            def bad_loader() -> dict:
                raise RuntimeError("Bearer secret-cfg-token failure")

            svc_cfg = jev_watch.WatchService(
                Path(tmp) / "cfg_state.json",
                config_loader_fn=bad_loader,
            )
            with self.assertLogs(level="WARNING") as cm_cfg:
                resolved = svc_cfg._resolve_config()
            self.assertEqual(resolved, {})
            self.assertTrue(any("resolve_config" in line for line in cm_cfg.output))
            self.assertFalse(any("secret-cfg-token" in line for line in cm_cfg.output))
            self.assertEqual(svc_cfg._diagnostics[-1]["stage"], "resolve_config")
            self.assertNotIn("secret-cfg-token", svc_cfg._diagnostics[-1]["error"])


if __name__ == "__main__":
    unittest.main()
