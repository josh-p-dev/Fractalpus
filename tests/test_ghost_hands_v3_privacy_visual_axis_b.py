"""M5 Ghost Hands v3 — Hard Privacy Rail, Visual PR Gate & Axis B Gauntlet tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.ghost_hands import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
    run_axis_b_gauntlet,
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.axis_b_gauntlet import RECEIPT_FILENAME
from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb
from fractalpus.ghost_hands.visual_pr_gate import (
    VisualPrGate,
    VisualPrGateConfig,
)
from fractalpus.ghost_hands.visual_qa_runner import CaptureContainmentError
from fractalpus.smartscripts.trajectory_cerebellum import (
    HOSTED_JEV_VISION_EXECUTION_KIND,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_rgb(width: int, height: int, *, drift_box: bool = False) -> bytes:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if drift_box and 0 <= x < width // 2 and 0 <= y < height // 2:
                val = 255 if ((x + y) % 8 < 4) else 0
                buf[idx] = val
                buf[idx + 1] = 255 - val
                buf[idx + 2] = val
            else:
                buf[idx] = 32
                buf[idx + 1] = 64
                buf[idx + 2] = 96
    return bytes(buf)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    raw = json.dumps(filtered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# 1. Hard Privacy Rail Tests
# ---------------------------------------------------------------------------


def test_capture_containment_error_is_subclass_of_private_path_violation() -> None:
    assert issubclass(CaptureContainmentError, PrivatePathViolationError)
    assert issubclass(CaptureContainmentError, ValueError)


@pytest.mark.parametrize(
    "bad_path_factory",
    [
        lambda root: root,
        lambda root: root / "fractalpus" / "cul",
        lambda root: root / ".ops",
        lambda root: root / ".ops" / "captures",
        lambda root: root / "foo.cul-capture.png",
    ],
)
def test_privacy_rail_blocks_repo_and_ops_paths(bad_path_factory: Any) -> None:
    target = bad_path_factory(REPO_ROOT)
    assert is_inside_git_repo_or_worktree(target) is True
    with pytest.raises(PrivatePathViolationError):
        validate_private_output_dir(target, repo_root=REPO_ROOT, create=True)
    with pytest.raises(PrivatePathViolationError):
        validate_private_capture_path(target, repo_root=REPO_ROOT)


def test_privacy_rail_blocks_simulated_git_worktree(tmp_path: Path) -> None:
    wt = tmp_path / "sim_worktree"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /nowhere/.git/worktrees/sim\n", encoding="utf-8")
    nested = wt / "out" / "sub"
    capture = wt / "shot.cul-capture.png"

    assert is_inside_git_repo_or_worktree(nested) is True
    assert is_inside_git_repo_or_worktree(capture) is True

    with pytest.raises(PrivatePathViolationError):
        validate_private_output_dir(nested, repo_root=REPO_ROOT, create=True)
    assert not nested.exists()

    with pytest.raises(PrivatePathViolationError):
        validate_private_capture_path(capture, repo_root=REPO_ROOT)


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   ",
        "captures/out",
        "relative.cul-capture.png",
        "bad\x00path",
        r"\\server\share\out",
    ],
)
def test_privacy_rail_blocks_malformed_relative_unc_and_nul(bad_raw: str) -> None:
    with pytest.raises(PrivatePathViolationError):
        validate_private_output_dir(bad_raw, repo_root=REPO_ROOT, create=True)
    with pytest.raises(PrivatePathViolationError):
        validate_private_capture_path(bad_raw, repo_root=REPO_ROOT)


def test_privacy_rail_blocks_dotdot_traversal(tmp_path: Path) -> None:
    traversal = str(tmp_path / "a" / ".." / "b")
    with pytest.raises(PrivatePathViolationError):
        validate_private_output_dir(traversal, repo_root=REPO_ROOT, create=True)
    with pytest.raises(PrivatePathViolationError):
        validate_private_capture_path(traversal, repo_root=REPO_ROOT)


def test_privacy_rail_blocks_symlink_into_git_repo(tmp_path: Path) -> None:
    link = tmp_path / "repo_link"
    try:
        os.symlink(REPO_ROOT, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"OS does not permit directory symlinks: {exc}")

    with pytest.raises(PrivatePathViolationError):
        validate_private_output_dir(link / "out", repo_root=REPO_ROOT, create=True)
    with pytest.raises(PrivatePathViolationError):
        validate_private_capture_path(link / "shot.cul-capture.png", repo_root=REPO_ROOT)


def test_privacy_rail_accepts_external_tmp_dir(tmp_path: Path) -> None:
    ext_dir = tmp_path / "private_ext" / "run1"
    assert not ext_dir.exists()
    resolved = validate_private_output_dir(ext_dir, repo_root=REPO_ROOT, create=True)
    assert resolved.is_dir()

    cap_path = validate_private_capture_path(
        ext_dir / "ok.cul-capture.png",
        repo_root=REPO_ROOT,
    )
    assert cap_path.parent == resolved


# ---------------------------------------------------------------------------
# 2. Deterministic-First Visual PR Gate Tests
# ---------------------------------------------------------------------------


def test_visual_pr_gate_identical_pair_pruned_local_zero_cost(tmp_path: Path) -> None:
    png = encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=False))
    base_path = tmp_path / "base.png"
    cand_path = tmp_path / "cand.png"
    base_path.write_bytes(png)
    cand_path.write_bytes(png)

    gate = VisualPrGate(
        VisualPrGateConfig(tile_grid=(2, 2), allow_tier3_vlm=False, paid_budget_usd=0.0)
    )
    receipt = gate.verify_pair(base_path, cand_path)

    assert receipt.verdict == "PASS"
    assert receipt.total_cost_usd == 0.0
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert receipt.tier3_escalated is False
    assert receipt.dhash_pruned_tiles == receipt.tiles_total
    assert receipt.tiles_total > 0


def test_visual_pr_gate_drifted_pair_local_only(tmp_path: Path) -> None:
    base_path = tmp_path / "base.png"
    cand_path = tmp_path / "drift.png"
    base_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=False)))
    cand_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=True)))

    gate = VisualPrGate(
        VisualPrGateConfig(tile_grid=(2, 2), allow_tier3_vlm=False, paid_budget_usd=0.0)
    )
    receipt = gate.verify_pair(base_path, cand_path)

    assert len(receipt.mutated_tiles) > 0
    assert any(t.dhash_hamming > 0 for t in receipt.mutated_tiles)
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert receipt.total_cost_usd == 0.0
    assert receipt.tier3_escalated is False


def test_visual_pr_gate_drifted_pair_escalates_tier3(tmp_path: Path) -> None:
    base_path = tmp_path / "base.png"
    cand_path = tmp_path / "drift.png"
    base_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=False)))
    cand_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=True)))

    calls: list[int] = []

    def _ask_pack(
        _state: Any,
        questions: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls.append(1)
        answers = {
            q["id"]: {"answer": "yes", "probability": 0.92}
            for q in (questions or [])
            if isinstance(q, dict) and "id" in q
        }
        return {
            "status": "ok",
            "answers": answers,
            "input_tokens": 120,
            "output_tokens": 16,
            "cost_usd": 0.001,
        }

    gate = VisualPrGate(
        VisualPrGateConfig(tile_grid=(2, 2), allow_tier3_vlm=True, paid_budget_usd=0.05)
    )
    receipt = gate.verify_pair(base_path, cand_path, ask_pack_fn=_ask_pack)

    assert calls
    assert receipt.tier3_escalated is True
    assert receipt.execution_kind == HOSTED_JEV_VISION_EXECUTION_KIND
    assert len(receipt.mutated_tiles) > 0


def test_visual_pr_gate_optional_culd_client_happy_and_fallback(tmp_path: Path) -> None:
    base_path = tmp_path / "base.png"
    cand_path = tmp_path / "cand.png"
    png = encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=False))
    base_path.write_bytes(png)
    cand_path.write_bytes(png)

    class _HappyCuldClient:
        def __init__(self) -> None:
            self.calls = 0

        def perception_batch_diff(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "surface_id": kwargs.get("surface_id", 1),
                "generation": 1,
                "total_tiles": 4,
                "dirty_count": 0,
                "exact_matches": 4,
                "perceptually_unchanged": 0,
                "dirty_tiles": [],
                "coalesced_regions": [],
                "elapsed_us": 120,
                "elapsed_ms": 0.12,
                "under_15ms_sla": True,
            }

    class _FailingCuldClient:
        def perception_batch_diff(self, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("culd disconnected")

    happy = _HappyCuldClient()
    gate_happy = VisualPrGate(
        VisualPrGateConfig(tile_grid=(2, 2), culd_client=happy)
    )
    rec_happy = gate_happy.verify_pair(base_path, cand_path)
    assert rec_happy.verdict == "PASS"
    assert rec_happy.execution_kind == EXECUTION_KIND_LOCAL
    assert happy.calls == 1

    gate_fallback = VisualPrGate(
        VisualPrGateConfig(tile_grid=(2, 2), culd_client=_FailingCuldClient())
    )
    rec_fallback = gate_fallback.verify_pair(base_path, cand_path)
    assert rec_fallback.verdict == "PASS"
    assert rec_fallback.execution_kind == EXECUTION_KIND_LOCAL


def test_visual_pr_gate_verify_live_dxgi_blocks_in_repo_path(tmp_path: Path) -> None:
    base_path = tmp_path / "base.png"
    base_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, drift_box=False)))
    gate = VisualPrGate(VisualPrGateConfig())
    with pytest.raises(PrivatePathViolationError):
        gate.verify_live_dxgi(base_path, screenshot_out=REPO_ROOT / "bad.cul-capture.png")


# ---------------------------------------------------------------------------
# 3. Axis B Gauntlet E2E Tests
# ---------------------------------------------------------------------------


def test_axis_b_gauntlet_rejects_in_repo_output_dir() -> None:
    target = REPO_ROOT / ".ops" / "should_not_exist_axis_b_test"
    with pytest.raises(PrivatePathViolationError):
        run_axis_b_gauntlet(target, repo_root=REPO_ROOT, run_live_chrome=False)
    assert not target.exists()


def test_axis_b_gauntlet_e2e_loopback(tmp_path: Path) -> None:
    out_dir = tmp_path / "axis_b_out"
    receipt = run_axis_b_gauntlet(
        out_dir,
        repo_root=REPO_ROOT,
        chrome_tabs=6,
        run_live_chrome=False,
    )

    assert receipt["ok"] is True
    gates = receipt["gates"]
    required_gates = {
        "privacy_rail_gate",
        "chrome_6_tabs_and_hdesk_gate",
        "tier_b_pause_gate",
        "cerebellum_and_demotion_gate",
        "visual_pr_gate_check",
    }
    assert required_gates.issubset(gates.keys())
    for name, gate in gates.items():
        assert gate["passed"] is True, f"Sub-gate failed: {name} -> {gate}"

    assert gates["chrome_6_tabs_and_hdesk_gate"]["completed_tabs"] == 6
    assert gates["chrome_6_tabs_and_hdesk_gate"]["provenance"] == "loopback_http_fallback"
    assert gates["tier_b_pause_gate"]["tier_b_paused"] is True
    assert gates["tier_b_pause_gate"]["siblings_completed"] == 2
    assert gates["cerebellum_and_demotion_gate"]["compiled_playbooks_count"] >= 3
    assert gates["cerebellum_and_demotion_gate"]["demotion_probe"]["equivalent"] is True

    receipt_path = out_dir / RECEIPT_FILENAME
    assert receipt_path.is_file()
    disk_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_data["receipt_sha256"] == _canonical_sha256(disk_data)
    assert disk_data["receipt_sha256"] == receipt["receipt_sha256"]
    assert sys.platform != ""
