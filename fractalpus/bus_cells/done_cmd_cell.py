from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import pathlib
from typing import Any

from ._shared import get_org_bus


def cmd_done(args: argparse.Namespace) -> int:
    """Atomically write, validate, and close out DONE.json + sibling shift card."""
    import hashlib
    ob = get_org_bus()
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

    with ob._manifest_file_lock(out_path.with_suffix(".lock")):
        ob._atomic_write_json(out_path, payload)
        if shift_card_path is not None and shift_card_path.is_file():
            sc = ob._read_json_dict_quiet(shift_card_path) or {}
            sc["status"] = canonical_status
            if normalized_from is not None:
                sc["status_normalized_from"] = normalized_from
            sc["done_sentinel"] = str(out_path)
            sc["completed_utc"] = completed_utc
            ob._atomic_write_json(shift_card_path, sc)

    report = ob.validate_done_sentinel(out_path, expected_cid=cid, expected_slot=slot, strict=True)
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
    _done_ops_dir = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops"
    _ver = ob._safe_dict(payload.get("verification"))
    _ver_ok = int(_ver.get("exit_code", 0) or 0) == 0 and int(_ver.get("tests_failed", 0) or 0) == 0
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
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report.get("valid") else 1


def cmd_validate(args: argparse.Namespace) -> int:
    ob = get_org_bus()
    path = pathlib.Path(args.file)
    if args.kind == "done":
        report = ob.validate_done_sentinel(path, strict=bool(getattr(args, "strict", False)))
        if not report["valid"]:
            print(json.dumps(report, indent=2), flush=True)
            return 1
        out: dict[str, Any] = {
            "valid": True,
            "file": args.file,
            "kind": args.kind,
        }
        data = ob._read_json_dict_quiet(path)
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
        print(json.dumps(out), flush=True)
        return 0
    errs = ob.validate_json_packet(path, args.kind)
    if errs:
        print(json.dumps({"valid": False, "errors": errs}, indent=2), flush=True)
        return 1
    print(json.dumps({"valid": True, "file": args.file, "kind": args.kind}), flush=True)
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
    except Exception:
        try:
            jev_cfg = resolve_fn()
        except Exception:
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
    except Exception as exc:
        return {"status": "degraded", "unavailable_reason": f"jev_adapter_import:{exc}"}
    if not callable(getattr(jev_adapter, "compute_judgment_cache_key", None)):
        return None
    try:
        import jev_gates  # type: ignore[import-not-found]
    except Exception as exc:
        return {"status": "degraded", "unavailable_reason": f"jev_gates_import:{exc}"}
    audit_fn = getattr(jev_gates, "audit_done_receipt", None)
    if not callable(audit_fn):
        return {"status": "degraded", "unavailable_reason": "audit_done_receipt_missing"}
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
        except Exception as exc:
            return {"status": "degraded", "on_error": str(exc)}
    except Exception as exc:
        return {"status": "degraded", "on_error": str(exc)}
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
    p_done.add_argument("--out", default="")
    p_done.set_defaults(func=org_bus_mod.cmd_done)
