from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"
BLOOD_PATH = REPO_ROOT / "fractalpus-native" / "hooks" / "staleness_guard.blood"


def _parse_default_thresholds(blood_source: str) -> dict[str, int | float | bool]:
    """Extract default threshold fields from sg_default_thresholds() in staleness_guard.blood."""
    match = re.search(
        r"priv fn sg_default_thresholds\(\)\s*->\s*SgThresholds\s*\{\s*SgThresholds\s*\{(.*?)\}\s*\}",
        blood_source,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("sg_default_thresholds() block not found in staleness_guard.blood")

    body = match.group(1)
    parsed: dict[str, int | float | bool] = {}
    for line in body.splitlines():
        clean = line.strip().rstrip(",")
        if not clean or clean.startswith("//") or ":" not in clean:
            continue
        key, raw_val = (part.strip() for part in clean.split(":", 1))
        if raw_val in ("true", "false"):
            parsed[key] = raw_val == "true"
        elif "." in raw_val:
            parsed[key] = float(raw_val)
        else:
            parsed[key] = int(raw_val)
    return parsed


def _assert_parity(config_path: Path, blood_path: Path) -> None:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    budgets = cfg["shift_budgets"]
    defaults = _parse_default_thresholds(blood_path.read_text(encoding="utf-8"))

    assert defaults["yellow_compactions"] == budgets["pcp_rotation_compactions"]
    assert defaults["red_compactions"] == budgets["red_compactions"]
    assert defaults["yellow_turns"] == budgets["yellow_turns"]
    assert defaults["red_turns"] == budgets["red_turns"]
    assert defaults["context_first_when_tokens_present"] is budgets["context_first_when_tokens_present"]


def _evaluate_zone(
    *,
    compactions: int,
    turns: int,
    level: str,
    defaults: dict[str, int | float | bool],
) -> str:
    red_turns = int(defaults["red_turns"])
    yellow_turns = int(defaults["yellow_turns"])
    red_compactions = int(defaults["red_compactions"])
    yellow_compactions = int(defaults["yellow_compactions"])

    if turns >= red_turns or compactions >= red_compactions:
        return "red"
    if level in ("L0", "L1") and compactions >= yellow_compactions:
        return "red"
    if turns >= yellow_turns or compactions >= yellow_compactions:
        return "yellow"
    return "green"


def test_staleness_guard_blood_matches_config_ssot() -> None:
    _assert_parity(CONFIG_PATH, BLOOD_PATH)


def test_staleness_guard_blood_loads_config_and_context_first_flag() -> None:
    source = BLOOD_PATH.read_text(encoding="utf-8")
    assert 'obj.get_view("context_first_when_tokens_present")' in source
    assert 'join_path(cwd, "fractalpus.config.json")' in source
    assert 'join_path(cwd, ".ops/fractalpus.json")' in source


@pytest.mark.parametrize(
    ("compactions", "turns", "level", "expected"),
    [
        (1, 150, "L3", "green"),
        (1, 150, "L0", "green"),
        (2, 150, "L3", "yellow"),
        (1, 600, "L3", "yellow"),
        (1, 800, "L3", "red"),
        (3, 150, "L3", "red"),
    ],
)
def test_staleness_guard_threshold_zones(
    compactions: int,
    turns: int,
    level: str,
    expected: str,
) -> None:
    defaults = _parse_default_thresholds(BLOOD_PATH.read_text(encoding="utf-8"))
    assert _evaluate_zone(
        compactions=compactions,
        turns=turns,
        level=level,
        defaults=defaults,
    ) == expected


def test_mutated_threshold_fails_parity(tmp_path: Path) -> None:
    original = BLOOD_PATH.read_text(encoding="utf-8")
    mutated = re.sub(r"(yellow_turns:\s*)\d+", r"\g<1>150", original, count=1)
    assert mutated != original

    mutated_path = tmp_path / "staleness_guard.blood"
    mutated_path.write_text(mutated, encoding="utf-8")

    with pytest.raises(AssertionError):
        _assert_parity(CONFIG_PATH, mutated_path)
