"""Behavioral E2E tests for signed zero-secret SmartScripts v2 federation sync."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.cross_project_compounding import (
    DEFAULT_STORE_RELPATH,
    REDACTED_SECRET_PLACEHOLDER,
    REPO_ROOT_PLACEHOLDER,
    SMARTSCRIPT_V2_SCHEMA,
    compute_sha256_digest,
)
from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    FEDERATION_META_KEY,
    SIGNATURE_ALG_HMAC_SHA256,
    FederationIntegrityError,
    FederationLeakError,
    export_federation_bundle,
    import_federation_bundle,
    main,
    sanitize_federation_pack,
    verify_federation_bundle,
)


def _write_pack(repo: Path, pack_id: str, payload: dict) -> Path:
    store = repo / DEFAULT_STORE_RELPATH
    store.mkdir(parents=True, exist_ok=True)
    path = store / f"{pack_id}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8", newline="\n")
    return path


def _make_pack(
    pack_id: str,
    *,
    version: str = "1.0.0",
    status: str = "graduated",
    extra: dict | None = None,
) -> dict:
    pack = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": version,
        "status": status,
        "command": ["python", "-m", "pytest"],
        "description": f"SmartScript pack {pack_id} v{version}",
    }
    if extra:
        pack.update(extra)
    return pack


def _fake_api_token() -> str:
    return "sk-" + "proj" + "A1B2C3D4E5F6G7H8I9J0"


def _fake_pem_block() -> str:
    header = "-----BEGIN " + "PRIVATE KEY-----"
    footer = "-----END " + "PRIVATE KEY-----"
    return f"{header}\nMIIEvgIBADANBgkqhkiG9w0BAQE\n{footer}"


def test_multipack_export_verify_import_roundtrip(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    bundle_path = tmp_path / "bundle.json"

    _write_pack(
        repo_a,
        "lint_check",
        _make_pack(
            "lint_check",
            version="1.2.0",
            extra={"target_file": f"{repo_a}/src/app.py"},
        ),
    )
    _write_pack(
        repo_a,
        "smoke_test",
        _make_pack(
            "smoke_test",
            version="2.0.0",
            extra={"target_win": str(repo_a).replace("/", "\\") + "\\tests\\smoke.py"},
        ),
    )
    _write_pack(
        repo_a,
        "draft_pack",
        _make_pack("draft_pack", version="0.1.0", status="draft"),
    )

    export_receipt = export_federation_bundle(
        repo_a,
        output_path=bundle_path,
        source_repo_id="org/repo-a",
        signing_key="test-hmac-secret-key",
        key_id="k-2026-q4",
    )
    assert export_receipt.ok is True
    assert export_receipt.schema_version == FEDERATION_BUNDLE_SCHEMA
    assert export_receipt.source_repo_id == "org/repo-a"
    assert export_receipt.signed is True
    assert export_receipt.signature_alg == SIGNATURE_ALG_HMAC_SHA256
    assert export_receipt.key_id == "k-2026-q4"
    assert export_receipt.exported_count == 2
    assert export_receipt.exported_pack_ids == ["lint_check", "smoke_test"]
    assert export_receipt.rejected_count == 0
    assert export_receipt.paths_normalized == 2
    assert bundle_path.is_file()

    # Bundle must store canonical POSIX <REPO_ROOT>/... placeholders, never raw repo_a path or backslashes.
    bundle_text = bundle_path.read_text(encoding="utf-8")
    assert REPO_ROOT_PLACEHOLDER in bundle_text
    assert str(repo_a) not in bundle_text
    assert str(repo_a).replace("\\", "/") not in bundle_text
    bundle_loaded = json.loads(bundle_text)
    packs_by_id = {entry["pack_id"]: entry["pack"] for entry in bundle_loaded["packs"]}
    assert packs_by_id["lint_check"]["target_file"] == f"{REPO_ROOT_PLACEHOLDER}/src/app.py"
    assert packs_by_id["smoke_test"]["target_win"] == f"{REPO_ROOT_PLACEHOLDER}/tests/smoke.py"
    assert "\\" not in packs_by_id["smoke_test"]["target_win"]

    verify_receipt = verify_federation_bundle(
        bundle_path,
        keyring={"k-2026-q4": "test-hmac-secret-key"},
    )
    assert verify_receipt.ok is True
    assert verify_receipt.verified_pack_ids == ["lint_check", "smoke_test"]
    assert verify_receipt.errors == []
    assert verify_receipt.leaks == []

    import_receipt = import_federation_bundle(
        bundle_path,
        repo_b,
        keyring={"k-2026-q4": "test-hmac-secret-key"},
    )
    assert import_receipt.verified is True
    assert import_receipt.ok is True
    assert import_receipt.imported_count == 2
    assert import_receipt.activated_count == 2
    assert import_receipt.conflicts == []

    lint_dest = repo_b / DEFAULT_STORE_RELPATH / "lint_check.json"
    smoke_dest = repo_b / DEFAULT_STORE_RELPATH / "smoke_test.json"
    assert lint_dest.is_file()
    assert smoke_dest.is_file()

    lint_loaded = json.loads(lint_dest.read_text(encoding="utf-8"))
    assert Path(lint_loaded["target_file"]).resolve() == (repo_b / "src" / "app.py").resolve()
    assert lint_loaded[FEDERATION_META_KEY]["federation_origin"] is True
    assert lint_loaded[FEDERATION_META_KEY]["source_repo_id"] == "org/repo-a"

    smoke_loaded = json.loads(smoke_dest.read_text(encoding="utf-8"))
    assert Path(smoke_loaded["target_win"]).resolve() == (repo_b / "tests" / "smoke.py").resolve()


def test_strict_zero_secret_rejects_leaks_and_sanitize_redacts(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    _write_pack(repo_a, "clean_pack", _make_pack("clean_pack"))
    _write_pack(
        repo_a,
        "token_leak",
        _make_pack("token_leak", extra={"note": f"auth header {_fake_api_token()}"}),
    )
    _write_pack(
        repo_a,
        "pem_leak",
        _make_pack("pem_leak", extra={"cert_note": _fake_pem_block()}),
    )
    _write_pack(
        repo_a,
        "win_user_path",
        _make_pack("win_user_path", extra={"src": "C:\\Us" + "ers\\alice\\secret\\notes.txt"}),
    )
    _write_pack(
        repo_a,
        "posix_home_path",
        _make_pack("posix_home_path", extra={"src": "/ho" + "me/bob/private/key.txt"}),
    )
    _write_pack(
        repo_a,
        "horcrux_leak",
        _make_pack("horcrux_leak", extra={"src": ".ops/founder_horcrux/shard.bin"}),
    )
    _write_pack(
        repo_a,
        "traversal_leak",
        _make_pack("traversal_leak", extra={"rel": "../../etc/passwd"}),
    )

    receipt = export_federation_bundle(
        repo_a,
        source_repo_id="org/repo-a",
        signing_key="k",
        strict_zero_secret=True,
    )
    assert receipt.exported_pack_ids == ["clean_pack"]
    rejected_ids = {item["pack_id"] for item in receipt.rejected_packs}
    assert rejected_ids == {
        "token_leak",
        "pem_leak",
        "win_user_path",
        "posix_home_path",
        "horcrux_leak",
        "traversal_leak",
    }

    # Explicit sanitize helper redacts secrets and normalizes repo-root paths.
    sanitized, counters = sanitize_federation_pack(
        _make_pack(
            "api_helper",
            extra={
                "api_key": _fake_api_token(),
                "path": f"{repo_a}/tools/run.py",
            },
        ),
        source_repo=repo_a,
    )
    assert sanitized["api_key"] == REDACTED_SECRET_PLACEHOLDER
    assert sanitized["path"] == f"{REPO_ROOT_PLACEHOLDER}/tools/run.py"
    assert counters["secrets_redacted"] >= 1
    assert counters["paths_normalized"] >= 1

    # sanitize_before_export still refuses unredactable horcrux vault paths.
    with pytest.raises(FederationLeakError):
        sanitize_federation_pack(
            _make_pack("bad", extra={"src": ".ops/founder_horcrux/secret.dat"}),
            source_repo=repo_a,
        )

    sanitized_export = export_federation_bundle(
        repo_a,
        pack_paths=[repo_a / DEFAULT_STORE_RELPATH / "token_leak.json"],
        source_repo_id="org/repo-a",
        signing_key="k",
        sanitize_before_export=True,
    )
    assert sanitized_export.exported_count == 1
    assert sanitized_export.secrets_redacted >= 1


def test_tamper_wrong_key_and_missing_signature_fail_closed_before_write(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_pack(repo_a, "alpha", _make_pack("alpha"))

    export_receipt = export_federation_bundle(
        repo_a,
        source_repo_id="org/repo-a",
        signing_key="real-key",
        key_id="primary",
    )
    valid_bundle = export_receipt.bundle

    # 1. Tampered pack payload
    tampered_pack = copy.deepcopy(valid_bundle)
    tampered_pack["packs"][0]["pack"]["description"] = "EVIL"
    res = import_federation_bundle(tampered_pack, repo_b, signing_key="real-key")
    assert res.verified is False
    assert res.activated_count == 0
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 2. Tampered bundle_sha256
    tampered_bundle_sha = copy.deepcopy(valid_bundle)
    tampered_bundle_sha["bundle_sha256"] = "0" * 64
    res = import_federation_bundle(tampered_bundle_sha, repo_b, signing_key="real-key")
    assert res.verified is False
    assert any("bundle_sha256_mismatch" in e for e in res.errors)
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 3. Tampered pack_sha256
    tampered_pack_sha = copy.deepcopy(valid_bundle)
    tampered_pack_sha["packs"][0]["pack_sha256"] = "f" * 64
    res = import_federation_bundle(tampered_pack_sha, repo_b, signing_key="real-key")
    assert res.verified is False
    assert any("pack_sha256_mismatch" in e for e in res.errors)
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 4. Wrong HMAC key
    res = import_federation_bundle(valid_bundle, repo_b, signing_key="wrong-key")
    assert res.verified is False
    assert any("signature_mismatch" in e for e in res.errors)
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 5. Missing signature under default fail-closed mode
    unsigned_bundle = copy.deepcopy(valid_bundle)
    unsigned_bundle.pop("signature", None)
    with pytest.raises(FederationIntegrityError, match="missing_required_signature"):
        import_federation_bundle(unsigned_bundle, repo_b, raise_on_error=True)
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 6. Path traversal in relative_path (with valid re-signed digest to test containment)
    escape_bundle = copy.deepcopy(valid_bundle)
    escape_bundle["packs"][0]["relative_path"] = "../escape.json"
    res = import_federation_bundle(escape_bundle, repo_b, signing_key="real-key")
    assert res.verified is False
    assert any("path_traversal" in e for e in res.errors)
    assert not (repo_b / DEFAULT_STORE_RELPATH).exists()

    # 7. Unsigned mode works when explicitly allowed, still catches SHA-256 tamper
    ok_unsigned = import_federation_bundle(unsigned_bundle, repo_b, require_signature=False)
    assert ok_unsigned.verified is True
    assert ok_unsigned.imported_count == 1

    bad_unsigned = copy.deepcopy(unsigned_bundle)
    bad_unsigned["packs"][0]["pack"]["description"] = "tampered"
    res_bad_unsigned = verify_federation_bundle(bad_unsigned, require_signature=False)
    assert res_bad_unsigned.ok is False


def test_dedup_upgrade_downgrade_and_local_override_preservation(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"

    _write_pack(repo_a, "fed_pack", _make_pack("fed_pack", version="1.0.0"))
    _write_pack(repo_a, "local_auth", _make_pack("local_auth", version="1.1.0"))
    _write_pack(repo_a, "flagged", _make_pack("flagged", version="2.0.0"))
    _write_pack(repo_a, "mod_later", _make_pack("mod_later", version="1.0.0"))

    # Pre-seed Repo B with a locally authored pack and a local_override=True pack.
    _write_pack(
        repo_b,
        "local_auth",
        _make_pack("local_auth", version="1.0.0", extra={"description": "local custom"}),
    )
    _write_pack(
        repo_b,
        "flagged",
        _make_pack(
            "flagged",
            version="1.0.0",
            extra={
                "local_override": True,
                FEDERATION_META_KEY: {
                    "federation_origin": True,
                    "pack_sha256": compute_sha256_digest(_make_pack("flagged", version="1.0.0")),
                },
            },
        ),
    )

    bundle_v1 = export_federation_bundle(
        repo_a,
        source_repo_id="org/repo-a",
        signing_key="sync-key",
    ).bundle

    first_import = import_federation_bundle(bundle_v1, repo_b, signing_key="sync-key")
    assert first_import.ok is True
    by_id = {e["pack_id"]: e["status"] for e in first_import.entries}
    assert by_id["fed_pack"] == "imported"
    assert by_id["mod_later"] == "imported"
    assert by_id["local_auth"] == "preserved_local_override"
    assert by_id["flagged"] == "preserved_local_override"
    assert len(first_import.conflicts) == 2

    # Idempotent re-import -> skipped_duplicate for unmodified federated packs.
    re_import = import_federation_bundle(bundle_v1, repo_b, signing_key="sync-key")
    by_id = {e["pack_id"]: e["status"] for e in re_import.entries}
    assert by_id["fed_pack"] == "skipped_duplicate"
    assert by_id["mod_later"] == "skipped_duplicate"

    # Locally modify mod_later in Repo B.
    mod_path = repo_b / DEFAULT_STORE_RELPATH / "mod_later.json"
    mod_data = json.loads(mod_path.read_text(encoding="utf-8"))
    mod_data["description"] = "edited locally in repo_b"
    mod_path.write_text(json.dumps(mod_data, indent=2), encoding="utf-8", newline="\n")

    # Upgrade fed_pack (1.0.0 -> 1.1.0) and mod_later (1.0.0 -> 2.0.0) in Repo A.
    _write_pack(repo_a, "fed_pack", _make_pack("fed_pack", version="1.1.0"))
    _write_pack(repo_a, "mod_later", _make_pack("mod_later", version="2.0.0"))
    bundle_v2 = export_federation_bundle(
        repo_a,
        source_repo_id="org/repo-a",
        signing_key="sync-key",
    ).bundle

    upgrade_import = import_federation_bundle(bundle_v2, repo_b, signing_key="sync-key")
    by_id = {e["pack_id"]: e["status"] for e in upgrade_import.entries}
    assert by_id["fed_pack"] == "upgraded"
    assert by_id["mod_later"] == "preserved_local_override"
    assert by_id["local_auth"] == "preserved_local_override"
    assert by_id["flagged"] == "preserved_local_override"

    # Re-import older v1 bundle -> fed_pack skipped_older_version.
    downgrade_import = import_federation_bundle(bundle_v1, repo_b, signing_key="sync-key")
    by_id = {e["pack_id"]: e["status"] for e in downgrade_import.entries}
    assert by_id["fed_pack"] == "skipped_older_version"

    # Explicit overwrite_local_overrides=True replaces protected local overrides.
    forced_import = import_federation_bundle(
        bundle_v2,
        repo_b,
        signing_key="sync-key",
        overwrite_local_overrides=True,
    )
    by_id = {e["pack_id"]: e["status"] for e in forced_import.entries}
    assert by_id["local_auth"] == "upgraded"
    assert by_id["mod_later"] == "upgraded"
    assert by_id["flagged"] == "upgraded"


def test_cli_export_verify_import(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    bundle_path = tmp_path / "cli_bundle.json"
    _write_pack(repo_a, "cli_pack", _make_pack("cli_pack", version="1.0.0"))

    rc = main(
        [
            "export",
            "--source-repo",
            str(repo_a),
            "--output",
            str(bundle_path),
            "--source-repo-id",
            "org/cli-source",
            "--signing-key",
            "cli-secret",
            "--key-id",
            "cli-k1",
        ]
    )
    assert rc == 0
    out_export = json.loads(capsys.readouterr().out)
    assert out_export["ok"] is True
    assert out_export["exported_count"] == 1
    assert out_export["signed"] is True

    rc = main(
        [
            "verify",
            "--bundle",
            str(bundle_path),
            "--signing-key",
            "cli-secret",
            "--key-id",
            "cli-k1",
        ]
    )
    assert rc == 0
    out_verify = json.loads(capsys.readouterr().out)
    assert out_verify["ok"] is True

    rc = main(
        [
            "verify",
            "--bundle",
            str(bundle_path),
            "--signing-key",
            "bad-secret",
            "--key-id",
            "cli-k1",
        ]
    )
    assert rc == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False

    rc = main(
        [
            "import",
            "--bundle",
            str(bundle_path),
            "--dest-repo",
            str(repo_b),
            "--signing-key",
            "cli-secret",
            "--key-id",
            "cli-k1",
        ]
    )
    assert rc == 0
    out_import = json.loads(capsys.readouterr().out)
    assert out_import["ok"] is True
    assert out_import["imported_count"] == 1
    assert (repo_b / DEFAULT_STORE_RELPATH / "cli_pack.json").is_file()
