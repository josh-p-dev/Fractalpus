"""Behavioral integration tests for MG07 graveyard recall, memory rollup, and federation consent wiring.

All tests operate on isolated ``tmp_path`` directories with real filesystem I/O,
zero mocks, and zero network calls. Synthetic leak vectors (keys, tokens, local
paths, capture filenames) are assembled dynamically so repository hygiene scans
never see literal secret patterns or machine-local usernames.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_consent.capsule_guard import (
    CAPSULE_KINDS,
    CapsuleScanReport,
    build_federation_capsule,
    validate_proof_carrying_capsule,
)
from fractalpus.federation_consent.consent_store import (
    load_consent_record,
    record_consent_decision,
)
from fractalpus.federation_consent.federation_gate import (
    FEDERATION_CAPABILITY_EXPORT,
    FEDERATION_CAPABILITY_IMPORT,
    ConsentGatedFederation,
    FederationBoundaryStatus,
    FederationImportResult,
    FederationTransferReceipt,
)
from fractalpus.federation_consent.onboarding import (
    CONSENT_CHOICES,
    ONBOARDING_TAG,
    OnboardingDirective,
    evaluate_onboarding_prompt,
)
from fractalpus.graveyard_cells import recall as recall_mod
from fractalpus.graveyard_cells.blackboard_compat import blackboard_post
from fractalpus.graveyard_cells.scar_store import record_graveyard_scar
from fractalpus import memory_rollup


# ---------------------------------------------------------------------------
# Helpers (dynamic synthetic leak vectors, zero literal secrets/usernames)
# ---------------------------------------------------------------------------


def _make_pcc(
    *,
    producer_repo_slug: str = "acme/repo-alpha",
    title: str = "Verified retry proof capsule",
    payload: dict[str, Any] | None = None,
    tags: tuple[str, ...] = ("pcc", "verified"),
    created_utc: str = "2026-12-27T00:00:00Z",
    kind: str = "proof_carrying_capsule",
) -> dict[str, Any]:
    return build_federation_capsule(
        kind=kind,
        producer_repo_slug=producer_repo_slug,
        title=title,
        payload=payload
        if payload is not None
        else {
            "summary": "Verified retry recipe with Merkle receipt",
            "scar_class": "transient_io",
            "proof": {
                "algorithm": "sha256",
                "receipt_id": "rcpt-mg07-001",
                "checks_passed": ["unit", "integrity"],
            },
        },
        tags=tags,
        created_utc=created_utc,
    )


def _write_repo_config(repo_root: Path, data: dict[str, Any]) -> Path:
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cfg_path


def _write_global_consent(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _read_ledger_events(repo_root: Path) -> list[dict[str, Any]]:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _synthetic_api_key() -> str:
    return "sk" + "-proj-" + ("A1b2" * 6)


def _synthetic_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\" + "alice\\notes.txt"


def _synthetic_posix_user_path() -> str:
    return "/ho" + "me/" + "bob/private.md"


def _synthetic_capture_name() -> str:
    return "shot" + ".cul-capture.png"


def _synthetic_gh_token() -> str:
    return "gh" + "p_" + ("Z" * 24)


# ---------------------------------------------------------------------------
# 1. Strict fail-closed federation consent boundary & zero disk writes
# ---------------------------------------------------------------------------


def test_unasked_boundary_fails_closed_with_zero_disk_writes(tmp_path: Path) -> None:
    repo = tmp_path / "repo_unasked"
    repo.mkdir()
    global_consent = tmp_path / "nonexistent_global" / "consent.json"
    fed_dir = tmp_path / "fed_unasked"

    gate = ConsentGatedFederation()
    boundary = gate.check_consent_boundary(repo, global_consent_path=global_consent)
    assert isinstance(boundary, FederationBoundaryStatus)
    assert boundary.allowed is False
    assert boundary.reason == "consent_unasked"
    assert boundary.consent_state == "unasked"
    assert boundary.scope == "none"
    bd = boundary.to_dict()
    assert bd["allowed"] is False
    assert bd["reason"] == "consent_unasked"
    assert bd["consent_state"] == "unasked"

    pcc = _make_pcc()
    exp_generic = gate.export_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(exp_generic, FederationTransferReceipt)
    assert exp_generic.status == "BLOCKED"
    assert exp_generic.reason == "consent_unasked"
    assert exp_generic.bytes_written == 0

    exp_pcc = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(exp_pcc, FederationTransferReceipt)
    assert exp_pcc.status == "BLOCKED"
    assert exp_pcc.reason == "consent_unasked"
    assert exp_pcc.bytes_written == 0

    assert not fed_dir.exists()
    assert not global_consent.exists()
    assert not global_consent.parent.exists()

    # Pre-place a valid PCC on disk; imports must still block with zero bytes read.
    capsules_dir = fed_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    digest = pcc["capsule_id"].split(":", 1)[1]
    (capsules_dir / f"{digest}.json").write_text(json.dumps(pcc), encoding="utf-8")

    imp_generic = gate.import_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(imp_generic, FederationImportResult)
    assert imp_generic.status == "BLOCKED"
    assert imp_generic.reason == "consent_unasked"
    assert imp_generic.capsules == ()
    assert imp_generic.bytes_read == 0

    imp_pcc = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(imp_pcc, FederationImportResult)
    assert imp_pcc.status == "BLOCKED"
    assert imp_pcc.reason == "consent_unasked"
    assert imp_pcc.capsules == ()
    assert imp_pcc.bytes_read == 0

    assert not global_consent.exists()
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()


def test_declined_and_repo_declined_beats_global_granted(tmp_path: Path) -> None:
    repo = tmp_path / "repo_declined"
    repo.mkdir()
    global_consent = tmp_path / "global_declined" / "consent.json"
    fed_dir = tmp_path / "fed_declined"

    record_consent_decision(
        repo,
        consent_state="declined",
        global_consent_path=global_consent,
        persist_global=True,
    )

    gate = ConsentGatedFederation()
    boundary = gate.check_consent_boundary(repo, global_consent_path=global_consent)
    assert boundary.allowed is False
    assert boundary.reason == "consent_declined"
    assert boundary.consent_state == "declined"

    # Overwrite global consent to granted/all_local_repos; repo-level declined must win.
    _write_global_consent(
        global_consent,
        {
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
            "allowed_peer_repos": [],
        },
    )

    boundary_override = gate.check_consent_boundary(repo, global_consent_path=global_consent)
    assert boundary_override.allowed is False
    assert boundary_override.reason == "consent_declined"
    assert boundary_override.consent_state == "declined"

    pcc = _make_pcc()
    exp = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert exp.status == "BLOCKED"
    assert exp.reason == "consent_declined"
    assert exp.bytes_written == 0
    assert not fed_dir.exists()

    capsules_dir = fed_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    digest = pcc["capsule_id"].split(":", 1)[1]
    (capsules_dir / f"{digest}.json").write_text(json.dumps(pcc), encoding="utf-8")

    imp = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert imp.status == "BLOCKED"
    assert imp.reason == "consent_declined"
    assert imp.capsules == ()
    assert imp.bytes_read == 0


def test_airgap_mode_overrides_granted(tmp_path: Path) -> None:
    repo = tmp_path / "repo_airgap"
    _write_repo_config(
        repo,
        {
            "privacy": {"airgap_mode": True},
            "federation": {
                "consent_state": "granted",
                "enabled": True,
                "scope": "all_local_repos",
            },
        },
    )
    global_consent = tmp_path / "global_airgap.json"
    _write_global_consent(
        global_consent,
        {
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
        },
    )
    fed_dir = tmp_path / "fed_airgap"

    gate = ConsentGatedFederation()
    boundary = gate.check_consent_boundary(repo, global_consent_path=global_consent)
    assert boundary.allowed is False
    assert boundary.reason == "airgap_blocked"
    assert boundary.source == "airgap_override"

    pcc = _make_pcc()
    exp = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert exp.status == "BLOCKED"
    assert exp.reason == "airgap_blocked"
    assert exp.bytes_written == 0
    assert not fed_dir.exists()

    capsules_dir = fed_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    digest = pcc["capsule_id"].split(":", 1)[1]
    (capsules_dir / f"{digest}.json").write_text(json.dumps(pcc), encoding="utf-8")

    imp = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert imp.status == "BLOCKED"
    assert imp.reason == "airgap_blocked"
    assert imp.capsules == ()
    assert imp.bytes_read == 0


def test_selected_peer_repos_boundary_and_pcc_enforcement(tmp_path: Path) -> None:
    repo = tmp_path / "repo_peers"
    repo.mkdir()
    global_consent = tmp_path / "global_peers.json"
    fed_dir = tmp_path / "fed_peers"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="selected_peer_repos",
        allowed_peer_repos=("acme/peer-allow",),
        global_consent_path=global_consent,
    )

    gate = ConsentGatedFederation()
    for disallowed in (None, "", "acme/peer-deny"):
        b = gate.check_consent_boundary(
            repo,
            global_consent_path=global_consent,
            peer_repo=disallowed,
        )
        assert b.allowed is False
        assert b.reason == "peer_not_allowlisted"
        assert b.consent_state == "granted"
        assert b.scope == "selected_peer_repos"

    b_ok = gate.check_consent_boundary(
        repo,
        global_consent_path=global_consent,
        peer_repo="acme/peer-allow",
    )
    assert b_ok.allowed is True
    assert b_ok.reason == "ok"
    assert b_ok.scope == "selected_peer_repos"

    pcc = _make_pcc(producer_repo_slug="acme/peer-allow")
    exp_blocked = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        target_peer_repo="acme/peer-deny",
    )
    assert exp_blocked.status == "BLOCKED"
    assert exp_blocked.reason == "peer_not_allowlisted"
    assert exp_blocked.bytes_written == 0
    assert not fed_dir.exists()

    exp_ok = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        target_peer_repo="acme/peer-allow",
    )
    assert exp_ok.status == "EXPORTED"
    assert exp_ok.bytes_written > 0

    imp_blocked = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        source_peer_repo="acme/peer-deny",
    )
    assert imp_blocked.status == "BLOCKED"
    assert imp_blocked.reason == "peer_not_allowlisted"
    assert imp_blocked.capsules == ()
    assert imp_blocked.bytes_read == 0

    imp_ok = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        source_peer_repo="acme/peer-allow",
    )
    assert imp_ok.status == "OK"
    assert len(imp_ok.capsules) == 1
    assert imp_ok.capsules[0]["capsule_id"] == pcc["capsule_id"]


def test_onboarding_prompt_uses_real_boundary_and_sample_capsule(tmp_path: Path) -> None:
    repo = tmp_path / "repo_onboard"
    repo.mkdir()
    global_consent = tmp_path / "missing_global" / "consent.json"

    first = evaluate_onboarding_prompt(
        repo,
        trigger="SessionStart",
        global_consent_path=global_consent,
        mark_prompted=True,
        sample_capsule=_make_pcc(),
    )
    assert isinstance(first, OnboardingDirective)
    assert first.should_prompt is True
    assert first.consent_state == "unasked"
    assert ONBOARDING_TAG in first.directive_text
    assert "ProofCarryingCapsule" in first.directive_text
    assert first.ask_question_payload is not None
    assert first.ask_question_payload["options"] == list(CONSENT_CHOICES)
    assert not global_consent.exists()
    assert not global_consent.parent.exists()

    # Second call must not nag.
    second = evaluate_onboarding_prompt(
        repo,
        trigger="SessionStart",
        global_consent_path=global_consent,
        mark_prompted=True,
    )
    assert second.should_prompt is False
    assert second.directive_text == ""
    assert second.ask_question_payload is None

    # Invalid sample_capsule on a fresh unasked repo is handled cleanly (no crash).
    repo_bad_sample = tmp_path / "repo_onboard_bad_sample"
    repo_bad_sample.mkdir()
    bad_sample = _make_pcc(kind="research_pack")
    directive_bad = evaluate_onboarding_prompt(
        repo_bad_sample,
        trigger="SessionStart",
        global_consent_path=global_consent,
        mark_prompted=False,
        sample_capsule=bad_sample,
    )
    assert isinstance(directive_bad, OnboardingDirective)
    assert directive_bad.should_prompt is True
    assert directive_bad.consent_state == "unasked"
    assert not (repo_bad_sample / ".ops").exists()

    # Declined, granted, and airgap repos must all suppress with zero writes to global_consent.
    for state, scope in (("declined", "none"), ("granted", "all_local_repos")):
        r = tmp_path / f"repo_onboard_{state}"
        r.mkdir()
        gc = tmp_path / f"global_onboard_{state}.json"
        record_consent_decision(
            r,
            consent_state=state,
            scope=scope,
            global_consent_path=gc,
            persist_global=False,
        )
        d = evaluate_onboarding_prompt(r, global_consent_path=gc, mark_prompted=True)
        assert d.should_prompt is False
        assert d.consent_state == state
        assert d.directive_text == ""
        assert d.ask_question_payload is None

    repo_airgap = tmp_path / "repo_onboard_airgap"
    _write_repo_config(
        repo_airgap,
        {
            "privacy": {"airgap_mode": True},
            "federation": {"consent_state": "unasked", "enabled": False},
        },
    )
    d_air = evaluate_onboarding_prompt(
        repo_airgap,
        global_consent_path=global_consent,
        mark_prompted=True,
    )
    assert d_air.should_prompt is False
    assert d_air.directive_text == ""
    assert d_air.ask_question_payload is None
    assert load_consent_record(repo_airgap, global_consent_path=global_consent).source == "airgap_override"


# ---------------------------------------------------------------------------
# 2. ProofCarryingCapsule round-trip, tamper detection, Hard Privacy Rail, ledger
# ---------------------------------------------------------------------------


def test_pcc_round_trip_and_canonical_ledger_provenance(tmp_path: Path) -> None:
    repo = tmp_path / "repo_pcc_rt"
    repo.mkdir()
    global_consent = tmp_path / "global_pcc_rt.json"
    fed_dir = tmp_path / "fed_pcc_rt"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    pcc = _make_pcc()
    gate = ConsentGatedFederation()
    exp = gate.export_proof_carrying_capsule(
        repo,
        pcc,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        record_ledger=True,
    )
    assert exp.status == "EXPORTED"
    assert exp.reason == "ok"
    assert exp.bytes_written > 0
    assert exp.capsule_id == pcc["capsule_id"]
    assert exp.merkle_leaf_hash == pcc["merkle_leaf_hash"]
    assert exp.capsule_id is not None and exp.capsule_id.startswith("sha256:")

    digest = exp.capsule_id.split(":", 1)[1]
    capsule_file = fed_dir / "capsules" / f"{digest}.json"
    assert capsule_file.is_file()

    imp = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        record_ledger=True,
    )
    assert imp.status == "OK"
    assert len(imp.capsules) == 1
    assert len(imp.rejected) == 0
    assert imp.bytes_read > 0
    assert imp.capsules[0]["capsule_id"] == pcc["capsule_id"]

    events = _read_ledger_events(repo)
    assert len(events) >= 4
    export_events = [e for e in events if e.get("capability_id") == FEDERATION_CAPABILITY_EXPORT]
    import_events = [e for e in events if e.get("capability_id") == FEDERATION_CAPABILITY_IMPORT]
    assert {e.get("stage") for e in export_events} == {"invoked", "effective"}
    assert {e.get("stage") for e in import_events} == {"invoked", "effective"}

    for ev in export_events + import_events:
        assert isinstance(ev.get("provenance"), str), f"provenance must be str, got {ev.get('provenance')!r}"
        assert ev["provenance"] == "live_execution"
        detail = ev.get("detail")
        assert isinstance(detail, dict), f"expected structured detail dict in {ev!r}"

    for ev in export_events:
        detail = ev["detail"]
        assert detail.get("capsule_id") == pcc["capsule_id"]
        assert detail.get("merkle_leaf_hash") == pcc["merkle_leaf_hash"]
        assert detail.get("consent_state") == "granted"
        assert detail.get("scope") == "all_local_repos"

    exp_invoked = next(e for e in export_events if e["stage"] == "invoked")
    exp_effective = next(e for e in export_events if e["stage"] == "effective")
    assert exp_effective.get("parent_event_id") == exp_invoked.get("event_id")

    for ev in import_events:
        detail = ev["detail"]
        assert detail.get("consent_state") == "granted"
        assert detail.get("scope") == "all_local_repos"


def test_validate_proof_carrying_capsule_rejects_invalid_and_accepts_valid() -> None:
    assert "proof_carrying_capsule" in CAPSULE_KINDS

    # Clean PCC with valid non-empty proof dict inside payload passes.
    valid_pcc = _make_pcc()
    ok, reason, report = validate_proof_carrying_capsule(valid_pcc)
    assert ok is True
    assert reason == "ok"
    assert isinstance(report, CapsuleScanReport)
    assert report.clean is True

    # Non-mapping capsule rejected.
    ok, reason, _ = validate_proof_carrying_capsule("not-a-mapping")  # type: ignore[arg-type]
    assert ok is False
    assert reason == "invalid_capsule_type"

    # Non-PCC kind rejected with exact reason.
    rp = _make_pcc(kind="research_pack")
    ok, reason, _ = validate_proof_carrying_capsule(rp)
    assert ok is False
    assert reason == "invalid_proof_carrying_capsule_kind"

    # Tampered payload rejected.
    tampered_payload = dict(valid_pcc)
    tampered_payload["payload"] = {**valid_pcc["payload"], "summary": "TAMPERED"}
    ok, reason, _ = validate_proof_carrying_capsule(tampered_payload)
    assert ok is False
    assert reason in {"capsule_id_mismatch", "merkle_leaf_hash_mismatch"}

    # Explicit capsule_id mismatch.
    bad_id = dict(valid_pcc)
    bad_id["capsule_id"] = "sha256:" + ("0" * 64)
    ok, reason, _ = validate_proof_carrying_capsule(bad_id)
    assert ok is False
    assert reason == "capsule_id_mismatch"

    # Explicit merkle_leaf_hash mismatch.
    bad_merkle = dict(valid_pcc)
    bad_merkle["merkle_leaf_hash"] = "f" * 64
    ok, reason, _ = validate_proof_carrying_capsule(bad_merkle)
    assert ok is False
    assert reason == "merkle_leaf_hash_mismatch"

    # Invalid proof metadata at top-level and inside payload.
    for bad_proof in ({}, "string", None, ["not", "mapping"]):
        top_level_bad = dict(valid_pcc)
        top_level_bad["proof"] = bad_proof
        ok, reason, _ = validate_proof_carrying_capsule(top_level_bad)
        assert ok is False, f"expected top-level proof={bad_proof!r} to be rejected"
        assert reason == "top_level_proof_not_hashed"

        payload_bad = _make_pcc(payload={"summary": "bad proof test", "proof": bad_proof})
        ok, reason, _ = validate_proof_carrying_capsule(payload_bad)
        assert ok is False, f"expected payload.proof={bad_proof!r} to be rejected"
        assert reason == "invalid_proof_metadata"

    # Hard Privacy Rail violations (dynamically constructed).
    leak_cases: list[tuple[str, dict[str, Any], tuple[str, ...], tuple[str, ...]]] = [
        ("api_key", {"summary": f"oops {_synthetic_api_key()}"}, (), ()),
        ("gh_token", {"summary": f"oops {_synthetic_gh_token()}"}, (), ()),
        ("win_path", {"summary": f"path {_synthetic_win_user_path()}"}, (), ()),
        ("posix_path", {"summary": f"path {_synthetic_posix_user_path()}"}, (), ()),
        ("capture", {"artifact": _synthetic_capture_name()}, (), ()),
        ("forbidden_slug", {"summary": "touches private-acme/secret-repo"}, (), ("private-acme/secret-repo",)),
        ("forbidden_username", {"summary": "authored by syntheticuser99"}, ("syntheticuser99",), ()),
    ]
    for label, bad_payload, bad_users, bad_slugs in leak_cases:
        leaky = _make_pcc(payload=bad_payload)
        ok, reason, scan = validate_proof_carrying_capsule(
            leaky,
            forbidden_usernames=bad_users,
            forbidden_slugs=bad_slugs,
        )
        assert ok is False, f"expected leak {label} to fail validation"
        assert reason == "privacy_violation"
        assert scan.clean is False
        assert len(scan.violations) >= 1


def test_import_and_export_pcc_reject_non_pcc_tampered_and_invalid_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo_pcc_rej"
    repo.mkdir()
    global_consent = tmp_path / "global_pcc_rej.json"
    fed_dir = tmp_path / "fed_pcc_rej"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    gate = ConsentGatedFederation()

    # Export rejects non-PCC, tampered PCC, invalid proof, and privacy leak with 0 writes.
    rp = _make_pcc(kind="research_pack")
    for bad_cap in (
        rp,
        {**_make_pcc(), "capsule_id": "sha256:" + ("1" * 64)},
        _make_pcc(payload={"summary": "empty proof", "proof": {}}),
        _make_pcc(payload={"summary": f"leak {_synthetic_api_key()}"}),
    ):
        rec = gate.export_proof_carrying_capsule(
            repo,
            bad_cap,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
        )
        assert rec.status == "REJECTED"
        assert rec.bytes_written == 0
        assert len(rec.violations) >= 1
    assert not (fed_dir / "capsules").exists() or list((fed_dir / "capsules").glob("*.json")) == []

    # Populate capsules/ with 1 clean PCC + 1 research_pack + 1 tampered PCC + 1 invalid JSON + 1 non-dict JSON.
    capsules_dir = fed_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    good_pcc = _make_pcc(title="Good PCC")
    (capsules_dir / "01_good_pcc.json").write_text(json.dumps(good_pcc), encoding="utf-8")
    (capsules_dir / "02_research_pack.json").write_text(json.dumps(rp), encoding="utf-8")
    tampered = dict(_make_pcc(title="Tampered PCC"))
    tampered["title"] = "Tampered PCC MODIFIED"
    (capsules_dir / "03_tampered.json").write_text(json.dumps(tampered), encoding="utf-8")
    (capsules_dir / "04_corrupt.json").write_text("{broken json", encoding="utf-8")
    (capsules_dir / "05_list.json").write_text("[]", encoding="utf-8")

    imp = gate.import_proof_carrying_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        record_ledger=True,
    )
    assert imp.status == "OK"
    assert len(imp.capsules) == 1
    assert imp.capsules[0]["capsule_id"] == good_pcc["capsule_id"]
    assert len(imp.rejected) == 4
    reasons = {item["file"]: item["reason"] for item in imp.rejected}
    assert reasons["02_research_pack.json"] == "invalid_proof_carrying_capsule_kind"
    assert reasons["03_tampered.json"] in {"capsule_id_mismatch", "merkle_leaf_hash_mismatch"}
    assert reasons["04_corrupt.json"] == "invalid_json"
    assert reasons["05_list.json"] == "invalid_capsule_type"


# ---------------------------------------------------------------------------
# 3. Bi-temporal scar recall & memory_rollup wiring
# ---------------------------------------------------------------------------


def test_classify_graveyard_entry_bitemporal_windows() -> None:
    now_dt = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    # Expired (valid_to in the past)
    expired = {
        "id": "scar-exp",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "rcpt-exp",
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_to": "2026-06-01T00:00:00Z",
    }
    assert recall_mod.classify_graveyard_entry(expired, now_dt=now_dt) == ("stale", "expired")

    # Active valid window
    active = {
        "id": "scar-act",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "rcpt-act",
        "valid_from": "2026-06-01T00:00:00Z",
        "valid_to": "2026-07-01T00:00:00Z",
    }
    assert recall_mod.classify_graveyard_entry(active, now_dt=now_dt) == ("verified", "active")

    # Future valid_from (not_yet_valid) — mandatory assertion.
    future = {
        "id": "scar-fut",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "rcpt-fut",
        "valid_from": "2026-07-01T00:00:00Z",
        "valid_to": "2026-08-01T00:00:00Z",
    }
    assert recall_mod.classify_graveyard_entry(future, now_dt=now_dt) == ("stale", "not_yet_valid")

    # Exact valid_to == now_dt boundary must be treated as expired.
    at_boundary = {
        "id": "scar-boundary",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "rcpt-boundary",
        "valid_from": "2026-06-01T00:00:00Z",
        "valid_to": "2026-06-15T12:00:00Z",
    }
    assert recall_mod.classify_graveyard_entry(at_boundary, now_dt=now_dt) == ("stale", "expired")

    # Malformed falsifying_receipt_sha256 must be rejected.
    bad_sha = {
        "id": "scar-bad-sha",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "rcpt-bad",
        "falsifying_receipt_sha256": "not-a-valid-sha256",
        "valid_from": "2026-06-01T00:00:00Z",
        "valid_to": "2026-07-01T00:00:00Z",
    }
    assert recall_mod.classify_graveyard_entry(bad_sha, now_dt=now_dt) == ("stale", "invalid_receipt_sha256")


def test_bi_temporal_scar_recall_and_memory_rollup_wiring(tmp_path: Path) -> None:

    repo = tmp_path / "repo_recall"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    gy_path = repo / ".ops" / "graveyard.jsonl"
    rollup_dir = repo / ".ops" / "memory_rollups"

    # Seed scars via record_graveyard_scar for valid-time window checks.
    active_receipt = repo / ".ops" / "receipt_active.log"
    active_receipt.write_text("exit_code=0\n", encoding="utf-8")
    active_scar = record_graveyard_scar(
        repo,
        scar_id="scar-active-mg07",
        summary="Retry backoff prevents SQLite lock storm",
        trust_tier="receipt_verified",
        falsifying_receipt=str(active_receipt),
        owned_globs=("fractalpus/storage_io.py",),
        tags=("sqlite", "lock"),
        valid_from="2026-06-01T00:00:00Z",
        valid_to="2026-07-01T00:00:00Z",
        graveyard_path=gy_path,
    )
    future_receipt = repo / ".ops" / "receipt_future.log"
    future_receipt.write_text("exit_code=0\n", encoding="utf-8")
    future_scar = record_graveyard_scar(
        repo,
        scar_id="scar-future-mg07",
        summary="Future sqlite lock migration note",
        trust_tier="receipt_verified",
        falsifying_receipt=str(future_receipt),
        owned_globs=("fractalpus/storage_io.py",),
        tags=("sqlite", "future"),
        valid_from="2026-07-15T00:00:00Z",
        valid_to="2026-09-01T00:00:00Z",
        graveyard_path=gy_path,
    )
    expired_receipt = repo / ".ops" / "receipt_expired.log"
    expired_receipt.write_text("exit_code=0\n", encoding="utf-8")
    expired_scar = record_graveyard_scar(
        repo,
        scar_id="scar-expired-mg07",
        summary="Expired sqlite lock workaround",
        trust_tier="receipt_verified",
        falsifying_receipt=str(expired_receipt),
        owned_globs=("fractalpus/storage_io.py",),
        tags=("sqlite", "expired"),
        valid_from="2026-01-01T00:00:00Z",
        valid_to="2026-05-01T00:00:00Z",
        graveyard_path=gy_path,
    )

    # Pin deterministic created_utc values for transaction-time filtering.
    lines = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for obj in lines:
        if obj.get("scar_id") == active_scar["scar_id"]:
            obj["created_utc"] = "2026-06-02T00:00:00Z"
        elif obj.get("scar_id") == future_scar["scar_id"]:
            obj["created_utc"] = "2026-06-05T00:00:00Z"
        elif obj.get("scar_id") == expired_scar["scar_id"]:
            obj["created_utc"] = "2026-01-02T00:00:00Z"
    late_entry = dict(active_scar)
    late_entry["scar_id"] = "scar-late-tx-mg07"
    late_entry["id"] = "scar-late-tx-mg07"
    late_entry["summary"] = "Late-recorded sqlite lock discovery"
    late_entry["created_utc"] = "2026-06-20T00:00:00Z"
    late_entry["valid_from"] = "2026-06-01T00:00:00Z"
    late_entry["valid_to"] = "2026-07-01T00:00:00Z"
    lines.append(late_entry)
    gy_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    # Populate and compact memory rollup episode.
    memory_rollup.append_episode(
        "graveyard",
        {
            "timestamp": "2026-06-10T10:00:00Z",
            "summary": "Observed sqlite lock retry success in wave MG07",
            "tags": ["sqlite", "lock", "mg07"],
        },
        base_dir=rollup_dir,
    )
    if hasattr(memory_rollup, "compact_scope"):
        memory_rollup.compact_scope("graveyard", base_dir=rollup_dir)
    else:
        memory_rollup.compact_incremental("graveyard", base_dir=rollup_dir)

    # Seed a local receipt-verified graveyard blackboard entry (no stigmergic side effects).
    bb_dir = repo / ".ops" / "blackboard"
    bb_entry = blackboard_post(
        scope="graveyard",
        kind="graveyard",
        message="Local blackboard note about sqlite lock backoff",
        tags=["sqlite", "lock"],
        payload={"falsifying_receipt": str(active_receipt)},
        trust_tier="receipt_verified",
        receipt_verified=True,
        valid_from="2026-06-01T00:00:00Z",
        blackboard_dir=str(bb_dir),
        cwd=repo,
        use_stigmergic=False,
    )
    # Pin created_utc deterministically so transaction-time filter includes it.
    for bb_file in (bb_dir / "graveyard").glob("*.json"):
        bb_data = json.loads(bb_file.read_text(encoding="utf-8"))
        if bb_data.get("id") == bb_entry["id"]:
            bb_data["created_utc"] = "2026-06-08T00:00:00Z"
            bb_file.write_text(json.dumps(bb_data), encoding="utf-8")

    recall_result = recall_mod.bi_temporal_scar_recall(
        repo,
        scope_id="graveyard",
        keywords=("sqlite",),
        as_of_utc="2026-06-15T12:00:00Z",
        recorded_before_utc="2026-06-16T00:00:00Z",
        graveyard_path=gy_path,
        rollup_base_dir=rollup_dir,
        include_rollup=True,
        include_blackboard=True,
        include_prior_art=True,
    )

    expected_keys = {
        "verified_dead_ends",
        "stale_entries",
        "active_index_scars",
        "memory_rollup",
        "blackboard_entries",
        "prior_art",
        "as_of_utc",
        "recorded_before_utc",
        "warnings",
    }
    assert expected_keys.issubset(recall_result.keys())
    assert recall_result["as_of_utc"] == "2026-06-15T12:00:00Z"
    assert recall_result["recorded_before_utc"] == "2026-06-16T00:00:00Z"

    verified_ids = {e.get("scar_id") or e.get("id") for e in recall_result["verified_dead_ends"]}
    assert "scar-active-mg07" in verified_ids
    assert "scar-future-mg07" not in verified_ids
    assert "scar-expired-mg07" not in verified_ids
    assert "scar-late-tx-mg07" not in verified_ids

    stale_reasons = {
        (e.get("scar_id") or e.get("id")): e.get("_stale_reason")
        for e in recall_result["stale_entries"]
    }
    assert stale_reasons.get("scar-future-mg07") == "not_yet_valid"
    assert stale_reasons.get("scar-expired-mg07") == "expired"

    # Memory rollup recalled the compacted episode.
    rollup_hits = recall_result["memory_rollup"]
    assert isinstance(rollup_hits, list)
    assert any("sqlite lock retry success" in str(item.get("summary", "")).lower() for item in rollup_hits)

    # Blackboard entries returned cleanly without errors.
    bb_hits = recall_result["blackboard_entries"]
    assert isinstance(bb_hits, list)
    assert any("sqlite lock backoff" in str(item.get("message", "")).lower() for item in bb_hits)

    # Prior art returned cleanly without network calls and with zero post-cutoff leakage.
    prior_art = recall_result["prior_art"]
    assert isinstance(prior_art, dict)
    assert "matches" in prior_art
    gy_prior_matches = (
        prior_art["matches"].get("graveyard", [])
        if isinstance(prior_art["matches"], dict)
        else prior_art["matches"]
    )
    prior_art_ids = {m.get("scar_id") or m.get("id") for m in gy_prior_matches if isinstance(m, dict)}
    assert "scar-late-tx-mg07" not in prior_art_ids
    assert "scar-future-mg07" not in prior_art_ids
    assert "scar-expired-mg07" not in prior_art_ids


def test_p1_proof_carrying_capsule_requires_hashed_payload_proof() -> None:
    # Missing payload["proof"] must be rejected.
    no_proof = build_federation_capsule(
        kind="proof_carrying_capsule",
        producer_repo_slug="org/repo-a",
        title="Missing proof",
        payload={"summary": "no proof field"},
        tags=("mg07",),
    )
    ok, reason, _ = validate_proof_carrying_capsule(no_proof)
    assert not ok
    assert reason == "invalid_proof_metadata"

    # Unhashed top-level capsule["proof"] must be rejected even when payload["proof"] exists.
    with_payload_proof = build_federation_capsule(
        kind="proof_carrying_capsule",
        producer_repo_slug="org/repo-a",
        title="Valid hashed proof",
        payload={"summary": "verified", "proof": {"receipt_sha256": "a" * 64}},
        tags=("mg07",),
    )
    ok_valid, reason_valid, _ = validate_proof_carrying_capsule(with_payload_proof)
    assert ok_valid and reason_valid == "ok"

    tampered_top = dict(with_payload_proof)
    tampered_top["proof"] = {"unhashed": True}
    ok_top, reason_top, _ = validate_proof_carrying_capsule(tampered_top)
    assert not ok_top
    assert reason_top == "top_level_proof_not_hashed"


def test_p1_import_capsules_enforces_producer_repo_allowlist(tmp_path: Path) -> None:
    repo = tmp_path / "repo_allowlist"
    repo.mkdir()
    fed_dir = tmp_path / "fed_dir"
    global_consent = tmp_path / "global_consent.json"
    record_consent_decision(
        repo,
        consent_state="granted",
        scope="selected_peer_repos",
        allowed_peer_repos=("org/allowed-peer",),
        global_consent_path=global_consent,
    )

    gate = ConsentGatedFederation()
    allowed_cap = build_federation_capsule(
        kind="engineering_scar",
        producer_repo_slug="org/allowed-peer",
        title="Allowed producer scar",
        payload={"summary": "safe"},
        tags=("mg07",),
    )
    rogue_cap = build_federation_capsule(
        kind="engineering_scar",
        producer_repo_slug="org/rogue-peer",
        title="Rogue producer scar",
        payload={"summary": "should be rejected"},
        tags=("mg07",),
    )
    capsules_dir = fed_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    (capsules_dir / "allowed.json").write_text(json.dumps(allowed_cap), encoding="utf-8")
    (capsules_dir / "rogue.json").write_text(json.dumps(rogue_cap), encoding="utf-8")

    res = gate.import_capsules(
        repo,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        source_peer_repo="org/allowed-peer",
        record_ledger=False,
    )
    assert res.status == "OK"
    admitted_ids = {c["capsule_id"] for c in res.capsules}
    assert allowed_cap["capsule_id"] in admitted_ids
    assert rogue_cap["capsule_id"] not in admitted_ids
    assert any(r["reason"] == "producer_not_allowlisted" for r in res.rejected)


def test_p1_bi_temporal_recall_read_only_and_no_future_lifecycle_or_rollup_leakage(tmp_path: Path) -> None:
    repo = tmp_path / "repo_readonly"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    gy_path = repo / ".ops" / "graveyard.jsonl"
    rollup_dir = repo / ".ops" / "memory_rollups"

    rcpt = repo / ".ops" / "rcpt.log"
    rcpt.write_text("ok\n", encoding="utf-8")
    scar = record_graveyard_scar(
        repo,
        scar_id="scar-hist-01",
        summary="Historical sqlite lock scar",
        trust_tier="receipt_verified",
        falsifying_receipt=str(rcpt),
        tags=("sqlite",),
        valid_from="2026-06-01T00:00:00Z",
        valid_to="2026-07-01T00:00:00Z",
        graveyard_path=gy_path,
    )
    # Pin scar created_utc before cutoff and append a future expire event AFTER cutoff.
    lines = [json.loads(ln) for ln in gy_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    lines[0]["created_utc"] = "2026-06-02T00:00:00Z"
    lines.append(
        {
            "event": "expire",
            "target_id": scar["scar_id"],
            "ts_utc": "2026-06-25T00:00:00Z",
            "expiry_condition": "expired_later",
        }
    )
    gy_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    before_bytes = gy_path.read_bytes()

    # Add a pre-cutoff and post-cutoff rollup episode.
    memory_rollup.append_episode(
        "graveyard",
        {"timestamp": "2026-06-05T00:00:00Z", "summary": "pre-cutoff sqlite episode", "tags": ["sqlite"]},
        base_dir=rollup_dir,
    )
    memory_rollup.append_episode(
        "graveyard",
        {"timestamp": "2026-06-25T00:00:00Z", "summary": "post-cutoff sqlite episode", "tags": ["sqlite"]},
        base_dir=rollup_dir,
    )
    memory_rollup.compact_scope("graveyard", base_dir=rollup_dir)

    res = recall_mod.bi_temporal_scar_recall(
        repo,
        scope_id="graveyard",
        keywords=("sqlite",),
        as_of_utc="2026-06-15T00:00:00Z",
        recorded_before_utc="2026-06-16T00:00:00Z",
        graveyard_path=gy_path,
        rollup_base_dir=rollup_dir,
        include_rollup=True,
        include_prior_art=True,
    )
    # Strictly read-only: graveyard.jsonl untouched and no index file created.
    assert gy_path.read_bytes() == before_bytes
    assert not (gy_path.parent / "graveyard_scars_index.json").exists()

    # Future expire event (2026-06-25) must NOT expire scar at cutoff 2026-06-16.
    verified_ids = {e.get("scar_id") or e.get("id") for e in res["verified_dead_ends"]}
    assert "scar-hist-01" in verified_ids

    # Post-cutoff rollup episode must NOT leak.
    rollup_summaries = [str(item.get("summary", "")) for item in res["memory_rollup"]]
    assert not any("post-cutoff sqlite episode" in s for s in rollup_summaries)
