"""Behavioral, parity, safety, native-shim, and CLI tests for WN5-02 wire_mesh_portal."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import (
    discover_commands,
    get_command_spec,
    register_all_commands,
)
from fractalpus.commands import wire_mesh_cmd
from fractalpus.wire_mesh_portal import (
    MARKET_MODALITY_COSTS,
    MARKET_MODALITY_LADDER,
    ORGAN_ID,
    WireMeshPortalError,
    assign_task_modality,
    emit_wire_mesh_telemetry,
    is_model_allowed_for_tier,
    is_model_banned,
    modality_budget_cost,
    modality_budget_ms,
    next_modality_tier,
    route_market_tasks,
    route_task,
    route_task_python,
    run_bench,
    run_parity_check,
    select_model_for_tier,
)

# Exact mirror of fractalpus-native/wire_mesh/topology_modality_router.blood
_BLOOD_TIER_GEAR_MATRIX: dict[tuple[str, str], str] = {
    ("L0", "eco"): "gemini-4-neon-xhigh",
    ("L0", "cruise"): "gemini-4-neon-xhigh",
    ("L0", "high"): "gemini-4-neon-xhigh",
    ("L0", "overdrive"): "gemini-4-neon-xhigh",
    ("L1", "eco"): "gemini-helium-medium",
    ("L1", "cruise"): "gemini-4-neon-low",
    ("L1", "high"): "gemini-4-neon-medium",
    ("L1", "overdrive"): "gemini-4-neon-high",
    ("L2", "eco"): "gemini-helium-low",
    ("L2", "cruise"): "gemini-helium-medium",
    ("L2", "high"): "gemini-4-neon-low",
    ("L2", "overdrive"): "gemini-4-neon-medium",
    ("L3", "eco"): "gemini-helium-low",
    ("L3", "cruise"): "gemini-helium-medium",
    ("L3", "high"): "gemini-helium-high",
    ("L3", "overdrive"): "gemini-4-neon-low",
    ("L4", "eco"): "gemini-helium-low",
    ("L4", "cruise"): "gemini-helium-low",
    ("L4", "high"): "gemini-helium-medium",
    ("L4", "overdrive"): "gemini-helium-medium",
}

_UNIVERSAL_BANNED = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

_ALL_TIERS = ("L0", "L1", "L2", "L3", "L4")
_CHILD_TIERS = ("L1", "L2", "L3", "L4")
_ALL_GEARS = ("eco", "cruise", "high", "overdrive")
_REPO_ROOT = Path(__file__).resolve().parents[1]
_U64_OVERFLOW = 1 << 64
_HUGE_401_DIGIT = "1" + ("0" * 400)


_SHIM_PY_TEMPLATE = r'''from __future__ import annotations
import json
import pathlib
import sys

MODE = {mode!r}
LOG_PATH = pathlib.Path({log_path!r})

TIER_GEAR = {{
    ("L0", "eco"): "gemini-4-neon-xhigh",
    ("L0", "cruise"): "gemini-4-neon-xhigh",
    ("L0", "high"): "gemini-4-neon-xhigh",
    ("L0", "overdrive"): "gemini-4-neon-xhigh",
    ("L1", "eco"): "gemini-helium-medium",
    ("L1", "cruise"): "gemini-4-neon-low",
    ("L1", "high"): "gemini-4-neon-medium",
    ("L1", "overdrive"): "gemini-4-neon-high",
    ("L2", "eco"): "gemini-helium-low",
    ("L2", "cruise"): "gemini-helium-medium",
    ("L2", "high"): "gemini-4-neon-low",
    ("L2", "overdrive"): "gemini-4-neon-medium",
    ("L3", "eco"): "gemini-helium-low",
    ("L3", "cruise"): "gemini-helium-medium",
    ("L3", "high"): "gemini-helium-high",
    ("L3", "overdrive"): "gemini-4-neon-low",
    ("L4", "eco"): "gemini-helium-low",
    ("L4", "cruise"): "gemini-helium-low",
    ("L4", "high"): "gemini-helium-medium",
    ("L4", "overdrive"): "gemini-helium-medium",
}}

ALLOWED = {{
    "L0": {{"gemini-4-neon-xhigh"}},
    "L1": {{"gemini-helium-medium", "gemini-helium-high", "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high"}},
    "L2": {{"gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-4-neon-low", "gemini-4-neon-medium"}},
    "L3": {{"gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-4-neon-low"}},
    "L4": {{"gemini-helium-low", "gemini-helium-medium"}},
}}

UNIV_BANNED = ("flash_lite", "flash-lite", "claude", "anthropic", "opus", "sonnet", "haiku", "hydrogen")
CHILD_BANNED = ("carbon", "neon-xhigh")


def main(argv: list[str]) -> int:
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")

    if len(argv) < 2 or argv[0] != "wire-mesh" or argv[1] != "route":
        sys.stderr.write("unknown command\n")
        return 2

    if MODE == "force_banned_exit":
        sys.stderr.write("route: model banned for tier L3: forced-banned\n")
        return 1
    if MODE == "force_out_of_range_exit":
        sys.stderr.write("route: model out of tier range: forced-oor\n")
        return 1
    if MODE == "malformed_json":
        sys.stdout.write("{{not-valid-json\n")
        return 0
    if MODE == "generic_error":
        sys.stderr.write("route: transient failure\n")
        return 3
    if MODE == "transient_error_with_banned_word":
        sys.stderr.write("route: transient failure for model banned-x\n")
        return 3

    tier = ""
    gear = ""
    files = 0
    subsystems = 0
    model = None
    allow_s2 = False
    shared = False
    risk_high = False
    sniper_max = 0

    i = 2
    while i < len(argv):
        a = argv[i]
        if a == "--tier" and i + 1 < len(argv):
            tier = argv[i + 1].strip().upper()
            i += 2
        elif a == "--gear" and i + 1 < len(argv):
            gear = argv[i + 1].strip().lower()
            i += 2
        elif a == "--files" and i + 1 < len(argv):
            files = int(argv[i + 1])
            i += 2
        elif a == "--subsystems" and i + 1 < len(argv):
            subsystems = int(argv[i + 1])
            i += 2
        elif a == "--model" and i + 1 < len(argv):
            model = argv[i + 1]
            i += 2
        elif a == "--allow-system2-fallback":
            allow_s2 = True
            i += 1
        elif a == "--shared-contracts":
            shared = True
            i += 1
        elif a == "--risk-high":
            risk_high = True
            i += 1
        elif a == "--sniper-max-files" and i + 1 < len(argv):
            sniper_max = int(argv[i + 1])
            i += 2
        else:
            sys.stderr.write(f"route: unknown arg {{a}}\n")
            return 2

    if model is not None:
        lower = model.strip().lower()
        if any(sub in lower for sub in UNIV_BANNED) or (tier != "L0" and any(sub in lower for sub in CHILD_BANNED)):
            sys.stderr.write(f"route: model banned for tier {{tier}}: {{model}}\n")
            return 1
        if lower not in ALLOWED.get(tier, set()):
            sys.stderr.write(f"route: model out of range for tier {{tier}}: {{model}}\n")
            return 1
        selected = model
    else:
        selected = TIER_GEAR[(tier, gear)]

    eff_max = 20 if sniper_max == 0 else sniper_max
    if subsystems <= 1 and not shared and not risk_high and files <= eff_max:
        if files <= 2:
            topology, use_sniper, reason = "SingleAgent", True, "isolated_single_subsystem_sniper_small"
        else:
            topology, use_sniper, reason = "TwoTierLean", True, "isolated_single_subsystem_sniper_lean"
    else:
        if subsystems > 1:
            reason = "multi_subsystem_requires_4tier"
        elif shared:
            reason = "shared_contracts_requires_4tier"
        elif risk_high:
            reason = "high_risk_requires_4tier"
        else:
            reason = "file_count_exceeds_sniper_threshold"
        topology, use_sniper = "Heterogeneous4Tier", False

    if MODE == "mismatch":
        topology = "FlatPeerGuild"
    if MODE == "return_banned_model_flash_lite":
        selected = "gemini-flash-lite"
    elif MODE == "return_banned_model_claude_opus":
        selected = "claude-opus-4"

    resp_tier = tier
    resp_gear = gear
    if MODE == "mismatched_tier":
        resp_tier = "L0" if tier != "L0" else "L1"
    elif MODE == "mismatched_gear":
        resp_gear = "overdrive" if gear != "overdrive" else "eco"

    payload = {{
        "topology": topology,
        "modality": "CliApi",
        "next_modality_tier": "BrowserDomUia",
        "selected_model": selected,
        "use_sniper_fast_lane": use_sniper,
        "tier": resp_tier,
        "gear": resp_gear,
        "modality_budget_ms": 5.0,
        "modality_budget_cost": 1.0,
        "reason": reason,
    }}
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def _write_native_shim(
    tmp_path: Path,
    *,
    mode: str = "valid",
    sums_mode: str = "match",
) -> tuple[Path, str, Path]:
    """Create a real cross-platform executable shim mimicking fractalpus-native."""
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "invocations.jsonl"
    code = _SHIM_PY_TEMPLATE.format(mode=mode, log_path=str(log_path))

    if os.name == "nt":
        helper = bin_dir / "shim_impl.py"
        helper.write_text(code, encoding="utf-8")
        exe = bin_dir / "fractalpus-native.cmd"
        exe.write_text(
            f'@echo off\r\n"{sys.executable}" "{helper}" %*\r\n',
            encoding="utf-8",
        )
    else:
        exe = bin_dir / "fractalpus-native"
        exe.write_text("#!/usr/bin/env python3\n" + code, encoding="utf-8")
        exe.chmod(0o755)

    actual_sha = hashlib.sha256(exe.read_bytes()).hexdigest().lower()
    sums_path = bin_dir / "SHA256SUMS.txt"
    if sums_mode == "match":
        sums_path.write_text(f"{actual_sha}  {exe.name}\n", encoding="utf-8")
    elif sums_mode == "mismatch":
        bad_sha = ("0" if actual_sha[0] != "0" else "f") + actual_sha[1:]
        sums_path.write_text(f"{bad_sha}  {exe.name}\n", encoding="utf-8")
    elif sums_mode == "absent":
        if sums_path.exists():
            sums_path.unlink()
    return exe, actual_sha, log_path


def _read_ledger_records(ops_dir: Path) -> list[dict[str, Any]]:
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_commands(subparsers)
    return parser


def _run_cli_subprocess(
    cli_args: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_DISABLE_NATIVE_BLOOD"] = "1"
    env.pop("FRACTALPUS_OPS_DIR", None)
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *cli_args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Exact Blood parity: select_model_for_tier across all 5 tiers x 4 gears
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "gear", "expected_model"),
    [(t, g, m) for (t, g), m in _BLOOD_TIER_GEAR_MATRIX.items()],
)
def test_select_model_for_tier_exact_blood_parity(
    tier: str,
    gear: str,
    expected_model: str,
) -> None:
    assert select_model_for_tier(tier, gear) == expected_model
    assert select_model_for_tier(f" {tier.lower()} ", f" {gear.upper()} ") == expected_model
    assert is_model_allowed_for_tier(expected_model, tier) is True


# ---------------------------------------------------------------------------
# 2. Universal banned substrings on ALL tiers including L0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("banned", _UNIVERSAL_BANNED)
@pytest.mark.parametrize("tier", _ALL_TIERS)
def test_universal_banned_substrings_blocked_all_tiers(banned: str, tier: str) -> None:
    variant = f"  PREFIX-{banned.upper()}-suffix  "
    assert is_model_banned(variant, tier) is True
    assert is_model_allowed_for_tier(variant, tier) is False
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(
            tier=tier,
            gear="cruise",
            files=1,
            subsystems=1,
            model=variant,
        )
    assert exc_info.value.reason_code == "BANNED_MODEL"


# ---------------------------------------------------------------------------
# 3. child_only banned substrings blocked on L1..L4, allowed on L0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("child_banned", ("carbon", "neon-xhigh"))
@pytest.mark.parametrize("tier", _CHILD_TIERS)
def test_child_only_banned_substrings_blocked_l1_to_l4(child_banned: str, tier: str) -> None:
    slug = f"  Gemini-4-{child_banned.upper()}  "
    assert is_model_banned(slug, tier) is True
    assert is_model_allowed_for_tier(slug, tier) is False
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(
            tier=tier,
            gear="cruise",
            files=1,
            subsystems=1,
            model=slug,
        )
    assert exc_info.value.reason_code == "BANNED_MODEL"


def test_l0_allows_gemini_4_neon_xhigh_and_matches_blood_ban_scope() -> None:
    assert is_model_banned("gemini-4-neon-xhigh", "L0") is False
    assert is_model_allowed_for_tier("gemini-4-neon-xhigh", "L0") is True
    decision = route_task_python(
        tier="L0",
        gear="eco",
        files=1,
        subsystems=1,
        model="gemini-4-neon-xhigh",
    )
    assert decision["selected_model"] == "gemini-4-neon-xhigh"

    # In Blood topology_modality_router.blood, has_child_banned_substr only triggers on child tiers,
    # while L0's allowlist rejects anything other than gemini-4-neon-xhigh as OUT_OF_TIER_RANGE.
    assert is_model_banned("carbon", "L0") is False
    assert is_model_allowed_for_tier("carbon", "L0") is False
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(tier="L0", gear="cruise", files=1, subsystems=1, model="carbon")
    assert exc_info.value.reason_code == "OUT_OF_TIER_RANGE"


# ---------------------------------------------------------------------------
# 4. Per-tier allowlist boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "allowed_tiers"),
    [
        ("gemini-4-neon-xhigh", {"L0"}),
        ("gemini-4-neon-high", {"L1"}),
        ("gemini-4-neon-medium", {"L1", "L2"}),
        ("gemini-4-neon-low", {"L1", "L2", "L3"}),
        ("gemini-helium-high", {"L1", "L2", "L3"}),
        ("gemini-helium-medium", {"L1", "L2", "L3", "L4"}),
        ("gemini-helium-low", {"L2", "L3", "L4"}),
    ],
)
def test_per_tier_allowlist_boundaries(model: str, allowed_tiers: set[str]) -> None:
    for tier in _ALL_TIERS:
        expected = tier in allowed_tiers
        assert is_model_allowed_for_tier(model, tier) is expected, f"{model} on {tier}"
        if expected:
            res = route_task_python(tier=tier, gear="cruise", files=1, subsystems=1, model=model)
            assert res["selected_model"] == model
        else:
            with pytest.raises(WireMeshPortalError) as exc_info:
                route_task_python(tier=tier, gear="cruise", files=1, subsystems=1, model=model)
            if is_model_banned(model, tier):
                assert exc_info.value.reason_code == "BANNED_MODEL"
            else:
                assert exc_info.value.reason_code == "OUT_OF_TIER_RANGE"


@pytest.mark.parametrize("tier", _ALL_TIERS)
def test_empty_and_whitespace_model_rejected(tier: str) -> None:
    assert is_model_allowed_for_tier("", tier) is False
    assert is_model_allowed_for_tier("   \t\n ", tier) is False
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(tier=tier, gear="cruise", files=1, subsystems=1, model="   ")
    assert exc_info.value.reason_code == "OUT_OF_TIER_RANGE"


# ---------------------------------------------------------------------------
# 5 & 6. Sniper boundaries & 4-tier reason priority order
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "topology", "sniper", "reason"),
    [
        ({"files": 0, "subsystems": 1}, "SingleAgent", True, "isolated_single_subsystem_sniper_small"),
        ({"files": 1, "subsystems": 1}, "SingleAgent", True, "isolated_single_subsystem_sniper_small"),
        ({"files": 2, "subsystems": 1}, "SingleAgent", True, "isolated_single_subsystem_sniper_small"),
        ({"files": 3, "subsystems": 1}, "TwoTierLean", True, "isolated_single_subsystem_sniper_lean"),
        ({"files": 20, "subsystems": 1}, "TwoTierLean", True, "isolated_single_subsystem_sniper_lean"),
        ({"files": 20, "subsystems": 1, "sniper_max_files": 0}, "TwoTierLean", True, "isolated_single_subsystem_sniper_lean"),
        ({"files": 21, "subsystems": 1, "sniper_max_files": 0}, "Heterogeneous4Tier", False, "file_count_exceeds_sniper_threshold"),
        ({"files": 21, "subsystems": 1}, "Heterogeneous4Tier", False, "file_count_exceeds_sniper_threshold"),
        ({"files": 1, "subsystems": 2}, "Heterogeneous4Tier", False, "multi_subsystem_requires_4tier"),
        ({"files": 1, "subsystems": 1, "shared_contracts": True}, "Heterogeneous4Tier", False, "shared_contracts_requires_4tier"),
        ({"files": 1, "subsystems": 1, "risk_high": True}, "Heterogeneous4Tier", False, "high_risk_requires_4tier"),
        ({"files": 5, "subsystems": 1, "sniper_max_files": 5}, "TwoTierLean", True, "isolated_single_subsystem_sniper_lean"),
        ({"files": 6, "subsystems": 1, "sniper_max_files": 5}, "Heterogeneous4Tier", False, "file_count_exceeds_sniper_threshold"),
    ],
)
def test_sniper_and_4tier_boundaries(
    kwargs: dict[str, Any],
    topology: str,
    sniper: bool,
    reason: str,
) -> None:
    decision = route_task_python(tier="L2", gear="cruise", **kwargs)
    assert decision["topology"] == topology
    assert decision["use_sniper_fast_lane"] is sniper
    assert decision["reason"] == reason
    assert decision["modality"] == "CliApi"
    assert decision["modality_budget_ms"] == 5.0
    assert decision["modality_budget_cost"] == 1.0


def test_four_tier_reason_priority_order() -> None:
    # subsystems > 1 beats shared_contracts, risk_high, and file_count
    d1 = route_task_python(
        tier="L1", gear="high", files=50, subsystems=2, shared_contracts=True, risk_high=True,
    )
    assert d1["reason"] == "multi_subsystem_requires_4tier"

    # shared_contracts beats risk_high and file_count
    d2 = route_task_python(
        tier="L1", gear="high", files=50, subsystems=1, shared_contracts=True, risk_high=True,
    )
    assert d2["reason"] == "shared_contracts_requires_4tier"

    # risk_high beats file_count
    d3 = route_task_python(
        tier="L1", gear="high", files=50, subsystems=1, shared_contracts=False, risk_high=True,
    )
    assert d3["reason"] == "high_risk_requires_4tier"

    # file_count is the fallback 4-tier trigger
    d4 = route_task_python(
        tier="L1", gear="high", files=50, subsystems=1, shared_contracts=False, risk_high=False,
    )
    assert d4["reason"] == "file_count_exceeds_sniper_threshold"


# ---------------------------------------------------------------------------
# 7. Modality budgets & next_modality_tier
# ---------------------------------------------------------------------------


def test_modality_budgets_and_escalation_ladder() -> None:
    assert modality_budget_ms("CliApi") == 5.0
    assert modality_budget_cost("CliApi") == 1.0
    assert modality_budget_ms("BrowserDomUia") == 50.0
    assert modality_budget_cost("BrowserDomUia") == 10.0
    assert modality_budget_ms("CulDirtyTileVision") == 250.0
    assert modality_budget_cost("CulDirtyTileVision") == 50.0
    assert modality_budget_ms("System2Llm") == 15000.0
    assert modality_budget_cost("System2Llm") == 500.0

    assert next_modality_tier("CliApi", allow_system2_fallback=False) == "BrowserDomUia"
    assert next_modality_tier("BrowserDomUia", allow_system2_fallback=False) == "CulDirtyTileVision"
    assert next_modality_tier("CulDirtyTileVision", allow_system2_fallback=False) is None
    assert next_modality_tier("CulDirtyTileVision", allow_system2_fallback=True) == "System2Llm"
    assert next_modality_tier("System2Llm", allow_system2_fallback=True) is None


# ---------------------------------------------------------------------------
# 8. Invalid input rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tier": "L5", "gear": "cruise", "files": 1, "subsystems": 1},
        {"tier": "", "gear": "cruise", "files": 1, "subsystems": 1},
        {"tier": "L2", "gear": "turbo", "files": 1, "subsystems": 1},
        {"tier": "L2", "gear": "", "files": 1, "subsystems": 1},
        {"tier": "L2", "gear": "cruise", "files": -1, "subsystems": 1},
        {"tier": "L2", "gear": "cruise", "files": True, "subsystems": 1},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": -2},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": False},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": 1, "sniper_max_files": -5},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": 1, "sniper_max_files": True},
    ],
)
def test_route_task_rejects_invalid_inputs(kwargs: dict[str, Any]) -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(**kwargs)
    assert exc_info.value.reason_code == "INVALID_REQUEST"


@pytest.mark.parametrize("bad_iterations", [0, -3, True, False])
def test_run_bench_rejects_invalid_iterations(bad_iterations: Any) -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        run_bench(iterations=bad_iterations)
    assert exc_info.value.reason_code == "INVALID_REQUEST"


# ---------------------------------------------------------------------------
# 9. #1396 Market-Router modality ladder & assignment
# ---------------------------------------------------------------------------


def test_market_modality_ladder_costs_strictly_monotonic() -> None:
    assert MARKET_MODALITY_LADDER == ("CliApi", "BrowserDomUia", "DesktopA11y", "VisualVla")
    latencies = [MARKET_MODALITY_COSTS[m]["latency_ms"] for m in MARKET_MODALITY_LADDER]
    costs = [MARKET_MODALITY_COSTS[m]["cost_usd"] for m in MARKET_MODALITY_LADDER]
    assert latencies == sorted(latencies) and len(set(latencies)) == len(latencies)
    assert costs == sorted(costs) and len(set(costs)) == len(costs)


@pytest.mark.parametrize(
    ("task", "expected_modality"),
    [
        ({"task_id": "t-cli", "capabilities": ["cli"]}, "CliApi"),
        ({"task_id": "t-api", "capabilities": ["api"]}, "CliApi"),
        ({"task_id": "t-dom", "capabilities": ["browser", "dom"]}, "BrowserDomUia"),
        ({"task_id": "t-a11y", "capabilities": ["desktop", "a11y"]}, "DesktopA11y"),
        ({"task_id": "t-vla", "capabilities": ["ocr", "canvas"]}, "VisualVla"),
        ({"task_id": "t-min", "capabilities": ["cli"], "min_modality": "DesktopA11y"}, "DesktopA11y"),
        ({"task_id": "t-cap-beats-min", "capabilities": ["screenshot"], "min_modality": "CliApi"}, "VisualVla"),
    ],
)
def test_assign_task_modality_selects_lowest_satisfying_tier(
    task: dict[str, Any],
    expected_modality: str,
) -> None:
    assigned = assign_task_modality(task)
    assert assigned["task_id"] == task["task_id"]
    assert assigned["modality"] == expected_modality
    assert assigned["modality_index"] == MARKET_MODALITY_LADDER.index(expected_modality)
    assert assigned["latency_ms"] == MARKET_MODALITY_COSTS[expected_modality]["latency_ms"]
    assert assigned["cost_usd"] == MARKET_MODALITY_COSTS[expected_modality]["cost_usd"]
    assert assigned["tier_b_required"] is False
    assert assigned["safety_status"] == "safe_bucket_b"


def test_assign_task_modality_rejects_unknown_min_modality() -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        assign_task_modality({"task_id": "bad", "min_modality": "QuantumWarp"})
    assert exc_info.value.reason_code == "INVALID_REQUEST"


# ---------------------------------------------------------------------------
# 10. #1396 Market-Router per-task and total budget enforcement
# ---------------------------------------------------------------------------


def test_market_router_enforces_per_task_and_total_budgets() -> None:
    # Exact boundary passes
    exact = assign_task_modality({
        "task_id": "ok-exact",
        "capabilities": ["browser"],
        "max_latency_ms": MARKET_MODALITY_COSTS["BrowserDomUia"]["latency_ms"],
        "max_usd": MARKET_MODALITY_COSTS["BrowserDomUia"]["cost_usd"],
    })
    assert exact["modality"] == "BrowserDomUia"

    # Per-task latency exceeded
    with pytest.raises(WireMeshPortalError) as exc_lat:
        assign_task_modality({
            "task_id": "too-slow",
            "capabilities": ["desktop"],
            "max_latency_ms": 100.0,
        })
    assert exc_lat.value.reason_code == "MODALITY_BUDGET_EXCEEDED"

    # Per-task USD exceeded
    with pytest.raises(WireMeshPortalError) as exc_usd:
        assign_task_modality({
            "task_id": "too-expensive",
            "capabilities": ["visual"],
            "max_usd": 0.01,
        })
    assert exc_usd.value.reason_code == "MODALITY_BUDGET_EXCEEDED"

    tasks = [
        {"task_id": "a", "capabilities": ["browser"]},
        {"task_id": "b", "capabilities": ["desktop"]},
    ]
    # Total latency exceeded (50 + 150 = 200 > 199)
    with pytest.raises(WireMeshPortalError) as exc_tot_lat:
        route_market_tasks(tasks, max_total_latency_ms=199.0)
    assert exc_tot_lat.value.reason_code == "MODALITY_BUDGET_EXCEEDED"

    # Total USD exceeded (0.001 + 0.005 = 0.006 > 0.005)
    with pytest.raises(WireMeshPortalError) as exc_tot_usd:
        route_market_tasks(tasks, max_total_usd=0.005)
    assert exc_tot_usd.value.reason_code == "MODALITY_BUDGET_EXCEEDED"

    # Total exact pass
    res = route_market_tasks(tasks, max_total_latency_ms=200.0, max_total_usd=0.006)
    assert res["total_latency_ms"] == pytest.approx(200.0)
    assert res["total_cost_usd"] == pytest.approx(0.006)
    assert res["modality_counts"]["BrowserDomUia"] == 1
    assert res["modality_counts"]["DesktopA11y"] == 1


@pytest.mark.parametrize("bad_budget", [-0.1, float("nan"), float("inf")])
def test_route_market_tasks_rejects_invalid_budgets(bad_budget: float) -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_market_tasks([{"task_id": "a"}], max_total_usd=bad_budget)
    assert exc_info.value.reason_code == "INVALID_REQUEST"


# ---------------------------------------------------------------------------
# 11. #1396 Bucket-A safety enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    ["payment", "checkout", "credential", "password", "delete", "force_push", "external_post", "send_email", "destructive"],
)
def test_bucket_a_safety_strict_non_strict_and_approved(action: str) -> None:
    task = {"task_id": f"safe-{action}", "action": f"execute_{action}_now", "capabilities": ["browser"]}
    # Use word-boundary action string
    task_wb = {"task_id": f"safe-{action}", "action": f"run {action} step", "capabilities": ["browser"]}

    with pytest.raises(WireMeshPortalError) as exc_info:
        assign_task_modality(task_wb, bucket_a_strict=True)
    assert exc_info.value.reason_code == "BUCKET_A_SAFETY_VIOLATION"

    # Non-strict marks tier_b_required instead of raising
    gated = assign_task_modality(task_wb, bucket_a_strict=False)
    assert gated["tier_b_required"] is True
    assert gated["safety_status"] == "tier_b_gate_required"

    batch = route_market_tasks([task_wb], bucket_a_strict=False)
    assert task_wb["task_id"] in batch["tier_b_gated_tasks"]

    # Explicit Tier-B approval passes even in strict mode
    approved = assign_task_modality({**task_wb, "tier_b_approved": True}, bucket_a_strict=True)
    assert approved["tier_b_required"] is False
    assert approved["safety_status"] == "approved_tier_b"

    # Clean non-matching task passes strict mode
    assert assign_task_modality(
        {"task_id": "clean", "action": "read status report", "capabilities": ["cli"]},
        bucket_a_strict=True,
    )["safety_status"] == "safe_bucket_b"
    # Verify snake_case wrapper still matches word-boundary tokens when not multi-word
    with pytest.raises(WireMeshPortalError) as exc_snake:
        assign_task_modality(task, bucket_a_strict=True)
    assert exc_snake.value.reason_code == "BUCKET_A_SAFETY_VIOLATION"


# ---------------------------------------------------------------------------
# 12. #1396 child_only banned-model isolation on market tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", _CHILD_TIERS)
@pytest.mark.parametrize("bad_model", ("gemini-4-carbon", "gemini-4-neon-xhigh"))
def test_market_router_blocks_child_only_banned_models(tier: str, bad_model: str) -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        assign_task_modality({"task_id": "m-bad", "tier": tier, "model": bad_model})
    assert exc_info.value.reason_code == "BANNED_MODEL"


def test_market_router_allows_neon_xhigh_on_l0_and_blocks_universal_on_l0() -> None:
    ok = assign_task_modality({"task_id": "m-l0-ok", "tier": "L0", "model": "gemini-4-neon-xhigh"})
    assert ok["selected_model"] == "gemini-4-neon-xhigh"

    for bad in ("claude-sonnet-4", "gemini-flash-lite"):
        with pytest.raises(WireMeshPortalError) as exc_info:
            assign_task_modality({"task_id": "m-l0-bad", "tier": "L0", "model": bad})
        assert exc_info.value.reason_code == "BANNED_MODEL"


# ---------------------------------------------------------------------------
# 13. Real native binary subprocess dispatch + SHA-256 + fail-closed rules
# ---------------------------------------------------------------------------


def test_native_shim_subprocess_sha256_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, expected_sha, log_path = _write_native_shim(tmp_path, mode="valid", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    res = route_task(tier="L1", gear="overdrive", files=2, subsystems=1, repo_root=tmp_path)
    assert res["engine"] == "native_blood"
    assert res["binary_sha256"] == expected_sha
    assert res["fallback_reason"] == ""
    assert res["topology"] == "SingleAgent"
    assert res["selected_model"] == "gemini-4-neon-high"
    assert log_path.is_file()
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    assert calls[0][:2] == ["wire-mesh", "route"]


def test_native_shim_sha256_mismatch_falls_back_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, actual_sha, log_path = _write_native_shim(tmp_path, mode="valid", sums_mode="mismatch")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    res = route_task(tier="L2", gear="high", files=10, subsystems=1, repo_root=tmp_path)
    assert res["engine"] == "python_fallback"
    assert res["fallback_reason"] == "sha256_mismatch"
    assert res["binary_sha256"] == actual_sha
    assert res["topology"] == "TwoTierLean"
    # Subprocess MUST NOT have executed when SHA-256 verification failed.
    assert not log_path.exists()


def test_native_disabled_env_forces_python_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, _sha, log_path = _write_native_shim(tmp_path, mode="valid", sums_mode="match")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")

    res = route_task(tier="L3", gear="cruise", files=4, subsystems=1, repo_root=tmp_path)
    assert res["engine"] == "python_fallback"
    assert res["fallback_reason"] == "native_disabled"
    assert not log_path.exists()


def test_native_explicit_model_rejections_fail_closed_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe_ban, _sha1, _log1 = _write_native_shim(tmp_path / "ban", mode="force_banned_exit", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_ban))
    with pytest.raises(WireMeshPortalError) as exc_ban:
        route_task(tier="L3", gear="cruise", files=1, subsystems=1, repo_root=tmp_path / "ban")
    assert exc_ban.value.reason_code == "BANNED_MODEL"

    exe_oor, _sha2, _log2 = _write_native_shim(tmp_path / "oor", mode="force_out_of_range_exit", sums_mode="match")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_oor))
    with pytest.raises(WireMeshPortalError) as exc_oor:
        route_task(tier="L3", gear="cruise", files=1, subsystems=1, repo_root=tmp_path / "oor")
    assert exc_oor.value.reason_code == "OUT_OF_TIER_RANGE"


def test_native_malformed_json_falls_back_to_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, actual_sha, log_path = _write_native_shim(tmp_path, mode="malformed_json", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    res = route_task(tier="L4", gear="eco", files=1, subsystems=1, repo_root=tmp_path)
    assert log_path.is_file()
    assert res["engine"] == "python_fallback"
    assert res["binary_sha256"] == actual_sha
    assert res["fallback_reason"] != ""
    assert res["selected_model"] == "gemini-helium-low"


# ---------------------------------------------------------------------------
# 14. run_parity_check (Python-only, matching shim, mismatching shim)
# ---------------------------------------------------------------------------


def test_run_parity_check_python_only_and_live_native_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Python-only: honest parity requires native Blood to be available
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    py_only = run_parity_check(repo_root=tmp_path)
    assert py_only["native_available"] is False
    assert py_only["parity_ok"] is False
    assert py_only["status"] == "native_unavailable"
    assert py_only["python_self_check_ok"] is True
    assert py_only["cases_checked"] >= 20
    assert py_only["mismatches"] == []

    # Live matching native shim
    exe_ok, sha_ok, _log_ok = _write_native_shim(tmp_path / "ok", mode="valid", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_ok))
    live_ok = run_parity_check(repo_root=tmp_path / "ok")
    assert live_ok["native_available"] is True
    assert live_ok["parity_ok"] is True
    assert live_ok["status"] == "ok"
    assert live_ok["python_self_check_ok"] is True
    assert live_ok["binary_sha256"] == sha_ok
    assert live_ok["mismatches"] == []

    # Live mismatching native shim MUST fail parity check
    exe_bad, _sha_bad, _log_bad = _write_native_shim(tmp_path / "bad", mode="mismatch", sums_mode="match")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_bad))
    live_bad = run_parity_check(repo_root=tmp_path / "bad")
    assert live_bad["native_available"] is True
    assert live_bad["parity_ok"] is False
    assert live_bad["status"] == "parity_mismatch"
    assert live_bad["python_self_check_ok"] is True
    assert len(live_bad["mismatches"]) >= 1


# ---------------------------------------------------------------------------
# 15. run_bench
# ---------------------------------------------------------------------------


def test_run_bench_python_and_native_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    py_bench = run_bench(iterations=10, repo_root=tmp_path)
    assert py_bench["iterations"] == 10
    assert isinstance(py_bench["elapsed_ms"], (int, float)) and py_bench["elapsed_ms"] >= 0.0
    assert isinstance(py_bench["ops_per_sec"], (int, float)) and py_bench["ops_per_sec"] > 0.0
    assert py_bench["engine"] == "python_fallback"
    assert py_bench["binary_sha256"] == ""

    exe, sha, log_path = _write_native_shim(tmp_path, mode="valid", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    nat_bench = run_bench(iterations=3, repo_root=tmp_path)
    assert nat_bench["iterations"] == 3
    assert nat_bench["elapsed_ms"] >= 0.0
    assert nat_bench["ops_per_sec"] > 0.0
    assert nat_bench["engine"] == "native_blood"
    assert nat_bench["binary_sha256"] == sha
    assert log_path.is_file()
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 3


# ---------------------------------------------------------------------------
# 16 & 17. Drop-in CLI discovery, execution, telemetry, and error paths
# ---------------------------------------------------------------------------


def test_cli_discovery_and_route_with_market_tasks_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    commands = discover_commands(reload=True)
    assert "wire-mesh" in commands
    spec = get_command_spec("wire-mesh")
    assert spec is not None
    assert spec.name == wire_mesh_cmd.COMMAND_SPEC.name
    assert spec.group == "wire_mesh"

    parser = _build_cli_parser()
    ops_dir = tmp_path / ".ops"
    market_tasks = [
        {"task_id": "t1", "capabilities": ["cli"]},
        {"task_id": "t2", "capabilities": ["browser"]},
    ]

    args = parser.parse_args([
        "wire-mesh", "route",
        "--tier", "L2",
        "--gear", "cruise",
        "--files", "2",
        "--subsystems", "1",
        "--market-tasks-json", json.dumps(market_tasks),
        "--max-usd", "0.05",
        "--max-latency-ms", "100",
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["topology"] == "SingleAgent"
    assert payload["selected_model"] == "gemini-helium-medium"
    assert "market_route" in payload
    assert payload["market_route"]["modality_counts"]["CliApi"] == 1
    assert payload["market_route"]["modality_counts"]["BrowserDomUia"] == 1
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_contract"]["producer_id"] == ORGAN_ID
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert payload["decision_effect"]["claimed_state"] == "EFFECTIVE"

    records = _read_ledger_records(ops_dir)
    assert len(records) >= 1
    assert any(
        rec["detail"].get("decision_contract", {}).get("schema_version") == "DecisionContractV1"
        and rec["detail"].get("decision_effect", {}).get("schema_version") == "DecisionEffectV1"
        and rec["event_type"] == "effective"
        for rec in records
    )

    # Also test @file.json input for --market-tasks-json
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps([{"task_id": "f1", "capabilities": ["desktop"]}]), encoding="utf-8")
    args_file = parser.parse_args([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "eco",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json", f"@{tasks_file}",
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert args_file.func(args_file) == 0
    file_payload = json.loads(capsys.readouterr().out)
    assert file_payload["market_route"]["modality_counts"]["DesktopA11y"] == 1


def test_cli_parity_check_and_bench_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    parser = _build_cli_parser()
    ops_dir = tmp_path / ".ops"

    p_args = parser.parse_args([
        "wire-mesh", "parity-check", "--repo-root", str(tmp_path), "--ops-dir", str(ops_dir), "--json",
    ])
    assert p_args.func(p_args) == 1
    p_out = json.loads(capsys.readouterr().out)
    assert p_out["ok"] is False
    assert p_out["command"] == "parity-check"
    assert p_out["parity_ok"] is False
    assert p_out["native_available"] is False
    assert p_out["status"] == "native_unavailable"
    assert p_out["python_self_check_ok"] is True
    assert p_out["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert p_out["decision_effect"]["schema_version"] == "DecisionEffectV1"

    b_args = parser.parse_args([
        "wire-mesh", "bench", "--iterations", "5", "--repo-root", str(tmp_path), "--ops-dir", str(ops_dir), "--json",
    ])
    assert b_args.func(b_args) == 0
    b_out = json.loads(capsys.readouterr().out)
    assert b_out["ok"] is True
    assert b_out["command"] == "bench"
    assert b_out["iterations"] == 5
    assert b_out["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert b_out["decision_effect"]["schema_version"] == "DecisionEffectV1"

    records = _read_ledger_records(ops_dir)
    assert len(records) >= 2


@pytest.mark.parametrize(
    ("extra_args", "expected_reason"),
    [
        (["--model", "claude-sonnet-4"], "BANNED_MODEL"),
        (
            ["--market-tasks-json", json.dumps([{"task_id": "p", "action": "process payment"}])],
            "BUCKET_A_SAFETY_VIOLATION",
        ),
        (
            [
                "--market-tasks-json", json.dumps([{"task_id": "v", "capabilities": ["visual"]}]),
                "--max-usd", "0.001",
            ],
            "MODALITY_BUDGET_EXCEEDED",
        ),
        (["--market-tasks-json", "{malformed-json"], "INVALID_REQUEST"),
    ],
)
def test_cli_error_paths_exit_1_and_emit_invoked_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    expected_reason: str,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    parser = _build_cli_parser()
    ops_dir = tmp_path / ".ops"

    args = parser.parse_args([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        *extra_args,
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    rc = args.func(args)
    assert rc == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["reason_code"] == expected_reason
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert payload["decision_effect"]["claimed_state"] == "INVOKED"

    records = _read_ledger_records(ops_dir)
    assert len(records) >= 1
    last = records[-1]
    assert last["event_type"] == "invoked"
    assert last["detail"]["decision_effect"]["claimed_state"] == "INVOKED"
    assert last["detail"]["decision_effect"]["behavioral_delta"]["changed"] is False


def test_emit_wire_mesh_telemetry_direct_ledger_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"
    result = emit_wire_mesh_telemetry(
        action="direct-test",
        consumer_id="pytest.wire_mesh",
        activation_mechanism="direct_unit_call",
        before="unrouted",
        after="CliApi",
        receipt_id="rcpt-wn5-02-direct",
        effective=True,
        ops_dir=ops_dir,
        detail={"case": "unit"},
    )
    assert result["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert result["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert result["decision_effect"]["claimed_state"] == "EFFECTIVE"
    records = _read_ledger_records(ops_dir)
    assert len(records) >= 1
    assert any(r["event_type"] == "effective" for r in records)


# ---------------------------------------------------------------------------
# 18. Real CLI subprocess regressions (Astra audit counterexamples)
# ---------------------------------------------------------------------------


def test_cli_subprocess_approval_must_be_typed_bool(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # String "false" for human_approved must fail closed as INVALID_REQUEST
    proc_human_str = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{"task_id": "del-1", "action": "delete", "human_approved": "false"}]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_human_str.returncode == 1
    out_human_str = json.loads(proc_human_str.stdout)
    assert out_human_str["ok"] is False
    assert out_human_str["reason_code"] == "INVALID_REQUEST"

    # String "false" for tier_b_approved must also fail closed as INVALID_REQUEST
    proc_tb_str = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{"task_id": "del-2", "action": "delete", "tier_b_approved": "false"}]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_tb_str.returncode == 1
    out_tb_str = json.loads(proc_tb_str.stdout)
    assert out_tb_str["ok"] is False
    assert out_tb_str["reason_code"] == "INVALID_REQUEST"

    # Literal JSON true succeeds as approved_tier_b
    proc_ok = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{"task_id": "del-3", "action": "delete", "human_approved": True}]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_ok.returncode == 0
    out_ok = json.loads(proc_ok.stdout)
    assert out_ok["ok"] is True
    assert out_ok["market_route"]["assignments"][0]["safety_status"] == "approved_tier_b"


def test_cli_subprocess_caller_bound_child_tier_isolation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # L3 caller trying to smuggle L0 + gemini-4-neon-xhigh in market task JSON -> BANNED_MODEL
    proc_ban = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{"task_id": "esc-1", "tier": "L0", "model": "gemini-4-neon-xhigh"}]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_ban.returncode == 1
    out_ban = json.loads(proc_ban.stdout)
    assert out_ban["ok"] is False
    assert out_ban["reason_code"] == "BANNED_MODEL"

    # L3 caller trying to smuggle L0 without explicit model -> OUT_OF_TIER_RANGE
    proc_oor = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{"task_id": "esc-2", "tier": "L0"}]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_oor.returncode == 1
    out_oor = json.loads(proc_oor.stdout)
    assert out_oor["ok"] is False
    assert out_oor["reason_code"] == "OUT_OF_TIER_RANGE"


def test_cli_subprocess_combines_all_modality_requirements(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # min_modality + required_modality takes the stricter (VisualVla)
    proc_mod = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{
            "task_id": "mod-combo",
            "min_modality": "CliApi",
            "required_modality": "VisualVla",
        }]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_mod.returncode == 0
    out_mod = json.loads(proc_mod.stdout)
    assert out_mod["ok"] is True
    assert out_mod["market_route"]["assignments"][0]["modality"] == "VisualVla"

    # Empty capabilities list must not shadow required_capabilities
    proc_caps = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json",
        json.dumps([{
            "task_id": "caps-combo",
            "capabilities": [],
            "required_capabilities": ["vision"],
        }]),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_caps.returncode == 0
    out_caps = json.loads(proc_caps.stdout)
    assert out_caps["ok"] is True
    assert out_caps["market_route"]["assignments"][0]["modality"] == "VisualVla"


def test_cli_subprocess_huge_max_usd_returns_clean_invalid_request(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # 401-digit integer inside market task JSON
    raw_json_task = f'[{{"task_id": "huge-usd", "max_usd": {_HUGE_401_DIGIT}}}]'
    proc_json = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json", raw_json_task,
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_json.returncode == 1
    assert "Traceback" not in proc_json.stderr
    assert "OverflowError" not in proc_json.stderr
    out_json = json.loads(proc_json.stdout)
    assert out_json["ok"] is False
    assert out_json["reason_code"] == "INVALID_REQUEST"

    # 401-digit value on --max-usd CLI flag
    proc_flag = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", "1",
        "--subsystems", "1",
        "--market-tasks-json", json.dumps([{"task_id": "ok-cli"}]),
        "--max-usd", _HUGE_401_DIGIT,
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc_flag.returncode == 1
    assert "Traceback" not in proc_flag.stderr
    assert "OverflowError" not in proc_flag.stderr
    out_flag = json.loads(proc_flag.stdout)
    assert out_flag["ok"] is False
    assert out_flag["reason_code"] == "INVALID_REQUEST"


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--files", str(_U64_OVERFLOW)),
        ("--subsystems", str(_U64_OVERFLOW)),
        ("--sniper-max-files", str(_U64_OVERFLOW)),
    ],
)
def test_cli_subprocess_u64_overflow_counts_rejected(
    tmp_path: Path,
    flag: str,
    value: str,
) -> None:
    ops_dir = tmp_path / ".ops"
    base_args = {
        "--files": "1",
        "--subsystems": "1",
        "--sniper-max-files": "0",
    }
    base_args[flag] = value
    proc = _run_cli_subprocess([
        "wire-mesh", "route",
        "--tier", "L3",
        "--gear", "cruise",
        "--files", base_args["--files"],
        "--subsystems", base_args["--subsystems"],
        "--sniper-max-files", base_args["--sniper-max-files"],
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    assert out["reason_code"] == "INVALID_REQUEST"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"files": _U64_OVERFLOW, "subsystems": 1},
        {"files": 1, "subsystems": _U64_OVERFLOW},
        {"files": 1, "subsystems": 1, "sniper_max_files": _U64_OVERFLOW},
    ],
)
def test_route_task_python_rejects_u64_overflow(kwargs: dict[str, Any]) -> None:
    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task_python(tier="L3", gear="cruise", **kwargs)
    assert exc_info.value.reason_code == "INVALID_REQUEST"


def test_cli_subprocess_parity_check_native_disabled_honest_failure(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    proc = _run_cli_subprocess([
        "wire-mesh", "parity-check",
        "--repo-root", str(tmp_path),
        "--ops-dir", str(ops_dir),
        "--json",
    ])
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    assert out["parity_ok"] is False
    assert out["native_available"] is False
    assert out["status"] == "native_unavailable"
    assert out["python_self_check_ok"] is True


# ---------------------------------------------------------------------------
# 19. Native parity honesty & diagnostic/payload validation (Findings 4 & 5)
# ---------------------------------------------------------------------------


def test_run_parity_check_generic_native_error_fails_without_python_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, _sha, log_path = _write_native_shim(tmp_path, mode="generic_error", sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    report = run_parity_check(repo_root=tmp_path)
    assert log_path.is_file()
    assert report["native_available"] is True
    assert report["parity_ok"] is False
    assert report["status"] == "parity_mismatch"
    assert report["python_self_check_ok"] is True
    assert len(report["mismatches"]) >= 1


def test_native_transient_stderr_containing_banned_substring_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, sha, log_path = _write_native_shim(
        tmp_path,
        mode="transient_error_with_banned_word",
        sums_mode="match",
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    res = route_task(tier="L3", gear="cruise", files=1, subsystems=1, repo_root=tmp_path)
    assert log_path.is_file()
    assert res["engine"] == "python_fallback"
    assert res["fallback_reason"] == "native_exit_3"
    assert res["binary_sha256"] == sha
    assert res["selected_model"] == "gemini-helium-medium"


@pytest.mark.parametrize(
    "mode",
    ["return_banned_model_flash_lite", "return_banned_model_claude_opus"],
)
def test_native_returning_banned_model_on_exit_0_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    exe, _sha, log_path = _write_native_shim(tmp_path, mode=mode, sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    with pytest.raises(WireMeshPortalError) as exc_info:
        route_task(tier="L3", gear="cruise", files=1, subsystems=1, repo_root=tmp_path)
    assert log_path.is_file()
    assert exc_info.value.reason_code == "BANNED_MODEL"


@pytest.mark.parametrize("mode", ["mismatched_tier", "mismatched_gear"])
def test_native_mismatched_tier_or_gear_falls_back_and_fails_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    exe, sha, log_path = _write_native_shim(tmp_path, mode=mode, sums_mode="match")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    res = route_task(tier="L3", gear="cruise", files=1, subsystems=1, repo_root=tmp_path)
    assert log_path.is_file()
    assert res["engine"] == "python_fallback"
    assert res["fallback_reason"] == "native_policy_mismatch"
    assert res["binary_sha256"] == sha
    assert res["tier"] == "L3"
    assert res["gear"] == "cruise"

    report = run_parity_check(repo_root=tmp_path)
    assert report["native_available"] is True
    assert report["parity_ok"] is False
    assert report["status"] == "parity_mismatch"
    assert len(report["mismatches"]) >= 1
