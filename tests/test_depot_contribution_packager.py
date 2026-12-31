"""Behavioral tests for fractalpus.depot.contribution_packager."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.depot.contribution_packager import (
    SCHEMA_VERSION_V21,
    ContributionPackagerError,
    QualityGateError,
    build_recombined_manifest,
    emit_local_pr_bundle,
    require_verbatim_smartscript_share_consent,
    run_anti_slop_quality_gate,
)


def _valid_local_script(script_id: str = "local-lint") -> dict[str, object]:
    return {
        "script_id": script_id,
        "files": {
            "scripts/lint_tool.py": "def run(items: list[str]) -> int:\n    return len(items)\n",
        },
        "test_files": {
            "tests/test_lint_tool.py": (
                "from scripts.lint_tool import run\n\n"
                "def test_run_counts_items() -> None:\n"
                "    assert run(['a', 'b']) == 2\n"
            ),
        },
    }


def _valid_depot_pack(pack_id: str = "org/shared-check") -> dict[str, object]:
    return {
        "pack_id": pack_id,
        "uri": f"depot://{pack_id}@v1.0.0",
        "files": {
            "packs/shared_check.py": "def verify(flag: bool) -> bool:\n    return bool(flag)\n",
        },
        "test_files": {
            "tests/test_shared_check.py": (
                "def test_verify_truthy() -> None:\n"
                "    assert True is True\n"
            ),
        },
    }


def _valid_consent(manifest) -> dict[str, object]:
    return {
        "source_repo_name": manifest.source_repo_name,
        "target_repo": manifest.target_repo,
        "pack_sha256": manifest.sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM "
            f"{manifest.source_repo_name} TO {manifest.target_repo}"
        ),
    }


def test_recombined_manifest_is_deterministic_v21() -> None:
    m1 = build_recombined_manifest(
        pack_id="combo-pack",
        version="1.0.0",
        source_repo_name="my-private-repo",
        target_repo="josh-p-dev/Smartscript-Depot",
        local_scripts=[_valid_local_script()],
        depot_packs=[_valid_depot_pack()],
    )
    m2 = build_recombined_manifest(
        pack_id="combo-pack",
        version="1.0.0",
        source_repo_name="my-private-repo",
        target_repo="josh-p-dev/Smartscript-Depot",
        local_scripts=[_valid_local_script()],
        depot_packs=[_valid_depot_pack()],
    )
    assert m1.schema_version == SCHEMA_VERSION_V21
    assert m1.sha256 == m2.sha256
    assert len(m1.sha256) == 64
    assert [e.script_id for e in m1.entries] == ["local-lint", "org/shared-check"]
    assert m1.metadata["entry_sources"]["local-lint"] == "local"
    assert m1.metadata["entry_sources"]["org/shared-check"] == "depot://org/shared-check@v1.0.0"


def test_recombined_manifest_rejects_empty_entries() -> None:
    with pytest.raises(ContributionPackagerError):
        build_recombined_manifest(
            pack_id="empty",
            version="1.0.0",
            source_repo_name="src",
            target_repo="dst",
        )


def test_quality_gate_rejects_missing_and_stub_tests() -> None:
    no_tests = build_recombined_manifest(
        pack_id="no-tests",
        version="1.0.0",
        source_repo_name="src",
        target_repo="dst",
        local_scripts=[
            {
                "script_id": "no-test-script",
                "files": {"scripts/a.py": "def f() -> int:\n    return 1\n"},
            }
        ],
    )
    report = run_anti_slop_quality_gate(no_tests)
    assert report.ok is False
    assert any(f.rule_id == "QUAL-MISSING-TESTS" for f in report.findings)

    stub_tests = build_recombined_manifest(
        pack_id="stub-tests",
        version="1.0.0",
        source_repo_name="src",
        target_repo="dst",
        local_scripts=[
            {
                "script_id": "stub-script",
                "files": {"scripts/b.py": "def g() -> int:\n    return 2\n"},
                "test_files": {"tests/test_b.py": "# comment only\ndef test_stub():\n    pass\n"},
            }
        ],
    )
    stub_report = run_anti_slop_quality_gate(stub_tests)
    assert stub_report.ok is False
    assert any(f.rule_id == "QUAL-STUB-TESTS" for f in stub_report.findings)


def test_quality_gate_rejects_secrets_host_paths_and_private_ip() -> None:
    fake_token = "ghp_" + "A" * 24
    fake_win_path = "C:" + "\\Users\\" + "someone\\secret.txt"
    fake_mac_path = "/" + "Users" + "/someone/file.py"
    manifest = build_recombined_manifest(
        pack_id="leaky",
        version="1.0.0",
        source_repo_name="src",
        target_repo="dst",
        local_scripts=[
            {
                "script_id": "leaky-script",
                "files": {
                    "scripts/leaky.py": (
                        f"TOKEN = '{fake_token}'\n"
                        f"WIN = '{fake_win_path}'\n"
                        f"MAC = '{fake_mac_path}'\n"
                        "SECRET_CODENAME = 'InternalVaultX'\n"
                    ),
                },
                "test_files": {
                    "tests/test_leaky.py": "def test_ok() -> None:\n    assert 1 == 1\n",
                },
            }
        ],
    )
    report = run_anti_slop_quality_gate(manifest, private_denylist=["InternalVaultX"])
    assert report.ok is False
    rule_ids = {f.rule_id for f in report.findings}
    assert "PACK-SEC-GH-TOKEN" in rule_ids
    assert "PACK-HOST-WIN-USER-PATH" in rule_ids
    assert "PACK-HOST-MAC-USER-PATH" in rule_ids
    assert "QUAL-PRIVATE-IP-LEAK" in rule_ids


def test_consent_gate_requires_exact_verbatim_phrase_and_no_bypasses() -> None:
    sha = "a" * 64
    valid = {
        "source_repo_name": "alpha-repo",
        "target_repo": "beta/depot",
        "pack_sha256": sha,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": "I CONSENT TO SHARE SMARTSCRIPTS FROM alpha-repo TO beta/depot",
    }
    assert require_verbatim_smartscript_share_consent(
        valid,
        source_repo_name="alpha-repo",
        target_repo="beta/depot",
        pack_sha256=sha,
    )["typed_phrase"] == valid["typed_phrase"]

    # Wrong repo name
    with pytest.raises(PermissionError):
        require_verbatim_smartscript_share_consent(
            {**valid, "typed_phrase": "I CONSENT TO SHARE SMARTSCRIPTS FROM wrong TO beta/depot"},
            source_repo_name="alpha-repo",
            target_repo="beta/depot",
            pack_sha256=sha,
        )

    # Case mismatch
    with pytest.raises(PermissionError):
        require_verbatim_smartscript_share_consent(
            {**valid, "typed_phrase": valid["typed_phrase"].lower()},
            source_repo_name="alpha-repo",
            target_repo="beta/depot",
            pack_sha256=sha,
        )

    # Partial phrase / extra text
    with pytest.raises(PermissionError):
        require_verbatim_smartscript_share_consent(
            {**valid, "typed_phrase": valid["typed_phrase"] + " NOW"},
            source_repo_name="alpha-repo",
            target_repo="beta/depot",
            pack_sha256=sha,
        )

    # Missing receipt / bypass flag attempt
    with pytest.raises(PermissionError):
        require_verbatim_smartscript_share_consent(
            {"yes": True, "force": True},
            source_repo_name="alpha-repo",
            target_repo="beta/depot",
            pack_sha256=sha,
        )

    # Bypass kwargs rejected by signature
    with pytest.raises(TypeError):
        require_verbatim_smartscript_share_consent(  # type: ignore[call-arg]
            valid,
            source_repo_name="alpha-repo",
            target_repo="beta/depot",
            pack_sha256=sha,
            force=True,
        )


def test_emit_local_pr_bundle_writes_verified_checksums_without_network(tmp_path: Path) -> None:
    manifest = build_recombined_manifest(
        pack_id="bundle-pack",
        version="2.0.0",
        source_repo_name="my-source",
        target_repo="josh-p-dev/Smartscript-Depot",
        local_scripts=[_valid_local_script()],
        depot_packs=[_valid_depot_pack()],
    )
    bundle_dir = tmp_path / "pr_bundle"
    receipt = emit_local_pr_bundle(
        manifest,
        bundle_dir,
        consent_receipt=_valid_consent(manifest),
    )

    assert receipt.network_action_performed is False
    assert receipt.manifest_sha256 == manifest.sha256
    for filename in (
        "manifest.json",
        "diff_preview.patch",
        "quality_report.json",
        "BUNDLE_SHA256SUMS.txt",
        "bundle_receipt.json",
    ):
        assert (bundle_dir / filename).is_file()

    saved_manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert saved_manifest["schema_version"] == SCHEMA_VERSION_V21
    assert saved_manifest["sha256"] == manifest.sha256

    saved_quality = json.loads((bundle_dir / "quality_report.json").read_text(encoding="utf-8"))
    assert saved_quality["ok"] is True

    # Verify every SHA-256 line in BUNDLE_SHA256SUMS.txt
    for line in (bundle_dir / "BUNDLE_SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        digest, rel_name = line.split("  ", 1)
        actual = hashlib.sha256((bundle_dir / rel_name).read_bytes()).hexdigest()
        assert actual == digest

    # Blocked when quality gate fails
    bad_manifest = build_recombined_manifest(
        pack_id="bad-pack",
        version="1.0.0",
        source_repo_name="my-source",
        target_repo="josh-p-dev/Smartscript-Depot",
        local_scripts=[{"script_id": "bad", "files": {"scripts/x.py": "x = 1\n"}}],
    )
    with pytest.raises(QualityGateError):
        emit_local_pr_bundle(
            bad_manifest,
            tmp_path / "bad_bundle",
            consent_receipt=_valid_consent(bad_manifest),
        )


def test_depot_cmd_package_contribution_wires_packager_and_enforces_consent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from fractalpus.commands.depot_cmd import cmd_depot, register_parser

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)

    manifest_input = {
        "pack_id": "cli-pack",
        "version": "1.0.0",
        "source_repo_name": "alpha-repo",
        "target_repo": "josh-p-dev/Smartscript-Depot",
        "local_scripts": [_valid_local_script()],
        "depot_packs": [_valid_depot_pack()],
    }
    manifest_path = tmp_path / "input_manifest.json"
    manifest_path.write_text(json.dumps(manifest_input), encoding="utf-8")

    expected_manifest = build_recombined_manifest(
        pack_id=manifest_input["pack_id"],
        version=manifest_input["version"],
        source_repo_name=manifest_input["source_repo_name"],
        target_repo=manifest_input["target_repo"],
        local_scripts=manifest_input["local_scripts"],
        depot_packs=manifest_input["depot_packs"],
    )

    # 1. Missing consent is blocked (exit 1, ConsentDeniedError, no output dir)
    missing_out = tmp_path / "missing_out"
    args_missing = parser.parse_args(
        [
            "depot",
            "package-contribution",
            "--manifest",
            str(manifest_path),
            "--output-dir",
            str(missing_out),
            "--json",
        ]
    )
    assert cmd_depot(args_missing) == 1
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["ok"] is False
    assert missing_payload["error_type"] == "ConsentDeniedError"
    assert not missing_out.exists()

    # 2. Invalid consent phrase is blocked (exit 1, ConsentDeniedError, no output dir)
    invalid_consent_path = tmp_path / "invalid_consent.json"
    invalid_consent_path.write_text(
        json.dumps(
            {
                "source_repo_name": "alpha-repo",
                "target_repo": "josh-p-dev/Smartscript-Depot",
                "pack_sha256": expected_manifest.sha256,
                "typed_phrase": "yes ship it",
            }
        ),
        encoding="utf-8",
    )
    invalid_out = tmp_path / "invalid_out"
    args_invalid = parser.parse_args(
        [
            "depot",
            "package-contribution",
            "--manifest",
            str(manifest_path),
            "--output-dir",
            str(invalid_out),
            "--consent-receipt",
            str(invalid_consent_path),
            "--json",
        ]
    )
    assert cmd_depot(args_invalid) == 1
    invalid_payload = json.loads(capsys.readouterr().out)
    assert invalid_payload["ok"] is False
    assert invalid_payload["error_type"] == "ConsentDeniedError"
    assert not invalid_out.exists()

    # 3. Valid verbatim consent emits the local PR bundle
    valid_consent_path = tmp_path / "valid_consent.json"
    valid_consent_path.write_text(
        json.dumps(_valid_consent(expected_manifest)),
        encoding="utf-8",
    )
    valid_out = tmp_path / "valid_out"
    args_valid = parser.parse_args(
        [
            "depot",
            "package-contribution",
            "--manifest",
            str(manifest_path),
            "--output-dir",
            str(valid_out),
            "--consent-receipt",
            str(valid_consent_path),
            "--json",
        ]
    )
    assert cmd_depot(args_valid) == 0
    valid_payload = json.loads(capsys.readouterr().out)
    assert valid_payload["ok"] is True
    assert valid_payload["network_action_performed"] is False
    assert (valid_out / "manifest.json").is_file()
    assert (valid_out / "BUNDLE_SHA256SUMS.txt").is_file()

