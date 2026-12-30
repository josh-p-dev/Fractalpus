"""Behavioral tests for deterministic docs/ROADMAP.md synchronization."""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.sync_living_docs import check_living_docs, collect_canonical_facts

REPO_ROOT = Path(__file__).resolve().parents[1]
ROADMAP_PATH = REPO_ROOT / "docs" / "ROADMAP.md"
CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"


def test_roadmap_sync_is_deterministic_offline() -> None:
    """Offline S0 check must pass with zero drift on docs/ROADMAP.md."""
    result = check_living_docs(REPO_ROOT, offline=True)
    roadmap_mismatches = [
        item for item in result.get("mismatches", []) if item.get("file") == "docs/ROADMAP.md"
    ]
    assert roadmap_mismatches == [], f"Unexpected docs/ROADMAP.md drift: {roadmap_mismatches}"


def test_roadmap_has_shipped_and_gen2_forward_milestones_without_stale_placeholders() -> None:
    """docs/ROADMAP.md must list shipped milestones and real Gen-2 forward epics."""
    text = ROADMAP_PATH.read_text(encoding="utf-8")
    for milestone in ("v4.0.0", "v5.0.0", "v6.5.0", "v6.6.0", "v6.7.0", "v7.0.0"):
        assert milestone in text, f"Missing milestone {milestone} in docs/ROADMAP.md"

    assert "v4.x / Future" not in text
    assert "v5.x / Future" not in text


def test_roadmap_contains_zero_banned_file_count_heuristics() -> None:
    """docs/ROADMAP.md must never reintroduce banned file-count sniper cutoffs."""
    text = ROADMAP_PATH.read_text(encoding="utf-8")
    assert "sniper_max_files" not in text
    assert not re.search(r"len\(\s*files\s*\)\s*>\s*\d+", text)


def test_roadmap_model_defaults_match_fractalpus_config() -> None:
    """Model tier defaults rendered in docs/ROADMAP.md must match fractalpus.config.json."""
    text = ROADMAP_PATH.read_text(encoding="utf-8")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    models = cfg["models"]
    facts = collect_canonical_facts(REPO_ROOT)

    for tier in ("l0", "l1", "l2", "l3", "worker", "peer_sniper"):
        expected_model = models[tier]
        assert expected_model in text, f"Missing {tier} model {expected_model!r} in docs/ROADMAP.md"
        assert facts["models"][tier] == expected_model
