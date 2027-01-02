"""Tests for BH-3A (#9480): single 60-second ``fractalpus start`` entrypoint."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

from fractalpus.onboarding.wizard import (
    build_capability_cards,
    detect_environment,
    format_wizard_receipt,
    run_start_wizard,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_detect_tools_all_present_offline(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "synthetic-test-token")
    monkeypatch.setenv("CLAUDE_CODE", "1")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("BLOOD_HOME", str(tmp_path / ".blood"))
    monkeypatch.setenv("SMARTSCRIPT_DEPOT_HOME", str(tmp_path / "depot"))

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"claude", "codex", "gh", "blood", "smartscript-depot"} else None

    with (
        mock.patch("fractalpus.onboarding.wizard.shutil.which", side_effect=fake_which),
        mock.patch.object(importlib.util, "find_spec", return_value=object()),
    ):
        env = detect_environment(tmp_path)

    tools = env["tools"]
    assert set(tools.keys()) == {"claude", "codex", "gh", "blood", "smartscript-depot"}
    for tool_id, info in tools.items():
        assert info["detected"] is True, f"{tool_id} should be detected"
        assert info["offline_check"] is True
    assert tools["gh"]["authenticated"] is True
    assert tools["gh"]["status"] == "authenticated"


def test_detect_tools_all_missing_offline(tmp_path: Path, monkeypatch) -> None:
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE", "CODEX_HOME", "BLOOD_HOME", "SMARTSCRIPT_DEPOT_HOME", "APPDATA"):
        monkeypatch.delenv(var, raising=False)

    with (
        mock.patch("fractalpus.onboarding.wizard.shutil.which", return_value=None),
        mock.patch("fractalpus.onboarding.wizard.Path.home", return_value=tmp_path),
        mock.patch.object(importlib.util, "find_spec", return_value=None),
    ):
        env = detect_environment(tmp_path)

    tools = env["tools"]
    assert set(tools.keys()) == {"claude", "codex", "gh", "blood", "smartscript-depot"}
    for tool_id, info in tools.items():
        assert info["detected"] is False, f"{tool_id} should be missing"
        assert info["status"] == "missing"
        assert info["offline_check"] is True
    assert tools["gh"]["authenticated"] is False


def test_capability_cards_have_what_how_why_and_render(tmp_path: Path, monkeypatch) -> None:
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    with (
        mock.patch("fractalpus.onboarding.wizard.shutil.which", return_value=None),
        mock.patch("fractalpus.onboarding.wizard.Path.home", return_value=tmp_path),
        mock.patch.object(importlib.util, "find_spec", return_value=None),
    ):
        receipt = run_start_wizard(tmp_path, non_interactive=True, skip_demo=True)

    assert receipt["offline"] is True
    assert receipt["cost_usd"] == 0
    cards = receipt["capability_cards"]
    assert len(cards) == 5
    assert {c["id"] for c in cards} == {"claude", "codex", "gh", "blood", "smartscript-depot"}
    for card in cards:
        assert card["opt_in"] is True
        assert card["what"]
        assert card["how"]
        assert card["why"]

    rendered = format_wizard_receipt(receipt)
    assert "Capability Cards (opt-in, offline $0):" in rendered
    assert "What:" in rendered
    assert "How:" in rendered
    assert "Why:" in rendered
    for name in ("Claude Code", "Codex CLI", "GitHub CLI (gh)", "Blood Runtime", "SmartScript Depot"):
        assert name in rendered


def test_build_capability_cards_reflects_gh_unauthenticated() -> None:
    cards = build_capability_cards({"gh": {"detected": True, "status": "unauthenticated"}})
    gh_card = next(c for c in cards if c["id"] == "gh")
    assert gh_card["detected"] is True
    assert gh_card["status"] == "unauthenticated"
    assert gh_card["opt_in"] is True


def test_readme_documents_fractalpus_start() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "fractalpus start" in readme
    assert "60-Second" in readme
