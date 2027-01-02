"""Autonomous lifecycle controller for proposing, evaluating, expiring, and merging overlays."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.role_overlay_cells.budget_render_cell import (
    cluster_recurring_tasks,
    synthesize_candidate_overlay,
)
from fractalpus.role_overlay_cells.composition_cell import (
    _dict_to_proposal,
    transition_proposal,
)
from fractalpus.role_overlay_cells.discovery_cell import (
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MIN_EPROCESS_GATE,
    MIN_OVERLAY_CHARS,
    OverlayValidationError,
    _bump_minor_version,
    _parse_utc_iso,
    _parse_version_tuple,
    _utc_now_iso,
    file_lock,
    locked_append_jsonl,
    sha256_canonical,
)
from fractalpus.role_overlay_cells.firewall_cell import RoleBoundaryFirewall
from fractalpus.role_overlay_cells.registry_cell import OverlayRegistry


class OverlayLifecycleController:
    """Autonomous lifecycle controller for proposing, evaluating, expiring, and merging overlays."""

    def __init__(
        self,
        registry_path: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
        overlays_jsonl_path: str | Path | None = None,
    ) -> None:
        self.registry = OverlayRegistry(registry_path)
        self.firewall = firewall if firewall is not None else RoleBoundaryFirewall()
        self.negative_ledger_path = (
            Path(negative_ledger_path) if negative_ledger_path is not None else None
        )
        self.overlays_jsonl_path = (
            Path(overlays_jsonl_path) if overlays_jsonl_path is not None else None
        )

    def _sync_jsonl(self) -> None:
        if self.overlays_jsonl_path is not None:
            self.registry.sync_overlays_jsonl(self.overlays_jsonl_path)

    def _log_negative_ledger(
        self,
        *,
        entry: dict[str, Any],
        previous_state: str,
        new_state: str,
        decision: str,
        reasons: list[str],
        eprocess_statistic: float,
        negative_controls_passed: int,
        negative_controls_total: int,
        holdout_receipt_sha256: str,
    ) -> bool:
        if self.negative_ledger_path is None:
            return False
        recorded_utc = _utc_now_iso()
        payload = {
            "overlay_id": str(entry.get("overlay_id", "")),
            "proposal_id": str(entry.get("proposal_id", "")),
            "version": str(entry.get("version", "")),
            "parent_overlay_sha256": str(entry.get("parent_overlay_sha256", "")),
            "instructions_sha256": str(entry.get("instructions_sha256", "")),
            "previous_state": previous_state,
            "new_state": new_state,
            "decision": decision,
            "reasons": list(reasons),
            "eprocess_statistic": float(eprocess_statistic),
            "negative_controls_passed": int(negative_controls_passed),
            "negative_controls_total": int(negative_controls_total),
            "holdout_receipt_sha256": str(holdout_receipt_sha256),
            "recorded_utc": recorded_utc,
        }
        payload["receipt_sha256"] = sha256_canonical(payload)
        locked_append_jsonl(self.negative_ledger_path, payload)
        return True

    def propose_from_clusters(
        self,
        outcomes_or_path: str | Path | Sequence[Any],
        *,
        min_cluster_size: int = 3,
        max_pass_rate_threshold: float = 0.95,
        auto_enter_shadow: bool = True,
        max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
        expiry_days: int = 90,
    ) -> list[dict[str, Any]]:
        """Mine recurring task clusters, synthesize proposals, and register them."""
        clusters = cluster_recurring_tasks(
            outcomes_or_path,
            min_cluster_size=min_cluster_size,
            max_pass_rate_threshold=max_pass_rate_threshold,
            existing_overlays=self.registry.list_active(),
        )
        results: list[dict[str, Any]] = []
        for cluster in clusters:
            draft = synthesize_candidate_overlay(
                cluster,
                max_chars=max_chars,
                expiry_days=expiry_days,
                firewall=self.firewall,
            )
            existing = self.registry.get(draft.overlay_id)
            if existing is not None:
                parent_sha = str(existing.get("instructions_sha256", ""))
                next_ver = _bump_minor_version(str(existing.get("version", "1.0")))
                draft = synthesize_candidate_overlay(
                    cluster,
                    version=next_ver,
                    max_chars=max_chars,
                    expiry_days=expiry_days,
                    firewall=self.firewall,
                    parent_overlay_sha256=parent_sha,
                )
            entry = self.registry.register(draft)
            if auto_enter_shadow and entry.get("state") == "PROPOSED":
                entry = self.registry.transition(draft.overlay_id, "SHADOW_EVAL")
            results.append(entry)
        self._sync_jsonl()
        return results

    def _force_retire_entry(
        self,
        overlay_id: str,
        current_state: str,
        reason: str,
    ) -> dict[str, Any]:
        if current_state == "RETIRED":
            existing = self.registry.get(overlay_id)
            return existing if existing is not None else {"overlay_id": overlay_id, "state": "RETIRED"}
        return self.registry.transition(overlay_id, "RETIRED", reason=reason)

    def evaluate_and_decide(
        self,
        overlay_id: str,
        arena_receipt: dict[str, Any],
        *,
        min_eprocess: float = MIN_EPROCESS_GATE,
        eprocess_statistic: float | None = None,
        negative_controls_passed: int | None = None,
        negative_controls_total: int = 4,
        expiry_utc: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Evaluate an overlay against arena receipt gates and promote, retire/revert, or hold."""
        existing = self.registry.get(overlay_id)
        if existing is None:
            raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")

        raw_receipt = (
            arena_receipt.to_dict()
            if hasattr(arena_receipt, "to_dict") and callable(arena_receipt.to_dict)
            else dict(arena_receipt)
        )
        inner = raw_receipt.get("arena_receipt", raw_receipt)
        if not isinstance(inner, dict):
            inner = raw_receipt

        current_state = str(existing.get("state", "PROPOSED"))
        current_prop = _dict_to_proposal(existing)

        resolved_eprocess = float(
            eprocess_statistic
            if eprocess_statistic is not None
            else inner.get(
                "eprocess_statistic",
                raw_receipt.get("eprocess_statistic", current_prop.eprocess_statistic),
            )
        )
        resolved_nc_passed = int(
            negative_controls_passed
            if negative_controls_passed is not None
            else inner.get(
                "negative_controls_passed",
                raw_receipt.get("negative_controls_passed", current_prop.negative_controls_passed),
            )
        )
        resolved_nc_total = int(
            inner.get(
                "negative_controls_total",
                raw_receipt.get("negative_controls_total", negative_controls_total),
            )
        )
        holdout_sha = str(
            inner.get(
                "receipt_sha256",
                inner.get("holdout_receipt_sha256", raw_receipt.get("receipt_sha256", "")),
            )
        )
        resolved_expiry = expiry_utc if expiry_utc is not None else current_prop.expiry_utc
        resolved_reason = reason.strip() or current_prop.reason or f"Evaluated {overlay_id}"

        monotonic_ok = bool(inner.get("monotonic_ok", False))
        regression_count = int(inner.get("regression_count", 0))
        non_ceiling_ok = bool(inner.get("non_ceiling_ok", False))
        specialist_beats = bool(inner.get("specialist_beats_generalist", False))

        fw_receipt = self.firewall.check(current_prop)
        char_ok = (
            MIN_OVERLAY_CHARS <= current_prop.max_chars <= HARD_MAX_OVERLAY_CHARS
            and len(current_prop.instructions) <= current_prop.max_chars
        )
        expiry_dt = _parse_utc_iso(resolved_expiry)
        expired = expiry_dt is not None and expiry_dt <= datetime.now(timezone.utc)

        hard_fail_reasons: list[str] = []
        if not monotonic_ok or regression_count > 0:
            hard_fail_reasons.append(f"regression_detected(count={regression_count})")
        if not non_ceiling_ok:
            hard_fail_reasons.append("ceiling_effect_detected")
        if resolved_nc_passed < 4:
            hard_fail_reasons.append(f"negative_controls_failed({resolved_nc_passed}/4)")
        if not fw_receipt.allowed:
            hard_fail_reasons.append("firewall_rejected:" + ";".join(fw_receipt.violations))
        if not char_ok:
            hard_fail_reasons.append("char_budget_violation")
        if expired:
            hard_fail_reasons.append(f"expired({resolved_expiry})")

        if hard_fail_reasons:
            has_rollback = (
                current_state == "ACTIVE"
                and bool(existing.get("parent_overlay_sha256"))
                and isinstance(existing.get("snapshots"), dict)
                and existing.get("parent_overlay_sha256") in existing.get("snapshots", {})
            )
            if has_rollback:
                updated_entry = self.registry.rollback(overlay_id)
                decision = "REVERT"
                new_state = str(updated_entry.get("state", "ACTIVE"))
            else:
                updated_entry = self._force_retire_entry(
                    overlay_id,
                    current_state,
                    "; ".join(hard_fail_reasons),
                )
                decision = "RETIRE"
                new_state = "RETIRED"
            logged = self._log_negative_ledger(
                entry=existing,
                previous_state=current_state,
                new_state=new_state,
                decision=decision,
                reasons=hard_fail_reasons,
                eprocess_statistic=resolved_eprocess,
                negative_controls_passed=resolved_nc_passed,
                negative_controls_total=resolved_nc_total,
                holdout_receipt_sha256=holdout_sha,
            )
            self._sync_jsonl()
            return {
                "overlay_id": overlay_id,
                "decision": decision,
                "state": new_state,
                "reasons": hard_fail_reasons,
                "entry": updated_entry,
                "negative_ledger_logged": logged,
            }

        hold_reasons: list[str] = []
        if not specialist_beats:
            hold_reasons.append("specialist_did_not_beat_generalist")
        if resolved_eprocess < min_eprocess:
            hold_reasons.append(f"eprocess_below_gate({resolved_eprocess:.2f}<{min_eprocess:.2f})")

        if hold_reasons:
            return {
                "overlay_id": overlay_id,
                "decision": "HOLD",
                "state": current_state,
                "reasons": hold_reasons,
                "entry": existing,
                "negative_ledger_logged": False,
            }

        promoted_prop = replace(
            current_prop,
            eprocess_statistic=resolved_eprocess,
            negative_controls_passed=resolved_nc_passed,
            negative_controls_total=resolved_nc_total,
            holdout_receipt_sha256=holdout_sha,
            boundary_firewall_receipt_sha256=fw_receipt.receipt_sha256,
            reason=resolved_reason,
            expiry_utc=resolved_expiry,
        )
        # Ensure legal path to ACTIVE through registry state machine
        if current_state == "PROPOSED":
            promoted_prop = replace(promoted_prop, state="SHADOW_EVAL", auto_activated=False)
            self.registry.register(promoted_prop)
            promoted_prop = transition_proposal(promoted_prop, "QUALIFIED", firewall_receipt=fw_receipt)
            self.registry.register(promoted_prop)
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        elif current_state == "SHADOW_EVAL":
            promoted_prop = transition_proposal(promoted_prop, "QUALIFIED", firewall_receipt=fw_receipt)
            self.registry.register(promoted_prop)
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        elif current_state in ("QUALIFIED", "REFINED", "ACTIVE"):
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        else:
            return {
                "overlay_id": overlay_id,
                "decision": "HOLD",
                "state": current_state,
                "reasons": [f"cannot_promote_from_state({current_state})"],
                "entry": existing,
                "negative_ledger_logged": False,
            }

        self._sync_jsonl()
        return {
            "overlay_id": overlay_id,
            "decision": "PROMOTE",
            "state": str(updated_entry.get("state", "ACTIVE")),
            "reasons": ["all_promotion_gates_passed"],
            "entry": updated_entry,
            "negative_ledger_logged": False,
        }

    def reap_expired_overlays(
        self,
        *,
        now_utc: str | datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-retire all non-RETIRED overlays whose expiry_utc <= now_utc."""
        cutoff = _parse_utc_iso(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        if cutoff is None:
            cutoff = datetime.now(timezone.utc)

        with file_lock(self.registry.registry_path):
            state = self.registry._load_unlocked()
            candidates = [
                dict(entry)
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") != "RETIRED"
            ]

        retired: list[dict[str, Any]] = []
        for entry in candidates:
            exp_dt = _parse_utc_iso(entry.get("expiry_utc", ""))
            if exp_dt is None or exp_dt > cutoff:
                continue
            ov_id = str(entry.get("overlay_id", ""))
            prev_state = str(entry.get("state", ""))
            reason = f"expired_at_{entry.get('expiry_utc', '')}"
            updated = self.registry.transition(ov_id, "RETIRED", reason=reason)
            self._log_negative_ledger(
                entry=entry,
                previous_state=prev_state,
                new_state="RETIRED",
                decision="RETIRE",
                reasons=[reason],
                eprocess_statistic=float(entry.get("eprocess_statistic", 0.0)),
                negative_controls_passed=int(entry.get("negative_controls_passed", 0)),
                negative_controls_total=int(entry.get("negative_controls_total", 4)),
                holdout_receipt_sha256=str(entry.get("holdout_receipt_sha256", "")),
            )
            retired.append(updated)
        if retired:
            self._sync_jsonl()
        return retired

    def merge_redundant_overlays(
        self,
        *,
        similarity_threshold: float = 0.80,
    ) -> list[dict[str, Any]]:
        """Merge and retire redundant ACTIVE overlays sharing base_role_affinity."""
        active = self.registry.list_active()
        active.sort(
            key=lambda e: (
                -float(e.get("eprocess_statistic", 0.0)),
                tuple(-x for x in _parse_version_tuple(str(e.get("version", "0")))),
                str(e.get("overlay_id", "")),
            )
        )
        retired_ids: set[str] = set()
        summaries: list[dict[str, Any]] = []

        for i, kept in enumerate(active):
            kept_id = str(kept.get("overlay_id", ""))
            if kept_id in retired_ids:
                continue
            kept_role = str(kept.get("base_role_affinity", "")).strip().lower()
            kept_fams = {
                str(f).strip()
                for f in kept.get("applicability_task_families", ())
                if isinstance(f, str) and f.strip()
            }
            if not kept_fams:
                continue

            for other in active[i + 1 :]:
                other_id = str(other.get("overlay_id", ""))
                if other_id in retired_ids:
                    continue
                other_role = str(other.get("base_role_affinity", "")).strip().lower()
                if other_role != kept_role:
                    continue
                other_fams = {
                    str(f).strip()
                    for f in other.get("applicability_task_families", ())
                    if isinstance(f, str) and f.strip()
                }
                if not other_fams:
                    continue
                union = kept_fams | other_fams
                similarity = len(kept_fams & other_fams) / len(union)
                if similarity < similarity_threshold:
                    continue

                reason = f"merged_into_{kept_id}(similarity={similarity:.2f})"
                self.registry.transition(other_id, "MERGED", reason=reason)
                self.registry.transition(other_id, "RETIRED", reason=reason)
                self._log_negative_ledger(
                    entry=other,
                    previous_state="ACTIVE",
                    new_state="RETIRED",
                    decision="MERGE",
                    reasons=[reason],
                    eprocess_statistic=float(other.get("eprocess_statistic", 0.0)),
                    negative_controls_passed=int(other.get("negative_controls_passed", 0)),
                    negative_controls_total=int(other.get("negative_controls_total", 4)),
                    holdout_receipt_sha256=str(other.get("holdout_receipt_sha256", "")),
                )
                retired_ids.add(other_id)
                summaries.append(
                    {
                        "merged_overlay_id": other_id,
                        "kept_overlay_id": kept_id,
                        "similarity": similarity,
                        "state": "RETIRED",
                    }
                )

        if summaries:
            self._sync_jsonl()
        return summaries
