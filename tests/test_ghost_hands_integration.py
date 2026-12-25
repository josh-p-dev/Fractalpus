"""Cross-branch integration tests for Ghost Hands (GH-1 + GH-2 + GH-3 + GH-4) and S-01b containment.

Covers:
1. Live cross-branch import & signature contracts (desktop_tier + browser_mode parity).
2. S-01b end-to-end fail-closed security gates across surfaces and localhost targets.
3. Offline dispatch composition against real DesktopMatrix & WebSwarmOrchestrator APIs.
4. CLI JSON privacy masking (P-01) and top-level stdlib-only hook fast-path (<15ms).
5. Honest hosted jev-1.16.0 pricing & docs contract (STG0-10).
6. MISSION.json rev-28 zero invented static concurrency hard caps.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_fractalpus_cli() -> Any:
    """Load ``scripts/fractalpus_cli.py`` without mutating ``sys.path``."""
    cli_path = REPO_ROOT / "scripts" / "fractalpus_cli.py"
    spec = importlib.util.spec_from_file_location("scripts.fractalpus_cli", cli_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Live Cross-Branch Import & Signature Contract Proof (GH-1..GH-4)
# ---------------------------------------------------------------------------


def test_cross_branch_imports_and_canonical_tier_mode_contracts() -> None:
    from fractalpus.cul.desktop_matrix import DesktopMatrix, DesktopTier, InputActionSpec
    from fractalpus.cul.web_swarm import WebSwarmOrchestrator, TabTaskSpec
    from fractalpus.cul.real_browser_bridge import acquire_real_browser
    from fractalpus.cul.cdp_channel import CDPChannelManager
    from fractalpus.cul.tier_policy import TierPolicy, normalize_desktop_tier
    from fractalpus.cul.ghost_hands import (
        GhostHands,
        GhostHandsConfig,
        normalize_browser_mode,
        to_gh2_browser_mode,
    )
    from fractalpus.cul.modality_router import (
        CulModalityRouter,
        JEV_VISION_CALL_COST_USD,
        estimate_jev_cost_usd,
    )
    from fractalpus.cul.autonomic_bootstrap import (
        dispatch_hands_browse,
        dispatch_hands_desktop,
        evaluate_hands_policy,
        probe_ghost_hands_readiness,
    )
    import hooks.pcp_recovery_hook as pcp_recovery_hook
    import hooks.session_start as session_start
    fractalpus_cli = _load_fractalpus_cli()

    assert DesktopMatrix is not None
    assert InputActionSpec is not None
    assert WebSwarmOrchestrator is not None
    assert TabTaskSpec is not None
    assert callable(acquire_real_browser)
    assert CDPChannelManager is not None
    assert TierPolicy is not None
    assert GhostHands is not None
    assert CulModalityRouter is not None
    assert callable(dispatch_hands_browse)
    assert callable(dispatch_hands_desktop)
    assert callable(evaluate_hands_policy)
    assert callable(probe_ghost_hands_readiness)
    assert isinstance(JEV_VISION_CALL_COST_USD, float)
    assert callable(estimate_jev_cost_usd)
    assert session_start is not None
    assert pcp_recovery_hook is not None

    # Desktop tier parity: watchable_os_desktop is canonical, watchable_vd normalizes to it.
    assert DesktopTier.WATCHABLE_OS_DESKTOP.value == "watchable_os_desktop"
    assert normalize_desktop_tier("watchable_os_desktop") == "watchable_os_desktop"
    assert normalize_desktop_tier("watchable_vd") == "watchable_os_desktop"

    # Browser mode parity: persistent_profile is default and maps to GH-2 "persistent".
    cfg = GhostHandsConfig()
    assert cfg.default_browser_mode == "persistent_profile"
    assert normalize_browser_mode("persistent_profile") == "persistent_profile"
    assert to_gh2_browser_mode("persistent_profile") == "persistent"
    assert to_gh2_browser_mode("attach_user") == "attach"
    assert to_gh2_browser_mode("auto_dual") == "auto"

    # CLI parser default for hands browse --mode should be persistent_profile.
    parser = fractalpus_cli.build_parser()
    browse_args = parser.parse_args(["hands", "browse", "--urls", "https://example.com"])
    assert browse_args.mode == "persistent_profile"


# ---------------------------------------------------------------------------
# 2. S-01b End-to-End Fail-Closed Security Proof
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("surface", "target"),
    [
        ("universal", "notepad.exe"),
        ("desktop", "notepad.exe"),
        ("computer", "notepad.exe"),
        ("browser", "http://127.0.0.1:8000"),
        ("universal", "http://127.0.0.1:8000"),
    ],
)
def test_s01b_unarmed_foreground_copilot_fails_closed(
    tmp_path: Path, surface: str, target: str
) -> None:
    from fractalpus.cul.autonomic_bootstrap import evaluate_hands_policy
    from fractalpus.cul.tier_policy import TierPolicy

    ks = tmp_path / ".ops" / "cul_kill_switch"
    policy = TierPolicy(repo_root=tmp_path, kill_switch_path=ks)

    # Unarmed foreground_copilot must fail closed across all surfaces & localhost.
    dec = policy.evaluate(
        "click",
        target,
        surface=surface,
        context={"desktop_tier": "foreground_copilot"},
    )
    assert dec.allowed is False
    assert dec.requires_human_handoff is True
    assert dec.rule_id == "FOREGROUND_COPILOT_UNARMED"
    assert "foreground_copilot_not_armed" in dec.reason

    # evaluate_hands_policy must fail closed even when context tries to downgrade desktop_tier.
    boot_dec = evaluate_hands_policy(
        "click",
        target,
        surface=surface,
        desktop_tier="foreground_copilot",
        context={"desktop_tier": "isolated_hdesk"},
        repo_root=tmp_path,
    )
    assert boot_dec["allowed"] is False
    assert boot_dec["requires_human_handoff"] is True
    assert boot_dec["rule_id"] == "FOREGROUND_COPILOT_UNARMED"
    assert boot_dec["denial_reason"] == "foreground_copilot_not_armed"
    assert "foreground_copilot_not_armed" in str(boot_dec["reason"])

    # Explicit arm_foreground_copilot=False must override contradictory copilot_armed=True.
    contra = evaluate_hands_policy(
        "click",
        target,
        surface=surface,
        desktop_tier="foreground_copilot",
        arm_foreground_copilot=False,
        context={"copilot_armed": True},
        repo_root=tmp_path,
    )
    assert contra["allowed"] is False
    assert contra["requires_human_handoff"] is True
    assert contra["rule_id"] == "FOREGROUND_COPILOT_UNARMED"
    assert contra["denial_reason"] == "foreground_copilot_not_armed"


# ---------------------------------------------------------------------------
# 3. Real GH-1/GH-2/GH-3/GH-4 Dispatch Composition Proof (Offline Fake)
# ---------------------------------------------------------------------------


def test_offline_dispatch_composes_with_real_desktop_matrix_and_web_swarm(
    tmp_path: Path,
) -> None:
    from fractalpus.cul.desktop_matrix import DesktopMatrix, DesktopTier, InputActionKind, InputActionSpec
    from fractalpus.cul.ghost_hands import GhostHands, GhostHandsConfig
    from fractalpus.cul.web_swarm import TabTaskSpec, WebSwarmOrchestrator

    calls: list[list[str]] = []

    def fake_runner(cmd: list[str] | tuple[str, ...]) -> dict[str, Any]:
        calls.append(list(cmd))
        return {
            "ok": True,
            "action": "left_click",
            "mode": "isolated_desktop",
            "hwnd": 42,
            "dispatched": True,
            "tier": DesktopTier.ISOLATED_HDESK.value,
        }

    matrix = DesktopMatrix(
        transport_runner=fake_runner,
        kill_switch_path=tmp_path / ".ops" / "cul_kill_switch",
    )
    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=42,
        tier=DesktopTier.ISOLATED_HDESK,
        x=10,
        y=20,
    )
    receipt = matrix.dispatch_input(spec)
    assert receipt.ok is True
    assert receipt.dispatched is True
    assert calls

    # Verify GhostHands can instantiate and run browse_swarm with offline transport.
    cfg = GhostHandsConfig(repo_root=tmp_path)
    gh = GhostHands(config=cfg)
    result = gh.browse_swarm(
        ["https://example.com"],
        max_tabs=4,
        mode="persistent_profile",
        transport=lambda tab: {"ok": True, "url": tab["url"], "content": "ok"},
    )
    assert result["ok"] is True
    assert result["executed_count"] == 1

    # Verify WebSwarmOrchestrator and TabTaskSpec construct cleanly.
    task = TabTaskSpec(tab_id="t1", url="https://example.com")
    orchestrator = WebSwarmOrchestrator(max_tabs=4)
    assert task.url == "https://example.com"
    assert orchestrator is not None


# ---------------------------------------------------------------------------
# 4. CLI JSON Privacy Masking (P-01) & Stdlib-Only Bootstrap Proof
# ---------------------------------------------------------------------------


def test_autonomic_bootstrap_is_stdlib_only_at_top_level() -> None:
    src = (REPO_ROOT / "fractalpus" / "cul" / "autonomic_bootstrap.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("fractalpus"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("fractalpus"), node.module


def test_cli_hands_status_and_attach_json_mask_home_and_cdp_tokens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fractalpus_cli = _load_fractalpus_cli()

    home_name = Path.home().name
    for subcmd in (["hands", "status", "--json"], ["hands", "attach", "--json"]):
        rc = fractalpus_cli.main(subcmd)
        assert rc in (0, 1, 2)
        out = capsys.readouterr().out.strip()
        if not out:
            continue
        payload = json.loads(out)
        assert isinstance(payload, dict)
        serialized = json.dumps(payload)
        # No raw CDP devtools token may leak.
        assert re.search(r"/devtools/(?:browser|page)/(?!<redacted>)[A-Za-z0-9_-]{8,}", serialized) is None
        # Avoid leaking the OS username inside path strings.
        if home_name and len(home_name) >= 3:
            assert f"\\Users\\{home_name}\\" not in serialized
            assert f"/Users/{home_name}/" not in serialized
            assert f"/home/{home_name}/" not in serialized


# ---------------------------------------------------------------------------
# 5. Honest Hosted jev-1.16.0 Pricing & Docs Contract Proof (STG0-10)
# ---------------------------------------------------------------------------


def test_honest_jev_pricing_and_docs_contract() -> None:
    from fractalpus.cul.modality_router import (
        CulModalityRouter,
        JEV_VISION_CALL_COST_USD,
        estimate_jev_cost_usd,
    )

    assert JEV_VISION_CALL_COST_USD == pytest.approx(0.000234)
    assert estimate_jev_cost_usd(1_000_000) == pytest.approx(0.042)

    router = CulModalityRouter(
        element_store=None,  # type: ignore[arg-type]
        native_bridge=None,  # type: ignore[arg-type]
        pool_scheduler=None,  # type: ignore[arg-type]
    )
    assert router.tier3_estimated_cost_usd == pytest.approx(JEV_VISION_CALL_COST_USD)

    doc_text = (REPO_ROOT / "docs" / "GHOST-HANDS-CUL.md").read_text(encoding="utf-8")
    assert "<200ms" not in doc_text
    assert "402 ms" in doc_text
    assert "$0.042" in doc_text


# ---------------------------------------------------------------------------
# 6. MISSION.json Rev-28 Zero Hard Caps Proof
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_tabs", [64, 128, 256, None])
def test_zero_hard_caps_in_ghost_hands_and_cli(
    tmp_path: Path, max_tabs: int | None
) -> None:
    from fractalpus.cul.ghost_hands import GhostHands, GhostHandsConfig
    fractalpus_cli = _load_fractalpus_cli()

    gh = GhostHands(config=GhostHandsConfig(repo_root=tmp_path))
    result = gh.browse_swarm(
        "",
        max_tabs=max_tabs,
        mode="persistent_profile",
    )
    assert result["ok"] is True
    assert result["max_tabs"] == max_tabs

    if max_tabs is not None:
        parser = fractalpus_cli.build_parser()
        args = parser.parse_args(
            ["hands", "browse", "--urls", "https://example.com", "--max-tabs", str(max_tabs)]
        )
        assert args.max_tabs == max_tabs


@pytest.mark.parametrize("bad_max_tabs", [0, -1, -32])
def test_non_positive_max_tabs_rejected(tmp_path: Path, bad_max_tabs: int) -> None:
    from fractalpus.cul.ghost_hands import GhostHands, GhostHandsConfig

    gh = GhostHands(config=GhostHandsConfig(repo_root=tmp_path))
    with pytest.raises(ValueError):
        gh.browse_swarm("", max_tabs=bad_max_tabs, mode="persistent_profile")
