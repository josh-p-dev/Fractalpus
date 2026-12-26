"""Wave-1 Lane 1A (#2293 / #2317): Fractalpus Blood v0.0.23 Effect Kernel Verification Suite.

Four verification pillars (zero mock tautologies, zero @pytest.mark.skip decorator stubs):
  1. Static Safety & 10 Hazard-Guard Audits (package manifest, zero unsafe/bsqlite/tls/unseeded maps,
     10 canonical services + linear TierBToken, culd-ipc v1 protocol parity).
  2. Live Blood v0.0.23 Compiler, Lint & Zero-Mock Test Suite Gate (isolated --db + cache prune).
  3. Real Automated Negative-Compilation Proofs (Neg-1..Neg-5 via staged workspace.blood + .Path dep).
  4. Live Loopback TCP culd-ipc v1 Wire Parity Proof (real socketserver.TCPServer, zero mocks).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
KERNEL_DIR = REPO_ROOT / "fractalpus-native" / "kernel"
CULD_RS_PATH = REPO_ROOT / "crates" / "fractalpus-cul" / "src" / "bin" / "culd.rs"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")

CANONICAL_SERVICES: tuple[str, ...] = (
    "Clock",
    "FsRead",
    "FsWrite",
    "InboxSpool",
    "PolicyAudit",
    "ShiftRegistry",
    "LedgerRpc",
    "TierA_Actuate",
    "TierB_Confirm",
    "CuldTransport",
)

EXISTING_CULD_OPS: tuple[str, ...] = (
    "ping",
    "status",
    "snapshot",
    "upsert_surface",
    "router_status",
    "route_action",
    "desktop_capabilities",
    "desktop_create",
    "desktop_spawn",
    "desktop_windows",
    "desktop_capture",
    "desktop_uia_probe",
    "input_dispatch",
    "desktop_close",
    "shutdown",
)

L1_M5_CULD_OPS: tuple[str, ...] = (
    "tier_contract_info",
    "tier_a_actuate",
    "tier_b_confirm",
    "tier_b_actuate",
    "tier_b_revoke",
    "perception_batch_diff",
    "axtree_delta",
)

L1_M5_ERROR_CODES: tuple[str, ...] = (
    "human_denied:explicit_confirmation_required",
    "anti_bot_bypass_forbidden",
    "privacy_violation",
    "kill_switch_engaged",
    "tier_b_required",
    "tier_b_token_replayed",
)


# ---------------------------------------------------------------------------
# Helpers & Discovery
# ---------------------------------------------------------------------------


def _find_blood_bin() -> Path | None:
    """Locate the Blood v0.0.23 compiler binary without assuming a fixed install path."""
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate
    which_bin = shutil.which("blood")
    if which_bin:
        candidate = Path(which_bin)
        if candidate.is_file():
            return candidate
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _require_blood_bin() -> Path:
    """Return the Blood binary path or skip at runtime when unavailable."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")
    return blood_bin


def _prune_blood_cache(blood_bin: Path, db_dir: Path) -> None:
    """Prune Blood's compiler cache for an isolated DB directory (never runs `blood doctor`)."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    db_dir: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Execute a Blood CLI command with guaranteed cache pruning in `finally:`."""
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [str(blood_bin), *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        _prune_blood_cache(blood_bin, db_dir)


def _stage_workspace_consumer(
    tmp_path: Path,
    name: str,
    main_source: str,
    caps: list[str],
) -> Path:
    """Stage a temporary Blood workspace containing a copy of `fractalpus_kernel` and a consumer package."""
    ws_dir = tmp_path / "ws"
    ws_kernel = ws_dir / "kernel"
    ws_consumer = ws_dir / name

    if ws_kernel.exists():
        shutil.rmtree(ws_kernel)
    if ws_consumer.exists():
        shutil.rmtree(ws_consumer)

    ws_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(KERNEL_DIR, ws_kernel)
    ws_consumer.mkdir(parents=True, exist_ok=True)

    (ws_dir / "workspace.blood").write_text(
        f'Workspace {{\n    members: ["kernel", "{name}"]\n}}\n',
        encoding="utf-8",
    )

    caps_literal = ", ".join(caps)
    (ws_consumer / "package.blood").write_text(
        (
            "Package {\n"
            f'    name: "{name}"\n'
            '    version: "0.1.0"\n'
            f'    entry: "{name}.main"\n'
            f"    caps: [{caps_literal}]\n"
            '    deps: [Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" } }]\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (ws_consumer / "main.blood").write_text(main_source, encoding="utf-8")
    return ws_consumer


def _strip_line_comments(text: str) -> str:
    """Strip `//` line comments while preserving `//` inside double-quoted string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut_idx: int | None = None
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "/" and i + 1 < n and line[i + 1] == "/":
                    cut_idx = i
                    break
            i += 1
        out_lines.append(line if cut_idx is None else line[:cut_idx])
    return "\n".join(out_lines)


def _kernel_blood_files() -> list[Path]:
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"
    files = sorted(KERNEL_DIR.rglob("*.blood"))
    assert files, f"No .blood files found under {KERNEL_DIR}"
    return files


def _read_all_kernel_code_stripped() -> dict[Path, str]:
    return {
        path: _strip_line_comments(path.read_text(encoding="utf-8"))
        for path in _kernel_blood_files()
    }


# ---------------------------------------------------------------------------
# Pillar 1: Static Safety & 10 Hazard-Guard Audits
# ---------------------------------------------------------------------------


def test_kernel_manifest_and_caps_empty() -> None:
    """`fractalpus-native/kernel/package.blood` must declare `fractalpus_kernel` and `caps: []`."""
    manifest_path = KERNEL_DIR / "package.blood"
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"
    content = _strip_line_comments(manifest_path.read_text(encoding="utf-8"))
    assert re.search(r'name\s*:\s*"fractalpus_kernel"', content), (
        "package.blood must declare name: \"fractalpus_kernel\""
    )
    assert re.search(r"caps\s*:\s*\[\s*\]", content), (
        "package.blood must declare caps: [] (zero ambient host capabilities)"
    )


def test_kernel_zero_hazard_tokens() -> None:
    """Kernel must contain zero unsafe/bsqlite/tls/unseeded-map tokens and must use std.SecureMap."""
    stripped_by_file = _read_all_kernel_code_stripped()
    combined = "\n".join(stripped_by_file.values())

    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bbsqlite\b", "bsqlite"),
        (r"pkg/tls", "pkg/tls"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\b", "OrderedMap"),
    ]

    violations: list[str] = []
    for path, code in stripped_by_file.items():
        for pattern, label in forbidden_patterns:
            if re.search(pattern, code):
                violations.append(f"{path.relative_to(REPO_ROOT)}: forbidden token `{label}`")

    assert not violations, "Hazard-guard violations found:\n" + "\n".join(violations)
    assert "std.SecureMap" in combined, (
        "Kernel must use `std.SecureMap` for HashDoS-safe keyed maps"
    )


def test_kernel_canonical_services_and_linear_token() -> None:
    """All 10 canonical effect services and `linear struct TierBToken` must be defined in the kernel."""
    combined = "\n".join(_read_all_kernel_code_stripped().values())

    missing_services = [
        svc
        for svc in CANONICAL_SERVICES
        if not re.search(rf"\bpub\s+service\s+{re.escape(svc)}\b", combined)
    ]
    assert not missing_services, f"Missing canonical services in kernel: {missing_services}"
    assert re.search(r"\bpub\s+linear\s+struct\s+TierBToken\b", combined), (
        "Kernel must define `pub linear struct TierBToken`"
    )


def test_culd_ipc_v1_protocol_parity() -> None:
    """Verify `culd-ipc` v1 parity across Python client, Rust `culd.rs`, and Blood kernel codec/firewall."""
    from fractalpus.cul.culd_client import CULD_RPC_VERSION

    assert CULD_RPC_VERSION == 1

    assert CULD_RS_PATH.is_file(), f"Missing Rust culd binary source: {CULD_RS_PATH}"
    culd_rs_text = CULD_RS_PATH.read_text(encoding="utf-8")
    for op in EXISTING_CULD_OPS:
        assert f'"{op}"' in culd_rs_text, f"Expected existing op `{op}` in {CULD_RS_PATH}"

    culd_codec_path = KERNEL_DIR / "culd_codec.blood"
    tier_firewall_path = KERNEL_DIR / "tier_firewall.blood"
    assert culd_codec_path.is_file(), f"Missing {culd_codec_path}"
    assert tier_firewall_path.is_file(), f"Missing {tier_firewall_path}"

    kernel_proto_text = (
        _strip_line_comments(culd_codec_path.read_text(encoding="utf-8"))
        + "\n"
        + _strip_line_comments(tier_firewall_path.read_text(encoding="utf-8"))
    )

    missing_existing = [op for op in EXISTING_CULD_OPS if f'"{op}"' not in kernel_proto_text]
    assert not missing_existing, (
        f"Existing culd-ipc v1 ops missing from culd_codec.blood / tier_firewall.blood: {missing_existing}"
    )

    missing_l1_m5_ops = [op for op in L1_M5_CULD_OPS if f'"{op}"' not in kernel_proto_text]
    assert not missing_l1_m5_ops, (
        f"L1-M5 #2302 ops missing from culd_codec.blood / tier_firewall.blood: {missing_l1_m5_ops}"
    )

    missing_error_codes = [code for code in L1_M5_ERROR_CODES if code not in kernel_proto_text]
    assert not missing_error_codes, (
        f"L1-M5 #2302 error codes missing from culd_codec.blood / tier_firewall.blood: {missing_error_codes}"
    )


# ---------------------------------------------------------------------------
# Pillar 2: Live Blood v0.0.23 Compiler, Lint & Zero-Mock Test Suite Gate
# ---------------------------------------------------------------------------


def test_blood_version_is_0_0_23() -> None:
    """Verify live Blood binary exits 0 on `--version` and reports `0.0.23`."""
    blood_bin = _require_blood_bin()
    proc = subprocess.run(
        [str(blood_bin), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"blood --version failed (rc={proc.returncode}): {output}"
    assert "0.0.23" in output, f"Expected Blood 0.0.23, got: {output.strip()}"


def test_blood_kernel_check_lint_and_test(tmp_path: Path) -> None:
    """Run real `blood check`, `blood lint` (0 findings), and `blood test` against `fractalpus-native/kernel`."""
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"

    db_dir = tmp_path / "blood_db_kernel"

    check_proc = _run_blood(
        blood_bin, ["check", "--db", str(db_dir), "."], cwd=KERNEL_DIR, db_dir=db_dir
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(
        blood_bin, ["lint", "--db", str(db_dir), "."], cwd=KERNEL_DIR, db_dir=db_dir
    )
    lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
    )
    assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
        f"blood lint reported findings:\n{lint_out}"
    )

    test_proc = _run_blood(
        blood_bin, ["test", "--db", str(db_dir), "."], cwd=KERNEL_DIR, db_dir=db_dir
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )


# ---------------------------------------------------------------------------
# Pillar 3: Real Automated Negative-Compilation Proofs (Neg-1..Neg-5)
# ---------------------------------------------------------------------------


def _run_negative_compile(
    tmp_path: Path,
    name: str,
    main_source: str,
    caps: list[str],
) -> tuple[int, str]:
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"
    consumer_dir = _stage_workspace_consumer(tmp_path, name, main_source, caps)
    db_dir = tmp_path / f"blood_db_{name}"
    proc = _run_blood(
        blood_bin, ["check", "--db", str(db_dir), "."], cwd=consumer_dir, db_dir=db_dir
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode, combined


def test_neg1_pc2_purity_rejects_host_fs(tmp_path: Path) -> None:
    """Neg-1: `needs {}` pure function calling `std.sys.Fs.exists` must fail `blood check` with `service_wiring`."""
    source = (
        "namespace neg1\n\n"
        "priv fn pure_policy() -> bool needs {} {\n"
        '    std.sys.Fs.exists("README.md")\n'
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    let _ok: bool = pure_policy()\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg1", source, caps=[])
    assert rc != 0, f"Expected Neg-1 to fail compilation, but exited 0:\n{output}"
    assert "service_wiring" in output, f"Expected `service_wiring` diagnostic, got:\n{output}"


def test_neg2_tier_a_firewall_rejects_tier_b_confirm(tmp_path: Path) -> None:
    """Neg-2: `needs { TierA_Actuate }` calling `TierB_Confirm.authorize` must fail with `service_wiring`."""
    source = (
        "namespace neg2\n\n"
        "priv fn bad_tier_a() -> str\n"
        "    needs { fractalpus.kernel.TierA_Actuate }\n"
        "    fails { fractalpus.kernel.HumanDenied, fractalpus.kernel.PrivacyViolation }\n"
        "{\n"
        "    let req: fractalpus.kernel.TierBRequest = fractalpus.kernel.TierBRequest {\n"
        '        action: "checkout",\n'
        '        target: "https://shop.example/pay",\n'
        '        surface: "browser",\n'
        '        reason: "bypass",\n'
        '        desktop_tier: "isolated_hdesk",\n'
        '        capture_path: "",\n'
        "        human_approved: true,\n"
        "        ttl_ms: 5000,\n"
        '        challenge_type: ""\n'
        "    }\n"
        "    let tok: fractalpus.kernel.TierBToken = fractalpus.kernel.TierB_Confirm.authorize(req)?\n"
        "    fractalpus.kernel.consume_tier_b_token(move tok)\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg2", source, caps=[])
    assert rc != 0, f"Expected Neg-2 to fail compilation, but exited 0:\n{output}"
    assert "service_wiring" in output, f"Expected `service_wiring` diagnostic, got:\n{output}"


def test_neg3_anti_forgery_linear_tier_b_token(tmp_path: Path) -> None:
    """Neg-3: External construction of `fractalpus.kernel.TierBToken` must fail with `privacy_violation`."""
    source = (
        "namespace neg3\n\n"
        "priv fn forge_token() -> str {\n"
        "    let tok: fractalpus.kernel.TierBToken = fractalpus.kernel.TierBToken {\n"
        '        token: "tb1_forged",\n'
        '        scope_hash: "deadbeef",\n'
        "        expires_at_ms: 999999,\n"
        '        request_id: "req-forged",\n'
        '        action: "checkout",\n'
        '        target: "https://shop.example/pay",\n'
        '        approved_by: "attacker",\n'
        "        issued_at_ms: 1\n"
        "    }\n"
        "    fractalpus.kernel.consume_tier_b_token(move tok)\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    let _s: str = forge_token()\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg3", source, caps=[])
    assert rc != 0, f"Expected Neg-3 to fail compilation, but exited 0:\n{output}"
    assert "privacy_violation" in output, f"Expected `privacy_violation` diagnostic, got:\n{output}"


def test_neg4_single_use_linear_tier_b_token_not_consumed(tmp_path: Path) -> None:
    """Neg-4: Discarding `TierBToken` without consuming it must fail with `linear_not_consumed`."""
    source = (
        "namespace neg4\n\n"
        "priv fn leak_token() -> ()\n"
        "    needs { fractalpus.kernel.TierB_Confirm }\n"
        "    fails { fractalpus.kernel.HumanDenied, fractalpus.kernel.PrivacyViolation }\n"
        "{\n"
        "    let req: fractalpus.kernel.TierBRequest = fractalpus.kernel.TierBRequest {\n"
        '        action: "checkout",\n'
        '        target: "https://shop.example/pay",\n'
        '        surface: "browser",\n'
        '        reason: "approved",\n'
        '        desktop_tier: "isolated_hdesk",\n'
        '        capture_path: "",\n'
        "        human_approved: true,\n"
        "        ttl_ms: 5000,\n"
        '        challenge_type: ""\n'
        "    }\n"
        "    let tok: fractalpus.kernel.TierBToken = fractalpus.kernel.TierB_Confirm.authorize(req)?\n"
        "    ()\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg4", source, caps=[])
    assert rc != 0, f"Expected Neg-4 to fail compilation, but exited 0:\n{output}"
    assert "linear_not_consumed" in output, (
        f"Expected `linear_not_consumed` diagnostic, got:\n{output}"
    )


def test_neg5_caps_empty_forbids_host_provide(tmp_path: Path) -> None:
    """Neg-5: A `caps: []` package attempting `provide { std.sys.Host }` must fail compilation."""
    source = (
        "namespace neg5\n\n"
        "pub fn main() -> i32 {\n"
        "    provide { std.sys.Host } {\n"
        '        std.sys.Stdio.eprintln("hi")\n'
        "        0\n"
        "    }\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg5", source, caps=[])
    assert rc != 0, f"Expected Neg-5 to fail compilation, but exited 0:\n{output}"
    assert "service_wiring" in output or "capability" in output.lower(), (
        f"Expected `service_wiring` or capability diagnostic, got:\n{output}"
    )


# ---------------------------------------------------------------------------
# Pillar 4: Live Loopback TCP `culd-ipc` v1 Wire Parity Proof (Zero Mocks)
# ---------------------------------------------------------------------------


class _CuldLoopbackServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.recorded_lines: list[str] = []
        self.recorded_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _CuldLoopbackHandler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def record(self, raw_line: str, parsed: dict[str, Any] | None) -> None:
        with self._lock:
            self.recorded_lines.append(raw_line)
            if parsed is not None:
                self.recorded_requests.append(parsed)


class _CuldLoopbackHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        srv: _CuldLoopbackServer = self.server  # type: ignore[assignment]
        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                srv.record(line, None)
                resp = {"v": 1, "id": "", "ok": False, "error": "invalid_json"}
                self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                self.wfile.flush()
                continue

            srv.record(line, req)
            req_id = str(req.get("id", ""))
            op = str(req.get("op", ""))
            v = req.get("v")

            if v != 1:
                resp = {"v": 1, "id": req_id, "ok": False, "error": "unsupported_version"}
            elif op == "ping":
                resp = {"v": 1, "id": req_id, "ok": True, "result": {"pong": True, "v": 1}}
            elif op == "status":
                resp = {"v": 1, "id": req_id, "ok": True, "result": {"status": "ok", "v": 1}}
            elif op == "desktop_create":
                resp = {
                    "v": 1,
                    "id": req_id,
                    "ok": True,
                    "result": {"desktop_id": "desk-loopback-1", "tier": "isolated_hdesk"},
                }
            elif op == "desktop_close":
                resp = {"v": 1, "id": req_id, "ok": True, "result": {"closed": True}}
            elif op == "tier_a_actuate":
                resp = {
                    "v": 1,
                    "id": req_id,
                    "ok": True,
                    "result": {
                        "tier": "TIER_A",
                        "authorized": True,
                        "executed": True,
                        "rule_id": "tier_a_autonomous",
                        "execution_kind": "local_zero_cost",
                    },
                }
            else:
                resp = {"v": 1, "id": req_id, "ok": False, "error": f"unknown_op:{op}"}

            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


def _send_jsonl_tcp(port: int, payload: dict[str, Any]) -> dict[str, Any]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8").strip())


def test_culd_loopback_server_wire_protocol() -> None:
    """Self-contained real TCP loopback sanity proof for `ping`, `desktop_create`, and `tier_a_actuate`."""
    server = _CuldLoopbackServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ping_resp = _send_jsonl_tcp(
            server.port, {"v": 1, "id": "req-1", "op": "ping", "params": {}}
        )
        assert ping_resp == {"v": 1, "id": "req-1", "ok": True, "result": {"pong": True, "v": 1}}

        desk_resp = _send_jsonl_tcp(
            server.port,
            {
                "v": 1,
                "id": "req-2",
                "op": "desktop_create",
                "params": {"tier": "isolated_hdesk"},
            },
        )
        assert desk_resp["ok"] is True
        assert desk_resp["result"]["desktop_id"] == "desk-loopback-1"

        act_resp = _send_jsonl_tcp(
            server.port,
            {
                "v": 1,
                "id": "req-3",
                "op": "tier_a_actuate",
                "params": {
                    "action": "click",
                    "surface": "desktop",
                    "target": "btn-ok",
                    "desktop_tier": "isolated_hdesk",
                },
            },
        )
        assert act_resp["ok"] is True
        assert act_resp["result"]["tier"] == "TIER_A"
        assert act_resp["result"]["authorized"] is True

        assert len(server.recorded_requests) == 3
        assert [r["op"] for r in server.recorded_requests] == [
            "ping",
            "desktop_create",
            "tier_a_actuate",
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_blood_live_loopback_tcp_culd_parity(tmp_path: Path) -> None:
    """Run a real Blood consumer over loopback TCP verifying safe Tier-A + fail-closed Tier-B/host/privacy."""
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"

    server = _CuldLoopbackServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.port
        source = (
            "namespace culd_tcp_parity\n\n"
            "pub fn main() -> u8 {\n"
            "    provide { std.sys.Host } {\n"
            f'        let tcp_res: u8 = try {{\n'
            f'            provide {{ fractalpus.kernel.CuldTransport.Tcp("127.0.0.1", {port}u16), fractalpus.kernel.PolicyAudit.Mem, fractalpus.kernel.TierA_Actuate.Culd }} {{\n'
            "                // 1. Safe Tier-A desktop_create succeeds over real TCP loopback\n"
            "                let safe_req: fractalpus.kernel.TierARequest = fractalpus.kernel.TierARequest {\n"
            '                    op: "desktop_create",\n'
            '                    surface: "desktop",\n'
            '                    desktop_tier: "isolated_hdesk",\n'
            '                    target: "workspace-desktop",\n'
            '                    params_json: "{}",\n'
            '                    capture_path: "",\n'
            "                    kill_switch: false\n"
            "                }\n"
            "                let ok_out = try {\n"
            "                    fractalpus.kernel.TierA_Actuate.actuate(safe_req)?\n"
            "                } catch {\n"
            '                    _ => { std.sys.Stdio.eprintln("FAIL:safe_tier_a"); return 11u8 }\n'
            "                }\n"
            "                if !ok_out.ok {\n"
            '                    std.sys.Stdio.eprintln("FAIL:safe_tier_a_not_ok")\n'
            "                    return 12u8\n"
            "                }\n"
            '                std.sys.Stdio.eprintln("PASS:safe_tier_a")\n'
            "\n"
            "                // 2. Tier-B payment action rejected fail-closed (PolicyDenied) with 0 TCP bytes\n"
            "                let pay_req: fractalpus.kernel.TierARequest = fractalpus.kernel.TierARequest {\n"
            '                    op: "checkout",\n'
            '                    surface: "browser",\n'
            '                    desktop_tier: "isolated_hdesk",\n'
            '                    target: "https://shop.example/pay",\n'
            '                    params_json: "{}",\n'
            '                    capture_path: "",\n'
            "                    kill_switch: false\n"
            "                }\n"
            "                let _pay_denied: bool = try {\n"
            "                    let _res = fractalpus.kernel.TierA_Actuate.actuate(pay_req)?\n"
            "                    false\n"
            "                } catch {\n"
            "                    fractalpus.kernel.PolicyDenied { .. } => true,\n"
            "                    _ => false\n"
            "                }\n"
            "                if !_pay_denied {\n"
            '                    std.sys.Stdio.eprintln("FAIL:tier_b_not_denied")\n'
            "                    return 13u8\n"
            "                }\n"
            '                std.sys.Stdio.eprintln("PASS:tier_b_denied")\n'
            "\n"
            "                // 3. Hard Privacy Rail capture path rejected fail-closed (PrivacyViolation) with 0 TCP bytes\n"
            "                let priv_req: fractalpus.kernel.TierARequest = fractalpus.kernel.TierARequest {\n"
            '                    op: "desktop_capture",\n'
            '                    surface: "desktop",\n'
            '                    desktop_tier: "isolated_hdesk",\n'
            '                    target: "screen-0",\n'
            '                    params_json: "{}",\n'
            '                    capture_path: "../escape.png",\n'
            "                    kill_switch: false\n"
            "                }\n"
            "                let _priv_denied: bool = try {\n"
            "                    let _res = fractalpus.kernel.TierA_Actuate.actuate(priv_req)?\n"
            "                    false\n"
            "                } catch {\n"
            "                    fractalpus.kernel.PrivacyViolation { .. } => true,\n"
            "                    _ => false\n"
            "                }\n"
            "                if !_priv_denied {\n"
            '                    std.sys.Stdio.eprintln("FAIL:privacy_not_denied")\n'
            "                    return 14u8\n"
            "                }\n"
            '                std.sys.Stdio.eprintln("PASS:privacy_denied")\n'
            "                0u8\n"
            "            }\n"
            "        } catch {\n"
            '            _ => { std.sys.Stdio.eprintln("FAIL:loopback_provide"); 15u8 }\n'
            "        }\n"
            "        if tcp_res != 0u8 {\n"
            "            return tcp_res\n"
            "        }\n"
            "\n"
            "        // 4. Non-loopback host (8.8.8.8) rejected fail-closed (TransportError) without dialing\n"
            "        let non_loopback_rejected: bool = try {\n"
            '            provide { fractalpus.kernel.CuldTransport.Tcp("8.8.8.8", 19999u16) } {\n'
            '                let _r = fractalpus.kernel.CuldTransport.roundtrip("{\\"v\\":1,\\"id\\":\\"x\\",\\"op\\":\\"ping\\",\\"params\\":{}}\\n")?\n'
            "                false\n"
            "            }\n"
            "        } catch {\n"
            "            fractalpus.kernel.TransportError { .. } => true\n"
            "        }\n"
            "        if !non_loopback_rejected {\n"
            '            std.sys.Stdio.eprintln("FAIL:non_loopback_not_rejected")\n'
            "            return 16u8\n"
            "        }\n"
            '        std.sys.Stdio.eprintln("PASS:non_loopback_rejected")\n'
            "        0u8\n"
            "    }\n"
            "}\n"
        )

        consumer_dir = _stage_workspace_consumer(
            tmp_path,
            "culd_tcp_parity",
            source,
            caps=[".Net", ".Stdio"],
        )
        db_dir = tmp_path / "blood_db_culd_tcp_parity"
        proc = _run_blood(
            blood_bin,
            ["run", "--db", str(db_dir), "."],
            cwd=consumer_dir,
            db_dir=db_dir,
            timeout=120,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        assert proc.returncode == 0, f"blood run failed (rc={proc.returncode}):\n{combined}"
        assert "PASS:safe_tier_a" in combined
        assert "PASS:tier_b_denied" in combined
        assert "PASS:privacy_denied" in combined
        assert "PASS:non_loopback_rejected" in combined

        # Real socket wire audit: ONLY the safe Tier-A request touched TCP, with valid v=1 JSON-lines.
        assert len(server.recorded_requests) == 1, (
            f"Expected exactly 1 TCP request (safe Tier-A only), got {len(server.recorded_requests)}: "
            f"{server.recorded_requests}"
        )
        recorded = server.recorded_requests[0]
        assert recorded.get("v") == 1
        assert recorded.get("op") in ("desktop_create", "tier_a_actuate", "ping")
        assert not any(
            "checkout" in raw or "escape.png" in raw for raw in server.recorded_lines
        ), f"Blocked Tier-B or privacy request leaked onto TCP wire: {server.recorded_lines}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
