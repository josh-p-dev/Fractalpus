from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

from ._shared import get_org_bus, replace_with_retry

_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")
_WORKSPACE_RE = re.compile(r"[A-Za-z]:[\\/]Fractalpus[^\s\"']*", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd)\s*([=:])\s*([^\s,;\"']+)"
)
_COLLAPSED_ERROR_KINDS = frozenset({"", "ok", "unknown", "none", "success", "pass", "passed"})


def _sanitize_summary(text: str) -> str:
    """Strip machine-local paths, usernames, tokens, and KV secrets from error summaries."""
    if not text:
        return ""
    cleaned = _WIN_HOME_RE.sub("<HOME>", str(text))
    cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _WORKSPACE_RE.sub("<WORKSPACE>", cleaned)
    cleaned = _TOKEN_RE.sub("<REDACTED>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", cleaned)
    return " ".join(cleaned.split())


def _coerce_exit_code(value: Any, *, default: int = 1) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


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
    organ_id = "fractalpus.bus_cells.done_cmd_cell"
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


def _read_done_json_bom_safe(path: pathlib.Path) -> dict[str, Any] | None:
    """Read a DONE.json file as a dict, tolerating a leading UTF-8 BOM."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _enqueue_done_audit_recheck(
    ops_dir: pathlib.Path,
    *,
    done_path: pathlib.Path,
    done_data: dict[str, Any] | None,
    audit_result: dict[str, Any],
    source: str = "bus_validate",
) -> pathlib.Path | None:
    """Enqueue a structured recheck item + stderr warning when done_audit detects a mismatch."""
    claims_match = audit_result.get("claims_match_receipts")
    unit_claiming_live = audit_result.get("unit_only_claiming_live") is True
    if claims_match is not False and not unit_claiming_live:
        return None

    data = done_data if isinstance(done_data, dict) else {}
    queue_path = ops_dir / "rsi" / "done_audit_recheck_queue.jsonl"
    raw_missing = audit_result.get("missing_deliverables")
    if isinstance(raw_missing, (list, tuple)):
        missing = [str(item) for item in raw_missing if str(item).strip()]
    elif raw_missing:
        missing = [str(raw_missing)]
    else:
        missing = []

    raw_reasons = audit_result.get("reasons")
    if isinstance(raw_reasons, (list, tuple)):
        reasons = [str(item) for item in raw_reasons if str(item).strip()]
    elif isinstance(raw_reasons, str) and raw_reasons.strip():
        reasons = [raw_reasons.strip()]
    else:
        reasons = []
        if claims_match is False:
            reasons.append("claims_match_receipts=False")
        if unit_claiming_live:
            reasons.append("unit_only_claiming_live=True")

    raw_error_kind = str(audit_result.get("error_kind") or "").strip().lower()
    if raw_error_kind and raw_error_kind not in _COLLAPSED_ERROR_KINDS:
        error_kind = raw_error_kind
    elif unit_claiming_live and claims_match is False:
        error_kind = "audit_mismatch_unit_claiming_live"
    elif unit_claiming_live:
        error_kind = "unit_only_claiming_live"
    else:
        error_kind = "audit_mismatch"

    ver_data = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    audit_exit = audit_result.get("exit_code")
    ver_exit = ver_data.get("exit_code")
    if audit_exit is not None and _coerce_exit_code(audit_exit, default=0) != 0:
        exit_code = _coerce_exit_code(audit_exit, default=1)
    elif ver_exit is not None and _coerce_exit_code(ver_exit, default=0) != 0:
        exit_code = _coerce_exit_code(ver_exit, default=1)
    else:
        exit_code = 1

    raw_summary = str(audit_result.get("mismatch_summary") or "").strip()
    if not raw_summary:
        parts: list[str] = []
        if reasons:
            parts.append("; ".join(reasons))
        if missing:
            parts.append(f"missing={', '.join(missing)}")
        raw_summary = " | ".join(parts) if parts else f"{error_kind}"
    mismatch_summary = _sanitize_summary(raw_summary)

    entry = {
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "file": str(done_path),
        "conversation_id": str(data.get("conversation_id") or "").strip(),
        "slot": str(data.get("slot") or "").strip() or done_path.parent.name,
        "claims_match_receipts": claims_match,
        "unit_only_claiming_live": unit_claiming_live,
        "status": str(audit_result.get("status") or "mismatch").strip(),
        "missing_deliverables": missing,
        "reasons": reasons,
        "action_required": "recheck_receipts",
        "error_kind": error_kind,
        "exit_code": exit_code,
        "mismatch_summary": mismatch_summary,
    }
    try:
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        with queue_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[DONE_AUDIT_RECHECK] failed to append queue {queue_path}: {exc}", file=sys.stderr)
        return None

    print(
        f"[DONE_AUDIT_RECHECK] slot={entry['slot']} cid={entry['conversation_id'] or 'unknown'} "
        f"claims_match_receipts={claims_match} unit_only_claiming_live={unit_claiming_live} "
        f"queued={queue_path}",
        file=sys.stderr,
    )
    _emit_cell_decision_effect(
        action="enqueue_done_audit_recheck",
        effective=True,
        consumer_id="org_bus.done_audit_recheck_consumer",
        activation_mechanism="scripts/org_bus.py:cmd_validate",
        before="audit_mismatch",
        after="recheck_queued",
        receipt_id=f"recheck:{entry['slot']}",
        ops_dir=ops_dir,
        detail={
            "source": source,
            "queue_path": str(queue_path),
            "error_kind": error_kind,
            "exit_code": exit_code,
            "mismatch_summary": mismatch_summary,
        },
    )
    return queue_path


def cmd_done(args: argparse.Namespace) -> int:
    """Atomically write, validate, and close out DONE.json + sibling shift card."""
    import hashlib
    ob = get_org_bus()
    _done_ops_dir = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops"
    slot = str(getattr(args, "slot", "") or "").strip()
    cid = str(getattr(args, "cid", "") or "").strip()
    raw_out = str(getattr(args, "out", "") or getattr(args, "file", "") or "").strip()
    if raw_out:
        out_path = pathlib.Path(raw_out)
    elif slot:
        out_path = pathlib.Path(".ops") / "shifts" / slot / "DONE.json"
    else:
        out_path = pathlib.Path("DONE.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    card_data: dict[str, Any] = {}
    sibling_card = out_path.parent / "pcp_card.json"
    if sibling_card.is_file():
        card_data = ob._read_json_dict_quiet(sibling_card) or {}
    if not cid:
        cid = str(card_data.get("conversation_id") or "").strip()
    if not slot:
        slot = str(card_data.get("slot") or "").strip()

    shifts_dir = ob._resolve_shifts_dir_for_manifest({}, repo_root=str(getattr(args, "repo_root", "") or ""))
    shift_card_path = (shifts_dir / f"{cid}.json") if cid else None
    if shift_card_path is not None and shift_card_path.is_file() and not card_data:
        card_data = ob._read_json_dict_quiet(shift_card_path) or {}

    deliv_raw = str(getattr(args, "deliverable", "") or "").strip()
    if not deliv_raw:
        sib_deliv = out_path.parent / "deliverable.md"
        if sib_deliv.is_file():
            deliv_raw = str(sib_deliv)
        else:
            deliv_raw = str(card_data.get("deliverable_path") or "")
    deliv_sha = ""
    if deliv_raw:
        dp = pathlib.Path(deliv_raw)
        try:
            if os.path.normcase(str(dp.resolve())) == os.path.normcase(str(out_path.resolve())):
                report = {
                    "valid": False,
                    "file": str(out_path),
                    "kind": "done",
                    "errors": ["coincident_output_and_deliverable_path"],
                    "warnings": [],
                    "error_kind": "coincident_output_and_deliverable_path",
                    "exit_code": 1,
                    "mismatch_summary": "coincident_output_and_deliverable_path",
                }
                _emit_cell_decision_effect(
                    action="cmd_done",
                    effective=False,
                    consumer_id="org_bus.done_closeout_consumer",
                    activation_mechanism="scripts/org_bus.py:cmd_done",
                    before="in_progress",
                    after="validation_failed:coincident_path",
                    receipt_id=f"done:{cid or slot or out_path.name}",
                    ops_dir=_done_ops_dir,
                    detail={
                        "reason": "coincident_output_and_deliverable_path",
                        "error_kind": "coincident_output_and_deliverable_path",
                        "exit_code": 1,
                        "mismatch_summary": "coincident_output_and_deliverable_path",
                    },
                )
                print(json.dumps(report, indent=2), flush=True)
                return 1
        except OSError:
            pass
        if dp.is_file():
            deliv_sha = hashlib.sha256(dp.read_bytes()).hexdigest()

    raw_status = str(getattr(args, "status", "") or "completed").strip().lower()
    normalized_from: str | None = None
    if raw_status == "done":
        canonical_status = "completed"
        normalized_from = "done"
    else:
        canonical_status = raw_status

    completed_utc = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": cid,
        "parent_conversation_id": str(card_data.get("parent_conversation_id") or ""),
        "slot": slot,
        "level": str(card_data.get("level") or "L3"),
        "role": str(card_data.get("role") or "builder"),
        "model": str(card_data.get("model") or card_data.get("dispatched_model") or "unknown"),
        "status": canonical_status,
        "deliverable_path": deliv_raw,
        "deliverable_sha256": deliv_sha,
        "completed_utc": completed_utc,
        "verification": {
            "command": str(getattr(args, "verify_cmd", "") or ""),
            "exit_code": int(getattr(args, "verify_exit_code", 0) or 0),
            "tests_passed": int(getattr(args, "tests_passed", 0) or 0),
            "tests_failed": int(getattr(args, "tests_failed", 0) or 0),
        },
    }
    if normalized_from is not None:
        payload["status_normalized_from"] = normalized_from
    exp_delivs = [str(x).strip() for x in (getattr(args, "expected_deliverable", None) or []) if str(x).strip()]
    if exp_delivs:
        payload["expected_deliverables"] = exp_delivs
    if getattr(args, "no_change_justified", False):
        payload["no_change_justified"] = True
        payload["no_change_rationale"] = str(getattr(args, "no_change_rationale", "") or "")
    payload["gh_issue_updated"] = bool(getattr(args, "gh_issue_updated", False))
    pr_url = str(getattr(args, "pr_url", "") or "").strip()
    if pr_url:
        payload["pr_url"] = pr_url
    commit_sha = str(getattr(args, "commit_sha", "") or "").strip()
    if commit_sha:
        payload["commit_sha"] = commit_sha
    raw_lm = getattr(args, "living_memory", "")
    if isinstance(raw_lm, dict):
        payload["living_memory"] = dict(raw_lm)
    elif isinstance(raw_lm, str) and raw_lm.strip():
        try:
            parsed_lm = json.loads(raw_lm)
            if isinstance(parsed_lm, dict):
                payload["living_memory"] = parsed_lm
        except (ValueError, TypeError):
            pass
    if getattr(args, "auto_enrich_closeout", False) and not payload.get("living_memory"):
        from fractalpus.bus.finish import auto_enrich_closeout

        payload["living_memory"] = auto_enrich_closeout(
            repo_root=str(getattr(args, "repo_root", "") or pathlib.Path.cwd()),
            deliverable_path=deliv_raw or None,
            receipts=payload.get("verification"),
        )

    tmp_path: pathlib.Path | None = None
    with ob._manifest_file_lock(out_path):
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(out_path.parent),
                prefix=f".{out_path.name}.",
                suffix=".tmp",
            )
            tmp_path = pathlib.Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            report = ob.validate_done_sentinel(
                tmp_path,
                expected_cid=cid,
                expected_slot=slot,
                strict=True,
            )
            report["file"] = str(out_path)
            if not report.get("valid"):
                if normalized_from is not None:
                    report.setdefault("warnings", []).append(
                        f"status {normalized_from!r} normalized to {canonical_status!r}"
                    )
                err_summary = _sanitize_summary(
                    "; ".join(str(e) for e in (report.get("errors") or []))
                    or "DONE.json validation failed"
                )
                report["error_kind"] = "done_validation_failed"
                report["exit_code"] = 1
                report["mismatch_summary"] = err_summary
                _emit_cell_decision_effect(
                    action="cmd_done",
                    effective=False,
                    consumer_id="org_bus.done_closeout_consumer",
                    activation_mechanism="scripts/org_bus.py:cmd_done",
                    before="in_progress",
                    after="validation_failed",
                    receipt_id=f"done:{cid or slot or out_path.name}",
                    ops_dir=_done_ops_dir,
                    detail={
                        "status": canonical_status,
                        "valid": False,
                        "error_kind": "done_validation_failed",
                        "exit_code": 1,
                        "mismatch_summary": err_summary,
                    },
                )
                print(json.dumps(report, indent=2), flush=True)
                return 1
            replace_with_retry(tmp_path, out_path)
            tmp_path = None
            if shift_card_path is not None and shift_card_path.is_file():
                sc = ob._read_json_dict_quiet(shift_card_path) or {}
                sc["status"] = canonical_status
                if normalized_from is not None:
                    sc["status_normalized_from"] = normalized_from
                sc["done_sentinel"] = str(out_path)
                sc["completed_utc"] = completed_utc
                ob._atomic_write_json(shift_card_path, sc)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    if normalized_from is not None:
        report.setdefault("warnings", []).append(
            f"status {normalized_from!r} normalized to {canonical_status!r}"
        )
    ticket_issue = str(card_data.get("ticket_issue") or card_data.get("epic_issue") or "").strip()
    gh_warn = ob._best_effort_gh_lifecycle_transition(
        pathlib.Path.cwd(),
        ticket_issue,
        "status:in-review",
        no_gh_issue=bool(card_data.get("no_gh_issue")),
        pr_url=pr_url,
        commit_sha=commit_sha,
    )
    if gh_warn:
        report.setdefault("warnings", []).append(gh_warn)
    _ver = ob._safe_dict(payload.get("verification"))
    _ver_exit = _coerce_exit_code(_ver.get("exit_code", 0), default=0)
    _ver_failed = int(_ver.get("tests_failed", 0) or 0)
    _ver_ok = _ver_exit == 0 and _ver_failed == 0
    if _ver_exit != 0:
        _done_error_kind = "verification_exit_nonzero"
        _done_exit_code = _ver_exit
        _done_summary = _sanitize_summary(f"verification exited with code {_ver_exit}")
    elif _ver_failed > 0:
        _done_error_kind = "test_failure"
        _done_exit_code = 1
        _done_summary = _sanitize_summary(f"{_ver_failed} test(s) failed")
    else:
        _done_error_kind = "none"
        _done_exit_code = 0
        _done_summary = ""
    report["error_kind"] = _done_error_kind
    report["exit_code"] = _done_exit_code
    report["mismatch_summary"] = _done_summary
    ob._record_role_outcome_event(
        ops_dir=_done_ops_dir,
        conversation_id=cid,
        role_id=str(card_data.get("composable_role") or payload.get("role") or "builder"),
        task_family=ob.normalize_task_family(card_data.get("task_family") or card_data.get("epic_issue")),
        outcome_link_id=str(card_data.get("outcome_link_id") or ""),
        receipt_id=str(card_data.get("selection_receipt_id") or ""),
        prompt_sha256=str(card_data.get("prompt_sha256") or ""),
        verified_pass=bool(report.get("valid")) and _ver_ok,
        first_pass_merge=bool(report.get("valid")) and _ver_ok,
        ci_passed=_ver_ok,
    )
    _emit_cell_decision_effect(
        action="cmd_done",
        effective=bool(report.get("valid")),
        consumer_id="org_bus.done_closeout_consumer",
        activation_mechanism="scripts/org_bus.py:cmd_done",
        before="in_progress",
        after=f"closed:{canonical_status}" if report.get("valid") else "validation_failed",
        receipt_id=f"done:{cid or slot or out_path.name}",
        ops_dir=_done_ops_dir,
        detail={
            "status": canonical_status,
            "valid": bool(report.get("valid")),
            "error_kind": _done_error_kind,
            "exit_code": _done_exit_code,
            "mismatch_summary": _done_summary,
        },
    )
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report.get("valid") else 1


def cmd_validate(args: argparse.Namespace) -> int:
    ob = get_org_bus()
    _val_ops_dir = pathlib.Path.cwd() / ".ops"
    path = pathlib.Path(args.file)
    if args.kind == "done":
        report = ob.validate_done_sentinel(path, strict=bool(getattr(args, "strict", False)))
        if not report["valid"]:
            err_summary = _sanitize_summary(
                "; ".join(str(e) for e in (report.get("errors") or []))
                or "DONE.json validation failed"
            )
            report["error_kind"] = "done_validation_failed"
            report["exit_code"] = 1
            report["mismatch_summary"] = err_summary
            _emit_cell_decision_effect(
                action="cmd_validate",
                effective=False,
                consumer_id="org_bus.done_validation_consumer",
                activation_mechanism="scripts/org_bus.py:cmd_validate",
                before="unvalidated",
                after=f"invalid:{args.kind}",
                receipt_id=f"validate:{path.name}",
                ops_dir=_val_ops_dir,
                detail={
                    "error_kind": "done_validation_failed",
                    "exit_code": 1,
                    "mismatch_summary": err_summary,
                },
            )
            print(json.dumps(report, indent=2), flush=True)
            return 1
        out: dict[str, Any] = {
            "valid": True,
            "file": args.file,
            "kind": args.kind,
        }
        data = _read_done_json_bom_safe(path) if path.is_file() else ob._read_json_dict_quiet(path)
        if data is not None:
            has_honesty_fields = any(
                k in data and data[k] is not None
                for k in ("verification_tier", "activated_live", "capability_accounting")
            )
            honesty_score = report.get("honesty_score") or {}
            has_theater = bool(honesty_score.get("theater_phrase_hits"))
            if has_honesty_fields or report["signal_first"] is True or has_theater:
                out["warnings"] = report["warnings"]
                out["signal_first"] = report["signal_first"]
                out["honesty_score"] = report["honesty_score"]
            astra_info = report.get("astra_pass1") or {}
            if astra_info.get("status") != "not_required":
                out["astra_pass1"] = astra_info
                if astra_info.get("warning") and "warnings" not in out:
                    out["warnings"] = list(report.get("warnings") or [])
            cid = str(data.get("conversation_id") or "").strip()
            artifact_dir = str(getattr(args, "artifact_dir", "") or "").strip()
            pcp_tel = ob.load_pcp_telemetry(cid, search_dirs=[path.parent], artifact_dir=artifact_dir)
            overrides = ob._extract_telemetry_overrides(args)
            changed = ob._merge_telemetry(data, pcp_tel, overrides)
            if changed:
                ob._atomic_write_json(path, data)
                out["telemetry_recorded"] = changed
        _jev_audit = ob._maybe_run_jev_done_audit(path, data)
        if _jev_audit is not None:
            out["jev_done_audit"] = _jev_audit
            if isinstance(_jev_audit, dict):
                _recheck_ops_dir = pathlib.Path.cwd() / ".ops"
                _queue_path = _enqueue_done_audit_recheck(
                    _recheck_ops_dir,
                    done_path=path,
                    done_data=data,
                    audit_result=_jev_audit,
                    source="bus_validate",
                )
                if _queue_path is not None:
                    out["done_audit_recheck_queued"] = True
                    out["done_audit_recheck_queue_path"] = str(_queue_path)
                    out.setdefault("warnings", []).append(
                        "[DONE_AUDIT_RECHECK] claims_match_receipts=False or unit_only_claiming_live=True; "
                        f"queued recheck at {_queue_path}"
                    )
        if data is not None:
            _val_ops_dir = pathlib.Path.cwd() / ".ops"
            _ver_d = ob._safe_dict(data.get("verification"))
            _ver_pass = int(_ver_d.get("exit_code", 0) or 0) == 0 and int(_ver_d.get("tests_failed", 0) or 0) == 0
            ob._record_role_outcome_event(
                ops_dir=_val_ops_dir,
                conversation_id=str(data.get("conversation_id") or ""),
                role_id=str(data.get("composable_role") or data.get("role") or "builder"),
                task_family=ob.normalize_task_family(data.get("task_family") or data.get("epic_issue")),
                outcome_link_id=str(data.get("outcome_link_id") or ""),
                receipt_id=str(data.get("selection_receipt_id") or ""),
                prompt_sha256=str(data.get("prompt_sha256") or ""),
                verified_pass=_ver_pass,
                ci_passed=_ver_pass,
                independent_verifier_passed=bool(report.get("valid")) and _ver_pass,
            )
        _val_error_kind = "none"
        _val_exit_code = 0
        _val_summary = ""
        if isinstance(_jev_audit, dict) and str(_jev_audit.get("error_kind") or "").strip().lower() not in _COLLAPSED_ERROR_KINDS:
            _val_error_kind = str(_jev_audit.get("error_kind")).strip().lower()
            _val_exit_code = _coerce_exit_code(_jev_audit.get("exit_code"), default=1)
            _val_summary = _sanitize_summary(str(_jev_audit.get("mismatch_summary") or ""))
        elif data is not None:
            _ver_d2 = ob._safe_dict(data.get("verification"))
            _ver_e2 = _coerce_exit_code(_ver_d2.get("exit_code", 0), default=0)
            _ver_f2 = int(_ver_d2.get("tests_failed", 0) or 0)
            if _ver_e2 != 0:
                _val_error_kind = "verification_exit_nonzero"
                _val_exit_code = _ver_e2
                _val_summary = _sanitize_summary(f"verification exited with code {_ver_e2}")
            elif _ver_f2 > 0:
                _val_error_kind = "test_failure"
                _val_exit_code = 1
                _val_summary = _sanitize_summary(f"{_ver_f2} test(s) failed")
        out["error_kind"] = _val_error_kind
        out["exit_code"] = _val_exit_code
        out["mismatch_summary"] = _val_summary
        _emit_cell_decision_effect(
            action="cmd_validate",
            effective=True,
            consumer_id="org_bus.done_validation_consumer",
            activation_mechanism="scripts/org_bus.py:cmd_validate",
            before="unvalidated",
            after=f"validated:{args.kind}",
            receipt_id=f"validate:{path.name}",
            ops_dir=_val_ops_dir,
            detail={
                "error_kind": _val_error_kind,
                "exit_code": _val_exit_code,
                "mismatch_summary": _val_summary,
            },
        )
        print(json.dumps(out), flush=True)
        return 0
    errs = ob.validate_json_packet(path, args.kind)
    if errs:
        err_kind = f"invalid_{args.kind}"
        err_summary = _sanitize_summary("; ".join(str(e) for e in errs))
        _emit_cell_decision_effect(
            action="cmd_validate",
            effective=False,
            consumer_id="org_bus.done_validation_consumer",
            activation_mechanism="scripts/org_bus.py:cmd_validate",
            before="unvalidated",
            after=f"invalid:{args.kind}",
            receipt_id=f"validate:{path.name}",
            ops_dir=_val_ops_dir,
            detail={
                "error_kind": err_kind,
                "exit_code": 1,
                "mismatch_summary": err_summary,
            },
        )
        print(
            json.dumps(
                {
                    "valid": False,
                    "errors": errs,
                    "error_kind": err_kind,
                    "exit_code": 1,
                    "mismatch_summary": err_summary,
                },
                indent=2,
            ),
            flush=True,
        )
        return 1
    _emit_cell_decision_effect(
        action="cmd_validate",
        effective=True,
        consumer_id="org_bus.done_validation_consumer",
        activation_mechanism="scripts/org_bus.py:cmd_validate",
        before="unvalidated",
        after=f"validated:{args.kind}",
        receipt_id=f"validate:{path.name}",
        ops_dir=_val_ops_dir,
        detail={"error_kind": "none", "exit_code": 0, "mismatch_summary": ""},
    )
    print(
        json.dumps(
            {
                "valid": True,
                "file": args.file,
                "kind": args.kind,
                "error_kind": "none",
                "exit_code": 0,
                "mismatch_summary": "",
            }
        ),
        flush=True,
    )
    return 0


def _maybe_run_jev_done_audit(
    path: pathlib.Path,
    data: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Fail-open advisory Jev done-audit hook (Contract E.3).

    Returns None when disabled or unavailable in default config so clean repos
    perform zero network calls and preserve 100% existing output shape.
    """
    ob = get_org_bus()
    resolve_fn = getattr(ob.config_loader, "resolve_jev_config", None)
    if not callable(resolve_fn):
        return None
    try:
        jev_cfg = resolve_fn(cwd=path.parent)
    except Exception:  # noqa: BLE001
        try:
            jev_cfg = resolve_fn()
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(jev_cfg, dict):
        return None
    live_hooks = jev_cfg.get("live_hooks") or {}
    if not isinstance(live_hooks, dict) or not bool(live_hooks.get("done_audit")):
        return None
    budget = jev_cfg.get("budget") if isinstance(jev_cfg.get("budget"), dict) else {}
    timeout_s = budget.get("timeout_s") or budget.get("request_timeout_s")
    try:
        import jev_adapter  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_summary(f"jev_adapter_import:{exc}")
        return {
            "status": "degraded",
            "unavailable_reason": reason,
            "error_kind": "jev_adapter_import_error",
            "exit_code": 1,
            "mismatch_summary": reason,
        }
    if not callable(getattr(jev_adapter, "compute_judgment_cache_key", None)):
        return None
    try:
        import jev_gates  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_summary(f"jev_gates_import:{exc}")
        return {
            "status": "degraded",
            "unavailable_reason": reason,
            "error_kind": "jev_gates_import_error",
            "exit_code": 1,
            "mismatch_summary": reason,
        }
    audit_fn = getattr(jev_gates, "audit_done_receipt", None)
    if not callable(audit_fn):
        return {
            "status": "degraded",
            "unavailable_reason": "audit_done_receipt_missing",
            "error_kind": "jev_audit_fn_missing",
            "exit_code": 1,
            "mismatch_summary": "audit_done_receipt_missing",
        }
    kwargs: dict[str, Any] = {"live": True}
    if timeout_s is not None:
        try:
            kwargs["timeout_s"] = float(timeout_s)
        except (TypeError, ValueError):
            pass
    try:
        result = audit_fn(data if isinstance(data, dict) else {"file": str(path)}, **kwargs)
    except TypeError:
        try:
            result = audit_fn(data if isinstance(data, dict) else {"file": str(path)}, live=True)
        except Exception as exc:  # noqa: BLE001
            err_text = _sanitize_summary(str(exc))
            return {
                "status": "degraded",
                "on_error": err_text,
                "error_kind": "jev_audit_error",
                "exit_code": 1,
                "mismatch_summary": _sanitize_summary(f"jev_audit_error:{err_text}"),
            }
    except Exception as exc:  # noqa: BLE001
        err_text = _sanitize_summary(str(exc))
        return {
            "status": "degraded",
            "on_error": err_text,
            "error_kind": "jev_audit_error",
            "exit_code": 1,
            "mismatch_summary": _sanitize_summary(f"jev_audit_error:{err_text}"),
        }
    try:
        ledger_path = pathlib.Path(".ops") / "routing_ledger.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "event": "jev_done_audit",
            "file": str(path),
            "result": result,
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass
    return result if isinstance(result, dict) else {"status": "ok", "result": result}


def register_subparser(sub: Any, org_bus_mod: Any) -> None:
    p_val = sub.add_parser("validate", allow_abbrev=False)
    p_val.add_argument("--kind", choices=["done", "handoff"], required=True)
    p_val.add_argument("--file", required=True)
    p_val.add_argument("--strict", action="store_true", help="Enforce strict 9-key DONE.json schema (role, level, model, gh_issue_updated)")
    p_val.add_argument("--record-telemetry", action="store_true", help="Record observed PCP telemetry into valid DONE.json (auto-enabled when telemetry exists)")
    org_bus_mod._add_telemetry_cli_args(p_val)
    p_val.set_defaults(func=org_bus_mod.cmd_validate)

    p_done = sub.add_parser("done", allow_abbrev=False, help="Atomically write, validate, and close out DONE.json")
    p_done.add_argument("--slot", default="")
    p_done.add_argument("--file", default="")
    p_done.add_argument("--cid", default="")
    p_done.add_argument("--deliverable", default="")
    p_done.add_argument("--status", default="done")
    p_done.add_argument("--verify-cmd", default="")
    p_done.add_argument("--verify-exit-code", type=int, default=0)
    p_done.add_argument("--tests-passed", type=int, default=0)
    p_done.add_argument("--tests-failed", type=int, default=0)
    p_done.add_argument("--expected-deliverable", action="append", default=[])
    p_done.add_argument("--no-change-justified", action="store_true")
    p_done.add_argument("--no-change-rationale", default="")
    p_done.add_argument("--gh-issue-updated", action="store_true")
    p_done.add_argument("--pr-url", default="")
    p_done.add_argument("--commit-sha", default="")
    p_done.add_argument("--living-memory", dest="living_memory", default="")
    p_done.add_argument("--auto-enrich-closeout", dest="auto_enrich_closeout", action="store_true")
    p_done.add_argument("--out", default="")
    p_done.set_defaults(func=org_bus_mod.cmd_done)
