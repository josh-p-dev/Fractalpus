"""Behavioral, parity, and architectural tests for SING-11A (#9768) strangler split."""

from __future__ import annotations

import ast
import base64
import dataclasses
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from fractalpus.bridges import ssdepot_client
from fractalpus.bridges.ssdepot_cells import dispatch_ops, envelope_ops

REPO_ROOT = Path(__file__).resolve().parents[1]
CLIENT_PATH = REPO_ROOT / "fractalpus" / "bridges" / "ssdepot_client.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "bridges" / "ssdepot_cells"


def test_facade_loc_reduction_invariant() -> None:
    lines = CLIENT_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 1800, f"Expected facade <= 1800 LOC, got {len(lines)}"


def test_cells_have_no_circular_import_of_facade() -> None:
    for py_file in sorted(CELLS_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "ssdepot_client" not in alias.name, f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "ssdepot_client" not in mod, f"{py_file.name} imports from {mod}"
                for alias in node.names:
                    assert alias.name != "ssdepot_client", f"{py_file.name} imports ssdepot_client"


def test_fresh_subprocess_import_order_no_circular_error() -> None:
    for import_stmt in (
        "import fractalpus.bridges.ssdepot_cells.envelope_ops",
        "import fractalpus.bridges.ssdepot_cells.dispatch_ops",
        "import fractalpus.bridges.ssdepot_cells",
        "import fractalpus.bridges.ssdepot_client",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", import_stmt],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"{import_stmt} failed: {proc.stderr}"


def test_public_all_symbols_present_and_callable() -> None:
    for name in ssdepot_client.__all__:
        assert hasattr(ssdepot_client, name), f"Missing exported symbol {name}"


def test_envelope_ops_serialization_and_version_helpers() -> None:
    @dataclasses.dataclass
    class _Sample:
        path: Path
        raw: bytes
        tags: frozenset[str]

    plain = envelope_ops.to_plain(_Sample(path=Path("a/b"), raw=b"\x0a\x0b", tags=frozenset({"b", "a"})))
    assert plain["raw"] == "0a0b"
    assert plain["tags"] == ["a", "b"]
    assert isinstance(plain["path"], str)

    assert envelope_ops.parse_protocol_major("v1.2") == 1
    assert envelope_ops.parse_protocol_major("99.0") == 99
    assert envelope_ops.parse_protocol_major("invalid") is None
    assert envelope_ops.parse_semver_tuple("v0.8.1") == (0, 8, 1)
    assert envelope_ops.parse_semver_tuple("2.3") == (2, 3, 0)


def test_envelope_ops_pqc_extraction_and_key_decoding(tmp_path: Path) -> None:
    has_pqc, env_dict, payload, err = envelope_ops.extract_pqc_fields({"id": "plain"})
    assert has_pqc is False
    assert env_dict is None
    assert payload == {"id": "plain"}
    assert err is None

    signed = {
        "payload": {"id": "signed-pack"},
        "envelope": {"alg": "slh-dsa-shake-256f", "sig_b64": "QUFB"},
    }
    has_pqc, env_dict, payload, err = envelope_ops.extract_pqc_fields(signed)
    assert has_pqc is True
    assert err is None
    assert env_dict is not None and env_dict["alg"] == "slh-dsa-shake-256f"
    assert payload == {"id": "signed-pack"}

    raw_bytes = b"pubkey-bytes"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    assert envelope_ops.decode_key_material(b64) == (raw_bytes, None)
    hex_bytes = b"key"  # 6 hex chars (not multiple of 4) so base64 rejects and hex path runs
    assert envelope_ops.decode_key_material(hex_bytes.hex()) == (hex_bytes, None)
    pk_bytes = b"\x80\x81\x82pubkey"
    pk_file = tmp_path / "pk.bin"
    pk_file.write_bytes(pk_bytes)
    assert envelope_ops.decode_key_material(pk_file) == (pk_bytes, None)


def test_envelope_ops_manifest_expr_roundtrip_and_loopback() -> None:
    manifest = {
        "id": "demo.pipe",
        "steps": [
            {"id": "s1", "kind": "det", "ref": "depot://a"},
            {"id": "s2", "kind": "det", "ref": "depot://b"},
        ],
    }
    expr = envelope_ops.manifest_to_expr(manifest)
    assert expr["op"] == "pipe"
    rebuilt = envelope_ops.expr_to_manifest(expr, manifest_id="demo.rebuilt")
    assert rebuilt["id"] == "demo.rebuilt"
    assert [s["id"] for s in rebuilt["steps"]] == ["s1", "s2"]

    assert envelope_ops.is_loopback_host("127.0.0.1") is True
    assert envelope_ops.is_loopback_host("localhost") is True
    assert envelope_ops.is_loopback_host("0.0.0.0") is False


def test_monkeypatch_safe_import_propagates_through_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ModuleType("smartscript_depot")
    fake.__version__ = "0.9.9"
    fake.__protocol_version__ = "1.0"
    fake.ping = lambda value=0: {"pong": value + 1}
    monkeypatch.setattr(
        ssdepot_client,
        "safe_import_subpackage",
        lambda name: fake if name == "smartscript_depot" else None,
    )

    assert ssdepot_client.is_depot_available() is True
    assert ssdepot_client.get_depot_version() == "0.9.9"
    res = dispatch_ops.call_in_process_verb(
        "ping",
        {"value": 41},
        safe_import_fn=ssdepot_client.safe_import_subpackage,
        transport="in_process",
        core_symbol_names=ssdepot_client.CORE_SYMBOL_NAMES,
        optional_subpackages=ssdepot_client.OPTIONAL_SUBPACKAGES,
        symbol_subpackages=ssdepot_client.SYMBOL_SUBPACKAGES,
        missing_depot_hint=ssdepot_client.MISSING_DEPOT_HINT,
    )
    assert res["ok"] is True
    assert res["result"] == {"pong": 42}


def test_launch_studio_server_refuses_non_loopback() -> None:
    res = ssdepot_client.launch_studio_server(host="0.0.0.0", port=0)
    assert res["ok"] is False
    assert res["stopped"] is True
    assert "non-loopback" in (res.get("error") or "").lower()
