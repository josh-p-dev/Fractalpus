"""Lossless Shift-Handoff Fidelity Verifier (EM-2 #5764).

Deterministic, pure-Python 3.10+ stdlib verifier that compares an outgoing
``SHIFT_HANDOFF.json`` state against an incoming Shift N+1 arrival state to
detect silent continuity drift:

1. Dropped active Epics (present in outgoing, missing in incoming).
2. Dropped open PRs (present in outgoing, missing in incoming).
3. Stale or mismatched parent/child CID bindings (incoming child still bound
   to a retired parent CID, bound to an unexpected parent CID, or missing an
   expected parent binding).
4. Lost Founder invariants (declared in outgoing, missing in incoming).
"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from fractalpus.epistemic.honesty_ladder_auditor import (
    HONESTY_LADDER_ERROR_CODE,
    audit_honesty_ladder,
    compare_provenance_levels,
)

SCHEMA_VERSION = "HandoffFidelityV1"

_CLOSED_ITEM_STATUSES: frozenset[str] = frozenset(
    {
        "closed",
        "completed",
        "done",
        "merged",
        "archived",
        "retired",
        "cancelled",
        "canceled",
    }
)

_PR_URL_RE = re.compile(r"/pull/(\d+)(?:/|$)")
_ISSUE_NUM_RE = re.compile(r"^#?(\d+)$")
_LEADING_LABEL_NUM_RE = re.compile(r"^(?:epic|pr|issue)\s*#?(\d+)\b", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class FidelityFinding:
    """Single drift or load-error finding detected during fidelity verification."""

    category: str
    severity: str
    item: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity,
            "item": self.item,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class HandoffFidelityReceipt:
    """Deterministic fidelity receipt comparing outgoing vs. incoming handoff state."""

    passed: bool
    status: Literal["PASS", "DRIFT"]
    dropped_epics: list[str]
    dropped_prs: list[str]
    stale_parent_cids: list[dict[str, Any]]
    missing_invariants: list[str]
    findings: list[FidelityFinding]
    summary: str
    schema_version: str = SCHEMA_VERSION
    outgoing_source: str = "<dict>"
    incoming_source: str = "<dict>"
    dropped_leases: list[str] = field(default_factory=list)
    handoff_fidelity_score: float = 1.0
    dropped_constraints: list[str] = field(default_factory=list)
    honesty_violations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def lost_prs(self) -> int:
        return len(self.dropped_prs)

    @property
    def lost_leases(self) -> int:
        return len(self.dropped_leases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "status": self.status,
            "dropped_epics": list(self.dropped_epics),
            "dropped_prs": list(self.dropped_prs),
            "dropped_leases": list(self.dropped_leases),
            "dropped_constraints": list(self.dropped_constraints),
            "honesty_violations": [dict(item) for item in self.honesty_violations],
            "lost_prs": self.lost_prs,
            "lost_leases": self.lost_leases,
            "handoff_fidelity_score": self.handoff_fidelity_score,
            "stale_parent_cids": [dict(item) for item in self.stale_parent_cids],
            "missing_invariants": list(self.missing_invariants),
            "findings": [finding.to_dict() for finding in self.findings],
            "summary": self.summary,
            "outgoing_source": self.outgoing_source,
            "incoming_source": self.incoming_source,
        }


def load_handoff_state(
    source: Mapping[str, Any] | pathlib.Path | str,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Load a handoff state mapping from a dict or JSON file path."""
    if isinstance(source, Mapping):
        return dict(source), "<dict>", None

    path = pathlib.Path(source)
    label = str(path)
    if not path.is_file():
        return None, label, f"file not found: {label}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, label, f"invalid JSON in {label}: {exc}"
    if not isinstance(raw, dict):
        return None, label, f"expected JSON object in {label}, got {type(raw).__name__}"
    return raw, label, None


def _is_item_open(item: Mapping[str, Any]) -> bool:
    if item.get("closed") is True or item.get("merged") is True or item.get("retired") is True:
        return False
    status = str(item.get("status") or item.get("state") or "open").strip().lower()
    return status not in _CLOSED_ITEM_STATUSES


def _normalize_issue_or_pr_id(value: Any, *, allow_pr_url: bool = False) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f"#{value}"
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if allow_pr_url:
            url_match = _PR_URL_RE.search(text)
            if url_match:
                return f"#{url_match.group(1)}"
        num_match = _ISSUE_NUM_RE.match(text)
        if num_match:
            return f"#{num_match.group(1)}"
        label_match = _LEADING_LABEL_NUM_RE.match(text)
        if label_match:
            return f"#{label_match.group(1)}"
        return text
    return None


def _extract_epics(state: Mapping[str, Any]) -> set[str]:
    epics: set[str] = set()
    for key in ("active_epics", "epics", "open_epics"):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, Mapping):
                if not _is_item_open(item):
                    continue
                for id_key in ("number", "epic", "epic_id", "issue", "id", "title"):
                    norm = _normalize_issue_or_pr_id(item.get(id_key))
                    if norm is not None:
                        epics.add(norm)
                        break
            else:
                norm = _normalize_issue_or_pr_id(item)
                if norm is not None:
                    epics.add(norm)
    return epics


def _extract_open_prs(state: Mapping[str, Any]) -> set[str]:
    prs: set[str] = set()
    for key in ("open_prs", "active_prs", "prs", "pull_requests"):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, Mapping):
                if not _is_item_open(item):
                    continue
                for id_key in ("number", "pr", "pr_number", "id", "url"):
                    norm = _normalize_issue_or_pr_id(item.get(id_key), allow_pr_url=True)
                    if norm is not None:
                        prs.add(norm)
                        break
            else:
                norm = _normalize_issue_or_pr_id(item, allow_pr_url=True)
                if norm is not None:
                    prs.add(norm)
    return prs


def _extract_scalar_cid(state: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = state.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_child_parent_bindings(state: Mapping[str, Any]) -> tuple[dict[str, str | None], set[str]]:
    """Extract ``{child_cid: parent_cid | None}`` and active child CIDs from handoff state."""
    bindings: dict[str, str | None] = {}
    active_children: set[str] = set()

    for key in ("cid_bindings", "parent_child_bindings", "bindings"):
        raw = state.get(key)
        if isinstance(raw, Mapping):
            for child_raw, parent_raw in raw.items():
                child_cid = str(child_raw).strip()
                if not child_cid:
                    continue
                parent_cid = str(parent_raw).strip() if isinstance(parent_raw, str) and parent_raw.strip() else None
                bindings[child_cid] = parent_cid
                active_children.add(child_cid)
        elif isinstance(raw, list):
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                if not _is_item_open(item):
                    continue
                child_cid = _extract_scalar_cid(item, ("child_cid", "conversation_id", "cid", "id"))
                if not child_cid:
                    continue
                parent_cid = _extract_scalar_cid(item, ("parent_cid", "parent_conversation_id", "parent"))
                bindings[child_cid] = parent_cid
                active_children.add(child_cid)

    for key in ("active_children", "children", "child_cids"):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                child_cid = item.strip()
                active_children.add(child_cid)
                bindings.setdefault(child_cid, None)
            elif isinstance(item, Mapping):
                if not _is_item_open(item):
                    continue
                child_cid = _extract_scalar_cid(item, ("child_cid", "conversation_id", "cid", "id"))
                if not child_cid:
                    continue
                active_children.add(child_cid)
                parent_cid = _extract_scalar_cid(item, ("parent_cid", "parent_conversation_id", "parent"))
                if parent_cid is not None or child_cid not in bindings:
                    bindings[child_cid] = parent_cid

    return bindings, active_children


def _normalize_invariant_key(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip()).casefold()


def _extract_invariants(state: Mapping[str, Any]) -> dict[str, str]:
    """Return ``{normalized_key: canonical_label}`` for declared Founder invariants."""
    invariants: dict[str, str] = {}
    for key in ("founder_invariants", "invariants", "core_invariants", "hard_invariants"):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            label: str | None = None
            if isinstance(item, str) and item.strip():
                label = _WHITESPACE_RE.sub(" ", item.strip())
            elif isinstance(item, Mapping):
                for field_name in ("id", "name", "key", "rule", "text", "description"):
                    val = item.get(field_name)
                    if isinstance(val, str) and val.strip():
                        label = _WHITESPACE_RE.sub(" ", val.strip())
                        break
            if label is not None:
                norm_key = _normalize_invariant_key(label)
                invariants.setdefault(norm_key, label)
    return invariants


def _extract_active_leases(state: Mapping[str, Any]) -> set[str]:
    """Extract active lease identifiers from handoff state."""
    leases: set[str] = set()
    for key in ("active_leases", "leases", "open_leases"):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, Mapping):
                if not _is_item_open(item):
                    continue
                for id_key in ("lease_id", "id", "resource", "path", "name"):
                    val = item.get(id_key)
                    if isinstance(val, str) and val.strip():
                        leases.add(val.strip())
                        break
            elif isinstance(item, str) and item.strip():
                leases.add(item.strip())
    return leases


def _extract_constraints(state: Mapping[str, Any]) -> dict[str, str]:
    """Return ``{normalized_key: canonical_label}`` for active constraints."""
    constraints: dict[str, str] = {}
    for key in (
        "active_constraints",
        "constraints",
        "hard_constraints",
        "operational_constraints",
    ):
        raw = state.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            label: str | None = None
            if isinstance(item, str) and item.strip():
                label = _WHITESPACE_RE.sub(" ", item.strip())
            elif isinstance(item, Mapping):
                if not _is_item_open(item):
                    continue
                for field_name in ("id", "name", "key", "constraint", "rule", "text", "description"):
                    val = item.get(field_name)
                    if isinstance(val, str) and val.strip():
                        label = _WHITESPACE_RE.sub(" ", val.strip())
                        break
            if label is not None:
                norm_key = _normalize_invariant_key(label)
                constraints.setdefault(norm_key, label)
    return constraints


_UNVERIFIED_MARKERS: frozenset[str] = frozenset(
    {"", "unverified", "hypothesis", "unknown", "unproven", "pending", "none"}
)


def _extract_receipt_level(receipt: Mapping[str, Any]) -> str:
    for key in ("claimed_level", "level", "honesty_level", "verification_level", "provenance_level"):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    if receipt.get("live_verified") is True:
        return "live_verified"
    if receipt.get("integration_verified") is True:
        return "integration_verified"
    if receipt.get("unit_verified") is True:
        return "unit_verified"
    if receipt.get("mock_only") is True or receipt.get("mocked") is True:
        return "mock_only"
    return "unverified"


def _extract_receipt_evidence(receipt: Mapping[str, Any]) -> dict[str, Any]:
    raw_ev = receipt.get("evidence")
    evidence: dict[str, Any] = dict(raw_ev) if isinstance(raw_ev, Mapping) else dict(receipt)
    if "artifacts" not in evidence and isinstance(receipt.get("artifacts"), Sequence) and not isinstance(
        receipt.get("artifacts"), (str, bytes)
    ):
        evidence["artifacts"] = list(receipt["artifacts"])
    return evidence


def _extract_sha384_digests(receipt: Mapping[str, Any], evidence: Mapping[str, Any]) -> set[str]:
    digests: set[str] = set()
    for src in (receipt, evidence):
        for key in ("sha384", "artifact_sha384", "provenance_sha384"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                digests.add(val.strip().lower())
        artifacts = src.get("artifacts")
        if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes)):
            for entry in artifacts:
                if isinstance(entry, Mapping):
                    raw_d = entry.get("sha384")
                    if isinstance(raw_d, str) and raw_d.strip():
                        digests.add(raw_d.strip().lower())
    return digests


def _extract_verification_receipts(
    state: Mapping[str, Any],
) -> dict[str, tuple[str, dict[str, Any], set[str]]]:
    """Extract ``{receipt_id: (claimed_level, evidence, sha384_digests)}``."""
    extracted: dict[str, tuple[str, dict[str, Any], set[str]]] = {}
    for key in (
        "verification_receipts",
        "verification_claims",
        "honesty_receipts",
        "evidence_receipts",
        "receipts",
    ):
        raw = state.get(key)
        if isinstance(raw, Mapping):
            for rec_id_raw, entry in raw.items():
                rec_id = str(rec_id_raw).strip()
                if not rec_id or not isinstance(entry, Mapping):
                    continue
                level = _extract_receipt_level(entry)
                evidence = _extract_receipt_evidence(entry)
                digests = _extract_sha384_digests(entry, evidence)
                extracted[rec_id] = (level, evidence, digests)
        elif isinstance(raw, list):
            for idx, entry in enumerate(raw):
                if not isinstance(entry, Mapping):
                    continue
                rec_id = ""
                for id_key in ("id", "receipt_id", "claim_id", "name", "target", "item"):
                    val = entry.get(id_key)
                    if isinstance(val, str) and val.strip():
                        rec_id = val.strip()
                        break
                if not rec_id:
                    rec_id = f"{key}[{idx}]"
                level = _extract_receipt_level(entry)
                evidence = _extract_receipt_evidence(entry)
                digests = _extract_sha384_digests(entry, evidence)
                extracted[rec_id] = (level, evidence, digests)
    return extracted


def _sort_key_issue(item: str) -> tuple[int, int, str]:
    match = _ISSUE_NUM_RE.match(item)
    if match:
        return (0, int(match.group(1)), item)
    return (1, 0, item)


def verify_handoff_fidelity(
    outgoing: Mapping[str, Any] | pathlib.Path | str,
    incoming: Mapping[str, Any] | pathlib.Path | str,
    *,
    expected_parent_cid: str | None = None,
    retired_parent_cid: str | None = None,
) -> HandoffFidelityReceipt:
    """Compare outgoing Shift N state against incoming Shift N+1 arrival state.

    Returns a deterministic :class:`HandoffFidelityReceipt` classifying any
    dropped Epics, dropped open PRs, stale/mismatched parent CID bindings, or
    lost Founder invariants.
    """
    out_state, out_src, out_err = load_handoff_state(outgoing)
    in_state, in_src, in_err = load_handoff_state(incoming)

    findings: list[FidelityFinding] = []
    if out_err is not None or out_state is None:
        findings.append(
            FidelityFinding(
                category="load_error",
                severity="error",
                item="outgoing",
                message=f"Failed to load outgoing handoff state: {out_err}",
                details={"source": out_src},
            )
        )
    if in_err is not None or in_state is None:
        findings.append(
            FidelityFinding(
                category="load_error",
                severity="error",
                item="incoming",
                message=f"Failed to load incoming arrival state: {in_err}",
                details={"source": in_src},
            )
        )
    if findings:
        return HandoffFidelityReceipt(
            passed=False,
            status="DRIFT",
            dropped_epics=[],
            dropped_prs=[],
            stale_parent_cids=[],
            missing_invariants=[],
            findings=findings,
            summary=f"Handoff fidelity check failed to load input state ({len(findings)} error(s)).",
            outgoing_source=out_src,
            incoming_source=in_src,
        )

    assert out_state is not None and in_state is not None

    # 1. Dropped active Epics
    out_epics = _extract_epics(out_state)
    in_epics = _extract_epics(in_state)
    dropped_epics = sorted(out_epics - in_epics, key=_sort_key_issue)
    for epic in dropped_epics:
        findings.append(
            FidelityFinding(
                category="dropped_epic",
                severity="error",
                item=epic,
                message=f"Active Epic {epic} present in outgoing handoff is missing in incoming arrival state.",
                details={"epic": epic},
            )
        )

    # 2. Dropped open PRs
    out_prs = _extract_open_prs(out_state)
    in_prs = _extract_open_prs(in_state)
    dropped_prs = sorted(out_prs - in_prs, key=_sort_key_issue)
    for pr in dropped_prs:
        findings.append(
            FidelityFinding(
                category="dropped_pr",
                severity="error",
                item=pr,
                message=f"Open PR {pr} present in outgoing handoff is missing in incoming arrival state.",
                details={"pr": pr},
            )
        )

    # 3. Stale / mismatched / missing parent CID bindings
    resolved_retired = (
        retired_parent_cid.strip()
        if isinstance(retired_parent_cid, str) and retired_parent_cid.strip()
        else _extract_scalar_cid(
            out_state,
            ("parent_cid", "outgoing_cid", "shift_cid", "from_cid", "conversation_id"),
        )
        or _extract_scalar_cid(in_state, ("previous_parent_cid", "retired_parent_cid", "from_cid"))
    )
    resolved_expected = (
        expected_parent_cid.strip()
        if isinstance(expected_parent_cid, str) and expected_parent_cid.strip()
        else _extract_scalar_cid(
            in_state,
            ("parent_cid", "current_cid", "shift_cid", "conversation_id"),
        )
        or _extract_scalar_cid(
            out_state,
            ("next_parent_cid", "incoming_cid", "to_cid", "target_parent_cid"),
        )
    )

    out_bindings, out_children = _extract_child_parent_bindings(out_state)
    in_bindings, in_children = _extract_child_parent_bindings(in_state)

    stale_parent_cids: list[dict[str, Any]] = []
    all_checked_children = sorted(out_children | in_children)
    for child_cid in all_checked_children:
        in_present = child_cid in in_children
        observed_parent = in_bindings.get(child_cid)
        out_had_binding = child_cid in out_bindings and out_bindings.get(child_cid) is not None

        reason: str | None = None
        if not in_present:
            reason = "missing_child_binding"
        elif (
            observed_parent is not None
            and resolved_retired is not None
            and observed_parent == resolved_retired
            and (resolved_expected is None or resolved_retired != resolved_expected)
        ):
            reason = "stale_retired_parent_cid"
        elif (
            resolved_expected is not None
            and observed_parent is not None
            and observed_parent != resolved_expected
        ):
            reason = "mismatched_parent_cid"
        elif (
            observed_parent is None
            and (resolved_expected is not None or out_had_binding)
            and (child_cid in out_children or out_had_binding)
        ):
            reason = "missing_parent_cid_binding"

        if reason is not None:
            record = {
                "child_cid": child_cid,
                "observed_parent_cid": observed_parent,
                "expected_parent_cid": resolved_expected,
                "retired_parent_cid": resolved_retired,
                "reason": reason,
            }
            stale_parent_cids.append(record)
            findings.append(
                FidelityFinding(
                    category="stale_parent_cid",
                    severity="error",
                    item=child_cid,
                    message=(
                        f"Child CID {child_cid} parent binding drift ({reason}): "
                        f"observed={observed_parent!r}, expected={resolved_expected!r}."
                    ),
                    details=record,
                )
            )

    # 4. Dropped active leases
    out_leases = _extract_active_leases(out_state)
    in_leases = _extract_active_leases(in_state)
    dropped_leases = sorted(out_leases - in_leases)
    for lease in dropped_leases:
        findings.append(
            FidelityFinding(
                category="dropped_lease",
                severity="error",
                item=lease,
                message=f"Active lease {lease!r} present in outgoing handoff is missing in incoming arrival state.",
                details={"lease": lease},
            )
        )

    # 5. Lost Founder invariants
    out_invariants = _extract_invariants(out_state)
    in_invariants = _extract_invariants(in_state)
    missing_invariants = sorted(
        label for norm_key, label in out_invariants.items() if norm_key not in in_invariants
    )
    for invariant in missing_invariants:
        findings.append(
            FidelityFinding(
                category="missing_invariant",
                severity="error",
                item=invariant,
                message=f"Founder invariant {invariant!r} declared in outgoing handoff is missing in incoming state.",
                details={"invariant": invariant},
            )
        )

    # 6. Dropped active constraints
    out_constraints = _extract_constraints(out_state)
    in_constraints = _extract_constraints(in_state)
    dropped_constraints = sorted(
        label for norm_key, label in out_constraints.items() if norm_key not in in_constraints
    )
    for constraint in dropped_constraints:
        findings.append(
            FidelityFinding(
                category="dropped_constraint",
                severity="error",
                item=constraint,
                message=(
                    f"Active constraint {constraint!r} declared in outgoing handoff "
                    "is missing in incoming state."
                ),
                details={"constraint": constraint},
            )
        )

    # 7. Honesty Ladder & SHA-384 provenance cross-check on verification receipts
    out_receipts = _extract_verification_receipts(out_state)
    in_receipts = _extract_verification_receipts(in_state)
    honesty_violations: list[dict[str, Any]] = []
    violated_receipt_ids: set[str] = set()

    for rec_id in sorted(in_receipts):
        in_level, in_evidence, in_digests = in_receipts[rec_id]
        if rec_id in out_receipts:
            out_level, _out_evidence, out_digests = out_receipts[rec_id]
            is_inflation, inflation_reason = compare_provenance_levels(out_level, in_level)
            if is_inflation:
                record = {
                    "receipt_id": rec_id,
                    "error_code": HONESTY_LADDER_ERROR_CODE,
                    "reason": "evidence_tier_inflation",
                    "outgoing_level": out_level,
                    "incoming_level": in_level,
                    "message": inflation_reason,
                }
                honesty_violations.append(record)
                violated_receipt_ids.add(rec_id)
                findings.append(
                    FidelityFinding(
                        category="evidence_tier_inflation",
                        severity="error",
                        item=rec_id,
                        message=(
                            f"Verification receipt {rec_id!r} inflated across handoff: "
                            f"{inflation_reason}."
                        ),
                        details=record,
                    )
                )

            if out_digests:
                missing_sha384 = sorted(out_digests - in_digests)
                if missing_sha384:
                    record = {
                        "receipt_id": rec_id,
                        "error_code": HONESTY_LADDER_ERROR_CODE,
                        "reason": "stripped_sha384_provenance",
                        "outgoing_sha384": sorted(out_digests),
                        "incoming_sha384": sorted(in_digests),
                        "missing_sha384": missing_sha384,
                    }
                    honesty_violations.append(record)
                    violated_receipt_ids.add(rec_id)
                    findings.append(
                        FidelityFinding(
                            category="stripped_sha384_provenance",
                            severity="error",
                            item=rec_id,
                            message=(
                                f"Verification receipt {rec_id!r} stripped SHA-384 provenance "
                                f"during handoff ({len(missing_sha384)} digest(s) lost)."
                            ),
                            details=record,
                        )
                    )

        if in_level not in _UNVERIFIED_MARKERS:
            audit_result = audit_honesty_ladder(
                in_level,
                in_evidence,
                raise_on_violation=False,
            )
            if not audit_result.honesty_ok:
                record = {
                    "receipt_id": rec_id,
                    "error_code": audit_result.error_code or HONESTY_LADDER_ERROR_CODE,
                    "reason": "honesty_ladder_violation",
                    "claimed_level": audit_result.claimed_level,
                    "classified_level": audit_result.classified_level,
                    "violations": list(audit_result.violations),
                }
                honesty_violations.append(record)
                violated_receipt_ids.add(rec_id)
                findings.append(
                    FidelityFinding(
                        category="honesty_ladder_violation",
                        severity="error",
                        item=rec_id,
                        message=(
                            f"Verification receipt {rec_id!r} failed Honesty Ladder audit "
                            f"({audit_result.claimed_level!r} vs {audit_result.classified_level!r}): "
                            f"{'; '.join(audit_result.violations)}"
                        ),
                        details=record,
                    )
                )

    total_tracked = (
        len(out_epics)
        + len(out_prs)
        + len(out_children)
        + len(out_leases)
        + len(out_invariants)
        + len(out_constraints)
        + len(out_receipts)
    )
    total_lost = (
        len(dropped_epics)
        + len(dropped_prs)
        + len(stale_parent_cids)
        + len(dropped_leases)
        + len(missing_invariants)
        + len(dropped_constraints)
        + len(violated_receipt_ids)
    )
    if total_tracked == 0:
        handoff_fidelity_score = 1.0 if len(findings) == 0 else 0.0
    else:
        handoff_fidelity_score = max(
            0.0,
            round((total_tracked - min(total_tracked, total_lost)) / total_tracked, 6),
        )
    if findings and handoff_fidelity_score >= 1.0:
        handoff_fidelity_score = 0.0

    passed = len(findings) == 0
    status: Literal["PASS", "DRIFT"] = "PASS" if passed else "DRIFT"
    if passed:
        summary = (
            "Lossless shift handoff fidelity verified: "
            f"{len(out_epics)} epic(s), {len(out_prs)} PR(s), "
            f"{len(out_leases)} lease(s), "
            f"{len(out_children)} child binding(s), {len(out_invariants)} invariant(s), "
            f"{len(out_constraints)} constraint(s), and {len(in_receipts)} receipt(s) preserved."
        )
    else:
        parts: list[str] = []
        if dropped_epics:
            parts.append(f"{len(dropped_epics)} dropped epic(s)")
        if dropped_prs:
            parts.append(f"{len(dropped_prs)} dropped PR(s)")
        if dropped_leases:
            parts.append(f"{len(dropped_leases)} dropped lease(s)")
        if stale_parent_cids:
            parts.append(f"{len(stale_parent_cids)} stale/mismatched parent CID binding(s)")
        if missing_invariants:
            parts.append(f"{len(missing_invariants)} missing Founder invariant(s)")
        if dropped_constraints:
            parts.append(f"{len(dropped_constraints)} dropped active constraint(s)")
        if honesty_violations:
            parts.append(f"{len(honesty_violations)} honesty/provenance violation(s)")
        summary = f"Shift handoff fidelity DRIFT detected: {', '.join(parts)}."

    return HandoffFidelityReceipt(
        passed=passed,
        status=status,
        dropped_epics=dropped_epics,
        dropped_prs=dropped_prs,
        dropped_leases=dropped_leases,
        dropped_constraints=dropped_constraints,
        honesty_violations=honesty_violations,
        handoff_fidelity_score=handoff_fidelity_score,
        stale_parent_cids=stale_parent_cids,
        missing_invariants=missing_invariants,
        findings=findings,
        summary=summary,
        outgoing_source=out_src,
        incoming_source=in_src,
    )


@dataclass(frozen=True)
class EmpiricalFidelityReport:
    """Empirical verbatim, child-CID, and PR fidelity verification report."""

    passed: bool
    verbatim_total: int
    verbatim_preserved: int
    missing_verbatim_steps: list[Any]
    expected_child_cids: list[str]
    missing_child_cids: list[str]
    expected_prs: list[str]
    missing_prs: list[str]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "verbatim_total": self.verbatim_total,
            "verbatim_preserved": self.verbatim_preserved,
            "missing_verbatim_steps": list(self.missing_verbatim_steps),
            "expected_child_cids": list(self.expected_child_cids),
            "missing_child_cids": list(self.missing_child_cids),
            "expected_prs": list(self.expected_prs),
            "missing_prs": list(self.missing_prs),
            "summary": self.summary,
        }


class HandoffFidelityVerifier:
    """Empirical verifier for rendered handoff markdown against harvested session truth.

    Checks three concrete invariants without hardcoded ``True`` assumptions:
    1. Every verbatim user directive appears in ``handoff_markdown``.
    2. Every expected active child CID appears in ``handoff_markdown`` or ``handoff_payload``.
    3. Every expected open PR reference appears in ``handoff_markdown`` or ``handoff_payload``.
    """

    def verify(
        self,
        *,
        s0: Mapping[str, Any],
        handoff_markdown: str,
        expected_child_cids: list[str] | set[str] | None = None,
        expected_prs: list[str] | set[str] | None = None,
    ) -> EmpiricalFidelityReport:
        turns = s0.get("verbatim_user_turns") or []
        verbatim_total = len(turns)
        verbatim_preserved = 0
        missing_steps: list[Any] = []
        for turn in turns:
            text = str(turn.get("text") or "")
            if not text or text in handoff_markdown:
                verbatim_preserved += 1
            else:
                missing_steps.append(turn.get("step_index"))

        cids_to_check = sorted(
            {
                str(c).strip()
                for c in (
                    expected_child_cids
                    if expected_child_cids is not None
                    else (s0.get("active_child_cids") or [])
                )
                if str(c).strip()
            }
        )
        missing_cids = [cid for cid in cids_to_check if cid not in handoff_markdown]

        prs_to_check = sorted(
            {
                str(p).strip()
                for p in (expected_prs or [])
                if str(p).strip()
            }
        )
        missing_prs = [pr for pr in prs_to_check if pr not in handoff_markdown]

        passed = not missing_steps and not missing_cids and not missing_prs
        if passed:
            summary = (
                f"Empirical fidelity PASS: {verbatim_preserved}/{verbatim_total} verbatim turns, "
                f"{len(cids_to_check)} child CID(s), {len(prs_to_check)} PR(s) verified."
            )
        else:
            parts: list[str] = []
            if missing_steps:
                parts.append(f"{len(missing_steps)} missing verbatim turn(s)")
            if missing_cids:
                parts.append(f"{len(missing_cids)} missing child CID(s)")
            if missing_prs:
                parts.append(f"{len(missing_prs)} missing PR(s)")
            summary = f"Empirical fidelity FAIL: {', '.join(parts)}."

        return EmpiricalFidelityReport(
            passed=passed,
            verbatim_total=verbatim_total,
            verbatim_preserved=verbatim_preserved,
            missing_verbatim_steps=missing_steps,
            expected_child_cids=cids_to_check,
            missing_child_cids=missing_cids,
            expected_prs=prs_to_check,
            missing_prs=missing_prs,
            summary=summary,
        )

