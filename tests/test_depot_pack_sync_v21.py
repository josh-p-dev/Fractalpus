"""End-to-end behavioral tests for smartscript.v2.1 multi-repo pack-sync."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.depot import (
    PROVENANCE_FILENAME,
    SCHEMA_VERSION_V21,
    DepotStore,
    PackSecretLeakError,
    PackTamperError,
    PackValidationError,
    compute_pack_v21_sha256,
    normalize_repo_relative_posix_path,
    resolve_enrolled_repos,
    validate_and_normalize_pack_v21,
    verify_installed_pack_v21,
)


def _sample_pack(
    *,
    pack_id: str = "core/ci-unblock",
    version: str = "0.5.0",
    files: dict[str, str] | None = None,
    schema_version: str = SCHEMA_VERSION_V21,
) -> dict[str, object]:
    payload_files = files or {
        "scripts\\run.py": "print('ok')\r\n",
        "./meta/info.json": '{"name": "ci-unblock"}\n',
    }
    return {
        "schema_version": schema_version,
        "pack_id": pack_id,
        "version": version,
        "metadata": {"maintainer": "depot-team"},
        "files": payload_files,
    }


def test_validate_and_normalize_repo_relative_posix_paths() -> None:
    pack = _sample_pack()
    normalized = validate_and_normalize_pack_v21(pack)

    assert normalized.schema_version == SCHEMA_VERSION_V21
    assert sorted(normalized.files) == ["meta/info.json", "scripts/run.py"]
    assert "\r" not in normalized.files["scripts/run.py"]
    assert len(normalized.sha256) == 64

    expected_sha = compute_pack_v21_sha256(
        schema_version=SCHEMA_VERSION_V21,
        pack_id=normalized.pack_id,
        version=normalized.version,
        files=normalized.files,
        metadata=normalized.metadata,
    )
    assert normalized.sha256 == expected_sha


@pytest.mark.parametrize(
    "bad_path",
    [
        "../escape.py",
        "scripts/../../outside.py",
        "/etc/passwd",
        "\\windows\\system32\\cmd.exe",
        "C" + ":\\temp\\evil.py",
        "D" + ":/work/evil.py",
        "",
        ".",
    ],
)
def test_rejects_path_traversal_and_absolute_paths(bad_path: str) -> None:
    with pytest.raises(PackValidationError):
        normalize_repo_relative_posix_path(bad_path)

    bad_pack = _sample_pack(files={bad_path: "echo hi\n"})
    with pytest.raises(PackValidationError):
        validate_and_normalize_pack_v21(bad_pack)


def test_rejects_unsupported_schema_version() -> None:
    bad_pack = _sample_pack(schema_version="smartscript.v1.0")
    with pytest.raises(PackValidationError):
        validate_and_normalize_pack_v21(bad_pack)


def test_fail_closed_secret_and_host_path_rejection() -> None:
    synthetic_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    synthetic_api = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWx"
    synthetic_win_path = "C" + ":\\" + "Users" + "\\" + "alice" + "\\secret.txt"
    synthetic_mac_path = "/" + "Users" + "/" + "alice" + "/.ssh/id_rsa"
    synthetic_linux_path = "/" + "home" + "/" + "alice" + "/.env"

    for payload in (
        f"TOKEN={synthetic_gh}\n",
        f"KEY={synthetic_api}\n",
        f"PATH={synthetic_win_path}\n",
        f"PATH={synthetic_mac_path}\n",
        f"PATH={synthetic_linux_path}\n",
    ):
        pack = _sample_pack(files={"scripts/check.sh": payload})
        with pytest.raises(PackSecretLeakError):
            validate_and_normalize_pack_v21(pack)


def test_fail_closed_sha256_tamper_rejection(tmp_path: Path) -> None:
    pack = _sample_pack()
    normalized = validate_and_normalize_pack_v21(pack)

    tampered_pack = dict(pack)
    tampered_pack["sha256"] = "0" * 64
    with pytest.raises(PackTamperError):
        validate_and_normalize_pack_v21(tampered_pack)

    repo = tmp_path / "repo-tamper"
    repo.mkdir()
    store = DepotStore(root=tmp_path / "depot-root")
    first = store.sync_v21_packs([pack], [repo])
    assert first.synced == 1
    assert first.rejected == 0

    target_dir = Path(first.receipts[0].target_dir)
    verified = verify_installed_pack_v21(target_dir)
    assert verified.sha256 == normalized.sha256

    # Mutate an installed file on disk and verify fail-closed tamper rejection.
    script_file = target_dir / "scripts" / "run.py"
    script_file.write_text("print('tampered')\n", encoding="utf-8")

    with pytest.raises(PackTamperError):
        verify_installed_pack_v21(target_dir)

    second = store.sync_v21_packs([pack], [repo], fail_fast=False)
    assert second.rejected == 1
    assert second.receipts[0].status == "rejected"
    assert "tampered_target" in second.receipts[0].reason

    with pytest.raises(PackTamperError):
        store.sync_v21_packs([pack], [repo], fail_fast=True)


def test_deterministic_multi_repo_delta_sync_via_depot_store_and_hub_state(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_disabled = tmp_path / "repo-disabled"
    for r in (repo_a, repo_b, repo_disabled):
        r.mkdir()

    hub_state_path = tmp_path / "autopilot_hub.json"
    hub_state = {
        "repos": [
            {"path": str(repo_a), "enabled": True},
            {"path": str(repo_b), "enabled": True},
            {"path": str(repo_disabled), "enabled": False},
        ]
    }
    hub_state_path.write_text(json.dumps(hub_state), encoding="utf-8")

    enrolled = resolve_enrolled_repos(hub_state_path=hub_state_path)
    assert enrolled == [repo_a.resolve(), repo_b.resolve()]

    store = DepotStore(root=tmp_path / "depot-store")
    pack_v1 = _sample_pack(version="0.5.0")

    # First run: syncs to both enabled repos.
    report_1 = store.sync_v21_packs([pack_v1], hub_state_path=hub_state_path)
    assert report_1.total_repos == 2
    assert report_1.total_packs == 1
    assert report_1.synced == 2
    assert report_1.skipped_unchanged == 0
    assert report_1.rejected == 0

    for receipt in report_1.receipts:
        assert receipt.status == "synced"
        prov_file = Path(receipt.target_dir) / PROVENANCE_FILENAME
        assert prov_file.is_file()
        assert verify_installed_pack_v21(receipt.target_dir).sha256 == receipt.sha256

    # Second run with identical pack: deterministically skips unchanged SHA-matched packs.
    report_2 = store.sync_v21_packs([pack_v1], hub_state_path=hub_state_path)
    assert report_2.synced == 0
    assert report_2.skipped_unchanged == 2
    assert report_2.rejected == 0
    assert all(r.status == "skipped_unchanged" for r in report_2.receipts)

    # Third run with updated pack: applies delta sync cleanly.
    pack_v2 = _sample_pack(
        version="0.5.1",
        files={
            "scripts/run.py": "print('v2')\n",
            "meta/info.json": '{"name": "ci-unblock", "v": 2}\n',
        },
    )
    report_3 = store.sync_v21_packs([pack_v2], hub_state_path=hub_state_path)
    assert report_3.synced == 2
    assert report_3.skipped_unchanged == 0
    assert report_3.rejected == 0
    for receipt in report_3.receipts:
        verified = verify_installed_pack_v21(receipt.target_dir)
        assert verified.version == "0.5.1"
        assert verified.sha256 == receipt.sha256
