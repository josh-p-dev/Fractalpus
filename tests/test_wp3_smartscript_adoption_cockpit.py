"""Behavioral tests for WP-3 (#7283): 3-Gear SmartScript Adoption Cockpit.

Covers:
1. Zero ``"SmartScripts ($0):"`` strings remain in ``fractalpus/`` or ``hooks/``.
2. ``context_binding.py`` injects ``"3-Gear SmartScripts"`` and the 6 ``depot://`` URIs.
3. ``smartscripts stats`` handles missing, empty, and corrupt JSON without crashing.
4. ``smartscripts info <id>`` prints ``--input`` schema and S0/S1/S2 gear breakdown.
5. ``DEOPT_BAILOUT`` includes ``failed_step_index``, ``diagnostic_reason``, and ``missing_input_key``.
6. Vitals adoption cockpit metrics (``foom_receipt_compiler``, ``live_hud_receipt_generator``,
   ``zero_shelfware_sweeper``) surface adoption %, S0/S1/S2 mix, missed count, and crystallized count/names.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.bus.launch_cells.context_binding import _build_smartscripts_cheat_card
from fractalpus.smartscripts import __main__ as ss_main
from fractalpus.smartscripts.graduation import _emit_deopt_bailout as grad_emit_deopt
from fractalpus.smartscripts.runtime_cells.receipts import emit_deopt_bailout
from fractalpus.vitals.foom_receipt_compiler import (
    evaluate_foom_thresholds,
    extract_smartscript_adoption_cockpit,
    render_foom_receipt_markdown,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    generate_smartscript_adoption_cockpit,
)
from fractalpus.vitals.zero_shelfware_sweeper import (
    classify_shelfware,
    summarize_smartscript_adoption,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_DEPOT_URIS = [
    "depot://library/ci-failure-triage",
    "depot://hunter/three_gear_review_seal",
    "depot://hunter/three_gear_shift_pulse",
    "depot://meta/smartscript-composer",
    "depot://org/blind-council",
    "depot://meta/do",
]


def test_zero_smartscripts_dollar_zero_label_remains() -> None:
    """No ``SmartScripts ($0):`` label may remain in fractalpus/ or hooks/ Python files."""
    hits: list[str] = []
    needle = "SmartScripts ($0):"
    for root_name in ("fractalpus", "hooks"):
        root = REPO_ROOT / root_name
        for py_file in root.rglob("*.py"):
            try:
                text = py_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if needle in text:
                hits.append(str(py_file.relative_to(REPO_ROOT)))
    assert hits == [], f"Found legacy '{needle}' in: {hits}"


def test_context_binding_injects_three_gear_and_depot_uris(tmp_path: Path) -> None:
    """Cheat card must advertise 3-Gear SmartScripts and all 6 canonical depot:// URIs."""
    ops_dir = tmp_path / ".ops"
    sm_root = ops_dir / "smartscripts"
    skill_dir = sm_root / "pre-pr-verify"
    skill_dir.mkdir(parents=True, exist_ok=True)
    spec = {
        "skill_id": "pre-pr-verify",
        "active_version": 1,
        "version": 1,
        "health_state": "healthy",
        "enabled": True,
        "degraded": False,
        "rollback_disabled": False,
        "input_schema": [{"name": "repo_root", "type": "string", "required": True}],
    }
    (sm_root / "capability_index.json").write_text(
        json.dumps({"skills": [{"skill_id": "pre-pr-verify", "active_version": 1, "health_state": "healthy"}]}),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(json.dumps(spec), encoding="utf-8")
    (skill_dir / "v1.manifest.json").write_text(json.dumps(spec), encoding="utf-8")

    card, skill_ids = _build_smartscripts_cheat_card(tmp_path, ops_dir)
    assert skill_ids == ["pre-pr-verify"]
    assert card.startswith("3-Gear SmartScripts (S0 Blood + S1 Jev + S2 DeepSeek):")
    assert "SmartScripts ($0):" not in card
    for uri in EXPECTED_DEPOT_URIS:
        assert uri in card, f"Missing depot URI: {uri}"


@pytest.mark.parametrize("content", [None, "", "   \n  ", "{corrupt-json"])
def test_smartscripts_stats_handles_missing_empty_corrupt_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
) -> None:
    """``smartscripts stats`` must exit 0 with structured zeroed stats on bad/missing JSON."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True)
    if content is not None:
        (store_dir / "stats.json").write_text(content, encoding="utf-8")
        (store_dir / "capability_index.json").write_text(content, encoding="utf-8")

    args = SimpleNamespace(store_dir=str(store_dir), json=True)
    rc = ss_main._cmd_stats(args)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert payload.get("ok") is True
    assert payload.get("total_runs", 0) == 0


def test_smartscripts_info_helpers_schema_and_gear_breakdown() -> None:
    """``_extract_input_schema_summary`` and ``_compute_gear_breakdown`` expose schema & S0/S1/S2."""
    manifest = SimpleNamespace(
        skill_id="demo-three-gear",
        input_schema=[
            {"name": "target", "type": "string", "required": True},
            {"name": "dry_run", "type": "boolean", "required": False, "default": True},
        ],
        steps=[
            SimpleNamespace(kind="blood", command="echo s0"),
            SimpleNamespace(kind="jev_triage", model="jev-1.16.0"),
            SimpleNamespace(kind="llm_plan", tier="S2"),
        ],
    )
    schema_summary = ss_main._extract_input_schema_summary(manifest)
    assert isinstance(schema_summary, list)
    assert len(schema_summary) == 2
    assert any(item.get("name") == "target" for item in schema_summary)

    gears = ss_main._compute_gear_breakdown(manifest)
    assert set(gears.keys()) >= {"S0", "S1", "S2"}
    assert sum(int(gears[k]) for k in ("S0", "S1", "S2")) >= 1


def test_deopt_bailout_includes_diagnostic_fields(tmp_path: Path) -> None:
    """Both runtime and graduation DEOPT_BAILOUT emitters include step/reason/missing_input_key."""
    payload = emit_deopt_bailout(
        SimpleNamespace(
            store_dir=tmp_path,
            abort_tracker=SimpleNamespace(record_abort=lambda _t: None),
            store=SimpleNamespace(
                store_dir=tmp_path,
                append_deopt_bailout=lambda **_kw: None,
                emit_deopt_receipt=lambda **_kw: None,
                record_deopt_event=lambda **_kw: None,
            ),
            _append_rsi_event=lambda *_a, **_kw: None,
        ),
        skill_id="demo-skill",
        version=1,
        failed_step_index=2,
        commit_point_index=3,
        failed_assertion="missing required input key 'repo_root'",
        stdout_excerpt="",
        stderr_excerpt="KeyError: 'repo_root'",
        health_transition="healthy->degraded",
        consecutive_failures=1,
    )
    assert payload["failed_step_index"] == 2
    assert "repo_root" in str(payload["diagnostic_reason"])
    assert "missing_input_key" in payload

    store_dir = tmp_path / "store"
    store_dir.mkdir()
    grad_emit_deopt(
        store_dir,
        "demo-skill",
        "schema mismatch",
        "1",
        failed_step_index=1,
        diagnostic_reason="missing required input",
        missing_input_key="target",
    )
    events_path = store_dir / "deopt_events.jsonl"
    if not events_path.is_file():
        jsonl_files = list(store_dir.rglob("*.jsonl"))
        assert jsonl_files, "Expected DEOPT_BAILOUT jsonl event file"
        events_path = jsonl_files[0]
    event = json.loads(events_path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert event["event"] == "DEOPT_BAILOUT"
    assert event["failed_step_index"] == 1
    assert event["diagnostic_reason"] == "missing required input"
    assert event["missing_input_key"] == "target"


def test_vitals_adoption_cockpit_metrics(tmp_path: Path) -> None:
    """Vitals modules surface adoption %, S0/S1/S2 mix, missed count, and crystallized info."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    receipt = {
        "adoption_pct": 66.7,
        "tier_mix": {"S0": 4, "S1": 2, "S2": 1},
        "pareto_token_uplift": 12000,
        "pareto_usd_uplift": 0.42,
        "missed_smartscript_count": 3,
        "newly_crystallized_count": 2,
        "newly_crystallized_names": ["ci-unblock", "merge-closeout"],
        "total_events": 7,
    }
    (ops_dir / "smartscript_adoption_receipt.json").write_text(
        json.dumps(receipt), encoding="utf-8"
    )

    hud = generate_smartscript_adoption_cockpit(tmp_path)
    assert hud["status"] == "MEASURED"
    assert isinstance(hud["adoption_pct"], (int, float))
    assert hud["adoption_pct"] > 0
    assert hud["tier_mix"] == {"S0": 4, "S1": 2, "S2": 1}
    assert hud["missed_smartscript_count"] == 3
    assert hud["newly_crystallized_count"] == 2
    assert hud["newly_crystallized_names"] == ["ci-unblock", "merge-closeout"]

    sweeper = summarize_smartscript_adoption(repo_root=tmp_path)
    assert "adoption_pct" in sweeper
    assert "tier_mix" in sweeper
    assert "missed_smartscript_count" in sweeper
    assert "newly_crystallized_count" in sweeper
    assert "newly_crystallized_names" in sweeper

    shelf = classify_shelfware(commands_dir=tmp_path, repo_root=tmp_path)
    assert "smartscript_adoption" in shelf

    foom_extracted = extract_smartscript_adoption_cockpit({"smartscript_adoption_cockpit": hud})
    assert foom_extracted["adoption_pct"] == hud["adoption_pct"]
    eval_res = evaluate_foom_thresholds({"smartscript_adoption_cockpit": hud})
    assert "smartscript_adoption_cockpit" in eval_res
    md = render_foom_receipt_markdown(eval_res)
    assert "3-Gear SmartScript Adoption Cockpit" in md
