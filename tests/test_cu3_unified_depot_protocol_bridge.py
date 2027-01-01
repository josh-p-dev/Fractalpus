"""Behavioral and adversarial tests for unified DepotProtocolV1Client (#8436).

Pure stdlib only — never imports ``yaml`` or third-party runtime packages.
"""

from __future__ import annotations

import sys
import warnings
from types import ModuleType

import pytest

from fractalpus.bridges import ssdepot_client, ssdepot_v040_adapter
from fractalpus.bridges.ssdepot_client import DepotProtocolV1Client


def _make_fake_depot(
    *,
    version: str = "0.8.0",
    protocol_version: str = "1.0",
    verbs: tuple[str, ...] | None = None,
) -> ModuleType:
    mod = ModuleType("smartscript_depot")
    mod.__version__ = version
    mod.__protocol_version__ = protocol_version
    if verbs is not None:
        mod.SUPPORTED_VERBS = verbs
    mod.echo = lambda message="": {"echo": message, "version": version}
    return mod


def test_in_process_negotiate_and_dispatch_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _make_fake_depot(version="0.8.0", protocol_version="v1.2", verbs=("negotiate", "echo"))
    monkeypatch.setitem(sys.modules, "smartscript_depot", fake)

    client = DepotProtocolV1Client(transport="in_process")
    neg = client.negotiate()
    assert neg["ok"] is True
    assert neg["compatible"] is True
    assert neg["protocol_version"] == "v1.2"
    assert neg["transport"] == "in_process"
    assert "echo" in neg["supported_verbs"]
    assert neg["error_kind"] is None

    res = client.dispatch("echo", {"message": "hello-depot"})
    assert res["ok"] is True
    assert res["result"] == {"echo": "hello-depot", "version": "0.8.0"}


def test_in_process_incompatible_protocol_v99_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _make_fake_depot(version="99.0.0", protocol_version="v99")
    monkeypatch.setitem(sys.modules, "smartscript_depot", fake)

    client = DepotProtocolV1Client(transport="in_process")
    neg = client.negotiate()
    assert neg["ok"] is False
    assert neg["compatible"] is False
    assert neg["error_kind"] == "incompatible_protocol"
    assert neg["protocol_version"] == "v99"
    assert "v99" in (neg["error"] or "")


def test_subprocess_negotiate_v99_fails_closed_without_keyerror() -> None:
    server_code = (
        "import json, sys; "
        "req = json.loads(sys.stdin.readline()); "
        "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], "
        "'result': {'protocol_version': 'v99', 'supported_verbs': ['negotiate']}}))"
    )
    client = DepotProtocolV1Client(
        transport="jsonrpc_subprocess",
        command=[sys.executable, "-c", server_code],
        timeout=5.0,
    )
    neg = client.negotiate()
    assert neg["ok"] is False
    assert neg["compatible"] is False
    assert neg["error_kind"] == "incompatible_protocol"
    assert neg["protocol_version"] == "v99"
    assert neg["transport"] == "jsonrpc_subprocess"


def test_subprocess_timeout_returns_structured_transport_error() -> None:
    server_code = "import time; time.sleep(10)"
    client = DepotProtocolV1Client(
        transport="jsonrpc_subprocess",
        command=[sys.executable, "-c", server_code],
        timeout=0.3,
    )
    receipt = client.call("negotiate")
    assert receipt["ok"] is False
    assert receipt["error_kind"] == "transport_error"
    assert "timed out" in (receipt["error"] or "").lower()
    assert receipt["transport"] == "jsonrpc_subprocess"


def test_subprocess_malformed_jsonrpc_returns_structured_transport_error() -> None:
    server_code = "print('not-valid-json{{{')"
    client = DepotProtocolV1Client(
        transport="jsonrpc_subprocess",
        command=[sys.executable, "-c", server_code],
        timeout=5.0,
    )
    receipt = client.negotiate()
    assert receipt["ok"] is False
    assert receipt["error_kind"] == "transport_error"
    assert "malformed" in (receipt["error"] or "").lower()


def test_subprocess_valid_jsonrpc_roundtrip() -> None:
    server_code = (
        "import json, sys; "
        "req = json.loads(sys.stdin.readline()); "
        "m = req['method']; "
        "res = {'protocol_version': '1.0', 'supported_verbs': ['negotiate', 'ping']} "
        "if m == 'negotiate' else {'pong': req['params'].get('x')}; "
        "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}))"
    )
    client = DepotProtocolV1Client(
        transport="jsonrpc_subprocess",
        command=[sys.executable, "-c", server_code],
        timeout=5.0,
    )
    neg = client.negotiate()
    assert neg["ok"] is True
    assert neg["compatible"] is True
    assert neg["protocol_version"] == "1.0"

    ping = client.call("ping", {"x": 42})
    assert ping["ok"] is True
    assert ping["result"] == {"pong": 42}


def test_v040_adapter_routes_through_client_with_deprecation_and_sterile_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ssdepot_client, "safe_import_subpackage", lambda _name: None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        report = ssdepot_v040_adapter.probe_v040_capabilities()

    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert report["installed"] is False
    assert report["calls_ssdepot"] is False
    assert isinstance(report["symbols"], dict)
    assert isinstance(report["subpackages"], dict)
    assert report["missing_hint"]

    # Ensure existing __all__ symbols remain exported.
    for symbol in (
        "CORE_SYMBOL_NAMES",
        "MISSING_DEPOT_V040_HINT",
        "OPTIONAL_SUBPACKAGES",
        "SYMBOL_SUBPACKAGES",
        "compile_and_execute_expr",
        "create_dag_executor",
        "create_depot",
        "create_pack_registry",
        "get_depot_symbols",
        "get_depot_version",
        "is_depot_available",
        "probe_v040_capabilities",
        "safe_import_subpackage",
        "verify_manifest_certificate",
    ):
        assert symbol in ssdepot_v040_adapter.__all__
