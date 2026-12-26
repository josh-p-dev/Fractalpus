"""Real E2E contract tests for ``culd-ipc`` v1 Ghost Hands v3 over TCP loopback.

Spawns the real compiled ``culd`` binary in ``--dry-run`` mode and exercises
all 7 typed ``CuldClient`` methods with zero mocks of ``culd``.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

import pytest

from fractalpus.cul.culd_client import CuldClient, CuldError

REPO_ROOT = Path(__file__).resolve().parents[1]
_BIN_NAME = "culd.exe" if sys.platform == "win32" else "culd"
_CRATE_DIR = REPO_ROOT / "crates" / "fractalpus-cul"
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


def _candidate_culd_paths() -> list[Path]:
    candidates: list[Path] = []
    cargo_target_dir = os.environ.get("CARGO_TARGET_DIR")
    if cargo_target_dir:
        target_root = Path(cargo_target_dir)
        candidates.append(target_root / "release" / _BIN_NAME)
        candidates.append(target_root / "debug" / _BIN_NAME)
    candidates.append(_RELEASE_BIN)
    candidates.append(_DEBUG_BIN)
    which_bin = shutil.which("culd")
    if which_bin:
        candidates.append(Path(which_bin))
    return candidates


def _locate_culd_binary() -> Path:
    for candidate in _candidate_culd_paths():
        if candidate.is_file():
            return candidate

    manifest = _CRATE_DIR / "Cargo.toml"
    if (
        shutil.which("cargo")
        and manifest.is_file()
        and os.environ.get("FRACTALPUS_NO_CARGO_BUILD") != "1"
    ):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                [
                    "cargo",
                    "build",
                    "--manifest-path",
                    str(manifest),
                    "--release",
                    "--bin",
                    "culd",
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        for candidate in _candidate_culd_paths():
            if candidate.is_file():
                return candidate

    if sys.platform != "win32":
        pytest.skip(
            f"Compiled {_BIN_NAME} not found and cargo build unavailable "
            "in this Python-only CI environment."
        )
    pytest.fail(
        f"Compiled {_BIN_NAME} not found at {_RELEASE_BIN} or {_DEBUG_BIN}. "
        "Build crates/fractalpus-cul first."
    )


@contextlib.contextmanager
def _spawn_culd(
    culd_bin: Path,
    *,
    kill_switch_path: Path | None = None,
) -> Iterator[CuldClient]:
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
    client: CuldClient | None = None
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

        client = CuldClient(host="127.0.0.1", port=port, timeout=10.0).connect()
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
def culd_client(culd_bin: Path) -> Iterator[CuldClient]:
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


def test_tier_contract_info(culd_client: CuldClient) -> None:
    info = culd_client.tier_contract_info()
    assert info["contract_version"] == "1.0"
    assert info["protocol"] == "culd-ipc"
    assert info["v"] == 1
    assert info["fail_closed"] is True
    assert info["tier_b_token_ttl_max_ms"] == 60000
    ops = info["ops"]
    assert isinstance(ops, list)
    for op in EXPECTED_CONTRACT_OPS:
        assert op in ops, f"missing contract op {op!r} in {ops!r}"


def test_tier_a_actuate_allow_and_fail_closed(culd_client: CuldClient, tmp_path: Path) -> None:
    ok = culd_client.tier_a_actuate(action="click", target="ok_button", dry_run=True)
    assert ok["tier"] == "TIER_A"
    assert ok["authorized"] is True
    assert ok["execution_kind"] == "local_zero_cost"
    assert float(ok["latency_ms"]) >= 0.0

    # Payment / checkout must fail closed requiring Tier B
    for action, target in (("click", "checkout_pay_button"), ("payment", "stripe")):
        with pytest.raises(CuldError, match="tier_b_required:"):
            culd_client.tier_a_actuate(action=action, target=target, dry_run=True)

    # CAPTCHA / Turnstile anti-bot bypass must always fail closed
    for action, target in (("click", "recaptcha_checkbox"), ("solve_turnstile", "challenge")):
        with pytest.raises(CuldError, match="anti_bot_bypass_forbidden"):
            culd_client.tier_a_actuate(action=action, target=target, dry_run=True)

    # Destructive actions must fail closed requiring Tier B
    for action in ("force_push", "rm_rf"):
        with pytest.raises(CuldError, match="tier_b_required:"):
            culd_client.tier_a_actuate(action=action, target="workspace", dry_run=True)

    # Unarmed foreground copilot must fail closed
    with pytest.raises(CuldError, match="tier_b_required:foreground_copilot_unarmed"):
        culd_client.tier_a_actuate(
            action="click",
            target="ok_button",
            desktop_tier="foreground_copilot",
            arm_foreground_copilot=False,
            dry_run=True,
        )

    # In-repo output_path must fail closed with privacy_violation:
    in_repo_path = REPO_ROOT / "leak.cul-capture.png"
    with pytest.raises(CuldError, match="privacy_violation:"):
        culd_client.tier_a_actuate(
            action="screenshot",
            target="window",
            output_path=str(in_repo_path),
            dry_run=True,
        )

    # Synthetic git-worktree (.git file) output_path must fail closed with privacy_violation:
    worktree_capture = _make_synthetic_git_worktree(tmp_path)
    with pytest.raises(CuldError, match="privacy_violation:"):
        culd_client.tier_a_actuate(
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

        with pytest.raises(CuldError, match="kill_switch_engaged"):
            client.tier_a_actuate(action="click", target="ok_button", dry_run=True)

        with pytest.raises(CuldError, match="kill_switch_engaged"):
            client.tier_b_confirm(
                action="payment",
                target="checkout",
                reason="kill switch test",
                human_approved=True,
            )


def test_tier_b_confirm_actuate_replay_expiry_revoke(
    culd_client: CuldClient,
    tmp_path: Path,
) -> None:
    # Missing explicit human approval
    with pytest.raises(CuldError, match="human_denied"):
        culd_client.tier_b_confirm(
            action="payment",
            target="checkout_submit",
            reason="pay invoice",
            human_approved=False,
        )

    # CAPTCHA / Turnstile NEVER authorized even with human_approved=True
    with pytest.raises(CuldError, match="anti_bot_bypass_forbidden"):
        culd_client.tier_b_confirm(
            action="click",
            target="turnstile_widget",
            reason="bypass",
            human_approved=True,
            challenge_type="turnstile",
        )

    # In-repo and synthetic git-worktree output_path blocked even with human_approved=True
    with pytest.raises(CuldError, match="privacy_violation"):
        culd_client.tier_b_confirm(
            action="screenshot",
            target="window",
            reason="capture",
            human_approved=True,
            output_path=str(REPO_ROOT / "bad.cul-capture.png"),
        )
    with pytest.raises(CuldError, match="privacy_violation"):
        culd_client.tier_b_confirm(
            action="screenshot",
            target="window",
            reason="capture",
            human_approved=True,
            output_path=str(_make_synthetic_git_worktree(tmp_path)),
        )

    # Valid Tier-B confirmation returns single-use tb1_ token with TTL <= 60_000 ms
    confirm = culd_client.tier_b_confirm(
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
    with pytest.raises(CuldError, match="tier_b_scope_mismatch"):
        culd_client.tier_b_actuate(
            token=token,
            action="payment",
            target="different_order_99",
            surface="browser",
            dry_run=True,
        )

    # Valid actuate consumes the token
    actuated = culd_client.tier_b_actuate(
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
    with pytest.raises(CuldError, match="tier_b_token_replayed"):
        culd_client.tier_b_actuate(
            token=token,
            action="payment",
            target="checkout_order_42",
            surface="browser",
            dry_run=True,
        )

    # Short TTL expires cleanly
    expiring = culd_client.tier_b_confirm(
        action="payment",
        target="checkout_expire",
        surface="browser",
        reason="expiry test",
        human_approved=True,
        ttl_ms=50,
    )
    time.sleep(0.08)
    with pytest.raises(CuldError, match="tier_b_token_expired"):
        culd_client.tier_b_actuate(
            token=expiring["token"],
            action="payment",
            target="checkout_expire",
            surface="browser",
            dry_run=True,
        )

    # Revoking an active token prevents actuation
    revocable = culd_client.tier_b_confirm(
        action="payment",
        target="checkout_revoke",
        surface="browser",
        reason="revoke test",
        human_approved=True,
        ttl_ms=30_000,
    )
    revoke_res = culd_client.tier_b_revoke(revocable["token"])
    assert revoke_res["revoked"] is True
    with pytest.raises(CuldError, match="tier_b_token_replayed"):
        culd_client.tier_b_actuate(
            token=revocable["token"],
            action="payment",
            target="checkout_revoke",
            surface="browser",
            dry_run=True,
        )


def test_perception_batch_diff_1280x720_under_15ms(culd_client: CuldClient) -> None:
    width, height = 1280, 720
    stride = width * 4
    surface_id = 9001

    frame = bytearray(b"\x10\x20\x30\xff" * (width * height))
    expected_len = width * height * 4
    assert len(frame) == expected_len

    # Frame 1: initial baseline marks all tiles dirty
    r1 = culd_client.perception_batch_diff(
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
    r2 = culd_client.perception_batch_diff(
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

    r3 = culd_client.perception_batch_diff(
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


def test_axtree_delta_structural_diff(culd_client: CuldClient) -> None:
    surface_id = 9002
    base_nodes = [
        {"node_id": f"n{i}", "role": "button", "name": f"Btn {i}", "value": "", "focused": False}
        for i in range(5)
    ]

    # Snapshot 1: initial 5 nodes added
    d1 = culd_client.axtree_delta(surface_id=surface_id, nodes=base_nodes)
    assert d1["changed"] is True
    assert d1["generation"] == 1
    assert {n["node_id"] for n in d1["added"]} == {n["node_id"] for n in base_nodes}
    assert d1["removed"] == []
    assert d1["modified"] == []

    # Snapshot 2: identical snapshot reports unchanged
    d2 = culd_client.axtree_delta(surface_id=surface_id, nodes=base_nodes)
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

    d3 = culd_client.axtree_delta(surface_id=surface_id, nodes=mutated_nodes)
    assert d3["changed"] is True
    assert len(d3["added"]) == 1
    assert len(d3["removed"]) == 1
    assert len(d3["modified"]) == 1
    assert d3["unchanged_count"] == 3
    assert float(d3["elapsed_ms"]) < 5.0


def test_python_client_input_validation() -> None:
    client = CuldClient(host="127.0.0.1", port=0)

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
