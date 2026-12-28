"""Tests for W2-03 Genius Capsule convergence, lazy cartridge exports, and Bucket-A scrubbing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION as CANONICAL_SCHEMA_VERSION,
    GeniusCapsuleV1 as CanonicalGeniusCapsuleV1,
    verify_capsule,
)
from fractalpus.cartridges import (
    GENIUS_CAPSULE_FILE_SUFFIX,
    GENIUS_CAPSULE_SCHEMA_VERSION,
    GeniusCapsuleReport,
    GeniusCapsuleV1,
    export_genius_capsule,
    find_privacy_leaks,
    import_genius_capsule,
)


def _write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r) for r in rows) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _set_consent(repo: Path, state: str | None) -> None:
    if state is None:
        return
    _write_json(repo / ".ops" / "fractalpus.json", {"federation": {"consent_state": state}})


def _make_fake_secrets() -> dict[str, str]:
    """Construct fake secret strings at runtime so hygiene scanners stay clean."""
    sk = "s" + "k" + "-" + "AbCdEfGhIjKlMnOpQrStUv1234"
    ghp = "gh" + "p" + "_" + "1234567890AbCdEfGhIjKlMnOp"
    openrouter_env = ("OPEN" + "ROUTER" + "_API" + "_KEY") + "=" + "or_fake_9876543210abcdef"
    jev_env = ("J" + "EV" + "_API" + "_KEY") + "=" + "jev_fake_9876543210abcdef"
    aws_key = "AK" + "IA" + "0123456789ABCDEF"
    aws_env = ("AWS_SECRET_" + "ACCESS_KEY") + "=" + "fakeAwsSecretValue1234567890"
    bearer = "Bea" + "rer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.fake"
    win_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret" + "\\" + "notes.txt"
    unix_path = "/" + "home" + "/" + "alice" + "/" + "workspace" + "/" + "private.env"
    cap_dir = ".o" + "ps" + "/" + "cap" + "tures" + "/" + "desktop.png"
    cap_png = "screen" + ".cul" + "-capture" + ".png"
    cap_mp4 = "session" + ".cul" + "-capture" + ".mp4"
    return {
        "sk": sk,
        "ghp": ghp,
        "openrouter_env": openrouter_env,
        "jev_env": jev_env,
        "aws_key": aws_key,
        "aws_env": aws_env,
        "bearer": bearer,
        "win_path": win_path,
        "unix_path": unix_path,
        "cap_dir": cap_dir,
        "cap_png": cap_png,
        "cap_mp4": cap_mp4,
    }


def _populate_synthetic_repo(repo: Path, *, consent_state: str | None = "granted") -> dict[str, str]:
    _set_consent(repo, consent_state)
    secrets = _make_fake_secrets()

    _write_jsonl(
        repo / ".ops" / "specialization" / "squads.jsonl",
        [
            {
                "squad_id": "squad-active-1",
                "status": "active",
                "summary": f"Uses {secrets['sk']} and {secrets['openrouter_env']} and {secrets['win_path']}",
            },
            {
                "squad_id": "squad-shadow-1",
                "shadow_only": True,
                "status": "shadow",
                "summary": "Should be excluded by default",
            },
            {
                "squad_id": "squad-retired-1",
                "status": "retired",
                "summary": "Should also be excluded",
            },
        ],
    )

    _write_json(
        repo / ".ops" / "rsi" / "compiled_arrival_tablets.json",
        {
            "tablets": [
                {
                    "tablet_id": "tab-1",
                    "claim": f"Check {secrets['ghp']} and {secrets['jev_env']} and {secrets['cap_dir']}",
                    "openrouter_api_key": "must_be_removed_key",
                    "jev_api_key": "must_be_removed_jev",
                }
            ]
        },
    )
    _write_json(
        repo / ".ops" / "arrival_tablets" / "extra.json",
        {
            "tablet_id": "tab-2",
            "claim": f"Path {secrets['unix_path']} and {secrets['cap_png']} and {secrets['cap_mp4']}",
        },
    )

    _write_json(
        repo / ".ops" / "smartscripts" / "scripts.json",
        {
            "templates": [
                {
                    "template_id": "ss-verified-1",
                    "verified": True,
                    "status": "graduated",
                    "command": f"echo {secrets['bearer']} {secrets['aws_key']} {secrets['aws_env']}",
                },
                {
                    "template_id": "ss-draft-1",
                    "verified": False,
                    "status": "draft",
                    "command": "echo draft",
                },
                {
                    "template_id": "ss-unverified-1",
                    "status": "unverified",
                    "command": "echo unverified",
                },
            ]
        },
    )
    return secrets


def test_schema_convergence_with_canonical_genius_capsule_v1() -> None:
    assert GeniusCapsuleV1 is CanonicalGeniusCapsuleV1
    assert GENIUS_CAPSULE_SCHEMA_VERSION == CANONICAL_SCHEMA_VERSION
    assert GENIUS_CAPSULE_SCHEMA_VERSION == "genius_capsule.v1"


def test_cartridges_lazy_imports_clean_subprocess() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    code = (
        "import sys, fractalpus.cartridges as c; "
        "loaded = [m for m in ('packager', 'verifier', 'composer', 'genius_capsule', 'schema') "
        "if f'fractalpus.cartridges.{m}' in sys.modules]; "
        "assert not loaded, f'Eagerly imported: {loaded}'; "
        "assert 'fractalpus.capsules.genius_capsule_v1' not in sys.modules; "
        "assert c.GENIUS_CAPSULE_SCHEMA_VERSION == 'genius_capsule.v1'; "
        "assert 'fractalpus.cartridges.genius_capsule' in sys.modules; "
        "assert 'fractalpus.cartridges.verifier' not in sys.modules; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK" in proc.stdout


@pytest.mark.parametrize("state", [None, "unasked", "denied", "declined"])
def test_federation_consent_gate_blocks_export_and_import(tmp_path: Path, state: str | None) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    _populate_synthetic_repo(repo_a, consent_state=state)
    _set_consent(repo_b, state)

    out_file = tmp_path / f"blocked{GENIUS_CAPSULE_FILE_SUFFIX}"
    rep_exp = export_genius_capsule(repo_a, out_file, name="blocked")
    assert rep_exp.ok is False
    assert rep_exp.action == "export"
    assert not out_file.exists()

    # Export with explicit override so we can verify import consent gate too
    ok_file = tmp_path / f"allowed{GENIUS_CAPSULE_FILE_SUFFIX}"
    rep_ok = export_genius_capsule(repo_a, ok_file, name="allowed", consent_override="granted")
    assert rep_ok.ok is True
    assert ok_file.is_file()

    rep_imp = import_genius_capsule(ok_file, repo_b)
    assert rep_imp.ok is False
    assert rep_imp.action == "import"
    assert not (repo_b / ".ops" / "specialization" / "squads.jsonl").exists()


@pytest.mark.parametrize("state", ["granted", "opt_in"])
def test_federation_consent_gate_allows_opt_in_states(tmp_path: Path, state: str) -> None:
    repo_a = tmp_path / "repo_a"
    _populate_synthetic_repo(repo_a, consent_state=state)
    out_file = tmp_path / f"ok-{state}{GENIUS_CAPSULE_FILE_SUFFIX}"
    rep = export_genius_capsule(repo_a, out_file, name=f"ok-{state}")
    assert rep.ok is True
    assert rep.consent_state == state
    assert out_file.is_file()


def test_repo_a_to_repo_b_e2e_scrub_merkle_sign_and_idempotency(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    secrets = _populate_synthetic_repo(repo_a, consent_state="granted")
    _set_consent(repo_b, "opt_in")

    signing_key = "super-secret-signing-material-for-test"
    capsule_path = tmp_path / f"triad{GENIUS_CAPSULE_FILE_SUFFIX}"

    exp_rep = export_genius_capsule(
        repo_a,
        capsule_path,
        name="Triad Wisdom",
        signing_key=signing_key,
        key_id="k1",
    )
    assert exp_rep.ok is True, exp_rep.blocked_reason
    assert exp_rep.squads_count == 1
    assert exp_rep.arrival_tablets_count == 2
    assert exp_rep.smartscripts_count == 1
    assert exp_rep.privacy_redactions_count > 0
    assert exp_rep.merkle_valid is True
    assert exp_rep.signature_valid is True

    raw = json.loads(capsule_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == GENIUS_CAPSULE_SCHEMA_VERSION
    assert find_privacy_leaks(raw) == []
    blob = json.dumps(raw)
    for key, secret_val in secrets.items():
        if "=" in secret_val:
            _, rhs = secret_val.split("=", 1)
            assert rhs not in blob, f"Leaked secret RHS for {key}"
        elif key == "bearer":
            assert secret_val.split(" ", 1)[1] not in blob, "Leaked bearer token"
        else:
            assert secret_val not in blob, f"Leaked secret for {key}"
    assert "must_be_removed_key" not in blob
    assert "must_be_removed_jev" not in blob

    verdict = verify_capsule(raw, signing_key=signing_key, require_signature=True)
    assert verdict.valid is True, verdict.reasons
    assert verdict.signature_valid is True
    assert GeniusCapsuleReport.from_dict(exp_rep.to_dict()) == exp_rep

    imp1 = import_genius_capsule(
        capsule_path,
        repo_b,
        strategy="union",
        signing_key=signing_key,
        require_signature=True,
    )
    assert imp1.ok is True, imp1.blocked_reason
    assert imp1.squads_added == 1
    assert imp1.tablets_added == 2
    assert imp1.smartscripts_added == 1
    assert imp1.merkle_valid is True
    assert imp1.signature_valid is True

    # Idempotent re-import under union
    imp2 = import_genius_capsule(
        capsule_path,
        repo_b,
        strategy="union",
        signing_key=signing_key,
        require_signature=True,
    )
    assert imp2.ok is True
    assert imp2.squads_added == 0
    assert imp2.squads_skipped == 1
    assert imp2.tablets_added == 0
    assert imp2.tablets_skipped == 2
    assert imp2.smartscripts_added == 0
    assert imp2.smartscripts_skipped == 1


def test_import_rejects_tamper_leak_and_bad_signature(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _populate_synthetic_repo(repo_a, consent_state="granted")
    _set_consent(repo_b, "granted")

    signing_key = "key-one-material"
    wrong_key = "wrong-key-material"
    capsule_path = tmp_path / f"signed{GENIUS_CAPSULE_FILE_SUFFIX}"

    exp_rep = export_genius_capsule(
        repo_a, capsule_path, name="signed", signing_key=signing_key, key_id="k1"
    )
    assert exp_rep.ok is True, exp_rep.blocked_reason

    # Bad signature
    bad_sig_rep = import_genius_capsule(
        capsule_path, repo_b, signing_key=wrong_key, require_signature=True
    )
    assert bad_sig_rep.ok is False
    assert bad_sig_rep.signature_valid is False
    assert not (repo_b / ".ops" / "specialization" / "squads.jsonl").exists()

    # Tampered payload
    raw = json.loads(capsule_path.read_text(encoding="utf-8"))
    raw["title"] = "tampered"
    tampered_path = tmp_path / f"tampered{GENIUS_CAPSULE_FILE_SUFFIX}"
    tampered_path.write_text(json.dumps(raw), encoding="utf-8")
    tamper_rep = import_genius_capsule(tampered_path, repo_b, signing_key=signing_key)
    assert tamper_rep.ok is False
    assert not (repo_b / ".ops" / "specialization" / "squads.jsonl").exists()

    # Planted leak in capsule
    raw2 = json.loads(capsule_path.read_text(encoding="utf-8"))
    raw2["squad_cartridge"]["cartridges"][0]["note"] = (
        "s" + "k" + "-" + "PlantedSecretLeak1234567890"
    )
    leak_path = tmp_path / f"leak{GENIUS_CAPSULE_FILE_SUFFIX}"
    leak_path.write_text(json.dumps(raw2), encoding="utf-8")
    leak_rep = import_genius_capsule(leak_path, repo_b)
    assert leak_rep.ok is False
    assert any("PRIVACY_LEAK" in v["code"] for v in leak_rep.violations)
    assert not (repo_b / ".ops" / "specialization" / "squads.jsonl").exists()


def test_cli_export_and_import_genius_smoke(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _populate_synthetic_repo(repo_a, consent_state="granted")
    _set_consent(repo_b, "granted")
    out_file = tmp_path / f"cli{GENIUS_CAPSULE_FILE_SUFFIX}"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])

    proc_exp = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cartridges",
            "export-genius",
            "--repo",
            str(repo_a),
            "--out",
            str(out_file),
            "--name",
            "cli-capsule",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_exp.returncode == 0, f"stderr={proc_exp.stderr}\nstdout={proc_exp.stdout}"
    exp_json = json.loads(proc_exp.stdout)
    assert exp_json["ok"] is True

    proc_imp = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cartridges",
            "import-genius",
            str(out_file),
            "--repo",
            str(repo_b),
            "--strategy",
            "union",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_imp.returncode == 0, f"stderr={proc_imp.stderr}\nstdout={proc_imp.stdout}"
    imp_json = json.loads(proc_imp.stdout)
    assert imp_json["ok"] is True
    assert imp_json["squads_added"] == 1
    assert imp_json["tablets_added"] == 2
    assert imp_json["smartscripts_added"] == 1


def test_cli_main_direct_export_and_import_genius(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.cartridges.__main__ import main

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _populate_synthetic_repo(repo_a, consent_state="granted")
    _set_consent(repo_b, "granted")
    out_file = tmp_path / f"direct-cli{GENIUS_CAPSULE_FILE_SUFFIX}"

    rc_exp = main(
        [
            "export-genius",
            "--repo",
            str(repo_a),
            "--out",
            str(out_file),
            "--name",
            "direct-cli-capsule",
            "--json",
        ]
    )
    assert rc_exp == 0
    assert out_file.is_file()
    exp_payload = json.loads(capsys.readouterr().out)
    assert exp_payload["ok"] is True
    assert exp_payload["squads_count"] == 1
    assert exp_payload["arrival_tablets_count"] == 2
    assert exp_payload["smartscripts_count"] == 1

    rc_imp = main(
        [
            "import-genius",
            str(out_file),
            "--repo",
            str(repo_b),
            "--strategy",
            "union",
            "--json",
        ]
    )
    assert rc_imp == 0
    imp_payload = json.loads(capsys.readouterr().out)
    assert imp_payload["ok"] is True
    assert imp_payload["squads_added"] == 1
    assert imp_payload["tablets_added"] == 2
    assert imp_payload["smartscripts_added"] == 1
    assert (repo_b / ".ops" / "specialization" / "squads.jsonl").is_file()
    assert (repo_b / ".ops" / "smartscripts" / "imported_templates.json").is_file()
