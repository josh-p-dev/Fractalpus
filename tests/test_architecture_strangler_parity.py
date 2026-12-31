"""Behavioral parity and Amdahl strangler-fig architectural invariants (#4355).

Verifies:
1. Decomposed facades import cleanly, export public entrypoints, and delegate to their extracted cell modules.
2. VisualVerificationEngine preserves public API and real Tier-0/Tier-1 behavior.
3. CanonicalRouter S0/S1/S2 dispatch wires cleanly with SubscriptionArbitrageRouter,
   ContextualThompsonBandit, and SS-31 intervention credit while preserving invariants.
4. Contention radar no longer flags the four decomposed files as >400-LOC locks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect.contention_radar import scan_contention
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.routing.subscription_arbitrage import (
    OPENROUTER_PROVIDER_SORT,
    ArbitrageTaskSignal,
    SubscriptionArbitrageRouter,
    SubstrateCapacitySignal,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_CELL_LOC = 400

DECOMPOSED_GODFILES: tuple[str, ...] = (
    "fractalpus/bus/launch.py",
    "fractalpus/bus/retire.py",
    "fractalpus/ghost_hands/visual_engine.py",
    "crates/fractalpus-ghost-hands/src/bin/ghost_hands_cli.rs",
)


def _line_count(path: Path) -> int:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return sum(1 for _ in fh)


def _assert_cell_dir_has_files(cell_dir: Path, suffix: str) -> list[Path]:
    assert cell_dir.is_dir(), f"Expected cell directory to exist: {cell_dir.relative_to(REPO_ROOT)}"
    files = sorted(
        p for p in cell_dir.rglob(f"*{suffix}") if p.is_file() and "__pycache__" not in p.parts
    )
    assert files, f"Expected at least one *{suffix} file in {cell_dir.relative_to(REPO_ROOT)}"
    return files


def _assert_dir_files_within_loc(cell_dir: Path, suffix: str, *, limit: int = MAX_CELL_LOC) -> None:
    files = _assert_cell_dir_has_files(cell_dir, suffix)
    oversized = [
        (p.relative_to(REPO_ROOT).as_posix(), _line_count(p))
        for p in files
        if _line_count(p) > limit
    ]
    assert not oversized, f"Files exceeding {limit} LOC: {oversized}"


def _make_ppm_p6(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    return header + bytes(rgb) * (width * height)


# ---------------------------------------------------------------------------
# 1. Facade & Cell Line-Count Invariants (<= 400 LOC)
# ---------------------------------------------------------------------------


def test_bus_launch_facade_and_cells_parity() -> None:
    from fractalpus.bus import launch
    from fractalpus.bus.launch_cells import batch_dispatch, batch_runner, cli

    facade = REPO_ROOT / "fractalpus" / "bus" / "launch.py"
    assert facade.is_file()
    _assert_cell_dir_has_files(REPO_ROOT / "fractalpus" / "bus" / "launch_cells", ".py")

    for name in ("cmd_launch", "cmd_launch_one", "register_launch_commands"):
        assert name in launch.__all__, f"launch.__all__ missing {name}"
        assert callable(getattr(launch, name)), f"launch.{name} is not callable"

    assert launch._cmd_launch_impl is batch_runner.cmd_launch
    assert launch._register_launch_commands_impl is cli.register_launch_commands
    assert launch.execute_batch_rpcs is batch_dispatch.execute_batch_rpcs


def test_bus_retire_facade_and_cells_parity() -> None:
    from fractalpus.bus import retire
    from fractalpus.bus.retire_cells import batch, cli_register, commands, targets

    facade = REPO_ROOT / "fractalpus" / "bus" / "retire.py"
    assert facade.is_file()
    _assert_cell_dir_has_files(REPO_ROOT / "fractalpus" / "bus" / "retire_cells", ".py")

    expected = (
        "cmd_retire",
        "cmd_rotate",
        "cmd_rotate_shift",
        "cmd_close_wave",
        "register_retire_commands",
        "execute_batch_retire",
        "parse_batch_cids",
        "resolve_retire_targets",
    )
    for name in expected:
        assert name in retire.__all__, f"retire.__all__ missing {name}"
        assert callable(getattr(retire, name)), f"retire.{name} is not callable"

    assert retire.execute_batch_retire is batch.execute_batch_retire
    assert retire.parse_batch_cids is targets.parse_batch_cids
    assert retire.resolve_retire_targets is targets.resolve_retire_targets
    assert retire._cmd_retire_impl is commands._cmd_retire
    assert retire._register_retire_commands_impl is cli_register.register_retire_commands


def test_visual_engine_facade_and_cells_parity() -> None:
    from fractalpus.ghost_hands import visual_engine as ve
    from fractalpus.ghost_hands.visual_cells import (
        ab_cli,
        capture_paths,
        capture_ring_buffer,
        diff_metrics,
    )

    facade = REPO_ROOT / "fractalpus" / "ghost_hands" / "visual_engine.py"
    assert facade.is_file()
    _assert_cell_dir_has_files(REPO_ROOT / "fractalpus" / "ghost_hands" / "visual_cells", ".py")

    assert ve.compute_image_diff_metrics is diff_metrics.compute_image_diff_metrics
    assert ve.validate_private_capture_path is capture_paths.validate_private_capture_path
    assert ve.run_ab_diff is ab_cli.run_ab_diff
    assert ve.enforce_capture_ring_buffer is capture_ring_buffer.enforce_capture_ring_buffer


def test_ghost_hands_cli_facade_and_cells_within_loc() -> None:
    src_dir = REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "src"
    facade = src_dir / "bin" / "ghost_hands_cli.rs"
    assert facade.is_file()
    assert _line_count(facade) <= MAX_CELL_LOC, (
        f"{facade.relative_to(REPO_ROOT)} has {_line_count(facade)} LOC (limit {MAX_CELL_LOC})"
    )
    _assert_dir_files_within_loc(src_dir / "cli_cells", ".rs")


def test_routing_package_facade_and_cells_parity() -> None:
    from fractalpus import routing
    from fractalpus.routing.canonical_router import CanonicalRouter
    from fractalpus.routing.thompson_bandit import ContextualThompsonBandit

    routing_dir = REPO_ROOT / "fractalpus" / "routing"
    assert (routing_dir / "canonical_router.py").is_file(), (
        "Expected fractalpus/routing/canonical_router.py to exist"
    )
    _assert_cell_dir_has_files(routing_dir / "bandit_cells", ".py")

    assert routing.CanonicalRouter is CanonicalRouter
    assert callable(routing.build_default_router)
    assert routing.SubscriptionArbitrageRouter is SubscriptionArbitrageRouter
    assert routing.ContextualThompsonBandit is ContextualThompsonBandit
    assert isinstance(routing.build_default_router(), CanonicalRouter)


# ---------------------------------------------------------------------------
# 2. Visual Engine Behavioral Parity
# ---------------------------------------------------------------------------


def test_visual_engine_public_symbols_importable() -> None:
    from fractalpus.ghost_hands import visual_engine as ve

    expected = (
        "VisualPrGate",
        "VisualPrGateConfig",
        "VisualVerificationEngine",
        "compute_image_diff_metrics",
        "verify_r7_before_after",
        "run_ab_diff",
        "run_visual_qa",
        "validate_private_capture_path",
        "_assert_kill_switch_clear",
        "_emit_visual_decision_effect",
        "_emit_ghost_hands_decision_effect",
    )
    missing = [name for name in expected if not hasattr(ve, name)]
    assert not missing, f"Missing expected symbols on visual_engine: {missing}"


def test_visual_engine_diff_html_snapshots_behavior() -> None:
    from fractalpus.ghost_hands.visual_engine import diff_html_snapshots

    base = "<html><body><main><h1>Status</h1><p>OK</p></main></body></html>"
    ok_same, findings_same = diff_html_snapshots(base, base)
    assert ok_same is True
    assert findings_same == []

    injected = "<html><body><main><h1>Status</h1><script>alert(1)</script></main></body></html>"
    ok_mut, findings_mut = diff_html_snapshots(base, injected)
    assert ok_mut is False
    assert "unexpected_script_tag_added" in findings_mut


def test_visual_engine_check_svg_structural_invariants_behavior() -> None:
    from fractalpus.ghost_hands.visual_engine import check_svg_structural_invariants

    valid_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><rect width="100" height="50"/></svg>'
    ok_valid, findings_valid = check_svg_structural_invariants(valid_svg)
    assert ok_valid is True
    assert findings_valid == []

    ok_empty, findings_empty = check_svg_structural_invariants("")
    assert ok_empty is False
    assert "empty_svg_document" in findings_empty

    ok_bad, findings_bad = check_svg_structural_invariants("<svg><unclosed></svg>")
    assert ok_bad is False
    assert any(f.startswith("invalid_xml:") for f in findings_bad)


def test_visual_engine_compute_image_diff_metrics_on_ppm_fixtures() -> None:
    from fractalpus.ghost_hands.visual_engine import compute_image_diff_metrics

    red = _make_ppm_p6(16, 16, (220, 20, 20))
    blue = _make_ppm_p6(16, 16, (20, 20, 220))

    same_metrics = compute_image_diff_metrics(red, red, tile_grid=(2, 2))
    assert same_metrics["exact_match"] is True
    assert same_metrics["mutated_tiles_count"] == 0
    assert same_metrics["mean_abs_diff"] == 0.0

    diff_metrics = compute_image_diff_metrics(red, blue, tile_grid=(2, 2))
    assert diff_metrics["exact_match"] is False
    assert diff_metrics["mutated_tiles_count"] > 0
    assert diff_metrics["mean_abs_diff"] > 0.0


def test_visual_engine_kill_switch_env_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.ghost_hands.visual_engine import _assert_kill_switch_clear

    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", "1")
    with pytest.raises(KillSwitchError):
        _assert_kill_switch_clear()


# ---------------------------------------------------------------------------
# 3. Canonical Router S0/S1/S2 Dispatch & SubscriptionArbitrageRouter Wiring
# ---------------------------------------------------------------------------


class _BiasAdvisor:
    """Custom SemanticRouteAdvisor boosting openrouter_floor even over healthy peers."""

    def __init__(self, target_scores: Mapping[str, float]) -> None:
        self._target_scores = dict(target_scores)

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        return {cap.substrate_id: float(self._target_scores.get(cap.substrate_id, 0.0)) for cap in capacities}


def test_routing_backwards_compatible_imports() -> None:
    from fractalpus.routing.intervention_credit import (
        apply_intervention_credit_to_bandit,
        update_scar_and_routing_trust,
    )
    from fractalpus.routing.subscription_arbitrage import ArbitrageDecision
    from fractalpus.routing.subscription_arbitrage import (
        SubscriptionArbitrageRouter as SARouter,
    )
    from fractalpus.routing.thompson_bandit import (
        BanditContextKey,
        ContextualThompsonBandit,
    )

    assert callable(apply_intervention_credit_to_bandit)
    assert callable(update_scar_and_routing_trust)
    assert SARouter is SubscriptionArbitrageRouter
    assert ArbitrageDecision is not None
    assert BanditContextKey is not None
    assert ContextualThompsonBandit is not None


def test_canonical_router_exports_from_routing_package() -> None:
    from fractalpus import routing
    from fractalpus.routing import canonical_router as cr

    expected = (
        "CanonicalRouter",
        "CanonicalRouteRequest",
        "CanonicalRouteResult",
        "DefaultS0SubstrateLayer",
        "S0SubstrateLayer",
        "S1SemanticAdvisorLayer",
        "S2BanditCreditLayer",
        "build_default_router",
    )
    for name in expected:
        assert hasattr(cr, name), f"canonical_router missing {name}"
        assert hasattr(routing, name), f"fractalpus.routing package missing export {name}"


def test_canonical_router_s0_s1_s2_and_invariants() -> None:
    from fractalpus.routing.canonical_router import (
        CanonicalRouteRequest,
        DefaultS0SubstrateLayer,
        build_default_router,
    )
    from fractalpus.routing.thompson_bandit import BanditContextKey

    s0 = DefaultS0SubstrateLayer()
    caps = s0.assess_capacities(env={"OPENROUTER_API_KEY": "sk-test", "JEV_API_KEY": "jev-test"})
    assert caps
    cap_ids = {c.substrate_id for c in caps}
    assert {"antigravity_bus", "codex_cli", "openrouter_floor", "hosted_jev_s1"}.issubset(cap_ids)

    # S1 advisor changes selection while hard degradation demotion stays enforced.
    degraded_caps = [
        SubstrateCapacitySignal(
            substrate_id="codex_cli",
            pricing_tier="subscription_zero_marginal",
            healthy=False,
            circuit_state="open",
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_floor",
            pricing_tier="openrouter_floor_s2",
            healthy=True,
            circuit_state="closed",
            provider_sort=OPENROUTER_PROVIDER_SORT,
        ),
        SubstrateCapacitySignal(
            substrate_id="antigravity_bus",
            pricing_tier="subscription_zero_marginal",
            healthy=True,
            circuit_state="closed",
        ),
    ]
    advisor = _BiasAdvisor({"codex_cli": 10.0, "openrouter_floor": 2.0, "antigravity_bus": 0.1})
    router = build_default_router()
    request = CanonicalRouteRequest(
        task=ArbitrageTaskSignal(
            task_id="strangler-parity-1",
            semantic_class="general_engineering",
            repo_stack="python",
            complexity_bucket="medium",
        ),
        capacities=degraded_caps,
        advisor=advisor,
    )
    result = router.route(request)
    assert result.decision.selected_substrate == "openrouter_floor"
    assert result.decision.openrouter_provider_sort == "price"
    assert result.decision.daily_budget_usd is None
    assert result.s1_advisor_used is True
    assert result.layers_engaged == ("S0", "S1", "S2")

    # Outcome feedback updates arbitrage posterior state cleanly.
    from fractalpus.routing.subscription_arbitrage import ArbitrageOutcome

    router.record_outcome(
        result,
        ArbitrageOutcome(
            decision_id=result.decision.decision_id,
            substrate_id=result.decision.selected_substrate,
            success=True,
            latency_ms=120.0,
            quality_score=0.95,
        ),
    )

    # S2 bandit selection + SS-31 credit updates priors.
    bandit = router.s2.bandit if hasattr(router, "s2") and hasattr(router.s2, "bandit") else router.bandit
    ctx = BanditContextKey(level="l3", role="builder", complexity_bucket="medium", repo_stack="python")
    before_alpha = bandit._get_or_create_posterior(ctx, "cruise").alpha
    credit_receipt: dict[str, Any] = router.apply_intervention_credit(
        [
            {
                "warning_id": "scar-test-1",
                "warning_source": "hook",
                "warning_issued": True,
                "plan_delta_detected": True,
                "outcome": "pass",
                "context": {
                    "level": "l3",
                    "role": "builder",
                    "complexity_bucket": "medium",
                    "repo_stack": "python",
                    "gear": "cruise",
                },
            }
        ]
    )
    assert credit_receipt["bandit_adjustments"] >= 1
    after_alpha = bandit._get_or_create_posterior(ctx, "cruise").alpha
    assert after_alpha > before_alpha


# ---------------------------------------------------------------------------
# 4. Contention Radar Verification
# ---------------------------------------------------------------------------


def test_contention_radar_decomposed_files_not_oversized_locks() -> None:
    report = scan_contention(REPO_ROOT, top_n=20, max_commits=50, emit_ledger=False)
    locks_by_path = {entry["path"]: entry for entry in report.get("top_locks", [])}
    oversized = [
        (rel, locks_by_path[rel]["lines"])
        for rel in DECOMPOSED_GODFILES
        if rel in locks_by_path and locks_by_path[rel]["lines"] > MAX_CELL_LOC
    ]
    assert not oversized, f"Decomposed files still flagged >{MAX_CELL_LOC} LOC by contention radar: {oversized}"
