"""Behavioral and adversarial falsification tests for GX-2 #9218."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.memory_cells.context_economy_regression_crucible import (
    run_context_economy_crucible,
)
from fractalpus.memory_cells.context_relevance_scorer import ContextCandidate
from fractalpus.memory_cells.role_context_isolation_verifier import (
    RoleContextSlice,
    verify_role_context_isolation,
)


def _cand(
    item_id: str,
    *,
    roles: tuple[str, ...] = ("builder",),
    domain_terms: tuple[str, ...] = ("build",),
    pin_tier: str | None = None,
) -> ContextCandidate:
    return ContextCandidate(
        item_id=item_id,
        text=f"Payload for {item_id}",
        kind="memory",
        roles=roles,
        domain_terms=domain_terms,
        pin_tier=pin_tier,
    )


def test_role_pure_slice_passes() -> None:
    context_slice = RoleContextSlice(
        target_role="builder",
        items=(
            _cand("b1", roles=("builder",), domain_terms=("build",)),
            _cand("shared1", roles=("all",), domain_terms=("build",)),
            _cand("wild1", roles=("*",), domain_terms=()),
        ),
        allowed_domains=("build",),
    )
    receipt = verify_role_context_isolation(context_slice, now_ts=1_700_000_000.0)
    assert receipt.isolated is True
    assert receipt.leaked_items == ()
    assert receipt.leaked_item_ids == ()
    assert receipt.leaked_source_roles == ()
    assert receipt.failure_reasons == ()
    assert receipt.checked_count == 3


def test_off_role_item_fails_closed_with_exact_ids_and_source_roles() -> None:
    context_slice = RoleContextSlice(
        target_role="builder",
        items=(
            _cand("b_ok", roles=("builder",)),
            _cand("leak_cos", roles=("chief_of_staff",)),
            _cand("leak_skeptic", roles=("skeptic", "verifier")),
        ),
    )
    receipt = verify_role_context_isolation(context_slice, now_ts=1_700_000_000.0)
    assert receipt.isolated is False
    assert receipt.leaked_item_ids == ("leak_cos", "leak_skeptic")
    assert receipt.leaked_source_roles == ("chief_of_staff", "skeptic", "verifier")
    assert all(entry.reason == "off_role_leakage" for entry in receipt.leaked_items)


def test_forbidden_domain_fails_closed_even_when_pinned_exempt() -> None:
    context_slice = RoleContextSlice(
        target_role="builder",
        forbidden_domains=("secrets", "billing"),
        items=(
            _cand("b_ok", roles=("builder",), domain_terms=("build",)),
            _cand(
                "pinned_leak",
                roles=("all",),
                domain_terms=("secrets",),
                pin_tier="safety",
            ),
        ),
    )
    receipt = verify_role_context_isolation(context_slice, now_ts=1_700_000_000.0)
    assert receipt.isolated is False
    assert receipt.leaked_item_ids == ("pinned_leak",)
    assert receipt.leaked_items[0].reason == "forbidden_domain"


def test_disallowed_domain_fails_closed_when_allowed_domains_set() -> None:
    context_slice = RoleContextSlice(
        target_role="builder",
        allowed_domains=("build", "tests"),
        items=(
            _cand("b_ok", roles=("builder",), domain_terms=("build",)),
            _cand("domain_leak", roles=("builder",), domain_terms=("marketing",)),
        ),
    )
    receipt = verify_role_context_isolation(context_slice, now_ts=1_700_000_000.0)
    assert receipt.isolated is False
    assert receipt.leaked_item_ids == ("domain_leak",)
    assert receipt.leaked_items[0].reason == "disallowed_domain"


def test_exempt_pin_tiers_can_be_disabled() -> None:
    item = _cand("cross_role_safety", roles=("L0",), pin_tier="safety")
    default_receipt = verify_role_context_isolation(
        RoleContextSlice(target_role="builder", items=(item,)),
        now_ts=1_700_000_000.0,
    )
    assert default_receipt.isolated is True
    assert default_receipt.exempt_count == 1

    strict_receipt = verify_role_context_isolation(
        RoleContextSlice(
            target_role="builder",
            items=(item,),
            exempt_pin_tiers=frozenset(),
        ),
        now_ts=1_700_000_000.0,
    )
    assert strict_receipt.isolated is False
    assert strict_receipt.leaked_item_ids == ("cross_role_safety",)


def test_empty_target_role_fails_closed() -> None:
    receipt = verify_role_context_isolation(
        RoleContextSlice(target_role="   ", items=(_cand("b1"),)),
        now_ts=1_700_000_000.0,
    )
    assert receipt.isolated is False
    assert "empty_target_role" in receipt.failure_reasons


def test_receipt_json_roundtrip_is_utf8_no_bom(tmp_path: Path) -> None:
    receipt = verify_role_context_isolation(
        RoleContextSlice(target_role="verifier", items=(_cand("v1", roles=("verifier",)),)),
        now_ts=1_700_000_000.0,
    )
    out = receipt.write_receipt_json(tmp_path / "isolation.json")
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["isolated"] is True
    assert parsed["target_role"] == "verifier"
    assert parsed["leaked_items"] == []


def test_context_economy_crucible_wires_role_isolation() -> None:
    crucible_receipt = run_context_economy_crucible(now_ts=1_700_000_000.0)
    assert crucible_receipt.passed is True
    for scenario_result in crucible_receipt.scenarios:
        assert scenario_result.role_isolation_isolated is True
        assert scenario_result.leaked_item_ids == ()
        as_dict = scenario_result.to_dict()
        assert as_dict["role_isolation_isolated"] is True
        assert as_dict["leaked_item_ids"] == []
