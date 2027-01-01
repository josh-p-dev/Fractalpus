"""Behavioral tests for EF-1 #8722 Trust-Score Engine & Fleet-Wide KRL Revocation Bus."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.depot.depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
    PackQuarantinedError,
)
from fractalpus.depot.trust_score_and_revocation_bus import (
    DEFAULT_TRUST_KRL_REL_PATH,
    DEFAULT_TRUST_STATE_REL_PATH,
    MIN_HEALTHY_TRUST_SCORE,
    FederatedKRLPropagationBus,
    TrustScoreSignals,
    assess_pack_trust,
    compute_trust_score,
    propagate_krl_revocation,
)


def _make_pack(
    pack_id: str,
    *,
    signer: str,
    pqc_quorum_verified: bool = True,
    sbom_passed: bool = True,
    provenance_passed: bool = True,
    canary_health: str = "green",
    payload_content: str = '{"steps": []}',
) -> DepotPackEntry:
    _, namespace, name = pack_id.split("/", 2)
    return DepotPackEntry(
        pack_id=pack_id,
        namespace=namespace,
        name=name,
        version="1.0.0",
        sha256="a" * 64,
        signer=signer,
        payload_content=payload_content,
        metadata={
            "pqc_quorum_verified": pqc_quorum_verified,
            "sbom_passed": sbom_passed,
            "provenance_passed": provenance_passed,
            "canary_health": canary_health,
        },
    )


def _write_repo_manifest(repo_root: Path, packs: list[DepotPackEntry]) -> Path:
    manifest_path = repo_root / ".ops" / "depot" / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = DepotManifest(name=repo_root.name, packs=tuple(packs), source=str(manifest_path))
    manifest_path.write_text(json.dumps(manifest.to_dict(), indent=2) + "\n", encoding="utf-8")
    return manifest_path


class TestTrustScoreEngine:
    def test_valid_pqc_sbom_provenance_green_canary_scores_at_least_090(self) -> None:
        entry = _make_pack("depot/core/good", signer="key-good-1")
        assessment = assess_pack_trust(entry)

        assert assessment.quarantined is False
        assert assessment.trust_score >= MIN_HEALTHY_TRUST_SCORE
        assert assessment.trust_score == 1.0
        assert assessment.reasons == ("ok",)

    def test_missing_and_partial_pqc_quorum_score_lower(self) -> None:
        full = compute_trust_score(
            TrustScoreSignals(
                pack_id="depot/core/pqc",
                signer="key-pqc",
                pqc_verified_count=3,
                pqc_quorum_required=3,
                sbom_passed=True,
                provenance_passed=True,
                canary_health="green",
            )
        )
        partial = compute_trust_score(
            TrustScoreSignals(
                pack_id="depot/core/pqc",
                signer="key-pqc",
                pqc_verified_count=1,
                pqc_quorum_required=3,
                sbom_passed=True,
                provenance_passed=True,
                canary_health="green",
            )
        )
        missing = compute_trust_score(
            TrustScoreSignals(
                pack_id="depot/core/pqc",
                signer="key-pqc",
                pqc_quorum_verified=False,
                sbom_passed=True,
                provenance_passed=True,
                canary_health="green",
            )
        )

        assert full.trust_score >= 0.90
        assert partial.trust_score < 0.90
        assert missing.trust_score < partial.trust_score < full.trust_score
        assert "pqc_quorum_incomplete" in partial.reasons
        assert "pqc_quorum_missing" in missing.reasons

    def test_sbom_provenance_and_canary_degradations_reduce_score(self) -> None:
        degraded = compute_trust_score(
            TrustScoreSignals(
                pack_id="depot/core/deg",
                signer="key-deg",
                pqc_quorum_verified=True,
                sbom_passed=False,
                provenance_passed=False,
                canary_health="degraded",
            )
        )
        red = compute_trust_score(
            TrustScoreSignals(
                pack_id="depot/core/red",
                signer="key-red",
                pqc_quorum_verified=True,
                sbom_passed=True,
                provenance_passed=True,
                canary_health="red",
            )
        )

        assert degraded.trust_score < red.trust_score < 0.90
        assert "sbom_failed" in degraded.reasons
        assert "provenance_failed" in degraded.reasons
        assert "canary_degraded" in degraded.reasons
        assert "canary_failed" in red.reasons

    def test_corrupt_krl_fails_closed(self) -> None:
        entry = _make_pack("depot/core/safe", signer="key-safe")
        assessment = assess_pack_trust(entry, krl="{not-valid-json")

        assert assessment.quarantined is True
        assert assessment.trust_score == 0.0
        assert "krl_invalid" in assessment.reasons


class TestRevocationPropagationBus:
    def test_propagation_across_three_repos_quarantines_revoked_and_preserves_valid(
        self, tmp_path: Path
    ) -> None:
        revoked_pack = _make_pack("depot/core/compromised", signer="key-compromised")
        valid_pack = _make_pack("depot/core/trusted", signer="key-trusted")

        repos = [tmp_path / f"repo-{idx}" for idx in range(3)]
        manifest_paths = [_write_repo_manifest(repo, [revoked_pack, valid_pack]) for repo in repos]

        bus = FederatedKRLPropagationBus(repos)
        result = bus.propagate(["key-compromised"])

        assert result.ok is True
        assert len(result.receipts) == 3
        assert result.revoked_key_ids == ("key-compromised",)

        for repo, manifest_path, receipt in zip(repos, manifest_paths, result.receipts, strict=True):
            assert receipt.ok is True
            assert "depot/core/compromised" in receipt.quarantined_pack_ids
            assert "depot/core/trusted" not in receipt.quarantined_pack_ids

            # No leftover .tmp files
            tmp_files = list(repo.rglob("*.tmp"))
            assert tmp_files == []

            # Trust state file written atomically
            state = json.loads((repo / DEFAULT_TRUST_STATE_REL_PATH).read_text(encoding="utf-8"))
            assert "key-compromised" in state["revoked_key_ids"]
            assert state["quarantined_pack_ids"] == ["depot/core/compromised"]

            # Live registry loaded from manifest + repo KRL cache enforces fail-closed quarantine
            reg = DepotRegistry.from_json_file(manifest_path)
            bad_assessment = reg.assess_pack_trust(revoked_pack)
            good_assessment = reg.assess_pack_trust(valid_pack)
            assert bad_assessment.trust_score == 0.0
            assert bad_assessment.quarantined is True
            assert good_assessment.trust_score >= 0.90
            assert good_assessment.quarantined is False

            assert [p.pack_id for p in reg.list_trusted_packs()] == ["depot/core/trusted"]
            assert [p.pack_id for p in reg.quarantined_entries()] == ["depot/core/compromised"]

            with pytest.raises(PackQuarantinedError):
                reg.resolve("depot/core/compromised@1.0.0")
            with pytest.raises(PackQuarantinedError):
                reg.load_payload(revoked_pack)

            assert reg.resolve("depot/core/trusted@1.0.0").pack_id == "depot/core/trusted"
            assert reg.load_payload(valid_pack) == b'{"steps": []}'

    def test_monotonic_krl_merge_never_drops_previous_revocations(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo-mono"
        repo.mkdir()

        first = propagate_krl_revocation([repo], revoked_key_ids=["key-1"])
        second = propagate_krl_revocation([repo], revoked_key_ids=["key-2"])

        assert first.ok is True
        assert second.ok is True
        krl_data = json.loads((repo / DEFAULT_TRUST_KRL_REL_PATH).read_text(encoding="utf-8"))
        assert krl_data["revoked_key_ids"] == ["key-1", "key-2"]
