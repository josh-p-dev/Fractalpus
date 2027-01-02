"""Atomic, lock-protected overlay registry matching pcp/roles/registry.json schema."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from fractalpus.role_overlay_cells.composition_cell import (
    _dict_to_proposal,
    _proposal_to_dict,
    transition_proposal,
    validate_proposal,
)
from fractalpus.role_overlay_cells.discovery_cell import (
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MAX_ACTIVE_EMERGENT_OVERLAYS,
    MIN_OVERLAY_CHARS,
    OVERLAY_STATES,
    BoundaryFirewallReceipt,
    EmergentSpecialistProposalV1,
    OverlayValidationError,
    _utc_now_iso,
    atomic_write_json,
    discover_roles,
    file_lock,
)


class OverlayRegistry:
    """Atomic, lock-protected registry matching pcp/roles/registry.json schema."""

    _roles_fn: Callable[[], tuple[str, ...]] | None = None

    @property
    def _CORE_ROLES(self) -> tuple[str, ...]:
        if callable(self._roles_fn):
            return self._roles_fn()
        return discover_roles()

    _REQUIRED_FIELDS: tuple[str, ...] = (
        "proposal_id",
        "overlay_id",
        "version",
        "state",
        "base_role_affinity",
        "applicability_task_families",
        "non_applicability_bounds",
        "instructions",
        "instructions_sha256",
        "boundary_firewall_receipt_sha256",
        "reason",
        "expiry_utc",
    )

    def __init__(
        self,
        registry_path: str | Path,
        *,
        roles_fn: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self.registry_path = Path(registry_path)
        if roles_fn is not None:
            self._roles_fn = roles_fn

    def _empty_state(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "max_active_emergent_overlays": MAX_ACTIVE_EMERGENT_OVERLAYS,
            "default_max_overlay_chars": DEFAULT_MAX_OVERLAY_CHARS,
            "hard_overlay_char_bounds": [MIN_OVERLAY_CHARS, HARD_MAX_OVERLAY_CHARS],
            "core_roles": list(self._CORE_ROLES),
            "emergent_overlay_schema": {
                "required_fields": list(self._REQUIRED_FIELDS),
                "allowed_states": list(OVERLAY_STATES),
            },
            "emergent_overlays": [],
        }

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return self._empty_state()
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise OverlayValidationError("Overlay registry file must contain a JSON object")
        raw.setdefault("schema_version", "1.0")
        raw.setdefault("max_active_emergent_overlays", MAX_ACTIVE_EMERGENT_OVERLAYS)
        raw.setdefault("default_max_overlay_chars", DEFAULT_MAX_OVERLAY_CHARS)
        raw.setdefault("hard_overlay_char_bounds", [MIN_OVERLAY_CHARS, HARD_MAX_OVERLAY_CHARS])
        raw.setdefault("core_roles", list(self._CORE_ROLES))
        raw.setdefault(
            "emergent_overlay_schema",
            {
                "required_fields": list(self._REQUIRED_FIELDS),
                "allowed_states": list(OVERLAY_STATES),
            },
        )
        entries = raw.get("emergent_overlays")
        if entries is None:
            raw["emergent_overlays"] = []
        elif not isinstance(entries, list):
            raise OverlayValidationError(
                "Overlay registry 'emergent_overlays' must be a JSON array"
            )
        return raw

    def _save_unlocked(self, state: dict[str, Any]) -> None:
        atomic_write_json(self.registry_path, state)

    def save(self, data: dict[str, Any]) -> None:
        """Atomically persist a registry state dict under file_lock."""
        if not isinstance(data, dict):
            raise OverlayValidationError("Overlay registry data must be a dict")
        with file_lock(self.registry_path):
            self._save_unlocked(data)

    def _find_index(self, state: dict[str, Any], overlay_id: str) -> int | None:
        entries = state.get("emergent_overlays", [])
        for idx, entry in enumerate(entries):
            if isinstance(entry, dict) and entry.get("overlay_id") == overlay_id:
                return idx
        return None

    def _count_active_excluding(self, state: dict[str, Any], overlay_id: str) -> int:
        entries = state.get("emergent_overlays", [])
        active_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            oid = entry.get("overlay_id")
            if oid != overlay_id and entry.get("state") == "ACTIVE" and isinstance(oid, str):
                active_ids.add(oid)
        return len(active_ids)

    def _check_active_cap(self, state: dict[str, Any], overlay_id: str) -> None:
        raw_cap = state.get("max_active_emergent_overlays")
        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
            cap = raw_cap
        else:
            cap = MAX_ACTIVE_EMERGENT_OVERLAYS
        active_count = self._count_active_excluding(state, overlay_id)
        if active_count >= cap:
            raise OverlayValidationError(
                f"Cannot activate {overlay_id!r}: active emergent overlay cap reached "
                f"({active_count}/{cap})"
            )

    def _upsert_entry_unlocked(
        self,
        state: dict[str, Any],
        proposal: EmergentSpecialistProposalV1,
    ) -> dict[str, Any]:
        entries = state["emergent_overlays"]
        idx = self._find_index(state, proposal.overlay_id)
        existing = entries[idx] if idx is not None else None
        snapshots: dict[str, dict[str, Any]] = {}
        if isinstance(existing, dict):
            prev_snaps = existing.get("snapshots")
            if isinstance(prev_snaps, dict):
                snapshots = dict(prev_snaps)
            prev_sha = existing.get("instructions_sha256")
            if isinstance(prev_sha, str) and prev_sha:
                snap_copy = {k: v for k, v in existing.items() if k != "snapshots"}
                snapshots[prev_sha] = snap_copy

        entry = _proposal_to_dict(proposal)
        entry["snapshots"] = snapshots
        entry["updated_utc"] = _utc_now_iso()
        if idx is not None:
            entries[idx] = entry
        else:
            entries.append(entry)
        return entry

    def register(self, proposal: EmergentSpecialistProposalV1) -> dict[str, Any]:
        """Validate and store a proposal, snapshotting any previous version for rollback."""
        validate_proposal(proposal)
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            if proposal.state == "ACTIVE":
                self._check_active_cap(state, proposal.overlay_id)
            entry = self._upsert_entry_unlocked(state, proposal)
            self._save_unlocked(state)
            return dict(entry)

    def activate(
        self,
        proposal: EmergentSpecialistProposalV1,
        *,
        firewall_receipt: BoundaryFirewallReceipt | None = None,
    ) -> dict[str, Any]:
        """Validate and activate a proposal (transitioning if not already ACTIVE)."""
        if not isinstance(proposal, EmergentSpecialistProposalV1):
            raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
        if proposal.state == "ACTIVE":
            active_proposal = proposal
            if firewall_receipt is not None:
                if not firewall_receipt.allowed:
                    raise OverlayValidationError(
                        "Cannot activate with rejected firewall receipt: "
                        + "; ".join(firewall_receipt.violations)
                    )
                active_proposal = replace(
                    proposal,
                    boundary_firewall_receipt_sha256=firewall_receipt.receipt_sha256,
                )
            validate_proposal(active_proposal)
        else:
            active_proposal = transition_proposal(
                proposal,
                "ACTIVE",
                firewall_receipt=firewall_receipt,
            )

        with file_lock(self.registry_path):
            state = self._load_unlocked()
            self._check_active_cap(state, active_proposal.overlay_id)
            entry = self._upsert_entry_unlocked(state, active_proposal)
            self._save_unlocked(state)
            return dict(entry)

    def transition(
        self,
        overlay_id: str,
        new_state: str,
        *,
        firewall_receipt: BoundaryFirewallReceipt | None = None,
        reason: str | None = None,
        expiry_utc: str | None = None,
    ) -> dict[str, Any]:
        """Transition a registered overlay to a new lifecycle state atomically."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")
            existing = state["emergent_overlays"][idx]

            current = _dict_to_proposal(existing)
            updated = transition_proposal(
                current,
                new_state,
                firewall_receipt=firewall_receipt,
                reason=reason,
                expiry_utc=expiry_utc,
            )
            if updated.state == "ACTIVE":
                self._check_active_cap(state, overlay_id)

            entry = self._upsert_entry_unlocked(state, updated)
            self._save_unlocked(state)
            return dict(entry)

    def rollback(self, overlay_id: str) -> dict[str, Any]:
        """Atomically restore the snapshot matching parent_overlay_sha256."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")
            existing = state["emergent_overlays"][idx]

            parent_sha = existing.get("parent_overlay_sha256", "")
            snapshots = existing.get("snapshots")
            if (
                not isinstance(parent_sha, str)
                or not parent_sha
                or not isinstance(snapshots, dict)
                or parent_sha not in snapshots
            ):
                raise OverlayValidationError(
                    f"No rollback snapshot found for overlay {overlay_id!r} "
                    f"matching parent_overlay_sha256={parent_sha!r}"
                )

            restored = dict(snapshots[parent_sha])
            if restored.get("state") == "ACTIVE":
                self._check_active_cap(state, overlay_id)
            restored["snapshots"] = dict(snapshots)
            restored["updated_utc"] = _utc_now_iso()
            state["emergent_overlays"][idx] = restored
            self._save_unlocked(state)
            return dict(restored)

    def list_active(self) -> list[dict[str, Any]]:
        """Return all registered overlays currently in ACTIVE state."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            return [
                dict(entry)
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") == "ACTIVE"
            ]

    def get(self, overlay_id: str) -> dict[str, Any] | None:
        """Return a registered overlay entry by overlay_id, or None if missing."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                return None
            return dict(state["emergent_overlays"][idx])

    def sync_overlays_jsonl(self, overlays_jsonl_path: str | Path) -> Path:
        """Atomically export active/candidate overlay entries to a sorted JSONL file."""
        target = Path(overlays_jsonl_path)
        state_priority = {
            "ACTIVE": 0,
            "QUALIFIED": 1,
            "SHADOW_EVAL": 2,
            "REFINED": 3,
            "PROPOSED": 4,
        }
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            rows = [
                {k: v for k, v in entry.items() if k != "snapshots"}
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") in state_priority
            ]
        rows.sort(
            key=lambda r: (
                state_priority.get(str(r.get("state", "")), 99),
                str(r.get("overlay_id", "")),
            )
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(
            json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
            for row in rows
        )
        with file_lock(target):
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target.name}.",
                suffix=".tmp",
                dir=str(target.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return target
