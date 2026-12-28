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


def test_bus_launch_resolves_chemistry_from_accepted_squad_overlay(tmp_path: Path) -> None:
    """Finding #1: resolve chemistry from accepted effective_overlay['squad_overlay']."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ob = SimpleNamespace(
        _resolve_auto_specialist_overlay=lambda **_kw: (
            {
                "role": "builder",
                "instructions": "Hunt fresh economic seams with failing-to-passing local PoCs.",
                "version": "1.0",
                "tags": ["security"],
                "max_chars": 600,
                "squad_overlay": {"squad_id": "asymmetric-bounty-squad"},
            },
            "squad:asymmetric-bounty-squad",
        )
    )

    bound_prompt, meta, _eff_ov, _ov_id = _bind_pre_dispatch_context(
        ob,
        prompt_text="/swarm Inspect fresh diff for cross-contract exploit seams.",
        slot="bounty-lane-1",
        level="L2",
        role="bounty_hunter",
        norm_bus_lvl="l2",
        task_family="security_bounty",
        tags=["security"],
        title="Bounty Seam Audit",
        owned_globs=["src/"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
    )

    assert bound_prompt.startswith("/swarm ")
    assert "### Squad Chemistry Overlay" in bound_prompt
    assert "Viper" in bound_prompt
    assert meta["squad_chemistry_injected"] is True
    assert meta["squad_chemistry_id"] == "asymmetric-bounty-squad"
    assert meta["squad_id"] == "asymmetric-bounty-squad"


def test_routing_telemetry_forwards_squad_id_to_selector(
    tmp_path: Path, monkeypatch: object
) -> None:
    """Finding #2: routing_telemetry_cell passes canonical squad_id into select_specialist."""
    from fractalpus.bus_cells import routing_telemetry_cell as rtc
    from fractalpus.specialization import selector as selector_mod

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    captured: dict[str, object] = {}
    real_select = selector_mod.select_specialist
    real_ob_attr = rtc._ob_attr

    def _spy_select(*args: object, **kwargs: object) -> SelectionReceiptV1:
        captured.update(kwargs)
        return real_select(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(  # type: ignore[attr-defined]
        rtc,
        "_ob_attr",
        lambda name, default=None: _spy_select if name == "select_specialist" else real_ob_attr(name, default),
    )

    info = rtc._record_launch_specialization(
        ops_dir=ops_dir,
        conversation_id="cid-squad-parity-1",
        task_text="Audit fresh economic seams",
        task_family="security_bounty",
        level="L2",
        role="bounty_hunter",
        tags=["security"],
        use_jev=False,
        squad_id="asymmetric-bounty-squad",
        repo_root=tmp_path,
    )

    assert captured.get("squad_id") == "asymmetric-bounty-squad"
    assert info.get("squad_id") == "asymmetric-bounty-squad"


def test_bus_retire_defers_non_decisive_outcomes(tmp_path: Path) -> None:
    """Finding #3: unverified/contested retirements do not mutate personas.jsonl."""
    target_ops = tmp_path / ".ops"
    target_ops.mkdir(parents=True, exist_ok=True)

    unverified = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=target_ops,
        cid="cid-unverified-1",
        role_val="bounty_hunter",
        gear_val="active",
        task_family="security_bounty",
        overlay_ids=[],
        squad_id="asymmetric-bounty-squad",
        hat_ids=[],
        specialist_id="bounty-viper-a2",
        evidence={"outcome_verified": False},
        five_state="UNVERIFIED_RETIREMENT_ONLY",
    )
    contested = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=target_ops,
        cid="cid-contested-1",
        role_val="bounty_hunter",
        gear_val="active",
        task_family="security_bounty",
        overlay_ids=[],
        squad_id="asymmetric-bounty-squad",
        hat_ids=[],
        specialist_id="bounty-viper-a2",
        evidence={"outcome_verified": True, "verifier_verdict": "CONTESTED"},
        five_state="CONTESTED_OR_INCONCLUSIVE",
    )

    assert unverified["persona_evolved"] is False
    assert unverified["persona_evolution_deferred_reason"] == "non_decisive_outcome:UNVERIFIED_RETIREMENT_ONLY"
    assert contested["persona_evolved"] is False
    assert contested["persona_evolution_deferred_reason"] == "non_decisive_outcome:CONTESTED_OR_INCONCLUSIVE"
    assert not (target_ops / "specialization" / "personas.jsonl").exists()


def test_bus_retire_serializes_concurrent_persona_evolution(tmp_path: Path) -> None:
    """Finding #4: interprocess file lock prevents duplicate generation writes."""
    import concurrent.futures

    target_ops = tmp_path / ".ops"
    target_ops.mkdir(parents=True, exist_ok=True)

    def _run_retire(idx: int) -> dict[str, object]:
        return _record_active_bai_and_specialist_memory_on_retire(
            target_ops=target_ops,
            cid=f"cid-concurrent-{idx}",
            role_val="taste_critic",
            gear_val="active",
            task_family="showrunner",
            overlay_ids=[],
            squad_id="swarm-showrunner-squad",
            hat_ids=[],
            specialist_id="showrunner-leo-a2",
            evidence={"outcome_verified": True, "reward_scalar": 1.0},
            five_state="VERIFIED_PASS",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_run_retire, [1, 2]))

    assert all(r["persona_evolved"] is True for r in results)
    personas_path = target_ops / "specialization" / "personas.jsonl"
    loaded = load_personas_from_jsonl(store_path=personas_path)
    assert sorted(p.generation for p in loaded) == [2, 3]


def test_bus_retire_aborts_on_malformed_jsonl_preserving_history(tmp_path: Path) -> None:
    """Finding #5: malformed personas.jsonl aborts evolution without resetting generation."""
    from dataclasses import replace

    from fractalpus.squads.personality_chemistry import get_squad_chemistry, save_persona_to_jsonl

    target_ops = tmp_path / ".ops"
    personas_path = target_ops / "specialization" / "personas.jsonl"
    chem = get_squad_chemistry("swarm-showrunner-squad")
    leo = next(m for m in chem.members if m.callsign == "Leo")
    save_persona_to_jsonl(replace(leo, generation=5), store_path=personas_path)
    with personas_path.open("a", encoding="utf-8") as fh:
        fh.write("{corrupted json line\n")
    original_bytes = personas_path.read_bytes()

    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=target_ops,
        cid="cid-corrupt-1",
        role_val="taste_critic",
        gear_val="active",
        task_family="showrunner",
        overlay_ids=[],
        squad_id="swarm-showrunner-squad",
        hat_ids=[],
        specialist_id="showrunner-leo-a2",
        evidence={"outcome_verified": True, "reward_scalar": 1.0},
        five_state="VERIFIED_PASS",
    )

    assert res["persona_evolved"] is False
    assert str(res.get("persona_evolution_aborted_reason") or "").startswith("malformed_history:")
    assert personas_path.read_bytes() == original_bytes


def test_bus_launch_honors_no_auto_overlay_and_env_disable(
    tmp_path: Path, monkeypatch: object
) -> None:
    """Finding #6: honor no_auto_overlay=True and FRACTALPUS_DISABLE_AUTO_OVERLAY=1."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ob = SimpleNamespace()

    bound_flag, meta_flag, _, _ = _bind_pre_dispatch_context(
        ob,
        prompt_text="Task with auto overlay disabled by flag.",
        slot="suppressed-flag-1",
        level="L2",
        role="bounty_hunter",
        norm_bus_lvl="l2",
        task_family="security_bounty",
        tags=[],
        title="Suppressed Flag",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        no_auto_overlay=True,
        selected_overlay_ids=("asymmetric-bounty-squad-viper",),
    )
    assert "### Squad Chemistry Overlay" not in bound_flag
    assert "squad_chemistry_injected" not in meta_flag
    assert meta_flag.get("squad_chemistry_suppressed") is True

    monkeypatch.setenv("FRACTALPUS_DISABLE_AUTO_OVERLAY", "1")  # type: ignore[attr-defined]
    bound_env, meta_env, _, _ = _bind_pre_dispatch_context(
        ob,
        prompt_text="Task with auto overlay disabled by env.",
        slot="suppressed-env-1",
        level="L2",
        role="oss_diplomat",
        norm_bus_lvl="l2",
        task_family="oss_bounty",
        tags=[],
        title="Suppressed Env",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        selected_overlay_ids=("oss-bounty-closer-squad-razor",),
    )
    assert "### Squad Chemistry Overlay" not in bound_env
    assert "squad_chemistry_injected" not in meta_env
    assert meta_env.get("squad_chemistry_suppressed") is True

