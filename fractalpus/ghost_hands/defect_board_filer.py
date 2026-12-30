"""Fail-closed dogfood defect triage and GitHub board filer.

Default mode is ``"dry-run"`` — never writes to GitHub unless ``mode == "live"``.
Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.dogfood_redactor import (
    compute_defect_fingerprint,
    sanitize_public_issue_payload,
)
from fractalpus.ghost_hands.dogfood_reporter import write_draft_or_blocked

__all__ = [
    "labels_for_severity",
    "triage_and_file_defect",
]

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.defect_board_filer"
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
        "crash_count": 1 if crashed else 0,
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
            phase=f"ghost_hands:{action}",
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


def _slugify(value: str) -> str:
    slug = _SLUG_RE.sub("-", value.lower()).strip("-")
    return slug[:48] or "defect"


def labels_for_severity(severity: str) -> list[str]:
    """Return GitHub labels for a severity level (P2/P3 are digest-only)."""
    sev = str(severity).upper().strip()
    if sev in ("P0", "P1"):
        labels = ["type:bug", f"priority:{sev}", "level:L3", "status:ready"]
    else:
        labels = []
    _emit_organ_decision_effect(
        action="labels_for_severity",
        consumer_id="fractalpus.ghost_hands.defect_emitter.build_dogfood_defect_record",
        activation_mechanism="fractalpus.ghost_hands.defect_board_filer:labels_for_severity",
        before=f"severity:{sev}",
        after=f"labels:{','.join(labels) or 'digest_only'}",
        receipt_id=f"labels:{sev}:{len(labels)}",
        effective=bool(labels),
        detail={"severity": sev, "label_count": len(labels)},
    )
    return labels


def _fingerprint_from_record(record: Mapping[str, Any]) -> str:
    existing = record.get("fingerprint")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    return compute_defect_fingerprint(
        str(record.get("track", "")),
        str(record.get("defect_domain", "")),
        str(record.get("defect_class", "")),
        str(record.get("normalized_target", "")),
        str(record.get("step_or_action", "")),
        str(record.get("error_code_class", "")),
    )


def triage_and_file_defect(
    record: Mapping[str, Any],
    *,
    triage_root: Path,
    mode: str = "dry-run",
    epic: int = 1749,
    run_hygiene_check: bool = False,
    extra_window_titles: Sequence[str] = (),
    extra_usernames: Sequence[str] = (),
    extra_hostnames: Sequence[str] = (),
    repo_root: Path | None = None,
    gh_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Sanitize a dogfood defect record and either block, draft, digest, or file on GitHub."""
    if mode not in ("dry-run", "live"):
        raise ValueError(f"invalid mode: {mode!r}; expected 'dry-run' or 'live'")

    fingerprint = _fingerprint_from_record(record)
    fp16 = fingerprint[:16]
    sev = str(record.get("severity", "P3")).upper().strip()
    labels = labels_for_severity(sev)
    slug = _slugify(str(record.get("defect_class") or record.get("title") or "defect"))
    meta: dict[str, Any] = {
        "severity": sev,
        "epic": int(epic),
        "mode": mode,
        "fingerprint_16": fp16,
    }

    result = sanitize_public_issue_payload(
        dict(record),
        run_hygiene_check=run_hygiene_check,
        repo_root=repo_root,
        extra_window_titles=tuple(extra_window_titles),
        extra_usernames=tuple(extra_usernames),
        extra_hostnames=tuple(extra_hostnames),
        strict_fail_closed=True,
    )

    if not result.ok:
        path = write_draft_or_blocked(
            result,
            fingerprint=fingerprint,
            triage_root=triage_root,
            slug=slug,
            metadata=meta,
        )
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:blocked",
            receipt_id=fp16,
            effective=True,
            detail={"status": "blocked", "mode": mode, "severity": sev},
        )
        return {
            "status": "blocked",
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
            "path": str(path),
            "blocked_hits": list(result.blocked_hits),
            "redactions": list(result.redactions),
        }

    if mode == "dry-run":
        path = write_draft_or_blocked(
            result,
            fingerprint=fingerprint,
            triage_root=triage_root,
            slug=slug,
            metadata=meta,
        )
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:drafted",
            receipt_id=fp16,
            effective=True,
            detail={"status": "drafted", "mode": mode, "severity": sev},
        )
        return {
            "status": "drafted",
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
            "path": str(path),
            "severity": sev,
            "labels": labels,
            "redactions": list(result.redactions),
        }

    # mode == "live"
    if sev not in ("P0", "P1"):
        path = write_draft_or_blocked(
            result,
            fingerprint=fingerprint,
            triage_root=triage_root,
            slug=slug,
            metadata=meta,
        )
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:digested_local",
            receipt_id=fp16,
            effective=True,
            detail={"status": "digested_local", "mode": mode, "severity": sev},
        )
        return {
            "status": "digested_local",
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
            "severity": sev,
            "labels": [],
            "path": str(path),
        }

    runner = gh_runner or subprocess.run
    search_cmd = [
        "gh",
        "issue",
        "list",
        "--state",
        "open",
        "--search",
        f"fingerprint:{fp16}",
        "--json",
        "number,title,url",
        "--limit",
        "5",
    ]
    search_proc = runner(search_cmd, capture_output=True, text=True, check=False)
    if search_proc.returncode != 0:
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:error",
            receipt_id=fp16,
            effective=False,
            crashed=True,
            detail={"status": "error", "mode": mode, "severity": sev},
        )
        return {
            "status": "error",
            "error": (search_proc.stderr or search_proc.stdout or "").strip(),
            "returncode": search_proc.returncode,
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
        }

    matches: list[dict[str, Any]] = []
    stdout_text = (search_proc.stdout or "").strip()
    if stdout_text:
        try:
            parsed = json.loads(stdout_text)
            if isinstance(parsed, list):
                matches = [m for m in parsed if isinstance(m, dict)]
        except json.JSONDecodeError:
            matches = []

    if matches:
        issue_num = matches[0]["number"]
        issue_url = str(matches[0].get("url", ""))
        comment_body = (
            f"Recurring dogfood defect (`fingerprint:{fp16}`, severity `{sev}`).\n\n"
            f"{result.redacted_body}"
        )
        comment_cmd = ["gh", "issue", "comment", str(issue_num), "--body", comment_body]
        comment_proc = runner(comment_cmd, capture_output=True, text=True, check=False)
        if comment_proc.returncode != 0:
            _emit_organ_decision_effect(
                action="triage_and_file_defect",
                consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
                activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
                before=f"mode:{mode}:severity:{sev}",
                after="status:error",
                receipt_id=fp16,
                effective=False,
                crashed=True,
                detail={"status": "error", "mode": mode, "severity": sev},
            )
            return {
                "status": "error",
                "error": (comment_proc.stderr or comment_proc.stdout or "").strip(),
                "returncode": comment_proc.returncode,
                "fingerprint": fingerprint,
                "fingerprint_16": fp16,
            }
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:commented",
            receipt_id=f"{fp16}:{issue_num}",
            effective=True,
            detail={"status": "commented", "mode": mode, "severity": sev},
        )
        return {
            "status": "commented",
            "issue_number": issue_num,
            "issue_url": issue_url,
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
            "labels": labels,
            "redactions": list(result.redactions),
        }

    create_cmd = [
        "gh",
        "issue",
        "create",
        "--title",
        result.redacted_title,
        "--body",
        result.redacted_body,
    ]
    for label in labels:
        create_cmd.extend(["--label", label])

    create_proc = runner(create_cmd, capture_output=True, text=True, check=False)
    if create_proc.returncode != 0:
        _emit_organ_decision_effect(
            action="triage_and_file_defect",
            consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
            activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
            before=f"mode:{mode}:severity:{sev}",
            after="status:error",
            receipt_id=fp16,
            effective=False,
            crashed=True,
            detail={"status": "error", "mode": mode, "severity": sev},
        )
        return {
            "status": "error",
            "error": (create_proc.stderr or create_proc.stdout or "").strip(),
            "returncode": create_proc.returncode,
            "fingerprint": fingerprint,
            "fingerprint_16": fp16,
        }

    created_url = (create_proc.stdout or "").strip()
    _emit_organ_decision_effect(
        action="triage_and_file_defect",
        consumer_id="fractalpus.ghost_hands.defect_board_triage_queue",
        activation_mechanism="fractalpus.ghost_hands.defect_board_filer:triage_and_file_defect",
        before=f"mode:{mode}:severity:{sev}",
        after="status:created",
        receipt_id=fp16,
        effective=True,
        detail={"status": "created", "mode": mode, "severity": sev},
    )
    return {
        "status": "created",
        "issue_url": created_url,
        "fingerprint": fingerprint,
        "fingerprint_16": fp16,
        "labels": labels,
        "redactions": list(result.redactions),
    }
