"""Behavioral contract tests for cross_project_compounding & fleet_pack_healer.

Covers Bucket-A hygiene (zero local paths/secrets leaked across projects),
fail-closed outbound consent, bundle integrity & round-trip execution,
loop-breaker cooldown enforcement, idempotent worktree sanitization, and
absence of false healthy stamps.

Synthetic path fixtures are constructed via string concatenation so this test
file itself stays Bucket-A clean.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import cross_project_compounding as cpc
from fractalpus.smartscripts import fleet_pack_healer as fph


def _synthetic_win_path(*parts: str) -> str:
    drive = "C" + ":" + "\\"
    return drive + "\\".join(parts)


def _synthetic_posix_home(*parts: str) -> str:
    return "/" + "Users" + "/" + "/".join(parts)


def _make_consent_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    typed_phrase: str | None = None,
    preview_shown: bool = True,
    bucket_a_redacted: bool = True,
) -> dict[str, Any]:
    phrase = (
        typed_phrase
        if typed_phrase is not None
        else f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
    )
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": preview_shown,
        "bucket_a_redacted": bucket_a_redacted,
        "typed_phrase": phrase,
    }


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Contract Tester"],
        check=True,
        capture_output=True,
        text=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
        text=True,
    )


@dataclass
class _FakeDriftReport:
    skill_id: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"skill_id": self.skill_id, "reason": self.reason}


class TestCrossProjectCompoundingHygiene:
    def test_sanitize_scrubs_secrets_and_local_paths(self) -> None:
        win_repo = _synthetic_win_path("work", "demo-repo")
        other_win = _synthetic_win_path("temp", "secret.txt")
        posix_home = _synthetic_posix_home("alice", "notes.txt")
        fake_bearer = "Bearer " + "abc123XYZ_token_value"
        fake_url = "https" + "://user:pass@" + "example.com/api"
        fake_env = "MY_API_KEY=" + "super_secret_value_123"

        pack = {
            "schema_version": cpc.SMARTSCRIPT_V2_SCHEMA,
            "pack_id": "demo-pack",
            "status": "graduated",
            "api_key": "raw-key-value",
            "command": f"run {win_repo}\\script.py {other_win} {posix_home}",
            "headers": fake_bearer,
            "endpoint": fake_url,
            "env_line": fake_env,
        }

        sanitized, counters = cpc.sanitize_pack_payload(pack, repo_root=win_repo)

        assert counters["secrets_redacted"] >= 4
        assert counters["paths_normalized"] >= 3
        assert sanitized["api_key"] == cpc.REDACTED_SECRET_PLACEHOLDER
        assert cpc.REPO_ROOT_PLACEHOLDER in sanitized["command"]
        assert cpc.REDACTED_PATH_PLACEHOLDER in sanitized["command"]
        assert cpc.detect_unsanitized_leaks(sanitized) == []

    def test_detect_unsanitized_leaks_catches_bucket_a_violations(self) -> None:
        payload = {
            "token": "not-redacted",
            "win": _synthetic_win_path("dev", "proj"),
            "posix": _synthetic_posix_home("bob", "secret"),
            "vault": ".ops/founder_horcrux/state.json",
            "private_ns": "PrivateEngineInternal",
            "media": "data:image/png;base64," + "A" * 24,
            "url": "https" + "://admin:pw@" + "host.local/x",
            "env": "SERVICE_TOKEN=" + "live_val_999",
        }
        leaks = cpc.detect_unsanitized_leaks(payload)
        assert any(item.startswith("secret_key:") for item in leaks)
        assert any(item.startswith("windows_abs_path:") for item in leaks)
        assert any(item.startswith("posix_home_path:") for item in leaks)
        assert any(item.startswith("ops_vault_path:") for item in leaks)
        assert any(item.startswith("private_identifier:") for item in leaks)
        assert any(item.startswith("base64_media_uri:") for item in leaks)
        assert any(item.startswith("url_credentials:") for item in leaks)
        assert any(item.startswith("env_secret_assignment:") for item in leaks)

    def test_export_fails_closed_without_consent_or_with_bypass_flags(self, tmp_path: Path) -> None:
        pack = {"schema_version": cpc.SMARTSCRIPT_V2_SCHEMA, "pack_id": "safe-pack", "status": "graduated"}
        with pytest.raises(cpc.OutboundShareConsentError):
            cpc.export_compounding_bundle(tmp_path, packs=[pack], target_repo="target-repo")
        with pytest.raises(cpc.OutboundShareConsentError):
            cpc.export_compounding_bundle(tmp_path, packs=[pack], target_repo="target-repo", yes=True)
        with pytest.raises(cpc.OutboundShareConsentError):
            cpc.export_compounding_bundle(tmp_path, packs=[pack], target_repo="target-repo", force=True)
        with pytest.raises(cpc.OutboundShareConsentError):
            cpc.export_compounding_bundle(tmp_path, packs=[pack], target_repo="target-repo", auto_approve=True)

    def test_verify_bundle_integrity_rejects_tampering_and_traversal(self) -> None:
        pack = {"schema_version": cpc.SMARTSCRIPT_V2_SCHEMA, "pack_id": "good", "status": "graduated"}
        pack_sha = cpc.compute_sha256_digest(pack)
        bundle: dict[str, Any] = {
            "schema_version": cpc.TRANSFER_SCHEMA_VERSION,
            "created_at": "2026-01-01T00:00:00+00:00",
            "source_label": "src",
            "pack_count": 1,
            "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
            "packs": [{"pack_id": "good", "sha256": pack_sha, "pack": pack}],
        }
        bundle["manifest_sha256"] = cpc.compute_sha256_digest(
            {k: v for k, v in bundle.items() if k != "manifest_sha256"}
        )

        ok_res = cpc.verify_bundle_integrity(bundle, strict=True)
        assert ok_res["ok"] is True

        tampered = json.loads(json.dumps(bundle))
        tampered["pack_count"] = 2
        res_tampered = cpc.verify_bundle_integrity(tampered, strict=False)
        assert res_tampered["ok"] is False
        assert any("pack_count_mismatch" in e for e in res_tampered["errors"])

        trav_pack = {**pack, "pack_id": "../escape"}
        trav_pack_sha = cpc.compute_sha256_digest(trav_pack)
        traversal = {
            "schema_version": cpc.TRANSFER_SCHEMA_VERSION,
            "created_at": "2026-01-01T00:00:00+00:00",
            "source_label": "src",
            "pack_count": 1,
            "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
            "packs": [{"pack_id": "../escape", "sha256": trav_pack_sha, "pack": trav_pack}],
        }
        traversal["manifest_sha256"] = cpc.compute_sha256_digest(
            {k: v for k, v in traversal.items() if k != "manifest_sha256"}
        )
        res_trav = cpc.verify_bundle_integrity(traversal, strict=False)
        assert res_trav["ok"] is False
        assert any("unsafe_pack_id" in e for e in res_trav["errors"])

    def test_measure_compounding_delta_rejects_non_finite_and_bool(self) -> None:
        with pytest.raises(cpc.CompoundingError):
            cpc.measure_compounding_delta({"wall_ms": float("nan")}, {"executed_count": 1, "zero_dollar_hits": 1})
        with pytest.raises(cpc.CompoundingError):
            cpc.measure_compounding_delta({"wall_ms": 100.0}, {"executed_count": True, "zero_dollar_hits": 1})

    def test_import_and_execute_transferred_pack_round_trip(self, tmp_path: Path) -> None:
        pack = {
            "schema_version": cpc.SMARTSCRIPT_V2_SCHEMA,
            "pack_id": "echo-pack",
            "status": "graduated",
            "action": "echo",
            "message": f"root={cpc.REPO_ROOT_PLACEHOLDER}",
        }
        pack_sha = cpc.compute_sha256_digest(pack)
        bundle: dict[str, Any] = {
            "schema_version": cpc.TRANSFER_SCHEMA_VERSION,
            "created_at": "2026-01-01T00:00:00+00:00",
            "source_label": "src-repo",
            "pack_count": 1,
            "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
            "packs": [{"pack_id": "echo-pack", "sha256": pack_sha, "pack": pack}],
        }
        bundle["manifest_sha256"] = cpc.compute_sha256_digest(
            {k: v for k, v in bundle.items() if k != "manifest_sha256"}
        )

        # Fallback consent verifier enforces exact sha & verbatim phrase.
        valid_receipt = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="dst-repo",
            pack_sha256=bundle["manifest_sha256"],
        )
        assert cpc._fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=valid_receipt,
            source_repo_name="src-repo",
            target_repo="dst-repo",
            pack_sha256=bundle["manifest_sha256"],
            payload=bundle,
        )["ok"] is True

        target_repo = tmp_path / "dst-repo"
        target_repo.mkdir()
        imported = cpc.import_compounding_bundle(bundle, target_repo)
        assert imported["ok"] is True
        assert imported["imported_pack_ids"] == ["echo-pack"]

        executed = cpc.execute_transferred_packs(target_repo, pack_ids=["echo-pack"])
        assert executed["ok"] is True
        assert executed["executed_count"] == 1
        assert executed["zero_dollar_hits"] == 1


class TestFleetPackHealerContracts:
    def test_cooldown_guard_skips_virtual_and_enforces_cooldown(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "smartscripts"
        virtual = _FakeDriftReport(skill_id="fleet.virtual", reason="drift")
        real = _FakeDriftReport(skill_id="real-pack", reason="v1")

        allowed_1, skipped_1 = fph._filter_drifted_packs_with_guard(
            [virtual, real], store_dir, cooldown_sec=300.0, now_ts=1000.0
        )
        assert [r.skill_id for r in allowed_1] == ["real-pack"]
        assert skipped_1 == ["fleet.virtual"]

        # Same content hash inside cooldown window -> skipped.
        allowed_2, skipped_2 = fph._filter_drifted_packs_with_guard(
            [real], store_dir, cooldown_sec=300.0, now_ts=1100.0
        )
        assert allowed_2 == []
        assert skipped_2 == ["real-pack"]

        # Changed content hash inside cooldown window -> allowed.
        changed = _FakeDriftReport(skill_id="real-pack", reason="v2")
        allowed_3, skipped_3 = fph._filter_drifted_packs_with_guard(
            [changed], store_dir, cooldown_sec=300.0, now_ts=1150.0
        )
        assert [r.skill_id for r in allowed_3] == ["real-pack"]
        assert skipped_3 == []

        # After cooldown expires -> allowed again even if unchanged.
        allowed_4, skipped_4 = fph._filter_drifted_packs_with_guard(
            [changed], store_dir, cooldown_sec=300.0, now_ts=1500.0
        )
        assert [r.skill_id for r in allowed_4] == ["real-pack"]
        assert skipped_4 == []

    def test_cooldown_guard_handles_invalid_inputs_safely(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "smartscripts"
        real = _FakeDriftReport(skill_id="real-pack", reason="v1")
        allowed, skipped = fph._filter_drifted_packs_with_guard(
            [real], store_dir, cooldown_sec=float("nan"), now_ts=True  # type: ignore[arg-type]
        )
        assert [r.skill_id for r in allowed] == ["real-pack"]
        assert skipped == []

    def test_sanitize_worktree_rejects_invalid_args_and_missing_dir(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist"
        res_missing = fph.sanitize_worktree_for_merge_closeout(missing)
        assert res_missing.refused is True
        assert res_missing.clean is False

        res_bad_age = fph.sanitize_worktree_for_merge_closeout(tmp_path, stale_lock_age_seconds=-1.0)
        assert res_bad_age.refused is True
        assert res_bad_age.clean is False

        res_bool_age = fph.sanitize_worktree_for_merge_closeout(
            tmp_path, stale_lock_age_seconds=True  # type: ignore[arg-type]
        )
        assert res_bool_age.refused is True
        assert res_bool_age.clean is False

    def test_sanitize_worktree_idempotent_and_no_false_healthy_dry_run(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        quarantine = tmp_path / "quarantine"

        done_file = repo / "DONE.json"
        done_file.write_text('{"ok": true}\n', encoding="utf-8")

        # Dry run must NOT claim clean=True while ephemeral artifact remains.
        dry = fph.sanitize_worktree_for_merge_closeout(repo, quarantine_root=quarantine, dry_run=True)
        assert dry.refused is False
        assert dry.clean is False
        assert done_file.exists()

        # Live run relocates DONE.json and leaves worktree clean.
        live_1 = fph.sanitize_worktree_for_merge_closeout(repo, quarantine_root=quarantine, dry_run=False)
        assert live_1.refused is False
        assert live_1.clean is True
        assert "DONE.json" in live_1.relocated_artifacts
        assert not done_file.exists()

        # Repeating live run is idempotent.
        live_2 = fph.sanitize_worktree_for_merge_closeout(repo, quarantine_root=quarantine, dry_run=False)
        assert live_2.refused is False
        assert live_2.clean is True
        assert live_2.relocated_artifacts == ()

        post = fph.verify_merge_closeout_post_commit(repo)
        assert post.ok is True
        assert post.clean_worktree is True

    def test_sanitize_worktree_refuses_tracked_and_non_ephemeral_dirty_files(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)

        (repo / "notes.txt").write_text("user work\n", encoding="utf-8")
        res_untracked = fph.sanitize_worktree_for_merge_closeout(repo)
        assert res_untracked.refused is True
        assert res_untracked.clean is False
        assert "notes.txt" in res_untracked.untracked_non_ephemeral

        (repo / "notes.txt").unlink()
        (repo / "README.md").write_text("modified\n", encoding="utf-8")
        res_tracked = fph.sanitize_worktree_for_merge_closeout(repo)
        assert res_tracked.refused is True
        assert res_tracked.clean is False
        assert "README.md" in res_tracked.tracked_dirty

        post = fph.verify_merge_closeout_post_commit(repo)
        assert post.ok is False
        assert post.clean_worktree is False

    def test_autopilot_heal_tick_reports_error_without_false_healthy_stamp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(fph, "heal_fleet_smartscripts", _boom)
        result = fph.run_autopilot_smartscript_heal_tick(tmp_path)
        assert result["ok"] is False
        assert "boom" in result["error"]
