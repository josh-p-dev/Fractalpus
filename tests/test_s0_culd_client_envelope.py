"""Behavioral tests for S0 culd v1 envelope, loopback rail, tier aliasing, binary checks, and Rev-28."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from fractalpus.cul.culd_client import (
    CULD_RPC_VERSION,
    JSONL_PROTOCOL_VERSION,
    CuldClient,
    CuldError,
    _redact_user_paths as redact_culd_paths,
)
from fractalpus.cul.desktop_matrix import (
    DesktopCapture,
    DesktopLease,
    DesktopMatrix,
    DesktopTier,
    InputActionKind,
    InputActionSpec,
    _redact_user_paths as redact_matrix_paths,
    compute_binary_sha256,
    find_cul_binary,
    normalize_desktop_tier,
    verify_cul_binary,
)
from fractalpus.cul.errors import BridgeBackpressureError
from fractalpus.cul.native_bridge import (
    DEFAULT_MAX_PENDING,
    NativeBridge,
    encode_frame,
    normalize_desktop_tier as bridge_normalize_desktop_tier,
)


def _start_loopback_server(
    handler: Callable[[dict[str, Any]], str],
) -> tuple[int, list[dict[str, Any]], threading.Thread]:
    """Start a single-request loopback TCP JSONL server and capture received envelopes."""
    received: list[dict[str, Any]] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                reader = conn.makefile("r", encoding="utf-8", newline="\n")
                line = reader.readline()
                if line:
                    req = json.loads(line)
                    received.append(req)
                    conn.sendall((handler(req) + "\n").encode("utf-8"))
        finally:
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, received, thread


def test_culd_rpc_v1_constants_and_envelope_parity() -> None:
    assert CULD_RPC_VERSION == 1
    assert isinstance(JSONL_PROTOCOL_VERSION, str) and JSONL_PROTOCOL_VERSION

    for kw in ({"op": "status"}, {"method": "status"}):
        port, received, thread = _start_loopback_server(
            lambda req: json.dumps({"v": 1, "id": req["id"], "ok": True, "result": {"rev": 7}})
        )
        with CuldClient(host="127.0.0.1", port=port) as client:
            reply = client.send_json_rpc(params={"a": 1}, **kw)
        thread.join(timeout=2)
        assert reply["ok"] is True
        assert len(received) == 1
        env = received[0]
        assert env["v"] == 1
        assert isinstance(env["id"], (int, str))
        assert env["op"] == "status"
        assert env["params"] == {"a": 1}
        assert "version" not in env
        assert "method" not in env


def test_culd_call_v1_unwraps_and_fails_closed() -> None:
    port, _, thread = _start_loopback_server(
        lambda req: json.dumps({"v": 1, "id": req["id"], "ok": True, "result": {"k": "v"}})
    )
    with CuldClient(host="127.0.0.1", port=port) as client:
        assert client.call_v1("ping", {"x": 1}) == {"k": "v"}
    thread.join(timeout=2)

    bad_replies = [
        lambda req: json.dumps({"v": 1, "id": req["id"], "ok": False, "error": "boom"}),
        lambda req: json.dumps({"v": 1, "id": req["id"], "ok": True, "error": "err", "result": {}}),
        lambda req: json.dumps({"v": 1, "id": 999, "ok": True, "result": {}}),
        lambda req: json.dumps({"v": 2, "id": req["id"], "ok": True, "result": {}}),
        lambda req: json.dumps({"v": True, "id": req["id"], "ok": True, "result": {}}),
        lambda req: json.dumps({"v": "1.0", "id": req["id"], "ok": True, "result": {}}),
        lambda req: json.dumps({"v": 1, "id": req["id"], "ok": True, "result": "not-a-dict"}),
        lambda _req: "{malformed json",
    ]
    for make_reply in bad_replies:
        port, _, thread = _start_loopback_server(make_reply)
        with CuldClient(host="127.0.0.1", port=port) as client:
            with pytest.raises(CuldError):
                client.call_v1("status")
        thread.join(timeout=2)

    with pytest.raises(ValueError, match="conflicting"):
        CuldClient(host="127.0.0.1", port=1).send_json_rpc(method="a", op="b")


def test_culd_loopback_only_tcp_host_rail() -> None:
    for bad_host in ("0.0.0.0", "192." + "168.1.5", "example.com"):
        with pytest.raises(CuldError):
            CuldClient(host=bad_host, port=1)

    for good_host in ("127.0.0.1", "localhost", "::1"):
        client = CuldClient(host=good_host, port=1)
        assert client.host == good_host

    pipe_client = CuldClient(host="example.com", port=0, pipe_path=r"\\.\pipe\fractalpus-test")
    assert pipe_client.pipe_path is not None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("watchable_vd", DesktopTier.WATCHABLE_OS_DESKTOP),
        ("WATCHABLE", DesktopTier.WATCHABLE_OS_DESKTOP),
        ("tier2", DesktopTier.WATCHABLE_OS_DESKTOP),
        ("isolated", DesktopTier.ISOLATED_HDESK),
        ("hdesk", DesktopTier.ISOLATED_HDESK),
        ("tier1", DesktopTier.ISOLATED_HDESK),
        ("foreground", DesktopTier.FOREGROUND_COPILOT),
        ("copilot", DesktopTier.FOREGROUND_COPILOT),
        ("tier3", DesktopTier.FOREGROUND_COPILOT),
    ],
)
def test_canonical_tier_normalization(raw: str, expected: DesktopTier) -> None:
    assert normalize_desktop_tier(raw) is expected
    assert bridge_normalize_desktop_tier(raw) is expected


def test_canonical_tier_serialization_and_rejection() -> None:
    with pytest.raises(ValueError):
        normalize_desktop_tier("not_a_real_tier")

    lease = DesktopLease(desktop_name="d1", tier="watchable_vd")  # type: ignore[arg-type]
    assert lease.to_dict()["tier"] == "watchable_os_desktop"

    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=10,
        tier="watchable_vd",  # type: ignore[arg-type]
        x=1,
        y=2,
    )
    assert spec.to_dict()["tier"] == "watchable_os_desktop"

    class _StubCuld:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def call_v1(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((op, dict(params)))
            return {
                "ok": True,
                "action": params["action"],
                "mode": params["mode"],
                "hwnd": params["hwnd"],
                "dispatched": True,
            }

    culd = _StubCuld()
    matrix = DesktopMatrix(culd_client=culd)  # type: ignore[arg-type]
    receipt = matrix.dispatch_input(spec)
    assert receipt.tier == "watchable_os_desktop"

    bridge = NativeBridge(allowed_origins=["https://example.test"])
    bridge_res = bridge.call_desktop_matrix(
        "dispatch_input",
        {"spec": {"action": "left_click", "hwnd": 10, "tier": "watchable_vd", "x": 1, "y": 2}},
        origin="https://example.test",
        desktop_matrix=matrix,
    )
    assert bridge_res["tier"] == "watchable_os_desktop"


def test_enriched_capture_and_uia_metadata() -> None:
    cap = DesktopCapture(
        hwnd=42,
        width=100,
        height=50,
        pixel_hash="abc",
        byte_len=200,
        backend="printwindow",
        non_zero_pixels=10,
        non_black_rgb_pixels=8,
        output_png_path="out/frame.png",
    )
    assert DesktopCapture.from_dict(cap.to_dict()) == cap

    recorded: list[tuple[str, dict[str, Any]]] = []

    class _StubCuld:
        def call_v1(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
            recorded.append((op, dict(params)))
            if op == "desktop_capture":
                return cap.to_dict()
            return {
                "elements": [{"name": "OK", "automation_id": "btn", "control_type": "Button", "hwnd": 42}],
                "uia_fallback_used": True,
                "uia_fallback_reason": "timeout",
                "uia_timeout_ms": 250,
            }

    matrix = DesktopMatrix(culd_client=_StubCuld())  # type: ignore[arg-type]
    got = matrix.capture_desktop_window("d1", 42, output_png_path="out/frame.png")
    assert got.output_png_path == "out/frame.png"
    assert recorded[-1] == ("desktop_capture", {"desktop_name": "d1", "hwnd": 42, "output_png_path": "out/frame.png"})

    meta = matrix.probe_desktop_uia_with_metadata("d1", 42)
    assert len(meta["elements"]) == 1
    assert meta["uia_fallback_used"] is True
    assert meta["uia_fallback_reason"] == "timeout"
    assert meta["uia_timeout_ms"] == 250
    assert "max_elements" not in recorded[-1][1]

    elems = matrix.probe_desktop_uia("d1", 42)
    assert len(elems) == 1
    assert "max_elements" not in recorded[-1][1]


def test_find_cul_binary_alias_and_freshest_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    lad = tmp_path / "lad"
    cargo_dir = tmp_path / "cargo"

    cli_path = tmp_path / "env_cli" / "cul_cli.exe"
    alias_path = tmp_path / "env_alias" / "cul_cli.exe"
    stale_lad_bin = lad / "fractalpus" / "bin" / "cul_cli.exe"
    rel_cargo = cargo_dir / "release" / "cul_cli.exe"
    rel_lad = lad / "fractalpus-cargo-target" / "release" / "cul_cli.exe"
    rel_repo = repo / "crates" / "fractalpus-cul" / "target" / "release" / "cul_cli.exe"

    for idx, p in enumerate((cli_path, alias_path, stale_lad_bin, rel_cargo, rel_lad, rel_repo)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"bin")
        os.utime(p, (1000 + idx * 10, 1000 + idx * 10))

    monkeypatch.setenv("LOCALAPPDATA", str(lad))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(cargo_dir))
    monkeypatch.setattr(shutil, "which", lambda _n: None)

    monkeypatch.delenv("FRACTALPUS_CUL_CLI_PATH", raising=False)
    monkeypatch.setenv("FRACTALPUS_CUL_BIN", str(alias_path))
    assert find_cul_binary("cul_cli", repo_root=repo) == alias_path

    monkeypatch.setenv("FRACTALPUS_CUL_CLI_PATH", str(cli_path))
    assert find_cul_binary("cul_cli", repo_root=repo) == cli_path

    monkeypatch.delenv("FRACTALPUS_CUL_CLI_PATH", raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
    assert find_cul_binary("cul_cli", repo_root=repo) == rel_repo
    os.utime(rel_lad, (5000, 5000))
    assert find_cul_binary("cul_cli", repo_root=repo) == rel_lad
    os.utime(rel_cargo, (6000, 6000))
    assert find_cul_binary("cul_cli", repo_root=repo) == rel_cargo


def test_verify_cul_binary_and_path_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_path = tmp_path / "cul_cli.exe"
    payload = b"fractalpus-cul-binary"
    bin_path.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    assert compute_binary_sha256(bin_path) == expected

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["cul_cli"], 0, "cul_cli 0.1.0\n", ""),
    )
    ok_receipt = verify_cul_binary(bin_path, expected_sha256=expected)
    assert ok_receipt.ok is True
    assert ok_receipt.sha256 == expected

    bad_sha = verify_cul_binary(bin_path, expected_sha256="0" * 64)
    assert bad_sha.ok is False

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["cul_cli"], 2, "", "failed"),
    )
    bad_rc = verify_cul_binary(bin_path, expected_sha256=expected)
    assert bad_rc.ok is False

    samples = [
        r"err at C:\Us" + r"ers\example_user\AppData\Local\cul.exe",
        "err at /Us" + "ers/example_user/bin/cul",
        "err at /ho" + "me/example_user/bin/cul",
    ]
    for fn in (redact_culd_paths, redact_matrix_paths):
        for s in samples:
            assert "example_user" not in fn(s)


def test_native_bridge_default_max_pending_unlimited_and_explicit_limit() -> None:
    assert DEFAULT_MAX_PENDING is None

    def _slow_handler(_frame: bytes) -> bytes:
        time.sleep(0.05)
        return encode_frame({"ok": True})

    open_bridge = NativeBridge(
        allowed_origins=["https://example.test"],
        transport_handler=_slow_handler,
    )
    assert open_bridge.max_pending is None
    errors: list[Exception] = []

    def _invoke(b: NativeBridge) -> None:
        try:
            b.call("ping", {}, origin="https://example.test")
        except Exception as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    threads = [threading.Thread(target=_invoke, args=(open_bridge,)) for _ in range(36)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []

    capped = NativeBridge(
        allowed_origins=["https://example.test"],
        max_pending=2,
        transport_handler=_slow_handler,
    )
    cap_errors: list[Exception] = []

    def _invoke_capped() -> None:
        try:
            capped.call("ping", {}, origin="https://example.test")
        except Exception as exc:
            cap_errors.append(exc)

    t1 = threading.Thread(target=_invoke_capped)
    t2 = threading.Thread(target=_invoke_capped)
    t1.start()
    t2.start()
    time.sleep(0.01)
    with pytest.raises(BridgeBackpressureError):
        capped.call("ping", {}, origin="https://example.test")
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert cap_errors == []

    for bad_max in (0, -1, True):
        with pytest.raises(ValueError):
            NativeBridge(allowed_origins=["https://example.test"], max_pending=bad_max)
