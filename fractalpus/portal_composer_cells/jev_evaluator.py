from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any


def build_hosted_jev_evaluator(
    *,
    timeout_s: float = 4.0,
) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    """Return an opt-in evaluator backed by hosted jev-1.16.0, or None if unavailable."""
    try:
        from fractalpus import jev_adapter
    except Exception:  # noqa: BLE001 - optional hosted Jev adapter
        return None

    is_cfg_fn = getattr(jev_adapter, "is_configured", None)
    ask_pack_fn = getattr(jev_adapter, "ask_pack", None)
    if not callable(ask_pack_fn):
        return None
    if callable(is_cfg_fn):
        try:
            if not bool(is_cfg_fn()):
                return None
        except Exception:  # noqa: BLE001 - fail-open Jev config check
            return None
    else:
        if not os.environ.get("JEV_API_KEY", "").strip():
            return None

    def _jev_eval(payload: dict[str, Any]) -> dict[str, Any]:
        candidates = payload.get("candidate_combos") or []
        combo_ids = [
            str(c.get("combo_id"))
            for c in candidates
            if isinstance(c, Mapping) and c.get("combo_id")
        ][:8]
        if not combo_ids:
            return {"rankings": [], "novel_combos": []}

        questions = [
            {
                "id": f"fit_{cid}",
                "type": "score",
                "instructions": (
                    f"Rate 0-1 how strongly portal combo '{cid}' unlocks the goal "
                    "given the live organ graph and dormancy findings."
                ),
            }
            for cid in combo_ids
        ]
        state = {
            "task": "portal_combo_ranking",
            "goal_context": payload.get("goal_context", ""),
            "repo_profile": payload.get("repo_profile", {}),
            "dormancy_codes": [
                f.get("code")
                for f in (payload.get("dormancy_findings") or [])
                if isinstance(f, Mapping)
            ],
            "candidate_combos": [
                {
                    "combo_id": c.get("combo_id"),
                    "title": c.get("title"),
                    "organs": c.get("organs"),
                    "readiness": c.get("readiness"),
                }
                for c in candidates[:8]
                if isinstance(c, Mapping)
            ],
        }
        decision = ask_pack_fn(
            state,
            questions,
            caller_scope="fractalpus.portal_composer.rank",
            timeout_s=float(timeout_s),
            emit_receipt=True,
        )
        if getattr(decision, "status", None) != "ok":
            return {"rankings": [], "novel_combos": []}
        answers = getattr(decision, "answers", None) or {}
        rankings: list[dict[str, Any]] = []
        if isinstance(answers, Mapping):
            for cid in combo_ids:
                ans = answers.get(f"fit_{cid}")
                val: float | None = None
                if isinstance(ans, (int, float)) and not isinstance(ans, bool):
                    val = float(ans)
                elif isinstance(ans, Mapping):
                    raw = ans.get("score", ans.get("value"))
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                        val = float(raw)
                if val is not None:
                    norm = val / 100.0 if val > 1.0 else val
                    rankings.append(
                        {
                            "combo_id": cid,
                            "synergy_score": round(max(0.0, min(1.0, norm)), 4),
                            "rationale": "Scored by hosted jev-1.16.0.",
                        }
                    )
        return {"rankings": rankings, "novel_combos": []}

    return _jev_eval
