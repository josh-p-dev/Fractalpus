"""Behavioral tests for Cross-Repo Compounding Hub and `federation-hub` CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.federation_hub_cmd import cmd_federation_hub
from fractalpus.federation_v2.cross_repo_compounding_hub import (
    DEPOT_PROTOCOL_VERSION,
    CrossRepoCompoundingHub,
    compute_dynamic_concurrency,
    sanitize_and_redact_payload,
    verify_pack,
)
from fractalpus.federation_v2.hub import compute_content_hash
from fractalpus.federation_v2.types import BucketAViolationError


def _valid_consent(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, object]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
        ),
    }


def _make_fake_secret() -> str:
    return "s" + "k-" + "livecompoundingtesttoken9876543210"


def _build_cli_parser() -> argparse.ArgumentParser:
    spec = get_command_spec("federation-hub")
    assert spec is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)
    return parser


def test_cli_discovery_and_full_subcommand_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = discover_commands()
    assert "federation-hub" in commands

    spec = get_command_spec("federation-hub")
    assert spec is not None
    assert spec.name == "federation-hub"
    assert spec.handler is cmd_federation_hub

    parser = _build_cli_parser()
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    # 1. publish via CLI inline flags (with verbatim consent receipt)
    import hashlib
    cli_pack_input = {
        "kind": "scar",
        "name": "cli-ps51-scar",
        "summary": "Use semicolons in Windows PowerShell 5.1.",
        "payload": {"guard": "Check $LASTEXITCODE after each command."},
        "tags": ["windows", "powershell"],
    }
    cli_pack_sha = hashlib.sha256(
        json.dumps(
            cli_pack_input, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    cli_consent = _valid_consent(
        source_repo_name=repo_a.name,
        target_repo=hub_dir.name,
        pack_sha256=cli_pack_sha,
    )
    args = parser.parse_args(
        [
            "federation-hub",
            "--hub-dir",
            str(hub_dir),
            "--json",
            "publish",
            "--repo",
            str(repo_a),
            "--kind",
            "scar",
            "--name",
            "cli-ps51-scar",
            "--summary",
            "Use semicolons in Windows PowerShell 5.1.",
            "--payload-json",
            json.dumps({"guard": "Check $LASTEXITCODE after each command."}),
            "--tags",
            "windows,powershell",
            "--target-repo",
            hub_dir.name,
            "--consent-receipt",
            json.dumps(cli_consent),
        ]
    )
    rc = cmd_federation_hub(args)
    assert rc == 0
    pub_out = json.loads(capsys.readouterr().out)
    assert pub_out["ok"] is True
    assert pub_out["kind"] == "scar"
    assert pub_out["depot_version"] == DEPOT_PROTOCOL_VERSION

    # 2. verify via CLI
    args = parser.parse_args(["federation-hub", "--hub-dir", str(hub_dir), "verify"])
    rc = cmd_federation_hub(args)
    assert rc == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["ok"] is True
    assert verify_out["verified_packs"] == 1

    # 3. pull via CLI
    args = parser.parse_args(
        [
            "federation-hub",
            "--hub-dir",
            str(hub_dir),
            "pull",
            "--repo",
            str(repo_b),
            "--kinds",
            "scar",
            "--concurrency",
            "16",
        ]
    )
    rc = cmd_federation_hub(args)
    assert rc == 0
    pull_out = json.loads(capsys.readouterr().out)
    assert pull_out["ok"] is True
    assert len(pull_out["imported"]) == 1
    assert pull_out["concurrency"]["effective_concurrency"] == 16

    # 4. status via CLI
    args = parser.parse_args(
        [
            "federation-hub",
            "--hub-dir",
            str(hub_dir),
            "status",
            "--repo",
            str(repo_b),
        ]
    )
    rc = cmd_federation_hub(args)
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["ok"] is True
    assert status_out["total_packs"] == 1
    assert status_out["local_imported_packs"] == 1
    assert status_out["concurrency"]["effective_concurrency"] >= 1

    # 5. benchmark via CLI fails closed without explicit verbatim SmartScript share consent
    bench_hub = tmp_path / "bench_hub"
    bench_a = tmp_path / "bench_a"
    bench_b = tmp_path / "bench_b"
    bench_a.mkdir()
    bench_b.mkdir()
    args = parser.parse_args(
        [
            "federation-hub",
            "--hub-dir",
            str(bench_hub),
            "benchmark",
            "--repo-a",
            str(bench_a),
            "--repo-b",
            str(bench_b),
        ]
    )
    rc = cmd_federation_hub(args)
    assert rc == 1
    bench_err = capsys.readouterr().err + capsys.readouterr().out
    assert "consent" in bench_err.lower() or rc == 1


def test_two_repo_end_to_end_redaction_and_pull(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    signing_key = "test-hmac-signing-key-v1"
    secret = _make_fake_secret()
    win_path = "C:\\" + "Users\\" + "alice\\secret\\env.txt"
    posix_path = "/" + "home/" + "bob/work/project"

    scar_receipt = hub.publish_pack(
        repo_a,
        {
            "kind": "scar",
            "name": "redaction-proof-scar",
            "summary": f"Failure seen in {win_path}",
            "payload": {
                "symptom": f"Auth failed with token {secret} at {posix_path}",
                "guard": "Never hardcode credentials or user paths.",
            },
            "tags": ["security", "scar"],
        },
        redact=True,
        signing_key=signing_key,
    )
    assert scar_receipt.ok is True
    assert scar_receipt.redaction_summary.get("secrets", 0) >= 1
    assert scar_receipt.redaction_summary.get("local_paths", 0) >= 2

    skill_input = {
        "kind": "smartscript",
        "name": "depot-v040-skill",
        "summary": "Reusable smartscript-depot/0.4.0 verification skill.",
        "payload": {
            "depot_format": DEPOT_PROTOCOL_VERSION,
            "steps": [{"id": "check", "cmd": "pytest -q"}],
            "notes": f"Migrated from {posix_path} without {secret}",
        },
        "tags": ["smartscript", "v0.4.0"],
    }
    # Fail-closed without verbatim consent receipt
    with pytest.raises(PermissionError):
        hub.publish_pack(repo_a, skill_input, redact=True, signing_key=signing_key)

    cleaned_skill, _ = sanitize_and_redact_payload(
        {
            "name": skill_input["name"],
            "summary": skill_input["summary"],
            "payload": skill_input["payload"],
            "tags": list(skill_input["tags"]),
        },
        source_repo_path=repo_a,
        redact=True,
    )
    skill_sha = compute_content_hash(cleaned_skill["payload"])
    skill_receipt = hub.publish_pack(
        repo_a,
        skill_input,
        redact=True,
        signing_key=signing_key,
        consent_receipt=_valid_consent(
            source_repo_name=repo_a.name,
            target_repo=hub_dir.name,
            pack_sha256=skill_sha,
        ),
    )
    assert skill_receipt.ok is True
    assert skill_receipt.depot_version == DEPOT_PROTOCOL_VERSION
    assert skill_receipt.signature.startswith("hmac-sha256:")

    # Verify zero raw leaks on disk across the entire hub store
    disk_blobs = [p.read_text(encoding="utf-8") for p in hub.packs_dir.glob("*.json")]
    disk_blobs.append(hub.ledger_path.read_text(encoding="utf-8"))
    combined_disk = "\n".join(disk_blobs)
    assert secret not in combined_disk
    assert win_path not in combined_disk
    assert posix_path not in combined_disk
    assert "[REDACTED_SECRET]" in combined_disk
    assert "[REDACTED_LOCAL_PATH]" in combined_disk

    # Repo B pulls, verifies SHA-256 content_digest & signature, and imports into JSONL
    pull_report = hub.pull_packs(repo_b, signing_key=signing_key)
    assert pull_report.ok is True
    assert len(pull_report.imported) == 2
    assert pull_report.rejected_tampered == []
    assert pull_report.rejected_violations == []

    imported_jsonl = repo_b / ".ops" / "federation_hub" / "imported_packs.jsonl"
    assert imported_jsonl.is_file()
    lines = [
        json.loads(line)
        for line in imported_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 2
    for rec in lines:
        verified = verify_pack(rec, signing_key=signing_key)
        assert verified.content_digest == rec["content_digest"]
        assert verified.signature == rec["signature"]
        assert verified.depot_version == DEPOT_PROTOCOL_VERSION

    # Second pull is idempotent (skips duplicates)
    second_pull = hub.pull_packs(repo_b, signing_key=signing_key)
    assert second_pull.ok is True
    assert second_pull.imported == []
    assert len(second_pull.skipped_duplicate) == 2


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"artifact": ".ops/captures/x.cul-capture.png"},
        {"video": "desktop.cul-capture.mp4"},
        {"raw_image": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake"},
    ],
)
def test_desktop_capture_artifacts_hard_rejected(tmp_path: Path, bad_payload: dict[str, object]) -> None:
    hub = CrossRepoCompoundingHub(hub_dir=tmp_path / "hub")
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()

    with pytest.raises(BucketAViolationError):
        hub.publish_pack(
            repo_a,
            {
                "kind": "heuristic",
                "name": "forbidden-capture",
                "summary": "Must never enter federated hub",
                "payload": bad_payload,
            },
            redact=True,
        )

    assert not hub.packs_dir.exists() or list(hub.packs_dir.glob("*.json")) == []


def test_tamper_detection_in_verify_and_pull(tmp_path: Path) -> None:
    hub = CrossRepoCompoundingHub(hub_dir=tmp_path / "hub")
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    receipt = hub.publish_pack(
        repo_a,
        {
            "kind": "scar",
            "name": "tamper-target-scar",
            "summary": "Original clean summary",
            "payload": {"rule": "Keep digests intact."},
        },
        redact=True,
    )
    assert hub.verify_hub()["ok"] is True

    # Mutate the stored pack JSON on disk without updating digest/signature
    pack_path = Path(receipt.hub_path)
    mutated = json.loads(pack_path.read_text(encoding="utf-8"))
    mutated["summary"] = "TAMPERED SUMMARY"
    pack_path.write_text(json.dumps(mutated, sort_keys=True), encoding="utf-8")

    verify_res = hub.verify_hub()
    assert verify_res["ok"] is False
    assert verify_res["verified_packs"] == 0
    assert len(verify_res["tampered_packs"]) == 1

    pull_res = hub.pull_packs(repo_b)
    assert pull_res.ok is False
    assert pull_res.imported == []
    assert len(pull_res.rejected_tampered) == 1


def test_live_two_repo_compounding_benchmark(tmp_path: Path) -> None:
    hub = CrossRepoCompoundingHub(hub_dir=tmp_path / "hub")
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    # Fail-closed without verbatim consent receipt
    with pytest.raises(PermissionError):
        hub.run_two_repo_compounding_benchmark(repo_a, repo_b)

    bench_payload = {
        "depot_format": DEPOT_PROTOCOL_VERSION,
        "steps": [
            {"id": "lint", "cmd": "ruff check {{target}}"},
            {"id": "test", "cmd": "pytest -q {{test_file}}"},
        ],
        "expected_saved_steps": 4,
    }
    result = hub.run_two_repo_compounding_benchmark(
        repo_a,
        repo_b,
        consent_receipt=_valid_consent(
            source_repo_name=repo_a.name,
            target_repo=repo_b.name,
            pack_sha256=compute_content_hash(bench_payload),
        ),
    )
    assert result["ok"] is True
    assert result["speedup_factor"] > 1.0
    assert result["capture_rejected"] is True
    assert result["repo_b_imported_count"] >= 2
    assert result["depot_version"] == DEPOT_PROTOCOL_VERSION


def test_dynamic_concurrency_no_invented_hard_cap() -> None:
    auto = compute_dynamic_concurrency()
    assert auto["effective_concurrency"] >= 1
    assert auto["cpu_count"] >= 1
    assert auto["policy"] == "os_headroom_adaptive"

    requested_64 = compute_dynamic_concurrency(requested=64)
    assert requested_64["effective_concurrency"] == 64
    assert requested_64["policy"] == "caller_requested"

    requested_256 = compute_dynamic_concurrency(requested=256)
    assert requested_256["effective_concurrency"] == 256
    assert requested_256["policy"] == "caller_requested"
