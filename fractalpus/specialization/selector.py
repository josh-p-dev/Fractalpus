"""Specialist selection, hosted Jev scoring integration, and cold-start domain inference.

Layer 4 (selector) in the ``fractalpus.specialization`` acyclic DAG.
May import from stdlib, ``fractalpus.topology_ledger``, L0, L1, L2, and L3.
"""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence
import uuid

from fractalpus.topology_ledger import validate_dispatch_features

from ._helpers import (
    _as_float,
    _as_str_tuple,
    _clamp,
    _clamp_rationale,
    _is_expired_utc,
    _local_fit_score,
    _scale_dylan_to_unit,
    _sha256_text,
    _tokenize,
    _utc_now_iso,
    normalize_task_family,
)
from .bandit import ContextualSpecializationBandit
from .calibration import compute_dylan_importance
from .constants import (
    DEFAULT_ABSTAIN_THRESHOLD,
    DEFAULT_BASELINE_COST_USD,
    _STALE_STATUSES,
)
from .domain_synthesis import (
    PolyglotStackSignal,
    infer_task_family,
    normalize_core_role,
    probe_repo_stack,
)
from .jev_scorer import (
    JevCandidateScoreResult,
    resolve_jev_api_key,
    score_candidates_with_hosted_jev,
)
from .models import (
    RankedSpecializationComboV1,
    RoleScorecardV1,
    SelectionCandidateV1,
    SelectionReceiptV1,
)
from .policy import is_model_or_tier_banned

__all__ = [
    "MAX_ATTACHED_OVERLAYS",
    "_lookup_scorecard",
    "_resolve_jev_scorer",
    "resolve_squad_chemistry_overlay",
    "select_specialist",
]

MAX_ATTACHED_OVERLAYS: int = 3

_STALE_GH_OVERLAY_RE = re.compile(r"(?:^|[-_:])ghost_hands(?:$|[-_:])", re.IGNORECASE)

_GENERIC_OVERLAY_KEYWORDS: frozenset[str] = frozenset({
    "general",
    "default",
    "core",
    "squad",
    "builder",
    "verifier",
    "architect",
    "coordinator",
    "researcher",
    "skeptic",
    "worker",
    "task",
    "tasks",
    "file",
    "files",
    "code",
    "test",
    "tests",
    "fix",
    "add",
    "update",
    "build",
    "run",
    "check",
    "repo",
    "module",
    "script",
    "scripts",
})

_PLACEHOLDER_TASK_FAMILIES: frozenset[str] = frozenset({
    "",
    "general",
    "unknown",
    "default",
    "none",
    "null",
    "na",
    "n_a",
    "misc",
    "other",
    "unspecified",
})


def _is_weak_or_placeholder_family(raw_family: str) -> bool:
    """Return True when a task family is empty, placeholder, or purely numeric."""
    cleaned = str(raw_family or "").strip().lstrip("#").strip().lower()
    if not cleaned:
        return True
    if cleaned.isdigit():
        return True
    return cleaned in _PLACEHOLDER_TASK_FAMILIES


def _extract_overlay_role(overlay: Mapping[str, Any]) -> str:
    """Read normalized core role from canonical or legacy overlay keys."""
    raw = (
        overlay.get("base_role_affinity")
        or overlay.get("base_role")
        or overlay.get("role")
        or ""
    )
    return normalize_core_role(str(raw))


def _extract_overlay_families(overlay: Mapping[str, Any]) -> tuple[str, ...]:
    """Read task families from canonical or legacy overlay keys."""
    raw = overlay.get("applicability_task_families")
    if not raw:
        raw = overlay.get("task_families")
    return tuple(
        str(f).strip().lower()
        for f in _as_str_tuple(raw)
        if str(f).strip()
    )


def _extract_overlay_id(overlay: Mapping[str, Any]) -> str:
    return str(overlay.get("overlay_id") or overlay.get("id") or "").strip()


def _is_overlay_active(overlay: Mapping[str, Any]) -> bool:
    state = str(overlay.get("state") or overlay.get("status") or "").strip().upper()
    if state != "ACTIVE":
        return False
    expiry = str(overlay.get("expiry_utc") or "").strip()
    if expiry and _is_expired_utc(expiry):
        return False
    return True


def _is_stale_gh_overlay_id(overlay_id: str) -> bool:
    """Return True for obsolete legacy ``gh-*`` overlay identifiers."""
    return bool(_STALE_GH_OVERLAY_RE.search(str(overlay_id or "").strip()))


def _overlay_specificity_score(
    overlay: Mapping[str, Any],
    effective_task_family: str,
    task_tokens: set[str],
    task_tags_norm: set[str],
) -> int:
    """Score how specifically an overlay matches the task domain.

    Returns ``0`` when the overlay should NOT be attached.
    """
    fam_norm = effective_task_family.strip().lower()
    fam_is_real = bool(fam_norm and fam_norm not in _PLACEHOLDER_TASK_FAMILIES)
    fam_canon = fam_norm.replace("-", "_")
    fam_tokens = {
        tok
        for tok in _tokenize(fam_norm.replace("-", " ").replace("_", " "))
        if tok not in _GENERIC_OVERLAY_KEYWORDS and len(tok) >= 2
    } if fam_is_real else set()

    ov_families = _extract_overlay_families(overlay)
    ov_fams_real = [f for f in ov_families if f and f not in _PLACEHOLDER_TASK_FAMILIES]
    raw_keywords = overlay.get("keywords") or ()
    ov_keywords = {
        str(k).strip().lower()
        for k in _as_str_tuple(raw_keywords)
        if str(k).strip() and str(k).strip().lower() not in _GENERIC_OVERLAY_KEYWORDS
    }

    score = 0
    matched_family = False

    if fam_is_real:
        for ov_fam in ov_fams_real:
            ov_canon = ov_fam.replace("-", "_")
            if ov_fam == fam_norm or ov_canon == fam_canon:
                score += 100
                matched_family = True
                break
        if not matched_family:
            for ov_fam in ov_fams_real:
                ov_tokens = {
                    tok
                    for tok in _tokenize(ov_fam.replace("-", " ").replace("_", " "))
                    if tok not in _GENERIC_OVERLAY_KEYWORDS and len(tok) >= 2
                }
                overlap = ov_tokens & fam_tokens
                if overlap:
                    score += 50 * len(overlap)
                    matched_family = True
                elif (
                    len(fam_norm) >= 4
                    and len(ov_fam) >= 4
                    and (fam_norm in ov_fam or ov_fam in fam_norm)
                ):
                    score += 20
                    matched_family = True

    if ov_keywords:
        tag_hits = ov_keywords & task_tags_norm
        if tag_hits:
            score += 40 * len(tag_hits)
        if fam_tokens:
            fam_kw_hits = ov_keywords & fam_tokens
            if fam_kw_hits:
                score += 25 * len(fam_kw_hits)
        # Only fall back to free-text task_tokens when the overlay has no
        # conflicting real domain family, or when the task family itself is a placeholder.
        if not fam_is_real or not ov_fams_real or matched_family:
            text_hits = ov_keywords & (task_tokens - _GENERIC_OVERLAY_KEYWORDS)
            if text_hits:
                score += 10 * len(text_hits)

    return score


def _overlay_matches_domain(
    overlay: Mapping[str, Any],
    effective_task_family: str,
    task_tokens: set[str],
    task_tags_norm: set[str],
) -> bool:
    """Return True when an overlay matches the effective domain or task tokens."""
    return (
        _overlay_specificity_score(
            overlay, effective_task_family, task_tokens, task_tags_norm
        )
        > 0
    )


def _merge_candidate_families(cand: Mapping[str, Any]) -> tuple[str, ...]:
    """Merge canonical ``applicability_task_families`` and legacy ``task_families``."""
    merged: list[str] = []
    for key in ("task_families", "applicability_task_families"):
        for item in _as_str_tuple(cand.get(key)):
            cleaned = item.strip()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
    return tuple(merged)


def _enrich_candidates_with_overlays(
    candidates: Sequence[Mapping[str, Any]],
    active_overlays: Sequence[Mapping[str, Any]],
    effective_task_family: str,
    task_text: str,
    task_tags: Sequence[str],
    *,
    max_overlays: int = MAX_ATTACHED_OVERLAYS,
) -> tuple[list[dict[str, Any]], list[bool]]:
    """Enrich candidates lacking ``overlay_ids`` with top-K domain-matched ACTIVE overlays.

    Filters out stale/obsolete ``gh-*`` overlay IDs, ranks candidates by domain
    specificity, and caps attached overlays at ``max_overlays`` (default 3).
    Returns ``(enriched_candidates, has_matching_active_overlay_flags)``.
    """
    task_tokens = _tokenize(" ".join([task_text, effective_task_family, " ".join(task_tags)]))
    task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}
    cap = max(0, int(max_overlays))

    active_by_id: dict[str, Mapping[str, Any]] = {}
    for ov in active_overlays:
        ov_id = _extract_overlay_id(ov)
        if ov_id:
            active_by_id[ov_id] = ov

    enriched: list[dict[str, Any]] = []
    matched_overlay_flags: list[bool] = []

    for cand in candidates:
        item = dict(cand)
        merged_fams = _merge_candidate_families(item)
        if merged_fams:
            item["task_families"] = list(merged_fams)

        existing_overlay_ids = _as_str_tuple(item.get("overlay_ids"))
        cand_role = normalize_core_role(str(item.get("role", "")))
        has_active_match = False

        if existing_overlay_ids:
            # Check whether any explicitly attached overlay is ACTIVE and domain-matched.
            for ov_id in existing_overlay_ids:
                ov = active_by_id.get(ov_id)
                if ov is not None and _overlay_matches_domain(
                    ov, effective_task_family, task_tokens, task_tags_norm
                ):
                    has_active_match = True
                    break
        elif active_overlays and cap > 0:
            scored_matches: list[tuple[int, str, Mapping[str, Any]]] = []
            seen_ids: set[str] = set()
            for ov in active_overlays:
                ov_id = _extract_overlay_id(ov)
                if not ov_id or ov_id in seen_ids:
                    continue
                if _is_stale_gh_overlay_id(ov_id):
                    continue
                if _extract_overlay_role(ov) != cand_role:
                    continue
                spec_score = _overlay_specificity_score(
                    ov, effective_task_family, task_tokens, task_tags_norm
                )
                if spec_score <= 0:
                    continue
                seen_ids.add(ov_id)
                scored_matches.append((spec_score, ov_id, ov))

            scored_matches.sort(key=lambda entry: (-entry[0], entry[1]))
            top_matches = scored_matches[:cap]

            matched_ids: list[str] = []
            merged_kw: list[str] = list(_as_str_tuple(item.get("keywords")))
            merged_fams_list: list[str] = list(merged_fams)
            merged_bounds: list[str] = list(_as_str_tuple(item.get("non_applicability_bounds")))
            for _score, ov_id, ov in top_matches:
                matched_ids.append(ov_id)
                for fam in _extract_overlay_families(ov):
                    if fam and fam not in merged_fams_list:
                        merged_fams_list.append(fam)
                for kw in _as_str_tuple(ov.get("keywords")):
                    if kw and kw not in merged_kw:
                        merged_kw.append(kw)
                for bnd in _as_str_tuple(ov.get("non_applicability_bounds")):
                    if bnd and bnd not in merged_bounds:
                        merged_bounds.append(bnd)
            if matched_ids:
                item["overlay_ids"] = tuple(matched_ids)
                item["task_families"] = merged_fams_list
                if merged_kw:
                    item["keywords"] = merged_kw
                if merged_bounds:
                    item["non_applicability_bounds"] = merged_bounds
                has_active_match = True

        enriched.append(item)
        matched_overlay_flags.append(has_active_match)

    return enriched, matched_overlay_flags


def _candidate_matches_effective_domain(
    cand: Mapping[str, Any],
    effective_task_family: str,
) -> bool:
    fam_norm = effective_task_family.strip().lower()
    if not fam_norm or fam_norm in _PLACEHOLDER_TASK_FAMILIES:
        return False
    for cf in _merge_candidate_families(cand):
        cf_norm = cf.strip().lower()
        if not cf_norm:
            continue
        if cf_norm == fam_norm or fam_norm in cf_norm or cf_norm in fam_norm:
            return True
    return False


def _resolve_repo_root_and_globs(
    *,
    task_features: Mapping[str, Any] | None,
    store: Any | None,
    repo_root: Path | str | None,
) -> tuple[Path | None, tuple[str, ...]]:
    """Extract effective repo_root and owned_globs for semantic domain inference."""
    owned_globs: tuple[str, ...] = ()
    effective_root: Path | None = None

    if repo_root is not None:
        effective_root = Path(repo_root)
    elif store is not None:
        store_root = getattr(store, "repo_root", None)
        if store_root is not None:
            effective_root = Path(store_root)

    if task_features is not None:
        raw_globs = task_features.get("owned_globs")
        if raw_globs is None:
            raw_globs = task_features.get("globs")
        owned_globs = _as_str_tuple(raw_globs)
        if effective_root is None:
            feat_root = task_features.get("repo_root")
            if isinstance(feat_root, (str, Path)) and str(feat_root).strip():
                effective_root = Path(feat_root)

    return effective_root, owned_globs


def _load_active_overlays(
    *,
    store: Any | None,
    overlays: Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    """Collect active, non-expired overlays from explicit sequence or store."""
    raw_overlays: list[Mapping[str, Any]] = []
    if overlays is not None:
        raw_overlays.extend(ov for ov in overlays if isinstance(ov, Mapping))
    elif store is not None:
        loader = getattr(store, "load_overlays_jsonl", None)
        if callable(loader):
            try:
                loaded = loader()
                if isinstance(loaded, Sequence):
                    raw_overlays.extend(ov for ov in loaded if isinstance(ov, Mapping))
            except Exception:
                pass
    return [ov for ov in raw_overlays if _is_overlay_active(ov)]


def _lookup_scorecard(
    scorecards: Mapping[tuple[str, ...], RoleScorecardV1] | None,
    role: str,
    prompt_sha256: str,
    task_family: str,
) -> RoleScorecardV1 | None:
    if not scorecards:
        return None
    exact = scorecards.get((role, prompt_sha256, task_family))
    if exact is not None:
        return exact
    empty_sha = scorecards.get((role, "", task_family))
    if empty_sha is not None:
        return empty_sha
    best: RoleScorecardV1 | None = None
    for key, sc in scorecards.items():
        if not isinstance(key, tuple) or len(key) < 3:
            continue
        r = key[0]
        fam = key[2]
        sem_fam = key[7] if len(key) >= 8 else ""
        if r == role and (fam == task_family or sem_fam == task_family):
            if best is None or sc.n_attempts > best.n_attempts:
                best = sc
    return best


def _resolve_local_config_path(
    *,
    ops_dir: Path | str | None = None,
    store: Any | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Locate ``.ops/fractalpus.local.json`` relative to ops_dir, store, or repo_root."""
    candidates: list[Path] = []
    if ops_dir is not None:
        candidates.append(Path(ops_dir) / "fractalpus.local.json")
    if store is not None:
        store_dir = getattr(store, "store_dir", None)
        if store_dir is not None:
            candidates.append(Path(store_dir).parent / "fractalpus.local.json")
    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "fractalpus.local.json")
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _resolve_jev_scorer(
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None,
    use_jev: bool | str,
    *,
    config: Mapping[str, Any] | None = None,
    local_config_path: Path | str | None = None,
) -> tuple[Callable[[str, Mapping[str, Any]], float] | None, str, str]:
    """Resolve scorer backend honestly via ``jev_scorer``.

    ``use_jev="auto"`` (default) uses hosted ``jev-1.16.0`` when keyed and
    falls back honestly to local scoring with reason ``"jev_unkeyed"`` when unkeyed.
    Honors ``config.get("jev", {}).get("enabled")`` when explicitly ``False``.
    """
    if jev_scorer is not None:
        return jev_scorer, "custom_callable", ""
    if isinstance(use_jev, str):
        mode = use_jev.strip().lower()
        jev_enabled = mode in {"auto", "true", "1", "yes", "on", "hosted"}
    else:
        jev_enabled = bool(use_jev)
    if jev_enabled and isinstance(config, Mapping):
        jev_cfg = config.get("jev")
        if isinstance(jev_cfg, Mapping) and jev_cfg.get("enabled") is False:
            jev_enabled = False
    if jev_enabled:
        api_key, _key_source = resolve_jev_api_key(local_config_path)
        if api_key:
            return None, "jev_hosted", ""
        return None, "local_fallback", "jev_unkeyed"
    return None, "local_fallback", "jev_disabled_offline_default"


def resolve_squad_chemistry_overlay(
    squad_id: str = "",
    *,
    overlay_ids: Sequence[str] = (),
    role: str = "",
    task_text: str = "",
    hat_ids: Sequence[str] = (),
    specialist_id: str = "",
    owned_globs: Sequence[str] = (),
    ops_dir: Path | str | None = None,
    max_chars: int = 1600,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Resolve and render a firewall-validated squad chemistry overlay (fail-open by default).

    Uses an explicit ``squad_id`` or matches a registered Founder squad from
    ``overlay_ids``. Returns a dict with ``squad_id``, ``overlay_text``,
    ``synthesizer_callsign``, and ``chemistry_dynamic``; returns ``{}`` when no
    squad is provided/matched or on error when ``raise_on_error=False``.
    """
    try:
        from fractalpus.squads.personality_chemistry import (
            FOUNDER_SQUAD_CHEMISTRIES,
            get_squad_chemistry,
            render_chemistry_overlay,
        )
    except Exception:
        if raise_on_error:
            raise
        return {}

    eff_squad = str(squad_id or "").strip()
    if not eff_squad and overlay_ids:
        for ov_id in overlay_ids:
            ov_norm = str(ov_id or "").strip()
            if not ov_norm:
                continue
            if ov_norm in FOUNDER_SQUAD_CHEMISTRIES:
                eff_squad = ov_norm
                break
            for known_id in FOUNDER_SQUAD_CHEMISTRIES:
                if known_id in ov_norm:
                    eff_squad = known_id
                    break
            if eff_squad:
                break
    if not eff_squad:
        return {}

    try:
        chem = get_squad_chemistry(eff_squad)
        overlay_text = render_chemistry_overlay(
            eff_squad,
            max_chars=max_chars,
            hat_ids=hat_ids,
            specialist_id=specialist_id,
            base_role=role or "builder",
            task_text=task_text,
            owned_globs=owned_globs,
            ops_dir=ops_dir,
        )
        if not overlay_text.strip():
            return {}
        return {
            "squad_id": chem.squad_id,
            "overlay_text": overlay_text.strip(),
            "synthesizer_callsign": chem.synthesizer_callsign,
            "chemistry_dynamic": chem.chemistry_dynamic,
        }
    except Exception:
        if raise_on_error:
            raise
        return {}


def select_specialist(
    task_text: str,
    task_family: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None = None,
    task_features: Mapping[str, Any] | None = None,
    task_tags: Sequence[str] = (),
    task_signature: str = "",
    conversation_id: str = "",
    outcome_link_id: str = "",
    level: str = "L3",
    selection_arm: str = "specialist",
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD,
    generalist_role: str = "coordinator",
    generalist_overlay_ids: tuple[str, ...] = (),
    generalist_native_agent_type: str = "self",
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None = None,
    use_jev: bool | str = "auto",
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    prompt_version: str = "1.0",
    delivered_prompt_text: str = "",
    delivered_prompt_sha256: str = "",
    bandit: ContextualSpecializationBandit | None = None,
    model_tier_candidates: Sequence[str] | None = None,
    banned_models: Sequence[str] | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    store: Any | None = None,
    overlays: Sequence[Mapping[str, Any]] | None = None,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    squad_id: str = "",
    max_overlays: int = MAX_ATTACHED_OVERLAYS,
) -> SelectionReceiptV1:
    """Select a specialist role from candidates with zero-leakage and OOS abstention."""
    if task_features is not None:
        validate_dispatch_features(
            task_features,
            context="select_specialist.task_features",
            allow_extra=True,
        )

    # 1. Infer semantic domain when task_family is empty, "general", or numeric.
    effective_task_family = str(task_family or "").strip()
    if _is_weak_or_placeholder_family(effective_task_family):
        eff_root, owned_globs = _resolve_repo_root_and_globs(
            task_features=task_features,
            store=store,
            repo_root=repo_root,
        )
        repo_signals: list[PolyglotStackSignal] = []
        if eff_root is not None:
            try:
                if eff_root.exists() and eff_root.is_dir():
                    repo_signals = probe_repo_stack(eff_root)
            except OSError:
                repo_signals = []
        inferred = infer_task_family(
            effective_task_family,
            task_text=task_text,
            tags=task_tags,
            owned_globs=owned_globs,
            repo_signals=repo_signals,
        )
        effective_task_family = inferred if inferred else normalize_task_family(effective_task_family)
    else:
        effective_task_family = normalize_task_family(effective_task_family)

    # 2. Enrich candidates lacking overlay_ids with top-K domain-matched ACTIVE overlays.
    active_overlays = _load_active_overlays(store=store, overlays=overlays)
    enriched_candidates, matched_overlay_flags = _enrich_candidates_with_overlays(
        candidates,
        active_overlays,
        effective_task_family,
        task_text,
        task_tags,
        max_overlays=max_overlays,
    )

    # 3. Resolve fit scores via custom callable, hosted jev-1.16.0, or local fallback.
    effective_ops_dir: Path | str | None = ops_dir
    if effective_ops_dir is None and store is not None:
        store_dir = getattr(store, "store_dir", None)
        if store_dir is not None:
            effective_ops_dir = Path(store_dir).parent
    local_cfg_path = _resolve_local_config_path(
        ops_dir=effective_ops_dir,
        store=store,
        repo_root=repo_root,
    )
    active_jev, scorer_backend, fallback_reason = _resolve_jev_scorer(
        jev_scorer,
        use_jev,
        config=config,
        local_config_path=local_cfg_path,
    )
    use_jev_hosted = scorer_backend == "jev_hosted"

    jev_call_id: str | None = None
    jev_model: str | None = None
    jev_input_tokens: int | None = None
    jev_latency_ms: float | None = None
    scoring_cost_usd: float | None = None
    cost_provenance: str | None = None
    used_local_fit = False

    fit_scores: list[float] = []
    if active_jev is not None:
        try:
            for cand in enriched_candidates:
                raw_score = active_jev(task_text, cand)
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    raise TypeError(
                        f"jev_scorer must return a finite int/float, got {type(raw_score).__name__}"
                    )
                numeric_score = float(raw_score)
                if not math.isfinite(numeric_score):
                    raise ValueError(
                        f"jev_scorer returned non-finite score: {raw_score!r}"
                    )
                fit_scores.append(_clamp(numeric_score, 0.0, 1.0))
        except Exception as exc:
            scorer_backend = "local_fallback"
            fallback_reason = f"jev_scorer_error:{type(exc).__name__}:{exc}"
            cost_provenance = "deterministic_rule"
            scoring_cost_usd = 0.0
            used_local_fit = True
            fit_scores = [
                _local_fit_score(
                    task_text=task_text,
                    task_family=effective_task_family,
                    task_tags=task_tags,
                    candidate=cand,
                )
                for cand in enriched_candidates
            ]
    elif use_jev_hosted:
        jev_candidates: list[dict[str, Any]] = []
        cand_keys: list[str] = []
        for idx, cand in enumerate(enriched_candidates):
            role_label = str(cand.get("role", "candidate")).strip() or "candidate"
            ckey = f"{idx}:{role_label}"
            cand_keys.append(ckey)
            jev_item = dict(cand)
            jev_item["candidate_key"] = ckey
            jev_candidates.append(jev_item)

        effective_ops_dir: Path | str | None = ops_dir
        if effective_ops_dir is None and store is not None:
            store_dir = getattr(store, "store_dir", None)
            if store_dir is not None:
                effective_ops_dir = Path(store_dir).parent

        jev_result: JevCandidateScoreResult = score_candidates_with_hosted_jev(
            effective_task_family,
            task_text,
            jev_candidates,
            ops_dir=effective_ops_dir,
            local_config_path=local_cfg_path,
        )
        if jev_result.backend == "jev_hosted" and jev_result.scores:
            scorer_backend = "jev_hosted"
            fallback_reason = ""
            jev_call_id = jev_result.call_id
            jev_model = jev_result.answered_model
            jev_input_tokens = jev_result.input_tokens
            jev_latency_ms = jev_result.latency_ms
            scoring_cost_usd = jev_result.cost_usd
            cost_provenance = jev_result.cost_provenance
            for ckey, cand in zip(cand_keys, enriched_candidates):
                if ckey in jev_result.scores:
                    fit_scores.append(_clamp(jev_result.scores[ckey], 0.0, 1.0))
                else:
                    fit_scores.append(
                        _local_fit_score(
                            task_text=task_text,
                            task_family=effective_task_family,
                            task_tags=task_tags,
                            candidate=cand,
                        )
                    )
        else:
            scorer_backend = "local_fallback"
            fallback_reason = jev_result.fallback_reason or fallback_reason or "jev_unavailable"
            jev_call_id = jev_result.call_id
            jev_model = None
            jev_input_tokens = None
            jev_latency_ms = jev_result.latency_ms
            scoring_cost_usd = 0.0
            cost_provenance = "deterministic_rule"
            used_local_fit = True
            fit_scores = [
                _local_fit_score(
                    task_text=task_text,
                    task_family=effective_task_family,
                    task_tags=task_tags,
                    candidate=cand,
                )
                for cand in enriched_candidates
            ]
    else:
        used_local_fit = True
        fit_scores = [
            _local_fit_score(
                task_text=task_text,
                task_family=effective_task_family,
                task_tags=task_tags,
                candidate=cand,
            )
            for cand in enriched_candidates
        ]

    # 4. Prevent cold-start abstention on strongly domain-matched or ACTIVE-overlay candidates
    # when scoring locally (never override explicit custom or hosted Jev scores).
    if used_local_fit:
        adjusted_fits: list[float] = []
        for cand, fit_score, has_active_overlay in zip(
            enriched_candidates, fit_scores, matched_overlay_flags
        ):
            adjusted = fit_score
            if has_active_overlay:
                adjusted = max(adjusted, 0.70)
            elif _candidate_matches_effective_domain(cand, effective_task_family):
                adjusted = max(adjusted, 0.62)
            adjusted_fits.append(_clamp(adjusted, 0.0, 1.0))
        fit_scores = adjusted_fits

    combined_task_lower = " ".join(
        [task_text, effective_task_family, " ".join(task_tags)]
    ).lower()
    task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}

    evaluated: list[SelectionCandidateV1] = []
    native_agent_types: dict[tuple[str, tuple[str, ...]], str] = {}
    any_boundary_violation = False

    for cand, fit_score in zip(enriched_candidates, fit_scores):
        role = str(cand.get("role", ""))
        overlay_ids = _as_str_tuple(cand.get("overlay_ids"))
        prompt_sha = str(cand.get("prompt_sha256", ""))
        native_agent_types[(role, overlay_ids)] = str(cand.get("native_agent_type", "self") or "self")

        eligible = True
        reject_reason = ""

        # 1. Stale / superseded check
        status = str(cand.get("status", "active") or "active").strip().lower()
        if status in _STALE_STATUSES:
            eligible = False
            reject_reason = f"stale_overlay_status:{status}"

        # 2. Non-applicability bounds check
        if eligible:
            bounds = _as_str_tuple(cand.get("non_applicability_bounds"))
            for bound in bounds:
                bound_norm = bound.strip().lower()
                if not bound_norm:
                    continue
                if bound_norm in combined_task_lower or bound_norm in task_tags_norm:
                    eligible = False
                    reject_reason = f"non_applicability_violation:{bound}"
                    any_boundary_violation = True
                    break

        # 3. Optional banned-model check when new policy kwargs or candidate model fields are used
        enforce_policy = (
            bandit is not None
            or model_tier_candidates is not None
            or banned_models is not None
            or config is not None
        )
        best_tier_combo: RankedSpecializationComboV1 | None = None
        if eligible and enforce_policy:
            cand_model = str(cand.get("resolved_model") or cand.get("model") or "").strip()
            cand_tier = str(cand.get("model_tier") or "").strip()
            if cand_model:
                is_bad, bad_reason = is_model_or_tier_banned(
                    cand_model,
                    banned_models,
                    is_child=is_child,
                    config=config,
                )
                if is_bad:
                    eligible = False
                    reject_reason = bad_reason
            elif cand_tier:
                is_bad, bad_reason = is_model_or_tier_banned(
                    cand_tier,
                    banned_models,
                    is_child=is_child,
                    config=config,
                )
                if is_bad:
                    eligible = False
                    reject_reason = bad_reason

            if eligible and model_tier_candidates is not None:
                tiers_to_try = [str(t).strip() for t in model_tier_candidates if str(t).strip()]
                allowed_tiers = []
                last_tier_reason = ""
                for tier_name in tiers_to_try:
                    t_bad, t_reason = is_model_or_tier_banned(
                        tier_name,
                        banned_models,
                        is_child=is_child,
                        config=config,
                    )
                    if t_bad:
                        last_tier_reason = t_reason
                    else:
                        allowed_tiers.append(tier_name)
                if not tiers_to_try or not allowed_tiers:
                    eligible = False
                    reject_reason = last_tier_reason or "all_model_tiers_banned"
                elif bandit is not None:
                    scored_tiers = [
                        bandit.score_combo(
                            role=role,
                            overlay_ids=overlay_ids,
                            model_tier=tier_name,
                            task_family=effective_task_family or "*",
                            fit_score=fit_score,
                            is_child=is_child,
                            banned_models=banned_models,
                            config=config,
                        )
                        for tier_name in allowed_tiers
                    ]
                    eligible_tiers = [st for st in scored_tiers if st.eligible]
                    if eligible_tiers:
                        eligible_tiers.sort(
                            key=lambda st: (
                                -st.score,
                                -st.posterior_mean,
                                st.epistemic_uncertainty,
                                st.expected_cost_usd,
                                st.model_tier,
                            )
                        )
                        best_tier_combo = eligible_tiers[0]
                    else:
                        eligible = False
                        reject_reason = scored_tiers[0].reject_reason or "all_model_tiers_banned"
            elif eligible and bandit is not None:
                best_tier_combo = bandit.score_combo(
                    role=role,
                    overlay_ids=overlay_ids,
                    model_tier=cand_tier or "worker",
                    task_family=effective_task_family or "*",
                    fit_score=fit_score,
                    resolved_model=cand_model,
                    is_child=is_child,
                    banned_models=banned_models,
                    config=config,
                )
                if not best_tier_combo.eligible:
                    eligible = False
                    reject_reason = best_tier_combo.reject_reason

        # 4. Prior outcome, DyLAN importance, uncertainty, combined score
        sc = _lookup_scorecard(scorecards, role, prompt_sha, effective_task_family)
        if sc is not None:
            prior_outcome = (sc.n_verified + 1.0) / (sc.n_attempts + 2.0)
            dylan_imp = compute_dylan_importance(sc, baseline_pass_rate, baseline_cost_usd)
            uncertainty = _clamp(sc.epistemic_uncertainty, 0.0, 1.0)
        else:
            prior_outcome = _clamp(_as_float(cand.get("base_prior"), 0.5), 0.0, 1.0)
            dylan_imp = 0.0
            uncertainty = 1.0

        if best_tier_combo is not None and eligible:
            prior_outcome = _clamp(0.50 * prior_outcome + 0.50 * best_tier_combo.posterior_mean, 0.0, 1.0)
            uncertainty = min(uncertainty, best_tier_combo.epistemic_uncertainty)
            legacy_combined = _clamp(
                0.50 * fit_score + 0.35 * prior_outcome + 0.15 * _scale_dylan_to_unit(dylan_imp),
                0.0,
                1.0,
            )
            combined = _clamp(0.50 * legacy_combined + 0.50 * best_tier_combo.score, 0.0, 1.0)
        else:
            combined = _clamp(
                0.50 * fit_score + 0.35 * prior_outcome + 0.15 * _scale_dylan_to_unit(dylan_imp),
                0.0,
                1.0,
            )

        evaluated.append(
            SelectionCandidateV1(
                role=role,
                overlay_ids=overlay_ids,
                fit_score=round(fit_score, 6),
                prior_outcome_score=round(prior_outcome, 6),
                dylan_importance=round(dylan_imp, 6),
                uncertainty=round(uncertainty, 6),
                combined_score=round(combined, 6),
                eligible=eligible,
                reject_reason=reject_reason,
            )
        )

    eligible_candidates = [c for c in evaluated if c.eligible]
    eligible_candidates.sort(
        key=lambda c: (
            -c.combined_score,
            -c.fit_score,
            -c.prior_outcome_score,
            c.uncertainty,
            c.role,
        )
    )

    boundary_check_passed = True
    if not eligible_candidates:
        chosen_role = generalist_role
        chosen_overlay_ids = tuple(generalist_overlay_ids)
        chosen_native = generalist_native_agent_type
        abstained = True
        confidence = 0.0
        reasons = [c.reject_reason for c in evaluated if c.reject_reason]
        abstention_reason = (
            f"all_candidates_ineligible:{';'.join(reasons[:3])}"
            if reasons
            else "all_candidates_ineligible:no_candidates"
        )
        if any_boundary_violation:
            boundary_check_passed = False
        rationale = f"Abstained to {generalist_role}: {abstention_reason}"
    else:
        top = eligible_candidates[0]
        confidence = round(top.combined_score, 4)
        if top.combined_score < abstain_threshold:
            chosen_role = generalist_role
            chosen_overlay_ids = tuple(generalist_overlay_ids)
            chosen_native = generalist_native_agent_type
            abstained = True
            abstention_reason = (
                f"below_abstain_threshold:{top.combined_score:.4f}<{abstain_threshold:.4f}"
            )
            rationale = (
                f"Abstained to {generalist_role}: best eligible {top.role} "
                f"scored {top.combined_score:.4f} < {abstain_threshold:.4f} "
                f"(backend={scorer_backend})."
            )
        else:
            chosen_role = top.role
            chosen_overlay_ids = top.overlay_ids
            chosen_native = native_agent_types.get((top.role, top.overlay_ids), "self")
            abstained = False
            abstention_reason = ""
            rationale = (
                f"Selected {top.role} (score={top.combined_score:.4f}, "
                f"fit={top.fit_score:.3f}, prior={top.prior_outcome_score:.3f}, "
                f"dylan={top.dylan_importance:.3f}, backend={scorer_backend})."
            )

    eff_squad_id = str(squad_id or "").strip()
    if not eff_squad_id and isinstance(task_features, Mapping):
        eff_squad_id = str(task_features.get("squad_id") or "").strip()
    if eff_squad_id or chosen_overlay_ids:
        chem_info = resolve_squad_chemistry_overlay(
            eff_squad_id,
            overlay_ids=chosen_overlay_ids,
            role=chosen_role,
            task_text=task_text,
            ops_dir=ops_dir,
        )
        if chem_info.get("overlay_text"):
            rationale = (
                f"{rationale} "
                f"[chemistry={chem_info['squad_id']}:{chem_info['synthesizer_callsign']}]"
            )

    final_prompt_sha = delivered_prompt_sha256 or (
        _sha256_text(delivered_prompt_text) if delivered_prompt_text else ""
    )
    final_receipt_id = f"sel-{uuid.uuid4().hex[:16]}"
    final_link_id = outcome_link_id or f"lnk-{uuid.uuid4().hex[:16]}"

    return SelectionReceiptV1(
        schema_version="1.0",
        receipt_id=final_receipt_id,
        outcome_link_id=final_link_id,
        conversation_id=conversation_id,
        task_signature=task_signature,
        task_family=effective_task_family,
        selection_arm=selection_arm,
        level=level,
        candidates=tuple(evaluated),
        chosen_role=chosen_role,
        chosen_overlay_ids=chosen_overlay_ids,
        native_agent_type=chosen_native,
        confidence=confidence,
        abstain_threshold=float(abstain_threshold),
        abstained_to_generalist=abstained,
        abstention_reason=abstention_reason,
        rationale=_clamp_rationale(rationale),
        scorer_backend=scorer_backend,
        fallback_reason=fallback_reason,
        prompt_version=prompt_version,
        delivered_prompt_sha256=final_prompt_sha,
        boundary_check_passed=boundary_check_passed,
        created_utc=_utc_now_iso(),
        jev_call_id=jev_call_id,
        jev_model=jev_model,
        jev_input_tokens=jev_input_tokens,
        jev_latency_ms=jev_latency_ms,
        scoring_cost_usd=scoring_cost_usd,
        cost_provenance=cost_provenance,
    )
