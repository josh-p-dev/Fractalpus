"""Behavioral tests for HYP-5C (#9624): live NL `fractalpus do` router & FIPS 205 fail-closed receipts."""

from __future__ import annotations

import argparse
import ast
import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import do_cmd
from fractalpus.do_router import (
    discover_routing_catalog,
    dispatch_do,
    match_goal_to_catalog,
    verify_depot_envelope,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DO_ROUTER_PATH = REPO_ROOT / "fractalpus" / "do_router.py"
DO_CMD_PATH = REPO_ROOT / "fractalpus" / "commands" / "do_cmd.py"

try:
    from smartscript_depot.verification.pqc_envelope import sign_pack_envelope
    from smartscript_depot.verification.pqc_slh_dsa import keygen as slh_keygen

    HAS_PQC = True
except ImportError:
    sign_pack_envelope = None  # type: ignore[assignment]
    slh_keygen = None  # type: ignore[assignment]
    HAS_PQC = False


def _parse_do_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    do_cmd.register_parser(sub)
    return parser.parse_args(argv)


def _signed_depot_fixture() -> tuple[dict[str, Any], dict[str, Any], bytes, str]:
    assert slh_keygen is not None and sign_pack_envelope is not None
    pub, sec = slh_keygen(alg="slh-dsa-shake-256f")
    payload: dict[str, Any] = {
        "id": "secure-verify-pack",
        "name": "Secure Verify Pack",
        "description": "Signed verification workflow for release safety checks.",
        "tags": ["verification", "release"],
    }
    env = sign_pack_envelope(
        payload,
        secret_key=sec,
        key_id="hyp5c-test-key",
        deterministic=True,
    )
    return payload, env.to_dict(), pub, base64.b64encode(pub).decode("ascii")


def test_live_cli_subprocess_dry_run_routes_dynamically() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "do", "verify before opening a PR", "--dry-run", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    for key in ("ok", "goal", "route_source", "selected_target", "pqc_verified", "dry_run", "receipt"):
        assert key in payload, f"Missing required key {key!r} in {payload}"
    assert payload["ok"] is True
    assert payload["goal"] == "verify before opening a PR"
    assert payload["dry_run"] is True
    assert payload["route_source"] in {"local_smartscript", "smartscript_depot"}
    selected = str(payload["selected_target"] or "").lower()
    assert selected and any(tok in selected for tok in ("pr", "verify"))
    assert isinstance(payload["pqc_verified"], bool)
    assert isinstance(payload["receipt"], dict)
    assert payload["receipt"].get("signature")


@pytest.mark.skipif(not HAS_PQC, reason="smartscript_depot PQC verifier not installed")
def test_tampered_depot_envelope_fails_closed_all_paths(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    payload, env_dict, pub_bytes, pub_b64 = _signed_depot_fixture()

    # 1. Valid envelope passes
    ok_ver = verify_depot_envelope(payload, env_dict, public_key=pub_bytes)
    assert ok_ver["pqc_verified"] is True
    assert ok_ver["status"] == "ok"

    # 2. Tampered payload fails closed
    tampered_payload = {**payload, "description": "TAMPERED DESCRIPTION"}
    bad_ver = verify_depot_envelope(tampered_payload, env_dict, public_key=pub_bytes)
    assert bad_ver["pqc_verified"] is False
    assert bad_ver["status"] == "verification_failed"

    # 3. Deprecated algorithm (ed25519) fails closed under pqc_strict=True
    dep_ver = verify_depot_envelope(payload, {**env_dict, "alg": "ed25519"}, public_key=pub_bytes)
    assert dep_ver["pqc_verified"] is False
    assert dep_ver["status"] == "verification_failed"

    # 4. dispatch_do("depot://...") fails closed on tampered envelope
    res_uri = dispatch_do(
        "depot://library/secure-verify-pack",
        dry_run=True,
        ops_dir=tmp_path / ".ops",
        stack_context={
            "pack_payload": tampered_payload,
            "pqc_envelope": env_dict,
            "public_key_b64": pub_b64,
        },
        receipt_secret="test-secret",
    )
    assert res_uri["pqc_verified"] is False
    assert res_uri["status"] == "verification_failed"

    # 5. CLI `do` fails closed with exit code 1 when catalog depot pack is tampered
    import fractalpus.do_router as dr_mod

    tampered_entry = {
        "id": "secure-verify-pack",
        "source": "smartscript_depot",
        "name": "Secure Verify Pack",
        "description": "TAMPERED DESCRIPTION release verification",
        "tags": ["verification", "release"],
        "ability": "secure_verify",
        "envelope": env_dict,
        "public_key_b64": pub_b64,
        "manifest": {**tampered_payload, "pqc_envelope": env_dict, "public_key_b64": pub_b64},
    }
    monkeypatch.setattr(dr_mod, "discover_routing_catalog", lambda **_kw: [tampered_entry])
    args = _parse_do_args(["do", "secure verify release", "--dry-run", "--json", "--ops-dir", str(tmp_path / ".ops")])
    rc = do_cmd.cmd_do(args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["pqc_verified"] is False
    assert out["status"] == "verification_failed"
    assert out["selected_target"] == "secure-verify-pack"

    # 6. CLI `do` succeeds (exit code 0, pqc_verified=true) when untampered
    valid_entry = {
        **tampered_entry,
        "description": payload["description"],
        "manifest": {**payload, "pqc_envelope": env_dict, "public_key_b64": pub_b64},
    }
    monkeypatch.setattr(dr_mod, "discover_routing_catalog", lambda **_kw: [valid_entry])
    args_ok = _parse_do_args(["do", "secure verify release", "--dry-run", "--json", "--ops-dir", str(tmp_path / ".ops")])
    rc_ok = do_cmd.cmd_do(args_ok)
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["ok"] is True
    assert out_ok["pqc_verified"] is True
    assert out_ok["route_source"] == "smartscript_depot"


def test_do_router_zero_hardcoded_intent_verb_lists_and_hygiene() -> None:
    src = DO_ROUTER_PATH.read_text(encoding="utf-8")
    lines = src.splitlines()
    assert len(lines) <= 250, f"do_router.py exceeded 250 LOC gate: {len(lines)}"

    tree = ast.parse(src, filename=str(DO_ROUTER_PATH))
    verb_list_names = ("VERB", "INTENT_MAP", "KEYWORD_MAP", "ROUTE_VERBS")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assert not any(tok in target.id.upper() for tok in verb_list_names), (
                        f"Forbidden hardcoded intent verb mapping: {target.id}"
                    )
        if (
            isinstance(node, (ast.Tuple, ast.List, ast.Set))
            and len(node.elts) >= 4
            and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
        ):
            vals = {str(e.value).lower() for e in node.elts}
            # Ensure no natural-language intent verb list exists
            assert not ({"verify", "open", "create", "deploy"} <= vals)

    for path in (DO_ROUTER_PATH, DO_CMD_PATH):
        text = path.read_text(encoding="utf-8")
        assert "HARD_CAP_" not in text
        assert "MAX_WORKERS" not in text
        assert "MAX_TABS" not in text


def test_graceful_fallback_when_smartscript_depot_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.bridges.ssdepot_client as ss_mod

    monkeypatch.setattr(ss_mod, "list_depot_packs", lambda **_kw: (_ for _ in ()).throw(ImportError("no depot")))
    catalog = discover_routing_catalog()
    assert any(item["source"] == "local_smartscript" for item in catalog)

    ver = verify_depot_envelope({"id": "x"}, {"alg": "slh-dsa-shake-256f"}, public_key=None)
    assert ver["pqc_verified"] is False
    assert ver["status"] == "verification_failed"


def test_match_goal_unmatched_and_plain_english_summary(capsys: pytest.CaptureFixture[str]) -> None:
    catalog = [
        {"id": "pre-pr-verify", "source": "local_smartscript", "name": "Fleet Pre-PR Verify", "description": "Verify checks before opening a PR.", "tags": ["verification"], "ability": "pre-pr-verify"},
    ]
    matched, score, suggestions = match_goal_to_catalog("completely unrelated xylophone nebula", catalog)
    assert matched is None
    assert score < 0.45
    assert isinstance(suggestions, list)

    do_cmd._print_output(
        {"route": "UNMATCHED", "status": "unmatched", "latency_ms": 1.2, "suggestions": [{"id": "pre-pr-verify", "source": "local_smartscript", "score": 0.25}]},
        as_json=False,
    )
    txt = capsys.readouterr().out
    assert "unmatched" in txt
    assert "pre-pr-verify" in txt

    do_cmd._print_output(
        {"route": "VERIFICATION_FAILED", "status": "verification_failed", "error": "SIGNATURE_INVALID", "latency_ms": 0.8},
        as_json=False,
    )
    txt_fail = capsys.readouterr().out
    assert "verification_failed" in txt_fail
    assert "SIGNATURE_INVALID" in txt_fail
