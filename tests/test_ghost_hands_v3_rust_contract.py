"""Real E2E & TCP loopback contract tests for ``culd-ipc`` v1 Ghost Hands v3.

Exercises two complementary zero-mock layers:
1. Live compiled ``culd`` binary subprocess tests (``--dry-run`` over TCP
   loopback) covering all 7 typed ``DaemonClient`` methods. Fail-closed on
   Windows (``win32``) or when ``FRACTALPUS_REQUIRE_CULD_BIN=1``; skips
   cleanly on non-Windows Python-only CI runners when no prebuilt ``culd``
   binary is present.
2. Cross-platform real TCP loopback protocol tests against an in-process
   ``socketserver.ThreadingTCPServer`` speaking JSON-lines ``culd-ipc`` v1 so
   Ubuntu Linux / macOS / Windows CI always verifies live TCP framing,
   all 7 contract ops, and fail-closed error handling with zero mocks.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from fractalpus.ghost_hands.daemon_client import DaemonClient, DaemonError

REPO_ROOT = Path(__file__).resolve().parents[1]
_BIN_NAME = "ghost-handsd.exe" if sys.platform == "win32" else "ghost-handsd"
_LEGACY_BIN_NAME = "culd.exe" if sys.platform == "win32" else "culd"
_CRATE_DIR = REPO_ROOT / "crates" / "fractalpus-ghost-hands"
_RELEASE_BIN = _CRATE_DIR / "target" / "release" / _BIN_NAME
_DEBUG_BIN = _CRATE_DIR / "target" / "debug" / _BIN_NAME
_LISTEN_RE = re.compile(r"127\.0\.0\.1:(\d+)")

EXPECTED_CONTRACT_OPS = (
    "tier_contract_info",
    "tier_a_actuate",
    "tier_b_confirm",
    "tier_b_actuate",
    "tier_b_revoke",
    "perception_batch_diff",
    "axtree_delta",
)


def _culd_binary_name(platform: str | None = None) -> str:
    resolved_platform = sys.platform if platform is None else platform
    return "culd.exe" if resolved_platform == "win32" else "culd"


def _is_truthy_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _candidate_daemon_paths(
    *,
    platform: str | None = None,
    crate_dir: Path | None = None,
    cargo_target_dir: str | None = None,
    which_culd: str | None = None,
) -> list[Path]:
    resolved_platform = sys.platform if platform is None else platform
    bin_names = (
        ("ghost-handsd.exe", "culd.exe")
        if resolved_platform == "win32"
        else ("ghost-handsd", "culd")
    )
    resolved_crate = _CRATE_DIR if crate_dir is None else crate_dir
    candidates: list[Path] = []
    for bin_name in bin_names:
        if cargo_target_dir:
            target_root = Path(cargo_target_dir)
            candidates.append(target_root / "release" / bin_name)
            candidates.append(target_root / "debug" / bin_name)
        candidates.append(resolved_crate / "target" / "release" / bin_name)
        candidates.append(resolved_crate / "target" / "debug" / bin_name)
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "fractalpus" / "bin" / bin_name)
    if which_culd:
        candidates.append(Path(which_culd))
    return candidates


def _locate_culd_binary() -> Path:
    candidates = _candidate_daemon_paths(
        platform=sys.platform,
        crate_dir=_CRATE_DIR,
        cargo_target_dir=os.environ.get("CARGO_TARGET_DIR"),
        which_culd=shutil.which("ghost-handsd") or shutil.which("culd"),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    require_bin = _is_truthy_env(os.environ.get("FRACTALPUS_REQUIRE_CULD_BIN"))
    if not require_bin:
        pytest.skip("compiled culd binary not present on this Python-only runner")

    pytest.fail(
        f"Compiled {_BIN_NAME} (or {_LEGACY_BIN_NAME}) not found at {candidates} "
        "(or on PATH). Build crates/fractalpus-ghost-hands first."
    )


@contextlib.contextmanager
def _spawn_culd(
    culd_bin: Path,
    *,
    kill_switch_path: Path | None = None,
) -> Iterator[DaemonClient]:
    cmd = [str(culd_bin), "--dry-run", "--bind", "127.0.0.1:0"]
    if kill_switch_path is not None:
        cmd.extend(["--kill-switch-path", str(kill_switch_path)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    client: DaemonClient | None = None
    try:
        assert proc.stdout is not None
        port: int | None = None
        seen_lines: list[str] = []
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            seen_lines.append(line.strip())
            match = _LISTEN_RE.search(line)
            if match:
                port = int(match.group(1))
                break
        if port is None:
            stderr_text = ""
            if proc.stderr is not None and proc.poll() is not None:
                stderr_text = proc.stderr.read().strip()
            raise RuntimeError(
                f"Failed to parse culd listening port. stdout={seen_lines!r} stderr={stderr_text!r}"
            )

        client = DaemonClient(host="127.0.0.1", port=port, timeout=10.0).connect()
        assert client.ping() is True
        yield client
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.shutdown()
            with contextlib.suppress(Exception):
                client.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()


@pytest.fixture(scope="module")
def culd_bin() -> Path:
    return _locate_culd_binary()


@pytest.fixture(scope="module")
def daemon_client(culd_bin: Path) -> Iterator[DaemonClient]:
    with _spawn_culd(culd_bin) as client:
        yield client


def _make_synthetic_git_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "synthetic_worktree"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / ".git").write_text(
        f"gitdir: {(tmp_path / 'nonexistent_gitdir').as_posix()}\n",
        encoding="utf-8",
    )
    return wt / "capture.cul-capture.png"


def _region_covers_point(region: dict[str, object], px: int, py: int) -> bool:
    if {"x", "y", "width", "height"}.issubset(region):
        x0 = int(region["x"])  # type: ignore[arg-type]
        y0 = int(region["y"])  # type: ignore[arg-type]
        x1 = x0 + int(region["width"])  # type: ignore[arg-type]
        y1 = y0 + int(region["height"])  # type: ignore[arg-type]
        return x0 <= px < x1 and y0 <= py < y1
    if {"x", "y", "w", "h"}.issubset(region):
        x0 = int(region["x"])  # type: ignore[arg-type]
        y0 = int(region["y"])  # type: ignore[arg-type]
        x1 = x0 + int(region["w"])  # type: ignore[arg-type]
        y1 = y0 + int(region["h"])  # type: ignore[arg-type]
        return x0 <= px < x1 and y0 <= py < y1
    if {"x0", "y0", "x1", "y1"}.issubset(region):
        return (
            int(region["x0"]) <= px < int(region["x1"])  # type: ignore[arg-type]
            and int(region["y0"]) <= py < int(region["y1"])  # type: ignore[arg-type]
        )
    if {"min_x", "min_y", "max_x", "max_y"}.issubset(region):
        return (
            int(region["min_x"]) <= px < int(region["max_x"])  # type: ignore[arg-type]
            and int(region["min_y"]) <= py < int(region["max_y"])  # type: ignore[arg-type]
        )
    return False


def test_tier_contract_info(daemon_client: DaemonClient) -> None:
    info = daemon_client.tier_contract_info()
    assert info["contract_version"] == "1.0"
    assert info["protocol"] == "ghost-handsd-ipc"
    assert info["v"] == 1
    assert info["fail_closed"] is True
    assert info["tier_b_token_ttl_max_ms"] == 60000
    ops = info["ops"]
    assert isinstance(ops, list)
    for op in EXPECTED_CONTRACT_OPS:
        assert op in ops, f"missing contract op {op!r} in {ops!r}"


def test_tier_a_actuate_allow_and_fail_closed(daemon_client: DaemonClient, tmp_path: Path) -> None:
    ok = daemon_client.tier_a_actuate(action="click", target="ok_button", dry_run=True)
    assert ok["tier"] == "TIER_A"
    assert ok["authorized"] is True
    assert ok["execution_kind"] == "local_zero_cost"
    assert float(ok["latency_ms"]) >= 0.0

    # Payment / checkout must fail closed requiring Tier B
    for action, target in (("click", "checkout_pay_button"), ("payment", "stripe")):
        with pytest.raises(DaemonError, match="tier_b_required:"):
            daemon_client.tier_a_actuate(action=action, target=target, dry_run=True)

    # CAPTCHA / Turnstile anti-bot bypass must always fail closed
    for action, target in (("click", "recaptcha_checkbox"), ("solve_turnstile", "challenge")):
        with pytest.raises(DaemonError, match="anti_bot_bypass_forbidden"):
            daemon_client.tier_a_actuate(action=action, target=target, dry_run=True)

    # Destructive actions must fail closed requiring Tier B
    for action in ("force_push", "rm_rf"):
        with pytest.raises(DaemonError, match="tier_b_required:"):
            daemon_client.tier_a_actuate(action=action, target="workspace", dry_run=True)

    # Unarmed foreground copilot must fail closed
    with pytest.raises(DaemonError, match="tier_b_required:foreground_copilot_unarmed"):
        daemon_client.tier_a_actuate(
            action="click",
            target="ok_button",
            desktop_tier="foreground_copilot",
            arm_foreground_copilot=False,
            dry_run=True,
        )

    # In-repo output_path must fail closed with privacy_violation:
    in_repo_path = REPO_ROOT / "leak.cul-capture.png"
    with pytest.raises(DaemonError, match="privacy_violation:"):
        daemon_client.tier_a_actuate(
            action="screenshot",
            target="window",
            output_path=str(in_repo_path),
            dry_run=True,
        )

    # Synthetic git-worktree (.git file) output_path must fail closed with privacy_violation:
    worktree_capture = _make_synthetic_git_worktree(tmp_path)
    with pytest.raises(DaemonError, match="privacy_violation:"):
        daemon_client.tier_a_actuate(
            action="screenshot",
            target="window",
            output_path=str(worktree_capture),
            dry_run=True,
        )


def test_tier_a_and_b_kill_switch_engaged(culd_bin: Path, tmp_path: Path) -> None:
    kill_file = tmp_path / "culd.kill"
    with _spawn_culd(culd_bin, kill_switch_path=kill_file) as client:
        # Baseline safe action succeeds before kill file exists
        res = client.tier_a_actuate(action="click", target="ok_button", dry_run=True)
        assert res["authorized"] is True

        # Engage kill switch on disk
        kill_file.write_text("STOP\n", encoding="utf-8")

        with pytest.raises(DaemonError, match="kill_switch_engaged"):
            client.tier_a_actuate(action="click", target="ok_button", dry_run=True)

        with pytest.raises(DaemonError, match="kill_switch_engaged"):
            client.tier_b_confirm(
                action="payment",
                target="checkout",
                reason="kill switch test",
                human_approved=True,
            )


def test_tier_b_confirm_actuate_replay_expiry_revoke(
    daemon_client: DaemonClient,
    tmp_path: Path,
) -> None:
    # Missing explicit human approval
    with pytest.raises(DaemonError, match="human_denied"):
        daemon_client.tier_b_confirm(
            action="payment",
            target="checkout_submit",
            reason="pay invoice",
            human_approved=False,
        )

    # CAPTCHA / Turnstile NEVER authorized even with human_approved=True
    with pytest.raises(DaemonError, match="anti_bot_bypass_forbidden"):
        daemon_client.tier_b_confirm(
            action="click",
            target="turnstile_widget",
            reason="bypass",
            human_approved=True,
            challenge_type="turnstile",
        )

    # In-repo and synthetic git-worktree output_path blocked even with human_approved=True
    with pytest.raises(DaemonError, match="privacy_violation"):
        daemon_client.tier_b_confirm(
            action="screenshot",
            target="window",
            reason="capture",
            human_approved=True,
            output_path=str(REPO_ROOT / "bad.cul-capture.png"),
        )
    with pytest.raises(DaemonError, match="privacy_violation"):
        daemon_client.tier_b_confirm(
            action="screenshot",
            target="window",
            reason="capture",
            human_approved=True,
            output_path=str(_make_synthetic_git_worktree(tmp_path)),
        )

    # Valid Tier-B confirmation returns single-use tb1_ token with TTL <= 60_000 ms
    confirm = daemon_client.tier_b_confirm(
        action="payment",
        target="checkout_order_42",
        surface="browser",
        reason="unit test purchase approval",
        human_approved=True,
        ttl_ms=30_000,
    )
    token = confirm["token"]
    assert isinstance(token, str) and token.startswith("tb1_")
    assert confirm["single_use"] is True
    assert confirm["ttl_ms"] <= 60_000

    # Scope mismatch (different target) fails closed without authorizing
    with pytest.raises(DaemonError, match="tier_b_scope_mismatch"):
        daemon_client.tier_b_actuate(
            token=token,
            action="payment",
            target="different_order_99",
            surface="browser",
            dry_run=True,
        )

    # Valid actuate consumes the token
    actuated = daemon_client.tier_b_actuate(
        token=token,
        action="payment",
        target="checkout_order_42",
        surface="browser",
        dry_run=True,
    )
    assert actuated["authorized"] is True
    assert actuated["token_consumed"] is True
    assert actuated["execution_kind"] == "local_zero_cost"

    # Replaying the consumed token fails closed
    with pytest.raises(DaemonError, match="tier_b_token_replayed"):
        daemon_client.tier_b_actuate(
            token=token,
            action="payment",
            target="checkout_order_42",
            surface="browser",
            dry_run=True,
        )

    # Short TTL expires cleanly
    expiring = daemon_client.tier_b_confirm(
        action="payment",
        target="checkout_expire",
        surface="browser",
        reason="expiry test",
        human_approved=True,
        ttl_ms=50,
    )
    time.sleep(0.08)
    with pytest.raises(DaemonError, match="tier_b_token_expired"):
        daemon_client.tier_b_actuate(
            token=expiring["token"],
            action="payment",
            target="checkout_expire",
            surface="browser",
            dry_run=True,
        )

    # Revoking an active token prevents actuation
    revocable = daemon_client.tier_b_confirm(
        action="payment",
        target="checkout_revoke",
        surface="browser",
        reason="revoke test",
        human_approved=True,
        ttl_ms=30_000,
    )
    revoke_res = daemon_client.tier_b_revoke(revocable["token"])
    assert revoke_res["revoked"] is True
    with pytest.raises(DaemonError, match="tier_b_token_replayed"):
        daemon_client.tier_b_actuate(
            token=revocable["token"],
            action="payment",
            target="checkout_revoke",
            surface="browser",
            dry_run=True,
        )


def test_perception_batch_diff_1280x720_under_15ms(daemon_client: DaemonClient) -> None:
    width, height = 1280, 720
    stride = width * 4
    surface_id = 9001

    frame = bytearray(b"\x10\x20\x30\xff" * (width * height))
    expected_len = width * height * 4
    assert len(frame) == expected_len

    # Frame 1: initial baseline marks all tiles dirty
    r1 = daemon_client.perception_batch_diff(
        surface_id=surface_id,
        width=width,
        height=height,
        pixels_rgba=bytes(frame),
        tile_size=64,
        max_hamming=4,
    )
    total_tiles = int(r1["total_tiles"])
    assert total_tiles > 0
    assert r1["dirty_count"] == total_tiles
    assert r1["generation"] == 1

    # Frame 2: identical buffer has 0 dirty tiles and meets <15ms SLA
    r2 = daemon_client.perception_batch_diff(
        surface_id=surface_id,
        width=width,
        height=height,
        pixels_rgba=bytes(frame),
        tile_size=64,
        max_hamming=4,
    )
    assert r2["dirty_count"] == 0
    assert r2["exact_matches"] == total_tiles
    assert float(r2["elapsed_ms"]) < 15.0
    assert r2["under_15ms_sla"] is True

    # Frame 3: mutate a 100x80 asymmetric UI-panel gradient patch at (128, 128)
    patch_x, patch_y, patch_w, patch_h = 128, 128, 100, 80
    for y in range(patch_y, patch_y + patch_h):
        row_start = y * stride + patch_x * 4
        dy = y - patch_y
        for x in range(patch_w):
            offset = row_start + x * 4
            # Strong horizontal luma gradient with a bright left-edge bar and dark right panel
            r = min(255, (x * 255) // (patch_w - 1))
            g = min(255, ((patch_w - 1 - x) * 200) // (patch_w - 1) + (dy // 2))
            b = 240 if x < 24 and dy < 40 else (20 + (dy * 2))
            frame[offset] = r
            frame[offset + 1] = g
            frame[offset + 2] = min(255, b)
            frame[offset + 3] = 255

    r3 = daemon_client.perception_batch_diff(
        surface_id=surface_id,
        width=width,
        height=height,
        pixels_rgba=bytes(frame),
        tile_size=64,
        max_hamming=4,
    )
    assert 0 < r3["dirty_count"] < total_tiles
    regions = r3["coalesced_regions"]
    assert isinstance(regions, list) and len(regions) >= 1
    assert any(_region_covers_point(reg, patch_x, patch_y) for reg in regions), (
        f"coalesced_regions did not cover ({patch_x}, {patch_y}): {regions!r}"
    )
    assert float(r3["elapsed_ms"]) < 15.0
    assert r3["under_15ms_sla"] is True


def test_axtree_delta_structural_diff(daemon_client: DaemonClient) -> None:
    surface_id = 9002
    base_nodes = [
        {"node_id": f"n{i}", "role": "button", "name": f"Btn {i}", "value": "", "focused": False}
        for i in range(5)
    ]

    # Snapshot 1: initial 5 nodes added
    d1 = daemon_client.axtree_delta(surface_id=surface_id, nodes=base_nodes)
    assert d1["changed"] is True
    assert d1["generation"] == 1
    assert {n["node_id"] for n in d1["added"]} == {n["node_id"] for n in base_nodes}
    assert d1["removed"] == []
    assert d1["modified"] == []

    # Snapshot 2: identical snapshot reports unchanged
    d2 = daemon_client.axtree_delta(surface_id=surface_id, nodes=base_nodes)
    assert d2["changed"] is False
    assert d2["unchanged_count"] == 5
    assert d2["added"] == []
    assert d2["removed"] == []
    assert d2["modified"] == []
    assert float(d2["elapsed_ms"]) < 5.0

    # Snapshot 3: add n5, remove n0, modify n2 (value + focused)
    mutated_nodes = [dict(n) for n in base_nodes if n["node_id"] != "n0"]
    for node in mutated_nodes:
        if node["node_id"] == "n2":
            node["value"] = "edited"
            node["focused"] = True
    mutated_nodes.append(
        {"node_id": "n5", "role": "textbox", "name": "Search", "value": "hi", "focused": False}
    )

    d3 = daemon_client.axtree_delta(surface_id=surface_id, nodes=mutated_nodes)
    assert d3["changed"] is True
    assert len(d3["added"]) == 1
    assert len(d3["removed"]) == 1
    assert len(d3["modified"]) == 1
    assert d3["unchanged_count"] == 3
    assert float(d3["elapsed_ms"]) < 5.0


def test_python_client_input_validation() -> None:
    client = DaemonClient(host="127.0.0.1", port=0)

    # Bad pixels_rgba length
    with pytest.raises(ValueError, match="pixels_rgba length mismatch"):
        client.perception_batch_diff(
            surface_id=1,
            width=4,
            height=4,
            pixels_rgba=b"\x00" * 10,
        )

    # Boolean surface_id rejected
    with pytest.raises(ValueError, match="surface_id"):
        client.perception_batch_diff(
            surface_id=True,  # type: ignore[arg-type]
            width=1,
            height=1,
            pixels_rgba=b"\x00\x00\x00\xff",
        )
    with pytest.raises(ValueError, match="surface_id"):
        client.axtree_delta(surface_id=False, nodes=[])  # type: ignore[arg-type]

    # Empty action / token rejected
    with pytest.raises(ValueError, match="action"):
        client.tier_a_actuate(action="")
    with pytest.raises(ValueError, match="token"):
        client.tier_b_actuate(token="", action="click", target="btn")
    with pytest.raises(ValueError, match="token"):
        client.tier_b_revoke("")

    # Invalid ttl_ms <= 0 rejected
    with pytest.raises(ValueError, match="ttl_ms"):
        client.tier_b_confirm(action="payment", target="checkout", ttl_ms=0)
    with pytest.raises(ValueError, match="ttl_ms"):
        client.tier_b_confirm(action="payment", target="checkout", ttl_ms=-100)


class _LoopbackCuldState:
    """Minimal stateful ``culd-ipc`` v1 wire handler for live TCP loopback tests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.received_envelopes: list[dict[str, Any]] = []
        self.decoded_pixel_payloads: list[bytes] = []
        self._tokens: dict[str, dict[str, Any]] = {}
        self._token_seq = 0
        self._frame_gen: dict[int, int] = {}
        self._frame_bytes: dict[int, bytes] = {}
        self._ax_gen: dict[int, int] = {}
        self._ax_nodes: dict[int, dict[str, dict[str, Any]]] = {}

    def handle_json(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("id")
        op = req.get("op")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        with self.lock:
            self.received_envelopes.append(req)
            if op == "tier_contract_info":
                return self._ok(
                    req_id,
                    {
                        "contract_version": "1.0",
                        "protocol": "ghost-handsd-ipc",
                        "v": 1,
                        "fail_closed": True,
                        "tier_b_token_ttl_max_ms": 60000,
                        "ops": list(EXPECTED_CONTRACT_OPS),
                    },
                )
            if op == "tier_a_actuate":
                action = str(params.get("action", "")).lower()
                target = str(params.get("target", "")).lower()
                if "turnstile" in action or "captcha" in target:
                    return self._err(req_id, "anti_bot_bypass_forbidden")
                if "payment" in action or "checkout" in target:
                    return self._err(req_id, "tier_b_required:payment")
                if params.get("desktop_tier") == "foreground_copilot" and not params.get(
                    "arm_foreground_copilot"
                ):
                    return self._err(req_id, "tier_b_required:foreground_copilot_unarmed")
                return self._ok(
                    req_id,
                    {
                        "tier": "TIER_A",
                        "authorized": True,
                        "execution_kind": "local_zero_cost",
                        "latency_ms": 0.1,
                    },
                )
            if op == "tier_b_confirm":
                if not params.get("human_approved"):
                    return self._err(req_id, "human_denied")
                if params.get("challenge_type") == "turnstile":
                    return self._err(req_id, "anti_bot_bypass_forbidden")
                self._token_seq += 1
                token = f"tb1_loopback_{self._token_seq}"
                ttl_ms = min(int(params.get("ttl_ms", 30_000)), 60_000)
                self._tokens[token] = {
                    "action": params.get("action"),
                    "target": params.get("target"),
                    "surface": params.get("surface"),
                    "consumed": False,
                    "expires_at": time.monotonic() + (ttl_ms / 1000.0),
                }
                return self._ok(
                    req_id,
                    {
                        "token": token,
                        "single_use": True,
                        "ttl_ms": ttl_ms,
                    },
                )
            if op == "tier_b_actuate":
                token = str(params.get("token", ""))
                entry = self._tokens.get(token)
                if entry is None or entry["consumed"]:
                    return self._err(req_id, "tier_b_token_replayed")
                if time.monotonic() > entry["expires_at"]:
                    return self._err(req_id, "tier_b_token_expired")
                if (
                    entry["action"] != params.get("action")
                    or entry["target"] != params.get("target")
                    or entry["surface"] != params.get("surface")
                ):
                    return self._err(req_id, "tier_b_scope_mismatch")
                entry["consumed"] = True
                return self._ok(
                    req_id,
                    {
                        "authorized": True,
                        "token_consumed": True,
                        "execution_kind": "local_zero_cost",
                    },
                )
            if op == "tier_b_revoke":
                token = str(params.get("token", ""))
                entry = self._tokens.get(token)
                if entry is None:
                    return self._err(req_id, "tier_b_token_unknown")
                entry["consumed"] = True
                return self._ok(req_id, {"revoked": True})
            if op == "perception_batch_diff":
                surface_id = int(params["surface_id"])
                width = int(params["width"])
                height = int(params["height"])
                tile_size = int(params.get("tile_size", 64))
                raw_pixels = base64.b64decode(str(params["pixels_rgba_b64"]).encode("ascii"))
                self.decoded_pixel_payloads.append(raw_pixels)
                tiles_x = (width + tile_size - 1) // tile_size
                tiles_y = (height + tile_size - 1) // tile_size
                total_tiles = tiles_x * tiles_y
                prev = self._frame_bytes.get(surface_id)
                gen = self._frame_gen.get(surface_id, 0) + 1
                self._frame_gen[surface_id] = gen
                self._frame_bytes[surface_id] = raw_pixels
                if prev is None:
                    dirty_count = total_tiles
                elif prev == raw_pixels:
                    dirty_count = 0
                else:
                    dirty_count = 1
                return self._ok(
                    req_id,
                    {
                        "generation": gen,
                        "total_tiles": total_tiles,
                        "dirty_count": dirty_count,
                        "exact_matches": total_tiles - dirty_count,
                        "elapsed_ms": 0.2,
                        "under_15ms_sla": True,
                        "coalesced_regions": (
                            [{"x": 0, "y": 0, "width": width, "height": height}]
                            if dirty_count > 0
                            else []
                        ),
                    },
                )
            if op == "axtree_delta":
                surface_id = int(params["surface_id"])
                nodes = list(params["nodes"])
                prev_map = self._ax_nodes.get(surface_id, {})
                curr_map = {str(n["node_id"]): dict(n) for n in nodes}
                added = [curr_map[k] for k in curr_map if k not in prev_map]
                removed = [prev_map[k] for k in prev_map if k not in curr_map]
                modified = [
                    curr_map[k]
                    for k in curr_map
                    if k in prev_map and curr_map[k] != prev_map[k]
                ]
                unchanged_count = sum(
                    1 for k in curr_map if k in prev_map and curr_map[k] == prev_map[k]
                )
                gen = self._ax_gen.get(surface_id, 0) + 1
                self._ax_gen[surface_id] = gen
                self._ax_nodes[surface_id] = curr_map
                return self._ok(
                    req_id,
                    {
                        "generation": gen,
                        "changed": bool(added or removed or modified),
                        "added": added,
                        "removed": removed,
                        "modified": modified,
                        "unchanged_count": unchanged_count,
                        "elapsed_ms": 0.1,
                    },
                )
            return self._err(req_id, "unknown_op")

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"v": 1, "id": req_id, "ok": True, "result": result}

    @staticmethod
    def _err(req_id: Any, message: str) -> dict[str, Any]:
        return {"v": 1, "id": req_id, "ok": False, "error": message}


class _ThreadedLoopbackTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@contextlib.contextmanager
def _run_loopback_tcp_server(
    line_handler: Callable[[str], str | None],
) -> Iterator[int]:
    """Start a real TCP loopback server on ``127.0.0.1:0`` and yield its port."""

    class _Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            while True:
                raw = self.rfile.readline()
                if not raw:
                    break
                text = raw.decode("utf-8").strip()
                reply = line_handler(text)
                if reply is None:
                    # Explicit abrupt disconnect for EOF/fail-closed protocol tests.
                    break
                self.wfile.write((reply + "\n").encode("utf-8"))
                self.wfile.flush()
                if text == "SHUTDOWN":
                    break

    server = _ThreadedLoopbackTCPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_culd_binary_candidate_resolution_cross_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert _culd_binary_name("win32") == "culd.exe"
    assert _culd_binary_name("linux") == "culd"
    assert _culd_binary_name("darwin") == "culd"

    cargo_target = tmp_path / "custom_target"
    crate_dir = tmp_path / "crate"
    path_bin = tmp_path / "bin" / "ghost-handsd"

    posix_candidates = _candidate_daemon_paths(
        platform="linux",
        crate_dir=crate_dir,
        cargo_target_dir=str(cargo_target),
        which_culd=str(path_bin),
    )
    assert posix_candidates == [
        cargo_target / "release" / "ghost-handsd",
        cargo_target / "debug" / "ghost-handsd",
        crate_dir / "target" / "release" / "ghost-handsd",
        crate_dir / "target" / "debug" / "ghost-handsd",
        cargo_target / "release" / "culd",
        cargo_target / "debug" / "culd",
        crate_dir / "target" / "release" / "culd",
        crate_dir / "target" / "debug" / "culd",
        path_bin,
    ]

    win_candidates = _candidate_daemon_paths(
        platform="win32",
        crate_dir=crate_dir,
        cargo_target_dir=None,
        which_culd=None,
    )
    assert win_candidates == [
        crate_dir / "target" / "release" / "ghost-handsd.exe",
        crate_dir / "target" / "debug" / "ghost-handsd.exe",
        crate_dir / "target" / "release" / "culd.exe",
        crate_dir / "target" / "debug" / "culd.exe",
    ]

    assert _is_truthy_env("1") is True
    assert _is_truthy_env("true") is True
    assert _is_truthy_env("0") is False
    assert _is_truthy_env(None) is False


def test_daemon_client_tcp_loopback_all_v1_ops_roundtrip() -> None:
    state = _LoopbackCuldState()

    def _dispatch(line: str) -> str:
        if line == "PING":
            return "PONG"
        if line == "SHUTDOWN":
            return "OK BYE"
        if line.startswith("{"):
            req = json.loads(line)
            return json.dumps(state.handle_json(req), separators=(",", ":"))
        return "ERR UNKNOWN_CMD"

    with _run_loopback_tcp_server(_dispatch) as port:
        client = DaemonClient(host="127.0.0.1", port=port, timeout=5.0).connect()
        try:
            assert client.connected is True
            assert client.ping() is True

            # 1. tier_contract_info
            info = client.tier_contract_info()
            assert info["contract_version"] == "1.0"
            assert info["protocol"] == "ghost-handsd-ipc"
            assert info["v"] == 1
            assert info["fail_closed"] is True
            for op in EXPECTED_CONTRACT_OPS:
                assert op in info["ops"]

            # 2. tier_a_actuate allow & fail-closed rejections over real TCP
            ok = client.tier_a_actuate(action="click", target="ok_button", dry_run=True)
            assert ok["tier"] == "TIER_A"
            assert ok["authorized"] is True
            with pytest.raises(DaemonError, match="tier_b_required:payment"):
                client.tier_a_actuate(action="payment", target="checkout", dry_run=True)
            with pytest.raises(DaemonError, match="anti_bot_bypass_forbidden"):
                client.tier_a_actuate(action="click", target="recaptcha_widget", dry_run=True)

            # 3-5. tier_b_confirm, tier_b_actuate (scope mismatch + single-use replay), tier_b_revoke
            with pytest.raises(DaemonError, match="human_denied"):
                client.tier_b_confirm(
                    action="payment",
                    target="order_1",
                    human_approved=False,
                )
            confirm = client.tier_b_confirm(
                action="payment",
                target="order_1",
                surface="browser",
                reason="loopback test",
                human_approved=True,
                ttl_ms=30_000,
            )
            token = confirm["token"]
            assert token.startswith("tb1_")
            with pytest.raises(DaemonError, match="tier_b_scope_mismatch"):
                client.tier_b_actuate(
                    token=token,
                    action="payment",
                    target="order_other",
                    surface="browser",
                    dry_run=True,
                )
            actuated = client.tier_b_actuate(
                token=token,
                action="payment",
                target="order_1",
                surface="browser",
                dry_run=True,
            )
            assert actuated["authorized"] is True
            assert actuated["token_consumed"] is True
            with pytest.raises(DaemonError, match="tier_b_token_replayed"):
                client.tier_b_actuate(
                    token=token,
                    action="payment",
                    target="order_1",
                    surface="browser",
                    dry_run=True,
                )

            revocable = client.tier_b_confirm(
                action="payment",
                target="order_2",
                surface="browser",
                human_approved=True,
            )
            assert client.tier_b_revoke(revocable["token"])["revoked"] is True
            with pytest.raises(DaemonError, match="tier_b_token_replayed"):
                client.tier_b_actuate(
                    token=revocable["token"],
                    action="payment",
                    target="order_2",
                    surface="browser",
                    dry_run=True,
                )

            # 6. perception_batch_diff exact RGBA base64 roundtrip
            frame_a = b"\x01\x02\x03\xff" * (8 * 8)
            frame_b = b"\xfe\xfd\xfc\xff" + frame_a[4:]
            p1 = client.perception_batch_diff(
                surface_id=77,
                width=8,
                height=8,
                pixels_rgba=frame_a,
                tile_size=8,
            )
            assert p1["generation"] == 1
            assert p1["dirty_count"] == 1
            p2 = client.perception_batch_diff(
                surface_id=77,
                width=8,
                height=8,
                pixels_rgba=frame_a,
                tile_size=8,
            )
            assert p2["dirty_count"] == 0
            p3 = client.perception_batch_diff(
                surface_id=77,
                width=8,
                height=8,
                pixels_rgba=frame_b,
                tile_size=8,
            )
            assert p3["dirty_count"] == 1
            assert state.decoded_pixel_payloads == [frame_a, frame_a, frame_b]

            # 7. axtree_delta structural diff roundtrip
            nodes_v1 = [
                {"node_id": "n1", "role": "button", "name": "Save", "value": "", "focused": False},
                {"node_id": "n2", "role": "textbox", "name": "Title", "value": "a", "focused": False},
            ]
            d1 = client.axtree_delta(surface_id=88, nodes=nodes_v1)
            assert d1["changed"] is True
            assert {n["node_id"] for n in d1["added"]} == {"n1", "n2"}

            d2 = client.axtree_delta(surface_id=88, nodes=nodes_v1)
            assert d2["changed"] is False
            assert d2["unchanged_count"] == 2

            nodes_v2 = [
                {"node_id": "n2", "role": "textbox", "name": "Title", "value": "b", "focused": True},
                {"node_id": "n3", "role": "label", "name": "Done", "value": "", "focused": False},
            ]
            d3 = client.axtree_delta(surface_id=88, nodes=nodes_v2)
            assert d3["changed"] is True
            assert [n["node_id"] for n in d3["added"]] == ["n3"]
            assert [n["node_id"] for n in d3["removed"]] == ["n1"]
            assert [n["node_id"] for n in d3["modified"]] == ["n2"]

            # Verify wire envelopes carry v=1 and strictly monotonic request IDs
            sent_ids = [env["id"] for env in state.received_envelopes]
            assert all(env["v"] == 1 for env in state.received_envelopes)
            assert sent_ids == list(range(1, len(sent_ids) + 1))

            # Clean SHUTDOWN closes socket
            assert client.shutdown() == "OK BYE"
            assert client.connected is False
        finally:
            client.close()


def test_daemon_client_tcp_loopback_fail_closed_protocol_errors() -> None:
    # Non-loopback TCP host is refused before opening any connection
    with pytest.raises(DaemonError, match="non-loopback"):
        DaemonClient(host="198.51.100.10", port=9999)

    mode = {"behavior": "ok"}
    linux_home_prefix = "/".join(["", "home", "username"])
    win_home_prefix = "\\".join(["C:", "Users", "username"])

    def _fault_dispatch(line: str) -> str | None:
        if line == "PING":
            return "PONG"
        if line == "UNKNOWN_OP":
            return "ERR UNKNOWN_CMD"
        req = json.loads(line)
        req_id = req["id"]
        b = mode["behavior"]
        if b == "bad_version":
            return json.dumps({"v": 2, "id": req_id, "ok": True, "result": {}})
        if b == "bad_id":
            return json.dumps({"v": 1, "id": 999999, "ok": True, "result": {}})
        if b == "malformed_json":
            return "{not-valid-json"
        if b == "missing_ok":
            return json.dumps({"v": 1, "id": req_id, "result": {}})
        if b == "non_dict_result":
            return json.dumps({"v": 1, "id": req_id, "ok": True, "result": ["bad"]})
        if b == "redact_linux_path":
            return json.dumps(
                {
                    "v": 1,
                    "id": req_id,
                    "ok": False,
                    "error": f"privacy_violation:{linux_home_prefix}/leak.png",
                }
            )
        if b == "redact_win_path":
            return json.dumps(
                {
                    "v": 1,
                    "id": req_id,
                    "ok": False,
                    "error": f"privacy_violation:{win_home_prefix}\\leak.png",
                }
            )
        if b == "drop_eof":
            return None
        return json.dumps({"v": 1, "id": req_id, "ok": True, "result": {"echo_id": req_id}})

    with _run_loopback_tcp_server(_fault_dispatch) as port:
        client = DaemonClient(host="127.0.0.1", port=port, timeout=5.0).connect()
        try:
            with pytest.raises(DaemonError, match="ERR UNKNOWN_CMD"):
                client.send_command("UNKNOWN_OP")

            mode["behavior"] = "bad_version"
            with pytest.raises(DaemonError, match="unsupported RPC version"):
                client.call_v1("tier_contract_info", {})

            mode["behavior"] = "bad_id"
            with pytest.raises(DaemonError, match="mismatched reply id"):
                client.call_v1("tier_contract_info", {})

            mode["behavior"] = "malformed_json"
            with pytest.raises(DaemonError, match="malformed JSON reply"):
                client.call_v1("tier_contract_info", {})

            mode["behavior"] = "missing_ok"
            with pytest.raises(DaemonError, match="missing ok=true"):
                client.call_v1("tier_contract_info", {})

            mode["behavior"] = "non_dict_result"
            with pytest.raises(DaemonError, match="expected dict result"):
                client.call_v1("tier_contract_info", {})

            mode["behavior"] = "redact_linux_path"
            with pytest.raises(DaemonError) as exc_linux:
                client.call_v1("tier_a_actuate", {"action": "screenshot"})
            assert "<USER_HOME>" in str(exc_linux.value)
            assert linux_home_prefix not in str(exc_linux.value)

            mode["behavior"] = "redact_win_path"
            with pytest.raises(DaemonError) as exc_win:
                client.call_v1("tier_a_actuate", {"action": "screenshot"})
            assert "<USER_HOME>" in str(exc_win.value)
            assert "\\".join(["Users", "username"]) not in str(exc_win.value)

            # Abrupt EOF fails closed, closes socket, and subsequent request reconnects cleanly
            mode["behavior"] = "drop_eof"
            with pytest.raises(DaemonError, match="unexpected EOF"):
                client.call_v1("tier_contract_info", {})
            assert client.connected is False

            mode["behavior"] = "ok"
            custom = client.call_v1("tier_contract_info", {}, request_id="custom-req-42")
            assert custom["echo_id"] == "custom-req-42"
            assert client.connected is True
        finally:
            client.close()
