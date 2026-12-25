"""Offline unit tests for scripts/jev_adapter.py.

Uses only stdlib unittest + unittest.mock. Zero network, zero real API keys.
"""

from __future__ import annotations

import http.client
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import error as urllib_error
from urllib import parse as urllib_parse

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_adapter  # noqa: E402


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


def _make_http_error(code: int, body: str = "{}", headers: dict | None = None) -> urllib_error.HTTPError:
    return urllib_error.HTTPError(
        url="https://api.example.invalid/v1/systemone",
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _ok_systemone_payload(model: str = "jev-1.16.0", answers: list | None = None) -> dict:
    return {
        "model": model,
        "usage": {"input_tokens": 42},
        "answers": answers
        if answers is not None
        else [
            {"id": "q1", "type": "noul", "probability": 0.85},
            {"id": "q2", "type": "choice", "probabilities": {"a": 0.8, "b": 0.2}},
        ],
    }


class _IsolatedEnvTestCase(unittest.TestCase):
    """Base test case that blocks Windows registry and local config key leakage."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp_home = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_home.cleanup)
        self._tmp_home_path = Path(self._tmp_home.name)
        winreg_patcher = mock.patch.object(jev_adapter, "_read_winreg_key", return_value=None)
        self._mock_winreg = winreg_patcher.start()
        self.addCleanup(winreg_patcher.stop)
        local_cfg_patcher = mock.patch.object(
            jev_adapter,
            "LOCAL_CONFIG_PATH",
            self._tmp_home_path / ".ops" / "fractalpus.local.json",
        )
        local_cfg_patcher.start()
        self.addCleanup(local_cfg_patcher.stop)


class TestIsConfigured(_IsolatedEnvTestCase):
    def test_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(jev_adapter.is_configured())

    def test_whitespace_only(self):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "   \t\n  "}, clear=True):
            self.assertFalse(jev_adapter.is_configured())

    def test_bom_only(self):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "\ufeff\ufeff   "}, clear=True):
            self.assertFalse(jev_adapter.is_configured())

    def test_valid_key(self):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-fake-key-123"}, clear=True):
            self.assertTrue(jev_adapter.is_configured())


class TestStateDigest(unittest.TestCase):
    def test_deterministic_for_reordered_keys(self):
        a = {"z": 1, "a": {"y": 2, "x": 3}}
        b = {"a": {"x": 3, "y": 2}, "z": 1}
        self.assertEqual(jev_adapter.compute_state_digest(a), jev_adapter.compute_state_digest(b))

    def test_sensitive_to_value_changes(self):
        a = {"k": "v1"}
        b = {"k": "v2"}
        self.assertNotEqual(jev_adapter.compute_state_digest(a), jev_adapter.compute_state_digest(b))


class TestRequestHygiene(_IsolatedEnvTestCase):
    def _validate(self, payload):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("urllib.request.urlopen") as m_open:
                res = jev_adapter.ask_pack(
                    payload,
                    questions=[{"id": "q1", "type": "noul", "prompt": "?"}],
                    emit_receipt=False,
                )
                m_open.assert_not_called()
                return res

    def test_rejects_nan(self):
        res = self._validate({"x": math.nan})
        self.assertEqual(res.status, "invalid")

    def test_rejects_infinity(self):
        res = self._validate({"x": math.inf})
        self.assertEqual(res.status, "invalid")

    def test_rejects_neg_infinity(self):
        res = self._validate({"x": -math.inf})
        self.assertEqual(res.status, "invalid")

    def test_rejects_deep_nesting(self):
        obj: dict = {"leaf": 1}
        for _ in range(70):
            obj = {"n": obj}
        res = self._validate(obj)
        self.assertEqual(res.status, "invalid")

    def test_rejects_oversized_body(self):
        big = {"blob": "a" * (32 * 1024 * 1024 + 16)}
        res = self._validate(big)
        self.assertEqual(res.status, "invalid")


class TestAskPackHappyPathAndCache(_IsolatedEnvTestCase):
    def test_happy_path_and_digest_cache_hit(self):
        seen_requests = []
        cache: dict = {}

        def fake_urlopen(req, timeout=None):
            seen_requests.append(req)
            return _FakeHTTPResponse(json.dumps(_ok_systemone_payload()))

        state = {"task": "route", "score": 0.5}
        questions = [
            {"id": "q1", "type": "noul", "prompt": "Is valid?"},
            {"id": "q2", "type": "choice", "criteria": ["a", "b"], "prompt": "Pick one"},
        ]
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-bearer-token"}, clear=True):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                r1 = jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False)
                r2 = jev_adapter.ask_pack(state, questions=questions, cache=cache, emit_receipt=False)

        self.assertEqual(len(seen_requests), 1, "Second call with same digest should hit cache")
        req = seen_requests[0]
        self.assertTrue(req.full_url.endswith("/v1/systemone"))
        self.assertEqual(req.get_method(), "POST")
        auth = req.get_header("Authorization") or req.headers.get("Authorization")
        self.assertEqual(auth, "Bearer fake-bearer-token")
        sent_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(sent_body.get("model"), "jev-1.16.0")

        self.assertEqual(r1.status, "ok")
        self.assertEqual(r1.answered_model, "jev-1.16.0")
        self.assertEqual(r1.input_tokens, 42)
        self.assertEqual(r1.state_digest, jev_adapter.compute_state_digest(state))
        self.assertEqual(r2.state_digest, r1.state_digest)


class TestMissingApiKey(_IsolatedEnvTestCase):
    def test_missing_api_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("urllib.request.urlopen") as m_open:
                res = jev_adapter.ask_pack(
                    {"k": 1},
                    questions=[{"id": "q1", "type": "noul", "prompt": "?"}],
                    emit_receipt=False,
                )
                m_open.assert_not_called()
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "missing_api_key")


class TestHTTPErrorsAndRetries(_IsolatedEnvTestCase):
    def _run_with_side_effect(self, side_effect, **kwargs):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("time.sleep") as m_sleep:
                with mock.patch("urllib.request.urlopen", side_effect=side_effect) as m_open:
                    kwargs.setdefault("emit_receipt", False)
                    res = jev_adapter.ask_pack(
                        {"err_case": id(side_effect)},
                        questions=[{"id": "q1", "type": "noul", "prompt": "?"}],
                        **kwargs,
                    )
                    return res, m_open.call_count, m_sleep.call_args_list

    def test_client_errors_no_retry_invalid(self):
        for code in (400, 413, 415, 422):
            with self.subTest(code=code):
                res, calls, _ = self._run_with_side_effect([_make_http_error(code)])
                self.assertEqual(calls, 1)
                self.assertEqual(res.status, "invalid")

    def test_401_no_retry_auth_failed(self):
        res, calls, _ = self._run_with_side_effect([_make_http_error(401)])
        self.assertEqual(calls, 1)
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "auth_failed")

    def test_429_retries_with_retry_after_and_exhausts(self):
        err = _make_http_error(429, headers={"Retry-After": "2"})
        res, calls, sleeps = self._run_with_side_effect([err, err, err, err, err])
        self.assertGreater(calls, 1)
        self.assertTrue(len(sleeps) >= 1)
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "http_429")

    def test_529_retries_with_backoff_and_exhausts(self):
        err = _make_http_error(529)
        res, calls, sleeps = self._run_with_side_effect([err, err, err, err, err])
        self.assertGreater(calls, 1)
        self.assertTrue(len(sleeps) >= 1)
        self.assertEqual(res.status, "unavailable")

    def test_network_urlerror_and_timeout(self):
        for exc in (urllib_error.URLError("dns failure"), TimeoutError("timed out")):
            with self.subTest(exc=type(exc).__name__):
                res, _, _ = self._run_with_side_effect([exc, exc, exc, exc, exc])
                self.assertEqual(res.status, "unavailable")

    def test_incomplete_read_returns_unavailable(self):
        exc = http.client.IncompleteRead(b"partial")
        res, calls, _ = self._run_with_side_effect([exc])
        self.assertEqual(calls, 1)
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "network_error")

    def test_max_retries_zero_makes_strictly_one_call_on_429(self):
        err = _make_http_error(429, headers={"Retry-After": "1"})
        res, calls, sleeps = self._run_with_side_effect([err, err, err], max_retries=0)
        self.assertEqual(calls, 1)
        self.assertEqual(res.attempts, 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "http_429")

    def test_negative_max_retries_clamps_to_zero_on_429(self):
        err = _make_http_error(429, headers={"Retry-After": "1"})
        res, calls, sleeps = self._run_with_side_effect([err, err, err], max_retries=-2)
        self.assertEqual(calls, 1)
        self.assertEqual(res.attempts, 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(res.status, "unavailable")
        self.assertEqual(res.fallback_reason, "http_429")


class TestResponseValidation(_IsolatedEnvTestCase):
    def _ask_with_raw(self, raw_body: str):
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw_body)):
                return jev_adapter.ask_pack(
                    {"resp_case": hash(raw_body)},
                    questions=[{"id": "q1", "type": "noul", "prompt": "?"}],
                    emit_receipt=False,
                )

    def test_missing_model_is_invalid(self):
        res = self._ask_with_raw(json.dumps({"usage": {"input_tokens": 1}, "answers": []}))
        self.assertEqual(res.status, "invalid")

    def test_non_finite_float_is_invalid(self):
        res = self._ask_with_raw('{"model":"jev-1.16.0","answers":[{"id":"q1","probability":NaN}]}')
        self.assertEqual(res.status, "invalid")

    def test_probability_out_of_range_is_invalid(self):
        for bad_p in (-0.1, 1.2):
            with self.subTest(p=bad_p):
                body = json.dumps({"model": "jev-1.16.0", "answers": [{"id": "q1", "probability": bad_p}]})
                res = self._ask_with_raw(body)
                self.assertEqual(res.status, "invalid")


class TestAgentNativeHelpers(_IsolatedEnvTestCase):
    def test_check_companion_noul(self):
        self.assertEqual(jev_adapter.check_companion_noul(0.85), "yes")
        self.assertEqual(jev_adapter.check_companion_noul(0.15), "no")
        self.assertEqual(jev_adapter.check_companion_noul(0.50), "uncertain")

    def test_choice_separation(self):
        p_max, ratio = jev_adapter.choice_separation({"a": 0.75, "b": 0.25})
        self.assertAlmostEqual(p_max, 0.75)
        self.assertAlmostEqual(ratio, 3.0)

        p_max_zero, ratio_zero = jev_adapter.choice_separation({"a": 1.0, "b": 0.0})
        self.assertAlmostEqual(p_max_zero, 1.0)
        self.assertIsNone(ratio_zero)

    def test_score_mad_confidence_unimodal_vs_bimodal(self):
        unimodal = jev_adapter.score_mad_confidence([0.0, 0.0, 1.0, 0.0, 0.0])
        bimodal = jev_adapter.score_mad_confidence([0.5, 0.0, 0.0, 0.0, 0.5])
        self.assertGreater(unimodal, bimodal)

    def test_verify_order_flags_disagreement(self):
        responses = [
            _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 10},
                        "answers": [{"id": "q1", "type": "choice", "probabilities": {"a": 0.9, "b": 0.1}}],
                    }
                )
            ),
            _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 10},
                        "answers": [{"id": "q1", "type": "choice", "probabilities": {"a": 0.1, "b": 0.9}}],
                    }
                )
            ),
        ]
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("urllib.request.urlopen", side_effect=responses):
                res = jev_adapter.ask_pack(
                    {"order_test": 1},
                    questions=[{"id": "q1", "type": "choice", "criteria": ["a", "b"], "prompt": "?"}],
                    verify_order=True,
                    emit_receipt=False,
                )
        self.assertIsNotNone(res.answer)
        self.assertTrue(res.answer.get("review_needed"))


class TestListModels(_IsolatedEnvTestCase):
    def test_list_models_mocked_get(self):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return _FakeHTTPResponse(json.dumps({"data": [{"id": "jev-1.16.0"}]}))

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = jev_adapter.list_models()

        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].full_url.endswith("/v1/models"))
        self.assertEqual(seen[0].get_method(), "GET")
        self.assertIn("jev-1.16.0", json.dumps(res))


class TestClassifyRoutingFallback(unittest.TestCase):
    def test_merge_on_ok_vs_fallback_on_unavailable(self):
        local = {"route": "default", "confidence": 0.5}
        ok_decision = jev_adapter.JevDecision(
            status="ok",
            answer={"model": "jev-1.16.0", "answers": [{"id": "q1", "probability": 0.9}]},
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="abc",
            latency_ms=10,
            attempts=1,
            input_tokens=5,
            fallback_reason=None,
        )
        merged = jev_adapter.classify_routing_fallback(ok_decision, local)
        self.assertEqual(merged.get("jev_status"), "ok")
        self.assertEqual(merged.get("routing_source"), "jev")

        unavail_decision = jev_adapter.JevDecision(
            status="unavailable",
            answer=None,
            requested_model="jev-1.16.0",
            answered_model=None,
            state_digest="abc",
            latency_ms=0,
            attempts=0,
            input_tokens=None,
            fallback_reason="missing_api_key",
        )
        fell_back = jev_adapter.classify_routing_fallback(unavail_decision, local)
        self.assertEqual(fell_back.get("route"), "default")
        self.assertEqual(fell_back.get("jev_status"), "unavailable")
        self.assertEqual(fell_back.get("jev_fallback_reason"), "missing_api_key")
        self.assertEqual(fell_back.get("routing_source"), "local")


class TestCLIDryRun(_IsolatedEnvTestCase):
    def test_cli_dry_run_default_no_network(self):
        script = SCRIPTS_DIR / "jev_adapter.py"
        env = {k: v for k, v in os.environ.items() if k not in ("JEV_API_KEY", "JEV_API_KEY_FILE")}
        env["HOME"] = str(self._tmp_home_path)
        env["USERPROFILE"] = str(self._tmp_home_path)
        proc = subprocess.run(
            [sys.executable, str(script), "--dry-run"],
            capture_output=True,
            text=True,
            cwd=str(self._tmp_home_path),
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("dry", (proc.stdout + proc.stderr).lower())


class TestKeyResolutionAndCLI(_IsolatedEnvTestCase):
    def test_key_resolution_priority_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_key_file = tmp_path / "env_key.txt"
            env_key_file.write_text("\ufefffrom-env-file-key\n", encoding="utf-8")

            local_key_file = tmp_path / "local_key.txt"
            local_key_file.write_text("from-local-config-key\n", encoding="utf-8")

            ops_dir = tmp_path / ".ops"
            ops_dir.mkdir(parents=True, exist_ok=True)
            local_cfg = ops_dir / "fractalpus.local.json"
            local_cfg.write_text(json.dumps({"jev_key_file": str(local_key_file)}), encoding="utf-8")

            # (a) env wins over env_file and local_config
            with mock.patch.dict(
                os.environ,
                {"JEV_API_KEY": "from-env-key", "JEV_API_KEY_FILE": str(env_key_file)},
                clear=True,
            ):
                key, source = jev_adapter.resolve_api_key(local_config_path=local_cfg)
                self.assertEqual(key, "from-env-key")
                self.assertEqual(source, "env")

            # (b) env_file wins over local_config
            with mock.patch.dict(
                os.environ,
                {"JEV_API_KEY_FILE": str(env_key_file)},
                clear=True,
            ):
                key, source = jev_adapter.resolve_api_key(local_config_path=local_cfg)
                self.assertEqual(key, "from-env-file-key")
                self.assertEqual(source, "env_file")

            # (c) local_config used when env and env_file unset
            with mock.patch.dict(os.environ, {}, clear=True):
                key, source = jev_adapter.resolve_api_key(local_config_path=local_cfg)
                self.assertEqual(key, "from-local-config-key")
                self.assertEqual(source, "local_config")

            # (d) none when all absent
            local_cfg.unlink()
            with mock.patch.dict(os.environ, {}, clear=True):
                key, source = jev_adapter.resolve_api_key(local_config_path=local_cfg)
                self.assertTrue(key is None, "expected no resolved API key")
                self.assertEqual(source, "none")

    def test_configure_key_from_file_does_not_leak_secret(self):
        secret_value = "FAKE_TEST_SECRET_DO_NOT_PRINT_987654"
        script = SCRIPTS_DIR / "jev_adapter.py"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            key_file = tmp_path / "fake_key.txt"
            key_file.write_text(f"\ufeff{secret_value}\n", encoding="utf-8")

            env = {k: v for k, v in os.environ.items() if k not in ("JEV_API_KEY", "JEV_API_KEY_FILE")}
            env["HOME"] = str(tmp_path)
            env["USERPROFILE"] = str(tmp_path)
            proc = subprocess.run(
                [sys.executable, str(script), "configure-key", "--from-file", str(key_file)],
                capture_output=True,
                text=True,
                cwd=str(tmp_path),
                env=env,
                timeout=15,
            )
            combined = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, msg=combined)
            self.assertNotIn(secret_value, combined)
            self.assertIn("configured", combined.lower())

    def test_status_subcommand_no_secret_leak(self):
        secret_value = "FAKE_STATUS_SECRET_SHOULD_NEVER_PRINT"
        script = SCRIPTS_DIR / "jev_adapter.py"
        env = {k: v for k, v in os.environ.items() if k != "JEV_API_KEY_FILE"}
        env["JEV_API_KEY"] = secret_value
        env["HOME"] = str(self._tmp_home_path)
        env["USERPROFILE"] = str(self._tmp_home_path)
        proc = subprocess.run(
            [sys.executable, str(script), "status"],
            capture_output=True,
            text=True,
            cwd=str(self._tmp_home_path),
            env=env,
            timeout=15,
        )
        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=combined)
        self.assertNotIn(secret_value, combined)
        self.assertIn("jev-1.16.0", combined)
        self.assertIn("env", combined)


class _FakeDoneAuditResponse:
    def __init__(self, body: bytes):
        self._body = body
        self.headers = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestDoneAuditCalibration(_IsolatedEnvTestCase):
    def test_build_done_audit_questions(self):
        qs = jev_adapter.build_done_audit_questions()
        ids = {q["id"] for q in qs}
        self.assertEqual(ids, {"claims_match_receipts", "unit_only_claiming_live", "evidence_sufficient"})
        for q in qs:
            self.assertEqual(q["type"], "noul")

    def test_mask_receipt_evidence_does_not_mutate_input(self):
        payload = {"status": "completed", "tests": {"exit_code": 0}, "pr_url": "https://example.com/1"}
        masked = jev_adapter.mask_receipt_evidence(payload)
        self.assertEqual(masked["status"], "completed")
        self.assertEqual(masked["tests"], "[MASKED_RECEIPT]")
        self.assertEqual(masked["pr_url"], "[MASKED_RECEIPT]")
        self.assertEqual(payload["tests"], {"exit_code": 0})

    def test_audit_done_receipt_payload_dry_run(self):
        res = jev_adapter.audit_done_receipt_payload({"status": "completed"})
        self.assertEqual(res["gate"], "done_audit")
        self.assertEqual(res["mode"], "dry_run")
        self.assertFalse(res["jev_invoked"])
        self.assertEqual(res["claims_abstention"], "uncertain")

    def test_audit_done_receipt_payload_causal_mask_and_abstention(self):
        calls = []

        def fake_opener(req, timeout=5.0):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body)
            is_masked = body["state"]["done_json"].get("tests") == "[MASKED_RECEIPT]"
            resp = {
                "model": "jev-1.16.0",
                "answers": {
                    "claims_match_receipts": {"noul": 0.05 if is_masked else 0.92},
                    "unit_only_claiming_live": {"noul": 0.04},
                    "evidence_sufficient": {"noul": 0.20 if is_masked else 0.85},
                },
                "usage": {"input_tokens": 100},
            }
            return _FakeDoneAuditResponse(json.dumps(resp).encode("utf-8"))

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"}, clear=True):
            res = jev_adapter.audit_done_receipt_payload(
                {"status": "completed", "tests": {"exit_code": 0, "passed": 10}},
                live=True,
                transport=fake_opener,
                check_causal_mask=True,
                emit_receipt=False,
            )
        self.assertEqual(len(calls), 2)
        self.assertTrue(res["claims_match_receipts"])
        self.assertEqual(res["claims_abstention"], "yes")
        self.assertTrue(res["evidence_sufficient"])
        self.assertTrue(res["causal_mask"]["passed"])
        self.assertAlmostEqual(res["causal_mask"]["drop"], 0.87, places=2)

    def test_audit_done_receipt_payload_low_evidence_abstains(self):
        def fake_opener(req, timeout=5.0):
            resp = {
                "model": "jev-1.16.0",
                "answers": {
                    "claims_match_receipts": {"noul": 0.90},
                    "unit_only_claiming_live": {"noul": 0.05},
                    "evidence_sufficient": {"noul": 0.20},
                },
            }
            return _FakeDoneAuditResponse(json.dumps(resp).encode("utf-8"))

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"}, clear=True):
            res = jev_adapter.audit_done_receipt_payload(
                {"status": "completed", "tests": {"exit_code": 0}},
                live=True,
                transport=fake_opener,
                emit_receipt=False,
            )
        self.assertTrue(res["claims_match_receipts"])
        self.assertEqual(res["claims_abstention"], "uncertain")

    def test_verify_order_sends_dict_questions_map(self):
        seen_bodies = []

        def fake_opener(req, timeout=5.0):
            seen_bodies.append(json.loads(req.data.decode("utf-8")))
            resp = {
                "model": "jev-1.16.0",
                "answers": {"route": {"choice": "local", "probabilities": {"local": 0.9, "escalate": 0.1}}},
            }
            return _FakeDoneAuditResponse(json.dumps(resp).encode("utf-8"))

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"}, clear=True):
            decision = jev_adapter.ask_pack(
                {"task": "probe"},
                [{"id": "route", "type": "choice", "criteria": ["local", "escalate"]}],
                verify_order=True,
                opener=fake_opener,
                emit_receipt=False,
            )
        self.assertEqual(decision.status, "ok")
        self.assertEqual(len(seen_bodies), 2)
        self.assertIsInstance(seen_bodies[1]["questions"], dict)
        criteria = seen_bodies[1]["questions"]["route"]["criteria"]
        self.assertEqual(criteria, {"escalate": "escalate", "local": "local"})
        self.assertEqual(list(criteria.keys()), ["escalate", "local"])


class TestSyntheticCanaryZeroLeak(_IsolatedEnvTestCase):
    """Regression suite proving zero leak of synthetic canary keys across failure/CLI paths."""

    ENV_CANARY = "SYNTHETIC_CANARY_NEVER_PRINT_9911"
    WINREG_CANARY = "SYNTHETIC_CANARY_WINREG_9911"

    def _assert_no_canary(self, text: str) -> None:
        self.assertNotIn(self.ENV_CANARY, text)
        self.assertNotIn(self.WINREG_CANARY, text)
        self.assertNotIn(urllib_parse.quote(self.ENV_CANARY, safe=""), text)
        self.assertNotIn(urllib_parse.quote_plus(self.ENV_CANARY), text)

    def test_whitespace_and_bom_env_does_not_fallback_to_winreg(self):
        with mock.patch.object(jev_adapter, "_read_winreg_key", return_value=self.WINREG_CANARY) as m_winreg:
            for blank in ("   \t\n  ", "\ufeff\ufeff   "):
                with self.subTest(blank=repr(blank)):
                    with mock.patch.dict(os.environ, {"JEV_API_KEY": blank}, clear=True):
                        key, source = jev_adapter.resolve_api_key()
                        self.assertTrue(key is None, "expected no resolved API key")
                        self.assertEqual(source, "none")
                        self.assertFalse(jev_adapter.is_configured())
            m_winreg.assert_not_called()

    def test_redact_secrets_scrubs_raw_url_encoded_bearer_and_auth_header(self):
        special_canary = "CANARY+a/b=c 9911"
        quoted = urllib_parse.quote(special_canary, safe="")
        quoted_plus = urllib_parse.quote_plus(special_canary)
        samples = [
            f"raw={special_canary}",
            f"q={quoted}",
            f"qp={quoted_plus}",
            f"using bearer {self.ENV_CANARY} in request",
            f"hdr=bearer%20{self.ENV_CANARY}&ok=1",
            f"hdr=BEARER+{self.ENV_CANARY}&ok=1",
            f"Authorization: Bearer {self.ENV_CANARY}\nnext_line=ok",
            f"prefix authorization%3a%20Bearer%20{self.ENV_CANARY}",
        ]
        for sample in samples:
            with self.subTest(sample=sample[:24]):
                out = jev_adapter._redact_secrets(
                    sample,
                    extra_secrets=(special_canary, self.ENV_CANARY, self.WINREG_CANARY),
                )
                self._assert_no_canary(out)
                self.assertNotIn(special_canary, out)
                self.assertNotIn(quoted, out)
                self.assertNotIn(quoted_plus, out)

    def test_ask_pack_failure_paths_and_repr_zero_leak(self):
        failures = [
            ("value_error", ValueError(f"bad token {self.ENV_CANARY} Authorization: Bearer {self.WINREG_CANARY}")),
            ("json_error", json.JSONDecodeError(f"err bearer%20{self.ENV_CANARY}", "doc", 0)),
            ("url_error", urllib_error.URLError(f"dns {self.ENV_CANARY}")),
            ("timeout", TimeoutError(f"timeout {self.ENV_CANARY}")),
            ("incomplete_read", http.client.IncompleteRead(self.ENV_CANARY.encode("utf-8"))),
            ("http_429", _make_http_error(429, body=f"Authorization: Bearer {self.ENV_CANARY}")),
            ("http_500", _make_http_error(500, body=f"bearer+{self.WINREG_CANARY}")),
        ]
        with mock.patch.object(jev_adapter, "_read_winreg_key", return_value=self.WINREG_CANARY):
            with mock.patch.dict(os.environ, {"JEV_API_KEY": self.ENV_CANARY}, clear=True):
                with mock.patch("time.sleep"):
                    for name, exc in failures:
                        with self.subTest(failure=name):
                            with mock.patch("urllib.request.urlopen", side_effect=exc):
                                decision = jev_adapter.ask_pack(
                                    {"case": name},
                                    questions=[{"id": "q1", "type": "noul", "prompt": "?"}],
                                    max_retries=0,
                                    emit_receipt=False,
                                )
                            receipt = json.dumps(
                                {
                                    "status": decision.status,
                                    "fallback_reason": decision.fallback_reason,
                                    "verification_detail": decision.verification_detail,
                                }
                            )
                            self._assert_no_canary(decision.fallback_reason or "")
                            self._assert_no_canary(repr(decision))
                            self._assert_no_canary(receipt)

    def test_repr_redacts_env_canary_without_winreg(self):
        with mock.patch.object(jev_adapter, "_read_winreg_key", side_effect=AssertionError("winreg forbidden in repr")):
            with mock.patch.dict(os.environ, {"JEV_API_KEY": self.ENV_CANARY}, clear=True):
                decision = jev_adapter.JevDecision(
                    status="invalid",
                    answer=None,
                    requested_model="jev-1.16.0",
                    answered_model=None,
                    state_digest="abc",
                    latency_ms=1,
                    attempts=1,
                    input_tokens=None,
                    fallback_reason=f"err {self.ENV_CANARY} Authorization: Bearer {self.WINREG_CANARY}",
                )
                rendered = repr(decision)
                self._assert_no_canary(rendered)

    def test_cli_status_configure_key_dry_run_zero_leak(self):
        script = SCRIPTS_DIR / "jev_adapter.py"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            key_file = tmp_path / "canary.txt"
            key_file.write_text(f"\ufeff{self.ENV_CANARY}\n", encoding="utf-8")

            base_env = {
                k: v for k, v in os.environ.items() if k not in ("JEV_API_KEY", "JEV_API_KEY_FILE")
            }
            base_env["HOME"] = str(tmp_path)
            base_env["USERPROFILE"] = str(tmp_path)
            base_env["JEV_API_KEY"] = self.ENV_CANARY

            for args in (
                ["status"],
                ["configure-key", "--from-file", str(key_file)],
                ["--dry-run"],
            ):
                with self.subTest(args=args):
                    proc = subprocess.run(
                        [sys.executable, str(script), *args],
                        capture_output=True,
                        text=True,
                        cwd=str(tmp_path),
                        env=base_env,
                        timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self._assert_no_canary(proc.stdout)
                    self._assert_no_canary(proc.stderr)


class TestJevAdapterV3Upgrades(_IsolatedEnvTestCase):
    """Comprehensive tests for v3 receipts, raw bytes assets, error bodies, and chaining."""

    @staticmethod
    def _tiny_png_bytes() -> bytes:
        import struct
        import zlib

        def _chunk(ctype: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", 2, 3, 8, 2, 0, 0, 0)
        raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * 2 for _ in range(3))
        idat = zlib.compress(raw_scanlines)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")

    def _read_ledger(self, path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_jev_decision_new_fields_and_backwards_compat_defaults(self):
        d = jev_adapter.JevDecision(
            status="ok",
            answer={"model": "jev-1.16.0", "answers": []},
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="abc",
            latency_ms=5,
            attempts=1,
            input_tokens=10,
            fallback_reason=None,
        )
        self.assertIsNone(d.call_id)
        self.assertIsNone(d.output_tokens)
        self.assertEqual(d.provider, "typesafe")
        self.assertIsNone(d.input_sha256)
        self.assertEqual(d.image_digests, ())
        self.assertIsNone(d.cost_usd_est)
        self.assertIsNone(d.endpoint_url)
        self.assertIsNone(d.response_sha256)
        self.assertIsNone(d.receipt_path)
        self.assertFalse(d.receipt_emitted)
        self.assertIsNone(d.error_code)
        self.assertIsNone(d.http_error_summary)

    def test_is_configured_local_config_path(self):
        key_file = self._tmp_home_path / "my_key.txt"
        key_file.write_text("local-cfg-secret-key\n", encoding="utf-8")
        cfg_file = self._tmp_home_path / "local.json"
        cfg_file.write_text(json.dumps({"jev_key_file": str(key_file)}), encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(jev_adapter.is_configured())
            self.assertTrue(jev_adapter.is_configured(local_config_path=cfg_file))

    def test_output_tokens_extraction(self):
        self.assertEqual(jev_adapter._extract_output_tokens({"usage": {"output_tokens": 17}}), 17)
        self.assertEqual(jev_adapter._extract_output_tokens({"usage": {"completion_tokens": 23}}), 23)
        self.assertIsNone(jev_adapter._extract_output_tokens({"usage": {"input_tokens": 10}}))
        self.assertIsNone(jev_adapter._extract_output_tokens({"usage": {"output_tokens": True}}))

        ledger = self._tmp_home_path / "out_tok.jsonl"
        payload = {
            "model": "jev-1.16.0",
            "usage": {"input_tokens": 100, "output_tokens": 25},
            "answers": {"q1": {"noul": 0.8}},
        }
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            res = jev_adapter.ask_pack(
                {"k": "v"},
                [{"id": "q1", "type": "noul", "prompt": "?"}],
                opener=lambda req, timeout=None: _FakeHTTPResponse(json.dumps(payload)),
                receipt_ledger_path=ledger,
            )
        self.assertEqual(res.input_tokens, 100)
        self.assertEqual(res.output_tokens, 25)
        self.assertTrue(res.receipt_emitted)
        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["output_tokens"], 25)
        self.assertGreater(rows[0]["cost_usd_est"], 0.0)

    def test_http_error_body_retention_redaction_and_cap(self):
        secret = "SUPER_SECRET_HTTP_ERR_KEY_7788"
        long_detail = f"detail={'x' * 400} Authorization: Bearer {secret} token={secret}"
        ledger = self._tmp_home_path / "http_err.jsonl"

        for code in (400, 413, 422):
            with self.subTest(code=code):
                err = _make_http_error(code, body=json.dumps({"error": long_detail}))

                def _raise_err(req, timeout=None, _err=err):
                    raise _err

                with mock.patch.dict(os.environ, {"JEV_API_KEY": secret}, clear=True):
                    res = jev_adapter.ask_pack(
                        {"err": code},
                        [{"id": "q1", "type": "noul", "prompt": "?"}],
                        opener=_raise_err,
                        receipt_ledger_path=ledger,
                    )
                self.assertEqual(res.status, "invalid")
                self.assertEqual(res.attempts, 1)
                self.assertIsNotNone(res.http_error_summary)
                assert res.http_error_summary is not None
                self.assertLessEqual(len(res.http_error_summary), 240)
                self.assertNotIn(secret, res.http_error_summary)
                self.assertNotIn(secret, repr(res))

        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["attempts"], 1)
            self.assertIsNotNone(row["http_error_summary"])
            self.assertLessEqual(len(row["http_error_summary"]), 240)
            self.assertNotIn(secret, row["http_error_summary"])

    def test_raw_png_bytes_asset_digest_and_wire_encoding(self):
        import base64
        import hashlib

        png_bytes = self._tiny_png_bytes()
        b64_str = base64.b64encode(png_bytes).decode("ascii")
        raw_sha = hashlib.sha256(png_bytes).hexdigest()
        b64_sha = hashlib.sha256(b64_str.encode("ascii")).hexdigest()
        self.assertNotEqual(raw_sha, b64_sha)

        seen_bodies = []

        def fake_opener(req, timeout=None):
            seen_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(json.dumps(_ok_systemone_payload()))

        ledger = self._tmp_home_path / "vision.jsonl"
        state = {"task": "inspect"}
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            res = jev_adapter.ask_pack(
                state,
                [{"id": "q1", "type": "noul", "prompt": "?"}],
                assets={"frame_0": png_bytes},
                opener=fake_opener,
                receipt_ledger_path=ledger,
            )

        self.assertEqual(res.status, "ok")
        self.assertEqual(len(seen_bodies), 1)
        wire_asset = seen_bodies[0]["assets"]["frame_0"]
        self.assertEqual(wire_asset["type"], "image")
        self.assertEqual(wire_asset["format"], "png")
        self.assertEqual(wire_asset["data_base64"], b64_str)

        self.assertEqual(len(res.image_digests), 1)
        self.assertEqual(res.image_digests[0]["sha256"], raw_sha)
        self.assertNotEqual(res.image_digests[0]["sha256"], b64_sha)
        self.assertNotEqual(res.state_digest, jev_adapter.compute_state_digest(state))
        self.assertEqual(
            res.state_digest,
            jev_adapter.compute_state_digest(state, image_digests=res.image_digests),
        )

        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["modality"], "vision")
        self.assertEqual(rows[0]["image_digests"][0]["sha256"], raw_sha)

    def test_cache_hit_emits_chained_receipt_with_zero_cost(self):
        ledger = self._tmp_home_path / "cache_hit.jsonl"
        cache: dict = {}
        state = {"cache_chain": 1}
        qs = [{"id": "q1", "type": "noul", "prompt": "?"}]
        resp_body = json.dumps(
            {
                "model": "jev-1.16.0",
                "usage": {"input_tokens": 50, "output_tokens": 10},
                "answers": {"q1": {"noul": 0.9}},
            }
        )
        def fake_opener(req, timeout=None):
            return _FakeHTTPResponse(resp_body)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            r1 = jev_adapter.ask_pack(state, qs, cache=cache, opener=fake_opener, receipt_ledger_path=ledger)
            r2 = jev_adapter.ask_pack(state, qs, cache=cache, opener=fake_opener, receipt_ledger_path=ledger)

        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertEqual(r2.input_tokens, 0)
        self.assertEqual(r2.output_tokens, 0)
        self.assertEqual(r2.cost_usd_est, 0.0)
        self.assertNotEqual(r1.call_id, r2.call_id)

        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 2)
        self.assertFalse(rows[0]["cache_hit"])
        self.assertTrue(rows[1]["cache_hit"])
        self.assertEqual(rows[1]["parent_event_id"], r1.call_id)
        self.assertEqual(rows[1]["input_tokens"], 0)
        self.assertEqual(rows[1]["output_tokens"], 0)
        self.assertEqual(rows[1]["cost_usd_est"], 0.0)

    def test_verify_order_pass2_chaining_receipts(self):
        ledger = self._tmp_home_path / "verify_order.jsonl"
        responses = [
            _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 20, "output_tokens": 5},
                        "answers": {"q1": {"type": "choice", "choice": "a"}},
                    }
                )
            ),
            _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 21, "output_tokens": 6},
                        "answers": {"q1": {"type": "choice", "choice": "a"}},
                    }
                )
            ),
        ]
        resp_iter = iter(responses)

        def fake_opener(req, timeout=None):
            return next(resp_iter)

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            res = jev_adapter.ask_pack(
                {"vo": 1},
                [{"id": "q1", "type": "choice", "criteria": ["a", "b"]}],
                verify_order=True,
                opener=fake_opener,
                receipt_ledger_path=ledger,
            )

        self.assertEqual(res.verification_state, "verified")
        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 2)
        pass2_row, primary_row = rows[0], rows[1]
        self.assertEqual(primary_row["call_id"], res.call_id)
        self.assertEqual(pass2_row["parent_event_id"], res.call_id)
        self.assertEqual(pass2_row["call_id"], res.verification_detail["pass2_call_id"])

    def test_causal_mask_chaining_receipts(self):
        ledger = self._tmp_home_path / "causal_mask.jsonl"

        def fake_opener(req, timeout=5.0):
            body = json.loads(req.data.decode("utf-8"))
            is_masked = body["state"]["done_json"].get("tests") == "[MASKED_RECEIPT]"
            resp = {
                "model": "jev-1.16.0",
                "answers": {
                    "claims_match_receipts": {"noul": 0.1 if is_masked else 0.9},
                    "unit_only_claiming_live": {"noul": 0.05},
                    "evidence_sufficient": {"noul": 0.2 if is_masked else 0.9},
                },
                "usage": {"input_tokens": 30},
            }
            return _FakeDoneAuditResponse(json.dumps(resp).encode("utf-8"))

        with mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"}, clear=True):
            res = jev_adapter.audit_done_receipt_payload(
                {"status": "completed", "tests": {"exit_code": 0}},
                live=True,
                transport=fake_opener,
                check_causal_mask=True,
                receipt_ledger_path=ledger,
            )

        self.assertTrue(res["causal_mask"]["passed"])
        rows = self._read_ledger(ledger)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["parent_event_id"], rows[0]["call_id"])

    def test_require_receipt_ledger_fail_closed(self):
        ledger = self._tmp_home_path / "fail_closed.jsonl"
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            with mock.patch.object(jev_adapter, "append_receipt", side_effect=OSError("disk full")):
                res = jev_adapter.ask_pack(
                    {"fc": 1},
                    [{"id": "q1", "type": "noul", "prompt": "?"}],
                    opener=lambda req, timeout=None: _FakeHTTPResponse(json.dumps(_ok_systemone_payload())),
                    receipt_ledger_path=ledger,
                    require_receipt_ledger=True,
                )

        self.assertEqual(res.status, "unavailable")
        self.assertIsNone(res.answer)
        self.assertEqual(res.fallback_reason, "receipt_write_failed")
        self.assertEqual(res.error_code, "receipt_write_failed")
        self.assertFalse(res.receipt_emitted)


class TestRawResponseSha256AndConfigWarnings(_IsolatedEnvTestCase):
    def test_response_sha256_uses_raw_http_bytes_not_canonical_json(self):
        import hashlib
        import jev_receipts

        ledger = self._tmp_home_path / "raw_sha.jsonl"
        # Deliberately non-canonical formatting & key order
        raw_pass1 = (
            b'{\n  "usage": {  "input_tokens": 42 },\n'
            b'  "model": "jev-1.16.0",\n'
            b'  "answers": [\n'
            b'    { "type": "noul", "probability": 0.85, "id": "q1" },\n'
            b'    { "type": "choice", "probabilities": { "b": 0.2, "a": 0.8 }, "id": "q2" }\n'
            b'  ]\n}\n'
        )
        raw_pass2 = (
            b'{ "model" : "jev-1.16.0" , "answers" : ['
            b' { "id": "q1", "probability": 0.85, "type": "noul" } ,'
            b' { "id": "q2", "probabilities": { "b": 0.2, "a": 0.8 }, "type": "choice" } ],'
            b' "usage": { "input_tokens" : 17 } }   '
        )
        expected_sha1 = hashlib.sha256(raw_pass1).hexdigest()
        expected_sha2 = hashlib.sha256(raw_pass2).hexdigest()
        canonical_sha1 = jev_adapter._sha256_json(json.loads(raw_pass1.decode("utf-8")))
        canonical_sha2 = jev_adapter._sha256_json(json.loads(raw_pass2.decode("utf-8")))
        self.assertNotEqual(expected_sha1, canonical_sha1)
        self.assertNotEqual(expected_sha2, canonical_sha2)

        responses = [raw_pass1, raw_pass2]
        call_idx = {"n": 0}

        def fake_opener(req, timeout=None):
            body = responses[call_idx["n"]]
            call_idx["n"] += 1
            return _FakeHTTPResponse(body)

        cache: dict[str, jev_adapter.JevDecision] = {}
        questions = [
            {"id": "q1", "type": "noul", "instructions": "yes?"},
            {"id": "q2", "type": "choice", "instructions": "pick", "criteria": {"a": "A", "b": "B"}},
        ]
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "fake-key"}, clear=True):
            res = jev_adapter.ask_pack(
                {"fc": 1},
                questions,
                verify_order=True,
                cache=cache,
                opener=fake_opener,
                receipt_ledger_path=ledger,
            )
            cached_res = jev_adapter.ask_pack(
                {"fc": 1},
                questions,
                verify_order=True,
                cache=cache,
                opener=fake_opener,
                receipt_ledger_path=ledger,
            )

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.response_sha256, expected_sha1)
        self.assertNotEqual(res.response_sha256, canonical_sha1)

        # Cache hit preserves stored raw response_sha256 honestly
        self.assertTrue(cached_res.cache_hit)
        self.assertEqual(cached_res.response_sha256, expected_sha1)

        # Verify ledger contents & chain integrity via jev_receipts
        chain = jev_receipts.verify_receipt_chain(ledger)
        self.assertTrue(chain["ok"], f"receipt chain invalid: {chain}")
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 3)
        pass2_row, pass1_row, hit_row = rows
        self.assertEqual(pass2_row["response_sha256"], expected_sha2)
        self.assertNotEqual(pass2_row["response_sha256"], canonical_sha2)
        self.assertEqual(pass1_row["response_sha256"], expected_sha1)
        self.assertEqual(hit_row["response_sha256"], expected_sha1)

    def test_resolve_api_key_warns_on_malformed_local_config_without_secret_leak(self):
        secret_like = "SECRET_SHOULD_NOT_APPEAR_123456"
        local_cfg = self._tmp_home_path / "bad_local.json"
        local_cfg.write_text(f'{{"jev_key_file": "{secret_like}"', encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertLogs(jev_adapter.logger.name, level="WARNING") as cm:
                key, source = jev_adapter.resolve_api_key(local_config_path=local_cfg)

        self.assertIsNone(key)
        self.assertEqual(source, "none")
        joined = "\n".join(cm.output)
        self.assertIn(str(local_cfg), joined)
        self.assertIn("JSONDecodeError", joined)
        self.assertNotIn(secret_like, joined)

    def test_read_key_file_warns_on_oserror_without_secret_leak(self):
        key_file = self._tmp_home_path / "unreadable_key.txt"
        secret_like = "FAKE_KEY_CONTENT_NEVER_LOG_789"
        key_file.write_text(secret_like, encoding="utf-8")

        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertLogs(jev_adapter.logger.name, level="WARNING") as cm:
                res = jev_adapter._read_key_file(key_file)

        self.assertIsNone(res)
        joined = "\n".join(cm.output)
        self.assertIn(str(key_file), joined)
        self.assertIn("PermissionError", joined)
        self.assertNotIn(secret_like, joined)


if __name__ == "__main__":
    unittest.main()
