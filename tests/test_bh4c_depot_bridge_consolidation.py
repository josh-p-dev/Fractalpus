"""BH-4C (#9469) consolidation tests: depot CLI, canonical ssdepot_client shims, FIPS 205 PackEnvelopeV2, and depot:// dispatch."""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges import (
    ssdepot_client,
    ssdepot_v021_bridge,
    ssdepot_v030_optimizer,
    ssdepot_v030_studio,
    ssdepot_v040_adapter,
)
from fractalpus.commands import depot_cmd
from fractalpus.do_router import dispatch_do
from fractalpus.security.pqc_crypto import generate_keypair
from fractalpus.smartscripts.cross_project_compounding import (
    DEFAULT_STORE_RELPATH,
    SMARTSCRIPT_V2_SCHEMA,
)
from fractalpus.smartscripts.depot_harness_bridge import (
    PROVENANCE_INTEL_UNAVAILABLE,
    create_bus_harness_adapter,
    dispatch_depot_uri,
)
from fractalpus.smartscripts.federation_sync import (
    PACK_ENVELOPE_V2_SCHEMA,
    SIGNATURE_ALG_SLH_DSA_SHAKE_256F,
    PackEnvelopeV2,
    _compute_bundle_payload_sha256,
    export_federation_bundle,
    import_federation_bundle,
    sign_pack_envelope_v2,
    verify_federation_bundle,
    verify_pack_envelope_v2,
)
from fractalpus.smartscripts.unified_dispatcher import (
    PACK_FORMATS,
    UnifiedSmartScriptDispatcher,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_depot_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    depot_cmd.register_parser(sub)
    return parser.parse_args(argv)


def _write_pack(repo: Path, pack_id: str, *, version: str = "1.0.0") -> Path:
    store = repo / DEFAULT_STORE_RELPATH
    store.mkdir(parents=True, exist_ok=True)
    path = store / f"{pack_id}.json"
    payload = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": version,
        "status": "graduated",
        "command": ["python", "-m", "pytest"],
        "description": f"BH-4C test pack {pack_id}",
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8", newline="\n")
    return path


def _make_consent_receipt(source_repo_id: str, target_repo: str, pack_sha256: str) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_id,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_id} TO {target_repo}",
    }


def _block_smartscript_depot(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = importlib.import_module

    def _guarded_import(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot" or name.startswith("smartscript_depot."):
            raise ImportError(f"Simulated missing package: {name}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _guarded_import)


# ---------------------------------------------------------------------------
# 1. depot_cmd.py: list|run|verify, no duplicate branch, no stale v0.21
# ---------------------------------------------------------------------------


def test_depot_cmd_no_duplicate_package_contribution_and_no_stale_v021() -> None:
    src = (REPO_ROOT / "fractalpus" / "commands" / "depot_cmd.py").read_text(encoding="utf-8")
    assert "v0.21" not in src
    assert "ssdepot_v021_bridge" not in src

    tree = ast.parse(src)
    pkg_branches = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            left = node.test.left
            comparators = node.test.comparators
            if (
                isinstance(left, ast.Name)
                and left.id == "action"
                and any(
                    isinstance(c, ast.Constant) and c.value == "package-contribution"
                    for c in comparators
                )
            ):
                pkg_branches += 1
    assert pkg_branches == 1, f"Expected exactly 1 package-contribution branch, got {pkg_branches}"


def test_depot_cmd_list_run_verify_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _write_pack(tmp_path, "sample-check")

    # list
    args_list = _parse_depot_args(["depot", "list", "--store-dir", str(tmp_path / DEFAULT_STORE_RELPATH), "--json"])
    assert depot_cmd.cmd_depot(args_list) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["ok"] is True
    assert isinstance(list_out["packs"], list)
    assert list_out["count"] >= 1

    # run (depot:// routed cleanly via do_router.dispatch_do)
    monkeypatch.setattr(
        ssdepot_client,
        "run_depot_pack",
        lambda pack_id, inputs=None, *, dry_run=False, store_dir=None: {
            "ok": True,
            "pack_id": pack_id,
            "status": "dry_run" if dry_run else "ok",
            "dry_run": dry_run,
            "inputs": dict(inputs or {}),
        },
    )
    args_run = _parse_depot_args(
        ["depot", "run", "depot://demo/echo", "--input", "k=v", "--dry-run", "--json"]
    )
    assert depot_cmd.cmd_depot(args_run) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["route"] == "DEPOT_URI"
    assert run_out["status"] == "ok"
    assert run_out["depot_result"]["ok"] is True
    assert run_out["depot_result"]["dry_run"] is True

    # verify (local manifest file)
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "schema_version": SMARTSCRIPT_V2_SCHEMA,
                "id": "demo.verify",
                "name": "Demo Verify",
                "version": "1.0.0",
                "steps": [{"id": "s1", "kind": "det", "ref": "depot://test/s1", "depends_on": []}],
            }
        ),
        encoding="utf-8",
    )
    args_verify = _parse_depot_args(["depot", "verify", str(manifest_file), "--json"])
    rc_verify = depot_cmd.cmd_depot(args_verify)
    verify_out = json.loads(capsys.readouterr().out)
    assert rc_verify == 0
    assert isinstance(verify_out, dict)
    assert "verdict" in verify_out or "ok" in verify_out


def test_depot_cmd_preserves_outbound_consent_gate(capsys: pytest.CaptureFixture[str]) -> None:
    args = _parse_depot_args(["depot", "status", "--json"])
    args.depot_command = "publish"
    assert depot_cmd.cmd_depot(args) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error_type"] == "ConsentDeniedError"


# ---------------------------------------------------------------------------
# 2. All 4 ssdepot_v0* shims are thin & delegate to canonical ssdepot_client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("shim_mod", "rel_path"),
    [
        (ssdepot_v021_bridge, "fractalpus/bridges/ssdepot_v021_bridge.py"),
        (ssdepot_v030_optimizer, "fractalpus/bridges/ssdepot_v030_optimizer.py"),
        (ssdepot_v030_studio, "fractalpus/bridges/ssdepot_v030_studio.py"),
        (ssdepot_v040_adapter, "fractalpus/bridges/ssdepot_v040_adapter.py"),
    ],
)
def test_legacy_shims_are_thin_and_delegate_to_ssdepot_client(shim_mod: Any, rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 100, f"{rel_path} should be a thin shim (<= 100 LOC), got {len(lines)}"
    assert hasattr(shim_mod, "__all__")
    for symbol in shim_mod.__all__:
        assert hasattr(shim_mod, symbol), f"{rel_path} missing exported symbol {symbol}"
        if hasattr(ssdepot_client, symbol):
            if shim_mod is ssdepot_v040_adapter and symbol in {
                "get_depot_version",
                "get_depot_symbols",
                "probe_v040_capabilities",
            }:
                # Wrappers emit DeprecationWarning before delegating to ssdepot_client.
                continue
            assert getattr(shim_mod, symbol) is getattr(ssdepot_client, symbol)


def test_legacy_shims_fail_open_when_depot_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_smartscript_depot(monkeypatch)
    assert ssdepot_v021_bridge.probe_depot_capabilities()["installed"] is False
    assert ssdepot_v030_optimizer.probe_optimizer_replay_capabilities()["installed"] is False
    assert ssdepot_v030_studio.probe_studio_capability()["installed"] is False
    assert ssdepot_v040_adapter.is_depot_available() is False
    with pytest.warns(DeprecationWarning):
        assert ssdepot_v040_adapter.get_depot_version() is None


# ---------------------------------------------------------------------------
# 3. federation_sync.py FIPS 205 PackEnvelopeV2 roundtrip
# ---------------------------------------------------------------------------


def test_pack_envelope_v2_sign_and_verify_roundtrip() -> None:
    kp = generate_keypair(SIGNATURE_ALG_SLH_DSA_SHAKE_256F)
    payload = b"fractalpus:bh4c:fips205-envelope-test"

    env_dict = sign_pack_envelope_v2(payload, kp, deterministic=True)
    assert env_dict["schema_version"] == PACK_ENVELOPE_V2_SCHEMA
    assert env_dict["signature_alg"] == SIGNATURE_ALG_SLH_DSA_SHAKE_256F
    assert env_dict["key_id"] == kp.key_id

    parsed = PackEnvelopeV2.from_dict(env_dict)
    assert parsed.to_dict()["schema_version"] == PACK_ENVELOPE_V2_SCHEMA

    ok_res = verify_pack_envelope_v2(env_dict, kp.public_key, payload=payload)
    assert ok_res.ok is True

    bad_payload_res = verify_pack_envelope_v2(env_dict, kp.public_key, payload=b"tampered")
    assert bad_payload_res.ok is False

    other_kp = generate_keypair(SIGNATURE_ALG_SLH_DSA_SHAKE_256F)
    wrong_key_res = verify_pack_envelope_v2(env_dict, other_kp.public_key, payload=payload)
    assert wrong_key_res.ok is False


def test_federation_bundle_fips205_export_verify_import_roundtrip(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    bundle_path = tmp_path / "fips205_bundle.json"
    _write_pack(repo_a, "pqc_pack", version="1.0.0")

    kp = generate_keypair(SIGNATURE_ALG_SLH_DSA_SHAKE_256F)
    fixed_ts = "2027-01-01T00:00:00+00:00"
    pack_data = json.loads((repo_a / DEFAULT_STORE_RELPATH / "pqc_pack.json").read_text(encoding="utf-8"))
    from fractalpus.smartscripts.cross_project_compounding import compute_sha256_digest

    expected_body = {
        "schema_version": "smartscript.v2.federation.bundle.v1",
        "source_repo_id": "org/repo-a",
        "exported_utc": fixed_ts,
        "pack_count": 1,
        "packs": [
            {
                "pack_id": "pqc_pack",
                "skill_id": "pqc_pack",
                "version": "1.0.0",
                "relative_path": "pqc_pack.json",
                "pack_sha256": compute_sha256_digest(pack_data),
                "pack": pack_data,
            }
        ],
    }
    expected_sha = _compute_bundle_payload_sha256(expected_body)
    consent = _make_consent_receipt("org/repo-a", "org/repo-b", expected_sha)

    exp = export_federation_bundle(
        repo_a,
        output_path=bundle_path,
        source_repo_id="org/repo-a",
        target_repo="org/repo-b",
        consent_receipt=consent,
        keypair=kp,
        exported_utc=fixed_ts,
    )
    assert exp.ok is True
    assert exp.signed is True
    assert exp.signature_alg == SIGNATURE_ALG_SLH_DSA_SHAKE_256F
    assert exp.key_id == kp.key_id

    vr = verify_federation_bundle(bundle_path, public_key=kp.public_key)
    assert vr.ok is True
    assert vr.signature_alg == SIGNATURE_ALG_SLH_DSA_SHAKE_256F
    assert vr.errors == []

    # Missing key fails closed
    vr_missing = verify_federation_bundle(bundle_path)
    assert vr_missing.ok is False

    # Wrong public key fails closed
    wrong_kp = generate_keypair(SIGNATURE_ALG_SLH_DSA_SHAKE_256F)
    vr_wrong = verify_federation_bundle(bundle_path, public_key=wrong_kp.public_key)
    assert vr_wrong.ok is False

    # Import roundtrip
    imp = import_federation_bundle(bundle_path, repo_b, pqc_keyring={kp.key_id: kp.public_key})
    assert imp.verified is True
    assert imp.ok is True
    assert imp.imported_count == 1
    assert (repo_b / DEFAULT_STORE_RELPATH / "pqc_pack.json").is_file()


# ---------------------------------------------------------------------------
# 4. depot_harness_bridge live wiring in unified_dispatcher & do_router
# ---------------------------------------------------------------------------


def test_depot_harness_bridge_header_cleaned_and_wired_in_dispatcher() -> None:
    bridge_src = (REPO_ROOT / "fractalpus" / "smartscripts" / "depot_harness_bridge.py").read_text(
        encoding="utf-8"
    )
    assert "cli-only-intentional" not in bridge_src.splitlines()[0]
    assert "depot_uri" in PACK_FORMATS


def test_dispatch_depot_uri_fail_closed_privacy_and_airlock() -> None:
    bad_uri = dispatch_depot_uri("not-a-depot-uri")
    assert bad_uri["ok"] is False

    fake_secret = "sk-" + "or-v1-" + "1234567890abcdef1234"
    remote_adapter = create_bus_harness_adapter(
        is_local=False,
        runner=lambda _argv, _inp, _t: (0, "should-not-run", ""),
    )
    priv_res = dispatch_depot_uri(
        "depot://demo/task",
        inputs={"note": fake_secret},
        harness_adapter=remote_adapter,
        privacy="local_only",
    )
    assert priv_res["ok"] is False
    assert priv_res["provenance"] == PROVENANCE_INTEL_UNAVAILABLE
    assert "openai_or_openrouter_key" in priv_res["airlock_findings"]


def test_unified_dispatcher_routes_depot_uri_end_to_end() -> None:
    seen: list[tuple[str, dict[str, Any], bool]] = []

    def _runner(uri: str, inputs: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        seen.append((uri, inputs, dry_run))
        return {"ok": True, "uri": uri, "echo": inputs.get("msg", "")}

    dispatcher = UnifiedSmartScriptDispatcher(
        registry=[],
        discover_builtins=False,
        depot_runner=_runner,
    )
    receipt = dispatcher.run("depot://context/descend", {"msg": "hello"}, dry_run=True)
    assert receipt.ok is True
    assert receipt.pack_format == "depot_uri"
    assert receipt.skill_id == "depot://context/descend"
    assert seen == [("depot://context/descend", {"msg": "hello"}, True)]


def test_do_router_routes_depot_uri_within_loc_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    router_lines = (REPO_ROOT / "fractalpus" / "do_router.py").read_text(encoding="utf-8").splitlines()
    assert len(router_lines) <= 250

    monkeypatch.setattr(
        ssdepot_client,
        "run_depot_pack",
        lambda uri, inputs=None, *, dry_run=False, store_dir=None: {
            "ok": True,
            "pack_id": uri,
            "dry_run": dry_run,
        },
    )
    receipt = dispatch_do("depot://demo/ping", dry_run=True, receipt_secret="bh4c-test-key" + os.sep)
    assert receipt["route"] == "DEPOT_URI"
    assert receipt["depot_result"]["ok"] is True
    assert receipt["depot_result"]["dry_run"] is True
