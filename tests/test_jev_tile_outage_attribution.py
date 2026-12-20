"""Regression tests for P0-A outage attribution in scripts/jev_tile_search.py.

Covers total outage (1, 2, and 4 tiles), partial coverage in both completion
orders ([ok, timeout] and [timeout, ok]), Stage-2 zoom failure attribution,
genuine abstention control, and healthy positive control. Uses unittest.TestCase
so both unittest and pytest run the suite without extra dependencies.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import tool_output_spooled_filter as spool_filter  # noqa: E402
from scripts import jev_tile_search as jts  # noqa: E402


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_noul_resp(rel_score: float, noise_score: float = 0.05, tokens: int = 80) -> _FakeResp:
    return _FakeResp(
        {
            "model": jts.DEFAULT_MODEL,
            "answers": {
                "has_relevant_match": {"noul": rel_score},
                "is_noise_only": {"noul": noise_score},
            },
            "usage": {"input_tokens": tokens},
        }
    )


def _failing_command_output(target_bytes: int, marker: str = "ERROR: build failed") -> str:
    header = f"command failed\nexit code: 1\n{marker}\n"
    line = "log line filler stdout stderr output 0123456789abcdef\n"
    reps = max(1, (target_bytes - len(header.encode("utf-8"))) // len(line.encode("utf-8")))
    text = header + (line * reps)
    return text


def _timeout_opener(req, timeout=5.0):  # noqa: ANN001, ARG001
    raise TimeoutError("timed out")


class TestJevTileOutageAttribution(unittest.TestCase):
    def _run_total_loss_case(self, target_bytes: int, expected_tiles: int) -> None:
        raw = _failing_command_output(target_bytes)
        tiles = jts.tile_text(raw, path="cmd.log")
        self.assertEqual(len(tiles), expected_tiles)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            res = jts.search_haystack(
                raw,
                "failure_root_cause",
                path="cmd.log",
                opener=_timeout_opener,
                live=True,
            )
            self.assertNotEqual(res.fallback_reason, "abstained_low_relevance")
            self.assertIn(res.fallback_reason, ("network_error", "timeout"))
            self.assertEqual(res.tiles_failed, expected_tiles)
            self.assertEqual(res.tiles_succeeded, 0)
            self.assertFalse(res.partial_coverage)
            self.assertIn(res.fallback_reason, res.failed_reasons)

            with tempfile.TemporaryDirectory() as tmpdir:
                out = spool_filter.filter_tool_output(
                    raw,
                    spool_dir=Path(tmpdir) / "spools",
                    ledger_path=Path(tmpdir) / "ledger.jsonl",
                    opener=_timeout_opener,
                    live=True,
                    log_ledger=False,
                )
                self.assertTrue(out["spooled"])
                self.assertNotEqual(out["source"], "jev")
                self.assertNotEqual(out["action"], "evict_to_graveyard")
                card = out["card"]
                self.assertIn("[SPOOL RECEIPT]", card)
                self.assertNotIn("evict_to_graveyard", card)
                self.assertNotIn("source=jev", card)

    def test_total_loss_1_tile(self) -> None:
        self._run_total_loss_case(6000, expected_tiles=1)

    def test_total_loss_2_tiles_15_5kb(self) -> None:
        self._run_total_loss_case(15500, expected_tiles=2)

    def test_total_loss_4_tiles_40kb(self) -> None:
        self._run_total_loss_case(40000, expected_tiles=4)

    def _run_partial_success_low_score(self, first_to_finish: str) -> jts.TileSearchResult:
        raw = ("TILE_ALPHA line\n" * 400) + ("TILE_BETA line\n" * 400)
        tiles = jts.tile_text(raw, path="partial.log")
        self.assertEqual(len(tiles), 2)

        gate = threading.Event()

        def _opener(req, timeout=5.0):  # noqa: ANN001, ARG001
            body = json.loads(req.data.decode("utf-8"))
            tile_id = body.get("state", {}).get("tile_id", "")
            is_first_tile = tile_id == "t0001"
            if first_to_finish == "ok":
                if not is_first_tile:
                    gate.wait(timeout=2.0)
                    raise TimeoutError("timed out")
                resp = _make_noul_resp(0.05, noise_score=0.9)
                gate.set()
                return resp
            else:
                if is_first_tile:
                    gate.wait(timeout=2.0)
                    return _make_noul_resp(0.05, noise_score=0.9)
                gate.set()
                raise TimeoutError("timed out")

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            return jts.search_haystack(
                raw,
                "nonexistent_needle_xyz",
                path="partial.log",
                opener=_opener,
                live=True,
                abstention_threshold=0.3,
            )

    def test_partial_success_low_score_order_invariant(self) -> None:
        res_ok_first = self._run_partial_success_low_score("ok")
        res_timeout_first = self._run_partial_success_low_score("timeout")

        for res in (res_ok_first, res_timeout_first):
            self.assertEqual(res.tiles_failed, 1)
            self.assertEqual(res.tiles_succeeded, 1)
            self.assertTrue(res.partial_coverage)
            self.assertIn(res.fallback_reason, ("network_error", "timeout"))
            self.assertNotEqual(res.fallback_reason, "abstained_low_relevance")
            self.assertIn(res.fallback_reason, res.failed_reasons)

        self.assertEqual(res_ok_first.status, res_timeout_first.status)
        self.assertEqual(res_ok_first.fallback_reason, res_timeout_first.fallback_reason)
        self.assertEqual(res_ok_first.tiles_failed, res_timeout_first.tiles_failed)
        self.assertEqual(res_ok_first.tiles_succeeded, res_timeout_first.tiles_succeeded)
        self.assertEqual(res_ok_first.partial_coverage, res_timeout_first.partial_coverage)

    def _run_partial_success_matching_tile(self, first_to_finish: str) -> jts.TileSearchResult:
        raw = ("MATCH_NEEDLE root cause\n" + ("alpha filler\n" * 600)) + ("beta filler\n" * 600)
        tiles = jts.tile_text(raw, path="match.log")
        self.assertEqual(len(tiles), 2)

        gate = threading.Event()

        def _opener(req, timeout=5.0):  # noqa: ANN001, ARG001
            body = json.loads(req.data.decode("utf-8"))
            tile_id = body.get("state", {}).get("tile_id", "")
            text = body.get("state", {}).get("text", "")
            # Stage 2 sub-tile ids look like "t0001.t0001".
            if "." in tile_id:
                score = 0.92 if "MATCH_NEEDLE" in text else 0.1
                return _make_noul_resp(score, noise_score=0.05)

            is_first_tile = tile_id == "t0001"
            if first_to_finish == "ok":
                if not is_first_tile:
                    gate.wait(timeout=2.0)
                    raise TimeoutError("timed out")
                resp = _make_noul_resp(0.95, noise_score=0.05)
                gate.set()
                return resp
            else:
                if is_first_tile:
                    gate.wait(timeout=2.0)
                    return _make_noul_resp(0.95, noise_score=0.05)
                gate.set()
                raise TimeoutError("timed out")

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            return jts.search_haystack(
                raw,
                "MATCH_NEEDLE root cause",
                path="match.log",
                opener=_opener,
                live=True,
                threshold=0.5,
                abstention_threshold=0.3,
            )

    def test_partial_success_matching_tile_order_invariant(self) -> None:
        res_ok_first = self._run_partial_success_matching_tile("ok")
        res_timeout_first = self._run_partial_success_matching_tile("timeout")

        for res in (res_ok_first, res_timeout_first):
            self.assertEqual(res.status, "ok")
            self.assertFalse(res.abstained)
            self.assertTrue(res.citations)
            self.assertEqual(res.tiles_failed, 1)
            self.assertGreaterEqual(res.tiles_succeeded, 1)
            self.assertTrue(res.partial_coverage)
            self.assertIn(res.fallback_reason, ("network_error", "timeout"))
            self.assertIn(res.fallback_reason, res.failed_reasons)

        self.assertEqual(res_ok_first.tiles_failed, res_timeout_first.tiles_failed)
        self.assertEqual(res_ok_first.tiles_succeeded, res_timeout_first.tiles_succeeded)
        self.assertEqual(res_ok_first.partial_coverage, res_timeout_first.partial_coverage)
        self.assertEqual(res_ok_first.fallback_reason, res_timeout_first.fallback_reason)
        self.assertEqual(
            [c.format() for c in res_ok_first.citations],
            [c.format() for c in res_timeout_first.citations],
        )

    def test_stage2_timeout_recorded_as_partial_coverage(self) -> None:
        raw = ("filler line\n" * 60) + "ROOT_CAUSE_NEEDLE: boom\n" + ("filler line\n" * 60)

        def _opener(req, timeout=5.0):  # noqa: ANN001, ARG001
            body = json.loads(req.data.decode("utf-8"))
            tile_id = body.get("state", {}).get("tile_id", "")
            if "." in tile_id:
                raise TimeoutError("timed out")
            return _make_noul_resp(0.95, noise_score=0.05)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            res = jts.search_haystack(
                raw,
                "ROOT_CAUSE_NEEDLE",
                path="stage2.log",
                opener=_opener,
                live=True,
                max_chars=2500,
                overlap_chars=100,
            )

        self.assertEqual(res.status, "ok")
        self.assertGreater(res.tiles_failed, 0)
        self.assertGreater(res.tiles_succeeded, 0)
        self.assertTrue(res.partial_coverage)
        self.assertIn(res.fallback_reason, ("network_error", "timeout"))
        self.assertIn(res.fallback_reason, res.failed_reasons)
        self.assertTrue(res.citations)

    def test_genuine_abstention_control(self) -> None:
        raw = "completely boring filler line\n" * 30

        def _opener(req, timeout=5.0):  # noqa: ANN001, ARG001
            return _make_noul_resp(0.05, noise_score=0.95)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            res = jts.search_haystack(
                raw,
                "quantum entanglement",
                path="boring.txt",
                opener=_opener,
                live=True,
                abstention_threshold=0.3,
            )

        self.assertEqual(res.status, "no_match")
        self.assertTrue(res.abstained)
        self.assertEqual(res.fallback_reason, "abstained_low_relevance")
        self.assertEqual(res.citations, [])
        self.assertEqual(res.tiles_failed, 0)
        self.assertEqual(res.tiles_succeeded, 1)
        self.assertFalse(res.partial_coverage)
        self.assertEqual(res.failed_reasons, [])

    def test_healthy_positive_control(self) -> None:
        raw = ("filler line\n" * 20) + "ROOT_CAUSE_NEEDLE: pool exhausted\n" + ("filler line\n" * 20)

        def _opener(req, timeout=5.0):  # noqa: ANN001, ARG001
            body = json.loads(req.data.decode("utf-8"))
            text = body.get("state", {}).get("text", "")
            score = 0.96 if "ROOT_CAUSE_NEEDLE" in text else 0.05
            return _make_noul_resp(score, noise_score=0.05)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
            res = jts.search_haystack(
                raw,
                "pool exhausted",
                path="healthy.log",
                opener=_opener,
                live=True,
                max_chars=450,
                overlap_chars=60,
            )

        self.assertEqual(res.status, "ok")
        self.assertFalse(res.abstained)
        self.assertTrue(res.citations)
        self.assertTrue(res.citations[0].format().startswith("healthy.log:L"))
        self.assertEqual(res.tiles_failed, 0)
        self.assertGreater(res.tiles_succeeded, 0)
        self.assertFalse(res.partial_coverage)
        self.assertEqual(res.failed_reasons, [])
        self.assertIsNone(res.fallback_reason)

    def test_empty_and_malformed_answer_maps_rejected_and_never_evict(self) -> None:
        """#29: empty `{}` / `{"answers": {}}` / malformed answer maps fail closed and never evict."""
        raw = _failing_command_output(15500, marker="AssertionError: critical failure")
        tiles = jts.tile_text(raw, path="malformed.log")
        expected_tiles = len(tiles)
        self.assertEqual(expected_tiles, 2)

        bad_payloads = [
            {},
            {"answers": {}},
            {"model": jts.DEFAULT_MODEL, "answers": {}},
            {"model": jts.DEFAULT_MODEL, "answers": {"has_relevant_match": {"noul": "not-a-number"}}},
            {"model": jts.DEFAULT_MODEL, "answers": {"has_relevant_match": {"noul": True}}},
            {"model": jts.DEFAULT_MODEL, "answers": {"has_relevant_match": {"noul": 1.5}}},
            {"model": jts.DEFAULT_MODEL, "answers": {"is_noise_only": {"noul": 0.9}}},
        ]

        for payload in bad_payloads:
            def _bad_opener(req, timeout=5.0, _p=payload):  # noqa: ANN001, ARG001
                return _FakeResp(_p)

            with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-dummy-key"}):
                res = jts.search_haystack(
                    raw,
                    "failure_root_cause",
                    path="malformed.log",
                    opener=_bad_opener,
                    live=True,
                )
                self.assertNotEqual(res.status, "ok")
                self.assertEqual(res.tiles_failed, expected_tiles)
                self.assertEqual(res.tiles_succeeded, 0)
                self.assertTrue(res.failure_reasons)
                self.assertTrue(
                    any("invalid_response" in r for r in res.failure_reasons),
                    f"expected invalid_response in {res.failure_reasons!r} for {payload!r}",
                )
                self.assertEqual(res.failure_reasons, res.failed_reasons)
                self.assertEqual(res.to_dict()["failure_reasons"], res.failed_reasons)

                with tempfile.TemporaryDirectory() as tmpdir:
                    out = spool_filter.filter_tool_output(
                        raw,
                        spool_dir=Path(tmpdir) / "spools",
                        ledger_path=Path(tmpdir) / "ledger.jsonl",
                        opener=_bad_opener,
                        live=True,
                        log_ledger=False,
                    )
                    self.assertNotEqual(out["source"], "jev")
                    self.assertNotEqual(out["action"], "evict_to_graveyard")
                    self.assertTrue(
                        any("invalid_response" in r for r in out["failure_reasons"]),
                        f"expected invalid_response in {out['failure_reasons']!r} for {payload!r}",
                    )


if __name__ == "__main__":
    unittest.main()
