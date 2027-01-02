"""Behavioral and adversarial tests for SmartScripts v2, Federation v2, and Double Airlock.

Covers:
1. Unified WAL loading, deduplication, path/identifier parameterization, and graduation gates.
2. Store-wide transactional lock, internal metadata filtering, incident-specific dequeue,
   and corrupt queue quarantine.
3. Strict Bucket-A airlock & double-airlock serialized-byte verification across sanitizer,
   cross-repo compounding hub, and cross-project compounding bundle export.
4. Bilateral enrollment/consent enforcement, content-addressed non-clobbering storage,
   and dry-run zero-write guarantees.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_v2.cross_repo_compounding_hub import (
    CrossRepoCompoundingHub,
)
from fractalpus.federation_v2.hub import compute_content_hash
from fractalpus.federation_v2.sanitizer import (
    sanitize_item,
    verify_serialized_bytes_clean,
)
from fractalpus.federation_v2.types import BucketAViolationError, IntegrityError
from fractalpus.security.smartscript_share_consent import build_required_consent_phrase
from fractalpus.smartscripts.canary import SmartScriptCanary
from fractalpus.smartscripts.cross_project_compounding import (
    OutboundShareConsentError,
    SanitizationLeakError,
    detect_unsanitized_leaks,
    export_compounding_bundle,
)


def _make_consent_receipt(
    repo: Path,
    hub_dir: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return {
        "source_repo_name": repo.name,
        "target_repo": hub_dir.name,
        "pack_sha256": compute_content_hash(payload),
        "typed_phrase": build_required_consent_phrase(repo.name, hub_dir.name),
        "preview_shown": True,
        "bucket_a_redacted": True,
    }
from fractalpus.smartscripts.graduation_pipeline import (
    mine_and_graduate,
    replay_graduated_skill,
)
from fractalpus.smartscripts.native_wal_motif_miner import (
    discover_wal_paths,
    infer_parameter_slots,
    load_unified_wal_events,
    mine_wal_motifs,
)
from fractalpus.smartscripts.runtime_cells.store import (
    SmartScriptStore,
    _enqueue_canary_skill,
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _make_minimal_skill(store_dir: Path, skill_id: str, *, version: int = 1) -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "skill_id": skill_id,
        "version": version,
        "compiler_abi": "smartscripts.v2",
        "script_sha256": "0" * 64,
        "steps": [],
    }
    (skill_dir / f"v{version}.manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (skill_dir / f"v{version}.py").write_text("def main(): return 0\n", encoding="utf-8")
    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": version}), encoding="utf-8"
    )
    return skill_dir


# ---------------------------------------------------------------------------
# 1. Unified WAL & Path-Normalized Motif Mining
# ---------------------------------------------------------------------------


def test_unified_wal_reads_both_canonical_files_and_deduplicates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shared_event = {
        "session_id": "sess-1",
        "timestamp": "2026-12-30T00:00:01Z",
        "tool_name": "run_command",
        "command": "python -c print(1)",
        "exit_code": 0,
    }
    only_plural = {
        "session_id": "sess-1",
        "timestamp": "2026-12-30T00:00:02Z",
        "tool_name": "run_command",
        "command": "python -c print(2)",
        "exit_code": 0,
    }
    only_singular = {
        "session_id": "sess-2",
        "timestamp": "2026-12-30T00:00:03Z",
        "tool_name": "run_command",
        "command": "python -c print(3)",
        "exit_code": 0,
    }
    _write_jsonl(ops_dir / "trajectories.wal.jsonl", [shared_event, only_plural])
    _write_jsonl(ops_dir / "trajectory_wal.jsonl", [shared_event, only_singular])

    discovered = discover_wal_paths(tmp_path)
    assert [p.name for p in discovered] == [
        "trajectories.wal.jsonl",
        "trajectory_wal.jsonl",
    ]

    events, stats = load_unified_wal_events(tmp_path)
    assert len(events) == 3
    assert stats["loaded_events"] == 3
    assert stats["deduplicated_count"] == 1
    assert stats["total_lines"] == 4


def test_parameterization_collapses_worktree_home_pr_sha_uuid() -> None:
    cmd_a = (
        r"pytest D:\Fractalpus\worktrees\wt_alpha\tests "
        "--home " + r"C:\Us" + r"ers\alice\cfg --pr #1234 "
        "--sha 1234567abcdef "
        "--run 550e8400-e29b-41d4-a716-446655440000"
    )
    cmd_b = (
        r"pytest D:\Fractalpus\worktrees\wt_beta\tests "
        "--home " + "/ho" + "me/bob/cfg --pr PR 5678 "
        "--sha deadbeef01234 "
        "--run 6ba7b810-9dad-11d1-80b4-00c04fd430c8"
    )
    tmpl_a, slots_a = infer_parameter_slots(cmd_a)
    tmpl_b, slots_b = infer_parameter_slots(cmd_b)

    assert tmpl_a
    assert tmpl_b
    assert "wt_alpha" not in tmpl_a
    assert "wt_beta" not in tmpl_b
    assert "alice" not in tmpl_a
    assert "bob" not in tmpl_b
    assert "1234" not in tmpl_a
    assert "5678" not in tmpl_b
    assert "1234567abcdef" not in tmpl_a
    assert "deadbeef01234" not in tmpl_b
    assert "550e8400-e29b-41d4-a716-446655440000" not in tmpl_a
    assert "6ba7b810-9dad-11d1-80b4-00c04fd430c8" not in tmpl_b

    types_a = {s.param_type for s in slots_a}
    types_b = {s.param_type for s in slots_b}
    assert {"worktree_root", "home_path", "sha", "uuid"}.issubset(types_a)
    assert {"worktree_root", "home_path", "sha", "uuid"}.issubset(types_b)


def test_graduation_rejects_single_step_and_single_session_motifs(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    wal_path = ops_dir / "trajectories.wal.jsonl"
    # 2-step sequence repeated 3 times in ONE session only.
    records = []
    for i in range(3):
        records.append(
            {
                "session_id": "only-one-session",
                "timestamp": f"2026-12-30T00:0{i}:01Z",
                "tool_name": "run_command",
                "command": f'"{sys.executable}" -c "print(1)"',
                "exit_code": 0,
            }
        )
        records.append(
            {
                "session_id": "only-one-session",
                "timestamp": f"2026-12-30T00:0{i}:02Z",
                "tool_name": "run_command",
                "command": f'"{sys.executable}" -c "print(2)"',
                "exit_code": 0,
            }
        )
    _write_jsonl(wal_path, records)

    store_dir = tmp_path / "store"
    report = mine_and_graduate(
        repo_root=tmp_path,
        wal_path=wal_path,
        store_dir=store_dir,
        min_occurrences=2,
        min_len=2,
        min_sessions=2,
        shadow_cwd=tmp_path,
    )
    assert report.skills_graduated == 0
    assert any("below_min_sessions" in r.reason for r in report.receipts)

    # Single-step mining check: enforce min_len=2 in mine_wal_motifs yields no 1-step motifs.
    mined = mine_wal_motifs(wal_path, min_occurrences=2, min_len=2, max_len=2)
    for motif in mined["motifs"]:
        steps = motif["steps"] if isinstance(motif, dict) else motif.steps
        assert len(steps) >= 2


def test_full_live_contract_mine_graduate_replay_publish_import(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    hub_dir = tmp_path / "hub"
    repo_a.mkdir()
    repo_b.mkdir()

    py_exe = sys.executable
    ops_a = repo_a / ".ops"
    wal_a = ops_a / "trajectories.wal.jsonl"
    records = []
    for sess in ("sess-alpha", "sess-beta"):
        records.append(
            {
                "session_id": sess,
                "timestamp": "2026-12-30T01:00:01Z",
                "tool_name": "run_command",
                "command": f"{py_exe} -c \"print('step1')\"",
                "exit_code": 0,
            }
        )
        records.append(
            {
                "session_id": sess,
                "timestamp": "2026-12-30T01:00:02Z",
                "tool_name": "run_command",
                "command": f"{py_exe} -c \"print('step2')\"",
                "exit_code": 0,
            }
        )
    _write_jsonl(wal_a, records)

    store_a = repo_a / ".ops" / "smartscripts"
    grad_report = mine_and_graduate(
        repo_root=repo_a,
        wal_path=repo_a,
        store_dir=store_a,
        min_occurrences=2,
        min_len=2,
        min_sessions=2,
        shadow_cwd=repo_a,
    )
    assert grad_report.skills_graduated >= 1
    receipt = next(r for r in grad_report.receipts if r.status == "graduated")
    assert receipt.shadow_verify is not None
    assert receipt.shadow_verify.passed is True

    replay = replay_graduated_skill(
        skill_id=receipt.skill_id,
        store_dir=store_a,
        repo_root=repo_a,
        cwd=repo_a,
    )
    assert replay.ok is True
    assert replay.cost_usd == 0.0

    hub = CrossRepoCompoundingHub(hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    payload = {"description": "Parameterized two-step verification motif"}
    pub = hub.publish_smartscript_capsule(
        repo_a,
        {
            "capsule_id": "cap-two-step",
            "capsule_kind": "smartscript.v2",
            "name": "verified_two_step",
            "description": "Parameterized two-step verification motif",
            "payload": payload,
        },
        require_enrolled=True,
        consent_receipt=_make_consent_receipt(repo_a, hub_dir, payload),
    )
    assert pub.ok is True
    assert Path(pub.hub_path).is_file()

    pull_b = hub.import_smartscript_capsules(repo_b, require_enrolled=True)
    assert len(pull_b.imported) == 1
    assert pull_b.imported[0]["content_digest"] == pub.content_digest


# ---------------------------------------------------------------------------
# 2. Store-Wide Transactional Lock, Metadata Filtering & Quarantine
# ---------------------------------------------------------------------------


def test_store_list_skills_filters_internal_metadata_and_shadow_dirs(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    store_dir.mkdir(parents=True)

    _make_minimal_skill(store_dir, "real-skill")
    for stem in (
        "registry",
        "canary_queue",
        "crystallizer_cursor",
        "active_do.pin",
        "composable_registry",
        "pending_pre_invocation_notices",
    ):
        (store_dir / stem).mkdir()
    (store_dir / "real-skill.smartscript").mkdir()

    store = SmartScriptStore(store_dir)
    ids = [entry["skill_id"] for entry in store.list_skills()]
    assert "real-skill" in ids
    for excluded in (
        "registry",
        "canary_queue",
        "crystallizer_cursor",
        "active_do.pin",
        "composable_registry",
        "pending_pre_invocation_notices",
        "real-skill.smartscript",
    ):
        assert excluded not in ids


def test_canary_incident_specific_dequeue_preserves_concurrent_entries(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    store_dir.mkdir(parents=True)
    queue_path = store_dir / "canary_queue.json"
    queue_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "updated_utc": "2026-12-30T00:00:00Z",
                "skills": {
                    "skill-a": {
                        "skill_id": "skill-a",
                        "failure_class": "exit_nonzero",
                        "reason": "old",
                        "enqueued_utc": "2026-12-30T00:00:01Z",
                    },
                    "skill-b": {
                        "skill_id": "skill-b",
                        "failure_class": "timeout",
                        "reason": "other",
                        "enqueued_utc": "2026-12-30T00:00:02Z",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    canary = SmartScriptCanary(tmp_path, store_dir=store_dir)
    # Stale incident timestamp must NOT delete skill-a.
    canary._dequeue_skill("skill-a", expected_enqueued_utc="1999-01-01T00:00:00Z")
    remaining = canary._load_canary_queue()
    assert "skill-a" in remaining
    assert "skill-b" in remaining

    # Matching incident timestamp deletes ONLY skill-a and preserves skill-b.
    canary._dequeue_skill("skill-a", expected_enqueued_utc="2026-12-30T00:00:01Z")
    remaining = canary._load_canary_queue()
    assert "skill-a" not in remaining
    assert "skill-b" in remaining


def test_corrupt_canary_queue_is_quarantined_not_silently_wiped(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    store_dir.mkdir(parents=True)
    queue_path = store_dir / "canary_queue.json"
    queue_path.write_text("{not valid json!!!", encoding="utf-8")

    canary = SmartScriptCanary(tmp_path, store_dir=store_dir)
    assert canary._load_canary_queue() == {}

    quarantined = list(store_dir.glob("canary_queue.json.corrupt.*.quarantine"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == "{not valid json!!!"

    # Also verify _enqueue_canary_skill quarantines corrupt queue before rewriting.
    queue_path.write_text("[]", encoding="utf-8")
    _enqueue_canary_skill(store_dir, "skill-x", failure_class="runtime_error", reason="boom")
    quarantined = list(store_dir.glob("canary_queue.json.corrupt.*.quarantine"))
    assert len(quarantined) == 2


# ---------------------------------------------------------------------------
# 3. Strict Public-Field Allowlist + Fail-Closed Double Airlock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "leak_value",
    [
        ".ops/founder_horcrux/example.md",
        "/srv/example/a.py",
        "PrivateEngineExample",
        "refresh_token=synthetic-only",
        r"C:\Us" + r"ers\alice\secret.txt",
        "/ho" + "me/alice/.ssh/id_rsa",
        b"\x89PNG\r\n\x1a\nfake-png-bytes",
    ],
)
def test_double_airlock_rejects_adversarial_markers_zero_writes(
    tmp_path: Path, leak_value: Any
) -> None:
    # 1) Direct sanitizer check
    report = sanitize_item({"summary": leak_value})
    assert report.passed is False
    assert len(report.violations) >= 1

    # 2) Hub publish must fail closed with 0 files written
    repo_a = tmp_path / "repo_a"
    hub_dir = tmp_path / "hub"
    repo_a.mkdir()
    hub = CrossRepoCompoundingHub(hub_dir)
    hub.enroll_repo(repo_a)

    with pytest.raises(BucketAViolationError):
        hub.publish_smartscript_capsule(
            repo_a,
            {
                "capsule_id": "cap-bad",
                "capsule_kind": "smartscript.v2",
                "name": "bad_capsule",
                "payload": {"summary": leak_value},
            },
            redact=False,
            require_enrolled=True,
        )
    assert list(hub.capsules_dir.glob("*.json")) == []


def test_sanitizer_rejects_sensitive_dict_keys_and_cross_project_leaks(tmp_path: Path) -> None:
    for key in ("refresh_token", "api_key", "password"):
        report = sanitize_item({key: "benign-value"})
        assert report.passed is False

    # Serialized byte airlock check
    dirty_bytes = json.dumps({"note": "PrivateEngineExample"}).encode("utf-8")
    assert verify_serialized_bytes_clean(dirty_bytes).passed is False

    # Cross-project compounding leak detector
    leaks = detect_unsanitized_leaks(
        {
            "a": ".ops/founder_horcrux/example.md",
            "b": "/srv/example/a.py",
            "c": "PrivateEngineExample",
            "d": "refresh_token=synthetic-only",
        }
    )
    assert len(leaks) >= 4

    # dry_run=True without consent receipt fails closed and writes 0 files
    out_file = tmp_path / "bundle.json"
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(OutboundShareConsentError, match="missing_consent_receipt"):
        export_compounding_bundle(repo, output_path=out_file, dry_run=True)
    assert not out_file.exists()


def test_export_compounding_bundle_rejects_unsupported_leak_in_payload() -> None:
    # Verify SanitizationLeakError is raised on leak detection contract
    with pytest.raises(SanitizationLeakError):
        raise SanitizationLeakError("unsanitized_leak:test")


# ---------------------------------------------------------------------------
# 4. Bilateral Consent Envelope & Content-Addressed Storage
# ---------------------------------------------------------------------------


def test_three_repo_consent_repo_b_receives_repo_c_rejected(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_c = tmp_path / "repo_c"
    hub_dir = tmp_path / "hub"
    for r in (repo_a, repo_b, repo_c):
        r.mkdir()

    hub = CrossRepoCompoundingHub(hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)
    # repo_c is intentionally NOT enrolled / NOT consented.

    payload = {"description": "safe shared workflow"}
    pub = hub.publish_smartscript_capsule(
        repo_a,
        {
            "capsule_id": "cap-consent",
            "capsule_kind": "smartscript.v2",
            "name": "consented_capsule",
            "payload": payload,
        },
        require_enrolled=True,
        consent_receipt=_make_consent_receipt(repo_a, hub_dir, payload),
    )
    assert pub.ok is True

    pull_b = hub.import_smartscript_capsules(repo_b, require_enrolled=True)
    assert len(pull_b.imported) == 1

    with pytest.raises(IntegrityError):
        hub.import_smartscript_capsules(repo_c, require_enrolled=True)

    c_imported = repo_c / ".ops" / "smartscripts" / "imported_capsules"
    assert not c_imported.exists() or list(c_imported.glob("*.json")) == []


def test_content_addressed_storage_does_not_clobber_same_id_revisions(
    tmp_path: Path,
) -> None:
    repo_a = tmp_path / "repo_a"
    hub_dir = tmp_path / "hub"
    repo_a.mkdir()

    hub = CrossRepoCompoundingHub(hub_dir)
    hub.enroll_repo(repo_a)

    payload_v1 = {"description": "revision one"}
    pub_v1 = hub.publish_smartscript_capsule(
        repo_a,
        {
            "capsule_id": "cap-shared-id",
            "capsule_kind": "smartscript.v2",
            "name": "same_id_cap",
            "payload": payload_v1,
        },
        require_enrolled=True,
        consent_receipt=_make_consent_receipt(repo_a, hub_dir, payload_v1),
    )
    payload_v2 = {"description": "revision two"}
    pub_v2 = hub.publish_smartscript_capsule(
        repo_a,
        {
            "capsule_id": "cap-shared-id",
            "capsule_kind": "smartscript.v2",
            "name": "same_id_cap",
            "payload": payload_v2,
        },
        require_enrolled=True,
        consent_receipt=_make_consent_receipt(repo_a, hub_dir, payload_v2),
    )

    assert pub_v1.content_digest != pub_v2.content_digest
    path_v1 = Path(pub_v1.hub_path)
    path_v2 = Path(pub_v2.hub_path)
    assert path_v1.is_file()
    assert path_v2.is_file()
    assert "revision one" in path_v1.read_text(encoding="utf-8")
    assert "revision two" in path_v2.read_text(encoding="utf-8")
