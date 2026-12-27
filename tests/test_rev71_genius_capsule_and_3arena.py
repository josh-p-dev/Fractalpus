"""End-to-end behavioral pytest suite for OURO05 Genius Capsules and 3-Arena League.

Covers:
  - ``fractalpus.tablets_federated.genius_capsule`` (``GeniusCapsuleV1``,
    ``GeniusVerifierSpec``, ``GeniusSquadCartridgeSpec``, signing/verification,
    strict ``< 4096`` byte arrival-tablet budget, privacy scrubbing, consent-gated
    export/import, and ``IndividualCartridge`` / ``SquadTopology`` hydration)
  - ``fractalpus.tablets_federated.capsule_runner`` (fail-closed rejections,
    cold-workspace ``smartscript.v2`` portal execution, counterfactual verifier
    probes, ``load_capsule``, ``hydrate_squad_topologies``, and capability ledger
    emissions)
  - ``benchmarks.ouroboros_3arena.{oss_arena,ghost_studio_arena,hidden_physics_arena}``
  - ``benchmarks.ouroboros_3arena.league_runner`` and package exports,
    anytime-valid sequential e-value contrasts, Honesty Ladder provenance checks,
    and CLI entrypoint.

All synthetic paths, credentials, and tokens are constructed dynamically at
runtime to satisfy public hygiene invariants.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

import benchmarks.ouroboros_3arena as arena_pkg
from benchmarks.ouroboros_3arena import (
    ghost_studio_arena,
    hidden_physics_arena,
    league_runner,
    oss_arena,
)
from fractalpus.federation_consent import record_consent_decision
from fractalpus.sovereign.ephemeral_mind import IndividualCartridge
from fractalpus.sovereign.squad_process import SquadTopology
from fractalpus.tablets_federated import (
    DEFAULT_GENIUS_CAPSULES_SUBDIR,
    GENIUS_CAPSULE_EXPORT_CAPABILITY_ID,
    GENIUS_CAPSULE_IMPORT_CAPABILITY_ID,
    GENIUS_CAPSULE_KIND,
    GENIUS_CAPSULE_SCHEMA_VERSION,
    MAX_TABLET_BYTES,
    DomainPackTablet,
    GeniusCapsuleRunner,
    GeniusCapsuleV1,
    GeniusSquadCartridgeSpec,
    GeniusVerifierSpec,
    TabletBudgetError,
    TabletHygieneError,
    TabletKeyring,
    TabletTrustPolicy,
    build_genius_capsule,
    compute_capsule_id,
    export_genius_capsule,
    import_genius_capsules,
    transplant_and_verify,
    verify_genius_capsule,
)
from fractalpus.tablets_federated.capsule_runner import CAPSULE_TRANSPLANT_CAPABILITY_ID

# ---------------------------------------------------------------------------
# Pure-stdlib synthetic fixture helpers (no literal secrets/paths/usernames)
# ---------------------------------------------------------------------------

_CANONICAL_ARMS = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)
_CANONICAL_ARENAS = (
    "oss_polyglot",
    "ghost_studio_ui",
    "hidden_physics",
)
_REQUIRED_ARENA_RESULT_KEYS = (
    "arena_id",
    "arm_id",
    "provenance",
    "pass_rate",
    "mean_score",
    "total_cost_usd",
    "total_latency_ms",
    "cerebellum_demotion_rate",
    "tasks",
)
_REQUIRED_CONTRAST_NAMES = (
    "B-A",
    "B-E",
    "D-A",
    "Inherited-Wiped",
)


def _ed25519_pair(seed: bytes = b"ouro05-deterministic-ed25519-seed"):
    def _signer(payload: bytes) -> bytes:
        return hashlib.sha256(seed + b":" + payload).digest()

    def _verifier(payload: bytes, sig: bytes) -> bool:
        expected = hashlib.sha256(seed + b":" + payload).digest()
        return bytes(sig) == expected

    return _signer, _verifier


def _make_hmac_keyring(key_id: str = "ouro05-hmac-1", seed: str = "ouro05-hmac-material") -> TabletKeyring:
    secret = hashlib.sha256(seed.encode("utf-8")).digest()
    return TabletKeyring(hmac_keys={key_id: secret})


def _make_ed25519_keyring(key_id: str = "ouro05-ed-1", seed: bytes = b"ouro05-ed-seed") -> TabletKeyring:
    signer, verifier = _ed25519_pair(seed)
    return TabletKeyring(ed25519_signers={key_id: signer}, ed25519_verifiers={key_id: verifier})


def _synthetic_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\" + "alice" + "\\proj\\data.json"


def _synthetic_linux_home_path() -> str:
    return "/ho" + "me/" + "bob" + "/work/config.yml"


def _synthetic_pem_header() -> str:
    return "-----" + "BE" + "GIN " + "RSA " + "PRIV" + "ATE " + "KEY" + "-----"


def _synthetic_github_token() -> str:
    return "gh" + "p_" + ("A1b2" * 6)


def _synthetic_openai_key() -> str:
    return "sk" + "-" + "proj-" + ("x9Y8" * 6)


def _read_ledger_events(repo_root: Path) -> list[dict[str, Any]]:
    ledger = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger.is_file(), f"Expected ledger at {ledger}"
    return [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_arrival_tablet(
    *,
    domain_pack: str = "general",
    title: str = "OURO05 Synthetic Genius Tablet",
    invariants: tuple[str, ...] = ("verify cold-workspace output before completion",),
) -> DomainPackTablet:
    return DomainPackTablet.create(
        domain_pack=domain_pack,
        title=title,
        publisher_id="fractalpus-ouro05-test",
        invariants=invariants,
        pitfalls=("avoid unverified assumptions across waves",),
        checklist=("run counterfactual verifier probes",),
        verifier_hints=("check artifact contents and mutant rejection",),
        tags=("ouro05", "synthetic"),
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2030-01-01T00:00:00Z",
    )


def _make_portal_dag(plan_id: str = "ouro05-portal-v1", callable_name: str = "emit_report") -> dict[str, Any]:
    """Return a valid ``smartscript.v2`` DAG dictionary with a single ``det`` node."""
    return {
        "schema_version": "smartscript.v2",
        "plan_id": plan_id,
        "metadata": {"domain_pack": "general", "purpose": "synthetic_transplant_test"},
        "nodes": [
            {
                "id": "step_emit",
                "kind": "det",
                "depends_on": [],
                "spec": {
                    "callable": callable_name,
                    "effect_class": "pure",
                    "idempotent": True,
                },
            }
        ],
    }


def _make_squad_spec(topology_id: str = "ouro05-squad-v1") -> GeniusSquadCartridgeSpec:
    return GeniusSquadCartridgeSpec(
        topology_id=topology_id,
        name="OURO05 Synthetic Squad",
        description="Minimal specialist topology for cartridge hydration testing.",
        cartridges=(
            {
                "cartridge_id": "cart-builder",
                "specialty": "artifact_builder",
                "system_prompt": "Construct deterministic verified artifacts.",
                "allowed_tools": ["emit_report"],
                "reasoning_effort": "low",
                "routing_mode": "standard",
                "evolved_scars": ["always verify counterfactual"],
                "version": "1.0.0",
            },
            {
                "cartridge_id": "cart-verifier",
                "specialty": "counterfactual_auditor",
                "system_prompt": "Reject mutants and verify invariants.",
                "allowed_tools": [],
                "reasoning_effort": "none",
                "routing_mode": "fast",
                "evolved_scars": [],
                "version": "1.0.0",
            },
        ),
        slots=(
            {
                "slot_id": "slot-build",
                "role": "builder",
                "cartridge_id": "cart-builder",
                "stage": 0,
                "max_turns": 3,
            },
            {
                "slot_id": "slot-verify",
                "role": "verifier",
                "cartridge_id": "cart-verifier",
                "stage": 1,
                "max_turns": 2,
            },
        ),
    )


def _make_verifier_specs() -> tuple[GeniusVerifierSpec, ...]:
    return (
        GeniusVerifierSpec(
            verifier_id="v-contains-marker",
            description="Artifact must contain expected status marker.",
            kind="file_contains",
            target="result.json",
            expected="VERIFIED_OK",
            counterfactual_mutant={
                "op": "replace_text",
                "path": "result.json",
                "old": "VERIFIED_OK",
                "new": "CORRUPTED_MUTANT",
            },
        ),
        GeniusVerifierSpec(
            verifier_id="v-json-score",
            description="Artifact JSON must carry passing score field.",
            kind="json_field",
            target="result.json::status",
            expected="PASS",
            counterfactual_mutant={
                "op": "set_json_field",
                "path": "result.json",
                "field": "status",
                "value": "FAIL",
            },
        ),
    )


def _build_sample_capsule(
    keyring: TabletKeyring,
    key_id: str,
    *,
    signature_scheme: str = "hmac-sha256",
    domain_pack: str = "general",
    callable_name: str = "emit_report",
) -> GeniusCapsuleV1:
    tablet = _make_arrival_tablet(domain_pack=domain_pack)
    return build_genius_capsule(
        tablet,
        executable_portals=(_make_portal_dag(callable_name=callable_name),),
        squad_cartridges=(_make_squad_spec(),),
        verifiers=_make_verifier_specs(),
        keyring=keyring,
        key_id=key_id,
        signature_scheme=signature_scheme,
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2030-01-01T00:00:00Z",
    )


def _recompute_raw_genius_capsule_id(raw: dict[str, Any]) -> dict[str, Any]:
    updated = copy.deepcopy(raw)
    body = {k: v for k, v in updated.items() if k not in {"capsule_id", "signature"}}
    updated["capsule_id"] = compute_capsule_id(body)
    return updated


def _assert_common_arena_schema(result: dict[str, Any], *, expected_arena_id: str, expected_arm_id: str) -> None:
    for key in _REQUIRED_ARENA_RESULT_KEYS:
        assert key in result, f"Missing required arena key {key!r} in {sorted(result)}"
    assert result["arena_id"] == expected_arena_id
    assert result["arm_id"] == expected_arm_id
    assert result["provenance"] in {"synthetic_test", "dry_run", "live_execution"}
    assert 0.0 <= float(result["pass_rate"]) <= 1.0
    assert 0.0 <= float(result["mean_score"]) <= 1.0
    assert float(result["total_cost_usd"]) >= 0.0
    assert float(result["total_latency_ms"]) >= 0.0
    assert 0.0 <= float(result["cerebellum_demotion_rate"]) <= 1.0
    assert isinstance(result["tasks"], list) and result["tasks"]
    for task in result["tasks"]:
        for tkey in (
            "task_id",
            "passed",
            "score",
            "cost_usd",
            "latency_ms",
            "wave",
            "cerebellum_demoted",
            "capsule_id",
            "verifier_passed",
            "details",
        ):
            assert tkey in task, f"Missing task key {tkey!r} in {sorted(task)}"


def _assert_no_fake_credit_for_synthetic(events: list[dict[str, Any]]) -> None:
    for ev in events:
        if ev.get("provenance") == "synthetic_test":
            detail = ev.get("detail") or {}
            credit = float(detail.get("operational_credit", 0.0))
            assert credit == 0.0, f"Synthetic event must not earn operational credit: {ev}"
            assert ev.get("event_type") != "effective", (
                f"Synthetic event must never be recorded as effective: {ev}"
            )


# ===========================================================================
# 1. GeniusCapsuleV1 schema, signing, budget, scrubbing, consent & hydration
# ===========================================================================


class TestGeniusCapsuleV1:
    """Behavioral tests for ``fractalpus.tablets_federated.genius_capsule``."""

    def test_roundtrip_and_deterministic_bytes(self) -> None:
        kr = _make_hmac_keyring("gc-hmac-rt")
        cap = _build_sample_capsule(kr, "gc-hmac-rt")
        assert cap.schema_version == GENIUS_CAPSULE_SCHEMA_VERSION
        assert cap.capsule_kind == GENIUS_CAPSULE_KIND

        raw = cap.to_dict()
        rebuilt = GeniusCapsuleV1.from_dict(raw)
        assert rebuilt.capsule_id == cap.capsule_id
        assert rebuilt.domain_pack == cap.domain_pack
        assert rebuilt.canonical_bytes() == cap.canonical_bytes()
        assert rebuilt.signing_bytes() == cap.signing_bytes()

    def test_hmac_and_ed25519_sign_and_verify(self) -> None:
        hmac_kr = _make_hmac_keyring("gc-hk")
        hmac_cap = _build_sample_capsule(hmac_kr, "gc-hk", signature_scheme="hmac-sha256")
        hmac_res = verify_genius_capsule(
            hmac_cap,
            TabletTrustPolicy(trusted_key_ids=("gc-hk",)),
            keyring=hmac_kr,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert hmac_res.valid is True
        assert hmac_res.status == "ACCEPTED"
        assert hmac_res.signature_valid is True
        assert hmac_res.hygiene_clean is True

        # Note: deterministic SHA-256 callback exercises ed25519-envelope
        # dispatch only (not real Ed25519 cryptography); see
        # test_real_ed25519_keypair_sign_and_verify for real Ed25519 keys.
        ed_kr = _make_ed25519_keyring("gc-ek")
        ed_cap = _build_sample_capsule(ed_kr, "gc-ek", signature_scheme="ed25519-envelope")
        ed_res = verify_genius_capsule(
            ed_cap,
            TabletTrustPolicy(trusted_key_ids=("gc-ek",)),
            keyring=ed_kr,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert ed_res.valid is True
        assert ed_res.status == "ACCEPTED"
        assert ed_res.signature_valid is True
        assert ed_res.hygiene_clean is True

    def test_real_ed25519_keypair_sign_and_verify(self) -> None:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )
        except ImportError:
            pytest.skip("cryptography package not installed; callback dispatch covered separately")

        def _make_verifier(public_key: Any):
            def _verifier(payload: bytes, sig: bytes) -> bool:
                try:
                    public_key.verify(bytes(sig), payload)
                    return True
                except InvalidSignature:
                    return False

            return _verifier

        priv_key = Ed25519PrivateKey.generate()
        other_priv_key = Ed25519PrivateKey.generate()
        key_id = "gc-real-ed25519"
        policy = TabletTrustPolicy(trusted_key_ids=(key_id,))

        kr_ok = TabletKeyring(
            ed25519_signers={key_id: priv_key.sign},
            ed25519_verifiers={key_id: _make_verifier(priv_key.public_key())},
        )
        cap = _build_sample_capsule(kr_ok, key_id, signature_scheme="ed25519-envelope")
        res_ok = verify_genius_capsule(
            cap,
            policy,
            keyring=kr_ok,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert res_ok.valid is True
        assert res_ok.status == "ACCEPTED"
        assert res_ok.signature_valid is True
        assert res_ok.hygiene_clean is True

        # Wrong public key must fail verification.
        kr_wrong = TabletKeyring(
            ed25519_verifiers={key_id: _make_verifier(other_priv_key.public_key())},
        )
        res_wrong = verify_genius_capsule(
            cap,
            policy,
            keyring=kr_wrong,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert res_wrong.valid is False
        assert res_wrong.status == "REJECTED"
        assert res_wrong.signature_valid is False

        # Tampered payload (with recomputed capsule_id to reach sig check) must fail.
        tampered = _recompute_raw_genius_capsule_id(
            {**cap.to_dict(), "title": "Tampered Genius Capsule Title"}
        )
        res_tampered = verify_genius_capsule(
            tampered,
            policy,
            keyring=kr_ok,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert res_tampered.valid is False
        assert res_tampered.status == "REJECTED"
        assert res_tampered.signature_valid is False
        assert res_tampered.reason == "invalid_signature"

    def test_strict_4096_byte_arrival_tablet_budget(self) -> None:
        with pytest.raises(TabletBudgetError):
            DomainPackTablet.create(
                domain_pack="general",
                title="Oversized Arrival Tablet",
                publisher_id="fractalpus-ouro05-test",
                invariants=("x" * MAX_TABLET_BYTES,),
            )

        kr = _make_hmac_keyring("gc-budget")
        cap = _build_sample_capsule(kr, "gc-budget")
        raw = cap.to_dict()
        raw["arrival_tablet"]["invariants"] = ["y" * MAX_TABLET_BYTES]
        raw = _recompute_raw_genius_capsule_id(raw)
        res = verify_genius_capsule(
            raw,
            TabletTrustPolicy(trusted_key_ids=("gc-budget",)),
            keyring=kr,
            now_utc="2026-06-01T00:00:00Z",
        )
        assert res.valid is False
        assert res.status == "REJECTED"

    @pytest.mark.parametrize(
        "dirty_factory",
        [
            _synthetic_win_user_path,
            _synthetic_linux_home_path,
            _synthetic_pem_header,
            _synthetic_github_token,
            _synthetic_openai_key,
        ],
    )
    def test_scrubber_rejects_secrets_and_local_paths(self, dirty_factory) -> None:
        kr = _make_hmac_keyring("gc-scrub")
        dirty_value = dirty_factory()
        tablet = _make_arrival_tablet(invariants=(f"never include {dirty_value}",))
        with pytest.raises(TabletHygieneError):
            build_genius_capsule(
                tablet,
                executable_portals=(_make_portal_dag(),),
                keyring=kr,
                key_id="gc-scrub",
                created_utc="2026-01-01T00:00:00Z",
                expiry_utc="2030-01-01T00:00:00Z",
            )

    def test_consent_gated_export_and_import(self, tmp_path: Path) -> None:
        global_consent = tmp_path / "global_consent.json"
        fed_dir = tmp_path / "federation"
        kr = _make_hmac_keyring("gc-fed")
        policy = TabletTrustPolicy(trusted_key_ids=("gc-fed",))
        cap_general = _build_sample_capsule(kr, "gc-fed", domain_pack="general")
        cap_ml = _build_sample_capsule(kr, "gc-fed", domain_pack="ml_cuda")

        # 1. Unasked blocked
        repo_unasked = tmp_path / "repo_unasked"
        repo_unasked.mkdir()
        exp_unasked = export_genius_capsule(
            repo_unasked,
            cap_general,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert exp_unasked.status == "BLOCKED"
        assert not fed_dir.exists()

        # 2. Airgap blocked
        repo_airgap = tmp_path / "repo_airgap"
        (repo_airgap / ".ops").mkdir(parents=True)
        record_consent_decision(
            repo_airgap,
            consent_state="granted",
            scope="all_local_repos",
            global_consent_path=global_consent,
            persist_global=False,
        )
        cfg_path = repo_airgap / ".ops" / "fractalpus.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["privacy"] = {"airgap_mode": True}
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        exp_airgap = export_genius_capsule(
            repo_airgap,
            cap_general,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert exp_airgap.status == "BLOCKED"
        assert exp_airgap.reason == "airgap_blocked"
        assert not fed_dir.exists()

        # 3. Non-allowlisted peer blocked; allowlisted peer succeeds
        repo_peer = tmp_path / "repo_peer"
        repo_peer.mkdir()
        record_consent_decision(
            repo_peer,
            consent_state="granted",
            scope="selected_peer_repos",
            allowed_peer_repos=("peer-alpha",),
            global_consent_path=global_consent,
            persist_global=False,
        )
        exp_wrong_peer = export_genius_capsule(
            repo_peer,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            target_peer_repo="peer-beta",
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert exp_wrong_peer.status == "BLOCKED"
        assert exp_wrong_peer.reason == "peer_not_allowlisted"

        exp_ok_ml = export_genius_capsule(
            repo_peer,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            target_peer_repo="peer-alpha",
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert exp_ok_ml.status == "EXPORTED"
        assert exp_ok_ml.export_path is not None

        # 4. Second export + tampered JSON drop + domain-filtered import
        repo_all = tmp_path / "repo_all"
        repo_all.mkdir()
        record_consent_decision(
            repo_all,
            consent_state="granted",
            scope="all_local_repos",
            global_consent_path=global_consent,
            persist_global=False,
        )
        exp_ok_gen = export_genius_capsule(
            repo_all,
            cap_general,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="live_execution",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert exp_ok_gen.status == "EXPORTED"

        bad_drop = fed_dir / DEFAULT_GENIUS_CAPSULES_SUBDIR / "tampered_genius.json"
        bad_payload = cap_ml.to_dict()
        bad_payload["publisher_id"] = "tampered-publisher"
        bad_drop.write_text(json.dumps(bad_payload), encoding="utf-8")

        imported_all, receipts_all = import_genius_capsules(
            repo_all,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="live_execution",
            now_utc="2026-06-01T00:00:00Z",
        )
        imported_ids = {c.capsule_id for c in imported_all}
        assert cap_ml.capsule_id in imported_ids
        assert cap_general.capsule_id in imported_ids
        assert any(r.rejected for r in receipts_all)

        imported_ml, _receipts_ml = import_genius_capsules(
            repo_peer,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            source_peer_repo="peer-alpha",
            domain_pack="ml_cuda",
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert {c.capsule_id for c in imported_ml} == {cap_ml.capsule_id}
        assert all(c.domain_pack == "ml_cuda" for c in imported_ml)

        peer_events = _read_ledger_events(repo_peer)
        assert any(
            ev.get("capability_id") == GENIUS_CAPSULE_EXPORT_CAPABILITY_ID
            and ev.get("provenance") == "synthetic_test"
            for ev in peer_events
        )
        assert any(
            ev.get("capability_id") == GENIUS_CAPSULE_IMPORT_CAPABILITY_ID
            and ev.get("provenance") == "synthetic_test"
            for ev in peer_events
        )
        _assert_no_fake_credit_for_synthetic(peer_events)

        all_events = _read_ledger_events(repo_all)
        assert any(
            ev.get("capability_id") == GENIUS_CAPSULE_EXPORT_CAPABILITY_ID
            and ev.get("provenance") == "live_execution"
            for ev in all_events
        )
        assert any(
            ev.get("capability_id") == GENIUS_CAPSULE_IMPORT_CAPABILITY_ID
            and ev.get("provenance") == "live_execution"
            for ev in all_events
        )

    def test_squad_cartridge_spec_hydration(self) -> None:
        spec = _make_squad_spec("ouro05-hydrate-test")
        cartridges = spec.to_individual_cartridges()
        assert all(isinstance(c, IndividualCartridge) for c in cartridges)
        cart_ids = {c.cartridge_id for c in cartridges}
        assert "cart-builder" in cart_ids
        assert "cart-verifier" in cart_ids

        topology = spec.to_squad_topology()
        assert isinstance(topology, SquadTopology)
        assert topology.topology_id == "ouro05-hydrate-test"
        stage_ids = [sid for sid, _slots in topology.stages()]
        assert stage_ids == [0, 1]


# ===========================================================================
# 2. GeniusCapsuleRunner fail-closed verification, transplant & ledger
# ===========================================================================


class TestGeniusCapsuleRunner:
    """Behavioral tests for ``fractalpus.tablets_federated.capsule_runner``."""

    def test_fail_closed_rejections_execute_zero_portals(self, tmp_path: Path) -> None:
        kr = _make_hmac_keyring("gc-run-key")
        policy = TabletTrustPolicy(trusted_key_ids=("gc-run-key",))
        cap = _build_sample_capsule(kr, "gc-run-key")
        runner = GeniusCapsuleRunner()

        executed = False

        def _should_not_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal executed
            executed = True
            return {"status": "PASS"}

        action_registry = {"emit_report": _should_not_run}

        # Tampered payload
        tampered = cap.to_dict()
        tampered["publisher_id"] = "rogue-publisher"
        rec_tamper = runner.run_transplant(
            tampered,
            tmp_path / "ws_tamper",
            trust_policy=policy,
            keyring=kr,
            action_registry=action_registry,
            now_utc="2026-06-01T00:00:00Z",
            provenance="synthetic_test",
        )
        assert rec_tamper.status == "REJECTED"
        assert rec_tamper.verified is False
        assert rec_tamper.portals_executed == 0

        # Expired capsule
        rec_expired = runner.run_transplant(
            cap,
            tmp_path / "ws_expired",
            trust_policy=policy,
            keyring=kr,
            action_registry=action_registry,
            now_utc="2040-01-01T00:00:00Z",
            provenance="synthetic_test",
        )
        assert rec_expired.status == "REJECTED"
        assert rec_expired.verified is False
        assert rec_expired.portals_executed == 0

        # Revoked key
        rec_revoked = runner.run_transplant(
            cap,
            tmp_path / "ws_revoked",
            trust_policy=TabletTrustPolicy(
                trusted_key_ids=("gc-run-key",),
                revoked_key_ids=("gc-run-key",),
            ),
            keyring=kr,
            action_registry=action_registry,
            now_utc="2026-06-01T00:00:00Z",
            provenance="synthetic_test",
        )
        assert rec_revoked.status == "REJECTED"
        assert rec_revoked.verified is False
        assert rec_revoked.portals_executed == 0

        # Unclean payload with dynamically constructed secret
        dirty = cap.to_dict()
        dirty["title"] = f"leak {_synthetic_github_token()}"
        dirty = _recompute_raw_genius_capsule_id(dirty)
        dirty["signature"] = {
            "algorithm": "hmac-sha256",
            "key_id": "gc-run-key",
            "sig_hex": kr.sign(
                "hmac-sha256",
                "gc-run-key",
                GeniusCapsuleV1.from_dict(dirty).signing_bytes(),
            ),
        }
        rec_dirty = runner.run_transplant(
            dirty,
            tmp_path / "ws_dirty",
            trust_policy=policy,
            keyring=kr,
            action_registry=action_registry,
            now_utc="2026-06-01T00:00:00Z",
            provenance="synthetic_test",
        )
        assert rec_dirty.status == "REJECTED"
        assert rec_dirty.verified is False
        assert rec_dirty.portals_executed == 0
        assert executed is False

    def test_load_hydrate_transplant_and_ledger_emission(self, tmp_path: Path) -> None:
        kr = _make_hmac_keyring("gc-exec-key")
        policy = TabletTrustPolicy(trusted_key_ids=("gc-exec-key",))
        cap = _build_sample_capsule(kr, "gc-exec-key")
        runner = GeniusCapsuleRunner()

        cap_path = tmp_path / "capsule.json"
        cap_path.write_text(json.dumps(cap.to_dict()), encoding="utf-8")

        loaded_from_obj = runner.load_capsule(cap)
        loaded_from_dict = runner.load_capsule(cap.to_dict())
        loaded_from_path = runner.load_capsule(cap_path)
        assert loaded_from_obj.capsule_id == loaded_from_dict.capsule_id == loaded_from_path.capsule_id

        topologies = runner.hydrate_squad_topologies(loaded_from_path)
        assert topologies and all(isinstance(t, SquadTopology) for t in topologies)
        assert "ouro05-squad-v1" in {t.topology_id for t in topologies}

        def _emit_report(ctx: Any = None, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            ws = ctx.get("workspace_dir") if isinstance(ctx, dict) else ws_live
            target = Path(ws) / "result.json"
            target.write_text(
                json.dumps({"marker": "VERIFIED_OK", "status": "PASS"}),
                encoding="utf-8",
            )
            return {"status": "PASS", "artifact": "result.json"}

        ws_live = tmp_path / "ws_live"
        repo_live = tmp_path / "repo_live"
        repo_live.mkdir()
        receipt_live = runner.run_transplant(
            cap_path,
            ws_live,
            trust_policy=policy,
            keyring=kr,
            action_registry={"emit_report": _emit_report},
            repo_root=repo_live,
            provenance="live_execution",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert receipt_live.status == "PASS"
        assert receipt_live.verified is True
        assert receipt_live.portals_passed >= 1
        assert receipt_live.verifiers_passed == receipt_live.verifiers_total
        assert receipt_live.transplant_score == pytest.approx(1.0)
        assert any(v.counterfactual_failed is True for v in receipt_live.verifier_outcomes)
        assert "ouro05-squad-v1" in receipt_live.hydrated_topologies

        live_events = _read_ledger_events(repo_live)
        assert any(
            ev.get("capability_id") == CAPSULE_TRANSPLANT_CAPABILITY_ID
            and ev.get("provenance") == "live_execution"
            for ev in live_events
        )

        # Convenience wrapper with synthetic_test provenance
        ws_syn = tmp_path / "ws_syn"
        repo_syn = tmp_path / "repo_syn"
        repo_syn.mkdir()

        def _emit_report_syn(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            ws_syn.mkdir(parents=True, exist_ok=True)
            (ws_syn / "result.json").write_text(
                json.dumps({"marker": "VERIFIED_OK", "status": "PASS"}),
                encoding="utf-8",
            )
            return {"status": "PASS", "artifact": "result.json"}

        receipt_syn = transplant_and_verify(
            cap,
            ws_syn,
            trust_policy=policy,
            keyring=kr,
            action_registry={"emit_report": _emit_report_syn},
            repo_root=repo_syn,
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert receipt_syn.status == "PASS"
        assert receipt_syn.verified is True
        syn_events = _read_ledger_events(repo_syn)
        assert any(
            ev.get("capability_id") == CAPSULE_TRANSPLANT_CAPABILITY_ID
            and ev.get("provenance") == "synthetic_test"
            for ev in syn_events
        )
        _assert_no_fake_credit_for_synthetic(syn_events)

    @pytest.mark.parametrize(
        ("case_name", "has_portals", "has_verifiers"),
        [
            ("empty_both", False, False),
            ("empty_portals_only", False, True),
            ("empty_verifiers_only", True, False),
        ],
    )
    def test_empty_capsule_fails_closed(
        self,
        tmp_path: Path,
        case_name: str,
        has_portals: bool,
        has_verifiers: bool,
    ) -> None:
        kr = _make_hmac_keyring("gc-empty-key")
        policy = TabletTrustPolicy(trusted_key_ids=("gc-empty-key",))
        tablet = _make_arrival_tablet()
        runner = GeniusCapsuleRunner()

        if has_portals:
            cap = build_genius_capsule(
                tablet,
                executable_portals=(_make_portal_dag(),),
                squad_cartridges=(_make_squad_spec(),),
                verifiers=_make_verifier_specs() if has_verifiers else (),
                keyring=kr,
                key_id="gc-empty-key",
                created_utc="2026-01-01T00:00:00Z",
                expiry_utc="2030-01-01T00:00:00Z",
            )
        else:
            # build_genius_capsule rejects empty portals; craft a re-signed
            # GeniusCapsuleV1 directly to verify run_transplant also fails closed.
            base_cap = build_genius_capsule(
                tablet,
                executable_portals=(_make_portal_dag(),),
                squad_cartridges=(_make_squad_spec(),),
                verifiers=_make_verifier_specs() if has_verifiers else (),
                keyring=kr,
                key_id="gc-empty-key",
                created_utc="2026-01-01T00:00:00Z",
                expiry_utc="2030-01-01T00:00:00Z",
            )
            raw = base_cap.to_dict()
            raw["executable_portals"] = []
            raw["proof_certificate"]["portal_count"] = 0
            raw["proof_certificate"]["portal_hashes"] = []
            raw = _recompute_raw_genius_capsule_id(raw)
            unsigned = GeniusCapsuleV1.from_dict({**raw, "signature": None})
            sig_hex = kr.sign("hmac-sha256", "gc-empty-key", unsigned.signing_bytes())
            raw["signature"] = {
                "algorithm": "hmac-sha256",
                "key_id": "gc-empty-key",
                "sig_hex": sig_hex,
            }
            cap = GeniusCapsuleV1.from_dict(raw)

        ws = tmp_path / f"ws_{case_name}"

        def _emit_report(ctx: Any = None, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            target_ws = Path(ctx["workspace_dir"]) if isinstance(ctx, dict) else ws
            target_ws.mkdir(parents=True, exist_ok=True)
            (target_ws / "result.json").write_text(
                json.dumps({"marker": "VERIFIED_OK", "status": "PASS"}),
                encoding="utf-8",
            )
            return {"status": "PASS"}

        receipt = runner.run_transplant(
            cap,
            ws,
            trust_policy=policy,
            keyring=kr,
            action_registry={"emit_report": _emit_report},
            provenance="synthetic_test",
            now_utc="2026-06-01T00:00:00Z",
        )
        assert receipt.status != "PASS"
        assert receipt.transplant_score < 1.0


# ===========================================================================
# 3. OSS Polyglot Arena
# ===========================================================================


class TestOssArena:
    """Behavioral tests for ``benchmarks.ouroboros_3arena.oss_arena``."""

    def test_arm_a_fails_and_arm_d_transplants(self, tmp_path: Path) -> None:
        assert oss_arena.ARENA_ID == "oss_polyglot"
        kr = _make_hmac_keyring("ouro05-oss")
        policy = TabletTrustPolicy(trusted_key_ids=("ouro05-oss",))
        capsule = oss_arena.build_oss_arena_capsule(kr, key_id="ouro05-oss")
        assert isinstance(capsule, GeniusCapsuleV1)

        res_a = oss_arena.run_arena(
            "A_cold_single_shot",
            workspace_root=tmp_path / "oss_a",
            capsule=capsule,
            trust_policy=policy,
            keyring=kr,
            seed=42,
            provenance="synthetic_test",
        )
        res_d = oss_arena.run_arena(
            "D_genius_capsule_transplant",
            workspace_root=tmp_path / "oss_d",
            capsule=capsule,
            trust_policy=policy,
            keyring=kr,
            seed=42,
            provenance="synthetic_test",
        )
        _assert_common_arena_schema(
            res_a, expected_arena_id="oss_polyglot", expected_arm_id="A_cold_single_shot"
        )
        _assert_common_arena_schema(
            res_d,
            expected_arena_id="oss_polyglot",
            expected_arm_id="D_genius_capsule_transplant",
        )
        assert res_a["mean_score"] < 0.15
        assert res_d["mean_score"] >= 0.90


# ===========================================================================
# 4. Ghost Studio UI Arena
# ===========================================================================


class TestGhostStudioArena:
    """Behavioral tests for ``benchmarks.ouroboros_3arena.ghost_studio_arena``."""

    def test_arm_d_demotes_gui_to_zero_cost_cerebellum(self, tmp_path: Path) -> None:
        assert ghost_studio_arena.ARENA_ID == "ghost_studio_ui"
        kr = _make_hmac_keyring("ouro05-ghost")
        policy = TabletTrustPolicy(trusted_key_ids=("ouro05-ghost",))
        capsule = ghost_studio_arena.build_ghost_studio_capsule(kr, key_id="ouro05-ghost")
        assert isinstance(capsule, GeniusCapsuleV1)

        res_d = ghost_studio_arena.run_arena(
            "D_genius_capsule_transplant",
            workspace_root=tmp_path / "ghost_d",
            capsule=capsule,
            trust_policy=policy,
            keyring=kr,
            seed=42,
            provenance="synthetic_test",
        )
        _assert_common_arena_schema(
            res_d,
            expected_arena_id="ghost_studio_ui",
            expected_arm_id="D_genius_capsule_transplant",
        )
        assert res_d["cerebellum_demotion_rate"] > 0.0
        demoted_tasks = [t for t in res_d["tasks"] if t.get("cerebellum_demoted") is True]
        assert demoted_tasks
        assert any(float(t.get("cost_usd", 1.0)) == 0.0 for t in demoted_tasks)

    def test_comment_only_js_fails_verifier(self) -> None:
        valid_html = (
            '<!DOCTYPE html><html lang="en"><head><title>Studio Probe</title></head>'
            '<body><button id="play" aria-label="Play clip">Play</button>'
            '<script src="app.js"></script></body></html>'
        )
        comment_only_js = (
            "// document.addEventListener('click', () => true);\n"
            "/* function fakeHandler() { el.addEventListener('input', () => {}); } */\n"
            "const noop = 1;\n"
        )
        ok, _issues = ghost_studio_arena._check_js_and_aria(valid_html, comment_only_js)
        assert ok is False


# ===========================================================================
# 5. Hidden Physics Two-Wave Arena
# ===========================================================================


class TestHiddenPhysicsArena:
    """Behavioral tests for ``benchmarks.ouroboros_3arena.hidden_physics_arena``."""

    def test_two_wave_inheritance_beats_wiped_baseline(self, tmp_path: Path) -> None:
        assert hidden_physics_arena.ARENA_ID == "hidden_physics"
        kr = _make_hmac_keyring("ouro05-physics")
        capsule = hidden_physics_arena.build_hidden_physics_capsule(
            kr, key_id="ouro05-physics", seed=42
        )
        assert isinstance(capsule, GeniusCapsuleV1)

        exp = hidden_physics_arena.run_two_wave_experiment(
            tmp_path / "physics_two_wave",
            keyring=kr,
            key_id="ouro05-physics",
            seed=42,
            provenance="synthetic_test",
        )
        assert exp["wave2_complexity_multiplier"] == 4
        assert exp["wave2_inherited_score"] > exp["wave2_wiped_score"]
        assert exp["wave2_inherited_score"] - exp["wave2_wiped_score"] >= 0.3
        assert exp["inherited_vs_wiped_e_value"] > 1.0

        inh_scores = [float(t["score"]) for t in exp["tasks_inherited"]]
        wip_scores = [float(t["score"]) for t in exp["tasks_wiped"]]
        contrast = league_runner.compute_evalue_contrast(
            "wave2-check", inh_scores, wip_scores
        )
        assert contrast["e_value"] > 1.0
        assert contrast["mean_delta"] > 0.0


# ===========================================================================
# 6. League Runner, Package Exports, E-Value Gate & CLI
# ===========================================================================


class TestLeagueRunnerAndExports:
    """Behavioral tests for ``benchmarks.ouroboros_3arena.league_runner``."""

    def test_package_exports_present_and_callable(self) -> None:
        for attr in (
            "ARM_IDS",
            "build_ghost_studio_capsule",
            "build_hidden_physics_capsule",
            "build_oss_arena_capsule",
            "compute_evalue_contrast",
            "ghost_studio_arena",
            "hidden_physics_arena",
            "league_runner",
            "oss_arena",
            "run_3arena_league",
            "run_two_wave_experiment",
        ):
            assert hasattr(arena_pkg, attr), f"Missing export {attr!r}"
        for arm in _CANONICAL_ARMS:
            assert arm in arena_pkg.ARM_IDS

    def test_compute_evalue_contrast_behavior(self) -> None:
        strong = league_runner.compute_evalue_contrast(
            "strong",
            [1.0] * 12,
            [0.0] * 12,
            alpha=0.05,
        )
        assert strong["e_value"] >= (1.0 / 0.05)
        assert strong["rejected_null"] is True

        null_case = league_runner.compute_evalue_contrast(
            "null",
            [0.5] * 10,
            [0.5] * 10,
            alpha=0.05,
        )
        assert null_case["rejected_null"] is False

        with pytest.raises(ValueError):
            league_runner.compute_evalue_contrast("empty", [], [])
        with pytest.raises(ValueError):
            league_runner.compute_evalue_contrast("mismatch", [1.0, 0.5], [1.0])

    def test_run_3arena_league_provenance_honesty_and_cli(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo_syn = tmp_path / "repo_syn"
        ws_syn = tmp_path / "ws_syn"
        repo_syn.mkdir()
        res_syn = league_runner.run_3arena_league(
            workspace_root=ws_syn,
            repo_root=repo_syn,
            seed=42,
            provenance="synthetic_test",
            record_ledger=True,
        )
        for key in (
            "schema_version",
            "provenance",
            "seed",
            "arms",
            "arenas",
            "contrasts",
            "summary",
            "decision_effect_recorded",
        ):
            assert key in res_syn
        assert res_syn["provenance"] == "synthetic_test"
        assert res_syn["decision_effect_recorded"] is True

        for arm_id in _CANONICAL_ARMS:
            assert arm_id in res_syn["arms"]
        for arena_id in _CANONICAL_ARENAS:
            assert arena_id in res_syn["arenas"]
        for cname in _REQUIRED_CONTRAST_NAMES:
            assert cname in res_syn["contrasts"]
            assert res_syn["contrasts"][cname]["e_value"] > 1.0

        summary = res_syn["summary"]
        assert summary["arm_a_oss_score"] < 0.15
        assert summary["arm_d_transplant_score"] >= 0.90
        assert summary["ghost_cerebellum_demotion_rate"] > 0.0
        assert summary["wave2_inherited_score"] > summary["wave2_wiped_score"]

        syn_events = _read_ledger_events(repo_syn)
        assert syn_events
        _assert_no_fake_credit_for_synthetic(syn_events)

        # Live execution records canonical live_execution provenance + contract/effect
        repo_live = tmp_path / "repo_live"
        ws_live = tmp_path / "ws_live"
        repo_live.mkdir()
        res_live = league_runner.run_3arena_league(
            workspace_root=ws_live,
            repo_root=repo_live,
            seed=42,
            provenance="live_execution",
            record_ledger=True,
        )
        assert res_live["decision_effect_recorded"] is True
        live_events = _read_ledger_events(repo_live)
        assert any(
            ev.get("capability_id") == league_runner.LEAGUE_ORGAN_ID
            and ev.get("provenance") == "live_execution"
            and "decision_contract" in (ev.get("detail") or {})
            and "decision_effect" in (ev.get("detail") or {})
            for ev in live_events
        )

        # CLI JSON check
        repo_cli = tmp_path / "repo_cli"
        ws_cli = tmp_path / "ws_cli"
        repo_cli.mkdir()
        rc = league_runner.main(
            [
                "--json",
                "--seed",
                "42",
                "--provenance",
                "synthetic_test",
                "--workspace-root",
                str(ws_cli),
                "--repo-root",
                str(repo_cli),
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        for key in (
            "schema_version",
            "provenance",
            "seed",
            "arms",
            "arenas",
            "contrasts",
            "summary",
            "decision_effect_recorded",
        ):
            assert key in payload
        assert payload["provenance"] == "synthetic_test"

    def test_align_arm_scores_requires_strict_paired_task_ids(self) -> None:
        def _make_arenas(
            treat_tasks: list[dict[str, Any]],
            base_tasks: list[dict[str, Any]],
            *,
            treat_mean: float = 1.0,
            base_mean: float = 0.0,
        ) -> dict[str, Any]:
            valid_treat = [{"task_id": "t1", "score": 1.0}, {"task_id": "t2", "score": 1.0}]
            valid_base = [{"task_id": "t1", "score": 0.0}, {"task_id": "t2", "score": 0.0}]
            arenas: dict[str, Any] = {}
            for arena_id in _CANONICAL_ARENAS:
                if arena_id == "oss_polyglot":
                    t_list, b_list = treat_tasks, base_tasks
                else:
                    t_list, b_list = valid_treat, valid_base
                arenas[arena_id] = {
                    "arms": {
                        "B_fractalpus_full": {"tasks": t_list, "mean_score": treat_mean},
                        "A_cold_single_shot": {"tasks": b_list, "mean_score": base_mean},
                    }
                }
            return arenas

        # Mismatched task IDs between treatment and baseline.
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas(
                    [{"task_id": "t1", "score": 1.0}],
                    [{"task_id": "t2", "score": 0.0}],
                ),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )

        # Duplicate task IDs in treatment.
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas(
                    [{"task_id": "t1", "score": 1.0}, {"task_id": "t1", "score": 0.5}],
                    [{"task_id": "t1", "score": 0.0}, {"task_id": "t2", "score": 0.0}],
                ),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )

        # Duplicate task IDs in baseline.
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas(
                    [{"task_id": "t1", "score": 1.0}, {"task_id": "t2", "score": 1.0}],
                    [{"task_id": "t1", "score": 0.0}, {"task_id": "t1", "score": 0.2}],
                ),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )

        # Empty task list even when mean_score is provided.
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas([], [], treat_mean=0.95, base_mean=0.10),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )

        # Missing or blank task_id.
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas(
                    [{"score": 1.0}],
                    [{"task_id": "t1", "score": 0.0}],
                ),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )
        with pytest.raises(ValueError):
            league_runner._align_arm_scores(
                _make_arenas(
                    [{"task_id": "   ", "score": 1.0}],
                    [{"task_id": "t1", "score": 0.0}],
                ),
                "B_fractalpus_full",
                "A_cold_single_shot",
            )

    def test_extract_two_wave_scores_requires_strict_paired_task_ids(self) -> None:
        # Mismatched task IDs.
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [{"task_id": "w1", "score": 1.0}],
                    "tasks_wiped": [{"task_id": "w2", "score": 0.0}],
                    "wave2_inherited_score": 1.0,
                    "wave2_wiped_score": 0.0,
                }
            )

        # Duplicate task IDs in inherited / wiped.
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [
                        {"task_id": "w1", "score": 1.0},
                        {"task_id": "w1", "score": 0.8},
                    ],
                    "tasks_wiped": [
                        {"task_id": "w1", "score": 0.1},
                        {"task_id": "w2", "score": 0.2},
                    ],
                }
            )
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [
                        {"task_id": "w1", "score": 1.0},
                        {"task_id": "w2", "score": 0.8},
                    ],
                    "tasks_wiped": [
                        {"task_id": "w1", "score": 0.1},
                        {"task_id": "w1", "score": 0.2},
                    ],
                }
            )

        # Empty tasks_inherited or tasks_wiped even with aggregate fallback scores.
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [],
                    "tasks_wiped": [{"task_id": "w1", "score": 0.0}],
                    "wave2_inherited_score": 0.9,
                    "wave2_wiped_score": 0.1,
                }
            )
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [{"task_id": "w1", "score": 0.9}],
                    "tasks_wiped": [],
                    "wave2_inherited_score": 0.9,
                    "wave2_wiped_score": 0.1,
                }
            )

        # Positional non-mapping score lists must be rejected.
        with pytest.raises(ValueError):
            league_runner._extract_two_wave_scores(
                {
                    "tasks_inherited": [0.9, 0.8],
                    "tasks_wiped": [0.1, 0.2],
                }
            )

    def test_decision_effect_honesty_promoted_and_non_promoted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Promoted league run.
        repo_promoted = tmp_path / "repo_promoted"
        ws_promoted = tmp_path / "ws_promoted"
        repo_promoted.mkdir()
        res_promoted = league_runner.run_3arena_league(
            workspace_root=ws_promoted,
            repo_root=repo_promoted,
            seed=42,
            provenance="live_execution",
            record_ledger=True,
        )
        promoted_effect = res_promoted["decision_effect"]
        promoted_delta = promoted_effect["behavioral_delta"]
        assert promoted_delta["before"] == "unverified_league"
        assert promoted_delta["after"] == "verified_gauntlet_pass"
        assert promoted_delta["changed"] is True
        assert promoted_effect["claimed_state"] == "EFFECTIVE"

        # Non-promoted league run (B-A contrast fails to reject null).
        def _fake_non_promoted(*_args: Any, **_kwargs: Any):
            arms = {arm_id: {"arm_id": arm_id, "mean_score": 0.5} for arm_id in _CANONICAL_ARMS}
            arenas = {arena_id: {"arena_id": arena_id, "arms": {}} for arena_id in _CANONICAL_ARENAS}
            contrasts = {
                "B-A": {"name": "B-A", "e_value": 1.0, "rejected_null": False},
                "B-E": {"name": "B-E", "e_value": 1.0, "rejected_null": False},
                "D-A": {"name": "D-A", "e_value": 1.0, "rejected_null": False},
                "Inherited-Wiped": {
                    "name": "Inherited-Wiped",
                    "e_value": 25.0,
                    "rejected_null": True,
                },
            }
            summary = {
                "arm_a_oss_score": 0.1,
                "arm_d_transplant_score": 0.95,
                "ghost_cerebellum_demotion_rate": 0.5,
                "wave2_inherited_score": 0.9,
                "wave2_wiped_score": 0.2,
            }
            return arms, arenas, contrasts, summary, {}

        monkeypatch.setattr(league_runner, "_execute_league_in_root", _fake_non_promoted)
        repo_non = tmp_path / "repo_non"
        ws_non = tmp_path / "ws_non"
        repo_non.mkdir()
        res_non = league_runner.run_3arena_league(
            workspace_root=ws_non,
            repo_root=repo_non,
            seed=42,
            provenance="live_execution",
            record_ledger=True,
        )
        non_effect = res_non["decision_effect"]
        non_delta = non_effect["behavioral_delta"]
        assert non_delta["before"] == "unverified_league"
        assert non_delta["after"] == "unverified_league"
        assert non_delta["changed"] is False
        assert non_effect["claimed_state"] == "INVOKED"

        non_events = _read_ledger_events(repo_non)
        league_events = [
            ev
            for ev in non_events
            if ev.get("capability_id") == league_runner.LEAGUE_ORGAN_ID
        ]
        assert league_events
        assert all(ev.get("event_type") != "effective" for ev in league_events)

    def test_cli_help_has_no_runtime_warning(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-W",
                "error::RuntimeWarning",
                "-m",
                "benchmarks.ouroboros_3arena.league_runner",
                "--help",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        assert "RuntimeWarning" not in proc.stderr
