"""Behavioral tests for P0 outbound SmartScript sharing locks (#5946).

Verifies that federation_v2 CrossRepoCompoundingHub and depot pack_sync_v21
fail closed unless a verbatim human consent receipt bound to source_repo_name,
target_repo, redacted payload SHA-256, preview_shown=True, and
bucket_a_redacted=True is supplied.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.pack_sync_v21 import (
    PackSecretLeakError,
    resolve_enrolled_repos,
    sync_packs_v21,
    validate_and_normalize_pack_v21,
    verify_installed_pack_v21,
)
from fractalpus.federation_v2.cross_repo_compounding_hub import CrossRepoCompoundingHub
from fractalpus.federation_v2.hub import compute_content_hash


def _valid_consent(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    **overrides: Any,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
        ),
    }
    receipt.update(overrides)
    return receipt


def _make_hub(tmp_path: Path) -> tuple[CrossRepoCompoundingHub, Path, Path]:
    hub_dir = tmp_path / "hub-store"
    repo_a = tmp_path / "alpha-repo"
    repo_b = tmp_path / "beta-repo"
    repo_a.mkdir(parents=True, exist_ok=True)
    repo_b.mkdir(parents=True, exist_ok=True)
    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a, repo_id="alpha-repo")
    hub.enroll_repo(repo_b, repo_id="beta-repo")
    return hub, repo_a, repo_b


class TestCrossRepoHubOutboundLock:
    def test_publish_smartscript_capsule_blocks_missing_and_bypass_consent(
        self, tmp_path: Path
    ) -> None:
        hub, repo_a, _ = _make_hub(tmp_path)
        capsule_input = {
            "name": "fast-verify",
            "summary": "Verify fast",
            "payload": {"steps": ["pytest -q"]},
        }
        payload_sha = compute_content_hash(capsule_input["payload"])

        # Unconsented
        with pytest.raises(PermissionError):
            hub.publish_smartscript_capsule(repo_a, capsule_input)

        # Boolean / silent bypasses
        for bad_receipt in (
            True,
            {"federation_opt_in": True},
            {"yes": True},
            {"force": True},
            {"auto_approve": True},
            _valid_consent(
                source_repo_name="wrong-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="wrong-target",
                pack_sha256=payload_sha,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256="0" * 64,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
                preview_shown=False,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
                bucket_a_redacted=False,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
                typed_phrase="yes i agree",
            ),
        ):
            with pytest.raises(PermissionError):
                hub.publish_smartscript_capsule(
                    repo_a,
                    capsule_input,
                    consent_receipt=bad_receipt,  # type: ignore[arg-type]
                )

    def test_publish_and_import_smartscript_capsule_with_valid_consent(
        self, tmp_path: Path
    ) -> None:
        hub, repo_a, repo_b = _make_hub(tmp_path)
        capsule_input = {
            "name": "fast-verify",
            "summary": "Verify fast",
            "payload": {"steps": ["pytest -q"]},
        }
        payload_sha = compute_content_hash(capsule_input["payload"])
        receipt = hub.publish_smartscript_capsule(
            repo_a,
            capsule_input,
            consent_receipt=_valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
            ),
        )
        assert receipt.ok is True

        # Read-only import requires no consent
        report = hub.import_smartscript_capsules(repo_b)
        assert report.ok is True
        assert len(report.imported) == 1

    def test_publish_pack_locks_smartscript_only(self, tmp_path: Path) -> None:
        hub, repo_a, repo_b = _make_hub(tmp_path)
        smart_pack = {
            "kind": "smartscript",
            "name": "lint-pack",
            "summary": "Lint helper",
            "payload": {"cmd": "ruff check ."},
        }
        with pytest.raises(PermissionError):
            hub.publish_pack(repo_a, smart_pack)

        payload_sha = compute_content_hash(smart_pack["payload"])
        ok_smart = hub.publish_pack(
            repo_a,
            smart_pack,
            consent_receipt=_valid_consent(
                source_repo_name="alpha-repo",
                target_repo="hub-store",
                pack_sha256=payload_sha,
            ),
        )
        assert ok_smart.ok is True

        # Non-smartscript pack remains allowed
        scar_receipt = hub.publish_pack(
            repo_a,
            {
                "kind": "scar",
                "name": "ps51-scar",
                "summary": "Use ; in PS 5.1",
                "payload": {"guard": "use ;"},
            },
        )
        assert scar_receipt.ok is True

        # Read-only pull requires no consent
        pull = hub.pull_packs(repo_b)
        assert pull.ok is True
        assert len(pull.imported) == 2

    def test_benchmark_blocks_unconsented_smartscript_publish(self, tmp_path: Path) -> None:
        hub, repo_a, repo_b = _make_hub(tmp_path)
        with pytest.raises(PermissionError):
            hub.run_two_repo_compounding_benchmark(repo_a, repo_b)


class TestPackSyncV21OutboundLock:
    def _sample_pack(self, content: str = "echo ok\n") -> dict[str, Any]:
        return {
            "schema_version": "smartscript.v2.1",
            "pack_id": "demo-pack",
            "version": "1.0.0",
            "metadata": {"source_repo_name": "alpha-repo"},
            "files": {"scripts/run.sh": content},
        }

    def test_sync_blocks_unconsented_and_invalid_receipts(self, tmp_path: Path) -> None:
        target = tmp_path / "beta-repo"
        target.mkdir()
        raw_pack = self._sample_pack()
        norm = validate_and_normalize_pack_v21(raw_pack)

        for bad_receipt in (
            None,
            True,
            {"federation_opt_in": True},
            {"yes": True},
            {"force": True},
            _valid_consent(
                source_repo_name="other-repo",
                target_repo="beta-repo",
                pack_sha256=norm.sha256,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="other-target",
                pack_sha256=norm.sha256,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="beta-repo",
                pack_sha256="a" * 64,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="beta-repo",
                pack_sha256=norm.sha256,
                preview_shown=False,
            ),
            _valid_consent(
                source_repo_name="alpha-repo",
                target_repo="beta-repo",
                pack_sha256=norm.sha256,
                bucket_a_redacted=False,
            ),
        ):
            with pytest.raises(PermissionError):
                sync_packs_v21(
                    [raw_pack],
                    [target],
                    consent_receipt=bad_receipt,  # type: ignore[arg-type]
                    source_repo_name="alpha-repo",
                    target_repo="beta-repo",
                )

    def test_sync_rejects_unredacted_home_path(self, tmp_path: Path) -> None:
        target = tmp_path / "beta-repo"
        target.mkdir()
        leak_path = "/" + "home/" + "alice/secret.txt"
        bad_pack = self._sample_pack(content=f"cat {leak_path}\n")
        with pytest.raises(PackSecretLeakError):
            sync_packs_v21(
                [bad_pack],
                [target],
                fail_fast=True,
                source_repo_name="alpha-repo",
                target_repo="beta-repo",
            )

    def test_sync_succeeds_with_valid_consent_and_readonly_helpers_work(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "beta-repo"
        target.mkdir()
        raw_pack = self._sample_pack()
        norm = validate_and_normalize_pack_v21(raw_pack)
        assert len(resolve_enrolled_repos([target])) == 1

        report = sync_packs_v21(
            [raw_pack],
            [target],
            consent_receipt=_valid_consent(
                source_repo_name="alpha-repo",
                target_repo="beta-repo",
                pack_sha256=norm.sha256,
            ),
            source_repo_name="alpha-repo",
            target_repo="beta-repo",
        )
        assert report.synced == 1
        assert report.rejected == 0

        installed_dir = Path(report.receipts[0].target_dir)
        verified = verify_installed_pack_v21(installed_dir)
        assert verified.sha256 == norm.sha256
