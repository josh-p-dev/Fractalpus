"""Behavioral tests for cartridge verifier and clean-room compatibility checks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.cartridges.__main__ import main as cartridges_main
from fractalpus.cartridges.cartridge_verifier import (
    CleanRoomCompatibilityReceipt,
    check_cross_harness_compatibility,
    check_dual_surface_compliance,
    check_portable_hygiene,
    run_clean_room_compatibility_check,
    verify_cartridge_manifest,
)
from fractalpus.cartridges.portable_packager import (
    export_portable_cartridge,
    import_portable_cartridge,
)
from fractalpus.cartridges.verifier import verify_cartridge
from fractalpus.topology_ledger import canonical_json_sha256


def _fake_secret_token() -> str:
    return "s" + "k" + "-" + "proj-" + ("AbCdEf1234567890" * 2)


def _fake_win_path() -> str:
    return "C" + ":" + "\\Us" + "ers\\dev\\repo"


def _fake_posix_path() -> str:
    return "/" + "ho" + "me/dev/repo"


def _fake_ops_capture() -> str:
    return ".ops" + "/captures/demo.png"


def _fake_desktop_capture() -> str:
    return "c" + "u" + "l" + "-capture.png"


def _fake_win_traversal() -> str:
    return "C" + ":" + "\\Windows\\win.ini"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _codes(violations: list[dict[str, str]] | tuple[dict[str, str], ...]) -> set[str]:
    return {str(item.get("code", "")) for item in violations}


def _write_lf_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    path.write_bytes(text.encode("utf-8"))
    return path


def _make_cartridge_v1(
    *,
    name: str = "portable-smoke",
    notes: str = "Clean bundle using [ship](slashCommand;ship) and ambitionmaxx.",
) -> dict[str, Any]:
    unsigned: dict[str, Any] = {
        "schema_version": "1.0",
        "cartridge_id": "cart-portable-smoke",
        "name": name,
        "version": "1.0.0",
        "created_utc": "2026-01-01T00:00:00Z",
        "source_stack": ["python"],
        "domain_tags": ["portable", "clean-room"],
        "overlays": [{"id": "ov-1", "summary": notes}],
        "squads": [{"id": "sq-1", "role": "verifier"}],
        "smartscripts": [],
        "invariant_probes": [],
        "privacy_scrub_report": {
            "redactions_count": 0,
            "categories": {},
            "removed_keys": [],
            "rules_applied": [],
        },
        "provenance": {"source": "synthetic-test"},
    }
    signed = dict(unsigned)
    signed["bundle_sha256"] = canonical_json_sha256(unsigned)
    return signed


def _make_portable_dir_bundle(
    base_dir: Path,
    *,
    artifact_name: str = "docs/guide.md",
    artifact_bytes: bytes = b"# Guide\nUse [ambitionmaxx](slashCommand;ambitionmaxx) cleanly.\n",
    override_file_sha256: str | None = None,
) -> Path:
    bundle_dir = base_dir / "portable_bundle"
    artifact_path = bundle_dir / artifact_name
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(artifact_bytes)

    digest = override_file_sha256 if override_file_sha256 is not None else _sha256_bytes(artifact_bytes)
    unsigned: dict[str, Any] = {
        "schema_version": "portable_project_cartridge.v1",
        "name": "portable-dir-smoke",
        "version": "1.0.0",
        "created_utc": "2026-01-01T00:00:00Z",
        "files": [
            {
                "path": artifact_name,
                "sha256": digest,
            }
        ],
    }
    signed = dict(unsigned)
    signed["manifest_sha256"] = canonical_json_sha256(unsigned)
    _write_lf_json(bundle_dir / "cartridge.json", signed)
    return bundle_dir


def test_valid_cartridge_v1_clean_room_greenfield_and_brownfield(tmp_path: Path) -> None:
    bundle_path = _write_lf_json(tmp_path / "valid.fractalpus-cartridge.json", _make_cartridge_v1())

    receipt = run_clean_room_compatibility_check(
        bundle_path,
        check_greenfield=True,
        check_brownfield=True,
    )

    assert isinstance(receipt, CleanRoomCompatibilityReceipt)
    assert receipt.schema_version == "CleanRoomCompatibilityReceiptV1"
    assert receipt.ok is True
    assert receipt.honesty_level == "clean_room_dry_run_verified"
    assert receipt.greenfield_ok is True
    assert receipt.brownfield_ok is True
    assert receipt.git_status_unmutated is True
    assert receipt.non_interactive_ok is True
    assert receipt.dual_surface_ok is True
    assert receipt.hygiene_ok is True
    assert receipt.violations == ()

    as_dict = receipt.to_dict()
    assert isinstance(as_dict["violations"], list)
    assert json.loads(json.dumps(as_dict))["ok"] is True


def test_valid_portable_dir_bundle_clean_room_greenfield_and_brownfield(tmp_path: Path) -> None:
    bundle_dir = _make_portable_dir_bundle(tmp_path)

    receipt = run_clean_room_compatibility_check(
        bundle_dir,
        check_greenfield=True,
        check_brownfield=True,
    )

    assert receipt.schema_version == "CleanRoomCompatibilityReceiptV1"
    assert receipt.ok is True
    assert receipt.honesty_level == "clean_room_dry_run_verified"
    assert receipt.greenfield_ok is True
    assert receipt.brownfield_ok is True
    assert receipt.git_status_unmutated is True
    assert receipt.non_interactive_ok is True
    assert receipt.dual_surface_ok is True
    assert receipt.hygiene_ok is True
    assert receipt.violations == ()


def test_live_seam_verify_cartridge_and_cli_main(tmp_path: Path, capsys: Any) -> None:
    clean_path = _write_lf_json(tmp_path / "clean.fractalpus-cartridge.json", _make_cartridge_v1())
    tainted_payload = _make_cartridge_v1(notes=f"Leak token {_fake_secret_token()} and bare /ship here.")
    tainted_path = _write_lf_json(tmp_path / "tainted.fractalpus-cartridge.json", tainted_payload)

    clean_res = verify_cartridge(clean_path, clean_room=True)
    assert clean_res.ok is True
    assert clean_res.violations == ()

    tainted_res = verify_cartridge(tainted_path, clean_room=True)
    assert tainted_res.ok is False
    assert len(tainted_res.violations) > 0

    rc_clean = cartridges_main(["verify", str(clean_path), "--json"])
    clean_out = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert clean_out["ok"] is True

    rc_tainted = cartridges_main(["verify", str(tainted_path), "--json"])
    tainted_out = json.loads(capsys.readouterr().out)
    assert rc_tainted != 0
    assert tainted_out["ok"] is False
    assert len(tainted_out["violations"]) > 0


def test_tampered_bundle_sha256_fails_closed(tmp_path: Path) -> None:
    payload = _make_cartridge_v1()
    payload["bundle_sha256"] = "0" * 64
    bundle_path = _write_lf_json(tmp_path / "tampered.fractalpus-cartridge.json", payload)

    manifest_violations = verify_cartridge_manifest(bundle_path)
    assert "bundle_sha256_mismatch" in _codes(manifest_violations)

    receipt = run_clean_room_compatibility_check(bundle_path)
    assert receipt.ok is False
    assert receipt.honesty_level == "failed"
    assert "bundle_sha256_mismatch" in _codes(receipt.violations)


def test_tampered_portable_file_sha256_fails_closed(tmp_path: Path) -> None:
    bundle_dir = _make_portable_dir_bundle(tmp_path, override_file_sha256="f" * 64)

    violations = verify_cartridge_manifest(bundle_dir)
    assert "file_sha256_mismatch" in _codes(violations)


def test_portable_hygiene_catches_secret_dotenv_and_captures() -> None:
    secret_payload = {"notes": f"leaked {_fake_secret_token()}"}
    secret_violations = check_portable_hygiene(secret_payload)
    assert len(secret_violations) > 0

    dotenv_bad = {"files": [{"path": ".env", "sha256": "a" * 64}]}
    assert "dotenv_artifact_leak" in _codes(check_portable_hygiene(dotenv_bad))

    dotenv_ok = {"files": [{"path": ".env.example", "sha256": "a" * 64}]}
    assert "dotenv_artifact_leak" not in _codes(check_portable_hygiene(dotenv_ok))

    ops_capture_bad = {"notes": f"attached {_fake_ops_capture()}"}
    assert "private_capture_leak" in _codes(check_portable_hygiene(ops_capture_bad))

    desktop_capture_bad = {"notes": f"attached {_fake_desktop_capture()}"}
    assert "private_capture_leak" in _codes(check_portable_hygiene(desktop_capture_bad))


def test_portable_hygiene_catches_machine_local_paths() -> None:
    win_violations = check_portable_hygiene({"notes": f"repo at {_fake_win_path()}"})
    assert "machine_local_path_leak" in _codes(win_violations)

    posix_violations = check_portable_hygiene({"notes": f"repo at {_fake_posix_path()}"})
    assert "machine_local_path_leak" in _codes(posix_violations)


def test_dual_surface_and_maxx_naming_law() -> None:
    malformed_colon = check_dual_surface_compliance("Run [ship](slashCommand:ship) now.")
    assert "malformed_dual_surface_link" in _codes(malformed_colon)

    malformed_mismatch = check_dual_surface_compliance("Run [ship](slashCommand;status) now.")
    assert "malformed_dual_surface_link" in _codes(malformed_mismatch)

    bare_ambition = check_dual_surface_compliance("Try /ambitionmaxx today.")
    assert "bare_slash_command" in _codes(bare_ambition)

    bare_ship = check_dual_surface_compliance("Then invoke /ship to finish.")
    assert "bare_slash_command" in _codes(bare_ship)

    valid_prose = (
        "Use [ambitionmaxx](slashCommand;ambitionmaxx), check /usr/bin/status, "
        "and keep examples fenced:\n```\n/ship\n```\n"
    )
    assert check_dual_surface_compliance(valid_prose) == []

    for bad_name in ("ambition-max", "ambition-maxx", "ambitionmax"):
        violations = check_dual_surface_compliance(f"Enable {bad_name} mode.")
        assert "maxx_naming_violation" in _codes(violations)

    assert check_dual_surface_compliance("Enable ambitionmaxx mode.") == []


def test_path_traversal_fails_closed() -> None:
    for bad_rel in ("../escape.txt", "/etc/passwd", _fake_win_traversal()):
        payload = {
            "schema_version": "portable_project_cartridge.v1",
            "files": [{"path": bad_rel, "sha256": "a" * 64}],
        }
        violations = verify_cartridge_manifest(payload)
        assert "path_traversal" in _codes(violations)


def test_cross_harness_bom_crlf_and_backslash_separator(tmp_path: Path) -> None:
    payload = _make_cartridge_v1()
    raw_json = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True)
    bom_crlf_bytes = b"\xef\xbb\xbf" + raw_json.replace("\n", "\r\n").encode("utf-8") + b"\r\n"
    bom_path = tmp_path / "bom_crlf.fractalpus-cartridge.json"
    bom_path.write_bytes(bom_crlf_bytes)

    file_codes = _codes(check_cross_harness_compatibility(bom_path))
    assert "utf8_bom_detected" in file_codes
    assert "crlf_line_ending" in file_codes

    backslash_payload = {
        "schema_version": "portable_project_cartridge.v1",
        "files": [{"path": "docs\\guide.md", "sha256": "a" * 64}],
    }
    sep_codes = _codes(check_cross_harness_compatibility(backslash_payload))
    assert "non_portable_path_separator" in sep_codes


def _make_pc2_source_repo(base_dir: Path) -> Path:
    src = base_dir / "pc2_source"
    src.mkdir(parents=True, exist_ok=True)
    _write_lf_json(
        src / "fractalpus.config.json",
        {
            "project": "pc2-e2e-smoke",
            "command": "echo /ship",
            "notes": "Configured with [ship](slashCommand;ship) and ambitionmaxx.",
        },
    )
    (src / "AGENTS.md").write_text(
        "# Agent Contract\nUse [ship](slashCommand;ship) with ambitionmaxx.\n",
        encoding="utf-8",
        newline="\n",
    )
    role_file = src / "pcp" / "roles" / "verifier.md"
    role_file.parent.mkdir(parents=True, exist_ok=True)
    role_file.write_text(
        "# Verifier Role\nAudit bundles cleanly without bare commands.\n",
        encoding="utf-8",
        newline="\n",
    )
    # Blocked dotenv file to verify scrub_report.blocked_files does not trigger false positives.
    (src / ".env").write_text("DUMMY_KEY=placeholder\n", encoding="utf-8", newline="\n")
    return src


def test_pc2_exported_json_bundle_clean_room_and_import_e2e(tmp_path: Path) -> None:
    src = _make_pc2_source_repo(tmp_path)
    out_bundle = tmp_path / "exported_pc2.json"

    export_receipt = export_portable_cartridge(
        src,
        out_bundle,
        name="pc2-e2e-smoke",
        version="1.2.3",
        include_globs=[
            "fractalpus.config.json",
            "AGENTS.md",
            "pcp/roles/*.md",
            ".env",
        ],
    )
    assert export_receipt.ok is True
    assert ".env" in export_receipt.files_blocked

    assert verify_cartridge_manifest(out_bundle) == []

    receipt = run_clean_room_compatibility_check(
        out_bundle,
        check_greenfield=True,
        check_brownfield=True,
    )
    assert receipt.ok is True
    assert receipt.honesty_level == "clean_room_dry_run_verified"
    assert receipt.greenfield_ok is True
    assert receipt.brownfield_ok is True
    assert receipt.git_status_unmutated is True
    assert receipt.non_interactive_ok is True
    assert receipt.dual_surface_ok is True
    assert receipt.hygiene_ok is True
    assert receipt.bundle_sha256 == export_receipt.bundle_sha256
    assert receipt.violations == ()

    target_repo = tmp_path / "pc2_import_target"
    target_repo.mkdir(parents=True, exist_ok=True)
    import_receipt = import_portable_cartridge(out_bundle, target_repo)
    assert import_receipt.ok is True
    assert (target_repo / "AGENTS.md").is_file()


def test_pc2_exported_dir_bundle_clean_room_e2e(tmp_path: Path) -> None:
    src = _make_pc2_source_repo(tmp_path)
    out_dir = tmp_path / "exported_pc2_dir"

    export_receipt = export_portable_cartridge(
        src,
        out_dir,
        name="pc2-dir-smoke",
        version="1.0.0",
        include_globs=[
            "fractalpus.config.json",
            "AGENTS.md",
            "pcp/roles/*.md",
            ".env",
        ],
    )
    assert export_receipt.ok is True
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "files").is_dir()

    assert verify_cartridge_manifest(out_dir) == []
    receipt = run_clean_room_compatibility_check(
        out_dir,
        check_greenfield=True,
        check_brownfield=True,
    )
    assert receipt.ok is True
    assert receipt.bundle_sha256 == export_receipt.bundle_sha256
    assert receipt.hygiene_ok is True
    assert receipt.dual_surface_ok is True


def test_pc2_tampered_exported_bundle_fails_closed(tmp_path: Path) -> None:
    src = _make_pc2_source_repo(tmp_path)
    clean_bundle = tmp_path / "clean_pc2.json"
    export_portable_cartridge(
        src,
        clean_bundle,
        name="pc2-tamper",
        version="1.0.0",
        include_globs=["fractalpus.config.json", "AGENTS.md", "pcp/roles/*.md"],
    )
    base_doc = json.loads(clean_bundle.read_text(encoding="utf-8"))

    # 1. Tampered file_contents
    tampered_content = json.loads(json.dumps(base_doc))
    tampered_content["file_contents"]["AGENTS.md"] += "\nTAMPERED\n"
    p_content = _write_lf_json(tmp_path / "tampered_content.json", tampered_content)
    codes_content = _codes(verify_cartridge_manifest(p_content))
    assert "file_sha256_mismatch" in codes_content
    assert "bundle_sha256_mismatch" in codes_content
    assert run_clean_room_compatibility_check(p_content).ok is False

    # 2. Tampered manifest_sha256
    tampered_manifest_sha = json.loads(json.dumps(base_doc))
    tampered_manifest_sha["manifest"]["manifest_sha256"] = "0" * 64
    p_msha = _write_lf_json(tmp_path / "tampered_msha.json", tampered_manifest_sha)
    assert "manifest_sha256_mismatch" in _codes(verify_cartridge_manifest(p_msha))
    assert run_clean_room_compatibility_check(p_msha).ok is False

    # 3. Tampered bundle_sha256
    tampered_bundle_sha = json.loads(json.dumps(base_doc))
    tampered_bundle_sha["manifest"]["bundle_sha256"] = "f" * 64
    p_bsha = _write_lf_json(tmp_path / "tampered_bsha.json", tampered_bundle_sha)
    assert "bundle_sha256_mismatch" in _codes(verify_cartridge_manifest(p_bsha))
    assert run_clean_room_compatibility_check(p_bsha).ok is False

    # 4. Missing manifested file from file_contents
    missing_file = json.loads(json.dumps(base_doc))
    missing_file["file_contents"].pop("AGENTS.md")
    p_missing = _write_lf_json(tmp_path / "missing_file.json", missing_file)
    assert "artifact_missing" in _codes(verify_cartridge_manifest(p_missing))
    assert run_clean_room_compatibility_check(p_missing).ok is False

    # 5. Extra unmanifested file in file_contents
    extra_file = json.loads(json.dumps(base_doc))
    extra_file["file_contents"]["EXTRA.md"] = "# Unmanifested\n"
    p_extra = _write_lf_json(tmp_path / "extra_file.json", extra_file)
    assert "unmanifested_file" in _codes(verify_cartridge_manifest(p_extra))
    assert run_clean_room_compatibility_check(p_extra).ok is False
