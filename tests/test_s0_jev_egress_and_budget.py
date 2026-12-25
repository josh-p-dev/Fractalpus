"""Offline deterministic tests for Stage-0 hosted-Jev budget gating, egress privacy, scrubbing, and JPEG masking."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import io
import json
import sqlite3
import sys
import types
import urllib.error
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_jev_adapter() -> types.ModuleType:
    """Load scripts/jev_adapter.py without bare scripts imports or sys.path mutation."""
    mod_name = "s0_jev_adapter_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    adapter_path = REPO_ROOT / "scripts" / "jev_adapter.py"
    spec = importlib.util.spec_from_file_location(mod_name, adapter_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _load_budget_ledger() -> types.ModuleType:
    """Load fractalpus/budget/ledger.py directly for isolated DB assertions."""
    from fractalpus.budget import ledger as ledger_mod

    return ledger_mod


def _load_visual_pyramid() -> types.ModuleType:
    from fractalpus.cul import jev_vision_pyramid as pyramid_mod

    return pyramid_mod


def _make_textured_png_bytes(width: int = 160, height: int = 120) -> bytes:
    """Build a deterministic textured RGB PNG with non-black pixels."""
    import random

    pil_image = pytest.importorskip("PIL.Image")
    rng = random.Random(42)
    img = pil_image.new("RGB", (width, height))
    pixels = img.load()
    assert pixels is not None
    for y in range(height):
        for x in range(width):
            pixels[x, y] = (
                rng.randint(40, 239),
                rng.randint(40, 239),
                rng.randint(40, 239),
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers: dict[str, str] = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _ok_systemone_payload(*, input_tokens: int = 1000, output_tokens: int = 250) -> dict[str, Any]:
    return {
        "answers": {
            "q": {
                "answer": "yes",
                "confidence": 0.92,
                "reason": "ok",
            }
        },
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        },
        "model": "jev-1.16.0",
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _make_fake_env(monkeypatch: pytest.MonkeyPatch) -> None:
    synthetic_key = "ts" + "_" + "synthetic_offline_key"
    monkeypatch.setenv("JEV_API_KEY", synthetic_key)
    monkeypatch.delenv("JEV_API_KEY_FILE", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", synthetic_key)
    monkeypatch.setenv("TYPESAFE_API_URL", "https://api.typesafe.ai/v1/systemone")


def _sample_questions() -> list[dict[str, Any]]:
    return [{"id": "q", "type": "noul", "prompt": "ok?"}]


# ---------------------------------------------------------------------------
# 1. Fail-Closed BudgetLedger.reserve() before outbound HTTP
# ---------------------------------------------------------------------------


def test_budget_run_cap_blocks_before_http_and_emits_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    db_path = tmp_path / "budget.db"
    receipt_path = tmp_path / "jev_receipts.jsonl"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        # Exhaust dogfood_run cap ($0.50) before calling ask_pack
        h = ledger.reserve("preseed", "dogfood_run", 0.50)
        ledger.commit(h.reservation_id, 0.50)

        http_calls = 0

        def _fake_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
            nonlocal http_calls
            http_calls += 1
            return _FakeHTTPResponse(_ok_systemone_payload())

        decision = ja.ask_pack(
            {"task": "budget check"},
            _sample_questions(),
            opener=_fake_opener,
            receipt_ledger_path=receipt_path,
            budget_ledger=ledger,
            budget_run_scope="dogfood_run",
            budget_daily_scope="daily_jev",
        )
    finally:
        ledger.close()

    assert http_calls == 0
    assert decision.status == "unavailable"
    assert decision.fallback_reason == "budget_exceeded"
    assert decision.error_code == "budget_exceeded"

    receipts = _read_jsonl(receipt_path)
    assert receipts
    assert any(
        r.get("fallback_reason") == "budget_exceeded"
        or r.get("error_code") == "budget_exceeded"
        for r in receipts
    )


def test_budget_daily_cap_blocks_before_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    db_path = tmp_path / "budget_daily.db"
    receipt_path = tmp_path / "jev_receipts_daily.jsonl"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        h = ledger.reserve("preseed", "daily_jev", 2.00)
        ledger.commit(h.reservation_id, 2.00)

        http_calls = 0

        def _fake_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
            nonlocal http_calls
            http_calls += 1
            return _FakeHTTPResponse(_ok_systemone_payload())

        decision = ja.ask_pack(
            {"task": "daily cap check"},
            _sample_questions(),
            opener=_fake_opener,
            receipt_ledger_path=receipt_path,
            budget_ledger=ledger,
            budget_run_scope="dogfood_run",
            budget_daily_scope="daily_jev",
        )
    finally:
        ledger.close()

    assert http_calls == 0
    assert decision.status == "unavailable"
    assert decision.fallback_reason == "budget_exceeded"
    assert decision.error_code == "budget_exceeded"


def test_budget_commit_typesafe_std_2027_cost_on_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    assert ja.TYPESAFE_STD_2027_INPUT_USD_PER_1M == pytest.approx(0.042)
    assert ja.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M == pytest.approx(0.0)
    assert ja.EXIT_BUDGET_EXCEEDED == 6

    db_path = tmp_path / "budget_ok.db"
    receipt_path = tmp_path / "jev_receipts_ok.jsonl"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        def _fake_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(_ok_systemone_payload(input_tokens=1_000_000, output_tokens=500_000))

        decision = ja.ask_pack(
            {"task": "commit ok"},
            _sample_questions(),
            opener=_fake_opener,
            receipt_ledger_path=receipt_path,
            budget_ledger=ledger,
        )
        assert decision.status == "ok"

        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT scope_key, state, actual_usd FROM reservations ORDER BY scope_key"
            ).fetchall()
        finally:
            conn.close()
    finally:
        ledger.close()

    assert len(rows) == 2
    for _scope, status, actual_usd in rows:
        assert status == "COMMITTED"
        assert float(actual_usd) == pytest.approx(0.042, rel=1e-6)


def test_budget_rollback_on_http_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    db_path = tmp_path / "budget_rb.db"
    receipt_path = tmp_path / "jev_receipts_rb.jsonl"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        def _failing_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
            raise urllib.error.HTTPError(
                url="https://api.typesafe.ai/v1/systemone",
                code=500,
                msg="Internal Server Error",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"error":"boom"}'),
            )

        decision = ja.ask_pack(
            {"task": "rollback test"},
            _sample_questions(),
            opener=_failing_opener,
            receipt_ledger_path=receipt_path,
            budget_ledger=ledger,
            max_retries=0,
        )
        assert decision.status == "unavailable"

        conn = sqlite3.connect(str(db_path))
        try:
            statuses = [
                row[0]
                for row in conn.execute("SELECT state FROM reservations").fetchall()
            ]
        finally:
            conn.close()
    finally:
        ledger.close()

    assert statuses
    assert all(s != "RESERVED" and s != "COMMITTED" for s in statuses)


def test_budget_ledger_unavailable_fails_closed_with_zero_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()

    # Pass a directory path where a SQLite DB file is expected so open fails
    bad_db_path = tmp_path / "corrupt_db_dir"
    bad_db_path.mkdir()
    receipt_path = tmp_path / "jev_receipts_bad_db.jsonl"
    http_calls = 0

    def _fake_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
        nonlocal http_calls
        http_calls += 1
        return _FakeHTTPResponse(_ok_systemone_payload())

    decision = ja.ask_pack(
        {"task": "corrupt db"},
        _sample_questions(),
        opener=_fake_opener,
        receipt_ledger_path=receipt_path,
        budget_ledger_path=bad_db_path,
    )

    assert http_calls == 0
    assert decision.status == "unavailable"
    assert decision.fallback_reason == "budget_ledger_unavailable"
    assert decision.error_code == "budget_ledger_unavailable"


def test_cli_live_returns_exit_budget_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()

    monkeypatch.setattr(
        ja,
        "ask_pack",
        lambda *args, **kwargs: ja.JevDecision(
            status="unavailable",
            requested_model="jev-1.16.0",
            answered_model=None,
            answer=None,
            state_digest="0" * 64,
            latency_ms=0.0,
            attempts=0,
            input_tokens=0,
            fallback_reason="budget_exceeded",
            error_code="budget_exceeded",
        ),
    )

    rc = ja.main(["--live"])
    assert rc == ja.EXIT_BUDGET_EXCEEDED
    assert rc == 6


# ---------------------------------------------------------------------------
# 2. Bounded transient retry with backoff
# ---------------------------------------------------------------------------


def test_transient_urlerror_and_429_retry_with_backoff_single_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    sleeps: list[float] = []
    monkeypatch.setattr(ja.time, "sleep", lambda s: sleeps.append(float(s)))

    attempts = 0

    def _flaky_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError("temporary dns blip")
        if attempts == 2:
            raise urllib.error.HTTPError(
                url="https://api.typesafe.ai/v1/systemone",
                code=429,
                msg="Too Many Requests",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"error":"rate_limited"}'),
            )
        return _FakeHTTPResponse(_ok_systemone_payload(input_tokens=500, output_tokens=50))

    db_path = tmp_path / "budget_retry.db"
    receipt_path = tmp_path / "jev_receipts_retry.jsonl"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        decision = ja.ask_pack(
            {"task": "retry"},
            _sample_questions(),
            opener=_flaky_opener,
            receipt_ledger_path=receipt_path,
            budget_ledger=ledger,
            max_retries=2,
        )
        assert decision.status == "ok"
        assert attempts == 3
        assert len(sleeps) == 2
        assert all(0.0 < s <= 4.0 for s in sleeps)

        conn = sqlite3.connect(str(db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
        finally:
            conn.close()
    finally:
        ledger.close()

    # Exactly 2 entries (1 dogfood_run + 1 daily_jev) — no double reservation
    assert count == 2


def test_incomplete_read_stays_single_shot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    attempts = 0

    def _incomplete_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
        nonlocal attempts
        attempts += 1
        raise http.client.IncompleteRead(b'{"partial":')

    db_path = tmp_path / "budget_inc.db"
    ledger = ledger_mod.BudgetLedger(db_path)
    try:
        decision = ja.ask_pack(
            {"task": "incomplete"},
            _sample_questions(),
            opener=_incomplete_opener,
            receipt_ledger_path=tmp_path / "r_inc.jsonl",
            budget_ledger=ledger,
            max_retries=3,
        )
    finally:
        ledger.close()

    assert attempts == 1
    assert decision.status == "unavailable"


# ---------------------------------------------------------------------------
# 3. capture_provenance allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provenance",
    ["isolated_hdesk_hwnd", "sandbox_browser_tab", "repo_static_asset"],
)
def test_capture_provenance_allowed_values_pass(
    provenance: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ok, error_code, _detail = ja.validate_capture_provenance(
        provenance,
        state={"task": "ok"},
        assets={"img": {"type": "image", "data_base64": "AAAA"}},
        require_explicit=True,
    )
    assert ok is True
    assert error_code is None


@pytest.mark.parametrize(
    "provenance",
    ["desktop_1", "full_monitor", "user_browser_tab", ""],
)
def test_capture_provenance_disallowed_blocked_with_zero_http_and_budget(
    provenance: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ledger_mod = _load_budget_ledger()

    db_path = tmp_path / f"budget_prov_{abs(hash(provenance))}.db"
    ledger = ledger_mod.BudgetLedger(db_path)
    http_calls = 0
    try:
        def _fake_opener(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
            nonlocal http_calls
            http_calls += 1
            return _FakeHTTPResponse(_ok_systemone_payload())

        decision = ja.ask_pack(
            {"task": "blocked"},
            _sample_questions(),
            opener=_fake_opener,
            receipt_ledger_path=tmp_path / "r_prov.jsonl",
            budget_ledger=ledger,
            capture_provenance=provenance,
        )

        conn = sqlite3.connect(str(db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
        finally:
            conn.close()
    finally:
        ledger.close()

    assert http_calls == 0
    assert count == 0
    assert decision.status == "unavailable"
    assert decision.fallback_reason == "privacy_egress_blocked"
    assert decision.error_code == "privacy_egress_blocked"


def test_capture_provenance_omitted_blocked_when_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_fake_env(monkeypatch)
    ja = _load_jev_adapter()
    ok, error_code, _detail = ja.validate_capture_provenance(
        None,
        state={"task": "no prov"},
        assets={"frame": {"type": "image", "data_base64": "AAAA"}},
        require_explicit=True,
    )
    assert ok is False
    assert error_code == "privacy_egress_blocked"


def test_visual_pyramid_blocks_disallowed_capture_provenance() -> None:
    vp = _load_visual_pyramid()
    png = _make_textured_png_bytes(64, 64)
    pyramid = vp.JevVisualPyramid(
        ask_pack_fn=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not call")),
        capture_provenance="user_browser_tab",
    )
    res = pyramid.find_target(png, "Submit button")
    assert res.abstained is True
    assert res.abstain_reason == "privacy_egress_blocked"
    assert res.requests_made == 0


# ---------------------------------------------------------------------------
# 4. _build_systemone_payload() PII/secret scrubbing
# ---------------------------------------------------------------------------


def test_build_systemone_payload_scrubs_secrets_pii_without_mutating_inputs() -> None:
    ja = _load_jev_adapter()

    fake_jwt = "eyJ" + "abcdefghij123456" + "." + "eyJ" + "klmnopqrst123456" + "." + "sig" + "uvwxyz12345678"
    fake_sk = "sk" + "-" + "proj_synthetic1234567890"
    fake_ghp = "ghp" + "_" + "synthetic1234567890abcdef"
    fake_akia = "AKIA" + "SYNTHETIC1234567"
    fake_email = "alice.demo" + "@" + "example.org"
    fake_win_path = "C:" + "\\Users\\" + "alice_demo\\secret.txt"
    fake_posix_path = "/home/" + "alice_demo/.ssh/id_rsa"
    fake_b64_img = base64.b64encode(b"FAKE_IMAGE_BYTES_" + b"sk" + b"-" + b"1234567890").decode("ascii")

    state_input = {
        "note": f"jwt={fake_jwt} auth=Bearer {fake_sk} gh={fake_ghp} aws={fake_akia}",
        "contact": f"user={fake_email}",
        "paths": [fake_win_path, fake_posix_path],
        "Cookie": "session=abc123",
        "Authorization": f"Bearer {fake_sk}",
        "Set-Cookie": "id=xyz",
    }
    questions_input = {"q": {"type": "binary", "prompt": f"Inspect {fake_email} and {fake_sk}?"}}
    assets_input = {"frame": {"format": "jpeg", "data_base64": fake_b64_img}}

    payload = ja._build_systemone_payload(
        "jev-1.16.0",
        state_input,
        questions_input,
        assets=assets_input,
    )
    serialized = json.dumps(payload["state"]) + json.dumps(payload["questions"])

    for secret in (fake_jwt, fake_sk, fake_ghp, fake_akia, fake_email, "alice_demo", "session=abc123", "id=xyz"):
        assert secret not in serialized

    # Caller dicts must not be mutated
    assert state_input["Cookie"] == "session=abc123"
    assert state_input["Authorization"] == f"Bearer {fake_sk}"
    assert fake_email in questions_input["q"]["prompt"]

    # Image data_base64 payload must NOT be corrupted by scrubbing
    assert payload["assets"]["frame"]["data_base64"] == fake_b64_img


# ---------------------------------------------------------------------------
# 5. #000000 password/payment rect masking BEFORE JPEG q80 wire encoding
# ---------------------------------------------------------------------------


def test_jev_adapter_masking_and_jpeg_q80_encoding() -> None:
    pil_image = pytest.importorskip("PIL.Image")
    ja = _load_jev_adapter()

    png_bytes = _make_textured_png_bytes(200, 140)
    mask_rects = [
        {"x": 10, "y": 10, "w": 40, "h": 24, "IsPassword": True},
        {"x": 80, "y": 60, "w": 50, "h": 20, "input_type": "password"},
        {"x": 140, "y": 10, "w": 40, "h": 20, "label": "credit_card"},
    ]

    result = ja.prepare_vision_image_bytes(
        png_bytes,
        wire_format="jpeg",
        jpeg_quality=80,
        mask_rects=mask_rects,
    )
    wire_bytes = result["wire_bytes"]
    assert isinstance(wire_bytes, (bytes, bytearray))
    assert wire_bytes.startswith(b"\xff\xd8\xff")
    assert result["format"] == "jpeg"
    assert result["masked_rects_count"] == 3
    assert result["transcoded_sha256"] == hashlib.sha256(wire_bytes).hexdigest()
    assert len(wire_bytes) < len(png_bytes)

    decoded = pil_image.open(io.BytesIO(wire_bytes)).convert("RGB")
    # Center of masked password rect must be solid black (near 0 after JPEG q80)
    r, g, b = decoded.getpixel((30, 22))
    assert (r, g, b) < (15, 15, 15)
    # Unmasked corner pixel must stay clearly non-black
    cr, cg, cb = decoded.getpixel((190, 130))
    assert max(cr, cg, cb) > 40


def test_visual_pyramid_masking_jpeg_q80_and_tight_budget_cap() -> None:
    pil_image = pytest.importorskip("PIL.Image")
    vp = _load_visual_pyramid()

    assert vp.DEFAULT_INPUT_USD_PER_MTOK == pytest.approx(0.042)
    assert vp.DEFAULT_OUTPUT_USD_PER_MTOK == pytest.approx(0.0)

    png_bytes = _make_textured_png_bytes(160, 120)
    captured_assets: list[dict[str, Any]] = []

    def _mock_ask_pack(*args: Any, **kwargs: Any) -> Any:
        assets = kwargs.get("assets") or {}
        for _k, v in assets.items():
            captured_assets.append(v)
        return types.SimpleNamespace(
            status="ok",
            answer={"found": True, "x": 80, "y": 60},
            confidence=0.9,
            fallback_reason=None,
            error_code=None,
            usage={"input_tokens": 100, "output_tokens": 10},
            cost_usd_est=4.2e-6,
        )

    pyramid = vp.JevVisualPyramid(
        ask_pack_fn=_mock_ask_pack,
        wire_format="jpeg",
        jpeg_quality=80,
        mask_rects=[{"x": 20, "y": 20, "w": 40, "h": 30, "input_type": "password"}],
    )
    pyramid.find_target(png_bytes, "Login button")
    assert captured_assets
    first = captured_assets[0]
    raw_wire = base64.b64decode(first["data_base64"])
    assert raw_wire.startswith(b"\xff\xd8\xff")
    assert first.get("format") == "jpeg"

    decoded = pil_image.open(io.BytesIO(raw_wire)).convert("RGB")
    assert decoded.getpixel((40, 35)) < (15, 15, 15)

    # Tight max_cost_usd cap must fail closed BEFORE calling ask_pack_fn even with cost_per_request_usd=None
    called = False

    def _never_call(**kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("ask_pack_fn must not be called when budget cap is exceeded")

    tight_pyramid = vp.JevVisualPyramid(
        ask_pack_fn=_never_call,
        budget=vp.VisionSearchBudget(max_cost_usd=1e-12),
        cost_per_request_usd=None,
    )
    res = tight_pyramid.find_target(png_bytes, "Button")
    assert called is False
    assert res.abstained is True
