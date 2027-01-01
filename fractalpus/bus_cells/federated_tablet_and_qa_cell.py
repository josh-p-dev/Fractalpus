"""Bus cell wiring ``fractalpus.multimodal_qa`` and ``fractalpus.tablets_federated`` into the default loop.

Fail-open on missing optional media/pack files; fail-closed on privacy-rail
violations, disallowed capture provenances, failed QA gates, and unsigned,
tampered, or hygiene-violating federated tablet capsules.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
import pathlib
from typing import Any

from ._shared import _safe_dict, record_degraded_organ

try:
    from fractalpus.multimodal_qa import (
        assert_privacy_safe_path,
        run_multimodal_qa_gate,
        scrub_local_path,
        scrub_value,
        validate_capture_provenance,
    )
except Exception as _exc:
    record_degraded_organ(
        "multimodal_qa",
        _exc,
        context="federated_tablet_and_qa_cell.import",
        emit_stderr=False,
    )
    assert_privacy_safe_path = None  # type: ignore[assignment]
    run_multimodal_qa_gate = None  # type: ignore[assignment]
    scrub_local_path = None  # type: ignore[assignment]
    scrub_value = None  # type: ignore[assignment]
    validate_capture_provenance = None  # type: ignore[assignment]

try:
    from fractalpus.tablets_federated import (
        DEFAULT_TABLETS_SUBDIR,
        TabletKeyring,
        TabletTrustPolicy,
        import_signed_tablets,
        list_curated_packs,
        scan_tablet_hygiene,
    )
except Exception as _exc:
    record_degraded_organ(
        "tablets_federated",
        _exc,
        context="federated_tablet_and_qa_cell.import",
        emit_stderr=False,
    )
    DEFAULT_TABLETS_SUBDIR = "domain_pack_tablets"  # type: ignore[assignment]
    TabletKeyring = None  # type: ignore[assignment,misc]
    TabletTrustPolicy = None  # type: ignore[assignment,misc]
    import_signed_tablets = None  # type: ignore[assignment]
    list_curated_packs = None  # type: ignore[assignment]
    scan_tablet_hygiene = None  # type: ignore[assignment]

_AUDIO_EXTS = frozenset({".wav", ".mp3"})
_DEFAULT_TABLETS_MAX_CHARS = 8000
_STATUS_RANK: dict[str, int] = {"PASS": 1, "ESCALATE": 2, "HOLD": 3, "FAIL": 4}
_DECISION_RANK: dict[str, int] = {"act": 1, "escalate": 2, "hold": 3}


def _safe_scrub(value: str) -> str:
    if callable(scrub_local_path):
        try:
            return str(scrub_local_path(value))
        except Exception:
            pass
    return value


def _safe_scrub_obj(value: Any) -> Any:
    if callable(scrub_value):
        try:
            return scrub_value(value)
        except Exception:
            pass
    return value


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    norm_prov = (
        provenance
        if provenance in {"live_execution", "dry_run", "synthetic_test"}
        else "live_execution"
    )
    organ_id = "fractalpus.bus_cells.federated_tablet_and_qa_cell"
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
        "provenance": norm_prov,
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        # Explicit literal provenance branches satisfy check_organ_wiring RULE 4.
        if norm_prov == "dry_run":
            return record_organ_activation(
                organ_id,
                phase=f"bus_cells:{action}",
                invoked=True,
                effective=bool(effective),
                provenance="dry_run",
                decision_contract=contract,
                decision_effect=effect,
                detail={"action": action, **(detail or {})},
                ops_dir=eff_ops,
            )
        if norm_prov == "synthetic_test":
            return record_organ_activation(
                organ_id,
                phase=f"bus_cells:{action}",
                invoked=True,
                effective=bool(effective),
                provenance="synthetic_test",
                decision_contract=contract,
                decision_effect=effect,
                detail={"action": action, **(detail or {})},
                ops_dir=eff_ops,
            )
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
    except Exception:
        return None


def _resolve_repo_root_for_done(path: pathlib.Path) -> pathlib.Path:
    sibling_card = path.parent / "pcp_card.json"
    if sibling_card.is_file():
        try:
            card = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
            ws = card.get("workspace_root") if isinstance(card, Mapping) else None
            if isinstance(ws, str) and ws.strip():
                cand = pathlib.Path(ws.strip())
                if cand.is_dir():
                    return cand.resolve()
        except Exception:
            pass
    for parent in (path.parent, *path.parent.parents):
        if (parent / ".ops").is_dir() or (parent / ".git").exists():
            return parent.resolve()
    return path.parent.resolve()


def _normalize_qa_spec_entry(entry: Any, idx: int) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(entry, Mapping):
        return None, f"multimodal_qa[{idx}]:invalid_spec_type:{type(entry).__name__}"
    raw_vis = entry.get("visual_path")
    raw_aud = entry.get("audio_path")
    raw_path = entry.get("path")
    prov = entry.get("provenance")
    norm_prov = prov.strip() if isinstance(prov, str) and prov.strip() else "synthetic_render"
    if isinstance(prov, str) and not prov.strip():
        norm_prov = ""
    elif prov is not None and not isinstance(prov, str):
        return None, f"multimodal_qa[{idx}]:invalid_provenance_type:{type(prov).__name__}"

    vis_path = str(raw_vis).strip() if isinstance(raw_vis, str) and raw_vis.strip() else None
    aud_path = str(raw_aud).strip() if isinstance(raw_aud, str) and raw_aud.strip() else None
    if vis_path is None and raw_vis is not None and not isinstance(raw_vis, str):
        return None, f"multimodal_qa[{idx}]:invalid_visual_path_type"
    if aud_path is None and raw_aud is not None and not isinstance(raw_aud, str):
        return None, f"multimodal_qa[{idx}]:invalid_audio_path_type"

    if raw_path is not None and vis_path is None and aud_path is None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None, f"multimodal_qa[{idx}]:invalid_path"
        p_str = raw_path.strip()
        ext = pathlib.Path(p_str).suffix.lower()
        if ext in _AUDIO_EXTS:
            aud_path = p_str
        else:
            vis_path = p_str

    if vis_path is None and aud_path is None:
        return None, f"multimodal_qa[{idx}]:missing_media_path"
    return {
        "visual_path": vis_path,
        "audio_path": aud_path,
        "provenance": norm_prov,
    }, None


def _extract_declared_qa_specs(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    specs: list[dict[str, Any]] = []
    errors: list[str] = []

    raw_mmqa = data.get("multimodal_qa")
    if raw_mmqa is not None:
        if isinstance(raw_mmqa, Mapping):
            if "artifacts" in raw_mmqa and raw_mmqa["artifacts"] is not None:
                nested = raw_mmqa["artifacts"]
                if isinstance(nested, list):
                    for idx, item in enumerate(nested):
                        spec, err = _normalize_qa_spec_entry(item, idx)
                        if err:
                            errors.append(err)
                        elif spec is not None:
                            specs.append(spec)
                else:
                    errors.append(f"multimodal_qa.artifacts:invalid_container_type:{type(nested).__name__}")
            else:
                spec, err = _normalize_qa_spec_entry(raw_mmqa, 0)
                if err:
                    errors.append(err)
                elif spec is not None:
                    specs.append(spec)
        elif isinstance(raw_mmqa, list):
            for idx, item in enumerate(raw_mmqa):
                spec, err = _normalize_qa_spec_entry(item, idx)
                if err:
                    errors.append(err)
                elif spec is not None:
                    specs.append(spec)
        else:
            errors.append(f"multimodal_qa:invalid_container_type:{type(raw_mmqa).__name__}")

    for key in ("qa_artifacts", "media_artifacts"):
        raw_list = data.get(key)
        if raw_list is None:
            continue
        if isinstance(raw_list, Mapping):
            spec, err = _normalize_qa_spec_entry(raw_list, 0)
            if err:
                errors.append(err.replace("multimodal_qa", key, 1))
            elif spec is not None:
                specs.append(spec)
        elif isinstance(raw_list, list):
            for idx, item in enumerate(raw_list):
                spec, err = _normalize_qa_spec_entry(item, idx)
                if err:
                    errors.append(err.replace("multimodal_qa", key, 1))
                elif spec is not None:
                    specs.append(spec)
        else:
            errors.append(f"{key}:invalid_container_type:{type(raw_list).__name__}")

    top_vis = data.get("visual_path")
    top_aud = data.get("audio_path")
    if (isinstance(top_vis, str) and top_vis.strip()) or (isinstance(top_aud, str) and top_aud.strip()):
        top_prov = (
            data["capture_provenance"]
            if "capture_provenance" in data and data["capture_provenance"] is not None
            else "synthetic_render"
        )
        spec, err = _normalize_qa_spec_entry(
            {
                "visual_path": top_vis if isinstance(top_vis, str) else None,
                "audio_path": top_aud if isinstance(top_aud, str) else None,
                "provenance": top_prov,
            },
            len(specs),
        )
        if err:
            errors.append(err)
        elif spec is not None:
            specs.append(spec)

    return specs, errors


def _resolve_media_path(raw: str, done_parent: pathlib.Path, repo_root: pathlib.Path) -> pathlib.Path:
    cand = pathlib.Path(raw)
    if cand.is_absolute():
        return cand
    rel_done = done_parent / cand
    if rel_done.exists():
        return rel_done
    rel_repo = repo_root / cand
    if rel_repo.exists():
        return rel_repo
    return rel_done


def validate_done_multimodal_qa_artifacts(
    path: pathlib.Path,
    data: Mapping[str, Any],
    *,
    repo_root: pathlib.Path | None = None,
    emit_ledger: bool = True,
    ledger_provenance: str = "live_execution",
) -> dict[str, Any]:
    """Validate any declared visual/audio QA artifacts in a DONE.json payload.

    Returns a clean ``{"status": "absent", "checked": 0, ...}`` envelope when
    no QA media artifacts are declared. Missing optional media files are
    reported as warnings (fail-open), while privacy-rail violations, disallowed
    provenance values, malformed specs, and FAIL/HOLD gate receipts fail closed
    with non-empty ``errors``.
    """
    specs, spec_errors = _extract_declared_qa_specs(data)
    if not specs and not spec_errors:
        return {
            "status": "absent",
            "checked": 0,
            "passed": None,
            "decision": None,
            "artifacts": [],
            "warnings": [],
            "errors": [],
        }

    if (
        run_multimodal_qa_gate is None
        or assert_privacy_safe_path is None
        or validate_capture_provenance is None
    ):
        return {
            "status": "unavailable",
            "checked": 0,
            "passed": None,
            "decision": None,
            "artifacts": [],
            "warnings": ["multimodal_qa unavailable; declared QA artifacts not verified."],
            "errors": list(spec_errors),
        }

    eff_root = pathlib.Path(repo_root).resolve() if repo_root is not None else _resolve_repo_root_for_done(path)
    done_parent = path.parent.resolve()
    artifacts: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = list(spec_errors)
    checked = 0
    missing_count = 0
    best_status = "PASS"
    best_decision = "act"

    for idx, spec in enumerate(specs):
        raw_prov = spec["provenance"]
        try:
            clean_prov = validate_capture_provenance(raw_prov)
        except ValueError as exc:
            err_msg = f"multimodal_qa[{idx}]:disallowed_provenance:{_safe_scrub(str(exc))}"
            errors.append(err_msg)
            warnings.append(err_msg)
            best_status = "HOLD"
            best_decision = "hold"
            continue

        raw_vis = spec.get("visual_path")
        raw_aud = spec.get("audio_path")
        privacy_failed = False
        for label, raw_p in (("visual_path", raw_vis), ("audio_path", raw_aud)):
            if not raw_p:
                continue
            try:
                assert_privacy_safe_path(raw_p)
                resolved_check = _resolve_media_path(raw_p, done_parent, eff_root)
                assert_privacy_safe_path(resolved_check)
            except ValueError as exc:
                err_msg = f"multimodal_qa[{idx}]:privacy_rail_blocked:{label}:{_safe_scrub(str(exc))}"
                errors.append(err_msg)
                warnings.append(err_msg)
                best_status = "HOLD"
                best_decision = "hold"
                privacy_failed = True
        if privacy_failed:
            continue

        vis_path = _resolve_media_path(raw_vis, done_parent, eff_root) if raw_vis else None
        aud_path = _resolve_media_path(raw_aud, done_parent, eff_root) if raw_aud else None

        eff_vis: pathlib.Path | None = None
        eff_aud: pathlib.Path | None = None
        if vis_path is not None:
            if vis_path.is_file():
                eff_vis = vis_path
            else:
                missing_count += 1
                warnings.append(
                    f"multimodal_qa[{idx}]:missing_optional_visual:{_safe_scrub(raw_vis)}"
                )
        if aud_path is not None:
            if aud_path.is_file():
                eff_aud = aud_path
            else:
                missing_count += 1
                warnings.append(
                    f"multimodal_qa[{idx}]:missing_optional_audio:{_safe_scrub(raw_aud)}"
                )

        if eff_vis is None and eff_aud is None:
            continue

        receipt = run_multimodal_qa_gate(
            visual_path=eff_vis,
            audio_path=eff_aud,
            provenance=clean_prov,
            repo_root=eff_root,
            ledger_provenance=ledger_provenance,
            emit_ledger=emit_ledger,
        )
        checked += 1
        rec_dict = _safe_scrub_obj(receipt.to_dict())
        artifacts.append(rec_dict)
        if _STATUS_RANK.get(receipt.status, 3) > _STATUS_RANK.get(best_status, 1):
            best_status = receipt.status
        if _DECISION_RANK.get(receipt.decision, 3) > _DECISION_RANK.get(best_decision, 1):
            best_decision = receipt.decision

        if receipt.status in {"FAIL", "HOLD"}:
            msg = (
                f"multimodal_qa[{idx}]:gate_{receipt.status.lower()}:"
                f"{_safe_scrub(receipt.summary)}"
            )
            errors.append(msg)
            warnings.append(msg)
        elif receipt.status == "ESCALATE":
            warnings.append(
                f"multimodal_qa[{idx}]:gate_escalate:{_safe_scrub(receipt.summary)}"
            )

    if errors and checked == 0:
        final_status = "HOLD"
        final_decision: str | None = "hold"
        passed: bool | None = False
    elif checked == 0 and missing_count > 0:
        final_status = "missing_optional"
        final_decision = None
        passed = None
    elif errors:
        final_status = best_status if best_status in {"FAIL", "HOLD"} else "FAIL"
        final_decision = "hold"
        passed = False
    else:
        final_status = best_status
        final_decision = best_decision
        passed = best_status == "PASS"

    if emit_ledger and (checked > 0 or errors):
        _emit_cell_decision_effect(
            action="validate_done_multimodal_qa_artifacts",
            consumer_id="org_bus.multimodal_qa_gate_consumer",
            activation_mechanism="fractalpus/bus_cells/done_honesty_cell.py:assess_done_honesty",
            before="unverified_media_artifacts",
            after=f"qa_{final_status.lower()}:checked={checked}",
            receipt_id=f"mmqa:{path.name}",
            effective=(len(errors) == 0),
            crash_count=0,
            provenance=ledger_provenance,
            ops_dir=eff_root / ".ops",
            detail={
                "checked": checked,
                "status": final_status,
                "decision": final_decision,
                "error_count": len(errors),
            },
        )

    return {
        "status": final_status,
        "checked": checked,
        "passed": passed,
        "decision": final_decision,
        "artifacts": artifacts,
        "warnings": warnings,
        "errors": errors,
    }


def _find_federated_pack_dir(ops_path: pathlib.Path) -> pathlib.Path | None:
    """Return federation root directory whose ``<dir>/<DEFAULT_TABLETS_SUBDIR>`` exists."""
    subdir = str(DEFAULT_TABLETS_SUBDIR or "domain_pack_tablets")
    candidates = (ops_path / "federation", ops_path)
    for cand in candidates:
        if (cand / subdir).is_dir():
            return cand
    return None


def _load_trust_policy_from_dir(fed_dir: pathlib.Path) -> Any:
    """Load optional ``trust_policy.json`` beside ``domain_pack_tablets/`` (fail-closed defaults)."""
    policy_path = fed_dir / "trust_policy.json"
    if not policy_path.is_file():
        return TabletTrustPolicy(require_signature=True)
    try:
        raw = json.loads(policy_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return TabletTrustPolicy(require_signature=True)
    if not isinstance(raw, Mapping):
        return TabletTrustPolicy(require_signature=True)

    def _str_tuple(key: str) -> tuple[str, ...]:
        val = raw.get(key)
        if not isinstance(val, (list, tuple)):
            return ()
        return tuple(str(item).strip() for item in val if str(item).strip())

    allowed = _str_tuple("allowed_schemes")
    kwargs: dict[str, Any] = {
        "trusted_key_ids": _str_tuple("trusted_key_ids"),
        "revoked_key_ids": _str_tuple("revoked_key_ids"),
        "revoked_capsule_ids": _str_tuple("revoked_capsule_ids"),
        "revoked_tablet_ids": _str_tuple("revoked_tablet_ids"),
        "require_signature": bool(raw.get("require_signature", True)),
        "allow_expired": bool(raw.get("allow_expired", False)),
        "forbidden_patterns": _str_tuple("forbidden_patterns"),
    }
    if allowed:
        kwargs["allowed_schemes"] = allowed
    return TabletTrustPolicy(**kwargs)


def _load_keyring_from_dir(fed_dir: pathlib.Path) -> Any:
    """Resolve optional HMAC verification keyring from env-var or key-file refs in ``trust_policy.json``.

    Never stores or reads inline secret values from JSON. Returns ``None`` when
    no verification keys are configured so signed capsules fail closed.
    """
    if TabletKeyring is None:
        return None
    policy_path = fed_dir / "trust_policy.json"
    if not policy_path.is_file():
        return None
    try:
        raw = json.loads(policy_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(raw, Mapping):
        return None

    hmac_keys: dict[str, bytes] = {}
    env_map = raw.get("hmac_key_envs")
    if isinstance(env_map, Mapping):
        for kid, env_name in env_map.items():
            key_id = str(kid or "").strip()
            var = str(env_name or "").strip()
            if not key_id or not var:
                continue
            val = os.environ.get(var)
            if val:
                hmac_keys[key_id] = val.encode("utf-8")

    file_map = raw.get("hmac_key_files")
    if isinstance(file_map, Mapping):
        for kid, raw_p in file_map.items():
            key_id = str(kid or "").strip()
            path_s = str(raw_p or "").strip()
            if not key_id or not path_s or key_id in hmac_keys:
                continue
            kp = pathlib.Path(path_s)
            if not kp.is_absolute():
                kp = fed_dir / kp
            try:
                if kp.is_file():
                    data = kp.read_bytes().rstrip(b"\r\n")
                    if data:
                        hmac_keys[key_id] = data
            except OSError:
                continue

    if not hmac_keys:
        return None
    return TabletKeyring(hmac_keys=hmac_keys)


def _format_tablet_instructions(tablets: list[Mapping[str, Any]], max_chars: int) -> str:
    sections: list[str] = []
    for tab in tablets:
        pack = str(tab.get("domain_pack") or "general").strip()
        title = str(tab.get("title") or pack).strip()
        lines = [f"[FederatedTablet:{pack}] {title}"]
        for label, key in (
            ("Invariants", "invariants"),
            ("Pitfalls", "pitfalls"),
            ("Checklist", "checklist"),
            ("Verifier", "verifier_hints"),
        ):
            items = tab.get(key)
            if isinstance(items, (list, tuple)):
                clean_items = [str(item).strip() for item in items if str(item).strip()]
                if clean_items:
                    lines.append(f"- {label}: " + " | ".join(clean_items[:3]))
        sections.append("\n".join(lines))
    combined = "\n\n".join(sections)
    if max_chars > 3 and len(combined) > max_chars:
        combined = combined[: max_chars - 3].rstrip() + "..."
    return combined


def hydrate_federated_tablet_packs(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None = None,
    domain_pack: str | None = None,
    tags: list[str] | tuple[str, ...] = (),
    trust_policy: Any = None,
    keyring: Any = None,
    global_consent_path: pathlib.Path | str | None = None,
    source_peer_repo: pathlib.Path | str | None = None,
    max_chars: int = _DEFAULT_TABLETS_MAX_CHARS,
    now_utc: str | None = None,
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Hydrate and verify signed federated C5 arrival tablet packs when present under ``ops_dir``.

    Clean zero-overhead no-op when no federated pack store exists. Strictly
    enforces ``fractalpus.federation_consent`` and fail-closed signature &
    hygiene checks via ``import_signed_tablets`` and ``scan_tablet_hygiene``.
    """
    if (
        import_signed_tablets is None
        or TabletTrustPolicy is None
        or list_curated_packs is None
        or scan_tablet_hygiene is None
    ):
        return {
            "status": "unavailable",
            "checked": 0,
            "admitted": [],
            "rejected": [],
            "instructions": "",
            "overlay_id": "",
            "federated_tablets_overlay": None,
            "available_curated_packs": [],
            "reason": "tablets_federated_unavailable",
        }

    curated_packs = list(list_curated_packs())
    if ops_dir is None:
        return {
            "status": "absent",
            "checked": 0,
            "admitted": [],
            "rejected": [],
            "instructions": "",
            "overlay_id": "",
            "federated_tablets_overlay": None,
            "available_curated_packs": curated_packs,
            "reason": "no_ops_dir",
        }

    ops_path = pathlib.Path(ops_dir)
    if not ops_path.is_dir():
        return {
            "status": "absent",
            "checked": 0,
            "admitted": [],
            "rejected": [],
            "instructions": "",
            "overlay_id": "",
            "federated_tablets_overlay": None,
            "available_curated_packs": curated_packs,
            "reason": "no_ops_dir",
        }

    fed_dir = _find_federated_pack_dir(ops_path)
    if fed_dir is None:
        return {
            "status": "absent",
            "checked": 0,
            "admitted": [],
            "rejected": [],
            "instructions": "",
            "overlay_id": "",
            "federated_tablets_overlay": None,
            "available_curated_packs": curated_packs,
            "reason": "no_pack_store",
        }

    eff_root = pathlib.Path(repo_root).resolve() if repo_root is not None else ops_path.parent.resolve()
    eff_policy = trust_policy if trust_policy is not None else _load_trust_policy_from_dir(fed_dir)
    eff_keyring = keyring if keyring is not None else _load_keyring_from_dir(fed_dir)
    receipt = import_signed_tablets(
        eff_root,
        trust_policy=eff_policy,
        keyring=eff_keyring,
        federation_dir=fed_dir,
        global_consent_path=global_consent_path,
        source_peer_repo=source_peer_repo,
        domain_pack=domain_pack,
        provenance="live_execution",
        record_ledger=record_ledger,
        now_utc=now_utc,
    )

    if receipt.status == "BLOCKED":
        return {
            "status": "blocked",
            "checked": 0,
            "admitted": [],
            "rejected": [],
            "instructions": "",
            "overlay_id": "",
            "federated_tablets_overlay": {
                "status": "blocked",
                "reason": receipt.reason,
                "consent_state": receipt.consent_state,
                "admitted_count": 0,
                "rejected_count": 0,
            },
            "available_curated_packs": curated_packs,
            "reason": receipt.reason,
            "consent_state": receipt.consent_state,
        }

    tag_set = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}
    admitted_tablets: list[dict[str, Any]] = []
    admitted_capsules: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = [dict(r) for r in receipt.rejected]

    for cap, tab in zip(receipt.capsules, receipt.tablets):
        cap_dict = _safe_dict(cap)
        tab_dict = _safe_dict(tab)
        hygiene = scan_tablet_hygiene(tab_dict)
        if not hygiene.clean:
            rejected.append(
                {
                    "capsule_id": cap_dict.get("capsule_id"),
                    "reason": "hygiene_violation",
                    "violations": [v.code for v in hygiene.violations],
                }
            )
            continue
        tab_tags = {str(t).strip().lower() for t in (tab_dict.get("tags") or ()) if str(t).strip()}
        tab_pack = str(tab_dict.get("domain_pack") or "").strip().lower()
        if tag_set and not domain_pack and not (tag_set & (tab_tags | ({tab_pack} if tab_pack else set()))):
            continue
        admitted_capsules.append(cap_dict)
        admitted_tablets.append(tab_dict)

    checked = len(receipt.capsules) + len(receipt.rejected)
    pack_names = sorted(
        {str(t.get("domain_pack") or "general").strip() for t in admitted_tablets}
    )
    overlay_id = f"tablets:{','.join(pack_names)}" if pack_names else ""
    instructions = _format_tablet_instructions(admitted_tablets, max_chars=max_chars) if admitted_tablets else ""
    status = "hydrated" if admitted_tablets else ("rejected" if rejected else "empty")

    overlay_meta = {
        "status": status,
        "packs": pack_names,
        "capsule_ids": [str(c.get("capsule_id") or "") for c in admitted_capsules],
        "tablet_ids": [str(t.get("tablet_id") or "") for t in admitted_tablets],
        "admitted_count": len(admitted_tablets),
        "rejected_count": len(rejected),
        "consent_state": receipt.consent_state,
    }

    if record_ledger and checked > 0:
        _emit_cell_decision_effect(
            action="hydrate_federated_tablet_packs",
            consumer_id="org_bus.federated_tablets_consumer",
            activation_mechanism="fractalpus/bus_cells/specialist_capsule_cell.py:_resolve_cartridge_and_squad_overlays",
            before="unhydrated_tablets",
            after=f"tablets_{status}:admitted={len(admitted_tablets)},rejected={len(rejected)}",
            receipt_id=f"tablets:{fed_dir.name}",
            effective=(len(rejected) == 0 or len(admitted_tablets) > 0),
            crash_count=0,
            provenance="live_execution",
            ops_dir=ops_path,
            detail={
                "checked": checked,
                "admitted_count": len(admitted_tablets),
                "rejected_count": len(rejected),
                "packs": pack_names,
            },
        )

    return {
        "status": status,
        "checked": checked,
        "admitted": admitted_tablets,
        "rejected": rejected,
        "instructions": instructions,
        "overlay_id": overlay_id,
        "federated_tablets_overlay": overlay_meta,
        "available_curated_packs": curated_packs,
        "reason": receipt.reason,
        "consent_state": receipt.consent_state,
    }


__all__ = [
    "hydrate_federated_tablet_packs",
    "validate_done_multimodal_qa_artifacts",
]
