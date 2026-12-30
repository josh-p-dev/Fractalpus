"""Behavioral tests for the Autonomous Vision-Motor Skill Compiler (P15-2).

Covers:
- Valid hardware-only multi-step trajectory compilation -> signed StaticProofCertificateV1.
- Digest and HMAC-SHA256 signature verification (intact vs. tampered packs & wrong key).
- Fail-closed deopt_policy validation (missing, empty, missing triggers, missing fallback_action).
- Fail-closed Canon Law 1 purity enforcement (exit code 3) across all forbidden shortcut
  families and non-hardware backends.
- Sterile fallback when smartscript-depot is absent AND clean integration when available.
- Publish & inspect round-trip to a temporary depot directory (pack.json + index.json).
- Live CLI entrypoint invocation via fractalpus.commands.discover_commands() + argparse.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands import skill_pack_compiler as spc
from fractalpus.ghost_hands.skill_pack_compiler import (
    CERTIFICATE_SCHEMA_VERSION,
    DEFAULT_SIGNING_KEY,
    INPUT_PURITY_EXIT_CODE,
    SKILL_PACK_SCHEMA_VERSION,
    SkillPackCompileError,
    SkillPackPurityError,
    compile_skill_pack,
    inspect_skill_pack,
    publish_skill_pack,
    verify_skill_pack,
)


def _valid_deopt_policy() -> dict[str, Any]:
    return {
        "triggers": ["pixel_drift_gt_0.15", "window_focus_lost", "modal_dialog_detected"],
        "fallback_action": "pause_and_reground_via_jev_vision",
        "max_retries": 2,
    }


def _valid_trajectory() -> dict[str, Any]:
    return {
        "pack_id": "blender-extrude-bevel-v1",
        "name": "Blender Extrude & Bevel",
        "target_app": "blender",
        "deopt_policy": _valid_deopt_policy(),
        "steps": [
            {"action": "mouse_move", "backend": "sendinput", "x": 640, "y": 420},
            {"action": "mouse_click", "backend": "sendinput", "button": "left", "x": 640, "y": 420},
            {"action": "key_press", "backend": "sendinput", "key": "e"},
            {"action": "mouse_drag", "backend": "sendinput", "x": 640, "y": 320},
            {"action": "key_chord", "backend": "sendinput", "keys": ["ctrl", "b"]},
            {"action": "mouse_scroll", "backend": "sendinput", "delta": 3},
            {"action": "mouse_click", "backend": "sendinput", "button": "left", "x": 640, "y": 320},
        ],
    }


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    specs = discover_commands()
    assert "gh-skill-compile" in specs, "gh-skill-compile must self-register via discover_commands()"
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    specs["gh-skill-compile"].register_parser(subparsers)
    args = parser.parse_args(argv)
    rc = args.func(args)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


class TestCompileAndVerify:
    def test_compile_valid_hardware_trajectory_produces_signed_certificate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(
            _valid_trajectory(),
            signing_key="test-key-alpha",
            metadata={"author": "p15-2-verifier"},
        )

        assert pack["schema_version"] == SKILL_PACK_SCHEMA_VERSION
        assert pack["pack_id"] == "blender-extrude-bevel-v1"
        assert pack["target_app"] == "blender"
        assert pack["trajectory"]["step_count"] == 7
        assert pack["deopt_policy"] == _valid_deopt_policy()

        cert = pack["certificate"]
        assert cert["schema_version"] == CERTIFICATE_SCHEMA_VERSION
        assert cert["signature_algorithm"] == "hmac-sha256"
        assert cert["verified"] is True
        assert cert["verdict"] == "ALIGNED"
        assert cert["deopt_policy_present"] is True
        assert cert["canon_law_1_purity"] == {
            "verified": True,
            "hardware_step_count": 7,
            "shortcut_bypass_detected": False,
        }

        # Independently verify SHA-256 digest and HMAC-SHA256 signature.
        unsigned = {
            "schema_version": pack["schema_version"],
            "pack_id": pack["pack_id"],
            "name": pack["name"],
            "target_app": pack["target_app"],
            "manifest": pack["manifest"],
            "trajectory": pack["trajectory"],
            "deopt_policy": pack["deopt_policy"],
            "metadata": pack["metadata"],
        }
        canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        expected_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        expected_sig = hmac.new(
            b"test-key-alpha",
            expected_digest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        assert cert["manifest_digest_sha256"] == expected_digest
        assert cert["signature"] == expected_sig

        result = verify_skill_pack(pack, signing_key="test-key-alpha")
        assert result.ok is True
        assert result.exit_code == 0
        assert result.digest_valid is True
        assert result.signature_valid is True
        assert result.purity_valid is True
        assert result.deopt_policy_valid is True
        assert result.violations == ()

    def test_verify_fails_on_modified_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory())
        tampered = copy.deepcopy(pack)
        tampered["trajectory"]["steps"][0]["x"] = 999

        result = verify_skill_pack(tampered)
        assert result.ok is False
        assert result.exit_code == 1
        assert result.digest_valid is False
        assert result.signature_valid is False
        assert "DIGEST_MISMATCH" in result.violations
        assert "SIGNATURE_MISMATCH" in result.violations

    def test_verify_fails_on_modified_deopt_policy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory())
        tampered = copy.deepcopy(pack)
        tampered["deopt_policy"]["fallback_action"] = "ignore_and_continue"

        result = verify_skill_pack(tampered)
        assert result.ok is False
        assert result.exit_code == 1
        assert result.digest_valid is False
        assert "DIGEST_MISMATCH" in result.violations

    def test_verify_fails_on_tampered_digest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory())
        tampered = copy.deepcopy(pack)
        tampered["certificate"]["manifest_digest_sha256"] = "0" * 64

        result = verify_skill_pack(tampered)
        assert result.ok is False
        assert result.digest_valid is False
        assert "DIGEST_MISMATCH" in result.violations

    def test_verify_fails_on_tampered_signature(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory())
        tampered = copy.deepcopy(pack)
        tampered["certificate"]["signature"] = "f" * 64

        result = verify_skill_pack(tampered)
        assert result.ok is False
        assert result.digest_valid is True
        assert result.signature_valid is False
        assert "SIGNATURE_MISMATCH" in result.violations

    def test_verify_fails_with_wrong_signing_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory(), signing_key="key-one")

        result = verify_skill_pack(pack, signing_key="key-two")
        assert result.ok is False
        assert result.digest_valid is True
        assert result.signature_valid is False
        assert "SIGNATURE_MISMATCH" in result.violations


class TestDeoptPolicyFailClosed:
    @pytest.mark.parametrize(
        ("bad_policy", "expected_violation"),
        [
            (None, "MISSING_DEOPT_POLICY"),
            ({}, "MISSING_DEOPT_POLICY"),
            ({"fallback_action": "abort"}, "MISSING_DEOPT_TRIGGERS"),
            ({"triggers": [], "fallback_action": "abort"}, "MISSING_DEOPT_TRIGGERS"),
            ({"triggers": ["focus_lost"]}, "MISSING_DEOPT_FALLBACK"),
            ({"triggers": ["focus_lost"], "fallback_action": "   "}, "MISSING_DEOPT_FALLBACK"),
        ],
    )
    def test_compile_rejects_missing_or_invalid_deopt_policy(
        self,
        bad_policy: Any,
        expected_violation: str,
    ) -> None:
        traj = _valid_trajectory()
        if bad_policy is None:
            traj.pop("deopt_policy", None)
        else:
            traj["deopt_policy"] = bad_policy

        with pytest.raises(SkillPackCompileError) as exc_info:
            compile_skill_pack(traj)

        assert exc_info.value.exit_code == 1
        assert expected_violation in exc_info.value.violations


class TestCanonLaw1Purity:
    @pytest.mark.parametrize(
        "shortcut_payload",
        [
            {"command": "blender --background --python render_scene.py"},
            {"note": "import bpy; bpy.ops.mesh.primitive_cube_add()"},
            {"command": "fluidsynth -ni soundfont.sf2 song.mid -F out.wav"},
            {"command": "reaper -renderproject session.rpp"},
            {"note": "urllib.request.urlopen('https://example.com/file.zip')"},
            {"command": "curl -fsSL https://example.com/asset.png -o asset.png"},
            {"note": "cdp.send('Runtime.evaluate', {'expression': 'document.click()'})"},
            {"note": "PostMessage(hwnd, WM_SETTEXT, 0, 'hello')"},
            {"note": "daw_osc_midi_driver osc_bypass('/track/1/volume', 0.8)"},
            {"note": "rpc_bypass invoke_remote_action('render')"},
        ],
    )
    def test_rejects_every_forbidden_shortcut_family(
        self, shortcut_payload: dict[str, str]
    ) -> None:
        traj = _valid_trajectory()
        traj["steps"][0].update(shortcut_payload)

        with pytest.raises(SkillPackPurityError) as exc_info:
            compile_skill_pack(traj)

        assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3
        assert exc_info.value.verdict.ok is False

    @pytest.mark.parametrize("bad_backend", ["mock", "cdp", "bpy"])
    def test_rejects_non_hardware_backends(self, bad_backend: str) -> None:
        traj = _valid_trajectory()
        traj["steps"][1]["backend"] = bad_backend

        with pytest.raises(SkillPackPurityError) as exc_info:
            compile_skill_pack(traj)

        assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3
        assert "INVALID_HARDWARE_BACKEND" in exc_info.value.verdict.violations


class TestSmartScriptDepotIntegrationAndFallback:
    def test_sterile_fallback_when_ssdepot_absent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)

        pack = compile_skill_pack(_valid_trajectory())
        assert pack["certificate"]["calls_ssdepot"] is False
        assert pack["certificate"]["fallback_mode"] == "sterile_fallback"
        assert "ssdepot_certificate" not in pack["certificate"]

        verified = verify_skill_pack(pack)
        assert verified.ok is True
        assert verified.calls_ssdepot is False
        assert verified.fallback_mode == "sterile_fallback"

        published = publish_skill_pack(pack, tmp_path / "depot")
        assert published.ok is True
        assert published.calls_ssdepot is False
        assert published.fallback_mode == "sterile_fallback"

    def test_clean_integration_when_ssdepot_available(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[str] = []

        def fake_verify_manifest_certificate(manifest: dict[str, Any]) -> dict[str, Any]:
            calls.append(f"verify:{manifest['id']}")
            return {
                "calls_ssdepot": True,
                "certificate": {
                    "schema": "StaticProofCertificateV1",
                    "manifest_id": manifest["id"],
                    "status": "verified",
                },
            }

        def fake_create_pack_registry(*, roots: list[Path], include_defaults: bool = False) -> dict[str, Any]:
            calls.append(f"registry:{len(roots)}:{include_defaults}")
            return {"roots": [str(r) for r in roots]}

        def fake_create_depot(
            *, registry: Any, roots: list[Path], verify: bool = False
        ) -> dict[str, Any]:
            calls.append(f"depot:{len(roots)}:{verify}")
            return {"registry": registry, "roots": [str(r) for r in roots]}

        monkeypatch.setattr(spc, "is_depot_available", lambda: True)
        monkeypatch.setattr(spc, "verify_manifest_certificate", fake_verify_manifest_certificate)
        monkeypatch.setattr(spc, "create_pack_registry", fake_create_pack_registry)
        monkeypatch.setattr(spc, "create_depot", fake_create_depot)

        pack = compile_skill_pack(_valid_trajectory())
        assert pack["certificate"]["calls_ssdepot"] is True
        assert pack["certificate"]["fallback_mode"] == "ssdepot_v040"
        assert pack["certificate"]["ssdepot_certificate"]["status"] == "verified"

        verified = verify_skill_pack(pack)
        assert verified.ok is True
        assert verified.calls_ssdepot is True
        assert verified.fallback_mode == "ssdepot_v040"

        published = publish_skill_pack(pack, tmp_path / "depot")
        assert published.ok is True
        assert published.calls_ssdepot is True
        assert published.fallback_mode == "ssdepot_v040"
        assert "registry:1:False" in calls
        assert "depot:1:False" in calls


class TestPublishAndInspectRoundTrip:
    def test_publish_and_inspect_round_trip(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)
        pack = compile_skill_pack(_valid_trajectory())
        depot_dir = tmp_path / "skill_depot"

        pub = publish_skill_pack(pack, depot_dir)
        assert pub.ok is True
        assert pub.pack_id == "blender-extrude-bevel-v1"

        pack_file = depot_dir / "blender-extrude-bevel-v1" / "pack.json"
        index_file = depot_dir / "index.json"
        assert pack_file.is_file()
        assert index_file.is_file()

        index_data = json.loads(index_file.read_text(encoding="utf-8"))
        assert index_data["schema_version"] == "skill_pack_depot_index.v1"
        assert "blender-extrude-bevel-v1" in index_data["packs"]
        assert (
            index_data["packs"]["blender-extrude-bevel-v1"]["manifest_digest_sha256"]
            == pack["certificate"]["manifest_digest_sha256"]
        )

        # Inspect both the pack directory and the pack.json file directly.
        report_dir = inspect_skill_pack(depot_dir / "blender-extrude-bevel-v1")
        assert report_dir["pack_id"] == "blender-extrude-bevel-v1"
        assert report_dir["step_count"] == 7
        assert report_dir["verification"]["ok"] is True
        assert report_dir["verification"]["exit_code"] == 0

        report_file = inspect_skill_pack(pack_file)
        assert report_file["pack_id"] == report_dir["pack_id"]
        assert report_file["verification"]["ok"] is True


class TestLiveCliEntrypoint:
    def test_cli_compile_verify_publish_inspect_and_purity_exit_3(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(spc, "is_depot_available", lambda: False)

        traj_path = tmp_path / "trajectory.json"
        traj_path.write_text(json.dumps(_valid_trajectory()), encoding="utf-8")
        pack_out = tmp_path / "compiled_pack.json"
        depot_dir = tmp_path / "cli_depot"

        # 1. compile
        rc, out, _ = _run_cli(
            [
                "gh-skill-compile",
                "compile",
                "--input",
                str(traj_path),
                "--output",
                str(pack_out),
                "--signing-key",
                DEFAULT_SIGNING_KEY,
                "--json",
            ],
            capsys,
        )
        assert rc == 0
        compile_payload = json.loads(out)
        assert compile_payload["ok"] is True
        assert compile_payload["pack_id"] == "blender-extrude-bevel-v1"
        assert pack_out.is_file()

        # 2. verify
        rc, out, _ = _run_cli(
            ["gh-skill-compile", "verify", "--pack", str(pack_out), "--json"],
            capsys,
        )
        assert rc == 0
        verify_payload = json.loads(out)
        assert verify_payload["ok"] is True
        assert verify_payload["digest_valid"] is True
        assert verify_payload["signature_valid"] is True
        assert verify_payload["purity_valid"] is True
        assert verify_payload["deopt_policy_valid"] is True

        # 3. publish
        rc, out, _ = _run_cli(
            [
                "gh-skill-compile",
                "publish",
                "--pack",
                str(pack_out),
                "--depot",
                str(depot_dir),
                "--json",
            ],
            capsys,
        )
        assert rc == 0
        publish_payload = json.loads(out)
        assert publish_payload["ok"] is True
        assert Path(publish_payload["pack_path"]).is_file()
        assert (depot_dir / "index.json").is_file()

        # 4. inspect
        rc, out, _ = _run_cli(
            [
                "gh-skill-compile",
                "inspect",
                "--pack",
                str(depot_dir / "blender-extrude-bevel-v1"),
                "--json",
            ],
            capsys,
        )
        assert rc == 0
        inspect_payload = json.loads(out)
        assert inspect_payload["pack_id"] == "blender-extrude-bevel-v1"
        assert inspect_payload["step_count"] == 7
        assert inspect_payload["verification"]["ok"] is True

        # 5. purity rejection -> exit code 3
        bad_traj = _valid_trajectory()
        bad_traj["steps"][0]["command"] = "blender --background --python hack.py"
        bad_traj_path = tmp_path / "bad_trajectory.json"
        bad_traj_path.write_text(json.dumps(bad_traj), encoding="utf-8")

        rc, out, _ = _run_cli(
            [
                "gh-skill-compile",
                "compile",
                "--input",
                str(bad_traj_path),
                "--output",
                str(tmp_path / "should_not_exist.json"),
                "--json",
            ],
            capsys,
        )
        assert rc == INPUT_PURITY_EXIT_CODE == 3
        err_payload = json.loads(out)
        assert err_payload["ok"] is False
        assert err_payload["exit_code"] == 3
        assert not (tmp_path / "should_not_exist.json").exists()
