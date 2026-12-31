"""End-to-end behavioral tests for portable project cartridge packager and live seams."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cartridges.__main__ import main as cartridges_main
from fractalpus.cartridges.packager import export_cartridge
from fractalpus.cartridges.portable_packager import (
    PORTABLE_CARTRIDGE_SCHEMA_VERSION,
    build_portable_hygiene_summary,
    detect_portable_hygiene_violations,
    export_portable_cartridge,
    import_portable_cartridge,
    is_forbidden_portable_path,
    validate_portable_rel_path,
)
from fractalpus.topology_ledger import canonical_json_sha256


def _synthetic_dotenv_name() -> str:
    return "." + "env"


def _synthetic_ops_capture_rel() -> str:
    return "." + "ops" + "/" + "captures" + "/" + "shot.png"


def _synthetic_legacy_capture_name() -> str:
    return "demo." + "c" + "u" + "l" + "-capture.png"


def _synthetic_secret_key() -> str:
    return "api" + "_" + "key"


def _synthetic_secret_token() -> str:
    return "s" + "k" + "-" + "proj-" + ("A" * 24)


def _synthetic_win_home_path() -> str:
    return "C" + ":" + "\\" + "Users" + "\\" + "demo_person" + "\\" + "notes.txt"


def _synthetic_unix_home_path() -> str:
    return "/" + "home" + "/" + "demo_person" + "/" + "workspace"


def _synthetic_email() -> str:
    return "person" + "@" + "example.org"


def _create_clean_source_repo(root: Path) -> dict[str, str]:
    files = {
        "fractalpus.config.json": (
            json.dumps(
                {
                    "project": "demo-portable",
                    "version": "1.0.0",
                    "tiers": {"worker": "default"},
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ),
        "AGENTS.md": "# Demo Agent Rules\n\nFollow portable cartridge invariants.\n",
        "smartscripts/packs/demo/demo.smartscript.json": (
            json.dumps(
                {"id": "demo.smartscript", "steps": ["inspect", "verify"]},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ),
        "pcp/roles/builder.md": "# Builder Role\n\nBuild clean modules.\n",
        "pcp/levels/l3.md": "# Level 3\n\nAtomic worker guidance.\n",
        "skills/demo/SKILL.md": "# Demo Skill\n\nUsage instructions.\n",
    }
    for rel_path, content in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return files


def _recompute_bundle_hashes(bundle_data: dict[str, Any]) -> dict[str, Any]:
    manifest = dict(bundle_data["manifest"])
    manifest_for_hash = {
        k: v for k, v in manifest.items() if k not in ("manifest_sha256", "bundle_sha256")
    }
    manifest["manifest_sha256"] = canonical_json_sha256(manifest_for_hash)
    manifest_without_bundle = {
        k: v for k, v in manifest.items() if k != "bundle_sha256"
    }
    file_contents = dict(sorted(bundle_data["file_contents"].items()))
    manifest["bundle_sha256"] = canonical_json_sha256(
        {"manifest": manifest_without_bundle, "file_contents": file_contents}
    )
    return {"manifest": manifest, "file_contents": file_contents}


def test_clean_export_and_roundtrip_import_json_bundle(tmp_path: Path) -> None:
    source_repo = tmp_path / "source"
    expected_files = _create_clean_source_repo(source_repo)
    bundle_path = tmp_path / "bundle.json"

    receipt = export_portable_cartridge(
        source_repo,
        bundle_path,
        name="Demo Portable",
        version="1.2.3",
    )

    assert receipt.ok is True
    assert receipt.files_exported == 6
    assert receipt.files_blocked == ()
    assert receipt.manifest.schema_version == PORTABLE_CARTRIDGE_SCHEMA_VERSION
    assert receipt.manifest.verify_manifest_sha256() is True
    assert bundle_path.is_file()

    bundle_data = json.loads(bundle_path.read_text(encoding="utf-8"))
    for entry in receipt.manifest.files:
        assert validate_portable_rel_path(entry.rel_path) == entry.rel_path
        content = bundle_data["file_contents"][entry.rel_path]
        raw_bytes = content.encode("utf-8")
        assert entry.size_bytes == len(raw_bytes)
        assert entry.sha256 == hashlib.sha256(raw_bytes).hexdigest()

    target_repo = tmp_path / "target"
    import_receipt = import_portable_cartridge(bundle_path, target_repo)

    assert import_receipt.ok is True
    assert import_receipt.rolled_back is False
    assert import_receipt.error == ""
    assert len(import_receipt.files_written) == 6
    for rel_path, expected_text in expected_files.items():
        actual_path = target_repo / rel_path
        assert actual_path.is_file()
        assert actual_path.read_bytes() == expected_text.encode("utf-8")


def test_clean_export_and_roundtrip_import_directory_bundle(tmp_path: Path) -> None:
    source_repo = tmp_path / "source_dir"
    expected_files = _create_clean_source_repo(source_repo)
    bundle_dir = tmp_path / "bundle_dir"

    receipt = export_portable_cartridge(source_repo, bundle_dir, name="Dir Bundle")

    assert receipt.ok is True
    assert receipt.files_exported == 6
    assert (bundle_dir / "manifest.json").is_file()
    for rel_path in expected_files:
        assert (bundle_dir / "files" / rel_path).is_file()

    target_repo = tmp_path / "target_dir"
    import_receipt = import_portable_cartridge(bundle_dir, target_repo)

    assert import_receipt.ok is True
    assert import_receipt.rolled_back is False
    for rel_path, expected_text in expected_files.items():
        assert (target_repo / rel_path).read_bytes() == expected_text.encode("utf-8")


def test_secret_dotenv_capture_keystore_and_path_scrubbing_and_blocking(
    tmp_path: Path,
) -> None:
    source_repo = tmp_path / "dirty_source"
    _create_clean_source_repo(source_repo)

    secret_token = _synthetic_secret_token()
    win_path = _synthetic_win_home_path()
    unix_path = _synthetic_unix_home_path()
    email = _synthetic_email()
    secret_key = _synthetic_secret_key()

    (source_repo / "AGENTS.md").write_text(
        f"# Dirty Rules\n"
        f"token={secret_token}\n"
        f"win={win_path}\n"
        f"unix={unix_path}\n"
        f"contact={email}\n",
        encoding="utf-8",
        newline="\n",
    )
    (source_repo / "fractalpus.config.json").write_text(
        json.dumps(
            {
                "project": "dirty",
                secret_key: secret_token,
                "owner_email": email,
                "local_path": win_path,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    forbidden_files = {
        _synthetic_dotenv_name(): "SECRET_VAL=abc123\n",
        _synthetic_ops_capture_rel(): "fake-png-bytes",
        _synthetic_legacy_capture_name(): "fake-legacy-png-bytes",
        "server" + ".pem": "private-material",
        "cred" + "entials" + ".json": "{}",
    }
    for rel_path, content in forbidden_files.items():
        target = source_repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        assert is_forbidden_portable_path(rel_path) is True

    bundle_path = tmp_path / "scrubbed_bundle.json"
    include_globs = [
        "fractalpus.config.json",
        "AGENTS.md",
        "smartscripts/packs/**/*.smartscript.json",
        "pcp/roles/*.md",
        "pcp/levels/*.md",
        "skills/**/SKILL.md",
        *forbidden_files.keys(),
    ]

    receipt = export_portable_cartridge(
        source_repo,
        bundle_path,
        include_globs=include_globs,
    )

    assert receipt.ok is True
    assert receipt.redactions_count > 0
    blocked_set = set(receipt.files_blocked)
    for rel_path in forbidden_files:
        assert rel_path in blocked_set

    bundle_data = json.loads(bundle_path.read_text(encoding="utf-8"))
    exported_rel_paths = {entry.rel_path for entry in receipt.manifest.files}
    for rel_path in forbidden_files:
        assert rel_path not in exported_rel_paths
        assert rel_path not in bundle_data["file_contents"]

    agents_out = bundle_data["file_contents"]["AGENTS.md"]
    assert secret_token not in agents_out
    assert win_path not in agents_out
    assert unix_path not in agents_out
    assert email not in agents_out

    cfg_out_raw = bundle_data["file_contents"]["fractalpus.config.json"]
    cfg_out = json.loads(cfg_out_raw)
    assert secret_key not in cfg_out
    assert email not in cfg_out_raw
    assert win_path not in cfg_out_raw

    for rel_path, content in bundle_data["file_contents"].items():
        payload: Any = json.loads(content) if rel_path.endswith(".json") else content
        assert detect_portable_hygiene_violations(payload, rel_path=rel_path) == []


def test_symlink_escape_rejected_on_export(tmp_path: Path) -> None:
    source_repo = tmp_path / "symlink_source"
    _create_clean_source_repo(source_repo)
    outside_secret = tmp_path / "outside_secret.md"
    outside_secret.write_text("external data\n", encoding="utf-8")

    link_path = source_repo / "pcp" / "roles" / "escape.md"
    try:
        link_path.symlink_to(outside_secret)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation unavailable on this platform: {exc}")

    with pytest.raises(ValueError):
        export_portable_cartridge(
            source_repo,
            tmp_path / "symlink_bundle.json",
            include_globs=["pcp/roles/*.md"],
        )


def test_fail_closed_tamper_rejection_on_import(tmp_path: Path) -> None:
    source_repo = tmp_path / "tamper_source"
    _create_clean_source_repo(source_repo)
    base_bundle = tmp_path / "base_bundle.json"
    export_portable_cartridge(source_repo, base_bundle)
    original_data = json.loads(base_bundle.read_text(encoding="utf-8"))

    # 1. Mutated file content
    mutated_content = json.loads(json.dumps(original_data))
    mutated_content["file_contents"]["AGENTS.md"] += "\nTAMPERED\n"
    tamper_content_path = tmp_path / "tamper_content.json"
    tamper_content_path.write_text(json.dumps(mutated_content), encoding="utf-8")
    target_1 = tmp_path / "target_1"
    rec_1 = import_portable_cartridge(tamper_content_path, target_1)
    assert rec_1.ok is False
    assert not target_1.exists()

    # 2. Mutated manifest_sha256
    mutated_manifest_sha = json.loads(json.dumps(original_data))
    mutated_manifest_sha["manifest"]["manifest_sha256"] = "0" * 64
    tamper_manifest_path = tmp_path / "tamper_manifest_sha.json"
    tamper_manifest_path.write_text(json.dumps(mutated_manifest_sha), encoding="utf-8")
    target_2 = tmp_path / "target_2"
    rec_2 = import_portable_cartridge(tamper_manifest_path, target_2)
    assert rec_2.ok is False
    assert not target_2.exists()

    # 3. Mutated bundle_sha256
    mutated_bundle_sha = json.loads(json.dumps(original_data))
    mutated_bundle_sha["manifest"]["bundle_sha256"] = "f" * 64
    tamper_bundle_path = tmp_path / "tamper_bundle_sha.json"
    tamper_bundle_path.write_text(json.dumps(mutated_bundle_sha), encoding="utf-8")
    target_3 = tmp_path / "target_3"
    rec_3 = import_portable_cartridge(tamper_bundle_path, target_3)
    assert rec_3.ok is False
    assert not target_3.exists()

    # 4. Path traversal injected into manifest with recomputed hashes
    traversal_text = "escaped\n"
    traversal_bytes = traversal_text.encode("utf-8")
    traversal_data = json.loads(json.dumps(original_data))
    traversal_data["file_contents"]["../escape.txt"] = traversal_text
    traversal_data["manifest"]["files"].append(
        {
            "rel_path": "../escape.txt",
            "sha256": hashlib.sha256(traversal_bytes).hexdigest(),
            "size_bytes": len(traversal_bytes),
            "category": "other",
        }
    )
    traversal_data["manifest"]["files"].sort(key=lambda item: item["rel_path"])
    traversal_data = _recompute_bundle_hashes(traversal_data)
    traversal_path = tmp_path / "tamper_traversal.json"
    traversal_path.write_text(json.dumps(traversal_data), encoding="utf-8")
    target_4 = tmp_path / "target_4_parent" / "repo"
    target_4.mkdir(parents=True)
    rec_4 = import_portable_cartridge(traversal_path, target_4)
    assert rec_4.ok is False
    assert not (target_4.parent / "escape.txt").exists()
    assert list(target_4.iterdir()) == []

    # 5. Forbidden file injected into manifest with recomputed hashes
    dotenv_rel = _synthetic_dotenv_name()
    dotenv_text = "FOO=bar\n"
    dotenv_bytes = dotenv_text.encode("utf-8")
    forbidden_data = json.loads(json.dumps(original_data))
    forbidden_data["file_contents"][dotenv_rel] = dotenv_text
    forbidden_data["manifest"]["files"].append(
        {
            "rel_path": dotenv_rel,
            "sha256": hashlib.sha256(dotenv_bytes).hexdigest(),
            "size_bytes": len(dotenv_bytes),
            "category": "other",
        }
    )
    forbidden_data["manifest"]["files"].sort(key=lambda item: item["rel_path"])
    forbidden_data = _recompute_bundle_hashes(forbidden_data)
    forbidden_path = tmp_path / "tamper_forbidden.json"
    forbidden_path.write_text(json.dumps(forbidden_data), encoding="utf-8")
    target_5 = tmp_path / "target_5"
    rec_5 = import_portable_cartridge(forbidden_path, target_5)
    assert rec_5.ok is False
    assert not target_5.exists()


def test_overwrite_false_protects_existing_target(tmp_path: Path) -> None:
    source_repo = tmp_path / "ow_source"
    _create_clean_source_repo(source_repo)
    bundle_path = tmp_path / "ow_bundle.json"
    export_portable_cartridge(source_repo, bundle_path)

    target_repo = tmp_path / "ow_target"
    target_repo.mkdir()
    existing_file = target_repo / "AGENTS.md"
    sentinel = b"KEEP_ME_INTACT\n"
    existing_file.write_bytes(sentinel)

    receipt = import_portable_cartridge(bundle_path, target_repo, overwrite=False)

    assert receipt.ok is False
    assert receipt.rolled_back is False
    assert existing_file.read_bytes() == sentinel
    assert not (target_repo / "fractalpus.config.json").exists()
    assert not (target_repo / "pcp").exists()


def test_atomic_byte_for_byte_rollback_on_midflight_failure(tmp_path: Path) -> None:
    source_repo = tmp_path / "rb_source"
    _create_clean_source_repo(source_repo)
    bundle_path = tmp_path / "rb_bundle.json"
    export_portable_cartridge(source_repo, bundle_path)

    target_repo = tmp_path / "rb_target"
    target_repo.mkdir()
    sentinel_agents = b"ORIGINAL_AGENTS_SENTINEL_V1\r\n"
    sentinel_config = b'{"original": true, "sentinel": 42}\n'
    (target_repo / "AGENTS.md").write_bytes(sentinel_agents)
    (target_repo / "fractalpus.config.json").write_bytes(sentinel_config)

    write_calls: list[str] = []

    def _fail_on_third_write(rel_path: str) -> None:
        write_calls.append(rel_path)
        if len(write_calls) == 3:
            raise OSError("disk full")

    receipt = import_portable_cartridge(
        bundle_path,
        target_repo,
        overwrite=True,
        _inject_write_hook=_fail_on_third_write,
    )

    assert receipt.ok is False
    assert receipt.rolled_back is True
    assert "disk full" in receipt.error
    assert (target_repo / "AGENTS.md").read_bytes() == sentinel_agents
    assert (target_repo / "fractalpus.config.json").read_bytes() == sentinel_config
    assert not (target_repo / "pcp").exists()
    assert not (target_repo / "skills").exists()
    assert not (target_repo / "smartscripts").exists()


def test_live_seam_export_cartridge_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_repo = tmp_path / "seam_source"
    _create_clean_source_repo(source_repo)

    summary = build_portable_hygiene_summary(source_repo)
    assert summary["schema_version"] == PORTABLE_CARTRIDGE_SCHEMA_VERSION
    assert summary["files_scanned"] == 6
    assert summary["hygiene_clean"] is True

    out_cartridge = tmp_path / "domain_cartridge.json"
    portable_out = tmp_path / "portable_project.json"
    cartridge = export_cartridge(
        source_repo,
        out_cartridge,
        name="Seam Demo",
        portable_project_out=portable_out,
    )

    assert portable_out.is_file()
    portable_data = json.loads(portable_out.read_text(encoding="utf-8"))
    prov = cartridge.provenance
    assert "portable_project_summary" in prov
    assert prov["portable_project_summary"]["schema_version"] == PORTABLE_CARTRIDGE_SCHEMA_VERSION
    assert prov["portable_project_summary"]["files_scanned"] == 6
    assert "portable_project_export" in prov
    assert (
        prov["portable_project_export"]["manifest_sha256"]
        == portable_data["manifest"]["manifest_sha256"]
    )
    assert prov["portable_project_export"]["files_exported"] == 6

    import_target = tmp_path / "seam_import_target"
    import_rec = import_portable_cartridge(portable_out, import_target)
    assert import_rec.ok is True
    assert import_rec.rolled_back is False

    cli_out = tmp_path / "cli_cartridge.json"
    rc = cartridges_main(
        ["export", "--repo", str(source_repo), "--out", str(cli_out), "--json"]
    )
    assert rc == 0
    captured = capsys.readouterr()
    cli_payload = json.loads(captured.out)
    assert "portable_project_summary" in cli_payload["provenance"]
    assert (
        cli_payload["provenance"]["portable_project_summary"]["schema_version"]
        == PORTABLE_CARTRIDGE_SCHEMA_VERSION
    )
