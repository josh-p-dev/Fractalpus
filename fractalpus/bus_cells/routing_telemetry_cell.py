"""RSI enrichment, routing telemetry, and specialization recording cell."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
import json
import pathlib
from typing import Any
import uuid

from ._shared import (
    RoleOutcomeEventV1 as _FALLBACK_ROLE_OUTCOME_EVENT_V1,
    RoutingDecisionReceiptV1 as _FALLBACK_ROUTING_DECISION_RECEIPT_V1,
    SelectionReceiptV1 as _FALLBACK_SELECTION_RECEIPT_V1,
    SpecializationStore as _FALLBACK_SPECIALIZATION_STORE,
    TierOutcomeLedgerEntryV1 as _FALLBACK_TIER_OUTCOME_LEDGER_ENTRY_V1,
    _ob_attr,
    _rsi_enrich_launch_brief as _FALLBACK_RSI_ENRICH_LAUNCH_BRIEF,
    emit_routing_decision_receipt as _FALLBACK_EMIT_ROUTING_DECISION_RECEIPT,
    emit_tier_outcome_entry as _FALLBACK_EMIT_TIER_OUTCOME_ENTRY,
    record_degraded_organ,
    select_specialist as _FALLBACK_SELECT_SPECIALIST,
)
from .overlay_attribution_auditor import (
    AttributionCoverageReport,
    OverlayLaunchRecord,
    audit_overlay_attribution_coverage,
)

try:
    from fractalpus.economics.cage_cal import (
        CommunicationEdge as _CageCommunicationEdge,
        VoterRecord as _CageVoterRecord,
        debias_communication_graph as _debias_communication_graph,
        evaluate_apsm_round as _evaluate_apsm_round,
    )
except Exception as _exc:
    record_degraded_organ("cage_cal", _exc, context="routing_telemetry_cell.import", emit_stderr=False)
    _CageCommunicationEdge = None  # type: ignore[assignment]
    _CageVoterRecord = None  # type: ignore[assignment]
    _debias_communication_graph = None  # type: ignore[assignment]
    _evaluate_apsm_round = None  # type: ignore[assignment]


def _norm_role(role: str) -> str:
    fn = _ob_attr("normalize_composable_role")
    if callable(fn):
        return fn(role)
    return str(role or "").strip().lower()


def _enrich_brief_with_rsi(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    slot: str,
    level: str,
    role: str,
    owned_globs: list[str] | tuple[str, ...],
    tags: list[str] | tuple[str, ...],
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Fail-open Trigger A enrichment via fractalpus.rsi.consult.enrich_launch_brief (<= 900c)."""
    enrich_fn = _ob_attr("_rsi_enrich_launch_brief", _FALLBACK_RSI_ENRICH_LAUNCH_BRIEF)
    if enrich_fn is None:
        return brief_text
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    if not target_ops.exists():
        return brief_text
    try:
        return enrich_fn(
            repo_root=repo_root,
            ops_dir=target_ops,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
    except Exception as exc:
        record_degraded_organ("rsi_consult", exc, context=f"_enrich_brief_with_rsi:{slot}", ops_dir=target_ops)
        return brief_text


def _load_live_routing_config(ops_dir: pathlib.Path | None) -> dict[str, Any]:
    """Load merged live routing config from repo root and ops_dir/fractalpus.json (fail-open)."""
    merged: dict[str, Any] = {}
    if ops_dir is None:
        return merged
    repo_root = ops_dir.parent
    candidates = [
        repo_root / "fractalpus.config.json",
        ops_dir / "fractalpus.json",
    ]
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            for key, val in raw.items():
                if isinstance(val, dict) and isinstance(merged.get(key), dict):
                    sub = dict(merged[key])
                    sub.update(val)
                    merged[key] = sub
                else:
                    merged[key] = val
    return merged


def _resolve_live_policy_mode(
    explicit_policy_mode: str | None,
    dispatch_policy: Mapping[str, Any] | None,
    cfg: Mapping[str, Any],
) -> str:
    if explicit_policy_mode is not None and str(explicit_policy_mode).strip():
        return str(explicit_policy_mode).strip().lower()
    if isinstance(dispatch_policy, Mapping):
        dp_mode = str(dispatch_policy.get("policy_mode") or "").strip().lower()
        if dp_mode:
            return dp_mode
    for section_key in ("routing", "adaptive_routing", "auto_transmission"):
        sec = cfg.get(section_key)
        if isinstance(sec, Mapping):
            mode_val = str(sec.get("policy_mode") or sec.get("mode") or "").strip().lower()
            if mode_val:
                return mode_val
    for section_key in ("adaptive_routing", "auto_transmission", "routing"):
        sec = cfg.get(section_key)
        if isinstance(sec, Mapping) and "enabled" in sec:
            return "active" if bool(sec.get("enabled")) else "shadow"
    return "active"


def _resolve_live_peer_sniper_enabled(
    explicit_enabled: bool | None,
    dispatch_policy: Mapping[str, Any] | None,
    cfg: Mapping[str, Any],
) -> bool:
    if explicit_enabled is not None:
        return bool(explicit_enabled)
    if isinstance(dispatch_policy, Mapping) and "peer_sniper_enabled" in dispatch_policy:
        return bool(dispatch_policy.get("peer_sniper_enabled"))
    models_sec = cfg.get("models")
    if isinstance(models_sec, Mapping) and "peer_sniper_enabled" in models_sec:
        return bool(models_sec.get("peer_sniper_enabled"))
    ps_sec = cfg.get("peer_sniper")
    if isinstance(ps_sec, Mapping) and "enabled" in ps_sec:
        return bool(ps_sec.get("enabled"))
    routing_sec = cfg.get("routing")
    if isinstance(routing_sec, Mapping) and "peer_sniper_enabled" in routing_sec:
        return bool(routing_sec.get("peer_sniper_enabled"))
    return False


def _resolve_explicit_receipt_overlay_id(
    *,
    overlay_id: str,
    dispatch_policy: Mapping[str, Any] | None,
    role: str,
) -> str:
    """Resolve non-empty overlay_id from explicit inputs only (never invent a fake ID)."""
    def _clean(val: Any) -> str:
        return val.strip() if isinstance(val, str) else ""

    dp_bind: dict[str, Any] | None = None
    dp_sr: dict[str, Any] | None = None
    dp_direct = ""
    if isinstance(dispatch_policy, Mapping):
        raw_bind = dispatch_policy.get("pre_dispatch_binding")
        if isinstance(raw_bind, Mapping):
            dp_bind = dict(raw_bind)
        raw_sr = dispatch_policy.get("selection_receipt")
        if isinstance(raw_sr, Mapping):
            dp_sr = dict(raw_sr)
        dp_direct = _clean(dispatch_policy.get("overlay_id"))

    bind_arm = dp_bind.get("routing_arm") if isinstance(dp_bind, dict) else None
    bind_arm_oid = _clean(bind_arm.get("overlay_id")) if isinstance(bind_arm, Mapping) else ""
    explicit_oid = (
        _clean(overlay_id)
        or (_clean(dp_bind.get("overlay_id")) if isinstance(dp_bind, dict) else "")
        or bind_arm_oid
        or (_clean(dp_sr.get("overlay_id")) if isinstance(dp_sr, dict) else "")
        or dp_direct
        or (_clean(dp_bind.get("role_id")) if isinstance(dp_bind, dict) else "")
    )
    if not explicit_oid:
        return ""
    sr_copy = dict(dp_sr) if isinstance(dp_sr, dict) else {}
    if _clean(overlay_id):
        sr_copy["overlay_id"] = _clean(overlay_id)
    elif dp_direct and not _clean(sr_copy.get("overlay_id")):
        sr_copy["overlay_id"] = dp_direct
    try:
        from fractalpus.bus.launch_cells.context_binding import propagate_overlay_id

        return propagate_overlay_id(
            pre_dispatch_binding=dp_bind,
            selection_receipt=sr_copy,
            role=role,
        )
    except Exception:
        return explicit_oid


def _emit_launch_routing_receipt(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    slot: str = "",
    level: str = "",
    role: str = "",
    model: str = "",
    active_gear: str | None = None,
    tags: list[str] | tuple[str, ...] = (),
    policy_mode: str | None = None,
    policy_version: str = "v3.0.0",
    reason_codes: list[str] | None = None,
    jev_signals: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    dispatch_policy: Mapping[str, Any] | None = None,
    peer_sniper_enabled: bool | None = None,
    overlay_id: str = "",
) -> dict[str, Any] | None:
    """Fail-open emit RoutingDecisionReceiptV1 to <ops_dir>/routing_ledger.jsonl."""
    receipt_cls = _ob_attr("RoutingDecisionReceiptV1", _FALLBACK_ROUTING_DECISION_RECEIPT_V1)
    emit_fn = _ob_attr("emit_routing_decision_receipt", _FALLBACK_EMIT_ROUTING_DECISION_RECEIPT)
    if receipt_cls is None or emit_fn is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        live_cfg = _load_live_routing_config(ops_dir)
        eff_policy_mode = _resolve_live_policy_mode(policy_mode, dispatch_policy, live_cfg)
        eff_peer_sniper = _resolve_live_peer_sniper_enabled(
            peer_sniper_enabled, dispatch_policy, live_cfg
        )
        eff_overlay_id = _resolve_explicit_receipt_overlay_id(
            overlay_id=overlay_id,
            dispatch_policy=dispatch_policy,
            role=role,
        )
        eff_jev_signals = dict(jev_signals or {})
        eff_gear = ""
        if isinstance(dispatch_policy, Mapping):
            tb = dispatch_policy.get("thompson_bandit")
            if isinstance(tb, Mapping):
                eff_jev_signals["thompson_bandit"] = dict(tb)
                if tb.get("selected_gear"):
                    eff_gear = str(tb["selected_gear"]).strip().lower()
            if not eff_gear:
                for gkey in ("active_gear", "selected_gear", "gear"):
                    if dispatch_policy.get(gkey):
                        eff_gear = str(dispatch_policy[gkey]).strip().lower()
                        break
            pb = dispatch_policy.get("pareto_bandit")
            if isinstance(pb, Mapping):
                eff_jev_signals["pareto_bandit"] = dict(pb)
        if not eff_gear and active_gear is not None and str(active_gear).strip():
            eff_gear = str(active_gear).strip().lower()
        if not eff_gear:
            eff_gear = "unknown"
        input_features: dict[str, Any] = {
            "slot": str(slot or ""),
            "level": str(level or ""),
            "role": str(role or ""),
            "tags": [str(t) for t in tags if str(t).strip()],
        }
        selected: dict[str, Any] = {
            "model": str(model or ""),
            "level": str(level or ""),
            "role": str(role or ""),
            "external_peer_sniper": bool(eff_peer_sniper),
        }
        if eff_overlay_id:
            input_features["overlay_id"] = eff_overlay_id
            selected["overlay_id"] = eff_overlay_id
        receipt = receipt_cls(
            schema_version="1.0",
            receipt_id=f"rdr-{uuid.uuid4().hex[:16]}",
            policy_version=policy_version,
            policy_mode=eff_policy_mode,
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            input_features=input_features,
            active_gear=eff_gear,
            jev_signals=eff_jev_signals,
            candidates=list(candidates or []),
            selected=selected,
            reason_codes=list(reason_codes or ["route_model_for_role"]),
            peer_sniper_enabled=bool(eff_peer_sniper),
        )
        ledger_path = ops_dir / "routing_ledger.jsonl"
        return emit_fn(ledger_path, receipt)
    except Exception as exc:
        record_degraded_organ("routing_ledger", exc, context=f"_emit_launch_routing_receipt:{slot}", ops_dir=ops_dir)
        return None


def record_cage_cal_quorum_telemetry(
    *,
    ops_dir: pathlib.Path | None,
    voters: Sequence[Any],
    edges: Sequence[Any] = (),
    outcome_choice: str | None = None,
    audit_propensity: float = 1.0,
    conversation_id: str = "",
    slot: str = "",
    use_jev: bool = False,
) -> dict[str, Any] | None:
    """Fail-open CAGE-Cal quorum debiasing + APSM audit telemetry persisted to .ops/routing/cage_cal_ledger.jsonl."""
    if _debias_communication_graph is None or _CageVoterRecord is None:
        return None
    if not voters:
        return None
    try:
        voter_records: list[Any] = []
        for raw_v in voters:
            if isinstance(raw_v, _CageVoterRecord):
                voter_records.append(raw_v)
            elif isinstance(raw_v, Mapping):
                voter_records.append(
                    _CageVoterRecord(
                        voter_id=str(raw_v["voter_id"]),
                        pre_vote=str(raw_v["pre_vote"]),
                        pre_confidence=float(raw_v.get("pre_confidence", 0.5)),
                        post_vote=str(raw_v.get("post_vote", raw_v["pre_vote"])),
                        post_confidence=float(raw_v.get("post_confidence", raw_v.get("pre_confidence", 0.5))),
                        model_family=str(raw_v.get("model_family", "default")),
                        rationale=str(raw_v.get("rationale", "")),
                        evidence_refs=tuple(str(r) for r in (raw_v.get("evidence_refs") or ())),
                    )
                )
        if not voter_records:
            return None

        edge_records: list[Any] = []
        if _CageCommunicationEdge is not None:
            for raw_e in edges or ():
                if isinstance(raw_e, _CageCommunicationEdge):
                    edge_records.append(raw_e)
                elif isinstance(raw_e, Mapping):
                    edge_records.append(
                        _CageCommunicationEdge(
                            speaker=str(raw_e["speaker"]),
                            listener=str(raw_e["listener"]),
                            influence_weight=float(raw_e.get("influence_weight", 1.0)),
                            evidence_refs=tuple(str(r) for r in (raw_e.get("evidence_refs") or ())),
                            message=str(raw_e.get("message", "")),
                        )
                    )

        debiased = _debias_communication_graph(voter_records, edge_records, use_jev=use_jev)
        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conversation_id": str(conversation_id or ""),
            "slot": str(slot or ""),
            "voter_count": len(voter_records),
            "edge_count": len(edge_records),
            "raw_post_winner": debiased.raw_post_winner,
            "debiased_winner": debiased.debiased_winner,
            "sycophancy_alert": bool(debiased.sycophancy_alert),
            "flip_cascade_ratio": round(float(debiased.flip_cascade_ratio), 6),
            "effective_independent_voters": round(float(debiased.effective_independent_voters), 6),
            "sycophantic_voters": list(debiased.sycophantic_voters),
            "evidence_backed_flips": list(debiased.evidence_backed_flips),
            "calibrated_probabilities": {
                str(k): round(float(v), 6) for k, v in debiased.calibrated_probabilities.items()
            },
            "jev_rationale_used": bool(debiased.jev_rationale_used),
            "jev_cost_usd": float(debiased.jev_cost_usd),
        }

        if outcome_choice and _evaluate_apsm_round is not None:
            apsm = _evaluate_apsm_round(
                voter_records,
                str(outcome_choice),
                audit_propensity=float(audit_propensity),
                weights=debiased.voter_weights,
            )
            receipt["apsm"] = {
                "audited_outcome": apsm.audited_outcome,
                "collective_utility": float(apsm.collective_utility),
                "ipw_brier": round(float(apsm.ipw_brier.ipw_brier), 6),
                "hajek_ipw_brier": round(float(apsm.ipw_brier.hajek_ipw_brier), 6),
                "audited_count": int(apsm.ipw_brier.audited_count),
                "pivot_scores": {
                    vid: {
                        "marginal_utility": float(ps.marginal_utility),
                        "clarke_payment": float(ps.clarke_payment),
                        "brier_loss": float(ps.brier_loss),
                        "was_pivotal": bool(ps.was_pivotal),
                    }
                    for vid, ps in apsm.pivot_scores.items()
                },
            }

        if ops_dir is not None and pathlib.Path(ops_dir).is_dir():
            routing_dir = pathlib.Path(ops_dir) / "routing"
            routing_dir.mkdir(parents=True, exist_ok=True)
            ledger_path = routing_dir / "cage_cal_ledger.jsonl"
            line = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n"
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return receipt
    except Exception as exc:
        record_degraded_organ(
            "cage_cal",
            exc,
            context=f"record_cage_cal_quorum_telemetry:{slot or conversation_id}",
            ops_dir=ops_dir,
        )
        return None


class _ExtendedTierOutcomeEntry:
    """Schema-preserving proxy extending TierOutcomeLedgerEntryV1.to_dict() with Rev-57 audit fields."""

    __slots__ = ("_base", "_extra")

    def __init__(self, base: Any, extra: dict[str, Any]) -> None:
        self._base = base
        self._extra = dict(extra)

    def to_dict(self) -> dict[str, Any]:
        base_dict = self._base.to_dict() if hasattr(self._base, "to_dict") else {}
        out = dict(base_dict)
        out.update(self._extra)
        return out

    def __getattr__(self, name: str) -> Any:
        if name in self._extra:
            return self._extra[name]
        return getattr(self._base, name)


def _emit_retire_tier_outcome(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    receipt_id: str = "",
    model: str = "",
    level: str = "",
    role: str = "",
    active_gear: str = "unknown",
    passed: bool | None = None,
    actual_usd: float = 0.0,
    wall_seconds: float = 0.0,
    context_vector: tuple[float, ...] = (),
    first_pass_ci: bool | None = None,
    merged: bool | None = None,
    rolled_back: bool | None = None,
    pr_number: int | None = None,
    commit_sha: str = "",
    candidate_sha: str = "",
    verifier_verdict: str = "",
    independent_verifier_passed: bool | None = None,
    outcome_verified: bool = False,
    retirement_only: bool | None = None,
    wave_id: str = "",
    reward_scalar: float | None = None,
    verified_non_pr_outcome: bool = False,
    complexity_bucket: str = "",
    repo_stack: str = "",
) -> dict[str, Any] | None:
    """Return the persisted tier/audit row on success, or None for fail-open recovery."""
    entry_cls = _ob_attr("TierOutcomeLedgerEntryV1", _FALLBACK_TIER_OUTCOME_LEDGER_ENTRY_V1)
    emit_fn = _ob_attr("emit_tier_outcome_entry", _FALLBACK_EMIT_TIER_OUTCOME_ENTRY)
    if entry_cls is None or emit_fn is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        usd_val = float(actual_usd) if actual_usd is not None else 0.0
        eff_gear = str(active_gear or "").strip().lower() or "unknown"
        eff_sha = str(candidate_sha or commit_sha or "").strip()
        eff_pr = pr_number if (isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0) else None
        eff_rolled_back = bool(rolled_back) if rolled_back is not None else (not bool(passed) if passed is not None else False)
        eff_verdict = str(verifier_verdict or "").strip().upper()

        if not outcome_verified:
            eff_retirement_only = True if retirement_only is None else bool(retirement_only)
            audit_record = {
                "schema_version": "1.0",
                "entry_id": f"ret-{uuid.uuid4().hex[:16]}",
                "recorded_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "receipt_id": str(receipt_id or ""),
                "conversation_id": str(conversation_id or ""),
                "budget_reservation_id": str(budget_reservation_id or ""),
                "pr_number": eff_pr,
                "commit_sha": eff_sha,
                "candidate_sha": eff_sha,
                "active_gear": eff_gear,
                "model": str(model or ""),
                "level": str(level or ""),
                "role": str(role or ""),
                "complexity_bucket": str(complexity_bucket or ""),
                "repo_stack": str(repo_stack or ""),
                "wall_seconds": float(wall_seconds or 0.0),
                "actual_usd": usd_val,
                "outcome_verified": False,
                "retirement_only": eff_retirement_only,
                "wave_id": str(wave_id or ""),
                "verifier_verdict": eff_verdict,
                "reward_scalar": 0.0,
                "verified_non_pr_outcome": False,
            }
            audit_path = ops_dir / "retirement_audit.jsonl"
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            with audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(audit_record, sort_keys=True) + "\n")
            return audit_record

        eff_first_pass_ci = bool(first_pass_ci is True)
        eff_merged = bool(merged is True)
        eff_independent_verifier = bool(independent_verifier_passed is True)
        if reward_scalar is not None:
            eff_reward = float(reward_scalar)
        else:
            non_pr_ok = (
                bool(verified_non_pr_outcome)
                and first_pass_ci is not False
                and eff_verdict != "FAIL"
                and independent_verifier_passed is not False
            )
            eff_reward = 1.0 if ((not eff_rolled_back) and (eff_merged or non_pr_ok)) else 0.0
        eff_cost_per_merged = usd_val if eff_merged else 0.0
        eff_retirement_only = False if retirement_only is None else bool(retirement_only)

        entry = entry_cls(
            schema_version="1.0",
            entry_id=f"toe-{uuid.uuid4().hex[:16]}",
            receipt_id=str(receipt_id or ""),
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            pr_number=eff_pr,
            commit_sha=eff_sha,
            active_gear=eff_gear,
            model=str(model or ""),
            level=str(level or ""),
            role=str(role or ""),
            first_pass_ci=eff_first_pass_ci,
            merged=eff_merged,
            rolled_back=eff_rolled_back,
            wall_seconds=float(wall_seconds or 0.0),
            actual_usd=usd_val,
            cost_per_merged_pr_usd=eff_cost_per_merged,
            context_vector=tuple(float(v) for v in context_vector),
            reward_scalar=eff_reward,
        )
        extra_fields = {
            "outcome_verified": True,
            "wave_id": str(wave_id or ""),
            "candidate_sha": eff_sha,
            "verifier_verdict": eff_verdict,
            "independent_verifier_passed": eff_independent_verifier,
            "retirement_only": eff_retirement_only,
            "verified_non_pr_outcome": bool(verified_non_pr_outcome),
            "complexity_bucket": str(complexity_bucket or ""),
            "repo_stack": str(repo_stack or ""),
        }
        wrapped_entry: Any = (
            _ExtendedTierOutcomeEntry(entry, extra_fields)
            if hasattr(entry, "to_dict")
            else entry
        )
        outcomes_path = ops_dir / "tier_outcomes.jsonl"
        written = emit_fn(outcomes_path, wrapped_entry)
        return written if isinstance(written, dict) else None
    except Exception as exc:
        record_degraded_organ("tier_outcomes", exc, context=f"_emit_retire_tier_outcome:{conversation_id}", ops_dir=ops_dir)
        return None


def _discover_allowed_roles(repo_root: pathlib.Path | None = None) -> tuple[str, ...]:
    """Derive allowed roles dynamically from ``pcp/roles/*.md`` (zero hardcoded allowlists)."""
    search_roots: list[pathlib.Path] = []
    if repo_root is not None:
        search_roots.append(pathlib.Path(repo_root))
    search_roots.append(pathlib.Path(__file__).resolve().parents[2])
    roles: set[str] = set()
    for root in search_roots:
        roles_dir = root / "pcp" / "roles"
        if not roles_dir.is_dir():
            continue
        for md_path in sorted(roles_dir.glob("*.md")):
            stem = md_path.stem.strip().lower()
            if stem and stem.replace("_", "").isalnum():
                roles.add(stem)
        if roles:
            break
    return tuple(sorted(roles))


def _record_launch_specialization(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    task_text: str,
    task_family: str,
    level: str,
    role: str,
    tags: list[str] | tuple[str, ...] = (),
    delivered_prompt_sha256: str = "",
    use_jev: bool | str = "auto",
    owned_globs: list[str] | tuple[str, ...] = (),
    repo_root: pathlib.Path | str | None = None,
    hat_ids: list[str] | tuple[str, ...] = (),
    squad_id: str = "",
    specialist_id: str = "",
) -> dict[str, Any]:
    """Fail-open specialization selection + overlay + WHY/HOW memory projection on launch."""
    select_fn = _ob_attr("select_specialist", _FALLBACK_SELECT_SPECIALIST)
    store_cls = _ob_attr("SpecializationStore", _FALLBACK_SPECIALIZATION_STORE)
    receipt_cls = _ob_attr("SelectionReceiptV1", _FALLBACK_SELECTION_RECEIPT_V1)
    if select_fn is None or store_cls is None:
        return {}
    if ops_dir is None or not ops_dir.exists():
        return {}
    try:
        eff_root = pathlib.Path(repo_root) if repo_root is not None else ops_dir.parent
        store = store_cls(ops_dir / "specialization")
        try:
            scorecards = store.load_scorecards()
        except Exception as exc:
            record_degraded_organ("specialization_store", exc, context="load_scorecards", ops_dir=ops_dir, emit_stderr=False)
            scorecards = None

        # Load real ACTIVE overlays from SpecializationStore (fixing zero-overlay selections)
        loaded_overlays: list[Mapping[str, Any]] = []
        load_ov_fn = getattr(store, "load_overlays_jsonl", None)
        if callable(load_ov_fn):
            try:
                raw_ovs = load_ov_fn()
                if isinstance(raw_ovs, Sequence):
                    loaded_overlays = [ov for ov in raw_ovs if isinstance(ov, Mapping)]
            except Exception as exc:
                record_degraded_organ("specialization_store", exc, context="load_overlays_jsonl", ops_dir=ops_dir, emit_stderr=False)

        norm_role = _norm_role(role)
        allowed_roles = _discover_allowed_roles(eff_root)
        candidates: list[dict[str, Any]] = [
            {
                "role": norm_role,
                "task_families": [task_family] if task_family else [],
                "tags": [str(t) for t in tags if str(t).strip()],
                "prompt_sha256": delivered_prompt_sha256,
            }
        ]
        # Dynamically add coordinator fallback if present or distinct
        if norm_role != "coordinator" and (not allowed_roles or "coordinator" in allowed_roles):
            candidates.append(
                {
                    "role": "coordinator",
                    "task_families": [],
                    "tags": ["generalist", "coordinator"],
                    "prompt_sha256": "",
                }
            )
        task_features: dict[str, Any] = {}
        if owned_globs:
            task_features["owned_globs"] = [str(g) for g in owned_globs if str(g).strip()]
        if eff_root is not None:
            task_features["repo_root"] = str(eff_root)

        select_kwargs: dict[str, Any] = {
            "task_text": str(task_text or "")[:1200],
            "task_family": str(task_family or "general"),
            "candidates": candidates,
            "scorecards": scorecards,
            "task_tags": tuple(str(t) for t in tags if str(t).strip()),
            "conversation_id": str(conversation_id or ""),
            "level": str(level or "L3"),
            "generalist_role": norm_role or "coordinator",
            "use_jev": use_jev,
            "delivered_prompt_sha256": delivered_prompt_sha256,
            "store": store,
            "overlays": loaded_overlays,
            "repo_root": eff_root,
            "ops_dir": ops_dir,
        }
        if task_features:
            select_kwargs["task_features"] = task_features
        eff_squad_for_select = str(squad_id or "").strip()
        if eff_squad_for_select:
            select_kwargs["squad_id"] = eff_squad_for_select
        try:
            receipt = select_fn(**select_kwargs)
        except TypeError:
            # Backward compatibility for minimal test monkeypatches of select_specialist
            for extra_k in ("store", "overlays", "repo_root", "ops_dir", "task_features", "squad_id"):
                select_kwargs.pop(extra_k, None)
            select_kwargs["use_jev"] = bool(use_jev) if not isinstance(use_jev, str) else use_jev.lower() != "false"
            receipt = select_fn(**select_kwargs)
        if receipt_cls is not None and not isinstance(receipt, receipt_cls):
            return {}
        store.record_selection_receipt(receipt)

        chosen_role = str(receipt.chosen_role)
        eff_overlay_ids = tuple(str(x) for x in (getattr(receipt, "chosen_overlay_ids", ()) or ()) if str(x).strip())
        eff_specialist_id = str(specialist_id or "").strip() or (
            f"{chosen_role}:{'+'.join(eff_overlay_ids)}" if eff_overlay_ids else chosen_role
        )
        eff_hat_ids = tuple(str(h).strip() for h in hat_ids if str(h).strip())

        # Persistent specialist_memory removed in v5.5.0 shelfware prune.
        memory_projection = ""

        result_info: dict[str, Any] = {
            "selection_receipt_id": str(receipt.receipt_id),
            "outcome_link_id": str(receipt.outcome_link_id),
            "selection_chosen_role": chosen_role,
            "specialist_id": eff_specialist_id,
            "overlay_ids": list(eff_overlay_ids),
            "hat_ids": list(eff_hat_ids),
            "squad_id": str(squad_id or ""),
            "task_family": str(getattr(receipt, "task_family", "") or task_family or "general"),
            "overlays_loaded_count": len(loaded_overlays),
            "allowed_roles_count": len(allowed_roles),
        }
        if memory_projection:
            result_info["specialist_memory_projection"] = memory_projection
        return result_info
    except Exception as exc:
        record_degraded_organ("specialization_selector", exc, context=f"_record_launch_specialization:{conversation_id}", ops_dir=ops_dir)
        return {}


def _replace_role_outcome(store: Any, event: Any, metadata: Mapping[str, Any]) -> None:
    """Removed specialization store updater (no-op after v5.5.0 prune)."""
    del store, event, metadata
    return None


def _record_role_outcome_event(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    role_id: str,
    task_family: str = "general",
    outcome_link_id: str = "",
    receipt_id: str = "",
    prompt_sha256: str = "",
    verified_pass: bool = False,
    first_pass_merge: bool = False,
    ci_passed: bool = False,
    independent_verifier_passed: bool = False,
    token_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
    outcome_verified: bool = False,
    wave_id: str = "",
    pr_number: int | None = None,
    candidate_sha: str = "",
    verifier_verdict: str = "",
    rolled_back: bool = False,
    verified_non_pr_outcome: bool = False,
    active_gear: str = "",
) -> bool:
    """Fail-open RoleOutcomeEventV1 ingestion into SpecializationStore."""
    if outcome_verified is not True:
        return False
    event_cls = _ob_attr("RoleOutcomeEventV1", _FALLBACK_ROLE_OUTCOME_EVENT_V1)
    store_cls = _ob_attr("SpecializationStore", _FALLBACK_SPECIALIZATION_STORE)
    if event_cls is None or store_cls is None:
        return False
    if ops_dir is None or not ops_dir.exists():
        return False
    try:
        store = store_cls(ops_dir / "specialization")
        conv_norm = str(conversation_id or "").strip()
        event = event_cls(
            schema_version="1.0",
            event_id=f"roe-{uuid.uuid4().hex[:16]}",
            outcome_link_id=str(outcome_link_id or ""),
            receipt_id=str(receipt_id or ""),
            conversation_id=conv_norm,
            role_id=_norm_role(role_id or "coordinator"),
            prompt_sha256=str(prompt_sha256 or ""),
            task_family=str(task_family or "general"),
            verified_pass=bool(verified_pass) and not rolled_back,
            first_pass_merge=bool(first_pass_merge) and not rolled_back,
            ci_passed=bool(ci_passed),
            independent_verifier_passed=bool(independent_verifier_passed),
            token_cost_usd=float(token_cost_usd or 0.0),
            latency_sec=float(latency_sec or 0.0),
            recorded_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        _replace_role_outcome(store, event, {
            "outcome_verified": True,
            "pr_number": pr_number,
            "candidate_sha": str(candidate_sha or "").strip(),
            "wave_id": str(wave_id or ""),
            "verifier_verdict": str(verifier_verdict or "").strip().upper(),
            "rolled_back": bool(rolled_back),
            "verified_non_pr_outcome": verified_non_pr_outcome is True,
            "active_gear": str(active_gear or "").strip().lower(),
        })
        return True
    except Exception as exc:
        record_degraded_organ("specialization_store", exc, context=f"_record_role_outcome_event:{conversation_id}", ops_dir=ops_dir)
        return False


def audit_routing_overlay_attribution(
    launches: Sequence[OverlayLaunchRecord | Mapping[str, Any]],
    *,
    ops_dir: pathlib.Path | None = None,
    ledger_entries: Sequence[Mapping[str, Any]] | None = None,
    ledger_path: pathlib.Path | str | None = None,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    outcomes_path: pathlib.Path | str | None = None,
    min_coverage_ratio: float = 1.0,
) -> AttributionCoverageReport:
    """Delegate overlay attribution coverage auditing using ops_dir defaults when provided."""
    eff_ledger_path = ledger_path
    eff_outcomes_path = outcomes_path
    if ops_dir is not None:
        ops_p = pathlib.Path(ops_dir)
        if eff_ledger_path is None and ledger_entries is None:
            eff_ledger_path = ops_p / "routing_ledger.jsonl"
        if eff_outcomes_path is None and outcomes is None:
            eff_outcomes_path = ops_p / "tier_outcomes.jsonl"
    return audit_overlay_attribution_coverage(
        launches,
        ledger_entries,
        ledger_path=eff_ledger_path,
        outcomes=outcomes,
        outcomes_path=eff_outcomes_path,
        min_coverage_ratio=min_coverage_ratio,
    )
