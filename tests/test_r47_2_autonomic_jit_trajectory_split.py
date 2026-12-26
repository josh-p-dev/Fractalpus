"""Behavioral and structural tests for the R47.2a trajectory_cerebellum cell split.

Anti-cement design:
- No hardcoded cell file counts, symbol counts, or ``__all__`` length pins.
- Verifies facade/cell LOC budgets, fresh-subprocess import hygiene (zero cycles),
  dynamic package discovery, backward-compatible facade exports, real behavioral
  end-to-end flows, and monkeypatch seams routed through the facade module.
"""

from __future__ import annotations

import copy
import importlib
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

import fractalpus.smartscripts as smartscripts
import fractalpus.smartscripts.trajectory_cerebellum as tc
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    CliAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftSignal,
    GroundingCascadeDriftResolver,
    PlaybookIntegrityError,
    ProceduralCerebellumCompiler,
    ProceduralCerebellumEngine,
    TierBCompilationBlockedError,
    TrajectoryStep,
    _analyze_cluster_parametrization,
    _decode_frame_to_rgb,
    _estimate_jev_cost_usd,
    _evaluate_step_postconditions,
    cluster_trajectories,
    compute_anchor_ring_fingerprints,
    compute_dhash_hamming,
    compute_trajectory_fingerprint,
    is_tier_b_blocked_step,
    normalize_trajectory,
    populate_desktop_anchor_ring,
    resolve_local_anchor_ring_drift,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FACADE_PATH = _REPO_ROOT / "fractalpus" / "smartscripts" / "trajectory_cerebellum.py"
_TRAJECTORY_CELLS_DIR = (
    _REPO_ROOT / "fractalpus" / "smartscripts" / "cerebellum_cells" / "trajectory"
)


# ---------------------------------------------------------------------------
# Helpers (Synthetic In-Memory Scenes & Trajectory Builders)
# ---------------------------------------------------------------------------


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return
    stride = width * 3
    row = bytes(color) * (x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_glyph(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    pattern_id: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(2, size // 6)
    cell = max(2, (size - 2 * m) // 3)
    masks = (0b101100011, 0b011010110, 0b110001101, 0b100111010, 0b010101111)
    mask = masks[pattern_id % len(masks)]
    for r in range(3):
        for c in range(3):
            if (mask >> (r * 3 + c)) & 1:
                _draw_rect(
                    buf,
                    width,
                    height,
                    x + m + c * cell,
                    y + m + r * cell,
                    cell,
                    cell,
                    fg,
                )


def _synth_toolbar_scene(
    width: int,
    height: int,
    *,
    target_xy: tuple[int, int],
    target_size: int = 30,
    target_pattern: int = 2,
    siblings: list[tuple[int, int, int, int]] | None = None,
) -> tuple[tuple[int, int, bytes], tuple[int, int, int, int], list[dict[str, Any]]]:
    buf = bytearray(bytes((232, 236, 242)) * (width * height))
    sib_meta: list[dict[str, Any]] = []
    for sx, sy, ssize, spat in siblings or []:
        _draw_glyph(buf, width, height, sx, sy, ssize, spat, (58, 72, 92), (235, 240, 246))
        sib_meta.append({"bbox": (sx, sy, ssize, ssize), "role": "button", "label": f"sib_{spat}"})
    tx, ty = target_xy
    _draw_glyph(buf, width, height, tx, ty, target_size, target_pattern, (34, 62, 120), (245, 248, 255))
    return (width, height, bytes(buf)), (tx, ty, target_size, target_size), sib_meta


def _make_cli_trajectory(
    trajectory_id: str,
    target: str,
    *,
    workflow_name: str = "inspect_status",
    provenance: str = "live_execution",
    verified: bool = True,
) -> ActionTrajectory:
    return ActionTrajectory(
        trajectory_id=trajectory_id,
        workflow_name=workflow_name,
        inputs={"target": target},
        outputs={"exit_code": 0, "target": target},
        verified=verified,
        provenance=provenance,
        steps=[
            TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                params={"command": f"echo check {target}"},
                cli_anchor=CliAnchor(
                    argv=["echo", "check", target],
                    expected_exit_code=0,
                ),
                expected_outputs={"exit_code": 0},
                outputs={"exit_code": 0},
                succeeded=True,
            ),
            TrajectoryStep(
                step_index=1,
                modality="cli",
                action="assert_exit",
                params={"expected": 0},
                cli_anchor=CliAnchor(expected_exit_code=0),
                expected_outputs={"exit_code": 0},
                outputs={"exit_code": 0},
                succeeded=True,
            ),
        ],
    )


def _encode_rgb_png(width: int, height: int, rgb: bytes) -> bytes:
    """Encode an 8-bit RGB buffer into a valid PNG byte stream using stdlib only."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    stride = width * 3
    raw_rows = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


# ---------------------------------------------------------------------------
# 1. LOC Budget & Zero Circular Imports
# ---------------------------------------------------------------------------


def test_facade_and_cell_loc_budgets() -> None:
    assert _FACADE_PATH.is_file(), f"Missing facade: {_FACADE_PATH}"
    facade_loc = _line_count(_FACADE_PATH)
    assert facade_loc < 300, f"Facade must be < 300 LOC, got {facade_loc}"

    assert _TRAJECTORY_CELLS_DIR.is_dir(), f"Missing cell dir: {_TRAJECTORY_CELLS_DIR}"
    cell_files = sorted(p for p in _TRAJECTORY_CELLS_DIR.rglob("*.py"))
    assert cell_files, "Expected Python cell modules under cerebellum_cells/trajectory/"
    for cell_path in cell_files:
        loc = _line_count(cell_path)
        assert loc < 900, f"Cell {cell_path.name} must be < 900 LOC, got {loc}"


def test_fresh_subprocess_import_has_zero_cycles() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import fractalpus.smartscripts.trajectory_cerebellum"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (
        f"Fresh import failed (rc={result.returncode}):\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )


# ---------------------------------------------------------------------------
# 2. Dynamic Discovery Checks
# ---------------------------------------------------------------------------


def test_cerebellum_cells_dynamic_discovery_and_exports() -> None:
    cells_pkg = importlib.import_module("fractalpus.smartscripts.cerebellum_cells")
    traj_pkg = importlib.import_module("fractalpus.smartscripts.cerebellum_cells.trajectory")

    assert hasattr(cells_pkg, "trajectory")
    assert cells_pkg.trajectory is traj_pkg
    # Must tolerate optional sibling subpackages such as `compiler` being absent.
    assert "compiler" not in getattr(cells_pkg, "__dict__", {}) or cells_pkg.compiler is not None

    exported = getattr(traj_pkg, "__all__", None)
    assert isinstance(exported, (list, tuple)) and len(exported) > 0
    for symbol in exported:
        assert not symbol.startswith("_"), f"Private symbol leaked into __all__: {symbol}"
        assert hasattr(traj_pkg, symbol), f"Exported symbol missing from package: {symbol}"


# ---------------------------------------------------------------------------
# 3. Backward-Compatibility Contract
# ---------------------------------------------------------------------------


def test_all_symbol_map_entries_and_internal_compiler_helpers_importable() -> None:
    mapped_symbols = [
        name
        for name, submod in smartscripts._SYMBOL_TO_SUBMODULE.items()
        if submod == "trajectory_cerebellum"
    ]
    assert mapped_symbols, "Expected symbols mapped to trajectory_cerebellum"
    for name in mapped_symbols:
        assert hasattr(tc, name), f"Missing backward-compat symbol on facade: {name}"
        assert hasattr(smartscripts, name), f"Missing lazy export on smartscripts: {name}"

    assert callable(_analyze_cluster_parametrization)
    assert callable(_evaluate_step_postconditions)
    assert getattr(tc, "_analyze_cluster_parametrization") is _analyze_cluster_parametrization
    assert getattr(tc, "_evaluate_step_postconditions") is _evaluate_step_postconditions


# ---------------------------------------------------------------------------
# 4. Behavioral E2E Tests
# ---------------------------------------------------------------------------


def test_normalization_fingerprinting_clustering_and_parametrization() -> None:
    traj_a = _make_cli_trajectory("t-1", "alpha")
    traj_a.metadata["note"] = "token=sk-1234567890abcdef"
    traj_b = _make_cli_trajectory("t-2", "beta")

    norm_a = normalize_trajectory(traj_a)
    assert "sk-1234567890abcdef" not in str(norm_a.metadata)
    assert "<REDACTED>" in str(norm_a.metadata)

    fp_a = compute_trajectory_fingerprint(traj_a)
    fp_b = compute_trajectory_fingerprint(traj_b)
    assert fp_a == fp_b
    assert isinstance(fp_a, str) and len(fp_a) == 64

    clusters = cluster_trajectories([traj_a, traj_b], min_support=2, require_live_provenance=True)
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.support_count == 2
    assert cluster.verified_count == 2
    assert cluster.fingerprint == fp_a

    inferred_params, var_fields, templated_steps, _invariant_count = (
        _analyze_cluster_parametrization(cluster.trajectories)
    )
    assert inferred_params or var_fields
    assert len(templated_steps) == 2


@pytest.mark.parametrize(
    ("label", "step"),
    [
        (
            "payment",
            TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="click",
                params={"label": "Submit Payment"},
                desktop_anchor=DesktopAnchor(window_title_pattern="Checkout", uia_name="Pay Now"),
            ),
        ),
        (
            "destructive",
            TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                params={"command": "rm -rf /tmp/prod"},
                cli_anchor=CliAnchor(argv=["rm", "-rf", "/tmp/prod"]),
            ),
        ),
        (
            "auth_wall_mfa",
            TrajectoryStep(
                step_index=0,
                modality="browser",
                action="type",
                params={"label": "Enter 2FA TOTP authenticator code"},
            ),
        ),
        (
            "captcha",
            TrajectoryStep(
                step_index=0,
                modality="browser",
                action="click",
                params={"label": "Complete reCAPTCHA verify you are human"},
            ),
        ),
    ],
)
def test_tier_b_compilation_blocking(label: str, step: TrajectoryStep) -> None:
    blocked, reason = is_tier_b_blocked_step(step)
    assert blocked is True, f"Expected Tier-B block for {label}"
    assert reason

    t1 = ActionTrajectory(trajectory_id=f"{label}-1", workflow_name=f"wf_{label}", steps=[step])
    t2 = ActionTrajectory(
        trajectory_id=f"{label}-2", workflow_name=f"wf_{label}", steps=[copy.deepcopy(step)]
    )
    compiler = ProceduralCerebellumCompiler(min_support=2, require_live_provenance=True)
    with pytest.raises(TierBCompilationBlockedError):
        compiler.compile_trajectories([t1, t2])


def test_anchor_ring_fingerprints_and_local_drift_resolution() -> None:
    ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
        320,
        200,
        target_xy=(120, 72),
        target_size=30,
        target_pattern=3,
        siblings=[(64, 72, 26, 1), (176, 72, 26, 2)],
    )
    shifted_frame, shifted_bbox, shifted_sibs = _synth_toolbar_scene(
        320,
        200,
        target_xy=(148, 86),
        target_size=30,
        target_pattern=3,
        siblings=[(92, 86, 26, 1), (204, 86, 26, 2)],
    )

    fp_ref = compute_anchor_ring_fingerprints(ref_bbox, frame_rgb=ref_frame, siblings=ref_sibs)
    fp_shift = compute_anchor_ring_fingerprints(
        shifted_bbox, frame_rgb=shifted_frame, siblings=shifted_sibs
    )
    assert fp_ref["inner_ring_dhash"]
    assert fp_ref["outer_ring_dhash"]
    assert fp_ref["roi_norm_milli"] is not None
    assert compute_dhash_hamming(fp_ref["inner_ring_dhash"], fp_shift["inner_ring_dhash"]) == 0

    anchor = DesktopAnchor(window_title_pattern="Design Canvas", uia_name="Export SVG")
    assert populate_desktop_anchor_ring(anchor, bbox=ref_bbox, frame_rgb=ref_frame, siblings=ref_sibs)
    assert anchor.has_anchor_ring()

    step = TrajectoryStep(
        step_index=0,
        modality="desktop",
        action="click",
        params={"label": "Export SVG"},
        desktop_anchor=anchor,
    )
    playbook = CompiledPlaybook(
        playbook_id="pb-ring-test",
        workflow_name="ring_test",
        version=1,
        steps=[step],
    ).seal()
    signal = DriftSignal(
        playbook_id=playbook.playbook_id,
        playbook_version=1,
        step_index=0,
        modality="desktop",
        drift_kind="missing_uia_node",
        reason="icon shifted",
        expected_anchor=anchor.to_dict(),
        observed_state={
            "candidate_regions": [
                {
                    "bbox": list(shifted_bbox),
                    "roi_norm_milli": list(fp_shift["roi_norm_milli"]),
                    "inner_ring_dhash": fp_shift["inner_ring_dhash"],
                    "outer_ring_dhash": fp_shift["outer_ring_dhash"],
                    "sibling_offsets": fp_shift["sibling_offsets"],
                }
            ]
        },
    )

    resolution = resolve_local_anchor_ring_drift(signal, step, playbook)
    assert resolution is not None
    assert resolution.resolved is True
    assert resolution.tokens_used == 0
    assert resolution.estimated_cost_usd == 0.0
    assert resolution.patched_step is not None
    assert resolution.patched_step.desktop_anchor is not None
    assert resolution.patched_step.desktop_anchor.roi_norm_milli == fp_shift["roi_norm_milli"]


def test_compile_seal_tamper_detection_and_zero_cost_replay() -> None:
    t1 = _make_cli_trajectory("c-1", "alpha")
    t2 = _make_cli_trajectory("c-2", "beta")

    compiler = ProceduralCerebellumCompiler(min_support=2, require_live_provenance=True)
    playbook, compile_receipt = compiler.compile_trajectories([t1, t2])
    assert compile_receipt.verified is True
    assert playbook.verify_seal() == (True, "ok")

    engine = ProceduralCerebellumEngine()
    receipt, _updated, heal = engine.replay(
        playbook,
        {"target": "gamma"},
        step_executor=lambda _step, _inputs, _outputs: {
            "ok": True,
            "exit_code": 0,
            "outputs": {"exit_code": 0, "target": "gamma"},
        },
    )
    assert receipt.verified is True
    assert receipt.tokens_used == 0
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.execution_tier == "local_deterministic_smartscript"
    assert heal is None

    # Tampering must fail seal verification and raise PlaybookIntegrityError on replay.
    tampered = copy.deepcopy(playbook)
    tampered.workflow_name = "tampered_workflow"
    seal_ok, _seal_reason = tampered.verify_seal()
    assert seal_ok is False
    with pytest.raises(PlaybookIntegrityError):
        engine.replay(
            tampered,
            {"target": "gamma"},
            step_executor=lambda _step, _inputs, _outputs: {"ok": True, "exit_code": 0},
        )


# ---------------------------------------------------------------------------
# 5. Facade Monkeypatch Seam Tests
# ---------------------------------------------------------------------------


def test_facade_monkeypatch_seams_take_effect_in_cells(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 5a. Real PNG decoding flows cleanly through dhash._decode_frame_to_rgb and anchor-ring population.
    frame_rgb, target_bbox, sibs = _synth_toolbar_scene(
        64,
        48,
        target_xy=(20, 12),
        target_size=18,
        target_pattern=1,
        siblings=[(4, 12, 12, 2)],
    )
    png_path = tmp_path / "anchor_scene.png"
    png_path.write_bytes(_encode_rgb_png(*frame_rgb))
    png_bytes = png_path.read_bytes()

    decoded = _decode_frame_to_rgb(image_bytes=png_bytes)
    assert decoded == frame_rgb

    anchor = DesktopAnchor(window_title_pattern="Editor", uia_name="Export")
    assert populate_desktop_anchor_ring(
        anchor,
        bbox=target_bbox,
        image_bytes=png_bytes,
        siblings=sibs,
    )
    assert anchor.has_anchor_ring()

    # 5b. Public cascade= and ax_nodes_provider= injection on GroundingCascadeDriftResolver.
    seen_calls: list[dict[str, Any]] = []
    sample_ax_nodes = [{"role": "button", "name": "Save As", "bbox": [10, 20, 40, 24]}]

    class _StubCascade:
        def ground(
            self,
            target: Any,
            *,
            ax_nodes: Any = None,
            image_bytes: Any = None,
            visual_drift_detected: bool = False,
        ) -> dict[str, Any]:
            seen_calls.append(
                {
                    "target": target,
                    "ax_nodes": ax_nodes,
                    "image_bytes": image_bytes,
                    "visual_drift_detected": visual_drift_detected,
                }
            )
            return {
                "hit": True,
                "tier_used": "tier0_axtree",
                "execution_kind": "local_zero_cost",
                "bbox": [10, 20, 40, 24],
                "center": [30, 32],
                "anchor": {"uia_name": "Save As"},
                "reason": "matched_ax_node",
            }

    resolver = GroundingCascadeDriftResolver(
        cascade=_StubCascade(),
        ax_nodes_provider=lambda _sig, _step: sample_ax_nodes,
        enable_local_anchor_ring=False,
    )
    step = TrajectoryStep(
        step_index=0,
        modality="desktop",
        action="click",
        desktop_anchor=DesktopAnchor(window_title_pattern="App", uia_name="Save"),
    )
    playbook = CompiledPlaybook(
        playbook_id="pb-seam",
        workflow_name="seam",
        version=1,
        steps=[step],
    ).seal()
    signal = DriftSignal(
        playbook_id=playbook.playbook_id,
        playbook_version=1,
        step_index=0,
        modality="desktop",
        drift_kind="missing_uia_node",
        reason="seam check",
        expected_anchor={},
        observed_state={},
    )
    res = resolver(signal, step, playbook)
    assert len(seen_calls) == 1
    assert seen_calls[0]["ax_nodes"] == sample_ax_nodes
    assert seen_calls[0]["visual_drift_detected"] is False
    assert res.resolved is True
    assert res.tokens_used == 0
    assert res.estimated_cost_usd == 0.0
    assert res.patched_step is not None
    assert res.patched_step.desktop_anchor is not None
    assert res.patched_step.desktop_anchor.uia_name == "Save As"

    # 5c. estimate_hosted_jev_cost_usd seam on facade takes effect in drift_models.
    cost_calls: list[tuple[int, int]] = []

    def _fake_estimate_cost(in_tok: int, out_tok: int) -> float:
        cost_calls.append((in_tok, out_tok))
        return 0.123456

    monkeypatch.setattr(tc, "estimate_hosted_jev_cost_usd", _fake_estimate_cost)
    assert _estimate_jev_cost_usd(500, 50) == pytest.approx(0.123456)
    assert cost_calls == [(500, 50)]
