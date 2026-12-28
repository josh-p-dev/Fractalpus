"""Behavioral tests for SWB-05: cross-repo handoff GeniusCapsuleV1 packager."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION,
    MAX_ARRIVAL_TABLET_BYTES,
    FederationConsentBlockedError,
    load_genius_capsule,
)
from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.pilots.handoff_capsule import (
    HANDOFF_CAPSULE_FORMAT_VERSION,
    HandoffAirgapError,
    HandoffIntegrityError,
    pack_handoff_capsule,
    scan_handoff_airgap,
    unpack_handoff_capsule,
    verify_handoff_capsule,
)


def _seed_source_repo(root: Path) -> None:
    """Create a realistic source repo with all 5 artifact categories."""
    ss_dir = root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True)
    (ss_dir / "py-verify.json").write_text(
        json.dumps(
            {
                "id": "py-verify",
                "status": "graduated",
                "command": ["pytest", "-q"],
            }
        ),
        encoding="utf-8",
    )
    # Draft smartscript must be skipped by harvester.
    (ss_dir / "draft-script.json").write_text(
        json.dumps({"id": "draft-script", "status": "draft", "command": ["echo", "skip"]}),
        encoding="utf-8",
    )

    jev_dir = root / ".ops" / "jev_packs"
    jev_dir.mkdir(parents=True)
    (jev_dir / "pr_gate.json").write_text(
        json.dumps(
            {
                "pack_id": "pr-gate-v1",
                "wire_type": "noul",
                "prompt": "Does this change preserve all public API contracts?",
            }
        ),
        encoding="utf-8",
    )

    tablet_dir = root / ".ops" / "arrival_tablets"
    tablet_dir.mkdir(parents=True)
    (tablet_dir / "c5-main.json").write_text(
        json.dumps(
            {
                "tablet_id": "c5-main",
                "invariants": ["Fail closed on missing hashes"],
            }
        ),
        encoding="utf-8",
    )

    plans_dir = root / ".ops" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "migration.md").write_text(
        "# Migration Plan\nMove shared helpers into core module.\n",
        encoding="utf-8",
    )

    spec_dir = root / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    (spec_dir / "squads.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "specialist_id": "security-auditor",
                        "status": "active",
                        "why": "Catch path traversal before import",
                        "how": "Slugify all artifact filenames and verify SHA-256 first",
                    }
                ),
                json.dumps(
                    {
                        "specialist_id": "retired-bot",
                        "status": "retired",
                        "why": "inactive",
                        "how": "must be skipped",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_pack_verify_and_cross_repo_unpack_roundtrip(tmp_path: Path) -> None:
    src = tmp_path / "source_repo"
    target = tmp_path / "fractal_hunter"
    target.mkdir()
    _seed_source_repo(src)

    capsule_path = tmp_path / "bundle.json"
    key = "unit-test-hmac-key-swb-3489"
    packed = pack_handoff_capsule(
        src,
        capsule_path,
        title="Hunter Transfer Bundle",
        domain_pack="security",
        publisher_id="org-source",
        scope="cross_project",
        consent_state="granted",
        signing_key=key,
        key_id="k-swb",
    )
    assert packed.schema_version == GENIUS_CAPSULE_SCHEMA_VERSION
    assert packed.format_version == HANDOFF_CAPSULE_FORMAT_VERSION
    assert packed.signed is True
    assert packed.bytes_written > 0
    assert packed.arrival_tablet_bytes <= MAX_ARRIVAL_TABLET_BYTES
    assert packed.counts == {
        "smartscripts": 1,
        "jev_packs": 1,
        "arrival_tablets": 1,
        "plans": 1,
        "specialist_deltas": 1,
    }

    # Verify via GeniusCapsuleV1 loader compatibility + handoff verifier.
    cap = load_genius_capsule(capsule_path)
    assert cap.capsule_id == packed.capsule_id

    verified = verify_handoff_capsule(capsule_path, signing_key=key, require_signature=True)
    assert verified.valid is True
    assert verified.artifact_hashes_valid is True
    assert verified.signature_valid is True
    assert verified.hygiene_clean is True

    # Unpack cleanly into target repo.
    unpacked = unpack_handoff_capsule(
        capsule_path,
        target,
        signing_key=key,
        require_signature=True,
    )
    assert unpacked.ok is True
    assert unpacked.counts == packed.counts
    assert (target / ".ops" / "smartscripts" / "imported" / "py-verify.json").is_file()
    assert (target / ".ops" / "jev_packs" / "imported" / "pr-gate-v1.json").is_file()
    assert (target / ".ops" / "arrival_tablets" / "imported" / "c5-main.json").is_file()
    assert (target / ".ops" / "plans" / "imported" / "migration.md").is_file()
    spec_file = target / ".ops" / "specialists" / "imported" / "security-auditor.json"
    assert spec_file.is_file()
    spec_data = json.loads(spec_file.read_text(encoding="utf-8"))
    assert spec_data["why"] == "Catch path traversal before import"
    assert unpacked.receipt_path is not None
    assert Path(unpacked.receipt_path).is_file()


def test_airgap_scrub_and_fail_closed_leak_detection(tmp_path: Path) -> None:
    src = tmp_path / "leaky_repo"
    src.mkdir()
    _seed_source_repo(src)

    # Dynamically assemble synthetic leak values without hardcoding real secret prefixes.
    fake_token = "sk" + "-" + ("A1b2C3d4" * 3)
    win_path = "C:" + "\\Us" + "ers\\alice\\secret.txt"
    linux_path = "/ho" + "me/bob/.ssh/id_rsa"
    prompt_tag = "<USER_" + "REQUEST>private instructions</USER_" + "REQUEST>"

    leaky_plan = src / ".ops" / "plans" / "leaky.md"
    leaky_plan.write_text(
        f"token={fake_token}\npath1={win_path}\npath2={linux_path}\n{prompt_tag}\n",
        encoding="utf-8",
    )

    # Fail-closed mode rejects and writes zero bytes.
    blocked_out = tmp_path / "blocked.json"
    with pytest.raises(HandoffAirgapError):
        pack_handoff_capsule(src, blocked_out, fail_on_unsanitized=True)
    assert not blocked_out.exists()

    # Scrub mode sanitizes every leak and produces a clean verifiable archive.
    clean_out = tmp_path / "scrubbed.json"
    result = pack_handoff_capsule(src, clean_out, scrub=True)
    assert result.redactions_count > 0

    raw_text = clean_out.read_text(encoding="utf-8")
    assert fake_token not in raw_text
    assert "alice" not in raw_text
    assert "bob" not in raw_text
    assert "private instructions" not in raw_text
    assert "USER_" + "REQUEST" not in raw_text

    ok, violations = scan_handoff_airgap(json.loads(raw_text))
    assert ok is True
    assert violations == ()

    verified = verify_handoff_capsule(clean_out)
    assert verified.valid is True
    assert verified.hygiene_clean is True


def test_sha256_tamper_fails_closed_before_unpack(tmp_path: Path) -> None:
    src = tmp_path / "src"
    target = tmp_path / "target"
    target.mkdir()
    _seed_source_repo(src)

    capsule_path = tmp_path / "capsule.json"
    key = "tamper-test-key"
    pack_handoff_capsule(src, capsule_path, signing_key=key)

    data = json.loads(capsule_path.read_text(encoding="utf-8"))
    data["squad_cartridge"]["parameters"]["artifacts"]["smartscripts"][0]["command"] = ["echo", "pwned"]
    capsule_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    verified = verify_handoff_capsule(capsule_path, signing_key=key, require_signature=True)
    assert verified.valid is False
    assert verified.artifact_hashes_valid is False
    assert verified.signature_valid is False

    with pytest.raises(HandoffIntegrityError):
        unpack_handoff_capsule(capsule_path, target, signing_key=key, require_signature=True)
    assert list(target.rglob("*")) == []


def test_cross_project_consent_and_signature_enforcement(tmp_path: Path) -> None:
    src = tmp_path / "consent_src"
    _seed_source_repo(src)
    out = tmp_path / "capsule.json"

    with pytest.raises(FederationConsentBlockedError):
        pack_handoff_capsule(src, out, scope="cross_project", consent_state="unasked")
    assert not out.exists()

    pack_handoff_capsule(src, out, scope="intra_repo")
    # Unsigned archive rejected when require_signature=True.
    res = verify_handoff_capsule(out, require_signature=True)
    assert res.valid is False


def test_cli_discovery_and_json_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    registry = discover_commands()
    assert "handoff-capsule" in registry

    src = tmp_path / "cli_src"
    target = tmp_path / "cli_target"
    target.mkdir()
    _seed_source_repo(src)
    capsule_path = tmp_path / "cli_capsule.json"

    rc_pack = cli_main(
        [
            "handoff-capsule",
            "pack",
            "--source",
            str(src),
            "--out",
            str(capsule_path),
            "--signing-key",
            "cli-key-123",
            "--json",
        ]
    )
    assert rc_pack == 0
    pack_payload = json.loads(capsys.readouterr().out)
    assert pack_payload["ok"] is True
    assert pack_payload["signed"] is True

    rc_verify = cli_main(
        [
            "handoff-capsule",
            "verify",
            str(capsule_path),
            "--signing-key",
            "cli-key-123",
            "--require-signature",
            "--json",
        ]
    )
    assert rc_verify == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["valid"] is True

    rc_unpack = cli_main(
        [
            "handoff-capsule",
            "unpack",
            str(capsule_path),
            "--target",
            str(target),
            "--signing-key",
            "cli-key-123",
            "--require-signature",
            "--json",
        ]
    )
    assert rc_unpack == 0
    unpack_payload = json.loads(capsys.readouterr().out)
    assert unpack_payload["ok"] is True
    assert (target / ".ops" / "smartscripts" / "imported" / "py-verify.json").is_file()


def test_astra_regressions_collisions_lifecycle_envelopes_and_empty_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression suite covering Astra findings #2, #3, #4, #5, #7, #8."""
    from fractalpus.pilots.handoff_capsule import HandoffUnpackError

    src = tmp_path / "astra_src"
    ss_dir = src / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True)
    # Compiler metadata and quarantined script must be excluded; versioned active script included.
    (ss_dir / "capability_index.json").write_text(json.dumps({"id": "capability_index", "status": "active"}), encoding="utf-8")
    (ss_dir / "bad.json").write_text(json.dumps({"id": "bad", "status": "quarantined"}), encoding="utf-8")
    ver_dir = ss_dir / "ver-script"
    ver_dir.mkdir()
    (ver_dir / "active.json").write_text(json.dumps({"active_version": "2"}), encoding="utf-8")
    (ver_dir / "v2.manifest.json").write_text(json.dumps({"id": "ver-script", "status": "active"}), encoding="utf-8")

    # Compiled arrival tablets envelope {"tablets": [...]} with one inactive entry.
    rsi_dir = src / ".ops" / "rsi"
    rsi_dir.mkdir(parents=True)
    (rsi_dir / "compiled_arrival_tablets.json").write_text(
        json.dumps(
            {
                "tablets": [
                    {"tablet_id": "t-active", "active": True, "title": "Keep me"},
                    {"tablet_id": "t-inactive", "active": False, "title": "Skip me"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Canonical specialization lifecycle: state="RETIRED" excluded, overlays.jsonl active included.
    spec_dir = src / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    (spec_dir / "squads.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"squad_id": "old-squad", "state": "RETIRED"}),
                json.dumps({"squad_id": "no-state-squad"}),
                json.dumps({"squad_id": "live-squad", "state": "ACTIVE", "why": "fast", "how": "parallel"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (spec_dir / "overlays.jsonl").write_text(
        json.dumps({"overlay_id": "ov-1", "state": "ACTIVE", "why": "tighten", "how": "delta"}) + "\n",
        encoding="utf-8",
    )

    # Destination collision: "qa check" and "qa-check" both slugify to "qa-check.json".
    plans_dir = src / ".ops" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "a.json").write_text(json.dumps({"plan_id": "qa check", "v": 1}), encoding="utf-8")
    (plans_dir / "b.json").write_text(json.dumps({"plan_id": "qa-check", "v": 2}), encoding="utf-8")

    out = tmp_path / "astra.json"
    # Explicit empty signing key must fail closed.
    rc_empty = cli_main(["handoff-capsule", "pack", "--source", str(src), "--out", str(out), "--signing-key", "", "--json"])
    assert rc_empty == 1
    assert not out.exists()
    capsys.readouterr()

    packed = pack_handoff_capsule(src, out, signing_key="astra-key")
    assert packed.counts["smartscripts"] == 1
    assert packed.counts["arrival_tablets"] == 1
    assert packed.counts["specialist_deltas"] == 2
    assert packed.counts["plans"] == 2

    target = tmp_path / "astra_target"
    target.mkdir()
    with pytest.raises(HandoffUnpackError, match="collision"):
        unpack_handoff_capsule(out, target, signing_key="astra-key", require_signature=True)
    assert list(target.rglob("*")) == []

    # Verify emitted verifier command is syntactically executable when <capsule_path> is bound.
    cap = load_genius_capsule(out)
    cmd = [str(out) if arg == "<capsule_path>" else arg for arg in cap.verifier_spec["command"][1:]]
    cmd.extend(["--signing-key", "astra-key", "--require-signature", "--json"])
    assert cli_main(cmd) == 0
