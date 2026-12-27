"""Exercise the public AP10 consumers against real files and decision gates."""

from dataclasses import dataclass

import pytest

from fractalpus.contracts import (
    SCHEMA_PREFLIGHT_EVENT,
    WEB_ASSET_VERIFY_EVENT,
    ContractMismatch,
    freeze_contract,
    publish_contract,
    run_web_asset_contract_capsule,
    validate_contract,
    verify_web_asset_contract,
)
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.merkle_provenance import (
    GENESIS_HASH,
    MerkleProvenanceLedger,
    append_hook_provenance_receipt,
    build_release_merkle_tree,
    verify_ledger_file,
    verify_release_merkle_bundle,
)
from fractalpus.octopus_ledger import read_ledger_events, resolve_ledger_path


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    return tmp_path


def assert_pair(rows, organ, surface, event):
    invoked, effective = rows
    assert (invoked["state"], effective["state"]) == ("invoked", "effective")
    assert invoked["execution_id"] == effective["execution_id"]
    assert effective["execution_id"]
    assert invoked["event_id"] != effective["event_id"]
    assert not invoked["detail"]["operational_credit"]
    for row in rows:
        assert row["capability_id"] == organ
        assert row["phase"] == surface
        assert row["detail"]["event"] == event
    detail = effective["detail"]
    assert detail["decision_contract"]["default_on"] is True
    assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert detail["operational_credit"]
    assert evaluate_decision_effect_gates(effective)["effective_state"] == "EFFECTIVE"
    return detail["decision_effect"]["behavioral_delta"]


def test_hook_and_action_receipts_bind_the_persisted_chain(workspace):
    ops = workspace / "target" / ".ops"
    path = ops / "merkle_provenance.jsonl"
    hook = append_hook_provenance_receipt(
        path, tool_name="Edit", actor="post_tool_use", summary="private summary"
    )
    ledger = MerkleProvenanceLedger(path)
    action = ledger.record_action("custom", "builder", {"note": "private payload"})
    assert ledger.read_entries() == [hook, action]
    audit = verify_ledger_file(path)
    assert audit.valid and audit.merkle_root == action.merkle_root
    first, first_effect, second, second_effect = read_ledger_events(ops)
    for pair, previous, entry in (
        ((first, first_effect), GENESIS_HASH, hook),
        ((second, second_effect), hook.entry_hash, action),
    ):
        delta = assert_pair(
            pair, "fractalpus.merkle_provenance.ledger",
            "post_tool_use", "provenance.ledger.append_entry",
        )
        assert delta == {"before": previous, "after": entry.entry_hash}
        assert pair[-1]["detail"]["merkle_root"] == entry.merkle_root
    assert "private" not in resolve_ledger_path(ops).read_text()
    assert not any(
        str(row.get("capability_id") or "").startswith(
            ("fractalpus.merkle_provenance.", "fractalpus.contracts.")
        )
        for row in read_ledger_events()
    )


def test_failed_append_cannot_claim_a_commit(workspace):
    path = workspace / "broken.jsonl"
    path.write_text("invalid json")
    with pytest.raises(ValueError, match="Corrupt JSON"):
        append_hook_provenance_receipt(path, tool_name="Edit")
    assert path.read_text() == "invalid json"
    assert not any(row["state"] == "effective" for row in read_ledger_events())


@pytest.mark.parametrize("tampered", [False, True])
def test_release_preflight_decides_from_leaf_contents(tampered):
    bundle = build_release_merkle_tree({"artifact": {"version": "original"}})
    wire = bundle.to_dict()
    if tampered:
        wire["leaves"]["artifact"]["version"] = "untrusted replacement"
    result = verify_release_merkle_bundle(wire)
    assert result.valid is not tampered
    rows = read_ledger_events()
    delta = assert_pair(
        rows, "fractalpus.merkle_provenance.verifier", "pre_tool_use",
        "merkle_provenance.verifier.verify_release_merkle_bundle",
    )
    assert delta["after"] == ("rejected" if tampered else "verified")
    assert rows[-1]["detail"]["merkle_root"] == (None if tampered else bundle.merkle_root)
    assert "untrusted replacement" not in resolve_ledger_path().read_text()


@dataclass
class Release:
    artifacts: list[str]


@dataclass
class DriftedRelease:
    artifacts: str


def test_typed_preflight_accepts_a_pin_then_blocks_drift(workspace):
    args = ("release.v1", "builder", "dataclass")
    pin = publish_contract(workspace, *args, Release)
    assert pin == freeze_contract(*args, Release)
    assert not resolve_ledger_path().exists()
    check = (workspace, "release.v1", "builder", "publisher", "dataclass")
    assert validate_contract(*check, Release, expected_sha256=pin) == pin
    with pytest.raises(ContractMismatch, match="consumer schema drift") as blocked:
        validate_contract(*check, DriftedRelease, expected_sha256=pin)
    start, accepted, retry, rejected = read_ledger_events()
    for pair, outcome in (((start, accepted), "accepted"), ((retry, rejected), "blocked")):
        delta = assert_pair(
            pair, "fractalpus.contracts.schema_contracts", "pre_tool_use", SCHEMA_PREFLIGHT_EVENT
        )
        assert delta["after"] == outcome
        assert pair[-1]["detail"]["decision_effect"]["consumer_id"] == "publisher"
    assert rejected == blocked.value.receipt
    assert rejected["detail"]["actual_sha256"] == freeze_contract(*args, DriftedRelease)


@pytest.mark.parametrize("mime", ["text/javascript", "text/html"])
def test_capsule_runner_consumes_mime_decision(mime):
    asset = "/static/client.js"
    result = run_web_asset_contract_capsule(
        html_sources=[f'<script src="{asset}"></script>'],
        allowed_routes=["/static/"],
        served_responses={asset: (200, mime)},
    )
    assert result["ok"] == (mime == "text/javascript")
    assert result["report"]["extracted_assets"] == [asset]
    assert bool(result["report"]["mime_mismatches"]) != result["ok"]
    delta = assert_pair(
        read_ledger_events(), "fractalpus.contracts.web_asset_contract",
        "pre_tool_use", WEB_ASSET_VERIFY_EVENT,
    )
    assert delta["after"] == ("accepted" if result["ok"] else "rejected")
    assert asset not in resolve_ledger_path().read_text()


def test_empty_page_is_invoked_without_effective_credit():
    report = verify_web_asset_contract(html_sources=["<p>No local assets.</p>"])
    assert report.ok and not report.extracted_assets
    (invocation,) = read_ledger_events()
    assert invocation["state"] == "invoked"
    assert not invocation["detail"]["operational_credit"]


def test_unavailable_runtime_ledger_does_not_change_verdict(workspace, monkeypatch):
    blocked = workspace / "not-a-directory"
    blocked.write_text("unchanged")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(blocked))
    result = verify_release_merkle_bundle({})
    assert not result.valid and "malformed" in result.reason
    assert blocked.read_text() == "unchanged"
