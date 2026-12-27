"""Exercise the default Neuro-PBT and research consumers against a real ledger."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.neuro_pbt import run_firewalled_pbt_suite, synthesize_invariants
from fractalpus.octopus_ledger import read_ledger_events
from fractalpus.research import allocate_dynamic_excerpts, refresh_pyramid
from fractalpus.research.bitemporal_pyramid import load_pyramid_records


@pytest.fixture(autouse=True)
def isolated_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.delenv("JEV_API_KEY", raising=False)


def events(module: str) -> list[dict[str, Any]]:
    return [row for row in read_ledger_events() if row["organ_id"] == f"fractalpus.{module}"]


def verified_delta(
    rows: list[dict[str, Any]], event: str, surface: str = "pre_tool_use"
) -> dict[str, Any]:
    invoked, effective = rows
    assert (invoked["event_type"], effective["event_type"]) == ("invoked", "effective")
    assert invoked["execution_id"] == effective["execution_id"]
    assert invoked["event_id"] != effective["event_id"]
    assert not invoked["detail"]["operational_credit"]
    for row in rows:
        assert row["phase"] == row["detail"]["surface"] == surface
        assert row["detail"]["event"] == event
        assert row["provenance"] == "live_execution"
    detail = effective["detail"]
    assert detail["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert detail["operational_credit"]
    gates = evaluate_decision_effect_gates(effective)
    assert gates["effective_state"] == "EFFECTIVE"
    assert not gates["gate_failures"]
    assert gates["consumer_id"] != gates["producer_id"]
    delta = detail["decision_effect"]["behavioral_delta"]
    assert delta["before"] != delta["after"]
    return delta


def invoked_only(rows: list[dict[str, Any]]) -> None:
    (invoked,) = rows
    assert invoked["event_type"] == "invoked"
    assert not invoked["detail"]["operational_credit"]
    assert evaluate_decision_effect_gates(invoked)["effective_state"] == "INVOKED"


@pytest.mark.parametrize(("expression", "verdict"), [("abs(x)", "allow"), ("x + 1", "block")])
def test_firewall_consumes_bound_invariants(tmp_path: Path, expression: str, verdict: str) -> None:
    target = tmp_path / "candidate.py"
    target.write_text(f"def normalize(x: int) -> int:\n    return {expression}\n", encoding="utf-8")
    report = run_firewalled_pbt_suite(target)
    assert report.ok == (verdict == "allow"), report.counterexamples
    assert any(result.kind == "idempotence" for result in report.results)
    if not report.ok:
        assert any(ce.kind == "idempotence" for ce in report.counterexamples)
    synthesis = verified_delta(events("neuro_pbt.synthesizer"), "pbt_invariant_synthesis_ready")
    assert synthesis["after"] == len(report.results)
    firewall = verified_delta(events("neuro_pbt.runner"), "pbt_suite_firewall_verdict")
    assert firewall["after"] == verdict
    assert firewall["failed"] == report.failed
    assert not (tmp_path / ".ops" / "capability_ledger.jsonl").exists()


def test_missing_target_cannot_earn_a_block_verdict(tmp_path: Path) -> None:
    report = run_firewalled_pbt_suite(tmp_path / "missing.py")
    assert not report.ok
    assert any("target_module_missing" in ce.error for ce in report.counterexamples)
    invoked_only(events("neuro_pbt.runner"))
    assert not events("neuro_pbt.synthesizer")


def test_empty_suite_has_no_verified_trials(tmp_path: Path) -> None:
    target = tmp_path / "empty.py"
    target.write_text("constant = True\n", encoding="utf-8")
    report = run_firewalled_pbt_suite(target)
    assert not report.results
    invoked_only(events("neuro_pbt.synthesizer"))
    invoked_only(events("neuro_pbt.runner"))


def test_invalid_synthesis_preserves_parse_error() -> None:
    with pytest.raises(SyntaxError):
        synthesize_invariants("def broken(:\n")
    invoked_only(events("neuro_pbt.synthesizer"))


def test_water_filling_reassigns_unused_space_and_respects_sentence_end() -> None:
    short = "OK."
    first = "The claim was revised."
    long = f"{first} More detail follows."
    budget = len(short + first + " More")
    excerpts = allocate_dynamic_excerpts([{"text": short}, {"full_text": long}], batch_char_budget=budget)
    assert excerpts == [short, first]
    delta = verified_delta(events("research.content_extractor"), "content_extractor.excerpt_budget_allocated")
    assert delta["before"] == len(short + long)
    assert delta["after"] == sum(map(len, excerpts)) <= budget
    assert long not in str(read_ledger_events())


@pytest.mark.parametrize("budget", [0, len("Fits.")])
def test_no_excerpt_credit_for_empty_or_unchanged_output(budget: int) -> None:
    result = allocate_dynamic_excerpts([{"excerpt": "Fits."}], batch_char_budget=budget)
    assert result == (["Fits."] if budget else [""])
    invoked_only(events("research.content_extractor"))


def test_durable_claim_replacement_and_duplicate_refresh(tmp_path: Path) -> None:
    path = tmp_path / "claims.jsonl"
    url = "https://example.org/claim"
    original = {"url": url, "text": "Original finding."}
    revised = {"url": url, "text": "Revised finding."}
    created = refresh_pyramid([original], pyramid_path=path)
    before = load_pyramid_records(path)
    module = "research.bitemporal_pyramid"
    event = "bitemporal_pyramid.refresh_prior_art_claims"
    initial = events(module)
    added = verified_delta(initial, event, "bus_pre_dispatch")
    assert added["after"] == created["added"] == len(before)

    duplicate = refresh_pyramid([original], pyramid_path=path)
    assert duplicate["unchanged"] == len(before)
    assert load_pyramid_records(path) == before
    repeated = events(module)
    invoked_only(repeated[len(initial):])

    changed = refresh_pyramid([revised], pyramid_path=path)
    old, new = load_pyramid_records(path)
    assert old["invalid_at"] == new["valid_from"]
    assert old["superseded_by"] == new["claim_id"]
    assert new["parent_record_ids"] == [old["claim_id"]]
    assert new["summary"] == revised["text"]
    delta = verified_delta(events(module)[len(repeated):], event, "bus_pre_dispatch")
    assert delta["superseded"] == changed["superseded"] == len(before)
    assert delta["before"] == len(before)
    assert delta["after"] == len(load_pyramid_records(path))
    assert url not in str(read_ledger_events())


def test_failed_persistence_never_credits_a_claim(tmp_path: Path) -> None:
    obstacle = tmp_path / "file"
    obstacle.write_text("occupied", encoding="utf-8")
    with pytest.raises(OSError):
        refresh_pyramid([{"url": "https://example.org", "text": "Claim"}], pyramid_path=obstacle / "claims")
    assert obstacle.read_text(encoding="utf-8") == "occupied"
    invoked_only(events("research.bitemporal_pyramid"))
