from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest

from fractalpus import jev_receipts as jr
from fractalpus import topology_router as tr
from fractalpus.budget import ledger as bl
from fractalpus.budget.ledger import (
    BudgetLedger,
    DEFAULT_DAILY_JEV_CAP_USD,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DAILY_JEV_WINDOW_SECONDS,
    DEFAULT_DOGFOOD_RUN_CAP_USD,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    HOSTED_JEV_PRICING_BASIS,
    InsufficientBudgetError,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_JEV_RECEIPTS_ALL = (
    "DEFAULT_RECEIPT_LEDGER_PATH",
    "SCHEMA_VERSION",
    "GENESIS_PREV_SHA256",
    "DEFAULT_MAX_LEDGER_BYTES",
    "CANONICAL_FIELDS",
    "FORBIDDEN_RAW_KEYS",
    "canonical_json",
    "canonical_sha256",
    "generate_uuidv7",
    "compute_image_digest",
    "redact_error_summary",
    "append_receipt",
    "verify_receipt_chain",
    "find_receipt_by_call_id",
    "find_receipts_by_parent",
    "main",
)


def _clean_receipt(**overrides) -> dict:
    base = {
        "schema_version": jr.SCHEMA_VERSION,
        "call_id": "01950000-0000-7000-8000-000000000001",
        "parent_call_id": None,
        "ts_utc": "2027-01-01T00:00:00Z",
        "caller_scope": "unit_test",
        "mode": "vision",
        "status": "ok",
        "fallback_reason": None,
        "error_code": None,
        "error_summary": None,
        "image_digests": [
            {
                "sha256": hashlib.sha256(b"synthetic-frame").hexdigest(),
                "bytes": 15,
                "width_px": 16,
                "height_px": 16,
                "format": "jpeg",
            }
        ],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. BudgetLedger: idempotent seeding, fail-closed reserve, atomic multi-scope
# ---------------------------------------------------------------------------


def test_budget_ledger_seeds_default_caps_idempotently(tmp_path: Path) -> None:
    db = tmp_path / "budget_ledger.db"
    ledger = BudgetLedger(db)
    try:
        caps = ledger.list_scope_caps()
        assert DEFAULT_DOGFOOD_RUN_SCOPE in caps
        assert DEFAULT_DAILY_JEV_SCOPE in caps
        assert caps[DEFAULT_DOGFOOD_RUN_SCOPE][0] <= 0.50
        assert caps[DEFAULT_DOGFOOD_RUN_SCOPE][0] == pytest.approx(DEFAULT_DOGFOOD_RUN_CAP_USD)
        assert caps[DEFAULT_DAILY_JEV_SCOPE][0] <= 2.00
        assert caps[DEFAULT_DAILY_JEV_SCOPE][0] == pytest.approx(DEFAULT_DAILY_JEV_CAP_USD)
        assert caps[DEFAULT_DAILY_JEV_SCOPE][1] == pytest.approx(DEFAULT_DAILY_JEV_WINDOW_SECONDS)

        # Seeding again does not insert duplicates.
        assert ledger.seed_default_scope_caps() == 0

        # Custom operator cap must survive reopen.
        ledger.set_cap(DEFAULT_DOGFOOD_RUN_SCOPE, 0.25, window_seconds=None)
    finally:
        ledger.close()

    reopened = BudgetLedger(db)
    try:
        caps_after = reopened.list_scope_caps()
        assert caps_after[DEFAULT_DOGFOOD_RUN_SCOPE] == (0.25, None)
        assert caps_after[DEFAULT_DAILY_JEV_SCOPE][0] == pytest.approx(DEFAULT_DAILY_JEV_CAP_USD)
    finally:
        reopened.close()


def test_budget_ledger_reserve_fail_closed(tmp_path: Path) -> None:
    db = tmp_path / "fail_closed.db"
    ledger = BudgetLedger(db)
    try:
        # Unconfigured scope with no default_cap_usd must fail closed.
        with pytest.raises((InsufficientBudgetError, ValueError)):
            ledger.reserve("agent-1", "unconfigured_scope", 0.01)

        # None estimated_usd rejected.
        with pytest.raises((ValueError, TypeError)):
            ledger.reserve("agent-1", DEFAULT_DOGFOOD_RUN_SCOPE, None)  # type: ignore[arg-type]

        # Cap exceeded rejected.
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("agent-1", DEFAULT_DOGFOOD_RUN_SCOPE, 0.51)

        # Valid reservation + commit(actual_usd=None) rejected.
        handle = ledger.reserve("agent-1", DEFAULT_DOGFOOD_RUN_SCOPE, 0.10)
        with pytest.raises((ValueError, TypeError)):
            ledger.commit(handle, actual_usd=None)  # type: ignore[arg-type]

        ledger.rollback(handle.reservation_id, reason="test_cleanup")
    finally:
        ledger.close()


def test_budget_ledger_reserve_scopes_atomic_and_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "atomic_scopes.db"
    ledger = BudgetLedger(db)
    try:
        # Empty scope_keys / None / <=0 rejected.
        with pytest.raises(ValueError):
            ledger.reserve_scopes("agent-1", [], 0.01)
        with pytest.raises((ValueError, TypeError)):
            ledger.reserve_scopes("agent-1", [DEFAULT_DOGFOOD_RUN_SCOPE], None)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ledger.reserve_scopes("agent-1", [DEFAULT_DOGFOOD_RUN_SCOPE], 0.0)
        with pytest.raises(ValueError):
            ledger.reserve_scopes("agent-1", [DEFAULT_DOGFOOD_RUN_SCOPE], -0.05)

        # Unconfigured second scope must fail closed with zero partial reservations.
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve_scopes(
                "agent-1",
                [DEFAULT_DOGFOOD_RUN_SCOPE, "missing_scope"],
                0.10,
            )

        # Tight cap on second scope must roll back first scope atomically.
        ledger.set_cap("tight_scope", 0.05, window_seconds=None)
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve_scopes(
                "agent-1",
                [DEFAULT_DOGFOOD_RUN_SCOPE, "tight_scope"],
                0.10,
            )

        # Full $0.50 on dogfood_run still fits because the failed call leaked nothing.
        handles = ledger.reserve_scopes(
            "agent-1",
            [DEFAULT_DOGFOOD_RUN_SCOPE, DEFAULT_DAILY_JEV_SCOPE],
            0.20,
        )
        assert len(handles) == 2

        with pytest.raises((ValueError, TypeError)):
            ledger.commit_scopes(handles, actual_usd=None)  # type: ignore[arg-type]

        receipts = ledger.commit_scopes(handles, actual_usd=0.05)
        assert len(receipts) == 2

        # Rollback round-trip.
        rb_handles = ledger.reserve_scopes(
            "agent-1",
            [DEFAULT_DOGFOOD_RUN_SCOPE, DEFAULT_DAILY_JEV_SCOPE],
            0.10,
        )
        rolled_back = ledger.rollback_scopes(rb_handles, reason="unit_test")
        assert rolled_back == 2
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 2. TypeSafe Std 2027 pricing math across ledger, jev_receipts, topology_router
# ---------------------------------------------------------------------------


def test_typesafe_std_2027_pricing_constants_and_math() -> None:
    assert TYPESAFE_STD_2027_INPUT_USD_PER_1M == pytest.approx(0.042)
    assert TYPESAFE_STD_2027_OUTPUT_USD_PER_1M == pytest.approx(0.0)
    assert HOSTED_JEV_PRICING_BASIS == "typesafe_std_2027_0.042_per_1M_in_0_out"

    assert jr.TYPESAFE_STD_2027_INPUT_USD_PER_1M == pytest.approx(0.042)
    assert jr.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M == pytest.approx(0.0)
    assert jr.HOSTED_JEV_PRICING_BASIS == HOSTED_JEV_PRICING_BASIS

    assert tr.TYPESAFE_STD_2027_INPUT_USD_PER_1M == pytest.approx(0.042)
    assert tr.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M == pytest.approx(0.0)
    assert tr.HOSTED_JEV_PRICING_BASIS == HOSTED_JEV_PRICING_BASIS

    # Math checks via both ledger and jev_receipts exports.
    for fn in (estimate_hosted_jev_cost_usd, jr.estimate_hosted_jev_cost_usd):
        assert fn(1_000_000, 0) == pytest.approx(0.042)
        assert fn(1_000_000, 500_000) == pytest.approx(0.042)
        assert fn(100, 25) == pytest.approx(4.2e-6)
        assert fn(None, None) is None
        assert fn(500_000, 100, cache_hit=True) == 0.0
        assert fn(None, None, cache_hit=True) == 0.0

        with pytest.raises(ValueError):
            fn(-1, 0)
        with pytest.raises(ValueError):
            fn(0, -1)
        with pytest.raises(ValueError):
            fn(True, 0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            fn(0, False)  # type: ignore[arg-type]

    assert bl.estimate_hosted_jev_cost_usd is estimate_hosted_jev_cost_usd


# ---------------------------------------------------------------------------
# 3. fractalpus.jev_receipts privacy rail + 16-symbol identity invariant
# ---------------------------------------------------------------------------


def test_jev_receipts_all_and_identity_invariant() -> None:
    assert tuple(jr.__all__) == EXPECTED_JEV_RECEIPTS_ALL
    for sym in jr.__all__:
        assert getattr(jr, sym) is getattr(jr._mod, sym)


def test_jev_receipts_accepts_clean_sha256_metadata(tmp_path: Path) -> None:
    ledger_path = tmp_path / "jev_receipts.jsonl"
    receipt = _clean_receipt()
    jr.validate_receipt_privacy(receipt)
    written = jr.append_receipt(receipt, path=ledger_path)
    assert ledger_path.exists()
    assert written["call_id"] == receipt["call_id"]


@pytest.mark.parametrize(
    "bad_patch",
    [
        {"meta": {"raw": b"\x89PNG\r\n\x1a\nrawbytes"}},
        {"meta": {"raw": bytearray(b"pixeldata")}},
        {"meta": {"blob": "iVBORw0KGgo" + ("A" * 24)}},
        {"meta": {"blob": "/9j/" + ("B" * 24)}},
        {"meta": {"uri": "data:image/png;base64," + ("C" * 24)}},
        {"cookie": "sid=abc"},
        {"nested": {"raw_headers": "x-test: 1"}},
        {"nested": {"authorization_header": "Ber" + "aer " + "tok" + "12345"}},
        {
            "meta": {
                "tok": (
                    "eyJ" + "aBcDeFgHiJ" + "."
                    + "eyJ" + "kLmNoPqRsT" + "."
                    + "uVwXyZ012345"
                )
            }
        },
        {"nested": {"screenshot_base64": "placeholder"}},
        {"image_digests": ["not-a-mapping"]},
        {"image_digests": [{"sha256": "short-hex"}]},
    ],
)
def test_jev_receipts_rejects_sensitive_or_raw_payloads(tmp_path: Path, bad_patch: dict) -> None:
    ledger_path = tmp_path / "jev_receipts_reject.jsonl"
    receipt = _clean_receipt(**bad_patch)
    with pytest.raises(jr.ReceiptPrivacyError):
        jr.validate_receipt_privacy(receipt)
    with pytest.raises(jr.ReceiptPrivacyError):
        jr.append_receipt(receipt, path=ledger_path)
    assert not ledger_path.exists()


# ---------------------------------------------------------------------------
# 4. Honest claims check on docs/W24B_ROUTING_ECONOMY.md & topology_router.py
# ---------------------------------------------------------------------------


def test_honest_hosted_jev_claims_in_docs_and_router() -> None:
    doc_text = (REPO_ROOT / "docs" / "W24B_ROUTING_ECONOMY.md").read_text(encoding="utf-8")
    router_text = (REPO_ROOT / "fractalpus" / "topology_router.py").read_text(encoding="utf-8")

    for label, text in (("W24B_ROUTING_ECONOMY.md", doc_text), ("topology_router.py", router_text)):
        assert "$0 local jev" not in text.lower(), f"Found legacy '$0 local Jev' in {label}"
        assert not re.search(r"<\s*200\s*ms", text, re.IGNORECASE), (
            f"Found misleading '<200ms' claim in {label}"
        )

    for marker in ("134.5", "402", "2,037", "0.042"):
        assert marker in doc_text, f"Missing honest baseline marker {marker!r} in W24B_ROUTING_ECONOMY.md"

    baseline = tr.HOSTED_JEV_LATENCY_BASELINE_MS
    assert baseline["text_p50_ms"] == pytest.approx(134.5)
    assert baseline["vision_p50_ms"] == pytest.approx(402.0)
    assert baseline["vision_p95_ms"] == pytest.approx(2037.0)


# ---------------------------------------------------------------------------
# 5. .gitignore behavior via git check-ignore
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "capture.mp4",
        "shot.png",
        "browser-profile/Default",
        "DevToolsActivePort",
        ".ops/jev_receipts.jsonl",
        ".ops/budget_ledger.db",
    ],
)
def test_gitignore_blocks_runtime_media_and_state(rel_path: str) -> None:
    proc = subprocess.run(
        ["git", "check-ignore", "-q", rel_path],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, f"Expected {rel_path!r} to be ignored by .gitignore"


@pytest.mark.parametrize(
    "rel_path",
    [
        "assets/ghost-in-the-shell-swarm-hands.jpg",
        "assets/logo.svg",
    ],
)
def test_gitignore_allows_tracked_repo_assets(rel_path: str) -> None:
    proc = subprocess.run(
        ["git", "check-ignore", "-q", rel_path],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 1, f"Expected {rel_path!r} NOT to be ignored by .gitignore"
