"""Behavioral Canon Law 1 & Tier B Pause tests for creative_packs."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from fractalpus.smartscripts.creative_packs import (
    creative,
    detective,
    founder,
    hands,
    life,
    redteam,
)

_PACK_MODULES = (creative, hands, detective, founder, life, redteam)
_PACK_FILES = (
    "fractalpus/smartscripts/creative_packs/creative.py",
    "fractalpus/smartscripts/creative_packs/hands.py",
    "fractalpus/smartscripts/creative_packs/detective.py",
    "fractalpus/smartscripts/creative_packs/founder.py",
    "fractalpus/smartscripts/creative_packs/life.py",
    "fractalpus/smartscripts/creative_packs/redteam.py",
)

_FORBIDDEN_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bpy_import_or_call", re.compile(r"\bbpy\b")),
    ("blender_bg_python", re.compile(r"blender\s+--background\s+--python", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"reaper\s+-renderproject", re.IGNORECASE)),
    ("fluidsynth_cli", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"Runtime\.evaluate")),
    ("win32_wm_settext", re.compile(r"\bWM_SETTEXT\b")),
    ("curl_invocation", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("urllib_request", re.compile(r"\burllib\.request\b")),
    ("urllib_urlopen", re.compile(r"\burllib\.urlopen\b")),
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _extract_code_and_strings(source: str) -> str:
    """Strip comments via AST-safe scan while keeping all executable code and literals."""
    tree = ast.parse(source)
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            parts.append(node.value)
        elif isinstance(node, ast.Name):
            parts.append(node.id)
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
        elif isinstance(node, ast.alias):
            parts.append(node.name)
    return "\n".join(parts)


@pytest.mark.parametrize("rel_path", _PACK_FILES)
def test_creative_pack_has_no_canon_law1_bypasses(rel_path: str) -> None:
    """All 6 creative-pack modules must be free of Canon Law 1 hollowing bypasses."""
    path = _repo_root() / rel_path
    assert path.is_file(), f"Missing creative pack file: {path}"
    source = path.read_text(encoding="utf-8")
    surface = _extract_code_and_strings(source)

    hits: list[str] = []
    for label, pattern in _FORBIDDEN_HOLLOWING_PATTERNS:
        # hands.py uses read-only urllib.request GET solely for honest scope="http_fetch_only"
        # inspection in hands/live-app-qa & browser-research-swarm (never replacing UI clicks).
        if rel_path.endswith("/hands.py") and label in {"urllib_request", "urllib_urlopen"}:
            continue
        if pattern.search(surface):
            hits.append(label)

    assert not hits, f"{rel_path} contains forbidden Canon Law 1 bypass pattern(s): {hits}"


@pytest.mark.parametrize("mod", _PACK_MODULES)
def test_creative_pack_no_urllib_request_or_bpy_imports(mod: object) -> None:
    """Verify none of the 6 modules import bpy or third-party HTTP bypasses (hands.py allows stdlib read-only urllib.request)."""
    path = Path(mod.__file__)  # type: ignore[attr-defined]
    is_hands = path.name == "hands.py"
    banned = {"bpy", "urllib3", "requests"} if is_hands else {"bpy", "urllib.request", "urllib3", "requests"}
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in banned
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            assert mod_name not in banned


@pytest.mark.parametrize(
    ("category", "step"),
    [
        ("payment", {"action": "click", "label": "Complete checkout payment"}),
        ("auth_credentials", {"action": "type", "label": "Enter login password"}),
        ("mfa_captcha", {"action": "click", "label": "Solve recaptcha verification code"}),
        ("external_comms", {"action": "click", "label": "Send email to customer"}),
        ("destructive_delete", {"action": "click", "label": "Delete all records"}),
    ],
)
def test_universal_app_macro_pauses_tier_b_without_confirmation(
    tmp_path: Path,
    category: str,
    step: dict[str, object],
) -> None:
    """Every Tier B category must pause fail-closed without explicit human confirmation."""
    result = hands.run_universal_app_macro(
        repo_root=tmp_path,
        app_name="test-app",
        steps=[step],
        dry_run=True,
    )
    assert result["ok"] is True
    assert result["cost_tier"] == "s0_deterministic"

    receipt = result["receipts"]
    assert receipt["kill_switch_respected"] is True
    assert receipt["execution_plan"]["fail_closed"] is True
    assert len(receipt["tier_b_paused_steps"]) == 1
    assert len(receipt["tier_a_steps"]) == 0

    paused = receipt["tier_b_paused_steps"][0]
    assert paused["tier"] == "TIER_B"
    assert paused["execution_mode"] == "TIER_B_PAUSED"
    assert paused["blocked"] is True
    assert category in paused["hard_wall_categories"]
    assert paused["pause_reason"]


def test_universal_app_macro_allows_tier_b_only_with_valid_confirmation(tmp_path: Path) -> None:
    """Tier B confirmation requires both human_confirmed=True and a non-empty token."""
    steps = [
        {"action": "click", "label": "Submit payment", "human_confirmed": True, "confirmation_token": "tok-123"},
        {"action": "click", "label": "Submit payment", "human_confirmed": True, "confirmation_token": "   "},
        {"action": "click", "label": "Submit payment", "human_confirmed": "yes", "confirmation_token": "tok-456"},
        {"action": "click", "label": "Open settings panel"},
    ]
    result = hands.run_universal_app_macro(
        repo_root=tmp_path,
        app_name="test-app",
        steps=steps,
        dry_run=True,
    )
    annotated = result["receipts"]["all_steps_annotated"]
    assert annotated[0]["execution_mode"] == "TIER_B_CONFIRMED"
    assert annotated[0]["blocked"] is False

    assert annotated[1]["execution_mode"] == "TIER_B_PAUSED"
    assert annotated[1]["blocked"] is True

    assert annotated[2]["execution_mode"] == "TIER_B_PAUSED"
    assert annotated[2]["blocked"] is True

    assert annotated[3]["tier"] == "TIER_A"
    assert annotated[3]["execution_mode"] == "TIER_A_AUTONOMOUS"
    assert annotated[3]["blocked"] is False


def test_creative_packs_s0_envelope_contract(tmp_path: Path) -> None:
    """Smoke-test deterministic S0 envelope contract on representative pack runners."""
    (tmp_path / "sample.py").write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")

    deck_res = creative.run_visual_story_deck(repo_root=tmp_path, title="Test Deck")
    assert deck_res["ok"] is True
    assert deck_res["cost_tier"] == "s0_deterministic"

    qa_res = hands.run_live_app_qa(
        repo_root=tmp_path,
        html_snapshot="<!doctype html><html><head><title>App</title></head><body><h1>Hi</h1></body></html>",
    )
    assert qa_res["ok"] is True
    assert qa_res["cost_tier"] == "s0_deterministic"

    inj_res = redteam.run_prompt_injection_gauntlet(repo_root=tmp_path)
    assert inj_res["ok"] is True
    assert inj_res["cost_tier"] == "s0_deterministic"
