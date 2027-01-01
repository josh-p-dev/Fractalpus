"""Behavioral & adversarial falsification tests for multi-workspace air-gap mirror receipt reconciler (FN-2 #8985)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.enterprise_cells.airgap_bundle_replayer import (
    compute_bundle_root_sha384,
    reconcile_workspace_replay_results,
    replay_airgap_release_bundle,
)
from fractalpus.enterprise_cells.mirror_receipt_reconciler import (
    WorkspaceMirrorReceipt,
    load_workspace_mirror_receipt,
    reconcile_airgap_mirror_receipts,
    write_workspace_mirror_receipt,
)

_ROOT_A = hashlib.sha384(b"canonical-airgap-root-a").hexdigest()
_ROOT_B = hashlib.sha384(b"drifted-airgap-root-b").hexdigest()
_UTF8_BOM = b"\xef\xbb\xbf"


def _make_receipt(
    workspace_id: str,
    root_sha384: str = _ROOT_A,
    sync_epoch: int = 7,
    bundle_id: str = "bundle-2027-01",
) -> WorkspaceMirrorReceipt:
    return WorkspaceMirrorReceipt(
        workspace_id=workspace_id,
        root_sha384=root_sha384,
        sync_epoch=sync_epoch,
        bundle_id=bundle_id,
        replayed_at_utc="2027-01-01T12:00:00+00:00",
    )


def _build_signed_bundle(bundle_dir: Path, files: dict[str, bytes], bundle_id: str = "bundle-e2e") -> str:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    file_digests: dict[str, str] = {}
    manifest_files: list[dict[str, str]] = []
    for rel_path, content in sorted(files.items()):
        target = bundle_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        digest = hashlib.sha384(content).hexdigest()
        file_digests[rel_path] = digest
        manifest_files.append({"path": rel_path, "sha384": digest})
    root_sha384 = compute_bundle_root_sha384(file_digests)
    manifest = {
        "bundle_id": bundle_id,
        "root_sha384": root_sha384,
        "pqc_envelope": {
            "algorithm": "ML-DSA-87",
            "hash_algorithm": "SHA-384",
            "signature": "c2lnbmF0dXJlLXRlc3Q=",
            "key_id": "fn2-test-key-1",
        },
        "files": manifest_files,
    }
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root_sha384


def test_aligned_workspaces_converge() -> None:
    receipts = [
        _make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=5),
        _make_receipt("ws-beta", root_sha384=f"sha384:{_ROOT_A.upper()}", sync_epoch=5),
    ]
    report = reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=("ws-alpha", "ws-beta"),
        expected_root_sha384=_ROOT_A,
        expected_epoch=5,
    )
    assert report.converged is True
    assert report.expected_root_sha384 == _ROOT_A
    assert report.expected_epoch == 5
    assert report.aligned_workspaces == ("ws-alpha", "ws-beta")
    assert report.drifted_workspaces == ()
    assert report.stale_workspaces == ()
    assert report.missing_workspaces == ()
    assert report.malformed_workspaces == ()
    assert report.conflicting_workspaces == ()
    assert report.remediation_actions == ()


def test_drifted_sha384_fails_closed() -> None:
    receipts = [
        _make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=5),
        _make_receipt("ws-beta", root_sha384=_ROOT_B, sync_epoch=5),
    ]
    report = reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=("ws-alpha", "ws-beta"),
        expected_root_sha384=_ROOT_A,
        expected_epoch=5,
    )
    assert report.converged is False
    assert report.drifted_workspaces == ("ws-beta",)
    assert any("ws-beta" in action and "drift" in action.lower() for action in report.remediation_actions)


def test_stale_epoch_fails_closed() -> None:
    receipts = [
        _make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=9),
        _make_receipt("ws-beta", root_sha384=_ROOT_A, sync_epoch=6),
    ]
    report = reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=("ws-alpha", "ws-beta"),
    )
    assert report.converged is False
    assert report.expected_epoch == 9
    assert report.stale_workspaces == ("ws-beta",)
    assert any(
        "ws-beta" in action and "6" in action and "9" in action
        for action in report.remediation_actions
    )


def test_missing_expected_workspace_fails_closed() -> None:
    receipts = [_make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=3)]
    report = reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=("ws-alpha", "ws-gamma"),
    )
    assert report.converged is False
    assert report.missing_workspaces == ("ws-gamma",)
    assert any("ws-gamma" in action for action in report.remediation_actions)


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        "not-a-digest",
        "a" * 64,
        "z" * 96,
        f"sha256:{'a' * 64}",
    ],
)
def test_malformed_sha384_fails_closed(bad_digest: str) -> None:
    receipts = [
        _make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=4),
        _make_receipt("ws-bad", root_sha384=bad_digest, sync_epoch=4),
    ]
    report = reconcile_airgap_mirror_receipts(receipts)
    assert report.converged is False
    assert "ws-bad" in report.malformed_workspaces
    assert any("ws-bad" in action for action in report.remediation_actions)


def test_duplicate_conflicting_workspace_entries_fail_closed() -> None:
    receipts = [
        _make_receipt("ws-alpha", root_sha384=_ROOT_A, sync_epoch=5),
        _make_receipt("ws-dup", root_sha384=_ROOT_A, sync_epoch=5),
        _make_receipt("ws-dup", root_sha384=_ROOT_B, sync_epoch=5),
    ]
    report = reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=("ws-alpha", "ws-dup"),
    )
    assert report.converged is False
    assert report.conflicting_workspaces == ("ws-dup",)
    assert any("ws-dup" in action for action in report.remediation_actions)


def test_empty_input_fails_closed() -> None:
    report = reconcile_airgap_mirror_receipts([])
    assert report.converged is False
    assert report.aligned_workspaces == ()
    assert report.remediation_actions


def test_end_to_end_replay_and_reconcile_utf8_no_bom(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    expected_root = _build_signed_bundle(
        bundle_dir,
        {
            "pkg/artifact.bin": b"airgap-payload-v1",
            "pkg/config.json": b'{"mode":"airgap"}',
        },
        bundle_id="release-2027-01-01",
    )
    res_ws1 = replay_airgap_release_bundle(
        bundle_dir,
        tmp_path / "ws1",
        receipt_path=tmp_path / "receipts" / "ws1.json",
    )
    res_ws2 = replay_airgap_release_bundle(
        bundle_dir,
        tmp_path / "ws2",
        receipt_path=tmp_path / "receipts" / "ws2.json",
    )
    report_path = tmp_path / "reports" / "reconcile.json"
    report = reconcile_workspace_replay_results(
        {"ws-1": res_ws1, "ws-2": res_ws2},
        sync_epochs={"ws-1": 12, "ws-2": 12},
        expected_workspaces=("ws-1", "ws-2"),
        expected_root_sha384=expected_root,
        expected_epoch=12,
        report_path=report_path,
    )
    assert report.converged is True
    assert report.aligned_workspaces == ("ws-1", "ws-2")
    assert report.expected_root_sha384 == expected_root
    assert report.receipt_path == report_path
    raw = report_path.read_bytes()
    assert not raw.startswith(_UTF8_BOM)
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded["converged"] is True
    assert decoded["expected_root_sha384"] == expected_root


def test_atomic_workspace_mirror_receipt_persistence_utf8_no_bom(tmp_path: Path) -> None:
    receipt = _make_receipt("ws-persist", root_sha384=_ROOT_A, sync_epoch=42, bundle_id="b-42")
    receipt_path = tmp_path / "nested" / "ws-persist.receipt.json"
    out = write_workspace_mirror_receipt(receipt_path, receipt)
    assert out == receipt_path
    raw = receipt_path.read_bytes()
    assert not raw.startswith(_UTF8_BOM)
    loaded = load_workspace_mirror_receipt(receipt_path)
    assert loaded == receipt
