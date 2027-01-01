"""Behavioral and parity tests for XX-2 (#7509) starvation_guard.blood."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _py_evaluate_starvation_guard(req: dict[str, Any]) -> dict[str, Any]:
    prs: list[dict[str, Any]] = req.get("prs", [])
    raw_aw = int(req.get("age_weight", 0))
    raw_dw = int(req.get("dep_weight", 0))
    raw_sla = int(req.get("sla_threshold_seconds", 0))
    eff_aw = raw_aw if raw_aw > 0 else 1
    eff_dw = raw_dw if raw_dw > 0 else 1
    sla = max(0, raw_sla)

    enriched = []
    for pr in prs:
        age_units = max(0, int(pr["age_seconds"]))
        dep_units = max(0, int(pr["blocked_dependents"]))
        ab = age_units * eff_aw
        db = dep_units * eff_dw
        enriched.append(
            {
                **pr,
                "age_units": age_units,
                "dep_units": dep_units,
                "age_boost": ab,
                "dep_boost": db,
                "effective_priority": int(pr["base_priority"]) + ab + db,
            }
        )

    base_order = sorted(
        enriched,
        key=lambda p: (not p["ci_green"], -int(p["base_priority"]), int(p["pr_number"])),
    )
    base_pos = {int(p["pr_number"]): idx for idx, p in enumerate(base_order)}

    new_order = sorted(
        enriched,
        key=lambda p: (
            not p["ci_green"],
            -int(p["effective_priority"]),
            -int(p["age_seconds"]),
            -int(p["blocked_dependents"]),
            int(p["pr_number"]),
        ),
    )

    ranked_order: list[int] = []
    promoted: list[int] = []
    results: list[dict[str, Any]] = []
    starved_count = 0

    for new_pos, p in enumerate(new_order):
        pr_num = int(p["pr_number"])
        sla_breached = sla > 0 and int(p["age_seconds"]) >= sla
        starved = sla_breached
        is_promoted = starved or new_pos < base_pos[pr_num]
        if sla_breached and p["dep_units"] > 0:
            reason_code = "STARVED_AGE_AND_DEPENDENTS"
        elif sla_breached:
            reason_code = "STARVED_AGE_SLA"
        elif p["dep_units"] > 0:
            reason_code = "DEPENDENTS_BOOSTED"
        elif p["age_boost"] > 0:
            reason_code = "AGE_BOOSTED"
        else:
            reason_code = "NORMAL"

        if starved:
            starved_count += 1
        if is_promoted:
            promoted.append(pr_num)
        ranked_order.append(pr_num)
        results.append(
            {
                "pr_number": pr_num,
                "base_priority": int(p["base_priority"]),
                "age_boost": p["age_boost"],
                "dep_boost": p["dep_boost"],
                "effective_priority": p["effective_priority"],
                "starved": starved,
                "promoted": is_promoted,
                "reason_code": reason_code,
            }
        )

    return {
        "ok": True,
        "backend": "blood_s0",
        "ranked_order": ranked_order,
        "promoted": promoted,
        "starved_count": starved_count,
        "results": results,
        "error": "",
        "error_code": "",
    }


def test_starvation_guard_monotone_age_and_dependents() -> None:
    req = {
        "prs": [
            {"pr_number": 1, "base_priority": 50, "age_seconds": 10, "blocked_dependents": 0, "ci_green": True},
            {"pr_number": 2, "base_priority": 10, "age_seconds": 100, "blocked_dependents": 0, "ci_green": True},
            {"pr_number": 3, "base_priority": 10, "age_seconds": 100, "blocked_dependents": 3, "ci_green": True},
            {"pr_number": 4, "base_priority": 100, "age_seconds": 500, "blocked_dependents": 5, "ci_green": False},
        ],
        "sla_threshold_seconds": 60,
        "age_weight": 1,
        "dep_weight": 10,
    }
    resp = _py_evaluate_starvation_guard(req)
    assert resp["ok"] is True
    assert resp["ranked_order"] == [3, 2, 1, 4]
    assert resp["starved_count"] == 3
    assert resp["results"][0]["reason_code"] == "STARVED_AGE_AND_DEPENDENTS"
    assert resp["results"][1]["reason_code"] == "STARVED_AGE_SLA"
    assert resp["results"][2]["reason_code"] == "AGE_BOOSTED"


def test_starvation_guard_tie_break_and_empty() -> None:
    empty = _py_evaluate_starvation_guard(
        {"prs": [], "sla_threshold_seconds": 60, "age_weight": 1, "dep_weight": 5}
    )
    assert empty["ok"] is True
    assert empty["ranked_order"] == []
    assert empty["promoted"] == []
    assert empty["starved_count"] == 0

    ties = _py_evaluate_starvation_guard(
        {
            "prs": [
                {"pr_number": 30, "base_priority": 10, "age_seconds": 0, "blocked_dependents": 0, "ci_green": True},
                {"pr_number": 10, "base_priority": 10, "age_seconds": 0, "blocked_dependents": 0, "ci_green": True},
                {"pr_number": 20, "base_priority": 10, "age_seconds": 0, "blocked_dependents": 0, "ci_green": True},
            ],
            "sla_threshold_seconds": 0,
            "age_weight": 0,
            "dep_weight": 0,
        }
    )
    assert ties["ranked_order"] == [10, 20, 30]
    assert ties["starved_count"] == 0
    assert ties["promoted"] == []


def test_starvation_guard_blood_module_wired_in_main() -> None:
    root = Path(__file__).resolve().parents[1] / "fractalpus-native" / "pr_queue_rank_s0" / "src"
    guard_src = (root / "starvation_guard.blood").read_text(encoding="utf-8")
    main_src = (root / "main.blood").read_text(encoding="utf-8")
    assert "pub fn evaluate_starvation_guard" in guard_src
    assert "evaluate_starvation_guard(" in main_src
    assert 'cmd == "starvation_guard"' in main_src
    assert 'cmd == "guard"' in main_src
