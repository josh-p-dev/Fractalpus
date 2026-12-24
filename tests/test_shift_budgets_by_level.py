"""Tests for per-tier shift_budgets.by_level overrides across config_loader, schema, doctor, and watchdog."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import config_loader  # noqa: E402
import fractalpus_cli  # noqa: E402


def test_resolve_shift_budgets_by_level_case_insensitive_overlay() -> None:
    cfg = {
        "shift_budgets": {
            "yellow_turns": 60,
            "red_turns": 120,
            "yellow_steps": 160,
            "by_level": {
                "L0": {"yellow_turns": 300, "red_turns": 450},
                "l2": {"yellow_steps": 200},
            },
        }
    }
    l0 = config_loader.resolve_shift_budgets(cfg=cfg, level="L0")
    assert l0["yellow_turns"] == 300.0
    assert l0["red_turns"] == 450.0
    assert l0["yellow_steps"] == 160.0

    l0_lower = config_loader.resolve_shift_budgets(cfg=cfg, level="l0")
    assert l0_lower["yellow_turns"] == 300.0

    l1 = config_loader.resolve_shift_budgets(cfg=cfg, level="L1")
    assert l1["yellow_turns"] == 60.0
    assert l1["red_turns"] == 120.0

    l2 = config_loader.resolve_shift_budgets(cfg=cfg, level="L2")
    assert l2["yellow_steps"] == 200.0
    assert l2["yellow_turns"] == 60.0

    flat = config_loader.resolve_shift_budgets(cfg=cfg)
    assert flat["yellow_turns"] == 60.0
    assert "by_level" not in flat


def test_validate_shift_budgets_by_level() -> None:
    assert config_loader.validate_shift_budgets_by_level({
        "by_level": {"L0": {"yellow_turns": 300, "red_turns": 450}, "worker": {"yellow_steps": 100}}
    }) == []

    errs_bad_lvl = config_loader.validate_shift_budgets_by_level({"by_level": {"L9": {"yellow_turns": 10}}})
    assert any("unknown level key" in e for e in errs_bad_lvl)

    errs_bad_key = config_loader.validate_shift_budgets_by_level({"by_level": {"L0": {"bogus": 10}}})
    assert any("not a recognized" in e for e in errs_bad_key)

    errs_bad_type = config_loader.validate_shift_budgets_by_level({"by_level": {"L0": {"yellow_turns": True}}})
    assert any("must be a number" in e for e in errs_bad_type)


def test_doctor_flags_invalid_shift_budgets_by_level(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "fractalpus.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "shift_budgets": {"by_level": {"L9": {"yellow_turns": 999}}},
        }),
        encoding="utf-8",
    )
    res = fractalpus_cli._run_doctor_checks(repo_dir=tmp_path, plugins_dir=tmp_path)
    repo_check = next(c for c in res["checks"] if c["name"] == "repo_config")
    assert repo_check["status"] == "FAIL"
    assert "invalid shift_budgets" in repo_check["detail"]


def test_schema_allows_by_level_and_preserves_additional_properties_false() -> None:
    schema = json.loads((_REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))
    sb = schema["properties"]["shift_budgets"]
    assert sb["additionalProperties"] is False
    assert "yellow_turns" in sb["properties"]
    assert "red_turns" in sb["properties"]
    assert "yellow_context_pct" in sb["properties"]
    assert "red_context_pct" in sb["properties"]
    by_lvl = sb["properties"]["by_level"]
    assert by_lvl["additionalProperties"] is False
    assert by_lvl["patternProperties"]
