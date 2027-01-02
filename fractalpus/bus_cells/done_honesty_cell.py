"""DONE.json honesty ladder, telemetry, and Astra pass-1 validation helpers."""
from __future__ import annotations

import json
import os
import pathlib
import re
from datetime import datetime, timezone
from typing import Any

from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json
from fractalpus.honesty_ladder import classify_receipt as _classify_honesty_receipt
from fractalpus.supervisor.cards import _read_json_dict_quiet

from ._shared import (
    VALID_DELEGATION_MODES,
    VALID_VERIFICATION_TIERS,
    get_org_bus,
)
from .federated_tablet_and_qa_cell import validate_done_multimodal_qa_artifacts


def _read_done_json_bom_safe(path: pathlib.Path) -> dict[str, Any] | None:
    """Read a DONE.json file as a dict, tolerating a leading UTF-8 BOM."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    organ_id = "fractalpus.bus_cells.done_honesty_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _validate_l3_telemetry_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional L3 delegation telemetry fields in DONE.json."""
    errs: list[str] = []
    for key in ("l3_children_count", "l3_subagents_count"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errs.append(f"invalid_{key}:{val!r}")
    if (
        "independent_verifier_used" in data
        and data["independent_verifier_used"] is not None
        and not isinstance(data["independent_verifier_used"], bool)
    ):
        errs.append(f"invalid_independent_verifier_used:{data['independent_verifier_used']!r}")
    if "delegation_mode" in data and data["delegation_mode"] is not None:
        dm = data["delegation_mode"]
        if not isinstance(dm, str) or not dm.strip() or dm.strip() not in VALID_DELEGATION_MODES:
            allowed_dm = ", ".join(sorted(VALID_DELEGATION_MODES))
            errs.append(f"invalid_delegation_mode:{dm!r} (allowed: {allowed_dm})")
    return errs


_VALID_OBJECTIVE_STATUSES: frozenset[str] = frozenset({"complete", "partial", "blocked"})
_LIVE_CLAIMED_TIERS: frozenset[str] = frozenset(
    {"live_verified", "live-run", "experientially_evaluated", "human_accepted"}
)


def _is_operational_preflight_only(data: dict[str, Any]) -> bool:
    """Return True when cited evidence is strictly operational SmartScript preflight exit_code == 0."""
    receipts = data.get("receipts")
    if isinstance(receipts, dict):
        # Explicit outcome verification clears the preflight-only flag.
        if receipts.get("outcome_verified") is True or data.get("outcome_verified") is True:
            return False
        ss_flag = (
            receipts.get("operational_only") is True
            or receipts.get("kind") in {"smartscript_preflight", "operational_preflight"}
            or (
                receipts.get("operational_ok") is True
                and receipts.get("outcome_verified") is False
            )
        )
        if ss_flag:
            return True
    if isinstance(receipts, list) and receipts:
        if data.get("outcome_verified") is True:
            return False
        all_preflight = True
        for item in receipts:
            if not isinstance(item, dict):
                all_preflight = False
                break
            is_pf = (
                item.get("outcome_verified") is False
                or item.get("operational_only") is True
                or item.get("kind") in {"smartscript_preflight", "operational_preflight"}
            )
            if not is_pf:
                all_preflight = False
                break
        if all_preflight:
            return True
    if data.get("operational_ok") is True and data.get("outcome_verified") is False:
        return True
    return False


def _validate_objective_status_fields(data: dict[str, Any]) -> list[str]:
    """Validate ``objective_status`` and ``unverified_remaining`` invariants."""
    errs: list[str] = []
    obj_status: str | None = None
    if "objective_status" in data and data["objective_status"] is not None:
        raw_os = data["objective_status"]
        if not isinstance(raw_os, str) or raw_os.strip().lower() not in _VALID_OBJECTIVE_STATUSES:
            allowed_os = ", ".join(sorted(_VALID_OBJECTIVE_STATUSES))
            errs.append(f"invalid_objective_status:{raw_os!r} (allowed: {allowed_os})")
        else:
            obj_status = raw_os.strip().lower()

    unverified_items: list[str] = []
    if "unverified_remaining" in data and data["unverified_remaining"] is not None:
        raw_ur = data["unverified_remaining"]
        if not isinstance(raw_ur, list):
            errs.append("invalid_unverified_remaining:must_be_list")
        else:
            unverified_items = [str(item).strip() for item in raw_ur if _is_nonempty_str(item)]

    raw_vt = data.get("verification_tier")
    vt_norm = raw_vt.strip().lower() if isinstance(raw_vt, str) else ""
    claims_complete_or_live = (
        obj_status == "complete"
        or vt_norm in _LIVE_CLAIMED_TIERS
        or data.get("live_verified") is True
    )
    if claims_complete_or_live and unverified_items:
        errs.append(f"objective_complete_with_unverified_remaining:{len(unverified_items)}")
    if claims_complete_or_live and _is_operational_preflight_only(data):
        errs.append("objective_complete_operational_preflight_only")
    return errs


def _validate_honesty_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional v1.2.0 DONE.json honesty ladder and capability-accounting fields."""
    errs: list[str] = []
    if "verification_tier" in data and data["verification_tier"] is not None:
        vt = data["verification_tier"]
        if not isinstance(vt, str) or vt.strip().lower() not in VALID_VERIFICATION_TIERS:
            allowed_vt = ", ".join(sorted(VALID_VERIFICATION_TIERS))
            errs.append(f"invalid_verification_tier:{vt!r} (allowed: {allowed_vt})")
    if (
        "activated_live" in data
        and data["activated_live"] is not None
        and not isinstance(data["activated_live"], bool)
    ):
        errs.append(f"invalid_activated_live:{data['activated_live']!r}")
    errs.extend(_validate_objective_status_fields(data))
    if "capability_accounting" in data and data["capability_accounting"] is not None:
        ca = data["capability_accounting"]
        if not isinstance(ca, list):
            errs.append("invalid_capability_accounting:must_be_list")
        else:
            for idx, item in enumerate(ca):
                if not isinstance(item, dict):
                    errs.append(f"invalid_capability_accounting[{idx}]:must_be_object")
                    continue
                if not _is_nonempty_str(item.get("removed_capability")):
                    errs.append(f"invalid_capability_accounting[{idx}]:missing_removed_capability")
                has_new_home = _is_nonempty_str(item.get("new_home"))
                has_retired = _is_nonempty_str(item.get("retired_reason"))
                if not (has_new_home or has_retired):
                    errs.append(
                        f"invalid_capability_accounting[{idx}]:requires_new_home_or_retired_reason"
                    )
    decision_eval, dec_errs = _evaluate_done_decision_effects(data)
    errs.extend(dec_errs)
    if decision_eval is not None and decision_eval.get("downgraded"):
        errs.append(
            "decision_effect_self_certified_rejected:"
            f"claimed={decision_eval.get('claimed_state')},"
            f"effective={decision_eval.get('effective_state')},"
            f"failures={','.join(decision_eval.get('gate_failures') or ())}"
        )
    return errs


_DECISION_KEYS = (
    "decision_contract",
    "decision_effect",
    "decision_contracts",
    "decision_effects",
    "operational_state",
    "decision_state",
    "claimed_state",
    "decision_effect_state",
    "operational_credit",
)


def _evaluate_done_decision_effects(
    data: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Evaluate DecisionContractV1/DecisionEffectV1 fields if declared in DONE.json."""
    if not any(k in data and data[k] is not None for k in _DECISION_KEYS):
        return None, []
    errs: list[str] = []
    contract = data.get("decision_contract")
    effect = data.get("decision_effect")
    if contract is not None and not isinstance(contract, dict):
        errs.append("invalid_decision_contract:must_be_object")
        contract = None
    if effect is not None and not isinstance(effect, dict):
        errs.append("invalid_decision_effect:must_be_object")
        effect = None
    from fractalpus.effective_work import evaluate_decision_effect_gates

    raw_credit = data.get("operational_credit")
    claimed_credit = (
        float(raw_credit)
        if not isinstance(raw_credit, bool) and isinstance(raw_credit, (int, float))
        else 0.0
    )
    items: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
    if contract is not None or effect is not None:
        items.append((contract, effect))

    raw_contracts = data.get("decision_contracts")
    raw_effects = data.get("decision_effects")
    c_list: list[dict[str, Any]] = []
    e_list: list[dict[str, Any]] = []
    if raw_contracts is not None:
        if not isinstance(raw_contracts, list):
            errs.append("invalid_decision_contracts:must_be_list")
        else:
            for idx, entry in enumerate(raw_contracts):
                if not isinstance(entry, dict):
                    errs.append(f"invalid_decision_contracts[{idx}]:must_be_object")
                else:
                    c_list.append(entry)
    if raw_effects is not None:
        if not isinstance(raw_effects, list):
            errs.append("invalid_decision_effects:must_be_list")
        else:
            for idx, entry in enumerate(raw_effects):
                if not isinstance(entry, dict):
                    errs.append(f"invalid_decision_effects[{idx}]:must_be_object")
                else:
                    e_list.append(entry)

    if c_list or e_list:
        matched_c: set[int] = set()
        for e_entry in e_list:
            e_key = (
                str(e_entry.get("producer_id") or e_entry.get("organ_id") or "").strip(),
                str(e_entry.get("identified_consumer") or e_entry.get("consumer_id") or e_entry.get("consumer") or "").strip(),
            )
            pair_c: dict[str, Any] | None = None
            for ci, c_entry in enumerate(c_list):
                if ci in matched_c:
                    continue
                c_key = (
                    str(c_entry.get("producer_id") or c_entry.get("organ_id") or "").strip(),
                    str(c_entry.get("identified_consumer") or c_entry.get("consumer_id") or c_entry.get("consumer") or "").strip(),
                )
                if (e_key[0] and e_key[0] == c_key[0]) or (len(c_list) == 1 and len(e_list) == 1):
                    pair_c = c_entry
                    matched_c.add(ci)
                    break
            items.append((pair_c, e_entry))
        for ci, c_entry in enumerate(c_list):
            if ci not in matched_c:
                items.append((c_entry, None))
    if not items:
        items.append((None, None))

    primary: dict[str, Any] | None = None
    for idx, (c_item, e_item) in enumerate(items):
        res = evaluate_decision_effect_gates(data, contract=c_item, effect=e_item)
        if primary is None or (res["downgraded"] and not primary["downgraded"]):
            primary = res
        if idx > 0 and res["downgraded"]:
            errs.append(
                f"decision_effects[{idx}]_self_certified_rejected:"
                f"claimed={res['claimed_state']},effective={res['effective_state']},"
                f"failures={','.join(res['gate_failures'])}"
            )
    if (
        primary is not None
        and claimed_credit > 0.0
        and primary["operational_credit"] == 0.0
        and not primary["downgraded"]
    ):
        errs.append(
            "operational_credit_rejected:"
            f"claimed={claimed_credit},effective={primary['effective_state']},"
            f"failures={','.join(primary['gate_failures'])}"
        )
    return primary, errs


_SIGNAL_RECEIPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_sha", re.compile(r"(?<![A-Za-z0-9])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}(?![A-Za-z0-9])")),
    ("diff_stat", re.compile(r"\b\d+\s+files?\s+changed\b|\binsertions?\(\+\)|\bdeletions?\(-\)", re.IGNORECASE)),
    ("test_output", re.compile(r"\b\d+\s+passed\b|\bpytest\b|\bPASS:|command exited|\bRan\s+\d+\s+tests?\b", re.IGNORECASE)),
    ("exit_code", re.compile(r"\bexit(?:ed)?(?:\s+(?:with\s+)?code)?\s*[=:]?\s*\d+\b|\brc\s*=\s*\d+\b", re.IGNORECASE)),
    (
        "artifact_path",
        re.compile(
            r"(?:\.json|\.py|\.md|\.toml|\.yml|\.yaml|\.sh|\.ps1)\b(?::\d+|#L\d+)?|file://|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+",
            re.IGNORECASE,
        ),
    ),
)
_THEATER_PROSE_RE = re.compile(
    r"\b(?:successfully completed|seamlessly|excited to|thrilled to|flawless(?:ly)?|"
    r"100%\s+done|everything looks great|comprehensive solution|robust and scalable|"
    r"mission accomplished|rock[- ]solid|effortlessly)\b",
    re.IGNORECASE,
)
_RUNTIME_PATH_HINT_RE = re.compile(
    r"(?:^|[/\\])(?:scripts|hooks|src|bin)[/\\]|(?:\.py|\.sh|\.ps1|\.js|\.ts)\b|\bcli\b",
    re.IGNORECASE,
)


def _inspect_deliverable_signal_first(deliv_path: pathlib.Path | None) -> dict[str, Any]:
    """Check leading 25 non-empty lines of deliverable.md for primary tool receipts."""
    if deliv_path is None or not deliv_path.is_file():
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    try:
        text = deliv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    leading = [ln.strip() for ln in text.splitlines() if ln.strip()][:25]
    if not leading:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    sample = "\n".join(leading)
    categories = [name for name, pat in _SIGNAL_RECEIPT_PATTERNS if pat.search(sample)]
    theater_hits = sorted({m.group(0).lower() for m in _THEATER_PROSE_RE.finditer(sample)})
    return {
        "signal_first": len(categories) > 0,
        "receipt_categories": categories,
        "theater_hits": theater_hits,
    }


def _collect_runtime_path_hints(data: dict[str, Any], sibling_card: pathlib.Path) -> list[str]:
    hints: list[str] = []
    for key in ("files_changed", "changed_files", "owned_globs", "sniper_files"):
        vals = data.get(key)
        if isinstance(vals, list):
            for v in vals:
                if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                    hints.append(str(v))
    if sibling_card.is_file():
        card = _read_json_dict_quiet(sibling_card)
        if card is not None:
            for key in ("owned_globs", "sniper_files"):
                vals = card.get(key)
                if isinstance(vals, list):
                    for v in vals:
                        if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                            hints.append(str(v))
    return list(dict.fromkeys(hints))


def _resolve_merkle_ledger_path(
    path: pathlib.Path,
    data: dict[str, Any],
) -> pathlib.Path | None:
    """Resolve the Merkle provenance ledger path in deterministic priority order."""
    candidates: list[pathlib.Path] = []
    explicit = data.get("merkle_provenance_path")
    if _is_nonempty_str(explicit):
        candidates.append(pathlib.Path(str(explicit).strip()))
    candidates.append(path.parent / ".ops" / "merkle_provenance.jsonl")
    sibling_card = path.parent / "pcp_card.json"
    if sibling_card.is_file():
        card = _read_json_dict_quiet(sibling_card)
        if card is not None and _is_nonempty_str(card.get("workspace_root")):
            candidates.append(
                pathlib.Path(str(card["workspace_root"]).strip())
                / ".ops"
                / "merkle_provenance.jsonl"
            )
    candidates.append(pathlib.Path.cwd() / ".ops" / "merkle_provenance.jsonl")

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate
    return None


def _assess_merkle_provenance(
    path: pathlib.Path,
    data: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Verify Merkle provenance ledger if present; fast-exit when absent."""
    ledger_path = _resolve_merkle_ledger_path(path, data)
    if ledger_path is None:
        return (
            {
                "status": "absent",
                "verified": None,
                "path": None,
                "entry_count": 0,
                "merkle_root": None,
            },
            None,
        )
    try:
        from fractalpus.merkle_provenance.verifier import verify_ledger_file
    except Exception as exc:  # noqa: BLE001
        return (
            {
                "status": "unavailable",
                "verified": None,
                "path": str(ledger_path),
                "entry_count": 0,
                "merkle_root": None,
                "reason": f"verifier_import_failed:{type(exc).__name__}",
            },
            None,
        )

    try:
        audit = verify_ledger_file(ledger_path)
    except Exception as exc:  # noqa: BLE001
        reason = f"verifier_error:{type(exc).__name__}: {exc}"
        return (
            {
                "status": "tampered",
                "verified": False,
                "path": str(ledger_path),
                "entry_count": 0,
                "merkle_root": None,
                "failure_seq": None,
                "reason": reason,
                "error": reason,
            },
            f"merkle_provenance verification failed (failure_seq=None): {reason}",
        )

    if audit.valid:
        return (
            {
                "status": "verified",
                "verified": True,
                "path": str(ledger_path),
                "entry_count": audit.entry_count,
                "merkle_root": audit.merkle_root,
                "reason": audit.reason,
            },
            None,
        )

    warning = (
        f"merkle_provenance verification failed "
        f"(failure_seq={audit.failure_seq}): {audit.reason}"
    )
    return (
        {
            "status": "tampered",
            "verified": False,
            "path": str(ledger_path),
            "entry_count": audit.entry_count,
            "merkle_root": audit.merkle_root,
            "failure_seq": audit.failure_seq,
            "reason": audit.reason,
            "error": audit.reason,
        },
        warning,
    )


def _extract_optional_probability(mapping: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if 0.0 <= fval <= 1.0:
            return fval
    return None


def _extract_optional_bool(mapping: dict[str, Any], keys: tuple[str, ...]) -> bool | None:
    for key in keys:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
    return None


def _assess_epistemic_calibration(data: dict[str, Any]) -> dict[str, Any]:
    """Compute Brier score and ColMAD weight when confidence & outcome are provided."""
    cal_dict = data.get("calibration") if isinstance(data.get("calibration"), dict) else {}
    confidence = _extract_optional_probability(cal_dict, ("confidence", "predicted_prob"))
    if confidence is None:
        confidence = _extract_optional_probability(data, ("confidence", "predicted_prob"))

    actual_defect = _extract_optional_bool(
        cal_dict, ("actual_defect", "defect_observed", "outcome")
    )
    if actual_defect is None:
        actual_defect = _extract_optional_bool(
            data, ("actual_defect", "defect_observed", "outcome")
        )

    if confidence is None or actual_defect is None:
        return {
            "status": "not_provided",
            "brier_score": None,
            "confidence": None,
            "actual_defect": None,
            "colmad_weight": None,
        }

    try:
        from fractalpus.calibration.brier_tracker import (
            CalibrationOutcome,
            evaluate_persona,
        )
    except Exception:  # noqa: BLE001
        brier = round((confidence - (1.0 if actual_defect else 0.0)) ** 2, 6)
        return {
            "status": "scored",
            "brier_score": brier,
            "confidence": confidence,
            "actual_defect": actual_defect,
            "colmad_weight": None,
        }

    persona_raw = cal_dict.get("persona") or data.get("role") or "agent"
    persona = str(persona_raw).strip() or "agent"
    raw_verdict = str(cal_dict.get("verdict") or "").strip().lower()
    verdict = raw_verdict if raw_verdict in {"pass", "block", "warn"} else (
        "block" if confidence >= 0.5 else "pass"
    )
    raw_ts = data.get("completed_utc")
    ts = (
        str(raw_ts).strip()
        if _is_valid_iso_utc(raw_ts)
        else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    outcome = CalibrationOutcome(
        persona=persona,
        predicted_prob=confidence,
        actual_defect=actual_defect,
        verdict=verdict,
        timestamp_utc=ts,
    )
    report = evaluate_persona(persona, [outcome])
    return {
        "status": "scored",
        "brier_score": report.brier_score,
        "confidence": confidence,
        "actual_defect": actual_defect,
        "colmad_weight": report.colmad_weight,
    }


def _coerce_text_snippet(val: Any) -> str:
    if _is_nonempty_str(val):
        return str(val).strip()
    if isinstance(val, list):
        parts = [str(item).strip() for item in val if _is_nonempty_str(item)]
        return "\n".join(parts)
    if isinstance(val, dict) and val:
        try:
            return json.dumps(val, sort_keys=True)
        except Exception:  # noqa: BLE001
            return str(val)
    return ""


def _assess_dual_blade(
    path: pathlib.Path,
    data: dict[str, Any],
    deliv_path: pathlib.Path | None,
) -> tuple[dict[str, Any], str | None]:
    """Run offline Dual-Blade epistemic scoring against DONE.json fields."""
    plan_parts = [
        _coerce_text_snippet(data.get(k))
        for k in ("summary", "goal", "notes")
    ]
    plan_text = "\n".join(p for p in plan_parts if p)

    review_parts = [
        _coerce_text_snippet(data.get(k))
        for k in ("verification", "evidence", "receipts")
    ]
    if deliv_path is not None and deliv_path.is_file():
        try:
            deliv_text = deliv_path.read_text(encoding="utf-8-sig", errors="replace")
            leading = [ln.strip() for ln in deliv_text.splitlines() if ln.strip()][:25]
            if leading:
                review_parts.append("\n".join(leading))
        except OSError:
            pass
    review_text = "\n".join(r for r in review_parts if r)

    try:
        from fractalpus.calibration.dual_blade_scorer import evaluate_dual_blade
    except Exception as exc:  # noqa: BLE001
        return (
            {
                "verdict": "UNAVAILABLE",
                "passed": None,
                "sandbagging_score": None,
                "rubber_stamp_score": None,
                "nitpick_theater_score": None,
                "findings_count": 0,
                "evaluation_source": f"unavailable:{type(exc).__name__}",
            },
            None,
        )

    outcomes_path = path.parent / ".ops" / "calibration_outcomes.jsonl"
    report = evaluate_dual_blade(
        plan_text,
        review_text,
        live_jev=False,
        outcomes_path=outcomes_path,
        done_payload=data,
    )
    summary = {
        "verdict": report.verdict.value,
        "passed": report.verdict.value == "PASS",
        "sandbagging_score": report.blade_one.sandbagging_score,
        "rubber_stamp_score": report.blade_two.rubber_stamp_score,
        "nitpick_theater_score": report.blade_two.nitpick_theater_score,
        "findings_count": len(report.blade_one.findings) + len(report.blade_two.findings),
        "evaluation_source": report.evaluation_source,
    }
    warning: str | None = None
    if report.verdict.value != "PASS" and (bool(plan_text.strip()) or bool(review_text.strip())):
        warning = (
            f"dual_blade verdict is {report.verdict.value} "
            f"(sandbagging={report.blade_one.sandbagging_score:.2f}, "
            f"rubber_stamp={report.blade_two.rubber_stamp_score:.2f}, "
            f"nitpick_theater={report.blade_two.nitpick_theater_score:.2f})."
        )
    return summary, warning


def _summarize_pr_verify_entry(val: Any) -> dict[str, Any]:
    """Normalize a single pre-PR verification field (pr_verify_receipt, bon_mav, neuro_pbt)."""
    if val is None:
        return {"present": False, "status": "absent"}
    if isinstance(val, bool):
        return {"present": True, "status": "passed" if val else "blocked", "passed": val}
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return {"present": False, "status": "absent"}
        low = s.lower()
        if low in {"pass", "passed", "ok", "verified", "green"}:
            return {"present": True, "status": "passed", "passed": True}
        if low in {"block", "blocked", "fail", "failed", "error", "red"}:
            return {"present": True, "status": "blocked", "passed": False}
        return {"present": True, "status": "present", "receipt": s}
    if isinstance(val, dict):
        if not val:
            return {"present": False, "status": "absent"}
        passed_val = val.get("passed")
        raw_status = str(
            val.get("status") or val.get("verdict") or val.get("outcome") or ""
        ).strip().lower()
        if isinstance(passed_val, bool):
            norm_status = "passed" if passed_val else "blocked"
        elif raw_status in {"pass", "passed", "ok", "verified", "green"}:
            norm_status = "passed"
            passed_val = True
        elif raw_status in {"block", "blocked", "fail", "failed", "error", "red"}:
            norm_status = "blocked"
            passed_val = False
        else:
            norm_status = raw_status or "present"
            passed_val = None
        return {
            "present": True,
            "status": norm_status,
            "passed": passed_val,
        }
    return {"present": True, "status": "present"}


def _assess_pr_verification(data: dict[str, Any]) -> dict[str, Any]:
    """Summarize optional pr_verify_receipt, bon_mav, and neuro_pbt fields in DONE.json."""
    field_names = ("pr_verify_receipt", "bon_mav", "neuro_pbt")
    fields: dict[str, dict[str, Any]] = {
        name: _summarize_pr_verify_entry(data.get(name))
        for name in field_names
    }
    present = [info for info in fields.values() if info["present"]]
    if not present:
        overall = "absent"
    elif any(info["status"] == "blocked" for info in present):
        overall = "blocked"
    elif all(info["status"] == "passed" for info in present):
        overall = "passed"
    else:
        overall = "present"
    return {
        "status": overall,
        "present_count": len(present),
        "fields": fields,
    }


def assess_done_honesty(path: pathlib.Path, data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-fatal honesty ladder warnings and signal_first score for DONE.json."""
    warnings: list[str] = []
    raw_tier = data.get("verification_tier")
    norm_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
    activated_live = data.get("activated_live") if isinstance(data.get("activated_live"), bool) else None
    cap_acct = data.get("capability_accounting") if isinstance(data.get("capability_accounting"), list) else []

    runtime_hints = _collect_runtime_path_hints(data, path.parent / "pcp_card.json")
    if norm_tier == "unit_verified":
        if activated_live is False:
            warnings.append(
                "verification_tier is 'unit_verified' and activated_live is false: live runtime path has not been exercised."
            )
        elif runtime_hints:
            sample = ", ".join(runtime_hints[:3])
            warnings.append(
                f"verification_tier is 'unit_verified' alongside runtime/CLI/hook paths ({sample}): verify live execution before closeout."
            )
        else:
            warnings.append(
                "verification_tier is 'unit_verified': unit checks passed, live end-to-end verification not declared."
            )

    if activated_live is False:
        warnings.append(
            "activated_live is false ('Is it on?'): confirm this change is wired and exercised in a real runtime path."
        )

    deliv_raw = data.get("deliverable_path")
    deliv_path = pathlib.Path(str(deliv_raw)) if _is_nonempty_str(deliv_raw) else None
    sig_info = _inspect_deliverable_signal_first(deliv_path)
    signal_first = sig_info["signal_first"]
    if signal_first is False:
        if sig_info["theater_hits"]:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain celebratory prose "
                f"({', '.join(sig_info['theater_hits'][:3])}) without primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )
        else:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain no primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )

    merkle_info, merkle_warn = _assess_merkle_provenance(path, data)
    if merkle_warn:
        warnings.append(merkle_warn)

    epistemic_cal = _assess_epistemic_calibration(data)
    dual_blade_info, dual_blade_warn = _assess_dual_blade(path, data, deliv_path)
    if dual_blade_warn:
        warnings.append(dual_blade_warn)

    pr_verification = _assess_pr_verification(data)
    multimodal_qa_info = validate_done_multimodal_qa_artifacts(path, data)
    warnings.extend(multimodal_qa_info.get("warnings") or ())
    decision_effect_info, _ = _evaluate_done_decision_effects(data)
    if decision_effect_info is not None and decision_effect_info.get("downgraded"):
        warnings.append(
            "decision_effect downgraded from "
            f"{decision_effect_info.get('claimed_state')} to "
            f"{decision_effect_info.get('effective_state')} (operational_credit=0.0): "
            + ", ".join(decision_effect_info.get("gate_failures") or ())
        )

    honesty_classification = _classify_honesty_receipt(data).to_dict()
    honesty_score = {
        "verification_tier": norm_tier or None,
        "honesty_classification": honesty_classification,
        "activated_live": activated_live,
        "capability_accounting_count": len(cap_acct),
        "signal_first": signal_first,
        "leading_receipt_categories": sig_info["receipt_categories"],
        "leading_receipt_count": len(sig_info["receipt_categories"]),
        "theater_phrase_hits": sig_info["theater_hits"],
        "merkle_provenance": merkle_info,
        "epistemic_calibration": epistemic_cal,
        "dual_blade": dual_blade_info,
        "pr_verification": pr_verification,
        "multimodal_qa": multimodal_qa_info,
        "decision_effect": decision_effect_info,
        "warning_count": len(warnings),
    }
    _emit_cell_decision_effect(
        action="assess_done_honesty",
        consumer_id="org_bus.honesty_gate_consumer",
        activation_mechanism="scripts/org_bus.py:validate_done_sentinel",
        before="unassessed_done",
        after=f"honesty_assessed:warnings={len(warnings)}",
        receipt_id=f"honesty:{path.name}",
        effective=True,
        detail={"warning_count": len(warnings), "signal_first": signal_first},
    )
    return {
        "warnings": warnings,
        "signal_first": signal_first,
        "honesty_score": honesty_score,
    }


def _is_strict_done_schema_version(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return val >= 2
    s = str(val).strip()
    if not s:
        return False
    try:
        return float(s.split(".", 1)[0]) >= 2
    except ValueError:
        return False


_ASTRA_DOCS_EXTS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif")


def _is_docs_only_file(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    if norm.startswith("docs/"):
        return True
    return norm.endswith(_ASTRA_DOCS_EXTS)


def assess_done_astra_pass1(data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-blocking Astra Pass-1 receipt status for DONE.json (cap: max_astra_audits_per_pr=1)."""
    has_receipt = any(
        _is_nonempty_str(data.get(k))
        for k in ("astra_pass1_receipt", "astra_pass1_verdict")
    )
    if not has_receipt:
        ap1 = data.get("astra_pass1")
        if isinstance(ap1, dict):
            has_receipt = any(
                _is_nonempty_str(ap1.get(k))
                for k in ("verdict", "meta_path", "receipt", "status")
            )
    raw_files = data.get("files_changed")
    files = [str(f).strip() for f in raw_files if isinstance(f, str) and f.strip()] if isinstance(raw_files, list) else []
    non_docs = [f for f in files if not _is_docs_only_file(f)]
    if has_receipt:
        return {
            "status": "present",
            "max_astra_audits_per_pr": 1,
            "has_receipt": True,
            "warning": None,
        }
    if non_docs:
        return {
            "status": "missing_non_blocking",
            "max_astra_audits_per_pr": 1,
            "has_receipt": False,
            "warning": (
                f"astra_pass1 receipt missing for {len(non_docs)} non-docs file(s) "
                "(non-blocking; cap: max_astra_audits_per_pr=1, no Round-2+ loops)."
            ),
        }
    return {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }


_GITHUB_PR_URL_RE = re.compile(
    r"^https://github\.com/[^/\s]+/[^/\s]+/pull/(?P<number>\d+)(?:/.*)?$"
)
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _extract_positive_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val > 0:
        return val
    if isinstance(val, str):
        text = val.strip().lstrip("#")
        if text.isdigit() and int(text) > 0:
            return int(text)
    return None


def validate_done_board_closeout(
    data: dict[str, Any],
    *,
    card_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-closed DONE.json board-closeout and PR URL/SHA drift validator.

    Cures Discussion #9117 ``done_board_drift`` by verifying:
    - Issue-backed lanes record ``gh_issue_updated: true``.
    - ``pr_url`` (when present) is a valid GitHub PR URL consistent with ``pr_number``.
    - PR head SHA fields (``head_sha`` / ``pr_sha`` / ``commit_sha``) are valid hex SHAs
      and agree with one another when multiple are present.
    """
    errors: list[str] = []
    issue_num = (
        _extract_positive_int(data.get("ticket_issue"))
        or _extract_positive_int(data.get("issue_number"))
        or _extract_positive_int(data.get("gh_issue"))
    )
    if issue_num is None and isinstance(card_data, dict):
        issue_num = _extract_positive_int(card_data.get("ticket_issue"))

    pr_url = str(data.get("pr_url") or "").strip()
    pr_number = _extract_positive_int(data.get("pr_number"))
    has_pr_ref = bool(pr_url or pr_number is not None)
    gh_issue_updated = data.get("gh_issue_updated")

    issue_backed = bool(issue_num is not None or has_pr_ref or gh_issue_updated is False)

    if issue_backed and gh_issue_updated is not True:
        errors.append(
            "done_board_drift:missing_gh_issue_updated"
            f"(issue={issue_num},gh_issue_updated={gh_issue_updated!r})"
        )

    if pr_url:
        match = _GITHUB_PR_URL_RE.match(pr_url)
        if not match:
            errors.append(f"done_board_drift:invalid_pr_url:{pr_url!r}")
        else:
            url_pr_num = int(match.group("number"))
            if pr_number is not None and pr_number != url_pr_num:
                errors.append(
                    f"done_board_drift:pr_url_number_mismatch:"
                    f"pr_number={pr_number},url_number={url_pr_num}"
                )

    sha_fields: dict[str, str] = {}
    for key in ("head_sha", "pr_sha", "commit_sha"):
        raw_sha = data.get(key)
        if raw_sha is None:
            continue
        sha_str = str(raw_sha).strip()
        if not sha_str:
            continue
        if not _GIT_SHA_RE.match(sha_str):
            errors.append(f"done_board_drift:invalid_{key}:{sha_str!r}")
        else:
            sha_fields[key] = sha_str.lower()

    if has_pr_ref and not sha_fields:
        errors.append("done_board_drift:missing_pr_sha")

    if len(sha_fields) >= 2:
        items = list(sha_fields.items())
        for idx in range(len(items)):
            k1, s1 = items[idx]
            for k2, s2 in items[idx + 1 :]:
                if not (s1.startswith(s2) or s2.startswith(s1)):
                    errors.append(
                        f"done_board_drift:pr_sha_mismatch:{k1}={s1},{k2}={s2}"
                    )

    primary_sha = (
        sha_fields.get("head_sha")
        or sha_fields.get("pr_sha")
        or sha_fields.get("commit_sha")
    )
    return {
        "ok": len(errors) == 0,
        "drift_detected": len(errors) > 0,
        "issue_backed": issue_backed,
        "issue_number": issue_num,
        "gh_issue_updated": gh_issue_updated,
        "pr_url": pr_url or None,
        "pr_number": pr_number,
        "head_sha": primary_sha,
        "errors": errors,
    }


DONE_SCHEMA_VERSION = "2.0"

_FALLBACK_DONE_RECEIPT_KEYS: tuple[str, ...] = (
    "receipts",
    "tests",
    "live_jev_smoke",
    "pytest_summary",
    "pytest_exit_code",
    "test_command",
    "test_rc",
    "pr_url",
    "commit_sha",
    "head_sha",
    "commit",
    "live_smoke_receipt",
    "verification_receipt",
)


def _get_default_done_receipt_keys() -> tuple[str, ...]:
    """Return canonical ``DEFAULT_DONE_RECEIPT_KEYS`` from ``jev_cells.done_auditor``."""
    try:
        from fractalpus.jev_cells.done_auditor import DEFAULT_DONE_RECEIPT_KEYS

        return tuple(str(k) for k in DEFAULT_DONE_RECEIPT_KEYS)
    except Exception:  # noqa: BLE001
        return _FALLBACK_DONE_RECEIPT_KEYS


def canonicalize_done_payload(
    data: dict[str, Any],
    *,
    target_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Normalize any DONE.json mapping into the canonical schema v2.0 shape.

    Aligns timestamp aliases (``completed_utc`` / ``completed_at_utc``), SHA
    aliases (``commit_sha`` / ``head_sha``) when non-conflicting, and receipt
    containers aligned with ``DEFAULT_DONE_RECEIPT_KEYS``.
    """
    payload = dict(data)
    payload["schema_version"] = DONE_SCHEMA_VERSION

    completed_u = str(payload.get("completed_utc") or "").strip()
    completed_at = str(payload.get("completed_at_utc") or "").strip()
    if completed_at and not completed_u:
        completed_u = completed_at
    elif completed_u and not completed_at:
        completed_at = completed_u
    elif not completed_at and not completed_u:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        completed_at = now_iso
        completed_u = now_iso
    payload["completed_utc"] = completed_u
    payload["completed_at_utc"] = completed_at

    # Mirror commit_sha <-> head_sha only when one side is missing, so
    # conflicting dual values are still caught by validate_done_board_closeout.
    commit_sha = str(payload.get("commit_sha") or "").strip()
    head_sha = str(payload.get("head_sha") or "").strip()
    pr_sha = str(payload.get("pr_sha") or "").strip()
    if commit_sha and not head_sha:
        payload["head_sha"] = commit_sha
    elif head_sha and not commit_sha:
        payload["commit_sha"] = head_sha
    elif pr_sha and not commit_sha and not head_sha:
        payload["commit_sha"] = pr_sha
        payload["head_sha"] = pr_sha

    if target_path is not None and not str(payload.get("deliverable_path") or "").strip():
        tp = pathlib.Path(target_path)
        sibling = tp.parent / "deliverable.md"
        if sibling.is_file():
            payload["deliverable_path"] = str(sibling)

    receipt_keys = _get_default_done_receipt_keys()
    verification = payload.get("verification")
    if (
        isinstance(verification, dict)
        and verification
        and "verification_receipt" in receipt_keys
        and not payload.get("verification_receipt")
    ):
        payload["verification_receipt"] = dict(verification)

    if "receipts" not in payload or payload["receipts"] is None:
        derived: dict[str, Any] = {}
        if isinstance(verification, dict) and verification:
            derived["verification"] = dict(verification)
        for key in ("pr_url", "commit_sha", "head_sha", "pytest_summary", "pytest_exit_code", "test_command", "test_rc"):
            if key in receipt_keys and key in payload and payload[key] not in (None, ""):
                derived[key] = payload[key]
        payload["receipts"] = derived

    return payload


def write_done_json_atomic(
    path: pathlib.Path | str,
    data: dict[str, Any],
    *,
    card_data: dict[str, Any] | None = None,
    validate_board: bool = True,
    canonicalize: bool = True,
) -> dict[str, Any]:
    """Canonical schema v2.0 writer: validate board-closeout invariants and atomically write ``DONE.json``."""
    target = pathlib.Path(path)
    payload = canonicalize_done_payload(data, target_path=target) if canonicalize else dict(data)
    if card_data is None:
        sibling_card = target.parent / "pcp_card.json"
        if sibling_card.is_file():
            card_data = _read_json_dict_quiet(sibling_card)
    board_info = validate_done_board_closeout(payload, card_data=card_data)
    if validate_board and board_info["drift_detected"]:
        raise ValueError(
            "Refusing to write DONE.json with board-closeout drift: "
            + "; ".join(board_info["errors"])
        )
    classification = _classify_honesty_receipt(payload)
    _fs_atomic_write_json(target, payload)
    return {
        "written": True,
        "path": str(target),
        "schema_version": str(payload.get("schema_version") or DONE_SCHEMA_VERSION),
        "payload": payload,
        "board_closeout": board_info,
        "honesty_classification": classification.to_dict(),
    }


def validate_done_sentinel(
    path: pathlib.Path,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    """Full DONE.json validation returning errors, non-fatal honesty warnings, and signal_first score."""
    ob = get_org_bus()
    errs = ob.validate_json_packet(
        path,
        "done",
        expected_cid=expected_cid,
        expected_slot=expected_slot,
        strict=strict,
    )
    data = _read_done_json_bom_safe(path) if path.is_file() else None
    sibling_card_path = path.parent / "pcp_card.json"
    sibling_card = (
        _read_json_dict_quiet(sibling_card_path) if sibling_card_path.is_file() else None
    )
    board_info = (
        validate_done_board_closeout(data, card_data=sibling_card)
        if data is not None
        else {
            "ok": True,
            "drift_detected": False,
            "issue_backed": False,
            "issue_number": None,
            "gh_issue_updated": None,
            "pr_url": None,
            "pr_number": None,
            "head_sha": None,
            "errors": [],
        }
    )
    if board_info["drift_detected"]:
        errs.extend(board_info["errors"])
    honesty = ob.assess_done_honesty(path, data) if data is not None else {
        "warnings": [],
        "signal_first": None,
        "honesty_score": None,
    }
    mmqa_info = (
        (honesty.get("honesty_score") or {}).get("multimodal_qa")
        if isinstance(honesty.get("honesty_score"), dict)
        else None
    )
    if isinstance(mmqa_info, dict):
        errs.extend(str(e) for e in (mmqa_info.get("errors") or ()) if str(e).strip())
    astra_info = ob.assess_done_astra_pass1(data) if data is not None else {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }
    warnings = list(honesty["warnings"])
    if astra_info.get("warning"):
        warnings.append(str(astra_info["warning"]))
    return {
        "valid": len(errs) == 0,
        "file": str(path),
        "kind": "done",
        "errors": errs,
        "warnings": warnings,
        "signal_first": honesty["signal_first"],
        "honesty_score": honesty["honesty_score"],
        "board_closeout": board_info,
        "astra_pass1": astra_info,
    }


def _is_valid_iso_utc(val: Any) -> bool:
    if not _is_nonempty_str(val):
        return False
    try:
        datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False
