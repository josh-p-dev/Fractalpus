"""Lifecycle controller for SquadBlueprintV1 records backed by squads.jsonl."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.role_overlay_cells.composition_cell import (
    SquadBlueprintV1,
    SquadMemberV1,
    _coerce_squad_blueprint,
    _coerce_squad_member,
    _squad_to_dict,
    _verify_members_disjoint_globs,
)
from fractalpus.role_overlay_cells.discovery_cell import (
    DEFAULT_MAX_OVERLAY_CHARS,
    OverlayValidationError,
    _bump_minor_version,
    _parse_utc_iso,
    _utc_now_iso,
    file_lock,
    locked_append_jsonl,
)
from fractalpus.role_overlay_cells.firewall_cell import (
    RoleBoundaryFirewall,
    _enforce_overlay_text,
    _enforce_squad_members_firewall,
    compute_instructions_sha256,
)


class SquadLifecycleController:
    """Lifecycle controller for SquadBlueprintV1 records backed by squads.jsonl."""

    def __init__(
        self,
        store_dir: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.squads_path = self.store_dir / "squads.jsonl"
        self.firewall = firewall if firewall is not None else RoleBoundaryFirewall()
        self.negative_ledger_path = (
            Path(negative_ledger_path)
            if negative_ledger_path is not None
            else self.store_dir / "negative_ledger.jsonl"
        )

    def _load_all_unlocked(self) -> list[SquadBlueprintV1]:
        if not self.squads_path.is_file():
            return []
        rows: list[SquadBlueprintV1] = []
        with open(self.squads_path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    rows.append(_coerce_squad_blueprint(parsed))
        return rows

    def _save_all_unlocked(self, squads: Sequence[SquadBlueprintV1]) -> None:
        self.squads_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(
            json.dumps(_squad_to_dict(s), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
            for s in squads
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.squads_path.name}.",
            suffix=".tmp",
            dir=str(self.squads_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.squads_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _log_negative_ledger(
        self,
        *,
        squad: SquadBlueprintV1,
        previous_state: str,
        new_state: str,
        decision: str,
        reasons: Sequence[str],
    ) -> None:
        record = {
            "timestamp_utc": _utc_now_iso(),
            "kind": "squad_lifecycle",
            "squad_id": squad.squad_id,
            "version": squad.version,
            "blueprint_sha256": squad.blueprint_sha256,
            "parent_squad_sha256": squad.parent_squad_sha256,
            "previous_state": previous_state,
            "new_state": new_state,
            "decision": decision,
            "reasons": list(reasons),
            "causal_synergy_score": squad.causal_synergy_score,
            "solo_baseline_pass_rate": squad.solo_baseline_pass_rate,
            "squad_pass_rate": squad.squad_pass_rate,
            "evidence_count": squad.evidence_count,
        }
        locked_append_jsonl(self.negative_ledger_path, record)

    def _upsert(self, squad: SquadBlueprintV1) -> SquadBlueprintV1:
        with file_lock(self.squads_path):
            squads = self._load_all_unlocked()
            updated = False
            out: list[SquadBlueprintV1] = []
            for existing in squads:
                if existing.squad_id == squad.squad_id:
                    out.append(squad)
                    updated = True
                else:
                    out.append(existing)
            if not updated:
                out.append(squad)
            self._save_all_unlocked(out)
        return squad

    def list_squads(self) -> list[SquadBlueprintV1]:
        with file_lock(self.squads_path):
            return self._load_all_unlocked()

    def get_squad(self, squad_id: str) -> SquadBlueprintV1 | None:
        for squad in self.list_squads():
            if squad.squad_id == squad_id:
                return squad
        return None

    def birth(
        self,
        blueprint: SquadBlueprintV1 | Mapping[str, Any],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Validate, firewall-check, and persist a newly birthed squad blueprint."""
        bp = _coerce_squad_blueprint(blueprint)
        if not bp.squad_id.strip():
            raise OverlayValidationError("squad_id must be a non-empty string")
        fw_sha = _enforce_squad_members_firewall(self.firewall, bp.members)
        _verify_members_disjoint_globs(bp.members)
        now_iso = _utc_now_iso()
        initial_state = "PROPOSED" if bp.state == "PROPOSED" else "SHADOW_EVAL"
        persisted = SquadBlueprintV1(
            squad_id=bp.squad_id,
            version=bp.version or "1.0",
            domain_signature=bp.domain_signature,
            task_families=bp.task_families,
            state=initial_state,
            topology_mode=bp.topology_mode,
            members=bp.members,
            parent_squad_sha256=bp.parent_squad_sha256,
            causal_synergy_score=bp.causal_synergy_score,
            solo_baseline_pass_rate=bp.solo_baseline_pass_rate,
            squad_pass_rate=bp.squad_pass_rate,
            evidence_count=bp.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or bp.reason,
            expiry_utc=bp.expiry_utc,
            blueprint_sha256="",
            created_utc=bp.created_utc or now_iso,
            updated_utc=now_iso,
            schema_version=bp.schema_version,
        )
        return self._upsert(persisted)

    def polish(
        self,
        squad_id: str,
        member_updates: Mapping[str, str],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Refine instructions_delta for named member slots with fail-closed firewall checks."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        known_slots = {m.slot_suffix for m in current.members}
        for slot in member_updates:
            if slot not in known_slots:
                raise OverlayValidationError(
                    f"Unknown member slot_suffix {slot!r} for squad {squad_id!r}"
                )

        new_members: list[SquadMemberV1] = []
        for member in current.members:
            if member.slot_suffix in member_updates:
                raw_delta = str(member_updates[member.slot_suffix])
                # Fail-closed check on raw text first so forbidden content cannot hide past truncation,
                # without tripping max_chars_out_of_bounds for safe >HARD_MAX_OVERLAY_CHARS inputs.
                self.firewall.enforce(raw_delta)
                clamped = (
                    raw_delta[:DEFAULT_MAX_OVERLAY_CHARS]
                    if len(raw_delta) > DEFAULT_MAX_OVERLAY_CHARS
                    else raw_delta
                )
                _enforce_overlay_text(
                    self.firewall,
                    role=member.base_role,
                    instructions=clamped,
                    max_chars=DEFAULT_MAX_OVERLAY_CHARS,
                    target_id=f"{squad_id}:{member.slot_suffix}:clamped",
                )
                new_members.append(
                    replace(
                        member,
                        instructions_delta=clamped,
                        instructions_sha256=compute_instructions_sha256(clamped),
                    )
                )
            else:
                new_members.append(member)

        members_tuple = tuple(new_members)
        fw_sha = _enforce_squad_members_firewall(self.firewall, members_tuple)
        _verify_members_disjoint_globs(members_tuple)
        now_iso = _utc_now_iso()
        refined = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=_bump_minor_version(current.version),
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="REFINED",
            topology_mode=current.topology_mode,
            members=members_tuple,
            parent_squad_sha256=current.blueprint_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or current.reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        return self._upsert(refined)

    def expand(
        self,
        squad_id: str,
        new_member: SquadMemberV1 | Mapping[str, Any],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Add a new firewall-verified, glob-disjoint member to an existing squad."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        member = _coerce_squad_member(new_member)
        if any(m.slot_suffix == member.slot_suffix for m in current.members):
            raise OverlayValidationError(
                f"Duplicate member slot_suffix {member.slot_suffix!r} in squad {squad_id!r}"
            )
        _enforce_overlay_text(
            self.firewall,
            role=member.base_role,
            instructions=member.instructions_delta,
            max_chars=DEFAULT_MAX_OVERLAY_CHARS,
            target_id=f"{squad_id}:{member.slot_suffix}:expand",
        )
        members_tuple = (*current.members, member)
        _verify_members_disjoint_globs(members_tuple)
        fw_sha = _enforce_squad_members_firewall(self.firewall, members_tuple)
        now_iso = _utc_now_iso()
        expanded = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=_bump_minor_version(current.version),
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="REFINED",
            topology_mode=current.topology_mode,
            members=members_tuple,
            parent_squad_sha256=current.blueprint_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or current.reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        return self._upsert(expanded)

    def evaluate_and_decide(
        self,
        squad_id: str,
        arena_or_synergy_receipt: Mapping[str, Any] | Any,
        *,
        min_synergy_lift: float = 0.05,
        min_eprocess: float = 40.0,
        min_evidence: int = 3,
        reason: str = "",
    ) -> dict[str, Any]:
        """Evaluate arena or synergy receipt and transition squad to ACTIVE, RETIRED, or HOLD."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")

        if isinstance(arena_or_synergy_receipt, Mapping):
            receipt: dict[str, Any] = dict(arena_or_synergy_receipt)
        elif hasattr(arena_or_synergy_receipt, "to_dict"):
            receipt = dict(arena_or_synergy_receipt.to_dict())
        elif hasattr(arena_or_synergy_receipt, "__dict__"):
            receipt = dict(vars(arena_or_synergy_receipt))
        else:
            raise OverlayValidationError("arena_or_synergy_receipt must be a mapping or dataclass")

        prev_state = current.state
        hard_fail_reasons: list[str] = []

        # Firewall & disjoint glob checks
        fw_sha = current.firewall_receipt_sha256
        try:
            fw_sha = _enforce_squad_members_firewall(self.firewall, current.members)
        except OverlayValidationError as exc:
            hard_fail_reasons.append(f"firewall_violation:{exc}")
        try:
            _verify_members_disjoint_globs(current.members)
        except OverlayValidationError as exc:
            hard_fail_reasons.append(f"overlapping_globs:{exc}")

        # Expiry check
        exp_dt = _parse_utc_iso(current.expiry_utc) if current.expiry_utc else None
        if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
            hard_fail_reasons.append(f"expired_at_{current.expiry_utc}")

        # Extract metrics (supporting evaluate_squad_vs_solo_arena and SquadSynergyAttributionV1)
        def _first_present(keys: tuple[str, ...], default: Any = None) -> tuple[bool, Any]:
            for k in keys:
                if k in receipt and receipt[k] is not None:
                    return True, receipt[k]
            return False, default

        has_synergy, raw_synergy = _first_present(
            ("synergy_delta", "delta_vs_solo", "causal_synergy_score"), 0.0
        )
        synergy_delta = float(raw_synergy)
        has_solo, raw_solo = _first_present(
            ("solo_pass_rate", "best_solo_pass_rate", "solo_baseline_pass_rate"),
            current.solo_baseline_pass_rate,
        )
        solo_rate = float(raw_solo)
        has_squad_rate = "squad_pass_rate" in receipt and receipt["squad_pass_rate"] is not None
        squad_rate = float(receipt.get("squad_pass_rate", current.squad_pass_rate) or 0.0)
        has_eprocess, raw_eprocess = _first_present(
            ("eprocess_vs_solo", "eprocess_statistic", "eprocess"), 0.0
        )
        eprocess = float(raw_eprocess)
        has_eprocess_gen = (
            "eprocess_vs_generalist" in receipt and receipt["eprocess_vs_generalist"] is not None
        )
        eprocess_gen = float(receipt.get("eprocess_vs_generalist", 0.0) or 0.0)
        has_evidence = "evidence_count" in receipt or "sample_count" in receipt
        evidence = int(receipt.get("evidence_count", receipt.get("sample_count", current.evidence_count)) or 0)
        rec = str(receipt.get("recommendation", "")).strip().lower()
        dec = str(receipt.get("decision", "")).strip().upper()
        auto_retired = bool(receipt.get("auto_retired", False))

        if rec in ("retire_squad", "retire", "revert") or dec == "RETIRE" or auto_retired:
            hard_fail_reasons.append(f"negative_recommendation({rec or dec or 'auto_retired'})")
        if ("synergy_delta" in receipt or "delta_vs_solo" in receipt) and has_synergy and synergy_delta < 0.0:
            hard_fail_reasons.append(f"negative_synergy_delta({synergy_delta:.4f})")
        if has_solo and has_squad_rate and squad_rate < solo_rate:
            hard_fail_reasons.append(f"squad_regressed_below_solo({squad_rate:.4f}<{solo_rate:.4f})")

        now_iso = _utc_now_iso()
        if hard_fail_reasons:
            decision = (
                "REVERT"
                if prev_state == "ACTIVE" and current.parent_squad_sha256
                else "RETIRE"
            )
            retired = SquadBlueprintV1(
                squad_id=current.squad_id,
                version=current.version,
                domain_signature=current.domain_signature,
                task_families=current.task_families,
                state="RETIRED",
                topology_mode=current.topology_mode,
                members=current.members,
                parent_squad_sha256=current.parent_squad_sha256,
                causal_synergy_score=synergy_delta,
                solo_baseline_pass_rate=solo_rate,
                squad_pass_rate=squad_rate,
                evidence_count=evidence,
                firewall_receipt_sha256=fw_sha,
                reason=reason or "; ".join(hard_fail_reasons),
                expiry_utc=current.expiry_utc,
                blueprint_sha256="",
                created_utc=current.created_utc,
                updated_utc=now_iso,
                schema_version=current.schema_version,
            )
            self._upsert(retired)
            self._log_negative_ledger(
                squad=retired,
                previous_state=prev_state,
                new_state="RETIRED",
                decision=decision,
                reasons=hard_fail_reasons,
            )
            return {
                "squad_id": squad_id,
                "decision": decision,
                "previous_state": prev_state,
                "state": "RETIRED",
                "reasons": hard_fail_reasons,
                "squad": retired,
                "squad_dict": _squad_to_dict(retired),
                "negative_ledger_logged": True,
                "negative_ledger_path": str(self.negative_ledger_path),
            }

        hold_reasons: list[str] = []
        if dec == "HOLD":
            hold_reasons.append("arena_decision_hold")
        if synergy_delta < min_synergy_lift:
            hold_reasons.append(f"synergy_below_gate({synergy_delta:.4f}<{min_synergy_lift:.4f})")
        if has_eprocess and eprocess < min_eprocess:
            hold_reasons.append(f"eprocess_below_gate({eprocess:.2f}<{min_eprocess:.2f})")
        if has_eprocess_gen and eprocess_gen < min_eprocess:
            hold_reasons.append(
                f"eprocess_vs_generalist_below_gate({eprocess_gen:.2f}<{min_eprocess:.2f})"
            )
        if has_evidence and evidence < min_evidence:
            hold_reasons.append(f"evidence_below_gate({evidence}<{min_evidence})")
        for gate_key in ("quorum_ok", "budget_parity_ok", "disjoint_globs_ok"):
            if gate_key in receipt and not bool(receipt[gate_key]):
                hold_reasons.append(f"{gate_key}_failed")

        if hold_reasons:
            return {
                "squad_id": squad_id,
                "decision": "HOLD",
                "previous_state": prev_state,
                "state": prev_state,
                "reasons": hold_reasons,
                "squad": current,
                "squad_dict": _squad_to_dict(current),
                "negative_ledger_logged": False,
                "negative_ledger_path": str(self.negative_ledger_path),
            }

        promoted = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=current.version,
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="ACTIVE",
            topology_mode=current.topology_mode,
            members=current.members,
            parent_squad_sha256=current.parent_squad_sha256,
            causal_synergy_score=synergy_delta,
            solo_baseline_pass_rate=solo_rate,
            squad_pass_rate=squad_rate,
            evidence_count=evidence,
            firewall_receipt_sha256=fw_sha,
            reason=reason or "all_promotion_gates_passed",
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        self._upsert(promoted)
        return {
            "squad_id": squad_id,
            "decision": "PROMOTE",
            "previous_state": prev_state,
            "state": "ACTIVE",
            "reasons": ["all_promotion_gates_passed"],
            "squad": promoted,
            "squad_dict": _squad_to_dict(promoted),
            "negative_ledger_logged": False,
            "negative_ledger_path": str(self.negative_ledger_path),
        }

    def reap_expired(self, *, now_utc: str | None = None) -> list[dict[str, Any]]:
        """Retire any non-RETIRED squad whose expiry_utc <= now_utc."""
        cutoff = _parse_utc_iso(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        if cutoff is None:
            cutoff = datetime.now(timezone.utc)
        retired_receipts: list[dict[str, Any]] = []
        with file_lock(self.squads_path):
            squads = self._load_all_unlocked()
            updated_list: list[SquadBlueprintV1] = []
            changed = False
            for squad in squads:
                if squad.state == "RETIRED" or not squad.expiry_utc:
                    updated_list.append(squad)
                    continue
                exp_dt = _parse_utc_iso(squad.expiry_utc)
                if exp_dt is None or exp_dt > cutoff:
                    updated_list.append(squad)
                    continue
                changed = True
                prev_state = squad.state
                reason = f"expired_at_{squad.expiry_utc}"
                retired = SquadBlueprintV1(
                    squad_id=squad.squad_id,
                    version=squad.version,
                    domain_signature=squad.domain_signature,
                    task_families=squad.task_families,
                    state="RETIRED",
                    topology_mode=squad.topology_mode,
                    members=squad.members,
                    parent_squad_sha256=squad.parent_squad_sha256,
                    causal_synergy_score=squad.causal_synergy_score,
                    solo_baseline_pass_rate=squad.solo_baseline_pass_rate,
                    squad_pass_rate=squad.squad_pass_rate,
                    evidence_count=squad.evidence_count,
                    firewall_receipt_sha256=squad.firewall_receipt_sha256,
                    reason=reason,
                    expiry_utc=squad.expiry_utc,
                    blueprint_sha256="",
                    created_utc=squad.created_utc,
                    updated_utc=_utc_now_iso(),
                    schema_version=squad.schema_version,
                )
                updated_list.append(retired)
                self._log_negative_ledger(
                    squad=retired,
                    previous_state=prev_state,
                    new_state="RETIRED",
                    decision="RETIRE",
                    reasons=[reason],
                )
                retired_receipts.append(
                    {
                        "squad_id": retired.squad_id,
                        "previous_state": prev_state,
                        "state": "RETIRED",
                        "reason": reason,
                        "squad": retired,
                        "negative_ledger_path": str(self.negative_ledger_path),
                    }
                )
            if changed:
                self._save_all_unlocked(updated_list)
        return retired_receipts

    def rollback(
        self,
        squad_id: str,
        *,
        reason: str = "regression_rollback",
    ) -> dict[str, Any]:
        """Retire a squad and log a rollback receipt to the negative ledger."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        prev_state = current.state
        retired = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=current.version,
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="RETIRED",
            topology_mode=current.topology_mode,
            members=current.members,
            parent_squad_sha256=current.parent_squad_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=current.firewall_receipt_sha256,
            reason=reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=_utc_now_iso(),
            schema_version=current.schema_version,
        )
        self._upsert(retired)
        self._log_negative_ledger(
            squad=retired,
            previous_state=prev_state,
            new_state="RETIRED",
            decision="ROLLBACK",
            reasons=[reason],
        )
        return {
            "ok": True,
            "squad_id": squad_id,
            "previous_state": prev_state,
            "new_state": "RETIRED",
            "parent_squad_sha256": current.parent_squad_sha256,
            "reason": reason,
            "negative_ledger_path": str(self.negative_ledger_path),
        }
