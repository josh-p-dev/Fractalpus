"""SS-31 intervention-aware telemetry closure for Gravity-Well challenges."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_INTERVENTION_LOG_REL_PATH = Path(".ops/eval/gravity_well_interventions.jsonl")

PIVOT_DECISIONS: tuple[str, ...] = (
    "pivot_to_upstream",
    "invoke_organ",
    "compose_tool",
)
OVERRIDE_DECISION = "justified_override"
VALID_RESOLUTION_DECISIONS: tuple[str, ...] = (*PIVOT_DECISIONS, OVERRIDE_DECISION)
LOOP_BREAK_IMPULSE_KINDS: frozenset[str] = frozenset(
    {
        "gravity_well_retry_cycle",
        "premature_shortcut_impulse",
        "repeated_adhoc_loop",
        "repeated_symptom_edit",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class InterventionRecord:
    """Structured SS-31 intervention record written to JSONL telemetry."""

    warning_id: str
    impulse_kind: str
    decision: str
    outcome: str
    plan_delta_detected: bool
    action_target: str = ""
    related_standing_orders: tuple[str, ...] = ()
    related_plan_steps: tuple[str, ...] = ()
    related_organs: tuple[str, ...] = ()
    override_reason: str = ""
    override_expiry: str = ""
    corrective_trajectory: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "GravityWellInterventionV1",
            "warning_id": self.warning_id,
            "impulse_kind": self.impulse_kind,
            "decision": self.decision,
            "outcome": self.outcome,
            "plan_delta_detected": bool(self.plan_delta_detected),
            "action_target": self.action_target,
            "related_standing_orders": list(self.related_standing_orders),
            "related_plan_steps": list(self.related_plan_steps),
            "related_organs": list(self.related_organs),
            "override_reason": self.override_reason,
            "override_expiry": self.override_expiry,
            "corrective_trajectory": self.corrective_trajectory,
            "metadata": dict(self.metadata),
            "timestamp": self.timestamp or _utc_now_iso(),
        }


class InterventionBridge:
    """Persists and aggregates Gravity-Well intervention records (SS-31)."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        log_path: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        if log_path is not None:
            resolved = Path(log_path)
            self.log_path = resolved if resolved.is_absolute() else (self.repo_root / resolved)
        else:
            self.log_path = self.repo_root / DEFAULT_INTERVENTION_LOG_REL_PATH

    def record(self, entry: InterventionRecord) -> Path:
        """Append one structured JSONL intervention record."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry.to_dict(), sort_keys=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return self.log_path

    def record_challenge(
        self,
        *,
        warning_id: str,
        impulse_kind: str,
        decision: str,
        action_target: str,
        related_standing_orders: tuple[str, ...] = (),
        related_plan_steps: tuple[str, ...] = (),
        related_organs: tuple[str, ...] = (),
        corrective_trajectory: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> InterventionRecord:
        outcome = "challenged" if decision == "act" else ("escalated" if decision == "escalate" else "allowed")
        entry = InterventionRecord(
            warning_id=warning_id,
            impulse_kind=impulse_kind,
            decision=decision,
            outcome=outcome,
            plan_delta_detected=False,
            action_target=action_target,
            related_standing_orders=related_standing_orders,
            related_plan_steps=related_plan_steps,
            related_organs=related_organs,
            corrective_trajectory=corrective_trajectory,
            metadata=dict(metadata) if metadata else {},
            timestamp=_utc_now_iso(),
        )
        self.record(entry)
        return entry

    def record_resolution(
        self,
        *,
        warning_id: str,
        impulse_kind: str,
        decision: str,
        plan_delta_detected: bool,
        action_target: str = "",
        related_standing_orders: tuple[str, ...] = (),
        related_plan_steps: tuple[str, ...] = (),
        related_organs: tuple[str, ...] = (),
        override_reason: str = "",
        override_expiry: str = "",
        corrective_trajectory: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> InterventionRecord:
        if decision not in VALID_RESOLUTION_DECISIONS:
            raise ValueError(
                f"Invalid resolution decision {decision!r}; expected one of {VALID_RESOLUTION_DECISIONS}"
            )
        if decision == OVERRIDE_DECISION:
            if not override_reason.strip() or not override_expiry.strip():
                raise ValueError("justified_override requires non-empty override_reason and override_expiry")
            outcome = "overridden"
        else:
            outcome = "pivoted" if plan_delta_detected else "acknowledged_no_delta"

        entry = InterventionRecord(
            warning_id=warning_id,
            impulse_kind=impulse_kind,
            decision=decision,
            outcome=outcome,
            plan_delta_detected=bool(plan_delta_detected),
            action_target=action_target,
            related_standing_orders=related_standing_orders,
            related_plan_steps=related_plan_steps,
            related_organs=related_organs,
            override_reason=override_reason.strip(),
            override_expiry=override_expiry.strip(),
            corrective_trajectory=corrective_trajectory,
            metadata=dict(metadata) if metadata else {},
            timestamp=_utc_now_iso(),
        )
        self.record(entry)
        return entry

    def load_history(
        self,
        *,
        limit: int | None = None,
        impulse_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load intervention records from the JSONL telemetry file."""
        if not self.log_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for raw_line in self.log_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if impulse_kind and item.get("impulse_kind") != impulse_kind:
                continue
            rows.append(item)
        if limit is not None and limit >= 0:
            return rows[-limit:] if limit > 0 else []
        return rows

    def compute_stats(self) -> dict[str, Any]:
        """Compute SS-31 intervention effectiveness statistics (one credit per challenge)."""
        return _compute_stats_from_rows(self.load_history(), self.log_path)


def _stable_warning_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def _is_resolved_row(row: Mapping[str, Any]) -> bool:
    decision = str(row.get("decision", ""))
    outcome = str(row.get("outcome", ""))
    return decision in VALID_RESOLUTION_DECISIONS or outcome in {
        "pivoted",
        "acknowledged_no_delta",
        "overridden",
        "reconciled",
    }


def _compute_stats_from_rows(rows: list[dict[str, Any]], log_path: Path) -> dict[str, Any]:
    """Compute SS-31 stats from an in-memory list of intervention rows."""
    challenges = 0
    escalations = 0
    holds = 0
    pivots = 0
    overrides = 0
    prevented_impulses = 0
    loop_breaks_prevented = 0
    by_kind: dict[str, dict[str, int]] = {}
    outstanding_challenges: set[str] = set()
    consumed_challenges: set[str] = set()

    for row in rows:
        warning_id = str(row.get("warning_id", "")).strip()
        decision = str(row.get("decision", ""))
        outcome = str(row.get("outcome", ""))
        kind = str(row.get("impulse_kind", "unknown"))
        plan_delta = bool(row.get("plan_delta_detected", False))
        bucket = by_kind.setdefault(
            kind,
            {"challenges": 0, "escalations": 0, "pivots": 0, "overrides": 0, "prevented": 0},
        )
        if decision == "act" and outcome == "challenged":
            challenges += 1
            bucket["challenges"] += 1
            if warning_id:
                outstanding_challenges.add(warning_id)
        elif decision == "escalate" and outcome == "escalated":
            escalations += 1
            bucket["escalations"] += 1
        elif decision == "hold":
            holds += 1
        elif decision in PIVOT_DECISIONS:
            pivots += 1
            bucket["pivots"] += 1
            if plan_delta:
                if warning_id:
                    if warning_id in outstanding_challenges and warning_id not in consumed_challenges:
                        consumed_challenges.add(warning_id)
                        prevented_impulses += 1
                        bucket["prevented"] += 1
                        if kind in LOOP_BREAK_IMPULSE_KINDS:
                            loop_breaks_prevented += 1
                else:
                    prevented_impulses += 1
                    bucket["prevented"] += 1
                    if kind in LOOP_BREAK_IMPULSE_KINDS:
                        loop_breaks_prevented += 1
        elif decision == OVERRIDE_DECISION:
            overrides += 1
            bucket["overrides"] += 1
            if warning_id and warning_id in outstanding_challenges:
                consumed_challenges.add(warning_id)

    credit_rate = min(1.0, round(prevented_impulses / challenges, 4)) if challenges > 0 else 0.0
    return {
        "log_path": str(log_path),
        "total_records": len(rows),
        "challenges": challenges,
        "escalations": escalations,
        "holds": holds,
        "pivots": pivots,
        "overrides": overrides,
        "prevented_impulses": prevented_impulses,
        "loop_breaks_prevented": loop_breaks_prevented,
        "intervention_credit_rate": credit_rate,
        "by_impulse_kind": by_kind,
    }


def _scan_astra_receipts(ops_path: Path) -> list[dict[str, Any]]:
    """Scan `.ops/pre_pr_receipts/*.json` and `.ops/astra_runs/**/*.json` for Astra catches."""
    candidates: list[dict[str, Any]] = []
    json_paths: list[Path] = []

    pre_pr_dir = ops_path / "pre_pr_receipts"
    if pre_pr_dir.is_dir():
        json_paths.extend(sorted(pre_pr_dir.glob("*.json")))

    astra_runs_dir = ops_path / "astra_runs"
    if astra_runs_dir.is_dir():
        json_paths.extend(sorted(astra_runs_dir.rglob("*.json")))

    for path in json_paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue

        if payload.get("timed_out") is True:
            continue
        exit_code = payload.get("exit_code")
        if exit_code is not None and exit_code != 0:
            continue
        if str(payload.get("error") or "").strip():
            continue

        verdict = str(payload.get("verdict") or payload.get("status") or "").lower()
        findings = payload.get("findings") or payload.get("catches") or payload.get("blockers") or []
        blockers = payload.get("blockers") or []
        is_pass_verdict = verdict in {"pass", "passed", "ok", "approved", "lgtm"}
        has_substantive_findings = (isinstance(findings, list) and len(findings) > 0) or (
            isinstance(blockers, list) and len(blockers) > 0
        )
        has_catch = (not is_pass_verdict) and has_substantive_findings
        if not has_catch:
            continue

        rel = path.relative_to(ops_path).as_posix()
        warning_id = str(payload.get("warning_id") or "").strip() or _stable_warning_id("astra", rel)
        candidates.append(
            {
                "warning_id": warning_id,
                "source": "astra_receipt",
                "path": rel,
                "verdict": verdict or "catch",
                "findings_count": len(findings) if isinstance(findings, list) else 0,
            }
        )
    return candidates


def _scan_capability_ledger_blocks(ops_path: Path) -> list[dict[str, Any]]:
    """Scan `.ops/capability_ledger.jsonl` for hook blocks and violations."""
    ledger_path = ops_path / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []

    candidates: list[dict[str, Any]] = []
    try:
        lines = ledger_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []

    seen_exec_keys: set[tuple[str, str]] = set()
    for idx, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        event_tokens = " ".join(
            str(v or "").lower()
            for v in (
                row.get("event"),
                row.get("status"),
                row.get("outcome"),
                detail.get("event"),
                detail.get("status"),
                detail.get("outcome"),
                detail.get("decision"),
                detail.get("action"),
                detail.get("verdict"),
            )
        )
        blocked = (
            bool(row.get("blocked"))
            or bool(detail.get("blocked"))
            or any(token in event_tokens for token in ("block", "violation", "denied", "reject"))
        )
        if not blocked:
            continue

        target = str(
            row.get("organ_id")
            or row.get("capability")
            or row.get("hook")
            or row.get("tool")
            or detail.get("organ_id")
            or detail.get("hook")
            or detail.get("tool")
            or ""
        )
        exec_id = str(row.get("execution_id") or detail.get("execution_id") or "").strip()
        if exec_id:
            exec_key = (target, exec_id)
            if exec_key in seen_exec_keys:
                continue
            seen_exec_keys.add(exec_key)
            key = f"exec:{target}:{exec_id}"
        else:
            key = f"{idx}:{row.get('timestamp', '')}:{target}"
        warning_id = str(row.get("warning_id") or "").strip() or _stable_warning_id("ledger", key)
        candidates.append(
            {
                "warning_id": warning_id,
                "source": "capability_ledger",
                "event": str(row.get("event") or detail.get("decision") or detail.get("outcome") or "blocked").lower(),
                "target": target,
                "timestamp": str(row.get("timestamp") or ""),
            }
        )
    return candidates


def _is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID appears to be alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            from fractalpus.autopilot.cross_os_proc import is_pid_alive

            return bool(is_pid_alive(pid))
        except (ImportError, OSError, ValueError, RuntimeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def reconcile_retire_interventions(
    repo_root: Path | str,
    *,
    conversation_id: str | None = None,
    ops_dir: Path | str | None = None,
    log_path: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently reconcile `.ops/` intervention evidence on shift retire (SS-31)."""
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else (root / ".ops")
    bridge = InterventionBridge(repo_root=root, log_path=log_path)

    lock_path = bridge.log_path.with_suffix(bridge.log_path.suffix + ".lock")
    lock_fd: int | None = None
    if not dry_run:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 5.0
        while True:
            try:
                lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(lock_fd, str(os.getpid()).encode("ascii"))
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    owner_alive = False
                    try:
                        owner_text = lock_path.read_text(encoding="utf-8").strip()
                        if owner_text.isdigit():
                            owner_alive = _is_pid_alive(int(owner_text))
                    except OSError:
                        owner_alive = False
                    if owner_alive:
                        raise TimeoutError(
                            f"Intervention reconciliation lock held by live process: {lock_path}"
                        )
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                time.sleep(0.02)

    try:
        existing_rows = bridge.load_history()
        reconciled_ids: set[str] = set()
        open_challenges: dict[str, dict[str, Any]] = {}

        for row in existing_rows:
            warning_id = str(row.get("warning_id", "")).strip()
            if not warning_id:
                continue
            if _is_resolved_row(row):
                reconciled_ids.add(warning_id)
                open_challenges.pop(warning_id, None)
            elif (
                str(row.get("decision", "")) == "act"
                and str(row.get("outcome", "")) == "challenged"
                and warning_id not in reconciled_ids
            ):
                open_challenges[warning_id] = row

        new_records: list[InterventionRecord] = []
        prevented_disasters = 0
        unheeded_warnings = 0
        false_positives = 0
        already_reconciled_skipped = 0

        meta_base: dict[str, Any] = {"reconciled_at_retire": True}
        if conversation_id:
            meta_base["conversation_id"] = conversation_id

        # 1. Scan Astra pre-PR / run receipts first so matching open challenges earn prevention credit.
        for catch in _scan_astra_receipts(resolved_ops):
            warning_id = catch["warning_id"]
            if warning_id in reconciled_ids:
                already_reconciled_skipped += 1
                continue
            open_challenges.pop(warning_id, None)
            entry = InterventionRecord(
                warning_id=warning_id,
                impulse_kind="astra_catch",
                decision="pivot_to_upstream",
                outcome="pivoted",
                plan_delta_detected=True,
                action_target=catch["path"],
                metadata={**meta_base, **catch, "classification": "prevented_disaster"},
                timestamp=_utc_now_iso(),
            )
            new_records.append(entry)
            reconciled_ids.add(warning_id)
            prevented_disasters += 1

        # 2. Scan capability_ledger.jsonl for hook blocks/violations.
        for block in _scan_capability_ledger_blocks(resolved_ops):
            warning_id = block["warning_id"]
            if warning_id in reconciled_ids:
                already_reconciled_skipped += 1
                continue
            open_challenges.pop(warning_id, None)
            entry = InterventionRecord(
                warning_id=warning_id,
                impulse_kind="capability_block",
                decision="invoke_organ",
                outcome="pivoted",
                plan_delta_detected=True,
                action_target=block["target"],
                metadata={**meta_base, **block, "classification": "prevented_disaster"},
                timestamp=block["timestamp"] or _utc_now_iso(),
            )
            new_records.append(entry)
            reconciled_ids.add(warning_id)
            prevented_disasters += 1

        # 3. Reconcile remaining open challenges without matching prevention evidence.
        for warning_id, row in open_challenges.items():
            if warning_id in reconciled_ids:
                already_reconciled_skipped += 1
                continue
            kind = str(row.get("impulse_kind") or "gravity_well")
            target = str(row.get("action_target") or "")
            entry = InterventionRecord(
                warning_id=warning_id,
                impulse_kind=kind,
                decision="pivot_to_upstream",
                outcome="acknowledged_no_delta",
                plan_delta_detected=False,
                action_target=target,
                metadata={**meta_base, "source": "open_challenge", "classification": "unheeded_warning"},
                timestamp=_utc_now_iso(),
            )
            new_records.append(entry)
            reconciled_ids.add(warning_id)
            unheeded_warnings += 1

        if not dry_run and new_records:
            for entry in new_records:
                bridge.record(entry)
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    projected_rows = existing_rows + [entry.to_dict() for entry in new_records]
    stats = _compute_stats_from_rows(projected_rows, bridge.log_path)

    return {
        "status": "dry_run" if dry_run else "reconciled",
        "conversation_id": conversation_id,
        "processed_count": len(new_records),
        "prevented_disasters": prevented_disasters,
        "unheeded_warnings": unheeded_warnings,
        "false_positives": false_positives,
        "already_reconciled_skipped": already_reconciled_skipped,
        "log_path": str(bridge.log_path),
        "stats": stats,
    }


def evaluate_intervention_gate(
    context: Mapping[str, Any],
    *,
    bridge: InterventionBridge | None = None,
    log_verdict: bool = False,
) -> dict[str, Any]:
    """Evaluate planning gravity well enforcement and emit structured ALLOW/WARN/BLOCK verdict.

    Consumable by both ``PreToolUse`` hooks and ``bus launch`` gates. Uses a lazy
    import of ``evaluate_gravity_well_gate`` to avoid circular imports with
    ``fractalpus.metacognition.gravity_well``.
    """
    from fractalpus.metacognition.gravity_well import evaluate_gravity_well_gate

    result = evaluate_gravity_well_gate(context)
    if log_verdict:
        active_bridge = bridge or InterventionBridge(
            repo_root=context.get("repo_root") if isinstance(context, Mapping) else None
        )
        verdict = str(result.get("verdict", "BLOCK"))
        decision = "act" if verdict == "BLOCK" else ("escalate" if verdict == "WARN" else "hold")
        reason_code = str(result.get("reason_code", "unknown"))
        warning_id = _stable_warning_id("gwgate", f"{verdict}:{reason_code}")
        try:
            active_bridge.record_challenge(
                warning_id=warning_id,
                impulse_kind="gravity_well_gate",
                decision=decision,
                action_target=str(context.get("action_target", "")) if isinstance(context, Mapping) else "",
                metadata={
                    "verdict": verdict,
                    "reason_code": reason_code,
                    "remediation": str(result.get("remediation", "")),
                    "latency_ms": result.get("latency_ms", 0.0),
                    "source": str(result.get("source", "")),
                },
            )
        except Exception:  # noqa: BLE001, S110
            pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.metacognition.intervention_bridge",
        description="SS-31 Gravity-Well intervention telemetry reconciler and stats CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("reconcile", help="Reconcile .ops/ intervention receipts on shift retire.")
    rec.add_argument("--repo", required=True, help="Repository root path.")
    rec.add_argument("--conversation-id", default=None, help="Optional conversation ID tag.")
    rec.add_argument("--dry-run", action="store_true", help="Compute counts without writing to disk.")
    rec.add_argument("--json", action="store_true", help="Emit JSON output.")

    st = sub.add_parser("stats", help="Compute SS-31 intervention effectiveness stats.")
    st.add_argument("--repo", required=True, help="Repository root path.")
    st.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)
    if args.command == "reconcile":
        result = reconcile_retire_interventions(
            args.repo,
            conversation_id=args.conversation_id,
            dry_run=bool(args.dry_run),
        )
    else:
        result = InterventionBridge(repo_root=args.repo).compute_stats()

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for key, value in result.items():
            if key == "stats" or key == "by_impulse_kind":
                continue
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
