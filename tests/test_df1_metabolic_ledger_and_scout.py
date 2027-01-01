"""Unit and structural guard tests for fractalpus.metabolic.ledger and bounty_scout."""

from __future__ import annotations

import ast
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from fractalpus.metabolic.bounty_scout import (
    BountyCandidate,
    is_license_compatible,
    load_bounty_fixture,
    parse_bounty_feed,
    rank_bounties,
    score_bounty,
)
from fractalpus.metabolic.ledger import (
    EarnedValueEntry,
    EstimatedSavingsEntry,
    MetabolicLedger,
    TokenSpendEntry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BOUNTY_SCOUT_PATH = REPO_ROOT / "fractalpus" / "metabolic" / "bounty_scout.py"


def _make_spend(
    entry_id: str,
    usd_spent: object,
    *,
    input_tokens: object = 100,
    output_tokens: object = 50,
) -> TokenSpendEntry:
    return TokenSpendEntry(
        entry_id=entry_id,
        timestamp_utc="2027-01-01T00:00:00Z",
        provider="openai",
        model="gpt-test",
        input_tokens=input_tokens,  # type: ignore[arg-type]
        output_tokens=output_tokens,  # type: ignore[arg-type]
        usd_spent=usd_spent,  # type: ignore[arg-type]
        epic=10,
        issue=20,
    )


def _make_earned(entry_id: str, verified_earned_usd: object) -> EarnedValueEntry:
    return EarnedValueEntry(
        entry_id=entry_id,
        timestamp_utc="2027-01-01T00:01:00Z",
        source="bounty",
        reference="ref-1",
        verified_earned_usd=verified_earned_usd,  # type: ignore[arg-type]
        epic=10,
        issue=20,
    )


def _make_savings(entry_id: str, estimated_savings_usd: object) -> EstimatedSavingsEntry:
    return EstimatedSavingsEntry(
        entry_id=entry_id,
        timestamp_utc="2027-01-01T00:02:00Z",
        source="cache_hit",
        estimated_savings_usd=estimated_savings_usd,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 1. Exact cent arithmetic & classic decimal trap
# ---------------------------------------------------------------------------


def test_exact_cent_arithmetic_avoids_float_trap(tmp_path: Path) -> None:
    ledger = MetabolicLedger(tmp_path / "ledger.jsonl")
    ledger.append_spend(_make_spend("s1", Decimal("0.10")))
    ledger.append_spend(_make_spend("s2", Decimal("0.20")))
    ledger.append_earned(_make_earned("e1", Decimal("0.10")))
    ledger.append_earned(_make_earned("e2", Decimal("0.20")))

    summary = ledger.summarize()
    assert summary.token_usd_spent == Decimal("0.30")
    assert summary.verified_earned_usd == Decimal("0.30")
    assert summary.net_usd == Decimal("0.00")
    assert summary.roi_ratio == Decimal("1.0000")
    assert summary.spend_count == 2
    assert summary.earned_count == 2
    assert summary.estimated_savings_count == 0


def test_exact_cent_net_and_roi_ratio(tmp_path: Path) -> None:
    ledger = MetabolicLedger(tmp_path / "ledger.jsonl")
    ledger.append_spend(_make_spend("s1", Decimal("0.10")))
    ledger.append_spend(_make_spend("s2", Decimal("0.20")))
    ledger.append_earned(_make_earned("e1", Decimal("0.90")))

    summary = ledger.summarize()
    assert summary.token_usd_spent == Decimal("0.30")
    assert summary.verified_earned_usd == Decimal("0.90")
    assert summary.net_usd == Decimal("0.60")
    assert summary.roi_ratio == Decimal("3.0000")


# ---------------------------------------------------------------------------
# 2. Honesty separation
# ---------------------------------------------------------------------------


def test_estimated_savings_never_inflates_verified_metrics(tmp_path: Path) -> None:
    ledger = MetabolicLedger(tmp_path / "ledger.jsonl")
    ledger.append_spend(_make_spend("s1", Decimal("10.00")))
    ledger.append_earned(_make_earned("e1", Decimal("25.00")))
    ledger.append_estimated_savings(_make_savings("sv1", Decimal("9999.99")))

    summary = ledger.summarize()
    assert summary.token_usd_spent == Decimal("10.00")
    assert summary.verified_earned_usd == Decimal("25.00")
    assert summary.estimated_savings_usd == Decimal("9999.99")
    assert summary.net_usd == Decimal("15.00")
    assert summary.roi_ratio == Decimal("2.5000")
    assert summary.estimated_savings_count == 1


# ---------------------------------------------------------------------------
# 3. Zero-spend edge case
# ---------------------------------------------------------------------------


def test_zero_spend_returns_none_roi_ratio(tmp_path: Path) -> None:
    ledger = MetabolicLedger(tmp_path / "empty.jsonl")
    empty_summary = ledger.summarize()
    assert empty_summary.token_usd_spent == Decimal("0.00")
    assert empty_summary.verified_earned_usd == Decimal("0.00")
    assert empty_summary.net_usd == Decimal("0.00")
    assert empty_summary.roi_ratio is None

    ledger.append_earned(_make_earned("e1", Decimal("50.00")))
    summary = ledger.summarize()
    assert summary.token_usd_spent == Decimal("0.00")
    assert summary.verified_earned_usd == Decimal("50.00")
    assert summary.net_usd == Decimal("50.00")
    assert summary.roi_ratio is None


# ---------------------------------------------------------------------------
# 4. Fail-closed validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_amount",
    [
        Decimal("-0.01"),
        Decimal(-100),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
        None,
        "",
        "not-a-number",
    ],
)
def test_invalid_amounts_raise_value_error(bad_amount: object) -> None:
    with pytest.raises(ValueError):
        _make_spend("s-bad", bad_amount)
    with pytest.raises(ValueError):
        _make_earned("e-bad", bad_amount)
    with pytest.raises(ValueError):
        _make_savings("sv-bad", bad_amount)


@pytest.mark.parametrize("bad_tokens", [-1, -100, True, False, 1.5, "10"])
def test_invalid_token_counts_raise_value_error(bad_tokens: object) -> None:
    with pytest.raises(ValueError):
        _make_spend("s-bad-in", Decimal("1.00"), input_tokens=bad_tokens)
    with pytest.raises(ValueError):
        _make_spend("s-bad-out", Decimal("1.00"), output_tokens=bad_tokens)


@pytest.mark.parametrize("bad_usd", ["-1.00", "NaN", "sNaN", "Infinity", "-Infinity", True])
def test_corrupted_jsonl_lines_raise_value_error(tmp_path: Path, bad_usd: object) -> None:
    ledger_path = tmp_path / "corrupt.jsonl"
    record = {
        "entry_type": "spend",
        "entry_id": "bad-1",
        "timestamp_utc": "2027-01-01T00:00:00Z",
        "provider": "openai",
        "model": "gpt-test",
        "input_tokens": 10,
        "output_tokens": 5,
        "usd_spent": bad_usd,
    }
    ledger_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    ledger = MetabolicLedger(ledger_path)
    with pytest.raises(ValueError):
        ledger.read_entries()


def test_corrupted_json_syntax_raises_value_error(tmp_path: Path) -> None:
    ledger_path = tmp_path / "bad_json.jsonl"
    ledger_path.write_text("{not valid json\n", encoding="utf-8")

    with pytest.raises(ValueError):
        MetabolicLedger(ledger_path).read_entries()


# ---------------------------------------------------------------------------
# 5. Append-only persistence across separate instances
# ---------------------------------------------------------------------------


def test_append_only_persistence_across_instances(tmp_path: Path) -> None:
    ledger_path = tmp_path / "persist.jsonl"

    first = MetabolicLedger(ledger_path)
    first.append_spend(_make_spend("s1", Decimal("1.25")))
    first.append_earned(_make_earned("e1", Decimal("5.00")))

    second = MetabolicLedger(ledger_path)
    second.append_spend(_make_spend("s2", Decimal("0.75")))
    second.append_estimated_savings(_make_savings("sv1", Decimal("12.50")))

    third = MetabolicLedger(ledger_path)
    entries = third.read_entries()
    assert len(entries) == 4
    assert [e.entry_id for e in entries] == ["s1", "e1", "s2", "sv1"]

    summary = third.summarize()
    assert summary.token_usd_spent == Decimal("2.00")
    assert summary.verified_earned_usd == Decimal("5.00")
    assert summary.estimated_savings_usd == Decimal("12.50")
    assert summary.net_usd == Decimal("3.00")
    assert summary.roi_ratio == Decimal("2.5000")


# ---------------------------------------------------------------------------
# 6. bounty_scout.py deterministic ranking on read-only JSON fixture
# ---------------------------------------------------------------------------


def _sample_fixture_payload() -> dict[str, list[dict[str, object]]]:
    return {
        "bounties": [
            {
                "bounty_id": "b-high-tested",
                "title": "Fix parser bug",
                "repo": "org/alpha",
                "url": "https://example.invalid/b-high-tested",
                "reward_usd": "100.00",
                "license_spdx": "MIT",
                "has_automated_tests": True,
                "test_coverage_score": "0.90",
                "estimated_token_cost_usd": "10.00",
                "tags": ["python", "parser"],
            },
            {
                "bounty_id": "b-high-untested",
                "title": "Add CLI flag",
                "repo": "org/beta",
                "url": "https://example.invalid/b-high-untested",
                "reward_usd": "100.00",
                "license_spdx": "apache-2.0",
                "has_automated_tests": False,
                "test_coverage_score": "0.10",
                "estimated_token_cost_usd": "10.00",
            },
            {
                "bounty_id": "b-bad-license",
                "title": "Proprietary fix",
                "repo": "org/gamma",
                "url": "https://example.invalid/b-bad-license",
                "reward_usd": "500.00",
                "license_spdx": "GPL-3.0-only",
                "has_automated_tests": True,
                "test_coverage_score": "1.00",
                "estimated_token_cost_usd": "10.00",
            },
            {
                "bounty_id": "b-negative-net",
                "title": "Tiny reward",
                "repo": "org/delta",
                "url": "https://example.invalid/b-negative-net",
                "reward_usd": "5.00",
                "license_spdx": "BSD-3-Clause",
                "has_automated_tests": True,
                "test_coverage_score": "0.80",
                "estimated_token_cost_usd": "10.00",
            },
        ]
    }


def test_bounty_scout_license_compatibility() -> None:
    assert is_license_compatible("MIT") is True
    assert is_license_compatible("mit") is True
    assert is_license_compatible("Apache-2.0") is True
    assert is_license_compatible("BSD-3-Clause") is True
    assert is_license_compatible("GPL-3.0-only") is False
    assert is_license_compatible("AGPL-3.0") is False
    assert is_license_compatible("") is False


def test_bounty_scout_deterministic_ranking_and_scoring(tmp_path: Path) -> None:
    fixture_path = tmp_path / "bounties.json"
    payload = _sample_fixture_payload()
    fixture_path.write_text(json.dumps(payload), encoding="utf-8")

    candidates = load_bounty_fixture(fixture_path)
    baseline_ranked = rank_bounties(candidates)
    baseline_ids = [item.candidate.bounty_id for item in baseline_ranked]

    assert baseline_ids[:2] == ["b-high-tested", "b-high-untested"]
    assert set(baseline_ids[2:]) == {"b-bad-license", "b-negative-net"}

    by_id = {item.candidate.bounty_id: item for item in baseline_ranked}
    assert by_id["b-high-tested"].feasible is True
    assert by_id["b-high-untested"].feasible is True
    assert by_id["b-high-tested"].score > by_id["b-high-untested"].score
    assert by_id["b-high-tested"].estimated_net_usd == Decimal("90.00")
    assert by_id["b-high-tested"].estimated_roi_ratio == Decimal("10.0000")

    assert by_id["b-bad-license"].feasible is False
    assert by_id["b-bad-license"].score == Decimal("0.00")
    assert any("incompatible_license" in r for r in by_id["b-bad-license"].rejection_reasons)

    assert by_id["b-negative-net"].feasible is False
    assert by_id["b-negative-net"].score == Decimal("0.00")
    assert "non_positive_net_usd" in by_id["b-negative-net"].rejection_reasons

    # Stability across shuffled input order
    rng = random.Random(42)
    for _ in range(5):
        shuffled = list(candidates)
        rng.shuffle(shuffled)
        assert [item.candidate.bounty_id for item in rank_bounties(shuffled)] == baseline_ids


def test_bounty_scout_zero_cost_roi_none() -> None:
    candidate = BountyCandidate(
        bounty_id="zero-cost",
        title="Free win",
        repo="org/free",
        url="https://example.invalid/zero-cost",
        reward_usd=Decimal("25.00"),
        license_spdx="MIT",
        has_automated_tests=True,
        test_coverage_score=Decimal("0.5"),
        estimated_token_cost_usd=Decimal("0.00"),
    )
    ranked = score_bounty(candidate)
    assert ranked.feasible is True
    assert ranked.estimated_net_usd == Decimal("25.00")
    assert ranked.estimated_roi_ratio is None


def test_parse_bounty_feed_accepts_list() -> None:
    items = _sample_fixture_payload()["bounties"]
    parsed = parse_bounty_feed(items)
    assert len(parsed) == 4


# ---------------------------------------------------------------------------
# 7. Static/structural guard test for bounty_scout.py zero-write wall
# ---------------------------------------------------------------------------


def test_bounty_scout_has_no_forbidden_imports_or_write_tokens() -> None:
    source = BOUNTY_SCOUT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(BOUNTY_SCOUT_PATH))

    forbidden_modules = {"subprocess", "http.client", "urllib", "requests", "socket"}
    imported_modules: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules.add(node.module)

    for module_name in imported_modules:
        for forbidden in forbidden_modules:
            assert module_name != forbidden and not module_name.startswith(f"{forbidden}."), (
                f"Forbidden import found in bounty_scout.py: {module_name}"
            )

    forbidden_tokens = ("POST", "PUT", "PATCH", "DELETE", "git push", "gh pr create")
    for token in forbidden_tokens:
        assert token not in source, f"Forbidden write/submit token found in bounty_scout.py: {token}"
