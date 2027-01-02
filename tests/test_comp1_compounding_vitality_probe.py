"""Unmocked behavioral tests for COMP-1 (#9852) compounding_vitality_probe."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.organ_probes import discover_organ_probes
from fractalpus.organ_probes.compounding_vitality_probe import (
    REPORT_TYPE,
    _seed_healthy_ops,
    evaluate_compounding_vitality,
    main,
)


def _now() -> datetime:
    return datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_auto_discovery_registers_compounding_vitality() -> None:
    probes = discover_organ_probes()
    matches = [p for p in probes if p["id"] == "compounding_vitality"]
    assert len(matches) == 1
    spec = matches[0]
    assert spec["required"] is True
    assert spec["optional_until_merged"] is False
    assert spec["order"] == 85
    assert callable(spec["audit_fn"])
    assert callable(spec["dogfood_fn"])


def test_seeded_healthy_ops_passes_strict_and_cli_json(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "downstream_repo"
    repo.mkdir()
    _seed_healthy_ops(repo, now_utc=_now())

    report = evaluate_compounding_vitality(repo, strict=True, now_utc=_now())
    assert report["report_type"] == REPORT_TYPE
    assert report["healthy"] is True
    assert report["overall_status"] == "HEALTHY"
    assert report["exit_code"] == 0
    assert report["violations"] == []
    assert "COMPOUNDING_VITALITY :: HEALTHY" in report["scorecard_text"]

    rc_json = main(["--repo-root", str(repo), "--strict", "--json"])
    out_json = capsys.readouterr().out
    parsed = json.loads(out_json)
    assert rc_json == 0
    assert parsed["report_type"] == REPORT_TYPE
    assert parsed["healthy"] is True

    rc_text = main(["--repo-root", str(repo), "--strict"])
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert "COMPOUNDING_VITALITY" in out_text


def test_empty_repo_fails_strict_with_all_four_loops(tmp_path: Path) -> None:
    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=_now())
    assert report["healthy"] is False
    assert report["exit_code"] == 1
    for loop_key in (
        "smartscript_adoption",
        "specialization_outcomes",
        "capability_ledger",
        "native_routing_cutover",
    ):
        assert report["loops"][loop_key]["healthy"] is False


def test_loop1_fails_unmeasured_zero_tier_mix_and_mutual_recursion(tmp_path: Path) -> None:
    _seed_healthy_ops(tmp_path, now_utc=_now())
    cockpit = tmp_path / ".ops" / "smartscript_adoption_cockpit.json"
    _write_json(cockpit, {"status": "UNMEASURED", "tier_mix": {"S0": 0, "S1": 0, "S2": 0}})

    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"
    _write_json(comp_dir / "meta-a-to-b.smartscript.json", {"chain": ["alpha", "beta"]})
    _write_json(comp_dir / "meta-b-to-a.smartscript.json", {"chain": ["beta", "alpha"]})

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=_now())
    assert report["healthy"] is False
    assert report["exit_code"] == 1
    l1 = report["loops"]["smartscript_adoption"]
    assert l1["healthy"] is False
    assert any("status_not_measured" in v for v in l1["violations"])
    assert any("tier_mix_empty" in v for v in l1["violations"])
    assert any("mutual_recursion:alpha<->beta" in v for v in l1["violations"])


def test_loop2_fails_missing_roles_outcomes_and_stale_evolve(tmp_path: Path) -> None:
    now = _now()
    stale = (now - timedelta(hours=96)).isoformat()
    _seed_healthy_ops(tmp_path, now_utc=now)
    (tmp_path / ".ops" / "roles" / "outcomes.jsonl").unlink()
    _write_json(
        tmp_path / ".ops" / "specialization" / ".auto_evolve_state.json",
        {"last_tick_utc": stale, "tick_count": 3},
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now, staleness_hours=72.0)
    assert report["healthy"] is False
    l2 = report["loops"]["specialization_outcomes"]
    assert l2["healthy"] is False
    assert any("roles_outcomes_missing" in v for v in l2["violations"])
    assert any("auto_evolve_state_stale" in v for v in l2["violations"])


def test_loop2_flags_wrong_stack_squads_and_polluted_globs(tmp_path: Path) -> None:
    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "specialization" / "squads.jsonl",
        [
            {
                "squad_id": "blood-native-squad",
                "members": [{"owned_globs": ["native/**"]}],
            },
            {
                "squad_id": "godot-gdscript-squad",
                "members": [{"owned_globs": ["scripts/**"]}],
            },
            {
                "squad_id": "cloudflare-workers-squad",
                "members": [{"owned_globs": ["worker/**"]}],
            },
            {
                "squad_id": "core-squad",
                "members": [
                    {"owned_globs": [".worktrees/**"]},
                    {"owned_globs": ["pkg.egg-info/**"]},
                ],
            },
        ],
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    l2 = report["loops"]["specialization_outcomes"]
    assert l2["healthy"] is False
    assert len(l2["wrong_stack_squads"]) == 3
    assert len(l2["polluted_globs"]) == 2


def test_loop3_fails_when_ss_hits_or_spec_hits_zero(tmp_path: Path) -> None:
    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [{"kind": "organ", "organ": "fractalpus.bus.launch", "routing_engine": "native_blood"}],
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    l3 = report["loops"]["capability_ledger"]
    assert l3["healthy"] is False
    assert l3["ss_hits"] == 0
    assert l3["spec_hits"] == 0
    assert any("zero_smartscript_hits" in v for v in l3["violations"])
    assert any("zero_specialization_hits" in v for v in l3["violations"])


def test_loop4_fails_python_fallback_dominance(tmp_path: Path) -> None:
    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"kind": "smartscript", "organ": "pre-pr-verify", "routing_engine": "python_fallback"},
            {"kind": "specialization", "organ": "specialization_selector", "routing_engine": "python_fallback"},
        ],
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    l4 = report["loops"]["native_routing_cutover"]
    assert l4["healthy"] is False
    assert l4["native_hits"] == 0
    assert l4["python_fallback_hits"] == 2
    assert l4["native_hit_rate"] == 0.0
    assert any("python_fallback_only" in v for v in l4["violations"])


def test_loop4_passes_when_native_dominates_bus_receipts(tmp_path: Path) -> None:
    now = _now()
    _seed_healthy_ops(tmp_path, now_utc=now)
    _write_jsonl(
        tmp_path / ".ops" / "bus_routing_receipts.jsonl",
        [
            {"routing_engine": "native_blood"},
            {"routing_engine": "native_blood"},
            {"routing_engine": "python_fallback"},
        ],
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    l4 = report["loops"]["native_routing_cutover"]
    assert l4["healthy"] is True
    assert l4["native_hits"] == 4
    assert l4["python_fallback_hits"] == 1
    assert l4["native_hit_rate"] == 0.8
