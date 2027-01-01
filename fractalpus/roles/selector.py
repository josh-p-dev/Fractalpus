"""3-stage surgical repo-local role selector (<25ms p50, fail-open)."""
from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from .registry import RoleSpecV1, discover_roles, validate_role_boundary

S1_ABSTENTION_THRESHOLD = 0.60
_COORDINATOR_LEVELS = frozenset({"l0", "l1", "l2"})


@dataclass
class RoleSelectionResult:
    """Structured result emitted by ``select_role``."""

    selected: RoleSpecV1 | None
    role_id: str = ""
    score: float = 0.0
    selection_gear: str = "s0_glob"
    s1_status: str = "skipped_no_key"
    s1_score: float | None = None
    bandit_score: float | None = None
    candidates_considered: int = 0
    elapsed_ms: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary."""
        data = asdict(self)
        data["selected"] = self.selected.to_dict() if self.selected is not None else None
        return data


def _glob_matches(owned_globs: tuple[str, ...], domain_globs: tuple[str, ...]) -> float:
    if not owned_globs or not domain_globs:
        return 0.0
    hits = 0
    for og in owned_globs:
        og_norm = og.replace("\\", "/").lstrip("./")
        for dg in domain_globs:
            dg_norm = dg.replace("\\", "/").lstrip("./")
            if fnmatch.fnmatch(og_norm, dg_norm) or fnmatch.fnmatch(dg_norm, og_norm):
                hits += 1
                break
    return hits / max(1, len(owned_globs))


def _signal_hits(text: str, signals: tuple[str, ...]) -> float:
    if not text or not signals:
        return 0.0
    low = text.lower()
    hits = sum(1 for sig in signals if sig.lower() in low)
    return hits / max(1, len(signals))


def _load_bandit_state(repo_root: pathlib.Path | None) -> dict[str, Any]:
    if repo_root is None:
        return {}
    path = pathlib.Path(repo_root) / ".ops" / "roles" / "bandit_state.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _bandit_mean_score(state: Mapping[str, Any], role_id: str) -> float | None:
    arms = state.get("arms") if isinstance(state.get("arms"), Mapping) else state
    arm = arms.get(role_id)
    if not isinstance(arm, Mapping):
        return None
    try:
        alpha = float(arm.get("alpha", 1.0))
        beta = float(arm.get("beta", 1.0))
        if alpha <= 0 or beta <= 0:
            return None
        return alpha / (alpha + beta)
    except (TypeError, ValueError):
        return None


def _persona_polarity_adjustment(
    spec: RoleSpecV1,
    persona_polarity: Mapping[str, float] | None,
) -> float:
    """Optional Makino-Sakai positional persona polarity alignment bonus."""
    if not persona_polarity or not spec.persona_vector:
        return 0.0
    common_keys = set(persona_polarity.keys()) & set(spec.persona_vector.keys())
    if not common_keys:
        return 0.0
    dot = sum(float(persona_polarity[k]) * float(spec.persona_vector[k]) for k in common_keys)
    return max(-0.15, min(0.15, dot * 0.1))


def _has_s1_api_key() -> bool:
    return bool(
        os.environ.get("OPENROUTER_API_KEY", "").strip()
        or os.environ.get("JEV_API_KEY", "").strip()
    )


def select_role(
    *,
    repo_root: str | pathlib.Path | None = None,
    plugin_root: str | pathlib.Path | None = None,
    roles: Mapping[str, RoleSpecV1] | None = None,
    level: str = "l3",
    task_title: str = "",
    brief_text: str = "",
    owned_globs: list[str] | tuple[str, ...] = (),
    explicit_role: str = "",
    explicit_overlay: Any = None,
    persona_polarity: Mapping[str, float] | None = None,
    s1_matcher: Callable[[str, list[RoleSpecV1]], Mapping[str, float]] | None = None,
    now_utc: datetime | None = None,
) -> RoleSelectionResult:
    """Run 3-stage surgical role selection:

    - Coordinator guard: L0/L1/L2 abstain unless explicit ``role`` / ``overlay`` is requested.
    - Stage 0: deterministic glob/stack/trigger/state/expiry/firewall pre-filter.
    - Stage 1: optional ``jev-1.16.0`` semantic matcher with ``< 0.60`` abstention gate.
    - Stage 2: persisted Thompson/e-value bandit score + Makino-Sakai persona polarity.
    """
    t0 = time.perf_counter()
    lvl_norm = str(level or "").strip().lower()
    exp_role = str(explicit_role or "").strip().lower()

    if lvl_norm in _COORDINATOR_LEVELS and not exp_role and explicit_overlay is None:
        return RoleSelectionResult(
            selected=None,
            selection_gear="abstain_coordinator",
            s1_status="skipped_coordinator",
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            reason="coordinator_lean_guard",
        )

    role_map = dict(roles) if roles is not None else discover_roles(repo_root, plugin_root=plugin_root)
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    query_text = f"{task_title}\n{brief_text}".strip()
    owned_tuple = tuple(str(g).strip() for g in (owned_globs or ()) if str(g).strip())

    # Stage 0: deterministic pre-filter
    stage0_candidates: list[tuple[RoleSpecV1, float]] = []
    for spec in role_map.values():
        state = str(spec.state or "").strip().upper()
        if state not in ("ACTIVE", "SHADOW"):
            continue
        if spec.is_expired(now_utc=now):
            continue
        ok, _ = validate_role_boundary(spec)
        if not ok:
            continue
        if exp_role and spec.role_id != exp_role:
            continue
        g_score = _glob_matches(owned_tuple, spec.domain_globs)
        st_score = _signal_hits(query_text, spec.stack_signals)
        tr_score = _signal_hits(query_text, spec.trigger_signals)
        base_score = (0.50 * g_score) + (0.25 * st_score) + (0.25 * tr_score)
        if exp_role and spec.role_id == exp_role:
            base_score = max(base_score, 1.0)
        stage0_candidates.append((spec, base_score))

    if not stage0_candidates:
        return RoleSelectionResult(
            selected=None,
            selection_gear="s0_glob",
            s1_status="skipped_no_candidates",
            candidates_considered=0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            reason="no_eligible_roles",
        )

    # Stage 1: optional S1 jev-1.16.0 semantic matcher (< 0.60 abstention gate)
    s1_scores: dict[str, float] = {}
    s1_status = "skipped_no_key"
    selection_gear = "s0_glob"
    if s1_matcher is not None:
        try:
            raw_scores = s1_matcher(query_text, [s for s, _ in stage0_candidates])
            for rid, val in (raw_scores or {}).items():
                s1_scores[str(rid).lower()] = float(val)
            s1_status = "ok"
            selection_gear = "s1_jev"
        except (OSError, RuntimeError, TypeError, ValueError):
            s1_status = "error_fallback_s0"
            selection_gear = "s0_glob"
    elif _has_s1_api_key():
        # Key present but no live HTTP client wired inside the fast <25ms selector path.
        s1_status = "skipped_no_client"
        selection_gear = "s0_glob"

    # Stage 2: persisted Thompson/e-value bandit state + persona polarity
    rr_path = pathlib.Path(repo_root) if repo_root is not None else None
    bandit_state = _load_bandit_state(rr_path)

    best_spec: RoleSpecV1 | None = None
    best_total = -1.0
    best_s1: float | None = None
    best_bandit: float | None = None

    for spec, s0_score in stage0_candidates:
        s1_val = s1_scores.get(spec.role_id)
        if s1_status == "ok" and (s1_val is None or s1_val < S1_ABSTENTION_THRESHOLD) and not exp_role:
            continue
        b_mean = _bandit_mean_score(bandit_state, spec.role_id)
        polarity = _persona_polarity_adjustment(spec, persona_polarity)
        combined = s0_score
        if s1_status == "ok" and s1_val is not None:
            combined = (0.45 * s0_score) + (0.55 * s1_val)
        if b_mean is not None:
            combined = (0.85 * combined) + (0.15 * b_mean)
            if selection_gear == "s1_jev":
                selection_gear = "s2_bandit"
        combined += polarity
        if combined > best_total:
            best_total = combined
            best_spec = spec
            best_s1 = s1_val
            best_bandit = b_mean

    if best_spec is None:
        return RoleSelectionResult(
            selected=None,
            selection_gear=selection_gear,
            s1_status=s1_status,
            candidates_considered=len(stage0_candidates),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            reason="abstained_below_s1_threshold",
        )

    return RoleSelectionResult(
        selected=best_spec,
        role_id=best_spec.role_id,
        score=round(best_total, 6),
        selection_gear=selection_gear,
        s1_status=s1_status,
        s1_score=round(best_s1, 6) if best_s1 is not None else None,
        bandit_score=round(best_bandit, 6) if best_bandit is not None else None,
        candidates_considered=len(stage0_candidates),
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        reason="selected",
    )
