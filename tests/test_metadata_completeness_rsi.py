"""Regression tests for P0 metadata completeness (`missing_meta:pcp_card:model`)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402


def test_mint_shift_card_populates_explicit_model_role_level(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)
    out_card = tmp_path / "out" / "pcp_card.json"

    card, written = pcp_engine.mint_shift_card(
        conversation_id="conv-meta-1",
        level="L3",
        role="builder",
        slot="l3_meta_test",
        workspace_root=ws,
        output_card=out_card,
        strict_index=True,
    )

    assert card["level"] == "L3"
    assert card["role"] == "builder"
    assert isinstance(card["model"], str) and card["model"].strip()
    assert out_card.is_file()
    assert written

    # Pointer card must also carry explicit model, role, level.
    pointer = json.loads(out_card.read_text(encoding="utf-8"))
    assert pointer["level"] == "L3"
    assert pointer["role"] == "builder"
    assert pointer["model"] == card["model"]


def test_mint_shift_card_respects_explicit_model(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)
    cfg_path = ws / ".ops" / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "models": {
                    "l3": "gemini-helium-medium",
                    "aliases": {"fast-l3": "gemini-helium-low"},
                }
            }
        ),
        encoding="utf-8",
    )

    card, _ = pcp_engine.mint_shift_card(
        conversation_id="conv-meta-explicit",
        level="L3",
        role="builder",
        model="fast-l3",
        workspace_root=ws,
        strict_index=True,
    )

    assert card["model"] == "gemini-helium-low"


def test_resolve_shift_card_backfills_missing_model_and_interactive_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)

    # Interactive fallback when no card exists.
    fallback, src, _ = pcp_engine.resolve_shift_card(
        conversation_id="conv-does-not-exist",
        cwd=ws,
    )
    assert src == "interactive_default"
    assert fallback["level"]
    assert fallback["role"]
    assert isinstance(fallback["model"], str) and fallback["model"].strip()

    # Legacy card missing `model`.
    legacy_path = tmp_path / "legacy_card.json"
    legacy_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "conversation_id": "conv-legacy",
                "level": "L2",
                "role": "builder",
                "workspace_root": str(ws),
            }
        ),
        encoding="utf-8",
    )
    resolved, src2, _ = pcp_engine.resolve_shift_card(
        conversation_id="conv-legacy",
        cwd=ws,
        explicit_card=legacy_path,
    )
    assert src2 == "explicit_card"
    assert resolved["level"] == "L2"
    assert resolved["role"] == "builder"
    assert isinstance(resolved["model"], str) and resolved["model"].strip()


def test_config_loader_resolve_model_fallback_when_tier_empty() -> None:
    cfg = {
        "models": {
            "l3": "",
            "l2": "   ",
            "aliases": {},
            "role_overrides": {},
        },
        "banned_models": {"universal_substrings": [], "child_only_substrings": []},
        "routing": {"respect_role_overrides": False},
    }
    model = config_loader.resolve_model("l3", cfg=cfg)
    assert isinstance(model, str) and model.strip()
    assert model == config_loader._FALLBACK_DEFAULTS["models"]["l3"]


def test_pcp_engine_cli_init_accepts_model_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)
    shifts_dir = tmp_path / "shifts"
    rc = pcp_engine.main(
        [
            "init",
            "--level",
            "L3",
            "--role",
            "builder",
            "--model",
            "gemini-helium-low",
            "--slot",
            "l3_cli_meta",
            "--conversation-id",
            "conv-cli-meta",
            "--cwd",
            str(ws),
            "--shifts-dir",
            str(shifts_dir),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["card"]["model"] == "gemini-helium-low"
    assert payload["card"]["level"] == "L3"
    assert payload["card"]["role"] == "builder"
