"""Behavioral-delta tests for live personality_chemistry wiring (#3374).

Verifies real runtime behavior across:
  - ``fractalpus.specialization.selector`` (chemistry overlay resolution & receipt rationale)
  - ``fractalpus.bus.launch._bind_pre_dispatch_context`` (pre-dispatch overlay injection)
  - ``fractalpus.bus.retire._record_active_bai_and_specialist_memory_on_retire``
    (live persona evolution into ``<ops_dir>/specialization/personas.jsonl`` with ``state='ACTIVE'``)
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fractalpus.bus.launch import _bind_pre_dispatch_context
from fractalpus.bus.retire import _record_active_bai_and_specialist_memory_on_retire
from fractalpus.specialization.models import SelectionReceiptV1
from fractalpus.specialization.selector import (
    resolve_squad_chemistry_overlay,
    select_specialist,
)
from fractalpus.squads.personality_chemistry import load_personas_from_jsonl


def test_selector_resolve_squad_chemistry_overlay_real_squad() -> None:
    result = resolve_squad_chemistry_overlay(
        "swarm-showrunner-squad",
        role="showrunner",
        task_text="Synthesize shift broadcast arc",
        hat_ids=("broadcast",),
    )
    assert result["squad_id"] == "swarm-showrunner-squad"
    assert result["synthesizer_callsign"] == "Leo"
    overlay_text = result["overlay_text"]
    assert isinstance(overlay_text, str) and overlay_text.strip()
    assert "Squad Chemistry [swarm-showrunner-squad]:" in overlay_text
    assert "Leo" in overlay_text
    assert "E+ A- C+ N- O+" in overlay_text
    assert "broadcast" in overlay_text


def test_selector_resolve_squad_chemistry_overlay_matches_overlay_id_and_fail_open() -> None:
    by_overlay = resolve_squad_chemistry_overlay(
        "",
        overlay_ids=("asymmetric-bounty-squad-viper",),
        role="bounty_hunter",
        task_text="Audit fresh economic seam",
    )
    assert by_overlay["squad_id"] == "asymmetric-bounty-squad"
    assert by_overlay["synthesizer_callsign"] == "Viper"
    assert "Viper" in by_overlay["overlay_text"]

    assert resolve_squad_chemistry_overlay("", overlay_ids=()) == {}


def test_select_specialist_surfaces_squad_chemistry_in_rationale() -> None:
    candidates = [
        {
            "role": "builder",
            "task_families": ["oss_bounty"],
            "keywords": ["oss", "upstream", "pr", "issue"],
            "base_prior": 0.75,
        }
    ]
    receipt = select_specialist(
        "Fix upstream OSS issue with minimal PR",
        "oss_bounty",
        candidates,
        use_jev=False,
        squad_id="oss-bounty-closer-squad",
    )
    assert "[chemistry=oss-bounty-closer-squad:Razor]" in receipt.rationale
    # Strict schema round-trip stays intact.
    roundtripped = SelectionReceiptV1.from_dict(receipt.to_dict())
    assert roundtripped.receipt_id == receipt.receipt_id
    assert "[chemistry=oss-bounty-closer-squad:Razor]" in roundtripped.rationale


def test_bus_launch_bind_pre_dispatch_injects_chemistry_overlay(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ob = SimpleNamespace()
    raw_prompt = "/swarm Verify live browser workflow end-to-end."

    bound_prompt, meta, _eff_ov, _ov_id = _bind_pre_dispatch_context(
        ob,
        prompt_text=raw_prompt,
        slot="ghost-lane-1",
        level="L2",
        role="ghost_hands_operator",
        norm_bus_lvl="l2",
        task_family="ghost_hands",
        tags=["browser"],
        title="Ghost Hands Live Check",
        owned_globs=["tests/test_personality_chemistry_live_wiring.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        squad_id="ghost-hands-live-squad",
        hat_ids=("live_browser",),
    )

    assert bound_prompt.startswith("/swarm ")
    assert "### Squad Chemistry Overlay" in bound_prompt
    assert "Squad Chemistry [ghost-hands-live-squad]:" in bound_prompt
    assert "Flint" in bound_prompt
    assert "E+ A- C+ N- O+" in bound_prompt
    assert meta["squad_chemistry_injected"] is True
    assert meta["squad_chemistry_id"] == "ghost-hands-live-squad"
    assert meta["squad_chemistry_synthesizer"] == "Flint"
    digest = meta["squad_chemistry_sha256"]
    assert isinstance(digest, str) and digest
    assert all(ch in "0123456789abcdef" for ch in digest)


def test_bus_launch_bind_pre_dispatch_without_squad_does_not_inject(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ob = SimpleNamespace()

    bound_prompt, meta, _eff_ov, _ov_id = _bind_pre_dispatch_context(
        ob,
        prompt_text="Plain task with no squad binding.",
        slot="plain-lane-1",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="general",
        tags=[],
        title="Plain Task",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
    )

    assert "### Squad Chemistry Overlay" not in bound_prompt
    assert "squad_chemistry_injected" not in meta


def test_bus_retire_evolves_persona_to_active_jsonl(tmp_path: Path) -> None:
    target_ops = tmp_path / ".ops"
    target_ops.mkdir(parents=True, exist_ok=True)

    first = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=target_ops,
        cid="cid-3374-a",
        role_val="taste_critic",
        gear_val="active",
        task_family="showrunner",
        overlay_ids=["showrunner-leo"],
        squad_id="swarm-showrunner-squad",
        hat_ids=["broadcast"],
        specialist_id="showrunner-leo",
        evidence={"outcome_verified": True, "reward_scalar": 1.0},
        five_state="VERIFIED_PASS",
    )
    second = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=target_ops,
        cid="cid-3374-b",
        role_val="taste_critic",
        gear_val="active",
        task_family="showrunner",
        overlay_ids=["showrunner-leo"],
        squad_id="swarm-showrunner-squad",
        hat_ids=["broadcast"],
        specialist_id="showrunner-leo",
        evidence={"outcome_verified": True, "reward_scalar": 0.0},
        five_state="VERIFIED_FAIL",
    )

    assert first["persona_evolved"] is True
    assert first["persona_id"] == "showrunner-leo-a2"
    assert first["persona_generation"] == 2
    assert first["persona_state"] == "ACTIVE"

    assert second["persona_evolved"] is True
    assert second["persona_generation"] == 3
    assert second["persona_state"] == "ACTIVE"

    personas_path = target_ops / "specialization" / "personas.jsonl"
    assert personas_path.is_file()
    raw_lines = [
        json.loads(line)
        for line in personas_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(raw_lines) == 2
    assert all(row["state"] == "ACTIVE" for row in raw_lines)

    loaded = load_personas_from_jsonl(store_path=personas_path)
    assert [p.generation for p in loaded] == [2, 3]
    assert loaded[-1].state == "ACTIVE"
    assert any("VERIFIED_PASS" in scar for scar in loaded[-1].evolved_scars)
    assert any("VERIFIED_FAIL" in scar for scar in loaded[-1].evolved_scars)
