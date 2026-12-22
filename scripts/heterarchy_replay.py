"""Chronological replay and anomaly auditor for heterarchy decision logs.

Pure-stdlib, PYTHONPATH=""-safe CLI tool that reads a ``decision_log.jsonl``
produced by ``scripts/heterarchy_lease.py`` and outputs:
- Human-readable timeline (default stdout)
- Structured JSON report (``--json``)
- Strict anomaly exit code (``--strict`` exits 1 on any anomaly or malformed line)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Optional

try:
    from scripts.heterarchy_lease import EVIDENCE_RANKS
except ImportError:
    try:
        from heterarchy_lease import EVIDENCE_RANKS
    except ImportError:
        EVIDENCE_RANKS = {
            "hunch": 1,
            "one_sided_repro": 2,
            "both_sides_check": 3,
        }

_REQUIRED_FIELDS = ("timestamp", "event_type", "question_id", "actor", "generation")

_DEFERRAL_EVENTS = frozenset(
    {
        "council_formed",
        "lease_transferred",
        "lease_handoff_on_expiry",
        "transfer_skipped_ablation",
        "late_decision_rejected",
    }
)


def _as_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Return details/payload dict if present, else fall back to top-level event fields."""
    details = event.get("details")
    if isinstance(details, dict):
        return details
    payload = event.get("payload")
    if isinstance(payload, dict):
        return payload
    return {}


def _field(event: dict[str, Any], payload: dict[str, Any], key: str, default: Any = None) -> Any:
    if key in payload:
        return payload[key]
    return event.get(key, default)


def _coerce_score(raw_score: Any, evidence_kind: Optional[str]) -> int:
    if isinstance(raw_score, int) and not isinstance(raw_score, bool):
        return raw_score
    if isinstance(evidence_kind, str) and evidence_kind in EVIDENCE_RANKS:
        return EVIDENCE_RANKS[evidence_kind]
    return 0


def replay_jsonl(text: str, source: str = "<string>") -> dict[str, Any]:
    """Parse JSONL decision log text and produce a structured replay report."""
    evidence_entries: list[dict[str, Any]] = []
    deferrals: list[dict[str, Any]] = []
    mind_changes: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    last_manager_unnecessary_at: Optional[dict[str, Any]] = None

    # Per-question lease state tracking.
    leases: dict[str, dict[str, Any]] = {}
    event_count = 0
    seq = 0

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue

        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            anomalies.append(
                {
                    "kind": "malformed_jsonl",
                    "seq": None,
                    "line": line_no,
                    "question_id": None,
                    "message": f"Invalid JSON on line {line_no}: {exc.msg}",
                }
            )
            continue

        if not isinstance(obj, dict):
            anomalies.append(
                {
                    "kind": "malformed_jsonl",
                    "seq": None,
                    "line": line_no,
                    "question_id": None,
                    "message": f"Expected JSON object on line {line_no}, got {type(obj).__name__}",
                }
            )
            continue

        missing = [f for f in _REQUIRED_FIELDS if f not in obj]
        if missing:
            anomalies.append(
                {
                    "kind": "malformed_jsonl",
                    "seq": None,
                    "line": line_no,
                    "question_id": obj.get("question_id") if isinstance(obj.get("question_id"), str) else None,
                    "message": f"Missing required fields on line {line_no}: {', '.join(missing)}",
                }
            )
            continue

        generation = obj["generation"]
        if not isinstance(generation, int) or isinstance(generation, bool):
            anomalies.append(
                {
                    "kind": "malformed_jsonl",
                    "seq": None,
                    "line": line_no,
                    "question_id": str(obj["question_id"]),
                    "message": f"Field 'generation' on line {line_no} must be int, got {type(generation).__name__}",
                }
            )
            continue

        seq += 1
        event_count += 1
        timestamp = str(obj["timestamp"])
        event_type = str(obj["event_type"])
        question_id = str(obj["question_id"])
        actor = str(obj["actor"])
        payload = _as_payload(obj)

        state = leases.get(question_id)

        if event_type == "council_formed":
            leases[question_id] = {
                "owner": actor,
                "generation": generation,
                "active": True,
                "score": 0,
                "check_passed": False,
                "decision_submitted": False,
                "blocked": False,
                "handoff_pending": False,
                "handoff_line": None,
                "handoff_seq": None,
                "dissolved": False,
            }
            deferrals.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "event_type": event_type,
                    "actor": actor,
                    "from_owner": None,
                    "to_owner": actor,
                    "generation": generation,
                    "reason": _field(obj, payload, "reason"),
                    "summary": _field(obj, payload, "settling_check"),
                }
            )

        elif event_type == "lease_transferred":
            if state is None:
                state = {
                    "owner": actor,
                    "generation": generation,
                    "active": True,
                    "score": 0,
                    "check_passed": False,
                    "decision_submitted": False,
                    "blocked": False,
                    "handoff_pending": False,
                    "handoff_line": None,
                    "handoff_seq": None,
                    "dissolved": False,
                }
                leases[question_id] = state

            from_owner = _field(obj, payload, "from_owner", state["owner"])
            to_owner = _field(obj, payload, "to_owner", actor)
            evidence_kind = _field(obj, payload, "evidence_kind")
            to_score = _coerce_score(_field(obj, payload, "evidence_score"), evidence_kind)
            digest = _field(obj, payload, "digest", "")
            summary = _field(obj, payload, "summary", "")
            from_score = state["score"]

            evidence_entries.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "peer": to_owner or actor,
                    "evidence_kind": evidence_kind,
                    "evidence_score": to_score,
                    "digest": digest,
                    "summary": summary,
                }
            )
            mind_changes.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "from_owner": from_owner,
                    "to_owner": to_owner,
                    "from_score": from_score,
                    "to_score": to_score,
                    "delta": to_score - from_score,
                    "evidence_kind": evidence_kind,
                    "digest": digest,
                    "summary": summary,
                }
            )
            deferrals.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "event_type": event_type,
                    "actor": actor,
                    "from_owner": from_owner,
                    "to_owner": to_owner,
                    "generation": generation,
                    "reason": evidence_kind,
                    "summary": summary,
                }
            )

            state["owner"] = to_owner or actor
            state["generation"] = generation
            state["score"] = to_score

        elif event_type == "transfer_skipped_ablation":
            evidence_kind = _field(obj, payload, "evidence_kind")
            summary = _field(obj, payload, "summary", "")
            current_owner = _field(obj, payload, "current_owner")
            evidence_entries.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "peer": actor,
                    "evidence_kind": evidence_kind,
                    "evidence_score": _coerce_score(None, evidence_kind),
                    "digest": _field(obj, payload, "digest", ""),
                    "summary": summary,
                }
            )
            deferrals.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "event_type": event_type,
                    "actor": actor,
                    "from_owner": actor,
                    "to_owner": current_owner,
                    "generation": generation,
                    "reason": "ablation_skipped",
                    "summary": summary,
                }
            )

        elif event_type == "late_decision_rejected":
            expected_owner = _field(obj, payload, "expected_owner")
            reason = _field(obj, payload, "reason")
            deferrals.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "event_type": event_type,
                    "actor": actor,
                    "from_owner": actor,
                    "to_owner": expected_owner,
                    "generation": generation,
                    "reason": reason,
                    "summary": f"expected_owner={expected_owner} expected_generation={_field(obj, payload, 'expected_generation')}",
                }
            )

        elif event_type == "decision_submitted":
            check_passed = bool(_field(obj, payload, "check_passed", False))
            if state is not None and state["active"]:
                if actor != state["owner"] or generation < state["generation"]:
                    anomalies.append(
                        {
                            "kind": "late_decision_accepted",
                            "seq": seq,
                            "line": line_no,
                            "question_id": question_id,
                            "message": (
                                f"decision_submitted by {actor!r} (gen {generation}) does not match "
                                f"active lease owner {state['owner']!r} (gen {state['generation']})"
                            ),
                        }
                    )
                else:
                    state["check_passed"] = check_passed
                    state["decision_submitted"] = True
                    state["handoff_pending"] = False
            elif state is None:
                leases[question_id] = {
                    "owner": actor,
                    "generation": generation,
                    "active": False,
                    "score": 0,
                    "check_passed": check_passed,
                    "decision_submitted": True,
                    "blocked": False,
                    "handoff_pending": False,
                    "handoff_line": None,
                    "handoff_seq": None,
                    "dissolved": False,
                }

        elif event_type == "lease_handoff_on_expiry":
            from_owner = _field(obj, payload, "from_owner", state["owner"] if state else None)
            to_owner = _field(obj, payload, "to_owner", actor)
            evidence_kind = _field(obj, payload, "evidence_kind")
            deferrals.append(
                {
                    "seq": seq,
                    "timestamp": timestamp,
                    "question_id": question_id,
                    "event_type": event_type,
                    "actor": actor,
                    "from_owner": from_owner,
                    "to_owner": to_owner,
                    "generation": generation,
                    "reason": evidence_kind or "expiry_handoff",
                    "summary": "",
                }
            )
            if state is None:
                state = {
                    "owner": to_owner or actor,
                    "generation": generation,
                    "active": True,
                    "score": _coerce_score(None, evidence_kind),
                    "check_passed": False,
                    "decision_submitted": False,
                    "blocked": False,
                    "handoff_pending": True,
                    "handoff_line": line_no,
                    "handoff_seq": seq,
                    "dissolved": False,
                }
                leases[question_id] = state
            else:
                state["owner"] = to_owner or actor
                state["generation"] = generation
                state["handoff_pending"] = True
                state["handoff_line"] = line_no
                state["handoff_seq"] = seq

        elif event_type == "lease_blocked_on_expiry":
            if state is not None:
                state["blocked"] = True
                state["active"] = False
            anomalies.append(
                {
                    "kind": "expired_unresolved_lease",
                    "seq": seq,
                    "line": line_no,
                    "question_id": question_id,
                    "message": f"Lease {question_id!r} blocked on expiry (handoff_used={_field(obj, payload, 'handoff_used')})",
                }
            )

        elif event_type == "council_dissolved":
            if state is not None:
                state["active"] = False
                state["dissolved"] = True
                state["handoff_pending"] = False
            outcome = _field(obj, payload, "outcome")
            if last_manager_unnecessary_at is None and leases:
                any_active = any(s["active"] for s in leases.values())
                any_blocked = any(s["blocked"] for s in leases.values())
                any_unclosed = any(not s["dissolved"] for s in leases.values())
                all_passed = all(s["check_passed"] for s in leases.values())
                if not any_active and not any_blocked and not any_unclosed and all_passed:
                    last_manager_unnecessary_at = {
                        "seq": seq,
                        "timestamp": timestamp,
                        "question_id": question_id,
                        "event_type": event_type,
                        "generation": generation,
                        "reason": str(outcome) if outcome is not None else "all_leases_dissolved_cleanly",
                    }

        elif event_type in ("contract_published", "dependents_woken"):
            pass

    # Post-pass: check for unresolved handoffs and unclosed leases.
    for qid, state in leases.items():
        if state["handoff_pending"] and not state["dissolved"] and not state["blocked"]:
            anomalies.append(
                {
                    "kind": "expired_unresolved_lease",
                    "seq": state["handoff_seq"],
                    "line": state["handoff_line"],
                    "question_id": qid,
                    "message": f"Lease {qid!r} had expiry handoff without subsequent resolution",
                }
            )
        if state["active"] and not state["dissolved"] and not state["blocked"]:
            anomalies.append(
                {
                    "kind": "unclosed_lease",
                    "seq": None,
                    "line": None,
                    "question_id": qid,
                    "message": f"Lease {qid!r} was formed without matching council_dissolved",
                }
            )

    return {
        "source": source,
        "event_count": event_count,
        "evidence_entries": evidence_entries,
        "deferrals": deferrals,
        "mind_changes": mind_changes,
        "last_manager_unnecessary_at": last_manager_unnecessary_at,
        "anomalies": anomalies,
    }


def format_text_report(report: dict[str, Any]) -> str:
    """Format a replay report dict as a human-readable timeline."""
    lines: list[str] = [
        f"Heterarchy Replay Report: {report['source']}",
        f"Events: {report['event_count']}",
        "",
        "## 1. Who knew what",
    ]
    evidence = report.get("evidence_entries", [])
    if evidence:
        for e in evidence:
            lines.append(
                f"  - [seq {e['seq']}] {e['timestamp']} q={e['question_id']} "
                f"peer={e['peer']} kind={e['evidence_kind']} score={e['evidence_score']} "
                f"digest={e['digest']!r} {e['summary']}"
            )
    else:
        lines.append("  (none)")

    lines.extend(["", "## 2. Who deferred to whom"])
    deferrals = report.get("deferrals", [])
    if deferrals:
        for d in deferrals:
            lines.append(
                f"  - [seq {d['seq']}] {d['timestamp']} q={d['question_id']} "
                f"event={d['event_type']} {d['from_owner']} -> {d['to_owner']} "
                f"(gen {d['generation']}, actor={d['actor']}, reason={d['reason']})"
            )
    else:
        lines.append("  (none)")

    lines.extend(["", "## 3. What changed their minds"])
    mind_changes = report.get("mind_changes", [])
    if mind_changes:
        for m in mind_changes:
            lines.append(
                f"  - [seq {m['seq']}] {m['timestamp']} q={m['question_id']} "
                f"{m['from_owner']} -> {m['to_owner']} "
                f"score {m['from_score']} -> {m['to_score']} (delta={m['delta']:+d}) "
                f"kind={m['evidence_kind']} {m['summary']}"
            )
    else:
        lines.append("  (none)")

    lines.extend(["", "## 4. Last manager unnecessary"])
    lmu = report.get("last_manager_unnecessary_at")
    if lmu is not None:
        lines.append(
            f"  - [seq {lmu['seq']}] {lmu['timestamp']} q={lmu['question_id']} "
            f"event={lmu['event_type']} gen={lmu['generation']} reason={lmu['reason']}"
        )
    else:
        lines.append("  None")

    lines.extend(["", "## 5. Anomalies"])
    anomalies = report.get("anomalies", [])
    if anomalies:
        for a in anomalies:
            loc = f"line {a['line']}" if a.get("line") is not None else "end"
            lines.append(f"  - [{a['kind']}] ({loc}) q={a.get('question_id')}: {a['message']}")
    else:
        lines.append("  (none)")

    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay and audit a heterarchy decision_log.jsonl file."
    )
    parser.add_argument("jsonl_path", help="Path to decision_log.jsonl")
    parser.add_argument("--json", action="store_true", help="Output structured JSON report")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero (1) if any anomaly or malformed JSONL line is detected",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    path = Path(args.jsonl_path)
    text = path.read_text(encoding="utf-8")
    report = replay_jsonl(text, source=str(path))

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(format_text_report(report))

    if args.strict and report["anomalies"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
