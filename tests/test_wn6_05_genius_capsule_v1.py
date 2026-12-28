"""Behavioral tests for WN6-05: Signed Executable GeniusCapsuleV1 Federated Packager."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION,
    MAX_ARRIVAL_TABLET_BYTES,
    ArrivalTabletBudgetError,
    CapsuleHygieneError,
    CapsuleValidationError,
    FederationConsentBlockedError,
    canonical_json_bytes,
    export_genius_capsule,
    inspect_capsule,
    load_genius_capsule,
    pack_genius_capsule,
    save_genius_capsule,
    verify_capsule,
)
from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands


def _sample_tablet() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "title": "Slim C5 Arrival Tablet",
        "invariants": ["Fail closed on budget overflow", "Deterministic canonical JSON"],
        "pitfalls": ["Never embed machine-local paths"],
        "checklist": ["Verify Merkle root", "Verify HMAC-SHA256 signature"],
    }


def _sample_portal() -> dict[str, object]:
    return {
        "schema_version": "smartscript.v2",
        "plan_id": "portal-wn6-05",
        "nodes": [
            {"id": "n1", "kind": "det", "depends_on": [], "spec": {"command": ["pytest", "-q"]}},
            {
                "id": "n2",
                "kind": "jev_s1",
                "depends_on": ["n1"],
                "spec": {"wire_type": "noul", "prompt": "check"},
            },
        ],
    }


def _sample_squad() -> dict[str, object]:
    return {
        "squad_id": "squad-wn6-05",
        "roles": [
            {"role": "builder", "tier": "L3"},
            {"role": "verifier", "tier": "L3"},
        ],
        "parameters": {"disjoint_ownership": True},
    }


def _sample_verifier() -> dict[str, object]:
    return {
        "verifier_id": "verify-wn6-05",
        "command": ["pytest", "-q", "tests/test_wn6_05_genius_capsule_v1.py"],
        "expected_exit_code": 0,
        "expected_sha256": "a" * 64,
        "artifact_hashes": {"capsule": "sha256:" + ("b" * 64)},
    }


def _tablet_of_exact_bytes(target_bytes: int) -> dict[str, object]:
    base: dict[str, object] = {"pad": ""}
    overhead = len(canonical_json_bytes(base))
    assert target_bytes >= overhead
    base["pad"] = "x" * (target_bytes - overhead)
    assert len(canonical_json_bytes(base)) == target_bytes
    return base


def _write_consent_repo(
    repo_root: Path,
    *,
    consent_state: str,
    enabled: bool,
    scope: str = "none",
    allowed_peer_repos: list[str] | None = None,
) -> None:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "federation": {
            "consent_state": consent_state,
            "enabled": enabled,
            "scope": scope,
            "allowed_peer_repos": allowed_peer_repos or [],
        }
    }
    (ops_dir / "fractalpus.json").write_text(json.dumps(payload), encoding="utf-8")


def test_round_trip_pack_save_load_verify_inspect(tmp_path: Path) -> None:
    key = "unit-test-signing-key-wn6-05"
    capsule = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        title="WN6-05 Capsule",
        domain_pack="general",
        publisher_id="org-test",
        signing_key=key,
        key_id="k1",
    )
    out_file = tmp_path / "capsule.json"
    written = save_genius_capsule(capsule, out_file)
    assert written > 0

    loaded = load_genius_capsule(out_file)
    assert loaded.capsule_id == capsule.capsule_id
    assert loaded.schema_version == GENIUS_CAPSULE_SCHEMA_VERSION

    res = verify_capsule(loaded, signing_key=key, require_signature=True)
    assert res.valid is True
    assert res.status == "valid"
    assert res.signature_valid is True
    assert res.hygiene_clean is True
    assert res.arrival_tablet_bytes <= MAX_ARRIVAL_TABLET_BYTES

    summary = inspect_capsule(loaded)
    assert summary.capsule_id == capsule.capsule_id
    assert summary.portal_summary["node_count"] == 2
    assert summary.signature_summary["signed"] is True
    assert summary.signature_summary["key_id"] == "k1"


def test_arrival_tablet_exact_4096_passes_and_4097_fails_closed() -> None:
    key = "budget-key"
    exact_tablet = _tablet_of_exact_bytes(4096)
    capsule = pack_genius_capsule(
        arrival_tablet=exact_tablet,
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        signing_key=key,
    )
    assert capsule.arrival_tablet_bytes == 4096
    assert verify_capsule(capsule, signing_key=key).valid is True

    over_tablet = _tablet_of_exact_bytes(4097)
    with pytest.raises(ArrivalTabletBudgetError):
        pack_genius_capsule(
            arrival_tablet=over_tablet,
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
            signing_key=key,
        )

    # Also verify fail-closed if a 4097-byte tablet is injected into a serialized capsule dict.
    tampered = capsule.to_dict()
    tampered["arrival_tablet"] = over_tablet
    res = verify_capsule(tampered, signing_key=key)
    assert res.valid is False
    assert any("4096" in r for r in res.reasons)


def test_portal_validation_rejects_cycles_wrong_schema_and_g9_clock_trigger() -> None:
    # Wrong schema
    bad_schema = _sample_portal()
    bad_schema["schema_version"] = "smartscript.v1"
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=bad_schema,
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
        )

    # Cycle in DAG
    cyclic_portal = {
        "schema_version": "smartscript.v2",
        "plan_id": "cyclic",
        "nodes": [
            {"id": "a", "kind": "det", "depends_on": ["b"], "spec": {"command": ["echo", "a"]}},
            {"id": "b", "kind": "det", "depends_on": ["a"], "spec": {"command": ["echo", "b"]}},
        ],
    }
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=cyclic_portal,
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
        )

    # G9 clock/timer trigger on jev_s1
    g9_portal = {
        "schema_version": "smartscript.v2",
        "plan_id": "g9-bad",
        "nodes": [
            {
                "id": "j1",
                "kind": "jev_s1",
                "depends_on": [],
                "spec": {"wire_type": "noul", "trigger": "cron"},
            }
        ],
    }
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=g9_portal,
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
        )


def test_squad_cartridge_and_verifier_spec_validation() -> None:
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=_sample_portal(),
            squad_cartridge={"squad_id": "empty-roles"},
            verifier_spec=_sample_verifier(),
        )

    bad_verifier = _sample_verifier()
    bad_verifier["expected_sha256"] = "not-a-valid-sha256"
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=bad_verifier,
        )


def test_tamper_detection_and_signature_verification() -> None:
    key = "tamper-test-key"
    capsule = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        signing_key=key,
    )

    # Wrong key fails closed
    assert verify_capsule(capsule, signing_key="wrong-key").valid is False

    # Unsigned fails closed when require_signature=True
    unsigned = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
    )
    assert verify_capsule(unsigned, require_signature=True).valid is False
    assert verify_capsule(unsigned, require_signature=False).valid is True

    # Single-field tampering in each section, hashes, merkle_root, capsule_id, sig_hex
    base_dict = capsule.to_dict()
    mutations: list[dict[str, object]] = []

    m1 = copy.deepcopy(base_dict)
    m1["arrival_tablet"]["title"] = "Tampered"
    mutations.append(m1)

    m2 = copy.deepcopy(base_dict)
    m2["portal"]["plan_id"] = "tampered-plan"
    mutations.append(m2)

    m3 = copy.deepcopy(base_dict)
    m3["squad_cartridge"]["squad_id"] = "tampered-squad"
    mutations.append(m3)

    m4 = copy.deepcopy(base_dict)
    m4["verifier_spec"]["expected_exit_code"] = 1
    mutations.append(m4)

    m5 = copy.deepcopy(base_dict)
    m5["merkle_root"] = "0" * 64
    mutations.append(m5)

    m6 = copy.deepcopy(base_dict)
    m6["section_hashes"]["portal"] = "0" * 64
    mutations.append(m6)

    m7 = copy.deepcopy(base_dict)
    m7["signature"]["sig_hex"] = ("f" if base_dict["signature"]["sig_hex"][0] != "f" else "0") + base_dict["signature"]["sig_hex"][1:]
    mutations.append(m7)

    for mutated in mutations:
        res = verify_capsule(mutated, signing_key=key, require_signature=True)
        assert res.valid is False


def test_hygiene_scrubbing_and_fail_on_unsanitized() -> None:
    # Dynamically construct synthetic user path and synthetic token (zero literal hygiene violations).
    synthetic_path = "/" + "Us" + "ers/" + "alice_dev/secret_proj"
    synthetic_token = "gh" + "p_" + ("A1b2C3d4E5f6G7h8I9j0K1l2")

    dirty_tablet = _sample_tablet()
    dirty_tablet["notes"] = f"Built at {synthetic_path} with {synthetic_token}"

    with pytest.raises(CapsuleHygieneError):
        pack_genius_capsule(
            arrival_tablet=dirty_tablet,
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
            fail_on_unsanitized=True,
        )

    scrubbed = pack_genius_capsule(
        arrival_tablet=dirty_tablet,
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        scrub=True,
    )
    assert scrubbed.hygiene_attestation["clean"] is True
    assert scrubbed.hygiene_attestation["redactions_count"] >= 2
    assert synthetic_path not in str(scrubbed.arrival_tablet)
    assert synthetic_token not in str(scrubbed.arrival_tablet)
    assert verify_capsule(scrubbed, require_signature=False).valid is True


def test_federation_consent_matrix(tmp_path: Path) -> None:
    global_consent = tmp_path / "global_consent.json"

    # 1. unasked -> intra_repo ALLOWED, cross_project BLOCKED (0 files written)
    repo_unasked = tmp_path / "repo_unasked"
    repo_unasked.mkdir()
    cap_local = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        scope="intra_repo",
        repo_root=repo_unasked,
        global_consent_path=global_consent,
    )
    assert cap_local.scope == "intra_repo"

    out_blocked = tmp_path / "blocked_unasked.json"
    receipt_unasked = export_genius_capsule(
        cap_local,
        out_blocked,
        scope="cross_project",
        repo_root=repo_unasked,
        global_consent_path=global_consent,
    )
    assert receipt_unasked.exported is False
    assert receipt_unasked.bytes_written == 0
    assert not out_blocked.exists()

    with pytest.raises(FederationConsentBlockedError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
            scope="cross_project",
            repo_root=repo_unasked,
            global_consent_path=global_consent,
        )

    # 2. declined -> intra_repo ALLOWED, cross_project BLOCKED (0 files written)
    repo_declined = tmp_path / "repo_declined"
    _write_consent_repo(repo_declined, consent_state="declined", enabled=False)
    cap_declined_local = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        scope="intra_repo",
        repo_root=repo_declined,
        global_consent_path=global_consent,
    )
    assert cap_declined_local.scope == "intra_repo"

    out_declined = tmp_path / "blocked_declined.json"
    receipt_declined = export_genius_capsule(
        cap_declined_local,
        out_declined,
        scope="cross_project",
        repo_root=repo_declined,
        global_consent_path=global_consent,
    )
    assert receipt_declined.exported is False
    assert receipt_declined.bytes_written == 0
    assert not out_declined.exists()

    # 3. granted + selected_peer_repos allowlist
    repo_granted = tmp_path / "repo_granted"
    _write_consent_repo(
        repo_granted,
        consent_state="granted",
        enabled=True,
        scope="selected_peer_repos",
        allowed_peer_repos=["org/allowed-peer"],
    )
    out_denied_peer = tmp_path / "denied_peer.json"
    receipt_denied_peer = export_genius_capsule(
        cap_local,
        out_denied_peer,
        scope="cross_project",
        repo_root=repo_granted,
        global_consent_path=global_consent,
        peer_repo="org/other-peer",
    )
    assert receipt_denied_peer.exported is False
    assert not out_denied_peer.exists()

    out_allowed_peer = tmp_path / "allowed_peer.json"
    receipt_allowed_peer = export_genius_capsule(
        cap_local,
        out_allowed_peer,
        scope="cross_project",
        repo_root=repo_granted,
        global_consent_path=global_consent,
        peer_repo="org/allowed-peer",
    )
    assert receipt_allowed_peer.exported is True
    assert receipt_allowed_peer.bytes_written > 0
    assert out_allowed_peer.is_file()


def test_cli_pack_verify_inspect_and_isolated_subprocess(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "title": "CLI Capsule",
                "domain_pack": "general",
                "publisher_id": "cli-test",
                "arrival_tablet": _sample_tablet(),
                "portal": _sample_portal(),
                "squad_cartridge": _sample_squad(),
                "verifier_spec": _sample_verifier(),
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "cli_capsule.json"
    key = "cli-secret-key"

    # Pack via cli_main
    rc = cli_main(
        [
            "genius-capsule",
            "pack",
            "--spec",
            str(spec_path),
            "--signing-key",
            key,
            "--key-id",
            "cli-k1",
            "--out",
            str(out_path),
            "--json",
        ]
    )
    assert rc == 0
    pack_out = json.loads(capsys.readouterr().out)
    assert pack_out["ok"] is True
    assert key not in json.dumps(pack_out)
    assert out_path.is_file()

    # Verify via cli_main
    rc = cli_main(
        [
            "genius-capsule",
            "verify",
            str(out_path),
            "--signing-key",
            key,
            "--json",
        ]
    )
    assert rc == 0
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["valid"] is True

    # Inspect via cli_main
    rc = cli_main(["genius-capsule", "inspect", str(out_path), "--json"])
    assert rc == 0
    ins_out = json.loads(capsys.readouterr().out)
    assert ins_out["title"] == "CLI Capsule"
    assert ins_out["arrival_tablet_budget_bytes"] == 4096

    # Blocked cross_project writes NO file
    blocked_out = tmp_path / "should_not_exist.json"
    rc = cli_main(
        [
            "genius-capsule",
            "pack",
            "--spec",
            str(spec_path),
            "--scope",
            "cross_project",
            "--consent-state",
            "unasked",
            "--out",
            str(blocked_out),
            "--json",
        ]
    )
    assert rc != 0
    capsys.readouterr()
    assert not blocked_out.exists()

    # End-to-end subprocess check: python -B -m fractalpus.cli genius-capsule inspect
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "genius-capsule", "inspect", str(out_path), "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    sub_data = json.loads(proc.stdout)
    assert sub_data["schema_version"] == GENIUS_CAPSULE_SCHEMA_VERSION


def test_registered_command_spec_live_entrypoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = discover_commands()
    spec = (
        commands["genius-capsule"]
        if isinstance(commands, dict)
        else next(c for c in commands if c.name == "genius-capsule")
    )
    assert spec is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    spec_path = tmp_path / "entry_spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "title": "Entrypoint Capsule",
                "domain_pack": "general",
                "publisher_id": "entrypoint-test",
                "arrival_tablet": _sample_tablet(),
                "portal": _sample_portal(),
                "squad_cartridge": _sample_squad(),
                "verifier_spec": _sample_verifier(),
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "entry_capsule.json"
    key = "entrypoint-signing-key"

    pack_args = parser.parse_args(
        [
            "genius-capsule",
            "pack",
            "--spec",
            str(spec_path),
            "--signing-key",
            key,
            "--out",
            str(out_path),
            "--json",
        ]
    )
    assert spec.handler(pack_args) == 0
    pack_json = json.loads(capsys.readouterr().out)
    assert pack_json["ok"] is True

    verify_args = parser.parse_args(
        ["genius-capsule", "verify", str(out_path), "--signing-key", key, "--json"]
    )
    assert spec.handler(verify_args) == 0
    verify_json = json.loads(capsys.readouterr().out)
    assert verify_json["valid"] is True

    inspect_args = parser.parse_args(["genius-capsule", "inspect", str(out_path), "--json"])
    assert spec.handler(inspect_args) == 0
    inspect_json = json.loads(capsys.readouterr().out)
    assert inspect_json["title"] == "Entrypoint Capsule"


def test_security_hardening_empty_tablet_forged_hygiene_and_airgap(tmp_path: Path) -> None:
    # 1. Empty arrival_tablet rejected fail-closed
    with pytest.raises(CapsuleValidationError):
        pack_genius_capsule(
            arrival_tablet={},
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
        )

    # 2. Forged hygiene_attestation rejected by verify_capsule
    key = "hardening-key"
    capsule = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        signing_key=key,
    )
    forged = capsule.to_dict()
    forged["hygiene_attestation"]["attestation_sha256"] = "0" * 64
    res = verify_capsule(forged, signing_key=key)
    assert res.valid is False
    assert any("attestation_sha256" in r for r in res.reasons)

    # 3. Airgap mode blocks cross_project even when explicit consent_state="granted" is passed
    repo_airgap = tmp_path / "repo_airgap"
    ops_dir = repo_airgap / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"privacy": {"airgap_mode": True}}),
        encoding="utf-8",
    )
    with pytest.raises(FederationConsentBlockedError):
        pack_genius_capsule(
            arrival_tablet=_sample_tablet(),
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
            scope="cross_project",
            repo_root=repo_airgap,
            consent_state="granted",
        )
